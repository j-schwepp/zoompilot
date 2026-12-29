#!/usr/bin/env python3
"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

On-demand remote screen viewer, evdev touch injector, and video browser for Comma 4.

Run over an SSH port-forward (binds to 127.0.0.1 by default, zero idle overhead when not running):

  ssh -L 8099:127.0.0.1:8099 comma@<device>     "sudo /usr/local/venv/bin/python /data/openpilot/tools/sentry/remote_view.py"

Then open http://127.0.0.1:8099 in a browser.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import fcntl
import html
import io
import json
import logging
import mmap
import os
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# Ensure repo root is importable when invoked directly as a script.
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

from tools.sentry.capture import list_capture_events  # noqa: E402
from tools.sentry.power import tune_cellular_mtu  # noqa: E402
from tools.sentry.video import _find_ffmpeg as find_ffmpeg_bin, _stop_subprocess  # noqa: E402

log = logging.getLogger("sentry.remote_view")

VALID_ROTATIONS = (270, 90, 0, 180)
ALLOWED_MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".mp4"}
MAX_POST_BYTES = 65536
MAX_FB_CACHE = 6
STREAM_CHUNK_BYTES = 65536
DEFAULT_IDLE_TIMEOUT_SEC = 900.0
SLEEP_STREAM_FPS = 0.5

# Linux DRM ioctls (x86_64/aarch64 standard ABI)
_DRM_IOCTL_GEM_CLOSE = 0x40086409
_DRM_IOCTL_MODE_MAP_DUMB = 0xC01064B3

# Linux input event constants (64-bit struct input_event: <qqHHi)
_INPUT_EVENT_FMT = "<qqHHi"
_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_BTN_TOUCH = 0x14A
_ABS_MT_SLOT = 0x2F
_ABS_MT_POSITION_X = 0x35
_ABS_MT_POSITION_Y = 0x36
_ABS_MT_TRACKING_ID = 0x39

_BACKLIGHT_DIR = Path("/sys/class/backlight/panel0-backlight")
_DEFAULT_CAPTURES_DIR = Path("/data/sentry/captures")
_DEFAULT_REALDATA_DIR = Path("/data/media/0/realdata")
_SEG_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _eviocgabs(axis: int) -> int:
  return (2 << 30) | (24 << 16) | (ord("E") << 8) | (0x40 + axis)


def normalize_rotation(rot_deg: int) -> int:
  """Normalize rotation degrees to one of VALID_ROTATIONS."""
  val = int(rot_deg) % 360
  return val if val in VALID_ROTATIONS else 270


def next_rotation(rot_deg: int) -> int:
  cur = normalize_rotation(rot_deg)
  idx = VALID_ROTATIONS.index(cur)
  return VALID_ROTATIONS[(idx + 1) % len(VALID_ROTATIONS)]


def map_display_to_evdev(
  nx: float,
  ny: float,
  rot_deg: int,
  max_x: int = 240,
  max_y: int = 536,
) -> tuple[int, int]:
  """Map normalized browser display coords (0..1, 0..1) back to raw portrait evdev coords."""
  cx = max(0.0, min(1.0, float(nx)))
  cy = max(0.0, min(1.0, float(ny)))
  rot = normalize_rotation(rot_deg)
  if rot == 270:
    ex = round(cy * max_x)
    ey = round((1.0 - cx) * max_y)
  elif rot == 90:
    ex = round((1.0 - cy) * max_x)
    ey = round(cx * max_y)
  elif rot == 180:
    ex = round((1.0 - cx) * max_x)
    ey = round((1.0 - cy) * max_y)
  else:  # 0
    ex = round(cx * max_x)
    ey = round(cy * max_y)
  return max(0, min(max_x, int(ex))), max(0, min(max_y, int(ey)))


def _build_input_event(ev_type: int, code: int, value: int, ts: float | None = None) -> bytes:
  now = time.time() if ts is None else ts
  sec = int(now)
  usec = int((now - sec) * 1_000_000)
  return struct.pack(_INPUT_EVENT_FMT, sec, usec, ev_type, code, int(value))


class _drmModeRes(ctypes.Structure):
  _fields_ = [
    ("count_fbs", ctypes.c_int),
    ("fbs", ctypes.POINTER(ctypes.c_uint32)),
    ("count_crtcs", ctypes.c_int),
    ("crtcs", ctypes.POINTER(ctypes.c_uint32)),
    ("count_connectors", ctypes.c_int),
    ("connectors", ctypes.POINTER(ctypes.c_uint32)),
    ("count_encoders", ctypes.c_int),
    ("encoders", ctypes.POINTER(ctypes.c_uint32)),
    ("min_width", ctypes.c_uint32),
    ("max_width", ctypes.c_uint32),
    ("min_height", ctypes.c_uint32),
    ("max_height", ctypes.c_uint32),
  ]


class _drmModeModeInfo(ctypes.Structure):
  _fields_ = [
    ("clock", ctypes.c_uint32),
    ("hdisplay", ctypes.c_uint16),
    ("hsync_start", ctypes.c_uint16),
    ("hsync_end", ctypes.c_uint16),
    ("htotal", ctypes.c_uint16),
    ("hskew", ctypes.c_uint16),
    ("vdisplay", ctypes.c_uint16),
    ("vsync_start", ctypes.c_uint16),
    ("vsync_end", ctypes.c_uint16),
    ("vtotal", ctypes.c_uint16),
    ("vscan", ctypes.c_uint16),
    ("vrefresh", ctypes.c_uint32),
    ("flags", ctypes.c_uint32),
    ("type", ctypes.c_uint32),
    ("name", ctypes.c_char * 32),
  ]


class _drmModeCrtc(ctypes.Structure):
  _fields_ = [
    ("crtc_id", ctypes.c_uint32),
    ("buffer_id", ctypes.c_uint32),
    ("x", ctypes.c_uint32),
    ("y", ctypes.c_uint32),
    ("width", ctypes.c_uint32),
    ("height", ctypes.c_uint32),
    ("mode_valid", ctypes.c_int),
    ("mode", _drmModeModeInfo),
    ("gamma_size", ctypes.c_int),
  ]


class _drmModeFB(ctypes.Structure):
  _fields_ = [
    ("fb_id", ctypes.c_uint32),
    ("width", ctypes.c_uint32),
    ("height", ctypes.c_uint32),
    ("pitch", ctypes.c_uint32),
    ("bpp", ctypes.c_uint32),
    ("depth", ctypes.c_uint32),
    ("handle", ctypes.c_uint32),
  ]


class _CachedFB:
  __slots__ = ("width", "height", "pitch", "handle", "prime_fd", "mm")

  def __init__(
    self,
    width: int,
    height: int,
    pitch: int,
    handle: int,
    prime_fd: int | None,
    mm: mmap.mmap,
  ) -> None:
    self.width = width
    self.height = height
    self.pitch = pitch
    self.handle = handle
    self.prime_fd = prime_fd
    self.mm = mm


