"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Prime-friendly event video clip encoding, tiered LTE upload budget, and Gallery playback.
"""

from __future__ import annotations

import io
import json
import logging
import os
import select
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
  _load_pil_font,
  get_vision_stream_map,
  prune_captures,
)

log = logging.getLogger("sentry.video")

HIGH_PRIORITY_VIDEO_REASONS = ("bump", "tilt", "cabin-motion")


def _even_dim(val: int, minimum: int = 64) -> int:
  clamped = max(minimum, int(val))
  return clamped if (clamped % 2 == 0) else (clamped - 1)


def _fit_even_dimensions(
  src_w: int,
  src_h: int,
  max_w: int,
  max_h: int,
  minimum: int = 16,
) -> tuple[int, int]:
  """Fit (src_w, src_h) inside (max_w, max_h) preserving aspect ratio with even pixel dimensions."""
  if src_w <= 0 or src_h <= 0:
    return _even_dim(max_w, minimum=minimum), _even_dim(max_h, minimum=minimum)
  scale = min(max(1, int(max_w)) / float(src_w), max(1, int(max_h)) / float(src_h))
  return (
    _even_dim(int(round(src_w * scale)), minimum=minimum),
    _even_dim(int(round(src_h * scale)), minimum=minimum),
  )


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


def _stop_subprocess(
  proc: subprocess.Popen[Any] | None,
  *,
  term_timeout: float = 2.0,
  kill_timeout: float = 1.0,
  terminate_first: bool = True,
) -> None:
  if proc is None:
    return
  try:
    if proc.poll() is None:
      if terminate_first:
        proc.terminate()
      try:
        proc.wait(timeout=term_timeout)
      except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=kill_timeout)
  except Exception:
    pass


def _read_stderr_file(fh: Any, limit: int = 8192) -> str:
  if fh is None:
    return ""
  try:
    fh.seek(0)
    return fh.read(limit).decode("utf-8", errors="replace").strip()
  except Exception:
    return ""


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
    log.error("ffmpeg is not available; cannot encode %s", output_path)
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
    with tempfile.TemporaryFile(mode="w+b") as stderr_file:
      proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr_file)
      assert proc.stdin is not None
      for arr in frames:
        rgb = arr if (arr.dtype == np.uint8 and arr.ndim == 3 and arr.shape[2] == 3) else np.asarray(arr, dtype=np.uint8)
        if rgb.shape[:2] != (out_h, out_w):
          im = Image.fromarray(rgb, mode="RGB").resize((out_w, out_h), resample)
          rgb = np.asarray(im, dtype=np.uint8)
        proc.stdin.write(np.ascontiguousarray(rgb).tobytes())
      proc.stdin.close()
      proc.stdin = None
      proc.wait(timeout=60)
      if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        err = _read_stderr_file(stderr_file)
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
  """Encode RGB uint8 numpy frames into a compact yuv420p MP4 streaming directly to ffmpeg."""
  if not frames:
    return None
  fps_val = max(1, int(fps))
  first = frames[0]
  if hasattr(first, "ndim") and first.ndim >= 2:
    out_w, out_h = _fit_even_dimensions(int(first.shape[1]), int(first.shape[0]), width, height)
  else:
    out_w = _even_dim(width)
    out_h = _even_dim(height)
  output_path.parent.mkdir(parents=True, exist_ok=True)
  return _encode_rgb_frames_with_ffmpeg(frames, output_path, fps_val, out_w, out_h, crf)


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


def _read_exact(stream: Any, need: int, timeout_sec: float | None = None) -> bytes:
  """Read exactly `need` bytes from a pipe stream, handling partial POSIX reads and optional timeout."""
  if need <= 0:
    return b""
  fd: int | None = None
  if timeout_sec is not None:
    try:
      fd = int(stream.fileno())
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
      fd = None

  chunks: list[bytes] = []
  total = 0
  if fd is not None and timeout_sec is not None:
    deadline = time.monotonic() + max(0.01, float(timeout_sec))
    while total < need:
      remain = deadline - time.monotonic()
      if remain <= 0.0:
        raise TimeoutError("pipe read timed out")
      try:
        ready, _, _ = select.select([fd], [], [], remain)
      except (OSError, ValueError):
        fd = None
        break
      if not ready:
        raise TimeoutError("pipe read timed out")
      chunk = os.read(fd, min(65536, need - total))
      if not chunk:
        break
      chunks.append(chunk)
      total += len(chunk)
    if fd is not None:
      return b"".join(chunks)

  while total < need:
    chunk = stream.read(need - total)
    if not chunk:
      break
    chunks.append(chunk)
    total += len(chunk)
  return b"".join(chunks)


def _extract_yuv420p_frame(buf: Any, max_w: int, max_h: int) -> tuple[int, int, bytes]:
  """Slice a VisionIPC NV12 buffer into compact planar YUV420p bytes with optional 2x subsampling."""
  w, h = int(buf.width), int(buf.height)
  stride, uv_offset = int(buf.stride), int(buf.uv_offset)
  raw = np.frombuffer(buf.data, dtype=np.uint8)
  y_bytes = uv_offset if uv_offset >= stride * h else stride * h
  y_plane = raw[:y_bytes].reshape((-1, stride))[:h, :w]
  uv_rows = h // 2
  uv = raw[uv_offset : uv_offset + stride * uv_rows].reshape((uv_rows, stride))
  u_plane = uv[:, 0:w:2]
  v_plane = uv[:, 1:w:2]

  if (w >= max_w * 2) or (h >= max_h * 2):
    y_out = y_plane[::2, ::2]
    u_out = u_plane[::2, ::2]
    v_out = v_plane[::2, ::2]
  else:
    y_out = y_plane
    u_out = u_plane
    v_out = v_plane

  out_w = int(y_out.shape[1]) & ~1
  out_h = int(y_out.shape[0]) & ~1
  cw, ch = out_w // 2, out_h // 2
  y_c = np.ascontiguousarray(y_out[:out_h, :out_w])
  u_c = np.ascontiguousarray(u_out[:ch, :cw])
  v_c = np.ascontiguousarray(v_out[:ch, :cw])
  return out_w, out_h, y_c.tobytes() + u_c.tobytes() + v_c.tobytes()


_ENCODER_LIVESTREAM_SOCKETS = {
  "front": "livestreamNarrowRoadEncodeData",
  "driver": "livestreamCabinEncodeData",
  "wide": "livestreamWideRoadEncodeData",
}
_V4L2_BUF_FLAG_KEYFRAME = 0x8


def _mpegts_crc32(data: bytes) -> int:
  crc = 0xFFFFFFFF
  for byte in data:
    crc ^= byte << 24
    for _ in range(8):
      if crc & 0x80000000:
        crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
      else:
        crc = (crc << 1) & 0xFFFFFFFF
  return crc


def _build_static_psi_payload(section: bytes) -> bytes:
  crc = _mpegts_crc32(section).to_bytes(4, "big")
  body = b"\x00" + section + crc
  return body + (b"\xff" * (184 - len(body)))


# PAT: PID 0x0000 -> program 1 -> PMT PID 0x1000
_PAT_PAYLOAD_PADDED = _build_static_psi_payload(
  bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xF0, 0x00])
)
# PMT: PID 0x1000 -> stream_type 0x1B (H.264) on PID 0x0100
_PMT_PAYLOAD_PADDED = _build_static_psi_payload(
  bytes([
    0x02, 0xB0, 0x12, 0x00, 0x01, 0xC1, 0x00, 0x00,
    0xE1, 0x00, 0xF0, 0x00,
    0x1B, 0xE1, 0x00, 0xF0, 0x00,
  ])
)


class _MpegTsH264Writer:
  """Minimal pure-Python Annex-B H.264 -> MPEG-TS (188-byte packet) writer for comma-deps-ffmpeg."""

  def __init__(self, fh: Any, fps: int = 20) -> None:
    self._fh = fh
    self._pts_step = max(1, 90000 // max(1, int(fps)))
    self._pts = 0
    self._cc_pat = 0
    self._cc_pmt = 0
    self._cc_vid = 0
    self._wrote_tables = False

  def _write_pat_pmt(self) -> None:
    pat_hdr = bytes([0x47, 0x40, 0x00, 0x10 | (self._cc_pat & 0x0F)])
    self._cc_pat = (self._cc_pat + 1) & 0x0F
    self._fh.write(pat_hdr + _PAT_PAYLOAD_PADDED)

    pmt_hdr = bytes([0x47, 0x50, 0x00, 0x10 | (self._cc_pmt & 0x0F)])
    self._cc_pmt = (self._cc_pmt + 1) & 0x0F
    self._fh.write(pmt_hdr + _PMT_PAYLOAD_PADDED)

  @staticmethod
  def _encode_pts(pts: int) -> bytes:
    p = pts & ((1 << 33) - 1)
    return bytes([
      0x21 | ((p >> 29) & 0x0E),
      (p >> 22) & 0xFF,
      0x01 | ((p >> 14) & 0xFE),
      (p >> 7) & 0xFF,
      0x01 | ((p << 1) & 0xFE),
    ])

  def write_frame(self, annex_b: bytes, is_keyframe: bool = False) -> None:
    if not annex_b:
      return
    if not self._wrote_tables or is_keyframe:
      self._write_pat_pmt()
      self._wrote_tables = True
    pes = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + self._encode_pts(self._pts) + annex_b
    self._pts += self._pts_step
    pos = 0
    total = len(pes)
    first = True
    while pos < total:
      chunk = pes[pos : pos + 184]
      pos += len(chunk)
      pusi = 0x40 if first else 0x00
      first = False
      cc = self._cc_vid & 0x0F
      self._cc_vid = (self._cc_vid + 1) & 0x0F
      if len(chunk) == 184:
        self._fh.write(bytes([0x47, pusi | 0x01, 0x00, 0x10 | cc]) + chunk)
      else:
        pad_total = 184 - len(chunk)
        if pad_total == 1:
          af = b"\x00"
        else:
          af = bytes([pad_total - 1, 0x00]) + (b"\xff" * (pad_total - 2))
        self._fh.write(bytes([0x47, pusi | 0x01, 0x00, 0x30 | cc]) + af + chunk)


def _remux_ts_to_mp4(ts_path: Path, output_path: Path) -> Path | None:
  """Remux an MPEG-TS H.264 stream into a faststart MP4 with zero re-encoding."""
  ffmpeg = _find_ffmpeg()
  if not ffmpeg:
    log.error("ffmpeg is not available; cannot remux %s", ts_path)
    return None
  if not ts_path.is_file() or ts_path.stat().st_size == 0:
    return None

  output_path.parent.mkdir(parents=True, exist_ok=True)
  tmp_path = output_path.with_suffix(".mp4.tmp")
  cmd = [
    ffmpeg,
    "-y",
    "-loglevel",
    "error",
    "-f",
    "mpegts",
    "-i",
    str(ts_path),
    "-c",
    "copy",
    "-movflags",
    "+faststart",
    "-f",
    "mp4",
    str(tmp_path),
  ]
  try:
    with tempfile.TemporaryFile(mode="w+b") as stderr_file:
      proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr_file, timeout=30, check=False)
      if proc.returncode != 0 or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
        err = _read_stderr_file(stderr_file)
        log.error("ffmpeg MPEG-TS remux failed (rc=%d): %s", proc.returncode, err)
        tmp_path.unlink(missing_ok=True)
        return None
    os.replace(tmp_path, output_path)
    log.info("Remuxed hardware H.264 TS -> %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024.0)
    return output_path
  except Exception as exc:
    log.error("ffmpeg MPEG-TS remux error for %s: %s", output_path, exc)
    try:
      tmp_path.unlink(missing_ok=True)
    except OSError:
      pass
    return None


def _collect_encoderd_ts(
  cameras: list[str],
  output_dir: Path,
  jpg_map: dict[str, Path],
  ts: str,
  safe_reason: str,
  duration_sec: float,
  bitrate_bps: int,
  stop_event: threading.Event | None,
  encoderd_bin: Path | None = None,
  connect_timeout_sec: float = 12.0,
) -> dict[str, tuple[Path, Path, int]]:
  """Capture hardware-encoded H.264 streams via openpilot's `encoderd --stream` into MPEG-TS on output_dir.

  Returns mapping cam -> (tmp_ts_path, final_mp4_path, frame_count). Zero /tmp usage.
  """
  from tools.sentry.power import terminate_process_group

  enc_path = encoderd_bin if encoderd_bin is not None else Path(__file__).resolve().parents[2] / "openpilot" / "system" / "loggerd" / "encoderd"
  if not enc_path.is_file():
    return {}

  cam_sockets = [(cam, _ENCODER_LIVESTREAM_SOCKETS[cam]) for cam in cameras if cam in _ENCODER_LIVESTREAM_SOCKETS]
  if not cam_sockets:
    return {}

  try:
    import openpilot.cereal.messaging as messaging  # type: ignore[import-not-found]
  except Exception as exc:
    log.debug("cereal messaging unavailable for encoderd path: %s", exc)
    return {}

  # Subscribe BEFORE spawning encoderd so we do not miss the opening keyframe.
  sockets: dict[str, Any] = {}
  for cam, sock_name in cam_sockets:
    try:
      sockets[cam] = messaging.sub_sock(sock_name, conflate=False)
    except Exception as exc:
      log.debug("Could not subscribe to %s: %s", sock_name, exc)
  if not sockets:
    return {}

  env = dict(os.environ)
  repo_root = str(Path(__file__).resolve().parents[2])
  existing_pp = env.get("PYTHONPATH", "")
  env["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root
  target_bitrate = max(250_000, int(bitrate_bps))
  env["STREAM_BITRATE"] = str(target_bitrate)

  # encoderd.cc overrides STREAM_BITRATE on every frame if LivestreamEncoderBitrate is non-empty.
  params_obj: Any = None
  prev_bitrate: Any = None
  bitrate_overridden = False
  try:
    from openpilot.common.params import Params  # type: ignore[import-not-found]
    params_obj = Params()
    prev_bitrate = params_obj.get("LivestreamEncoderBitrate")
    params_obj.put("LivestreamEncoderBitrate", int(target_bitrate))
    bitrate_overridden = True
  except Exception as exc:
    log.debug("Could not override LivestreamEncoderBitrate param: %s", exc)

  enc_proc: subprocess.Popen[bytes] | None = None
  early_exit_logged = False
  handles: dict[str, Any] = {}
  writers: dict[str, _MpegTsH264Writer] = {}
  tmp_paths: dict[str, Path] = {}
  final_paths: dict[str, Path] = {}
  counts: dict[str, int] = {cam: 0 for cam in sockets}
  saw_keyframe: dict[str, bool] = {cam: False for cam in sockets}

  output_dir.mkdir(parents=True, exist_ok=True)
  target_frames = max(2, int(round(duration_sec * 20.0)))
  first_frame_at: float | None = None
  start_t = time.monotonic()
  connect_deadline = start_t + max(1.0, float(connect_timeout_sec))
  overall_deadline = start_t + max(5.0, float(connect_timeout_sec) + duration_sec + 6.0)

  with tempfile.TemporaryFile(mode="w+b") as stderr_file:
    try:
      enc_proc = subprocess.Popen(
        [str(enc_path), "--stream"],
        cwd=str(enc_path.parent),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        start_new_session=True,
      )
      while time.monotonic() < overall_deadline:
        if stop_event is not None and stop_event.is_set():
          break
        if enc_proc.poll() is not None:
          err_text = _read_stderr_file(stderr_file)
          if err_text:
            log.warning("sentry-encoderd exited early (rc=%s): %s", enc_proc.returncode, err_text)
          else:
            log.warning("sentry-encoderd exited early (rc=%s)", enc_proc.returncode)
          early_exit_logged = True
          break
        if first_frame_at is None and time.monotonic() >= connect_deadline:
          log.warning("Timed out waiting %.1fs for first encoderd H.264 frame", connect_timeout_sec)
          break
        if first_frame_at is not None and time.monotonic() >= (first_frame_at + duration_sec + 4.0):
          break
        if all(counts[c] >= target_frames for c in sockets):
          break

        got_any = False
        for cam, sock in sockets.items():
          if counts[cam] >= target_frames:
            continue
          try:
            msgs = messaging.drain_sock(sock)
          except Exception:
            continue
          for msg in msgs:
            try:
              edat = getattr(msg, msg.which())
              header = bytes(edat.header or b"")
              data = bytes(edat.data or b"")
              flags = int(getattr(edat.idx, "flags", 0))
            except Exception:
              continue
            if not data and not header:
              continue
            got_any = True
            # v4l_encoder.cc attaches cached SPS/PPS header to every published frame; trust only the keyframe flag.
            is_kf = bool(flags & _V4L2_BUF_FLAG_KEYFRAME)
            if not saw_keyframe[cam]:
              if not is_kf:
                continue
              saw_keyframe[cam] = True
              paired_jpg = jpg_map.get(cam)
              out_path = paired_jpg.with_suffix(".mp4") if paired_jpg is not None else output_dir / f"{ts}_{safe_reason}_{cam}.mp4"
              tmp_ts = out_path.with_suffix(".ts.tmp")
              fh = tmp_ts.open("wb")
              handles[cam] = fh
              writers[cam] = _MpegTsH264Writer(fh, fps=20)
              tmp_paths[cam] = tmp_ts
              final_paths[cam] = out_path
              if first_frame_at is None:
                first_frame_at = time.monotonic()
            payload = (header + data) if is_kf else data
            if not payload:
              continue
            writers[cam].write_frame(payload, is_keyframe=is_kf)
            counts[cam] += 1
            if counts[cam] >= target_frames:
              break

        if not got_any:
          if stop_event is not None:
            stop_event.wait(0.02)
          else:
            time.sleep(0.02)
    finally:
      terminate_process_group(enc_proc, "sentry-encoderd", term_timeout=3.0, kill_timeout=1.0)
      if not early_exit_logged and enc_proc is not None and enc_proc.returncode not in (None, 0) and not any(counts.values()):
        err_text = _read_stderr_file(stderr_file)
        if err_text:
          log.warning("sentry-encoderd failed (rc=%s): %s", enc_proc.returncode, err_text)
      if bitrate_overridden and params_obj is not None:
        try:
          if prev_bitrate is None:
            params_obj.remove("LivestreamEncoderBitrate")
          else:
            params_obj.put("LivestreamEncoderBitrate", int(prev_bitrate))
        except Exception as exc:
          log.debug("Could not restore LivestreamEncoderBitrate param: %s", exc)
      for fh in handles.values():
        try:
          fh.flush()
          fh.close()
        except Exception:
          pass

  result: dict[str, tuple[Path, Path, int]] = {}
  for cam, tmp_ts in tmp_paths.items():
    if counts.get(cam, 0) > 0 and tmp_ts.is_file() and tmp_ts.stat().st_size > 0:
      result[cam] = (tmp_ts, final_paths[cam], counts[cam])
    else:
      try:
        tmp_ts.unlink(missing_ok=True)
      except OSError:
        pass
  return result


def _record_clips_with_piped_ffmpeg(
  cameras: list[str],
  output_dir: Path,
  jpg_map: dict[str, Path],
  ts: str,
  safe_reason: str,
  duration_sec: float,
  fps: int,
  width: int,
  height: int,
  crf: int,
  stop_event: threading.Event | None,
  connect_timeout_sec: float = 10.0,
) -> dict[str, Path]:
  """AGNOS fallback when encoderd is unavailable: pipe subsampled YUV420p directly to ffmpeg (zero /tmp)."""
  ffmpeg = _find_ffmpeg()
  if not ffmpeg:
    log.error("ffmpeg is not available; cannot record clips")
    return {}
  try:
    from msgq.visionipc import VisionIpcClient  # type: ignore[import-not-found]
    stream_map = get_vision_stream_map()
  except Exception:
    return {}

  clients: dict[str, Any] = {}
  connect_deadline = time.monotonic() + max(0.5, float(connect_timeout_sec))
  while time.monotonic() < connect_deadline:
    if stop_event is not None and stop_event.is_set():
      return {}
    try:
      available = VisionIpcClient.available_streams("camerad", False)
    except Exception:
      available = []
    for cam in cameras:
      if cam in clients:
        continue
      sid = stream_map.get(cam)
      if sid is None or sid not in available:
        continue
      try:
        client = VisionIpcClient("camerad", sid, True)
        if client.connect(False):
          clients[cam] = client
      except Exception:
        continue
    if len(clients) >= len(cameras) or (clients and time.monotonic() + 1.0 >= connect_deadline):
      break
    if stop_event is not None:
      stop_event.wait(0.25)
    else:
      time.sleep(0.25)

  if not clients:
    return {}

  target_count = max(2, int(round(duration_sec * fps)))
  sample_interval = 1.0 / float(max(1, fps))
  procs: dict[str, subprocess.Popen[bytes]] = {}
  stderr_files: dict[str, Any] = {}
  tmp_paths: dict[str, Path] = {}
  final_paths: dict[str, Path] = {}
  dims: dict[str, tuple[int, int]] = {}
  counts: dict[str, int] = {cam: 0 for cam in clients}
  failed_cams: set[str] = set()
  next_at: dict[str, float] = {cam: 0.0 for cam in clients}
  first_frame_at: float | None = None
  overall_deadline = time.monotonic() + max(5.0, float(connect_timeout_sec) + duration_sec + 6.0)

  try:
    while time.monotonic() < overall_deadline:
      if stop_event is not None and stop_event.is_set():
        break
      if all((counts[c] >= target_count or c in failed_cams) for c in clients):
        break
      if first_frame_at is not None and time.monotonic() >= (first_frame_at + duration_sec + 4.0):
        break
      got_any = False
      for cam, client in clients.items():
        if counts[cam] >= target_count or cam in failed_cams:
          continue
        try:
          buf = client.recv(100)
        except Exception:
          continue
        if buf is None:
          continue
        got_any = True
        cur_t = time.monotonic()
        if first_frame_at is None:
          first_frame_at = cur_t
          for c_name in clients:
            next_at[c_name] = cur_t
        if cur_t >= next_at[cam]:
          try:
            fw, fh, payload = _extract_yuv420p_frame(buf, max_w=width, max_h=height)
            if cam not in procs:
              out_w, out_h = _fit_even_dimensions(fw, fh, width, height)
              paired_jpg = jpg_map.get(cam)
              out_path = paired_jpg.with_suffix(".mp4") if paired_jpg is not None else output_dir / f"{ts}_{safe_reason}_{cam}.mp4"
              tmp_path = out_path.with_suffix(".mp4.tmp")
              vf = f"scale={out_w}:{out_h}" if (fw != out_w or fh != out_h) else "null"
              cmd = [
                ffmpeg, "-y", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{fw}x{fh}", "-r", str(max(1, fps)), "-i", "pipe:0",
                "-vf", vf, "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(int(crf)),
                "-threads", "2", "-movflags", "+faststart", "-f", "mp4", str(tmp_path),
              ]
              err_f = tempfile.TemporaryFile(mode="w+b")
              stderr_files[cam] = err_f
              procs[cam] = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err_f)
              tmp_paths[cam] = tmp_path
              final_paths[cam] = out_path
              dims[cam] = (fw, fh)
            elif dims[cam] != (fw, fh):
              continue
            stdin = procs[cam].stdin
            if stdin is not None:
              stdin.write(payload)
              counts[cam] += 1
          except (BrokenPipeError, OSError, Exception) as exc:
            log.warning("Piped ffmpeg write failed for %s: %s", cam, exc)
            failed_cams.add(cam)
            dead_proc = procs.get(cam)
            if dead_proc is not None:
              try:
                if dead_proc.stdin is not None:
                  dead_proc.stdin.close()
              except Exception:
                pass
              _stop_subprocess(dead_proc, term_timeout=2.0, kill_timeout=2.0)
          next_at[cam] = cur_t + sample_interval
      if not got_any:
        if stop_event is not None:
          stop_event.wait(0.02)
        else:
          time.sleep(0.02)
  finally:
    encoded: dict[str, Path] = {}
    for cam, proc in procs.items():
      tmp_path = tmp_paths[cam]
      out_path = final_paths[cam]
      try:
        if proc.stdin is not None:
          proc.stdin.close()
      except Exception:
        pass
      _stop_subprocess(proc, term_timeout=15.0, kill_timeout=3.0, terminate_first=False)
      err_f = stderr_files.get(cam)
      if cam not in failed_cams and proc.returncode == 0 and counts.get(cam, 0) > 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
        os.replace(tmp_path, out_path)
        log.info("Encoded %d frame(s) -> %s (piped ffmpeg fallback, %.1f KB)", counts[cam], out_path.name, out_path.stat().st_size / 1024.0)
        encoded[cam] = out_path
      else:
        err_text = _read_stderr_file(err_f)
        if err_text:
          log.warning("Piped ffmpeg failed for %s (rc=%s): %s", cam, proc.returncode, err_text)
        try:
          tmp_path.unlink(missing_ok=True)
        except OSError:
          pass
    for err_f in stderr_files.values():
      try:
        err_f.close()
      except Exception:
        pass
  return encoded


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

  duration_sec = max(2.0, float(video_cfg.get("duration_sec", 30)))
  fps = max(2, int(video_cfg.get("fps", 20)))
  width = _even_dim(int(video_cfg.get("width", 640)))
  height = _even_dim(int(video_cfg.get("height", 360)))
  crf = int(video_cfg.get("crf", 28))
  target_count = max(2, int(round(duration_sec * fps)))

  safe_reason = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in reason.lower())
  ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())

  encoded_clips: dict[str, Path] = {}
  jpg_map = paired_jpgs or {}

  if mock:
    mock_frames_count = min(target_count, max(16, fps * 4))
    for cam in cam_list:
      cam_frames = _render_mock_video_frames(cam, safe_reason, mock_frames_count, width, height)
      paired_jpg = jpg_map.get(cam)
      out_path = paired_jpg.with_suffix(".mp4") if paired_jpg is not None else output_dir / f"{ts}_{safe_reason}_{cam}.mp4"
      encoded = encode_rgb_frames_to_mp4(cam_frames, out_path, fps=fps, width=width, height=height, crf=crf)
      if encoded is not None:
        encoded_clips[cam] = encoded
  else:
    bitrate_bps = int(video_cfg.get("bitrate_bps", 1_000_000))
    raw_ts: dict[str, tuple[Path, Path, int]] = {}
    with CAMERAD_LEASE.lease(settle_sec=1.5, stop_event=stop_event) as ok:
      if not ok:
        return {}
      raw_ts = _collect_encoderd_ts(
        cam_list,
        output_dir=output_dir,
        jpg_map=jpg_map,
        ts=ts,
        safe_reason=safe_reason,
        duration_sec=duration_sec,
        bitrate_bps=bitrate_bps,
        stop_event=stop_event,
      )
      if not raw_ts:
        log.info("encoderd --stream unavailable or empty; falling back to piped ffmpeg")
        encoded_clips = _record_clips_with_piped_ffmpeg(
          cam_list,
          output_dir=output_dir,
          jpg_map=jpg_map,
          ts=ts,
          safe_reason=safe_reason,
          duration_sec=duration_sec,
          fps=fps,
          width=width,
          height=height,
          crf=crf,
          stop_event=stop_event,
        )
    if raw_ts:
      try:
        for cam in cam_list:
          entry = raw_ts.get(cam)
          if entry is None:
            continue
          tmp_ts, out_path, _nframes = entry
          remuxed = _remux_ts_to_mp4(tmp_ts, out_path)
          if remuxed is not None:
            encoded_clips[cam] = remuxed
      finally:
        for tmp_ts, _, _ in raw_ts.values():
          try:
            tmp_ts.unlink(missing_ok=True)
          except OSError:
            pass

  if encoded_clips:
    prune_captures(output_dir, max_storage_mb, retention_days=int(float(capture_cfg.get("retention_days", 0))))
  return encoded_clips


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

  max_bytes = float(video_cfg.get("max_upload_mb", 10.0)) * 1024.0 * 1024.0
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


def transcode_compact_clip(
  src_mp4: Path,
  dst_mp4: Path,
  *,
  max_duration_sec: float = 12.0,
  width: int = 400,
  height: int = 224,
  fps: int = 6,
  crf: int = 32,
  maxrate_kbps: int = 100,
  timeout_sec: float = 45.0,
) -> Path | None:
  """Transcode a lightweight H.264 MP4 preview suitable for slow/throttled LTE (~85 kbps)."""
  if not src_mp4.is_file():
    return None
  ffmpeg = _find_ffmpeg()
  if not ffmpeg:
    return None
  dst_mp4.parent.mkdir(parents=True, exist_ok=True)
  # Note: AGNOS comma-deps-ffmpeg omits the `fps` filter inside -vf; use -r <fps> and -nostdin.
  cmd = [
    ffmpeg,
    "-nostdin",
    "-y",
    "-v",
    "error",
    "-t",
    f"{max(1.0, float(max_duration_sec)):.1f}",
    "-i",
    str(src_mp4),
    "-vf",
    f"scale={int(width)}:{int(height)}",
    "-r",
    str(max(1, int(fps))),
    "-c:v",
    "libx264",
    "-preset",
    "ultrafast",
    "-crf",
    str(int(crf)),
    "-maxrate",
    f"{max(64, int(maxrate_kbps))}k",
    "-bufsize",
    f"{max(128, int(maxrate_kbps) * 2)}k",
    "-pix_fmt",
    "yuv420p",
    "-an",
    "-movflags",
    "+faststart",
    str(dst_mp4),
  ]
  with tempfile.TemporaryFile(mode="w+b") as stderr_file:
    try:
      res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        timeout=timeout_sec,
        check=False,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      log.warning("Compact clip transcode failed for %s: %s", src_mp4.name, exc)
      try:
        dst_mp4.unlink(missing_ok=True)
      except OSError:
        pass
      return None
    if res.returncode != 0 or not dst_mp4.is_file() or dst_mp4.stat().st_size <= 0:
      err_text = _read_stderr_file(stderr_file)
      if err_text:
        log.warning("Compact clip transcode failed (rc=%s) for %s: %s", res.returncode, src_mp4.name, err_text)
      else:
        log.warning("Compact clip transcode failed (rc=%s) for %s", res.returncode, src_mp4.name)
      try:
        dst_mp4.unlink(missing_ok=True)
      except OSError:
        pass
      return None
  log.info("Transcoded compact clip -> %s (%.1f KB)", dst_mp4.name, dst_mp4.stat().st_size / 1024.0)
  return dst_mp4


class VideoClipPlayer:
  """Looping ffmpeg-backed MP4 player updating a single reusable Raylib RGBA texture in RAM."""

  def __init__(self) -> None:
    self._path: Path | None = None
    self._ffmpeg_proc: subprocess.Popen[bytes] | None = None
    self._dec_w = 320
    self._dec_h = 180
    self._fps = 8.0
    self._src_fps = 8.0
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
    _stop_subprocess(proc, term_timeout=2.0, kill_timeout=1.0)

  def _spawn_ffmpeg(self) -> bool:
    self._stop_ffmpeg()
    ffmpeg = _find_ffmpeg()
    if not ffmpeg or self._path is None:
      return False
    vf = f"scale={self._dec_w}:{self._dec_h},format=rgba"
    cmd = [
      ffmpeg,
      "-loglevel",
      "error",
      "-i",
      str(self._path),
    ]
    # comma-deps-ffmpeg omits the fps= avfilter; throttle playback framerate via output -r instead.
    if self._src_fps > 12.0:
      cmd.extend(["-r", f"{self._fps:.2f}"])
    cmd.extend([
      "-vf",
      vf,
      "-f",
      "rawvideo",
      "-pix_fmt",
      "rgba",
      "pipe:1",
    ])
    try:
      self._ffmpeg_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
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
    src_w, src_h, probed_fps = _probe_video_meta(mp4_path)
    self._dec_w, self._dec_h = _fit_even_dimensions(src_w, src_h, self._max_w, self._max_h, minimum=16)
    self._src_fps = max(1.0, min(30.0, probed_fps))
    self._fps = min(self._src_fps, 12.0)
    if not self._spawn_ffmpeg():
      self.close()
      return False
    return True

  def _unload_texture(self) -> None:
    if self._texture is not None:
      try:
        import raylib_nb as rl  # type: ignore[import-not-found]
        rl.unload_texture(self._texture)
      except Exception:
        pass
      self._texture = None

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

  def _read_ffmpeg_frame(self) -> bytes | None:
    if self._ffmpeg_proc is None or self._ffmpeg_proc.stdout is None:
      return None
    need = self._dec_w * self._dec_h * 4
    try:
      buf = _read_exact(self._ffmpeg_proc.stdout, need, timeout_sec=1.5)
      if len(buf) < need:
        if not self._spawn_ffmpeg() or self._ffmpeg_proc is None or self._ffmpeg_proc.stdout is None:
          return None
        buf = _read_exact(self._ffmpeg_proc.stdout, need, timeout_sec=1.5)
        if len(buf) < need:
          return None
      return buf
    except TimeoutError:
      log.warning("ffmpeg decoder stalled on %s; stopping playback", self._path)
      self._stop_ffmpeg()
      return None

  def get_texture(self, now: float) -> Any:
    if self._ffmpeg_proc is None:
      return None
    if self._texture is not None and now < self._next_frame_at:
      return self._texture
    raw_rgba = self._read_ffmpeg_frame()
    if raw_rgba is not None:
      updated = self._upload_rgba_frame(raw_rgba, self._dec_w, self._dec_h)
      if updated is not None:
        self._next_frame_at = now + (1.0 / self._fps)
    return self._texture

  def close(self) -> None:
    self._stop_ffmpeg()
    self._unload_texture()
    self._path = None
