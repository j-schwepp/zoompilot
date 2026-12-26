"""Camera capture (AGNOS camerad/snapshot or mock Pillow frames) and storage pruning."""

from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("sentry.capture")

_CAPTURE_NAME_RE = re.compile(r"^(\d{8})_(\d{6})_([a-zA-Z0-9-]+)_([a-zA-Z0-9-]+)$")

CAMERA_STREAMS = {
  "front": "narrowRoadCameraState",
  "driver": "cabinCameraState",
  "wide": "wideRoadCameraState",
}


def get_vision_stream_map() -> dict[str, int]:
  """Return mapping from camera role name to cereal VisionStreamType integer ID."""
  from openpilot.cereal.visionipc import VisionStreamType  # type: ignore[import-not-found]
  return {
    "front": int(VisionStreamType.VISION_STREAM_NARROW_ROAD),
    "driver": int(VisionStreamType.VISION_STREAM_CABIN),
    "wide": int(VisionStreamType.VISION_STREAM_WIDE_ROAD),
  }


class CameradLeaseManager:
  """Thread-safe, reference-counted owner of the single AGNOS camerad subprocess."""

  def __init__(self, camerad_bin: Path | None = None):
    self._lock = threading.Lock()
    self._refcount = 0
    self._proc: subprocess.Popen[bytes] | None = None
    self._started_at = 0.0
    self._default_bin = camerad_bin

  def _resolve_bin(self, override: Path | None) -> Path:
    if override is not None:
      return override
    if self._default_bin is not None:
      return self._default_bin
    return Path(__file__).resolve().parents[2] / "openpilot" / "system" / "camerad" / "camerad"

  @staticmethod
  def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
      proc.terminate()
      try:
        proc.wait(timeout=5)
      except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3)

  @contextmanager
  def lease(
    self,
    camerad_bin: Path | None = None,
    settle_sec: float = 0.0,
    stop_event: threading.Event | None = None,
  ) -> Iterator[bool]:
    acquired = False
    started_at = 0.0
    try:
      with self._lock:
        if self._proc is None or self._proc.poll() is not None:
          bin_path = self._resolve_bin(camerad_bin)
          if not bin_path.is_file():
            log.warning("camerad binary not found at %s; skipping camera lease", bin_path)
            self._proc = None
            acquired = False
          else:
            self._proc = subprocess.Popen(
              [str(bin_path)],
              cwd=str(bin_path.parent),
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              start_new_session=True,
            )
            self._started_at = time.monotonic()
            self._refcount += 1
            started_at = self._started_at
            acquired = True
        else:
          self._refcount += 1
          started_at = self._started_at
          acquired = True

      if not acquired:
        yield False
        return

      if settle_sec > 0.0:
        remain = max(0.0, float(settle_sec) - (time.monotonic() - started_at))
        if remain > 0.0:
          if stop_event is not None:
            if stop_event.wait(remain):
              yield False
              return
          else:
            time.sleep(remain)

      yield True
    finally:
      if acquired:
        proc_to_stop: subprocess.Popen[bytes] | None = None
        with self._lock:
          self._refcount = max(0, self._refcount - 1)
          if self._refcount == 0 and self._proc is not None:
            proc_to_stop = self._proc
            self._proc = None
        if proc_to_stop is not None:
          self._terminate_proc(proc_to_stop)
          try:
            from tools.sentry.power import disable_ir_leds
            disable_ir_leds(mock=False)
          except Exception:
            pass


CAMERAD_LEASE = CameradLeaseManager()


def list_captures(output_dir: Path) -> list[Path]:
  """Return capture JPEGs sorted newest-first."""
  if not output_dir.is_dir():
    return []
  entries: list[tuple[float, str, Path]] = []
  for p in output_dir.iterdir():
    if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg"):
      try:
        entries.append((p.stat().st_mtime, p.name, p))
      except OSError:
        continue
  entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
  return [item[2] for item in entries]