class DrmScreenGrabber:
  """Reads the active DRM/KMS linear AB24 framebuffer and encodes rotated JPEG frames."""

  def __init__(self, card_path: str = "/dev/dri/card0", rot_deg: int = 270, mock: bool = False) -> None:
    self._card_path = card_path
    self._rot_deg = normalize_rotation(rot_deg)
    self._mock = mock
    self._lock = threading.Lock()
    self._fd: int | None = None
    self._libdrm: Any = None
    self._fb_cache: OrderedDict[int, _CachedFB] = OrderedDict()
    self._mock_frame_idx = 0
    self._last_jpeg: bytes = b""
    self._last_jpeg_ts: float = 0.0
    self._last_jpeg_key: tuple[int, int] = (-1, -1)

    if not self._mock:
      lib_name = ctypes.util.find_library("drm") or "libdrm.so.2"
      lib = ctypes.CDLL(lib_name)
      lib.drmModeGetResources.argtypes = [ctypes.c_int]
      lib.drmModeGetResources.restype = ctypes.POINTER(_drmModeRes)
      lib.drmModeFreeResources.argtypes = [ctypes.POINTER(_drmModeRes)]
      lib.drmModeGetCrtc.argtypes = [ctypes.c_int, ctypes.c_uint32]
      lib.drmModeGetCrtc.restype = ctypes.POINTER(_drmModeCrtc)
      lib.drmModeFreeCrtc.argtypes = [ctypes.POINTER(_drmModeCrtc)]
      lib.drmModeGetFB.argtypes = [ctypes.c_int, ctypes.c_uint32]
      lib.drmModeGetFB.restype = ctypes.POINTER(_drmModeFB)
      lib.drmModeFreeFB.argtypes = [ctypes.POINTER(_drmModeFB)]
      lib.drmPrimeHandleToFD.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_int)]
      lib.drmPrimeHandleToFD.restype = ctypes.c_int
      self._libdrm = lib
      self._fd = os.open(self._card_path, os.O_RDWR | os.O_CLOEXEC)

  @property
  def rot_deg(self) -> int:
    with self._lock:
      return self._rot_deg

  def set_rotation(self, rot_deg: int) -> int:
    with self._lock:
      self._rot_deg = normalize_rotation(rot_deg)
      self._last_jpeg = b""
      self._last_jpeg_ts = 0.0
      return self._rot_deg

  def _close_gem_handle(self, handle: int) -> None:
    if self._fd is not None and handle:
      try:
        arg = bytearray(struct.pack("<II", handle, 0))
        fcntl.ioctl(self._fd, _DRM_IOCTL_GEM_CLOSE, arg)
      except OSError:
        pass

  def _evict_fb(self, fb_id: int) -> None:
    entry = self._fb_cache.pop(fb_id, None)
    if entry is None:
      return
    try:
      entry.mm.close()
    except Exception:
      pass
    if entry.prime_fd is not None:
      try:
        os.close(entry.prime_fd)
      except OSError:
        pass
    self._close_gem_handle(entry.handle)

  def close(self) -> None:
    with self._lock:
      self._last_jpeg = b""
      self._last_jpeg_ts = 0.0
      for fb_id in list(self._fb_cache.keys()):
        self._evict_fb(fb_id)
      if self._fd is not None:
        try:
          os.close(self._fd)
        except OSError:
          pass
        self._fd = None

  def _get_or_map_fb(self, fb_id: int) -> _CachedFB:
    assert self._fd is not None and self._libdrm is not None
    cached = self._fb_cache.get(fb_id)
    if cached is not None:
      self._fb_cache.move_to_end(fb_id)
      return cached

    fb_ptr = self._libdrm.drmModeGetFB(self._fd, fb_id)
    if not fb_ptr:
      raise RuntimeError(f"drmModeGetFB({fb_id}) returned NULL")
    try:
      fb = fb_ptr.contents
      width, height, pitch, handle = int(fb.width), int(fb.height), int(fb.pitch), int(fb.handle)
    finally:
      self._libdrm.drmModeFreeFB(fb_ptr)

    prime_fd: int | None = None
    mm: mmap.mmap | None = None
    try:
      if width <= 0 or height <= 0 or pitch < width * 4 or handle == 0:
        raise RuntimeError(f"Unsupported DRM FB {fb_id}: {width}x{height} pitch={pitch} handle={handle}")

      size = pitch * height
      pfd_c = ctypes.c_int(-1)
      rc = int(self._libdrm.drmPrimeHandleToFD(self._fd, handle, 0, ctypes.byref(pfd_c)))
      if rc == 0 and pfd_c.value >= 0:
        try:
          mm = mmap.mmap(pfd_c.value, size, mmap.MAP_SHARED, mmap.PROT_READ)
          prime_fd = int(pfd_c.value)
        except OSError:
          os.close(pfd_c.value)
          prime_fd = None

      if mm is None:
        arg = bytearray(struct.pack("<IIQ", handle, 0, 0))
        fcntl.ioctl(self._fd, _DRM_IOCTL_MODE_MAP_DUMB, arg)
        _, _, offset = struct.unpack("<IIQ", arg)
        mm = mmap.mmap(self._fd, size, mmap.MAP_SHARED, mmap.PROT_READ, offset=offset)
    except Exception:
      if mm is not None:
        try:
          mm.close()
        except Exception:
          pass
      if prime_fd is not None:
        try:
          os.close(prime_fd)
        except OSError:
          pass
      if handle != 0:
        self._close_gem_handle(handle)
      raise

    entry = _CachedFB(width=width, height=height, pitch=pitch, handle=handle, prime_fd=prime_fd, mm=mm)
    while len(self._fb_cache) >= MAX_FB_CACHE:
      oldest_id = next(iter(self._fb_cache))
      self._evict_fb(oldest_id)
    self._fb_cache[fb_id] = entry
    return entry

  def _find_active_fb_id(self) -> int:
    assert self._fd is not None and self._libdrm is not None
    res_ptr = self._libdrm.drmModeGetResources(self._fd)
    if not res_ptr:
      raise RuntimeError("drmModeGetResources returned NULL")
    try:
      res = res_ptr.contents
      for i in range(res.count_crtcs):
        cid = int(res.crtcs[i])
        crtc_ptr = self._libdrm.drmModeGetCrtc(self._fd, cid)
        if not crtc_ptr:
          continue
        try:
          buf_id = int(crtc_ptr.contents.buffer_id)
          if buf_id > 0:
            return buf_id
        finally:
          self._libdrm.drmModeFreeCrtc(crtc_ptr)
    finally:
      self._libdrm.drmModeFreeResources(res_ptr)
    raise RuntimeError("No active DRM CRTC framebuffer")

  def _grab_mock_jpeg(self, quality: int = 80) -> bytes:
    from PIL import Image, ImageDraw

    self._mock_frame_idx += 1
    img = Image.new("RGB", (536, 240), (14, 16, 20))
    draw = ImageDraw.Draw(img)
    for x in range(0, 536, 67):
      draw.line([(x, 0), (x, 240)], fill=(26, 30, 38), width=1)
    for y in range(0, 240, 60):
      draw.line([(0, y), (536, y)], fill=(26, 30, 38), width=1)
    draw.rectangle([(12, 12), (524, 228)], outline=(50, 215, 75), width=2)
    draw.text((28, 30), "COMMA 4 REMOTE VIEW [MOCK]", fill=(240, 244, 248))
    draw.text((28, 62), f"frame={self._mock_frame_idx}  rot={self._rot_deg}deg  {time.strftime('%H:%M:%S')}", fill=(160, 174, 192))
    draw.text((28, 192), "Click / drag anywhere to test touch mapping", fill=(255, 159, 10))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()

  def grab_jpeg(self, quality: int = 80) -> bytes:
    import numpy as np
    from PIL import Image

    q = max(30, min(95, int(quality)))
    with self._lock:
      if self._mock:
        return self._grab_mock_jpeg(quality=q)
      now = time.monotonic()
      key = (self._rot_deg, q)
      if self._last_jpeg and self._last_jpeg_key == key and (now - self._last_jpeg_ts) < 0.04:
        return self._last_jpeg
      fb_id = self._find_active_fb_id()
      entry = self._get_or_map_fb(fb_id)
      entry.mm.seek(0)
      raw = entry.mm.read(entry.pitch * entry.height)
      # DRM AB24 (DRM_FORMAT_ABGR8888) on little-endian ARM64 is [R, G, B, A] bytes in memory.
      arr = np.frombuffer(raw, dtype=np.uint8).reshape((entry.height, entry.pitch // 4, 4))
      rgb = arr[:, :entry.width, :3]
      rot = self._rot_deg
      if rot == 270:
        rgb = np.rot90(rgb, k=3)
      elif rot == 90:
        rgb = np.rot90(rgb, k=1)
      elif rot == 180:
        rgb = np.rot90(rgb, k=2)
      img = Image.fromarray(np.ascontiguousarray(rgb), mode="RGB")
      buf = io.BytesIO()
      img.save(buf, format="JPEG", quality=q)
      jpg = buf.getvalue()
      self._last_jpeg = jpg
      self._last_jpeg_ts = time.monotonic()
      self._last_jpeg_key = key
      return jpg

  def get_backlight_state(self) -> dict[str, Any]:
    if self._mock:
      return {"brightness": 128, "max_brightness": 255, "bl_power": 0, "asleep": False}
    state: dict[str, Any] = {"brightness": None, "max_brightness": None, "bl_power": None, "asleep": False}
    for key in ("brightness", "max_brightness", "bl_power"):
      p = _BACKLIGHT_DIR / key
      try:
        state[key] = int(p.read_text(encoding="utf-8").strip())
      except (OSError, ValueError):
        pass
    bl_p = state.get("bl_power")
    br = state.get("brightness")
    state["asleep"] = bool((bl_p is not None and bl_p != 0) or (br is not None and br <= 0))
    return state

  def wake_screen(self) -> dict[str, Any]:
    if self._mock:
      return self.get_backlight_state()
    st = self.get_backlight_state()
    max_b = int(st["max_brightness"] or 255)
    target_b = max(1, max_b // 2)
    try:
      (_BACKLIGHT_DIR / "bl_power").write_text("0\n", encoding="utf-8")
    except OSError as exc:
      log.warning("Failed to set bl_power=0: %s", exc)
    if (st["brightness"] or 0) <= 0:
      try:
        (_BACKLIGHT_DIR / "brightness").write_text(f"{target_b}\n", encoding="utf-8")
      except OSError as exc:
        log.warning("Failed to set brightness=%d: %s", target_b, exc)
    return self.get_backlight_state()


class EvdevTouchInjector:
  """Injects Linux multi-touch Type-B events into /dev/input/event2."""

  def __init__(self, device_path: str = "/dev/input/event2", mock: bool = False, fd: int | None = None) -> None:
    self._device_path = device_path
    self._mock = mock
    self._owns_fd = fd is None
    self._fd: int | None = fd
    self._lock = threading.Lock()
    self._tracking_id = 1
    self._active_down = False
    self.max_x = 240
    self.max_y = 536
    self.mock_events: deque[dict[str, Any]] = deque(maxlen=200)

    if not self._mock and self._fd is None:
      self._fd = os.open(self._device_path, os.O_RDWR | os.O_NONBLOCK)
      self.max_x = self._read_axis_max(_ABS_MT_POSITION_X, 240)
      self.max_y = self._read_axis_max(_ABS_MT_POSITION_Y, 536)

  def _read_axis_max(self, axis_code: int, default: int) -> int:
    if self._fd is None:
      return default
    try:
      buf = bytearray(24)
      fcntl.ioctl(self._fd, _eviocgabs(axis_code), buf)
      _val, _mn, mx, _fuzz, _flat, _res = struct.unpack("<6i", buf)
      return int(mx) if mx > 0 else default
    except OSError:
      return default

  def _write_events(self, events: list[tuple[int, int, int]]) -> None:
    if self._fd is None:
      return
    ts = time.time()
    payload = b"".join(_build_input_event(t, c, v, ts=ts) for t, c, v in events)
    view = memoryview(payload)
    written = 0
    while written < len(view):
      n = os.write(self._fd, view[written:])
      if n <= 0:
        raise OSError("short write to evdev fd")
      written += n

  def down(self, nx: float, ny: float, rot_deg: int = 270) -> tuple[int, int]:
    ex, ey = map_display_to_evdev(nx, ny, rot_deg, max_x=self.max_x, max_y=self.max_y)
    with self._lock:
      tid = self._tracking_id
      self._tracking_id = 1 if self._tracking_id >= 65500 else self._tracking_id + 1
      self._active_down = True
      if self._mock:
        self.mock_events.append({"action": "down", "ex": ex, "ey": ey, "rot_deg": rot_deg})
      else:
        self._write_events([
          (_EV_ABS, _ABS_MT_SLOT, 0),
          (_EV_ABS, _ABS_MT_TRACKING_ID, tid),
          (_EV_ABS, _ABS_MT_POSITION_X, ex),
          (_EV_ABS, _ABS_MT_POSITION_Y, ey),
          (_EV_KEY, _BTN_TOUCH, 1),
          (_EV_SYN, _SYN_REPORT, 0),
        ])
    return ex, ey

  def move(self, nx: float, ny: float, rot_deg: int = 270) -> tuple[int, int]:
    ex, ey = map_display_to_evdev(nx, ny, rot_deg, max_x=self.max_x, max_y=self.max_y)
    with self._lock:
      if not self._active_down:
        return ex, ey
      if self._mock:
        self.mock_events.append({"action": "move", "ex": ex, "ey": ey, "rot_deg": rot_deg})
      else:
        self._write_events([
          (_EV_ABS, _ABS_MT_SLOT, 0),
          (_EV_ABS, _ABS_MT_POSITION_X, ex),
          (_EV_ABS, _ABS_MT_POSITION_Y, ey),
          (_EV_SYN, _SYN_REPORT, 0),
        ])
    return ex, ey

  def up(self) -> None:
    with self._lock:
      if not self._active_down:
        return
      self._active_down = False
      if self._mock:
        self.mock_events.append({"action": "up"})
      else:
        self._write_events([
          (_EV_ABS, _ABS_MT_SLOT, 0),
          (_EV_ABS, _ABS_MT_TRACKING_ID, -1),
          (_EV_KEY, _BTN_TOUCH, 0),
          (_EV_SYN, _SYN_REPORT, 0),
        ])

  def tap(self, nx: float, ny: float, rot_deg: int = 270, hold_sec: float = 0.04) -> tuple[int, int]:
    ex, ey = self.down(nx, ny, rot_deg=rot_deg)
    time.sleep(max(0.01, float(hold_sec)))
    self.up()
    return ex, ey

  def close(self) -> None:
    try:
      self.up()
    except OSError:
      pass
    with self._lock:
      if self._fd is not None and self._owns_fd:
        try:
          os.close(self._fd)
        except OSError:
          pass
      self._fd = None


def _safe_media_path(base_dir: Path, filename: str) -> Path | None:
  if not filename or "/" in filename or "\\" in filename or ".." in filename:
    return None
  root = base_dir.resolve()
  target = (root / filename).resolve()
  if target.parent != root or target.suffix.lower() not in ALLOWED_MEDIA_EXTS or not target.is_file():
    return None
  return target


def _safe_drive_qcamera(realdata_dir: Path, seg_name: str) -> Path | None:
  if not seg_name or not _SEG_NAME_RE.match(seg_name) or ".." in seg_name:
    return None
  root = realdata_dir.resolve()
  seg_dir = (root / seg_name).resolve()
  if seg_dir.parent != root or not seg_dir.is_dir():
    return None
  qcam = seg_dir / "qcamera.ts"
  return qcam if qcam.is_file() else None


def _list_recent_drives(realdata_dir: Path, limit: int = 50) -> list[dict[str, Any]]:
  if not realdata_dir.is_dir():
    return []
  items: list[tuple[float, dict[str, Any]]] = []
  try:
    with os.scandir(realdata_dir) as it:
      for entry in it:
        if not entry.is_dir() or not _SEG_NAME_RE.match(entry.name):
          continue
        qcam = Path(entry.path) / "qcamera.ts"
        if not qcam.is_file():
          continue
        try:
          st = qcam.stat()
        except OSError:
          continue
        items.append((
          st.st_mtime,
          {
            "segment": entry.name,
            "size_mb": round(st.st_size / (1024 * 1024), 2),
            "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            "video_url": f"/drive/{entry.name}/qcamera.mp4",
          },
        ))
  except OSError:
    return []
  items.sort(key=lambda pair: pair[0], reverse=True)
  return [obj for _, obj in items[:limit]]


def _parse_byte_range(header_val: str | None, total_size: int) -> tuple[int, int] | None:
  """Return inclusive (start, end) for a single valid bytes= range, or None for full body."""
  if not header_val or total_size <= 0:
    return None
  m = re.match(r"^bytes=(\d*)-(\d*)$", header_val.strip())
  if not m:
    return None
  s_raw, e_raw = m.group(1), m.group(2)
  if not s_raw and not e_raw:
    return None
  if not s_raw:
    length = int(e_raw)
    if length <= 0:
      return None
    start = max(0, total_size - length)
    return start, total_size - 1
  start = int(s_raw)
  end = int(e_raw) if e_raw else total_size - 1
  if start >= total_size or end < start:
    return (-1, -1)  # sentinel for 416 Range Not Satisfiable
  return start, min(end, total_size - 1)


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Comma 4 Remote View</title>
<style>
  :root {
    --bg: #0c0d10;
    --panel: #15171c;
    --card: #1b1e25;
    --border: #2a2f3a;
    --text: #eef1f5;
    --muted: #98a2b3;
    --green: #32d74b;
    --amber: #ff9f0a;
    --red: #ff453a;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 18px;
    background: var(--bg); color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }
  .wrap { max-width: 1120px; margin: 0 auto; }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 14px;
  }
  h1 { font-size: 18px; margin: 0; letter-spacing: 0.2px; }
  .badge {
    display: inline-block; font-size: 12px; padding: 3px 8px; border-radius: 999px;
    background: #1d232c; border: 1px solid var(--border); color: var(--muted);
  }
  .badge.ok { color: var(--green); border-color: rgba(50,215,75,.35); }
  .badge.sleep { color: var(--amber); border-color: rgba(255,159,10,.35); }
  .screen-panel {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    padding: 14px; margin-bottom: 18px;
  }
  .toolbar {
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 12px;
  }
  button, select, a.btn {
    background: #222630; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 6px 12px; font-size: 13px; cursor: pointer;
    text-decoration: none;
  }
  button:hover, select:hover, a.btn:hover { background: #2b303d; }
  button.primary { border-color: rgba(50,215,75,.5); color: var(--green); }
  .stage-wrap {
    position: relative; display: inline-block; max-width: 100%;
    border: 2px solid #262b36; border-radius: 12px; overflow: hidden;
    background: #000; touch-action: none; user-select: none; -webkit-user-select: none;
  }
  #screen {
    display: block; width: 1072px; max-width: 100%; height: auto;
    image-rendering: auto; cursor: crosshair; -webkit-user-drag: none;
  }
  #tap-dot {
    position: absolute; width: 22px; height: 22px; border-radius: 50%;
    border: 2px solid var(--green); background: rgba(50,215,75,0.25);
    transform: translate(-50%, -50%); pointer-events: none; opacity: 0;
    transition: opacity 0.12s ease;
  }
  .stage-overlay {
    position: absolute; inset: 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 8px; padding: 20px;
    text-align: center; background: rgba(11, 13, 18, 0.92); color: var(--text);
    z-index: 5;
  }
  .stage-overlay[hidden] { display: none; }
  .stage-overlay-title { font-size: 16px; font-weight: 600; }
  .stage-overlay-sub { font-size: 13px; color: var(--muted); max-width: 440px; }
  .stage-overlay-actions { display: flex; gap: 8px; margin-top: 6px; }
  .hint { margin-top: 8px; font-size: 12px; color: var(--muted); }
  .tabs { display: flex; gap: 8px; margin-bottom: 12px; }
  .tab { background: var(--panel); color: var(--muted); border: 1px solid var(--border); }
  .tab.active { background: #242936; color: var(--text); border-color: #455066; }
  .grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 12px;
  }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    overflow: hidden; display: flex; flex-direction: column;
  }
  .thumb {
    width: 100%; aspect-ratio: 16 / 9; object-fit: cover; background: #090a0c; cursor: pointer;
  }
  .card-body { padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; }
  .card-title { font-size: 13px; font-weight: 600; }
  .card-meta { font-size: 12px; color: var(--muted); }
  .card-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
  .drive-row {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; display: flex; flex-wrap: wrap; align-items: center;
    justify-content: space-between; gap: 8px; margin-bottom: 8px;
  }
  .modal {
    position: fixed; inset: 0; background: rgba(0,0,0,0.82);
    display: none; align-items: center; justify-content: center; padding: 16px; z-index: 50;
  }
  .modal.open { display: flex; }
  .modal-box {
    background: var(--panel); border: 1px solid var(--border); border-radius: 14px;
    padding: 14px; max-width: 920px; width: 100%;
  }
  .modal-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; gap: 10px; }
  .modal video, .modal img { width: 100%; max-height: 75vh; border-radius: 8px; background: #000; }
  .empty { color: var(--muted); font-size: 13px; padding: 16px 0; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Comma 4 Remote View &amp; Touch</h1>
    </div>
    <div>
      <span id="status-badge" class="badge">connecting...</span>
      <span id="rot-badge" class="badge">rot 270&deg;</span>
    </div>
  </header>

  <section class="screen-panel">
    <div class="toolbar">
      <button id="btn-wake" class="primary">Wake Screen</button>
      <button id="btn-rotate">Rotate 90&deg;</button>
      <button id="btn-pause">Pause</button>
      <label class="badge">FPS
        <select id="fps-sel" style="margin-left:4px;padding:2px 6px;">
          <option value="5" selected>5</option>
          <option value="10">10</option>
          <option value="15">15</option>
        </select>
      </label>
      <a class="btn" href="/snapshot.jpg" target="_blank" rel="noopener">Snapshot JPG</a>
      <span id="touch-info" class="badge">touch: idle</span>
    </div>
    <div class="stage-wrap" id="stage">
      <img id="screen" src="/stream.mjpg?fps=5" alt="Comma 4 Live Screen" draggable="false">
      <div id="tap-dot"></div>
      <div id="stage-overlay" class="stage-overlay" role="status" aria-live="polite" hidden>
        <div id="overlay-title" class="stage-overlay-title"></div>
        <div id="overlay-sub" class="stage-overlay-sub"></div>
        <div class="stage-overlay-actions">
          <button id="overlay-action" class="primary" type="button">Resume Stream</button>
        </div>
      </div>
    </div>
    <div class="hint">Click or drag directly on the screen to tap/swipe the Comma 4. Use Wake Screen if the OLED is asleep.</div>
  </section>

  <div class="tabs">
    <button class="tab active" data-tab="sentry">Sentry Captures &amp; Videos</button>
    <button class="tab" data-tab="drives">Drive Clips (qcamera)</button>
    <button id="btn-refresh" style="margin-left:auto;">Refresh Lists</button>
  </div>

  <section id="tab-sentry"></section>
  <section id="tab-drives" style="display:none;"></section>
</div>

<div class="modal" id="modal">
  <div class="modal-box">
    <div class="modal-head">
      <strong id="modal-title">Media</strong>
      <div>
        <a id="modal-dl" class="btn" download>Download</a>
        <button id="modal-close">Close</button>
      </div>
    </div>
    <div id="modal-content"></div>
  </div>
</div>

<script>
const screenEl = document.getElementById('screen');
const stageEl = document.getElementById('stage');
const tapDot = document.getElementById('tap-dot');
const touchInfo = document.getElementById('touch-info');
const statusBadge = document.getElementById('status-badge');
const rotBadge = document.getElementById('rot-badge');
const fpsSel = document.getElementById('fps-sel');
const btnPause = document.getElementById('btn-pause');
const stageOverlay = document.getElementById('stage-overlay');
const overlayTitle = document.getElementById('overlay-title');
const overlaySub = document.getElementById('overlay-sub');
const overlayAction = document.getElementById('overlay-action');
let paused = false;
let pauseReason = '';
let currentRotDeg = 270;
let isOffline = false;
let dragging = false;
let lastMoveTs = 0;
let lastActivityMs = Date.now();
const CLIENT_IDLE_MS = 5 * 60 * 1000;
const BLANK_LANDSCAPE = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='536' height='240'/%3E";
const BLANK_PORTRAIT = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='240' height='536'/%3E";

function streamUrl() {
  return '/stream.mjpg?fps=' + encodeURIComponent(fpsSel.value) + '&t=' + Date.now();
}

function stopStream() {
  screenEl.src = (currentRotDeg % 180 === 0) ? BLANK_PORTRAIT : BLANK_LANDSCAPE;
}

function updateOverlay() {
  if (isOffline) {
    overlayTitle.textContent = 'Remote View disconnected';
    overlaySub.textContent = 'The remote server exited (15 min idle timeout) or the SSH tunnel closed. Re-run the SSH command and click Retry.';
    overlayAction.textContent = 'Retry';
    overlayAction.dataset.action = 'retry';
    stageOverlay.hidden = false;
  } else if (paused && pauseReason === 'idle') {
    overlayTitle.textContent = 'Stream paused (idle)';
    overlaySub.textContent = 'Paused automatically after 5 min of inactivity to save LTE data.';
    overlayAction.textContent = 'Resume Stream';
    overlayAction.dataset.action = 'resume';
    stageOverlay.hidden = false;
  } else if (paused && pauseReason === 'asleep') {
    overlayTitle.textContent = 'Comma 4 screen is asleep';
    overlaySub.textContent = 'Live stream paused while the OLED is off.';
    overlayAction.textContent = 'Wake Screen';
    overlayAction.dataset.action = 'wake';
    stageOverlay.hidden = false;
  } else if (paused && pauseReason === 'hidden') {
    overlayTitle.textContent = 'Stream paused (tab hidden)';
    overlaySub.textContent = 'Paused automatically while this tab was in the background.';
    overlayAction.textContent = 'Resume Stream';
    overlayAction.dataset.action = 'resume';
    stageOverlay.hidden = false;
  } else {
    stageOverlay.hidden = true;
  }
}

function setPaused(next, reason) {
  paused = next;
  pauseReason = next ? (reason || 'manual') : '';
  btnPause.textContent = paused ? 'Resume' : 'Pause';
  if (paused) {
    if (pauseReason === 'hidden' || pauseReason === 'idle' || pauseReason === 'asleep') {
      stopStream();
    } else {
      screenEl.src = '/snapshot.jpg?t=' + Date.now();
    }
    if (pauseReason === 'idle') {
      statusBadge.textContent = 'paused (idle)';
      statusBadge.className = 'badge sleep';
    } else if (pauseReason === 'asleep') {
      statusBadge.textContent = 'paused (screen asleep)';
      statusBadge.className = 'badge sleep';
    }
  } else {
    lastActivityMs = Date.now();
    if (!isOffline) screenEl.src = streamUrl();
  }
  updateOverlay();
}

stageOverlay.addEventListener('pointerdown', (ev) => ev.stopPropagation());
overlayAction.addEventListener('click', async () => {
  const act = overlayAction.dataset.action;
  if (act === 'wake') {
    try {
      await fetch('/api/wake', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    } catch (e) {}
    setPaused(false);
    refreshStatus();
  } else if (act === 'retry') {
    isOffline = false;
    await refreshStatus();
    if (!isOffline) setPaused(false);
  } else {
    setPaused(false);
  }
});

function markActivity() {
  lastActivityMs = Date.now();
}
['pointerdown', 'pointermove', 'keydown', 'click', 'wheel'].forEach(evt => {
  document.addEventListener(evt, markActivity, { passive: true });
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (!paused) setPaused(true, 'hidden');
    else stopStream();
  } else if (paused && pauseReason === 'hidden') {
    setPaused(false);
    refreshStatus();
  }
});

setInterval(() => {
  if (!paused && (Date.now() - lastActivityMs) >= CLIENT_IDLE_MS) {
    setPaused(true, 'idle');
  }
}, 15000);

btnPause.addEventListener('click', () => setPaused(!paused, 'manual'));
fpsSel.addEventListener('change', () => { if (!paused) screenEl.src = streamUrl(); });

function normCoords(ev) {
  const rect = screenEl.getBoundingClientRect();
  const nx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
  const ny = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
  return { nx, ny, px: ev.clientX - rect.left, py: ev.clientY - rect.top };
}

function showDot(px, py, active) {
  tapDot.style.left = px + 'px';
  tapDot.style.top = py + 'px';
  tapDot.style.opacity = active ? '1' : '0';
}

async function sendTouch(action, nx, ny) {
  try {
    const r = await fetch('/api/touch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, nx, ny }),
    });
    if (r.ok) {
      const d = await r.json();
      touchInfo.textContent = action === 'up' ? 'touch: idle' : `touch: ${action} (${d.ex},${d.ey})`;
    }
  } catch (err) {
    touchInfo.textContent = 'touch: err';
  }
}

stageEl.addEventListener('pointerdown', (ev) => {
  if (ev.button !== 0 && ev.pointerType === 'mouse') return;
  ev.preventDefault();
  stageEl.setPointerCapture(ev.pointerId);
  dragging = true;
  const c = normCoords(ev);
  showDot(c.px, c.py, true);
  sendTouch('down', c.nx, c.ny);
});

stageEl.addEventListener('pointermove', (ev) => {
  if (!dragging) return;
  const now = performance.now();
  if (now - lastMoveTs < 30) return;
  lastMoveTs = now;
  const c = normCoords(ev);
  showDot(c.px, c.py, true);
  sendTouch('move', c.nx, c.ny);
});

function endDrag(ev) {
  if (!dragging) return;
  dragging = false;
  const c = normCoords(ev);
  showDot(c.px, c.py, false);
  sendTouch('up', c.nx, c.ny);
}
stageEl.addEventListener('pointerup', endDrag);
stageEl.addEventListener('pointercancel', endDrag);

document.getElementById('btn-wake').addEventListener('click', async () => {
  await fetch('/api/wake', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  if (paused && (pauseReason === 'asleep' || pauseReason === 'idle')) setPaused(false);
  refreshStatus();
});

document.getElementById('btn-rotate').addEventListener('click', async () => {
  const r = await fetch('/api/rotate', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  if (r.ok) {
    const d = await r.json();
    currentRotDeg = Number(d.rot_deg) || 0;
    rotBadge.innerHTML = 'rot ' + d.rot_deg + '&deg;';
    if (paused && (pauseReason === 'hidden' || pauseReason === 'idle' || pauseReason === 'asleep' || isOffline)) {
      stopStream();
    } else if (paused) {
      screenEl.src = '/snapshot.jpg?t=' + Date.now();
    }
  }
});

async function refreshStatus() {
  if (document.hidden) return;
  try {
    const r = await fetch('/api/status');
    if (!r.ok) {
      isOffline = true;
      stopStream();
      statusBadge.textContent = 'offline';
      statusBadge.className = 'badge';
      updateOverlay();
      return;
    }
    const d = await r.json();
    const wasOffline = isOffline;
    isOffline = false;
    currentRotDeg = Number(d.rot_deg) || 0;
    rotBadge.innerHTML = 'rot ' + d.rot_deg + '&deg;';
    if (d.mock) {
      statusBadge.textContent = 'mock';
      statusBadge.className = 'badge ok';
      if (wasOffline && !paused) screenEl.src = streamUrl();
      updateOverlay();
    } else if (d.backlight && d.backlight.asleep) {
      if (!paused) setPaused(true, 'asleep');
      statusBadge.textContent = 'paused (screen asleep)';
      statusBadge.className = 'badge sleep';
      updateOverlay();
    } else {
      if (paused && pauseReason === 'asleep') setPaused(false);
      else if (wasOffline && !paused) screenEl.src = streamUrl();
      statusBadge.textContent = paused ? ('paused (' + (pauseReason || 'manual') + ')') : 'live';
      statusBadge.className = paused ? 'badge sleep' : 'badge ok';
      updateOverlay();
    }
  } catch (e) {
    isOffline = true;
    stopStream();
    statusBadge.textContent = 'offline';
    statusBadge.className = 'badge';
    updateOverlay();
  }
}

const modal = document.getElementById('modal');
const modalTitle = document.getElementById('modal-title');
const modalDl = document.getElementById('modal-dl');
const modalContent = document.getElementById('modal-content');

function openModal(title, url, isVideo) {
  modalTitle.textContent = title;
  modalDl.href = url;
  modalContent.innerHTML = '';
  if (isVideo) {
    const v = document.createElement('video');
    v.src = url;
    v.controls = true;
    v.autoplay = true;
    v.playsInline = true;
    modalContent.appendChild(v);
  } else {
    const im = document.createElement('img');
    im.src = url;
    modalContent.appendChild(im);
  }
  modal.classList.add('open');
}

function closeModal() {
  modal.classList.remove('open');
  modalContent.innerHTML = '';
}
document.getElementById('modal-close').addEventListener('click', closeModal);
modal.addEventListener('click', (ev) => { if (ev.target === modal) closeModal(); });

async function loadCaptures() {
  const host = document.getElementById('tab-sentry');
  host.innerHTML = '<div class="empty">Loading captures...</div>';
  const r = await fetch('/api/captures');
  if (!r.ok) { host.innerHTML = '<div class="empty">Failed to load captures.</div>'; return; }
  const data = await r.json();
  if (!data.events || !data.events.length) {
    host.innerHTML = '<div class="empty">No Sentry captures yet.</div>';
    return;
  }
  const grid = document.createElement('div');
  grid.className = 'grid';
  for (const ev of data.events) {
    const card = document.createElement('div');
    card.className = 'card';
    const primary = ev.cameras.find(c => c.camera === ev.primary_camera) || ev.cameras[0];
    if (primary && primary.photo_url) {
      const img = document.createElement('img');
      img.className = 'thumb';
      img.src = primary.photo_url;
      img.loading = 'lazy';
      img.addEventListener('click', () => {
        if (primary.video_url) openModal(primary.label + ' - ' + ev.timestamp, primary.video_url, true);
        else openModal(primary.label + ' - ' + ev.timestamp, primary.photo_url, false);
      });
      card.appendChild(img);
    }
    const body = document.createElement('div');
    body.className = 'card-body';
    const title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = ev.reason.replace(/-/g, ' ').toUpperCase();
    const meta = document.createElement('div');
    meta.className = 'card-meta';
    meta.textContent = ev.timestamp;
    const actions = document.createElement('div');
    actions.className = 'card-actions';
    for (const c of ev.cameras) {
      if (c.video_url) {
        const b = document.createElement('button');
        b.textContent = 'Play ' + c.camera;
        b.addEventListener('click', () => openModal(c.label + ' - ' + ev.timestamp, c.video_url, true));
        actions.appendChild(b);
      }
      if (c.photo_url) {
        const b = document.createElement('button');
        b.textContent = 'Photo ' + c.camera;
        b.addEventListener('click', () => openModal(c.label + ' - ' + ev.timestamp, c.photo_url, false));
        actions.appendChild(b);
      }
    }
    body.appendChild(title);
    body.appendChild(meta);
    body.appendChild(actions);
    card.appendChild(body);
    grid.appendChild(card);
  }
  host.innerHTML = '';
  host.appendChild(grid);
}

async function loadDrives() {
  const host = document.getElementById('tab-drives');
  host.innerHTML = '<div class="empty">Loading drive segments...</div>';
  const r = await fetch('/api/drives');
  if (!r.ok) { host.innerHTML = '<div class="empty">Failed to load drive segments.</div>'; return; }
  const data = await r.json();
  if (!data.drives || !data.drives.length) {
    host.innerHTML = '<div class="empty">No qcamera.ts drive segments found.</div>';
    return;
  }
  host.innerHTML = '';
  for (const d of data.drives) {
    const row = document.createElement('div');
    row.className = 'drive-row';
    const info = document.createElement('div');
    const title = document.createElement('div');
    title.className = 'card-title';
    title.textContent = d.segment;
    const meta = document.createElement('div');
    meta.className = 'card-meta';
    meta.textContent = `${d.mtime}  |  ${d.size_mb} MB`;
    info.appendChild(title);
    info.appendChild(meta);
    const actions = document.createElement('div');
    actions.className = 'card-actions';
    const play = document.createElement('button');
    play.textContent = 'Play';
    play.addEventListener('click', () => openModal(d.segment, d.video_url, true));
    const dl = document.createElement('a');
    dl.className = 'btn';
    dl.href = d.video_url;
    dl.download = d.segment + '.mp4';
    dl.textContent = 'Download MP4';
    actions.appendChild(play);
    actions.appendChild(dl);
    row.appendChild(info);
    row.appendChild(actions);
    host.appendChild(row);
  }
}

document.querySelectorAll('.tab').forEach(tab => {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    tab.classList.add('active');
    const which = tab.dataset.tab;
    document.getElementById('tab-sentry').style.display = which === 'sentry' ? '' : 'none';
    document.getElementById('tab-drives').style.display = which === 'drives' ? '' : 'none';
    if (which === 'drives') loadDrives();
  });
});

document.getElementById('btn-refresh').addEventListener('click', () => { loadCaptures(); loadDrives(); });
refreshStatus();
setInterval(refreshStatus, 5000);
loadCaptures();
</script>
</body>
</html>
"""


class RemoteViewServer:
  """Threading HTTP server serving live DRM MJPEG stream, evdev touch, and media browser."""

  def __init__(
    self,
    *,
    host: str = "127.0.0.1",
    port: int = 8099,
    captures_dir: Path | None = None,
    realdata_dir: Path | None = None,
    rot_deg: int = 270,
    idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
    mock: bool = False,
  ) -> None:
    self.host = host
    self.requested_port = int(port)
    self.captures_dir = captures_dir if captures_dir is not None else _DEFAULT_CAPTURES_DIR
    self.realdata_dir = realdata_dir if realdata_dir is not None else _DEFAULT_REALDATA_DIR
    self.idle_timeout_sec = max(0.0, float(idle_timeout_sec))
    self.mock = mock
    self.grabber = DrmScreenGrabber(rot_deg=rot_deg, mock=mock)
    self.injector = EvdevTouchInjector(mock=mock)
    self._stop_event = threading.Event()
    self._last_activity_ts = time.monotonic()
    self._httpd: ThreadingHTTPServer | None = None
    self._thread: threading.Thread | None = None
    self.port = self.requested_port

  def touch_activity(self) -> None:
    self._last_activity_ts = time.monotonic()

  def idle_seconds(self) -> float:
    return max(0.0, time.monotonic() - self._last_activity_ts)

  def _make_handler(self) -> type[BaseHTTPRequestHandler]:
    owner = self

    class _Handler(BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"

      def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        log.debug(format, *args)

      def address_string(self) -> str:
        return self.client_address[0]

      def _sec_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")

      def _send_bytes(
        self,
        code: int,
        ctype: str,
        body: bytes,
        extra_headers: dict[str, str] | None = None,
      ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._sec_headers()
        if extra_headers:
          for k, v in extra_headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

      def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        self._send_bytes(code, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

      def _read_json_body(self) -> tuple[dict[str, Any] | None, int | None, str | None]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
          return {}, None, None
        try:
          length = int(raw_len.strip())
        except ValueError:
          return None, 400, "invalid Content-Length"
        if length < 0:
          return None, 400, "negative Content-Length"
        if length > MAX_POST_BYTES:
          return None, 413, "payload too large"
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
          return {}, None, None
        try:
          data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
          return None, 400, "invalid JSON"
        if not isinstance(data, dict):
          return None, 400, "JSON object expected"
        return data, None, None

      def _serve_mjpeg(self, fps: int) -> None:
        clamped_fps = max(1, min(20, fps))
        active_interval = 1.0 / float(clamped_fps)
        sleep_interval = 1.0 / SLEEP_STREAM_FPS
        next_bl_check = 0.0
        screen_asleep = False
        self.connection.settimeout(10.0)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Connection", "close")
        self._sec_headers()
        self.end_headers()
        while not owner._stop_event.is_set():
          if owner.idle_timeout_sec > 0 and owner.idle_seconds() >= owner.idle_timeout_sec:
            log.info("Closing MJPEG stream after idle timeout (%.0fs)", owner.idle_timeout_sec)
            return
          t0 = time.monotonic()
          if not owner.mock and t0 >= next_bl_check:
            next_bl_check = t0 + 2.0
            try:
              screen_asleep = bool(owner.grabber.get_backlight_state().get("asleep"))
            except Exception:
              screen_asleep = False
          try:
            jpg = owner.grabber.grab_jpeg(quality=70)
          except Exception as exc:
            log.warning("Frame grab failed: %s", exc)
            time.sleep(0.25)
            continue
          header = (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n"
            + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
          )
          try:
            self.wfile.write(header)
            self.wfile.write(jpg)
            self.wfile.write(b"\r\n")
            self.wfile.flush()
          except (BrokenPipeError, ConnectionResetError, OSError):
            return
          interval = sleep_interval if screen_asleep else active_interval
          remain = interval - (time.monotonic() - t0)
          if remain > 0:
            owner._stop_event.wait(remain)

      def _serve_media(self, filename: str) -> None:
        target = _safe_media_path(owner.captures_dir, filename)
        if target is None:
          self._send_bytes(404, "text/plain; charset=utf-8", b"Not found")
          return
        try:
          st = target.stat()
          fh = target.open("rb")
        except OSError:
          self._send_bytes(404, "text/plain; charset=utf-8", b"Not found")
          return
        with fh:
          total = st.st_size
          ext = target.suffix.lower()
          ctype = {
            ".mp4": "video/mp4",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
          }.get(ext, "application/octet-stream")
          rng = _parse_byte_range(self.headers.get("Range"), total)
          if rng == (-1, -1):
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self._sec_headers()
            self.end_headers()
            return
          if rng is not None:
            start, end = rng
            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            fh.seek(start)
          else:
            length = total
            self.send_response(200)
          self.send_header("Content-Type", ctype)
          self.send_header("Content-Length", str(length))
          self.send_header("Accept-Ranges", "bytes")
          self._sec_headers()
          self.end_headers()
          remaining = length
          while remaining > 0:
            chunk = fh.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
              break
            try:
              self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
              return
            remaining -= len(chunk)

      def _serve_drive_mp4(self, seg_name: str) -> None:
        qcam = _safe_drive_qcamera(owner.realdata_dir, seg_name)
        if qcam is None:
          self._send_bytes(404, "text/plain; charset=utf-8", b"Not found")
          return
        ffmpeg = find_ffmpeg_bin()
        if not ffmpeg:
          self._send_bytes(503, "text/plain; charset=utf-8", b"ffmpeg unavailable")
          return
        cmd = [
          ffmpeg,
          "-v", "error",
          "-i", str(qcam),
          "-c", "copy",
          "-movflags", "frag_keyframe+empty_moov",
          "-f", "mp4",
          "pipe:1",
        ]
        try:
          proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
          self._send_bytes(500, "text/plain; charset=utf-8", b"failed to start ffmpeg")
          return
        assert proc.stdout is not None
        try:
          self.connection.settimeout(10.0)
          self.send_response(200)
          self.send_header("Content-Type", "video/mp4")
          self.send_header("Content-Disposition", f'inline; filename="{html.escape(seg_name)}.mp4"')
          self.send_header("Connection", "close")
          self._sec_headers()
          self.end_headers()
          while not owner._stop_event.is_set():
            chunk = proc.stdout.read(STREAM_CHUNK_BYTES)
            if not chunk:
              break
            self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
          pass
        finally:
          try:
            proc.stdout.close()
          except Exception:
            pass
          _stop_subprocess(proc, term_timeout=2.0, kill_timeout=2.0)

      def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
          owner.touch_activity()
          self._send_bytes(200, "text/html; charset=utf-8", _DASHBOARD_HTML.encode("utf-8"))
          return
        if path == "/stream.mjpg":
          qs = parse_qs(parsed.query)
          try:
            fps = int((qs.get("fps") or ["5"])[0])
          except ValueError:
            fps = 5
          self._serve_mjpeg(fps)
          return
        if path == "/snapshot.jpg":
          owner.touch_activity()
          try:
            jpg = owner.grabber.grab_jpeg(quality=85)
          except Exception as exc:
            self._send_bytes(500, "text/plain; charset=utf-8", f"grab failed: {exc}".encode("utf-8"))
            return
          self._send_bytes(200, "image/jpeg", jpg)
          return
        if path == "/api/status":
          self._send_json(200, {
            "rot_deg": owner.grabber.rot_deg,
            "backlight": owner.grabber.get_backlight_state(),
            "mock": owner.mock,
          })
          return
        if path == "/api/captures":
          owner.touch_activity()
          events = list_capture_events(owner.captures_dir) if owner.captures_dir.is_dir() else []
          out = []
          for ev in events:
            cams = []
            for cam in ev.cameras:
              photo = ev.photos.get(cam)
              vid = ev.videos.get(cam)
              cams.append({
                "camera": cam,
                "label": ev.camera_label(cam),
                "is_linked": ev.is_linked(cam),
                "photo_url": f"/media/{photo.name}" if photo is not None else None,
                "video_url": f"/media/{vid.name}" if vid is not None else None,
              })
            out.append({
              "event_id": ev.event_id,
              "reason": ev.reason,
              "timestamp": ev.timestamp_str,
              "primary_camera": ev.primary_camera,
              "cameras": cams,
            })
          self._send_json(200, {"events": out})
          return
        if path == "/api/drives":
          owner.touch_activity()
          self._send_json(200, {"drives": _list_recent_drives(owner.realdata_dir, limit=50)})
          return
        if path.startswith("/media/"):
          owner.touch_activity()
          raw_name = unquote(path[len("/media/"):])
          self._serve_media(raw_name)
          return
        if path.startswith("/drive/") and path.endswith("/qcamera.mp4"):
          owner.touch_activity()
          seg = unquote(path[len("/drive/"):-len("/qcamera.mp4")])
          self._serve_drive_mp4(seg)
          return
        self._send_bytes(404, "text/plain; charset=utf-8", b"Not found")

      def _validate_post_origin(self) -> tuple[bool, str]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
          return False, "Content-Type must be application/json"
        host_hdr = (self.headers.get("Host") or "").strip()
        if not host_hdr:
          return False, "missing Host header"
        if host_hdr.startswith("["):
          end_bracket = host_hdr.find("]")
          hostname = host_hdr[1:end_bracket].lower() if end_bracket > 1 else ""
        else:
          hostname = host_hdr.rsplit(":", 1)[0].lower() if host_hdr.count(":") == 1 else host_hdr.lower()
        allowed_hosts = {"127.0.0.1", "localhost", "::1"}
        if owner.host and owner.host not in ("0.0.0.0", "::"):
          allowed_hosts.add(owner.host.lower())
        if hostname not in allowed_hosts:
          return False, "disallowed Host header"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
          parsed_origin = urlparse(origin)
          if parsed_origin.scheme not in ("http", "https") or parsed_origin.netloc.lower() != host_hdr.lower():
            return False, "Origin mismatch"
        return True, ""

      def do_POST(self) -> None:  # noqa: N802
        ok, reason = self._validate_post_origin()
        if not ok:
          self._send_json(403, {"ok": False, "error": reason})
          return
        owner.touch_activity()
        parsed = urlparse(self.path)
        data, err_code, err_msg = self._read_json_body()
        if err_code is not None or data is None:
          self._send_json(err_code or 400, {"ok": False, "error": err_msg or "bad request"})
          return

        if parsed.path == "/api/touch":
          action = str(data.get("action") or "").lower().strip()
          rot = owner.grabber.rot_deg
          try:
            if action == "up":
              owner.injector.up()
              self._send_json(200, {"ok": True, "action": "up"})
              return
            nx = float(data.get("nx", 0.5))
            ny = float(data.get("ny", 0.5))
            if action == "down":
              ex, ey = owner.injector.down(nx, ny, rot_deg=rot)
            elif action == "move":
              ex, ey = owner.injector.move(nx, ny, rot_deg=rot)
            elif action == "tap":
              ex, ey = owner.injector.tap(nx, ny, rot_deg=rot)
            else:
              self._send_json(400, {"ok": False, "error": f"unknown action: {action}"})
              return
            self._send_json(200, {"ok": True, "action": action, "ex": ex, "ey": ey})
          except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "invalid coordinates"})
          except OSError as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
          return

        if parsed.path == "/api/rotate":
          if "rot_deg" in data:
            try:
              new_rot = owner.grabber.set_rotation(int(data["rot_deg"]))
            except (TypeError, ValueError):
              self._send_json(400, {"ok": False, "error": "invalid rot_deg"})
              return
          else:
            new_rot = owner.grabber.set_rotation(next_rotation(owner.grabber.rot_deg))
          self._send_json(200, {"ok": True, "rot_deg": new_rot})
          return

        if parsed.path == "/api/wake":
          bl = owner.grabber.wake_screen()
          if data.get("tap"):
            owner.injector.tap(0.5, 0.5, rot_deg=owner.grabber.rot_deg)
          self._send_json(200, {"ok": True, "backlight": bl})
          return

        self._send_json(404, {"ok": False, "error": "not found"})

    return _Handler

  def start(self) -> str:
    self._stop_event.clear()
    httpd = _ReusableThreadingHTTPServer((self.host, self.requested_port), self._make_handler())
    httpd.daemon_threads = True
    self._httpd = httpd
    self.port = int(httpd.server_address[1])
    self._thread = threading.Thread(target=httpd.serve_forever, name="remote-view-http", daemon=True)
    self._thread.start()
    return f"http://{self.host}:{self.port}"

  def stop(self) -> None:
    self._stop_event.set()
    httpd = self._httpd
    thread = self._thread
    self._httpd = None
    self._thread = None
    if httpd is not None:
      try:
        httpd.shutdown()
      except Exception:
        pass
      try:
        httpd.server_close()
      except Exception:
        pass
    if thread is not None:
      thread.join(timeout=2.0)
    self.injector.close()
    self.grabber.close()


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
  allow_reuse_address = True


def _stdin_is_pipe_or_socket(fd: int) -> bool:
  try:
    mode = os.fstat(fd).st_mode
  except OSError:
    return False
  return stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  parser = argparse.ArgumentParser(description="Comma 4 remote DRM screen viewer + touch control")
  parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
  parser.add_argument("--port", type=int, default=8099, help="Bind port (default: 8099)")
  parser.add_argument("--rotate", type=int, default=270, choices=VALID_ROTATIONS, help="Screen rotation (default: 270)")
  parser.add_argument("--captures-dir", type=Path, default=None, help="Override Sentry captures dir")
  parser.add_argument("--realdata-dir", type=Path, default=None, help="Override openpilot realdata dir")
  parser.add_argument("--idle-timeout", type=float, default=DEFAULT_IDLE_TIMEOUT_SEC, help="Auto-exit after N idle seconds (default: 900, 0 disables)")
  parser.add_argument("--mock", action="store_true", help="Run with synthetic screen and mock touch injector")
  return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
  args = parse_args(argv)
  srv = RemoteViewServer(
    host=args.host,
    port=args.port,
    captures_dir=args.captures_dir,
    realdata_dir=args.realdata_dir,
    rot_deg=args.rotate,
    idle_timeout_sec=args.idle_timeout,
    mock=args.mock,
  )
  stop_flag = threading.Event()

  def _handle_sig(_signum: int, _frame: Any) -> None:
    stop_flag.set()

  signal.signal(signal.SIGINT, _handle_sig)
  signal.signal(signal.SIGTERM, _handle_sig)
  if hasattr(signal, "SIGHUP"):
    signal.signal(signal.SIGHUP, _handle_sig)

  watch_stdin_fd: int | None = None
  if sys.stdin is not None:
    try:
      fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
      fd = -1
    if fd >= 0 and _stdin_is_pipe_or_socket(fd):
      watch_stdin_fd = fd

  try:
    tune_cellular_mtu(mock=args.mock)
  except Exception as exc:
    log.debug("tune_cellular_mtu skipped: %s", exc)

  url = srv.start()
  log.info("Comma 4 Remote View running at %s (mock=%s, rot=%d)", url, args.mock, args.rotate)
  log.info("If launched over SSH, forward port %d with: ssh -L %d:127.0.0.1:%d ...", srv.port, srv.port, srv.port)
  try:
    while not stop_flag.is_set():
      if srv.idle_timeout_sec > 0 and srv.idle_seconds() >= srv.idle_timeout_sec:
        log.info("Idle timeout (%.0fs) reached; stopping remote_view", srv.idle_timeout_sec)
        stop_flag.set()
        break
      if watch_stdin_fd is not None:
        try:
          readable, _, _ = select.select([watch_stdin_fd], [], [], 0.5)
        except (OSError, ValueError):
          log.info("SSH stdin closed; stopping remote_view")
          stop_flag.set()
          break
        if readable:
          try:
            chunk = os.read(watch_stdin_fd, 1)
          except OSError:
            chunk = b""
          if not chunk:
            log.info("SSH stdin closed; stopping remote_view")
            stop_flag.set()
            break
      else:
        stop_flag.wait(0.5)
  finally:
    srv.stop()
    log.info("Stopped.")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
