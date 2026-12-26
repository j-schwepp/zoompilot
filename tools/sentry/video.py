"""Prime-friendly event video clip encoding, tiered LTE upload budget, and Gallery playback."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from tools.sentry.capture import (
  CAMERAD_LEASE,
  _decode_vision_buf_to_rgb,
  _load_pil_font,
  get_vision_stream_map,
  prune_captures,
)

log = logging.getLogger("sentry.video")

HIGH_PRIORITY_VIDEO_REASONS = ("bump", "tilt", "cabin-motion")


def _even_dim(val: int, minimum: int = 64) -> int:
  clamped = max(minimum, int(val))
  return clamped if (clamped % 2 == 0) else (clamped - 1)


def _find_ffmpeg() -> str | None:
  """Locate ffmpeg binary (PATH, active Python venv, or AGNOS venv)."""
  which = shutil.which("ffmpeg")
  if which:
    return which
  for cand in (
    Path(sys.executable).with_name("ffmpeg"),
    Path("/usr/local/venv/bin/ffmpeg"),
  ):
    if cand.is_file() and os.access(cand, os.X_OK):
      return str(cand)
  return None


def _encode_rgb_frames_with_ffmpeg(
  frames: Sequence[np.ndarray],
  output_path: Path,
  fps_val: int,
  out_w: int,
  out_h: int,
  crf: int,
) -> Path | None:
  ffmpeg = _find_ffmpeg()
  if not ffmpeg:
    log.error("Neither PyAV nor ffmpeg is available; cannot encode %s", output_path)
    return None

  tmp_path = output_path.with_suffix(".mp4.tmp")
  cmd = [
    ffmpeg,
    "-y",
    "-loglevel",
    "error",
    "-f",
    "rawvideo",
    "-pix_fmt",
    "rgb24",
    "-s",
    f"{out_w}x{out_h}",
    "-r",
    str(fps_val),
    "-i",
    "pipe:0",
    "-vf",
    "format=yuv420p",
    "-c:v",
    "libx264",
    "-preset",
    "ultrafast",
    "-crf",
    str(int(crf)),
    "-threads",
    "2",
    "-movflags",
    "+faststart",
    "-f",
    "mp4",
    str(tmp_path),
  ]
  resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
  proc: subprocess.Popen[bytes] | None = None
  try:
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    for arr in frames:
      rgb = arr if (arr.dtype == np.uint8 and arr.ndim == 3 and arr.shape[2] == 3) else np.asarray(arr, dtype=np.uint8)
      if rgb.shape[:2] != (out_h, out_w):
        im = Image.fromarray(rgb, mode="RGB").resize((out_w, out_h), resample)
        rgb = np.asarray(im, dtype=np.uint8)
      proc.stdin.write(np.ascontiguousarray(rgb).tobytes())
    proc.stdin.close()
    proc.stdin = None
    _, stderr_bytes = proc.communicate(timeout=60)
    if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
      err = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
      log.error("ffmpeg MP4 encode failed (rc=%d): %s", proc.returncode, err)
      tmp_path.unlink(missing_ok=True)
      return None
    os.replace(tmp_path, output_path)
    log.info("Encoded %d frame(s) -> %s (ffmpeg libx264, %.1f KB)", len(frames), output_path.name, output_path.stat().st_size / 1024.0)
    return output_path
  except Exception as exc:
    log.error("ffmpeg MP4 encode error for %s: %s", output_path, exc)
    if proc is not None and proc.poll() is None:
      proc.kill()
      try:
        proc.wait(timeout=3)
      except Exception:
        pass
    try:
      tmp_path.unlink(missing_ok=True)
    except OSError:
      pass
    return None


def encode_rgb_frames_to_mp4(
  frames: Sequence[np.ndarray],
  output_path: Path,
  fps: int = 8,
  width: int = 640,
  height: int = 360,
  crf: int = 28,
) -> Path | None:
  """Encode RGB uint8 numpy frames into a compact yuv420p MP4 using PyAV (with ffmpeg CLI fallback)."""
  if not frames:
    return None

  fps_val = max(1, int(fps))
  out_w = _even_dim(width)
  out_h = _even_dim(height)
  output_path.parent.mkdir(parents=True, exist_ok=True)

  try:
    import av  # type: ignore[import-not-found]
  except ImportError:
    return _encode_rgb_frames_with_ffmpeg(frames, output_path, fps_val, out_w, out_h, crf)

  tmp_path = output_path.with_suffix(".mp4.tmp")

  last_exc: Exception | None = None
  for codec_name in ("libx264", "mpeg4"):
    try:
      with av.open(str(tmp_path), mode="w", format="mp4", options={"movflags": "+faststart"}) as container:
        stream = container.add_stream(codec_name, rate=fps_val)
        stream.width = out_w
        stream.height = out_h
        stream.pix_fmt = "yuv420p"
        if codec_name == "libx264":
          stream.options = {"preset": "ultrafast", "crf": str(int(crf)), "threads": "2"}
        else:
          stream.bit_rate = 600_000

        for arr in frames:
          rgb = arr if (arr.dtype == np.uint8 and arr.ndim == 3 and arr.shape[2] == 3) else np.asarray(arr, dtype=np.uint8)
          vframe = av.VideoFrame.from_ndarray(rgb, format="rgb24")
          if vframe.width != out_w or vframe.height != out_h or vframe.format.name != "yuv420p":
            vframe = vframe.reformat(width=out_w, height=out_h, format="yuv420p")
          for pkt in stream.encode(vframe):
            container.mux(pkt)

        for pkt in stream.encode():
          container.mux(pkt)

      os.replace(tmp_path, output_path)
      log.info("Encoded %d frame(s) -> %s (%s, %.1f KB)", len(frames), output_path.name, codec_name, output_path.stat().st_size / 1024.0)
      return output_path
    except Exception as exc:
      last_exc = exc
      log.warning("MP4 encode with %s failed: %s", codec_name, exc)
      try:
        tmp_path.unlink(missing_ok=True)
      except OSError:
        pass

  log.error("Failed to encode video clip %s: %s", output_path, last_exc)
  return None


def _render_mock_video_frames(
  camera: str,
  reason: str,
  count: int,
  width: int,
  height: int,
) -> list[np.ndarray]:
  font_title = _load_pil_font("Inter-Bold.ttf", max(20, height // 11))
  font_sub = _load_pil_font("Inter-Regular.ttf", max(16, height // 16))
  iso_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
  frames: list[np.ndarray] = []
  total = max(1, count)
  for idx in range(total):
    img = Image.new("RGB", (width, height), color=(16, 18, 24))
    draw = ImageDraw.Draw(img)
    accent = (229, 57, 53) if reason in HIGH_PRIORITY_VIDEO_REASONS else (255, 159, 10)
    draw.rectangle([0, 0, width - 1, height // 5], fill=(28, 32, 42))
    draw.text((24, height // 18), f"SENTRY CLIP | {camera.upper()}", fill=(245, 245, 248), font=font_title)
    draw.text((24, int(height * 0.30)), f"TRIGGER: {reason.upper()}", fill=accent, font=font_title)
    draw.text((24, int(height * 0.48)), f"{iso_ts}  (frame {idx + 1}/{total})", fill=(215, 222, 232), font=font_sub)

    bar_x0, bar_x1 = 24, width - 24
    bar_y0, bar_y1 = int(height * 0.72), int(height * 0.80)
    draw.rectangle([bar_x0, bar_y0, bar_x1, bar_y1], outline=(78, 86, 100), width=2)
    fill_x = bar_x0 + int((bar_x1 - bar_x0) * ((idx + 1) / float(total)))
    draw.rectangle([bar_x0 + 2, bar_y0 + 2, max(bar_x0 + 4, fill_x - 2), bar_y1 - 2], fill=accent)
    frames.append(np.asarray(img, dtype=np.uint8))
  return frames


def _collect_multi_visionipc_frames(
  cameras: list[str],
  target_count: int,
  sample_interval: float,
  stop_event: threading.Event | None,
) -> dict[str, list[np.ndarray]]:
  """Collect frames simultaneously from all requested available VisionIPC streams."""
  try:
    from msgq.visionipc import VisionIpcClient  # type: ignore[import-not-found]
    available = VisionIpcClient.available_streams("camerad", False)
    stream_map = get_vision_stream_map()
  except Exception:
    return {}

  if not available:
    return {}

  clients: dict[str, Any] = {}
  for cam in cameras:
    sid = stream_map.get(cam)
    if sid is None or sid not in available:
      continue
    try:
      client = VisionIpcClient("camerad", sid, True)
      if client.connect(False):
        clients[cam] = client
    except Exception:
      continue

  if not clients:
    return {}

  frames: dict[str, list[np.ndarray]] = {cam: [] for cam in clients}
  now = time.monotonic()
  next_at: dict[str, float] = {cam: now for cam in clients}
  deadline = now + max(2.0, target_count * sample_interval + 4.0)

  while time.monotonic() < deadline:
    if stop_event is not None and stop_event.is_set():
      break
    if all(len(buf_list) >= target_count for buf_list in frames.values()):
      break
    got_any = False
    for cam, client in clients.items():
      if len(frames[cam]) >= target_count:
        continue
      try:
        buf = client.recv(100)
      except Exception:
        continue
      if buf is not None:
        got_any = True
        cur_t = time.monotonic()
        if cur_t >= next_at[cam]:
          try:
            frames[cam].append(_decode_vision_buf_to_rgb(buf))
          except Exception:
            pass
          next_at[cam] = cur_t + sample_interval
    if not got_any:
      if stop_event is not None:
        stop_event.wait(0.03)
      else:
        time.sleep(0.03)

  return {cam: lst for cam, lst in frames.items() if lst}


def _collect_visionipc_frames(
  preferred_camera: str,
  target_count: int,
  sample_interval: float,
  stop_event: threading.Event | None,
) -> list[np.ndarray]:
  order = list(dict.fromkeys([preferred_camera, "front", "driver", "wide"]))
  multi = _collect_multi_visionipc_frames(order, target_count, sample_interval, stop_event)
  for cam in order:
    if multi.get(cam):
      return multi[cam]
  return []


def _collect_v4l2_frames(target_count: int, sample_interval: float, stop_event: threading.Event | None) -> list[np.ndarray]:
  if not Path("/dev/video0").exists():
    return []
  frames: list[np.ndarray] = []
  try:
    import cv2  # type: ignore[import-not-found]
    cap = cv2.VideoCapture(0)
    try:
      if not cap.isOpened():
        return []
      while len(frames) < target_count:
        if stop_event is not None and stop_event.is_set():
          break
        t0 = time.monotonic()
        ok, bgr = cap.read()
        if ok and bgr is not None:
          frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        remain = sample_interval - (time.monotonic() - t0)
        if remain > 0:
          if stop_event is not None:
            stop_event.wait(remain)
          else:
            time.sleep(remain)
    finally:
      cap.release()
  except Exception:
    return []
  return frames


def record_event_clips(
  video_cfg: dict[str, Any],
  capture_cfg: dict[str, Any],
  mock: bool,
  reason: str,
  cameras: list[str] | None = None,
  stop_event: threading.Event | None = None,
  paired_jpgs: dict[str, Path] | None = None,
) -> dict[str, Path]:
  """Record MP4 event clips from all requested cameras in a single camerad session."""
  output_dir = Path(str(capture_cfg["output_dir"])).expanduser()
  output_dir.mkdir(parents=True, exist_ok=True)
  max_storage_mb = float(capture_cfg.get("max_storage_mb", 1024))

  raw_cams = cameras if cameras is not None else list(capture_cfg.get("cameras", ["front", "driver"]))
  cam_list = list(dict.fromkeys(str(c).strip().lower() for c in raw_cams if str(c).strip()))
  if not cam_list:
    cam_list = ["front", "driver"]

  duration_sec = max(2.0, float(video_cfg.get("duration_sec", 10)))
  fps = max(2, int(video_cfg.get("fps", 8)))
  width = _even_dim(int(video_cfg.get("width", 640)))
  height = _even_dim(int(video_cfg.get("height", 360)))
  crf = int(video_cfg.get("crf", 28))
  target_count = max(2, int(round(duration_sec * fps)))
  sample_interval = 1.0 / float(fps)

  safe_reason = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in reason.lower())
  ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())

  if mock:
    frames_by_cam = _collect_multi_visionipc_frames(cam_list, target_count, sample_interval, stop_event)
    if not frames_by_cam:
      v4l2_frames = _collect_v4l2_frames(target_count, sample_interval, stop_event)
      if v4l2_frames:
        frames_by_cam[cam_list[0]] = v4l2_frames
      mock_frames_count = min(target_count, max(16, fps * 4))
      for cam in cam_list:
        if not frames_by_cam.get(cam):
          frames_by_cam[cam] = _render_mock_video_frames(cam, safe_reason, mock_frames_count, width, height)
  else:
    with CAMERAD_LEASE.lease(settle_sec=1.5, stop_event=stop_event) as ok:
      if not ok:
        return {}
      frames_by_cam = _collect_multi_visionipc_frames(cam_list, target_count, sample_interval, stop_event)

  if not frames_by_cam:
    log.warning("No frames captured for video clips reason=%s cams=%s", safe_reason, cam_list)
    return {}

  encoded_clips: dict[str, Path] = {}
  jpg_map = paired_jpgs or {}
  for cam in cam_list:
    cam_frames = frames_by_cam.get(cam)
    if not cam_frames:
      continue
    paired_jpg = jpg_map.get(cam)
    if paired_jpg is not None:
      out_path = paired_jpg.with_suffix(".mp4")
    else:
      out_path = output_dir / f"{ts}_{safe_reason}_{cam}.mp4"
    encoded = encode_rgb_frames_to_mp4(cam_frames, out_path, fps=fps, width=width, height=height, crf=crf)
    if encoded is not None:
      encoded_clips[cam] = encoded

  if encoded_clips:
    prune_captures(output_dir, max_storage_mb, retention_days=int(float(capture_cfg.get("retention_days", 0))))
  return encoded_clips


def record_event_clip(
  video_cfg: dict[str, Any],
  capture_cfg: dict[str, Any],
  mock: bool,
  reason: str,
  preferred_camera: str = "front",
  stop_event: threading.Event | None = None,
  paired_jpg_path: Path | None = None,
) -> Path | None:
  """Record a single MP4 event clip paired with its trigger JPEG (wrapper around record_event_clips)."""
  paired_map = {preferred_camera: paired_jpg_path} if paired_jpg_path is not None else None
  clips = record_event_clips(
    video_cfg=video_cfg,
    capture_cfg=capture_cfg,
    mock=mock,
    reason=reason,
    cameras=[preferred_camera],
    stop_event=stop_event,
    paired_jpgs=paired_map,
  )
  return clips.get(preferred_camera)


class DailyVideoBudget:
  """Thread-safe daily cap on LTE video uploads, optionally persisted across restarts."""

  def __init__(self, state_path: Path | None = None) -> None:
    self._lock = threading.Lock()
    self._state_path = state_path
    self._day = time.strftime("%Y-%m-%d", time.localtime())
    self._count = 0
    if self._state_path is not None:
      self._load_locked()

  def _load_locked(self) -> None:
    if self._state_path is None or not self._state_path.is_file():
      return
    try:
      data = json.loads(self._state_path.read_text(encoding="utf-8"))
      if isinstance(data, dict) and str(data.get("day") or "") == self._day:
        self._count = max(0, int(data.get("count", 0)))
    except Exception as exc:
      log.debug("Could not load video budget state from %s: %s", self._state_path, exc)

  def _save_locked(self) -> None:
    if self._state_path is None:
      return
    tmp_name = ""
    try:
      self._state_path.parent.mkdir(parents=True, exist_ok=True)
      payload = json.dumps({"day": self._day, "count": self._count}) + "\n"
      fd, tmp_name = tempfile.mkstemp(dir=str(self._state_path.parent), prefix=".video_budget_")
      with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
      os.replace(tmp_name, self._state_path)
    except Exception as exc:
      log.debug("Could not persist video budget state to %s: %s", self._state_path, exc)
      if tmp_name:
        try:
          os.unlink(tmp_name)
        except OSError:
          pass

  def _roll_day(self) -> None:
    today = time.strftime("%Y-%m-%d", time.localtime())
    if today != self._day:
      self._day = today
      self._count = 0
      self._save_locked()

  def count_today(self) -> int:
    with self._lock:
      self._roll_day()
      return self._count

  def can_upload(self, max_daily: int) -> bool:
    if max_daily <= 0:
      return False
    with self._lock:
      self._roll_day()
      return self._count < max_daily

  def record_upload(self) -> int:
    with self._lock:
      self._roll_day()
      self._count += 1
      self._save_locked()
      return self._count


def should_upload_video(
  video_cfg: dict[str, Any],
  reason: str,
  clip_path: Path,
  budget: DailyVideoBudget,
) -> tuple[bool, str]:
  """Decide whether a recorded MP4 should upload over comma prime LTE."""
  clean_reason = reason.lower()
  if clean_reason == "heartbeat" or clean_reason.startswith("heartbeat"):
    return False, "heartbeat_skip"

  if clean_reason in HIGH_PRIORITY_VIDEO_REASONS:
    if not bool(video_cfg.get("upload_on_high_priority", True)):
      return False, "high_priority_upload_disabled"
  elif clean_reason == "road-motion":
    if not bool(video_cfg.get("upload_on_road_motion", False)):
      return False, "road_motion_local_only"
  elif not bool(video_cfg.get("upload_on_high_priority", True)):
    return False, "upload_disabled"

  if not clip_path.is_file():
    return False, "clip_missing"

  max_bytes = float(video_cfg.get("max_upload_mb", 5.0)) * 1024.0 * 1024.0
  try:
    size = clip_path.stat().st_size
  except OSError:
    return False, "stat_failed"
  if size > max_bytes:
    return False, "exceeds_max_upload_mb"

  max_daily = int(video_cfg.get("max_daily_uploads", 25))
  if not budget.can_upload(max_daily):
    return False, "daily_cap_reached"

  return True, "ok"


def _probe_video_meta(mp4_path: Path) -> tuple[int, int, float]:
  """Probe (width, height, fps) using ffprobe when PyAV is unavailable."""
  ffprobe = shutil.which("ffprobe")
  if not ffprobe:
    ffmpeg = _find_ffmpeg()
    if ffmpeg:
      cand = Path(ffmpeg).with_name("ffprobe")
      if cand.is_file() and os.access(cand, os.X_OK):
        ffprobe = str(cand)
  if not ffprobe:
    return 640, 360, 8.0
  try:
    res = subprocess.run(
      [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,avg_frame_rate",
        "-of",
        "json",
        str(mp4_path),
      ],
      capture_output=True,
      text=True,
      timeout=5,
      check=False,
    )
    if res.returncode != 0:
      return 640, 360, 8.0
    streams = json.loads(res.stdout or "{}").get("streams", [])
    if not streams:
      return 640, 360, 8.0
    st = streams[0]
    w = max(16, int(st.get("width", 640)))
    h = max(16, int(st.get("height", 360)))
    rate_raw = str(st.get("avg_frame_rate") or "8/1")
    if "/" in rate_raw:
      num, den = rate_raw.split("/", 1)
      fps = float(num) / max(1.0, float(den))
    else:
      fps = float(rate_raw)
    return w, h, max(1.0, min(30.0, fps))
  except Exception:
    return 640, 360, 8.0


class VideoClipPlayer:
  """Low-overhead looping player updating a single reusable Raylib RGBA texture in RAM."""

  def __init__(self) -> None:
    self._path: Path | None = None
    self._container: Any = None
    self._frame_iter: Any = None
    self._ffmpeg_proc: subprocess.Popen[bytes] | None = None
    self._dec_w = 320
    self._dec_h = 180
    self._fps = 8.0
    self._max_w = 536
    self._max_h = 186
    self._next_frame_at = 0.0
    self._texture: Any = None

  def _stop_ffmpeg(self) -> None:
    proc = self._ffmpeg_proc
    self._ffmpeg_proc = None
    if proc is None:
      return
    try:
      if proc.stdout is not None:
        proc.stdout.close()
    except Exception:
      pass
    try:
      if proc.poll() is None:
        proc.terminate()
        try:
          proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
          proc.kill()
          proc.wait(timeout=1.0)
    except Exception:
      pass

  def _spawn_ffmpeg(self) -> bool:
    self._stop_ffmpeg()
    ffmpeg = _find_ffmpeg()
    if not ffmpeg or self._path is None:
      return False
    cmd = [
      ffmpeg,
      "-loglevel",
      "error",
      "-i",
      str(self._path),
      "-vf",
      f"scale={self._dec_w}:{self._dec_h},format=rgb24",
      "-f",
      "rawvideo",
      "-pix_fmt",
      "rgb24",
      "pipe:1",
    ]
    try:
      self._ffmpeg_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
      return self._ffmpeg_proc.stdout is not None
    except Exception as exc:
      log.warning("Failed to spawn ffmpeg decoder for %s: %s", self._path, exc)
      self._stop_ffmpeg()
      return False

  def open(self, mp4_path: Path, max_w: int, max_h: int) -> bool:
    self.close()
    if not mp4_path.is_file():
      return False
    self._path = mp4_path
    self._max_w = max(1, int(max_w))
    self._max_h = max(1, int(max_h))
    self._next_frame_at = 0.0
    try:
      import av  # type: ignore[import-not-found]
    except ImportError:
      src_w, src_h, probed_fps = _probe_video_meta(mp4_path)
      fit = min(self._max_w / float(src_w), self._max_h / float(src_h))
      self._dec_w = _even_dim(int(round(src_w * fit)), minimum=16)
      self._dec_h = _even_dim(int(round(src_h * fit)), minimum=16)
      self._fps = max(1.0, min(30.0, probed_fps))
      if not self._spawn_ffmpeg():
        self.close()
        return False
      return True

    try:
      container = av.open(str(mp4_path))
      if not container.streams.video:
        container.close()
        self.close()
        return False
      vstream = container.streams.video[0]
      rate = float(vstream.average_rate) if vstream.average_rate else 8.0
      self._fps = max(1.0, min(30.0, rate))
      self._container = container
      self._frame_iter = container.decode(video=0)
      return True
    except Exception as exc:
      log.warning("Failed to open video clip %s: %s", mp4_path, exc)
      self.close()
      return False

  def _unload_texture(self) -> None:
    if self._texture is not None:
      try:
        import raylib_nb as rl  # type: ignore[import-not-found]
        rl.unload_texture(self._texture)
      except Exception:
        pass
      self._texture = None

  def _reopen_stream(self) -> bool:
    if self._path is None:
      return False
    try:
      import av  # type: ignore[import-not-found]
      if self._container is not None:
        try:
          self._container.close()
        except Exception:
          pass
      container = av.open(str(self._path))
      self._container = container
      self._frame_iter = container.decode(video=0)
      return True
    except Exception:
      return False

  def _upload_rgba_frame(self, rgba_bytes: bytes, w: int, h: int) -> Any:
    import raylib_nb as rl  # type: ignore[import-not-found]

    if w <= 0 or h <= 0:
      return None
    if self._texture is None or int(self._texture.width) != w or int(self._texture.height) != h:
      self._unload_texture()
      blank = rl.gen_image_color(w, h, rl.BLACK)
      tex = rl.load_texture_from_image(blank)
      rl.unload_image(blank)
      try:
        rl.set_texture_filter(tex, rl.TEXTURE_FILTER_BILINEAR)
      except Exception:
        pass
      self._texture = tex
    rl.update_texture(self._texture, rgba_bytes)
    return self._texture

  def _load_pil_texture(self, im: Image.Image) -> Any:
    rgba = im.convert("RGBA")
    resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
    if rgba.width > self._max_w or rgba.height > self._max_h:
      rgba.thumbnail((self._max_w, self._max_h), resample)
    return self._upload_rgba_frame(rgba.tobytes(), rgba.width, rgba.height)

  def _load_frame_texture(self, vframe: Any) -> Any:
    fw, fh = max(1, int(vframe.width)), max(1, int(vframe.height))
    fit = min(1.0, self._max_w / float(fw), self._max_h / float(fh))
    tw = max(1, int(round(fw * fit)))
    th = max(1, int(round(fh * fit)))
    rf = vframe.reformat(width=tw, height=th, format="rgba")
    arr = np.ascontiguousarray(rf.to_ndarray(format="rgba"))
    return self._upload_rgba_frame(arr.tobytes(), int(arr.shape[1]), int(arr.shape[0]))

  def _read_ffmpeg_frame(self) -> Image.Image | None:
    if self._ffmpeg_proc is None or self._ffmpeg_proc.stdout is None:
      return None
    need = self._dec_w * self._dec_h * 3
    buf = self._ffmpeg_proc.stdout.read(need)
    if len(buf) < need:
      if not self._spawn_ffmpeg() or self._ffmpeg_proc is None or self._ffmpeg_proc.stdout is None:
        return None
      buf = self._ffmpeg_proc.stdout.read(need)
      if len(buf) < need:
        return None
    return Image.frombytes("RGB", (self._dec_w, self._dec_h), buf)

  def get_texture(self, now: float) -> Any:
    if self._ffmpeg_proc is not None:
      if self._texture is not None and now < self._next_frame_at:
        return self._texture
      im = self._read_ffmpeg_frame()
      if im is not None:
        updated = self._load_pil_texture(im)
        if updated is not None:
          self._next_frame_at = now + (1.0 / self._fps)
      return self._texture

    if self._container is None or self._frame_iter is None:
      return None
    if self._texture is not None and now < self._next_frame_at:
      return self._texture

    vframe = None
    try:
      vframe = next(self._frame_iter)
    except StopIteration:
      if self._reopen_stream():
        try:
          vframe = next(self._frame_iter)
        except StopIteration:
          vframe = None
    except Exception as exc:
      log.debug("Video decode frame error: %s", exc)
      vframe = None

    if vframe is not None:
      updated = self._load_frame_texture(vframe)
      if updated is not None:
        self._next_frame_at = now + (1.0 / self._fps)
    return self._texture

  def close(self) -> None:
    self._stop_ffmpeg()
    self._unload_texture()
    if self._container is not None:
      try:
        self._container.close()
      except Exception:
        pass
    self._container = None
    self._frame_iter = None
    self._path = None