_CAMERA_LABELS = {
  "front": "FRONT CAM",
  "driver": "CABIN CAM",
  "cabin": "CABIN CAM",
  "wide": "WIDE CAM",
}


def parse_capture_parts(path: Path) -> tuple[str, str]:
  """Return (headline, 'YYYY-MM-DD HH:MM:SS') for standard capture filenames, or (stem, '')."""
  match = _CAPTURE_NAME_RE.match(path.stem)
  if not match:
    return path.stem, ""
  yyyymmdd, hhmmss, reason, cam = match.groups()
  date_str = f"{yyyymmdd[0:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
  time_str = f"{hhmmss[0:2]}:{hhmmss[2:4]}:{hhmmss[4:6]}"
  cam_label = _CAMERA_LABELS.get(cam.lower(), f"{cam.upper()} CAM")
  reason_label = reason.replace("-", " ").upper()
  return f"{cam_label} | {reason_label}", f"{date_str} {time_str}"


def parse_capture_meta(path: Path) -> str:
  """Format standard capture filename into a concise gallery caption."""
  headline, ts_str = parse_capture_parts(path)
  if not ts_str:
    return headline
  return f"{headline} | {ts_str}"


def count_captures(output_dir: Path) -> int:
  return len(list_captures(output_dir))


def find_paired_video(jpg_path: Path) -> Path | None:
  """Return paired .mp4 clip sharing the same stem as jpg_path, if present."""
  cand = jpg_path.with_suffix(".mp4")
  return cand if cand.is_file() else None


def primary_camera_for_reason(reason: str, available: list[str]) -> str:
  """Return the primary (trigger) camera for an event reason."""
  clean = str(reason or "").lower().strip()
  preferred = "driver" if clean in ("cabin-motion", "cabin_motion") else "front"
  if preferred in available:
    return preferred
  return available[0] if available else preferred


@dataclass
class CaptureEvent:
  """One Ring-style Sentry event grouping primary and linked camera photos/videos."""

  event_id: str
  reason: str
  timestamp_str: str
  primary_camera: str
  cameras: list[str] = field(default_factory=list)
  photos: dict[str, Path] = field(default_factory=dict)
  videos: dict[str, Path] = field(default_factory=dict)
  sort_mtime: float = 0.0

  def is_linked(self, cam: str) -> bool:
    return cam != self.primary_camera

  def camera_label(self, cam: str) -> str:
    return _CAMERA_LABELS.get(cam.lower(), f"{cam.upper()} CAM")

  def headline(self, cam: str) -> str:
    suffix = " (LINKED)" if self.is_linked(cam) else ""
    reason_label = self.reason.replace("-", " ").upper()
    return f"{self.camera_label(cam)}{suffix} | {reason_label}"

  def all_files(self) -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for mapping in (self.photos, self.videos):
      for p in mapping.values():
        if p not in seen and p.is_file():
          seen.add(p)
          out.append(p)
    return out


def list_capture_events(output_dir: Path) -> list[CaptureEvent]:
  """Group capture JPEGs and MP4s by timestamp+reason event, newest-first."""
  if not output_dir.is_dir():
    return []
  grouped: dict[str, dict[str, Any]] = {}
  for p in output_dir.iterdir():
    if not p.is_file():
      continue
    ext = p.suffix.lower()
    if ext not in (".jpg", ".jpeg", ".mp4"):
      continue
    try:
      mtime = p.stat().st_mtime
    except OSError:
      continue
    match = _CAPTURE_NAME_RE.match(p.stem)
    if match:
      yyyymmdd, hhmmss, reason, cam_raw = match.groups()
      event_id = f"{yyyymmdd}_{hhmmss}_{reason}"
      ts_str = f"{yyyymmdd[0:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]} {hhmmss[0:2]}:{hhmmss[2:4]}:{hhmmss[4:6]}"
      cam = cam_raw.lower()
    else:
      event_id = p.stem
      reason = p.stem
      ts_str = ""
      cam = "front"

    bucket = grouped.get(event_id)
    if bucket is None:
      bucket = {
        "reason": reason,
        "timestamp_str": ts_str,
        "photos": {},
        "videos": {},
        "sort_mtime": mtime,
      }
      grouped[event_id] = bucket
    else:
      bucket["sort_mtime"] = max(bucket["sort_mtime"], mtime)

    if ext == ".mp4":
      bucket["videos"][cam] = p
    else:
      bucket["photos"][cam] = p

  events: list[CaptureEvent] = []
  for event_id, bucket in grouped.items():
    cam_set = sorted(set(bucket["photos"].keys()) | set(bucket["videos"].keys()))
    if not cam_set:
      continue
    primary = primary_camera_for_reason(bucket["reason"], cam_set)
    ordered = [primary] + [c for c in cam_set if c != primary]
    events.append(
      CaptureEvent(
        event_id=event_id,
        reason=bucket["reason"],
        timestamp_str=bucket["timestamp_str"],
        primary_camera=primary,
        cameras=ordered,
        photos=bucket["photos"],
        videos=bucket["videos"],
        sort_mtime=bucket["sort_mtime"],
      )
    )

  events.sort(key=lambda ev: (event_timestamp_epoch(ev), ev.event_id), reverse=True)
  return events


def count_capture_events(output_dir: Path) -> int:
  return len(list_capture_events(output_dir))


@dataclass(frozen=True)
class DeleteRetentionStop:
  """One retention-slider stop for bulk capture deletion."""

  key: str
  short_label: str
  menu_label: str


DELETE_RETENTION_STOPS: tuple[DeleteRetentionStop, ...] = (
  DeleteRetentionStop("all", "delete all", "delete all captures"),
  DeleteRetentionStop("today", "keep today", "delete all except today"),
  DeleteRetentionStop("1d", "keep 1 day", "delete all except last 1 day"),
  DeleteRetentionStop("2d", "keep 2 days", "delete all except last 2 days"),
  DeleteRetentionStop("3d", "keep 3 days", "delete all except last 3 days"),
  DeleteRetentionStop("5d", "keep 5 days", "delete all except last 5 days"),
  DeleteRetentionStop("7d", "keep 1 week", "delete all except last week"),
  DeleteRetentionStop("14d", "keep 2 weeks", "delete all except last 2 weeks"),
  DeleteRetentionStop("30d", "keep 30 days", "delete all except last 30 days"),
)

_DAYS_POLICY_RE = re.compile(r"^(\d+)d$")


def event_timestamp_epoch(ev: CaptureEvent) -> float:
  """Parse event local timestamp from filename metadata, falling back to file mtime."""
  if ev.timestamp_str:
    try:
      return time.mktime(time.strptime(ev.timestamp_str, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
      pass
  return float(ev.sort_mtime)


def select_events_to_delete(
  events: list[CaptureEvent],
  policy: str,
  now: float | None = None,
) -> list[CaptureEvent]:
  """Return events that should be deleted under the given retention policy."""
  clean = str(policy or "").strip().lower()
  ref_now = time.time() if now is None else float(now)
  if clean == "all":
    return list(events)
  if clean == "today":
    lt = time.localtime(ref_now)
    cutoff = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, lt.tm_wday, lt.tm_yday, -1))
    return [ev for ev in events if event_timestamp_epoch(ev) < cutoff]
  match = _DAYS_POLICY_RE.match(clean)
  if match:
    days = int(match.group(1))
    if days >= 1:
      cutoff = ref_now - float(days) * 86400.0
      return [ev for ev in events if event_timestamp_epoch(ev) < cutoff]
  raise ValueError(f"Unknown retention policy: {policy!r}")


def delete_capture_events(
  output_dir: Path,
  policy: str,
  now: float | None = None,
) -> tuple[int, int]:
  """Delete all files belonging to events matching policy. Returns (deleted_events, deleted_files)."""
  events = list_capture_events(output_dir)
  targets = select_events_to_delete(events, policy, now=now)
  deleted_events = 0
  deleted_files = 0
  for ev in targets:
    ev_files = ev.all_files()
    ev_deleted = False
    for path in ev_files:
      try:
        path.unlink(missing_ok=True)
        deleted_files += 1
        ev_deleted = True
      except OSError as exc:
        log.warning("Failed to delete %s: %s", path, exc)
    if ev_deleted:
      deleted_events += 1
  if deleted_events:
    log.info("Deleted %d event(s) (%d file(s)) from %s (policy=%s)", deleted_events, deleted_files, output_dir, policy)
  return deleted_events, deleted_files


def list_media_files(output_dir: Path) -> list[Path]:
  """Return capture JPEGs and MP4 clips sorted newest-first."""
  if not output_dir.is_dir():
    return []
  entries: list[tuple[float, str, Path]] = []
  for p in output_dir.iterdir():
    if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".mp4"):
      try:
        entries.append((p.stat().st_mtime, p.name, p))
      except OSError:
        continue
  entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
  return [item[2] for item in entries]


def prune_captures(
  output_dir: Path,
  max_storage_mb: float,
  retention_days: int = 0,
  now: float | None = None,
) -> int:
  """Auto-prune events older than retention_days, then oldest whole events until <= max_storage_mb (keeps newest event)."""
  if not output_dir.is_dir():
    return 0

  removed_age_files = 0
  days = int(retention_days)
  if days > 0:
    _, removed_age_files = delete_capture_events(output_dir, f"{days}d", now=now)

  removed_size_files = 0
  events = list_capture_events(output_dir)
  if len(events) > 1:
    max_bytes = max(0.0, float(max_storage_mb)) * 1024.0 * 1024.0
    event_entries: list[tuple[CaptureEvent, list[Path], int]] = []
    total_bytes = 0
    for ev in events:
      ev_files = ev.all_files()
      ev_bytes = 0
      for p in ev_files:
        try:
          ev_bytes += p.stat().st_size
        except OSError:
          continue
      event_entries.append((ev, ev_files, ev_bytes))
      total_bytes += ev_bytes

    while total_bytes > max_bytes and len(event_entries) > 1:
      _, ev_files, _ = event_entries.pop()
      for path in ev_files:
        try:
          try:
            fsize = path.stat().st_size
          except OSError:
            fsize = 0
          path.unlink(missing_ok=True)
          total_bytes = max(0, total_bytes - fsize)
          removed_size_files += 1
        except OSError as exc:
          log.warning("Failed to prune %s: %s", path, exc)

  total_removed = removed_age_files + removed_size_files
  if total_removed:
    log.info(
      "Pruned %d capture file(s) from %s (age=%d, size=%d, retention_days=%d, max_mb=%.1f)",
      total_removed,
      output_dir,
      removed_age_files,
      removed_size_files,
      days,
      float(max_storage_mb),
    )
  return total_removed


def _load_pil_font(filename: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
  repo_root = Path(__file__).resolve().parents[2]
  font_path = repo_root / "openpilot" / "selfdrive" / "assets" / "fonts" / filename
  if font_path.is_file():
    try:
      return ImageFont.truetype(str(font_path), size=size)
    except Exception:
      pass
  return ImageFont.load_default()


def _render_mock_frame(camera: str, reason: str, iso_ts: str, delta_text: str) -> Image.Image:
  img = Image.new("RGB", (640, 360), color=(18, 22, 30))
  draw = ImageDraw.Draw(img)

  font_header = _load_pil_font("Inter-Bold.ttf", 40)
  font_trigger = _load_pil_font("Inter-Bold.ttf", 36)
  font_info = _load_pil_font("Inter-Bold.ttf", 30)
  font_footer = _load_pil_font("Inter-Regular.ttf", 24)

  accent = (230, 80, 60) if reason != "heartbeat" else (60, 190, 120)
  draw.rectangle([0, 0, 639, 76], fill=(28, 34, 46))
  draw.rectangle([0, 0, 16, 359], fill=accent)
  draw.text((34, 16), f"SENTRY MOCK | {camera.upper()}", fill=(248, 248, 252), font=font_header)

  draw.text((36, 98), f"TRIGGER: {reason.upper()}", fill=accent, font=font_trigger)
  draw.text((36, 152), f"{iso_ts}", fill=(235, 240, 248), font=font_info)
  if delta_text:
    draw.text((36, 200), delta_text, fill=(210, 220, 234), font=font_info)
  draw.rectangle([32, 274, 608, 332], outline=(62, 74, 92), width=2)
  draw.text((52, 289), "No live camera stream - mock fallback", fill=(180, 192, 210), font=font_footer)
  return img


def _decode_vision_buf_to_rgb(buf: Any) -> Any:
  import numpy as np

  w, h, stride, uv_offset = int(buf.width), int(buf.height), int(buf.stride), int(buf.uv_offset)
  if stride == w and uv_offset == w * h:
    try:
      import cv2  # type: ignore[import-not-found]
      nv12 = np.frombuffer(buf.data, dtype=np.uint8, count=w * h * 3 // 2).reshape((h * 3 // 2, w))
      return cv2.cvtColor(nv12, cv2.COLOR_YUV2RGB_NV12)
    except Exception:
      pass
  from openpilot.system.camerad.snapshot import extract_image  # type: ignore[import-not-found]
  return extract_image(buf)


def _capture_live_visionipc_frames(cameras: list[str], timeout_ms: int = 1500) -> dict[str, Any]:
  """Grab RGB frames from any already-running VisionIPC `camerad` stream."""
  try:
    from msgq.visionipc import VisionIpcClient  # type: ignore[import-not-found]
    available = VisionIpcClient.available_streams("camerad", False)
    stream_map = get_vision_stream_map()
  except Exception:
    return {}

  if not available:
    return {}

  frames: dict[str, Any] = {}
  for cam in cameras:
    stream_id = stream_map.get(cam)
    if stream_id is None or stream_id not in available:
      continue
    try:
      client = VisionIpcClient("camerad", stream_id, True)
      if not client.connect(False):
        continue
      buf = client.recv(timeout_ms)
      if buf is None:
        continue
      frames[cam] = _decode_vision_buf_to_rgb(buf)
      log.info("Captured live VisionIPC frame for %s (%dx%d)", cam, int(buf.width), int(buf.height))
    except Exception as exc:
      log.warning("Live VisionIPC capture failed for %s: %s", cam, exc)
  return frames


def _capture_v4l2_frame(cameras: list[str]) -> dict[str, Any]:
  """Fallback single-frame grab from /dev/video0 when no VisionIPC stream is active."""
  if not cameras or not Path("/dev/video0").exists():
    return {}
  try:
    import cv2  # type: ignore[import-not-found]
    cap = cv2.VideoCapture(0)
    try:
      if not cap.isOpened():
        return {}
      ok, bgr = cap.read()
      if not ok or bgr is None:
        return {}
      rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
      cam_name = cameras[0]
      log.info("Captured live V4L2 frame for %s (%dx%d)", cam_name, int(rgb.shape[1]), int(rgb.shape[0]))
      return {cam_name: rgb}
    finally:
      cap.release()
  except Exception as exc:
    log.debug("V4L2 capture skipped: %s", exc)
    return {}


def _capture_agnos_frames(cameras: list[str], timeout_sec: float = 20.0) -> dict[str, Any]:
  """Lease the shared camerad subprocess briefly, grab RGB frames via snapshot.get_snapshots()."""
  from openpilot.system.camerad.snapshot import get_snapshots  # type: ignore[import-not-found]

  road_cam = None
  driver_cam = None
  road_key = None
  driver_key = None
  for cam in cameras:
    if cam in ("front", "wide") and road_cam is None:
      road_cam = CAMERA_STREAMS[cam]
      road_key = cam
    elif cam == "driver" and driver_cam is None:
      driver_cam = CAMERA_STREAMS[cam]
      driver_key = cam

  if road_cam is None and driver_cam is None:
    return {}

  result: dict[str, Any] = {}
  error: list[Exception] = []

  def _worker() -> None:
    try:
      rear_arr, front_arr = get_snapshots(frame=road_cam, front_frame=driver_cam)
      if road_key and rear_arr is not None:
        result[road_key] = rear_arr
      if driver_key and front_arr is not None:
        result[driver_key] = front_arr
    except Exception as exc:
      error.append(exc)

  with CAMERAD_LEASE.lease() as ok:
    if not ok:
      return {}
    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=timeout_sec)
    if t.is_alive():
      log.error("Timed out after %.1fs waiting for camerad snapshots", timeout_sec)
    elif error:
      log.error("Snapshot capture failed: %s", error[0])

  return result


def save_rgb_frames(
  capture_cfg: dict[str, Any],
  rgb_frames: dict[str, Any],
  reason: str,
) -> dict[str, Path]:
  """Encode pre-captured RGB numpy arrays to JPEGs in output_dir and enforce max_storage_mb."""
  output_dir = Path(str(capture_cfg["output_dir"])).expanduser()
  output_dir.mkdir(parents=True, exist_ok=True)
  jpeg_quality = int(capture_cfg.get("jpeg_quality", 80))
  max_storage_mb = float(capture_cfg.get("max_storage_mb", 1024))
  retention_days = int(float(capture_cfg.get("retention_days", 0)))

  file_ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
  safe_reason = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in reason.lower())

  saved: dict[str, Path] = {}
  for cam, arr in rgb_frames.items():
    try:
      img = Image.fromarray(arr, mode="RGB")
      dest = output_dir / f"{file_ts}_{safe_reason}_{cam}.jpg"
      img.save(dest, format="JPEG", quality=jpeg_quality)
      saved[cam] = dest
    except Exception as exc:
      log.error("Failed to save %s frame: %s", cam, exc)

  prune_captures(output_dir, max_storage_mb, retention_days=retention_days)
  log.info("Saved %d pre-captured frame(s) for reason=%s in %s", len(saved), safe_reason, output_dir)
  return saved


def capture_frames(
  capture_cfg: dict[str, Any],
  mock: bool,
  reason: str,
  delta_text: str = "",
  allow_live: bool = True,
) -> dict[str, Path]:
  """Capture configured camera frames to capture.output_dir and enforce max_storage_mb."""
  output_dir = Path(str(capture_cfg["output_dir"])).expanduser()
  output_dir.mkdir(parents=True, exist_ok=True)
  cameras = [str(c).lower() for c in capture_cfg.get("cameras", ["front", "driver"])]
  jpeg_quality = int(capture_cfg.get("jpeg_quality", 80))
  max_storage_mb = float(capture_cfg.get("max_storage_mb", 1024))
  retention_days = int(float(capture_cfg.get("retention_days", 0)))

  now = time.localtime()
  file_ts = time.strftime("%Y%m%d_%H%M%S", now)
  iso_ts = time.strftime("%Y-%m-%d %H:%M:%S", now)
  safe_reason = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in reason.lower())

  if mock:
    live_frames: dict[str, Any] = {}
    if allow_live:
      live_frames = _capture_live_visionipc_frames(cameras)
      if not live_frames:
        live_frames = _capture_v4l2_frame(cameras)

    if live_frames:
      return save_rgb_frames(capture_cfg, live_frames, safe_reason)

    saved: dict[str, Path] = {}
    for cam in cameras:
      img = _render_mock_frame(cam, safe_reason, iso_ts, delta_text)
      dest = output_dir / f"{file_ts}_{safe_reason}_{cam}.jpg"
      img.save(dest, format="JPEG", quality=jpeg_quality)
      saved[cam] = dest
    prune_captures(output_dir, max_storage_mb, retention_days=retention_days)
    log.info("Captured %d frame(s) for reason=%s in %s", len(saved), safe_reason, output_dir)
    return saved

  raw_frames = _capture_agnos_frames(cameras)
  return save_rgb_frames(capture_cfg, raw_frames, safe_reason)
