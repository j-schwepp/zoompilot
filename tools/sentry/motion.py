"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Low-power NV12 Y-plane visual motion detection with duty-cycled AGNOS patrol bursts.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from tools.sentry.capture import CAMERAD_LEASE, get_vision_stream_map

log = logging.getLogger("sentry.motion")


@dataclass(frozen=True)
class MotionEvent:
  camera: str
  changed_pct: float
  mean_luma: float
  timestamp: float

  def delta_text(self) -> str:
    return f"{self.camera} motion={self.changed_pct:.1f}% (luma={self.mean_luma:.0f})"


@dataclass
class _CamState:
  prev_frame: np.ndarray | None = None
  prev_ae: tuple[float, bool] | None = None
  consecutive_hits: int = 0
  last_trigger_time: float | None = None

  def set_baseline(self, frame: np.ndarray | None = None, ae: tuple[float, bool] | None = None) -> None:
    self.prev_frame = frame
    self.prev_ae = ae
    self.consecutive_hits = 0


def extract_y_plane(buf: Any) -> np.ndarray:
  """Zero-copy NV12 Y-plane (luminance grayscale) slice without any RGB conversion."""
  h = int(buf.height)
  w = int(buf.width)
  stride = int(buf.stride)
  uv_offset = int(buf.uv_offset)
  return np.frombuffer(buf.data, dtype=np.uint8, count=uv_offset).reshape((-1, stride))[:h, :w]


def downsample_y(y_plane: np.ndarray, target_w: int = 160, target_h: int = 90) -> np.ndarray:
  """Fast pure-NumPy strided downsample + 3x3 box blur returning uint8."""
  h, w = y_plane.shape[:2]
  if h <= 0 or w <= 0:
    return np.zeros((1, 1), dtype=np.uint8)
  step_y = max(1, h // max(1, target_h))
  step_x = max(1, w // max(1, target_w))
  sub = y_plane[::step_y, ::step_x].astype(np.uint16, copy=False)
  if sub.shape[0] < 3 or sub.shape[1] < 3:
    return sub.astype(np.uint8)
  padded = np.pad(sub, ((1, 1), (1, 1)), mode="edge")
  blurred = (
    padded[:-2, :-2]
    + padded[:-2, 1:-1]
    + padded[:-2, 2:]
    + padded[1:-1, :-2]
    + padded[1:-1, 1:-1]
    + padded[1:-1, 2:]
    + padded[2:, :-2]
    + padded[2:, 1:-1]
    + padded[2:, 2:]
  ) // 9
  return blurred.astype(np.uint8)


class MotionDetector:
  """Per-camera Y-plane diff detector with ROI crop, dark-frame, lighting-jump, and persistence guards."""

  def __init__(self, motion_cfg: dict[str, Any] | None = None):
    self._lock = threading.Lock()
    self._cfg: dict[str, Any] = {}
    self._states: dict[str, _CamState] = {}
    self.update_config(motion_cfg or {})

  def update_config(self, motion_cfg: dict[str, Any]) -> None:
    with self._lock:
      self._cfg = dict(motion_cfg)

  def _state_for(self, camera: str) -> _CamState:
    st = self._states.get(camera)
    if st is None:
      st = _CamState()
      self._states[camera] = st
    return st

  def reset_baseline(self, camera: str | None = None) -> None:
    """Clear previous frame, AE reference & hit counter (called at the start of every AGNOS patrol burst)."""
    with self._lock:
      if camera is None:
        for st in self._states.values():
          st.set_baseline()
      else:
        st = self._states.get(camera)
        if st is not None:
          st.set_baseline()

  def _camera_params(self, camera: str) -> tuple[int, float, int, float]:
    """Return (pixel_thresh, min_changed_pct, persistence_frames, roi_top_frac) per camera role."""
    if camera == "driver":
      pixel_thresh = int(self._cfg.get("driver_pixel_diff_threshold", self._cfg.get("pixel_diff_threshold", 18)))
      min_changed_pct = float(self._cfg.get("driver_min_changed_pct", self._cfg.get("min_changed_pct", 1.0)))
      persistence = max(1, int(self._cfg.get("driver_persistence_frames", self._cfg.get("persistence_frames", 2))))
      roi_top_frac = 0.0
    else:
      pixel_thresh = int(self._cfg.get("road_pixel_diff_threshold", self._cfg.get("pixel_diff_threshold", 28)))
      min_changed_pct = float(self._cfg.get("road_min_changed_pct", self._cfg.get("min_changed_pct", 6.0)))
      persistence = max(1, int(self._cfg.get("road_persistence_frames", self._cfg.get("persistence_frames", 3))))
      roi_top_frac = max(0.0, min(0.8, float(self._cfg.get("roi_top_frac", 0.35))))
    return pixel_thresh, min_changed_pct, persistence, roi_top_frac

  def process_y_plane(
    self,
    camera: str,
    y_plane: np.ndarray,
    now: float | None = None,
    ae_state: tuple[float, bool] | None = None,
  ) -> MotionEvent | None:
    if y_plane.ndim != 2 or y_plane.size == 0:
      return None

    ts = time.monotonic() if now is None else now
    with self._lock:
      return self._process_y_plane_locked(camera, y_plane, ts, ae_state=ae_state)

  def _process_y_plane_locked(
    self,
    camera: str,
    y_plane: np.ndarray,
    ts: float,
    ae_state: tuple[float, bool] | None = None,
  ) -> MotionEvent | None:
    st = self._state_for(camera)
    pixel_thresh, min_changed_pct, persistence, roi_top_frac = self._camera_params(camera)

    top_px = int(y_plane.shape[0] * roi_top_frac)
    roi = y_plane[top_px:, :]
    if roi.size == 0:
      return None

    min_luma = float(self._cfg.get("min_luma", 12.0))
    mean_luma = float(roi.mean())
    if mean_luma < min_luma:
      st.set_baseline()
      return None

    cur = downsample_y(roi)
    if st.prev_frame is None or st.prev_frame.shape != cur.shape:
      st.set_baseline(cur, ae_state)
      return None

    # Compare AE strictly against the frozen baseline frame's AE state (prev_ae).
    if ae_state is not None and st.prev_ae is not None:
      cur_ev, cur_hcg = ae_state
      prev_ev, prev_hcg = st.prev_ae
      if cur_hcg != prev_hcg or abs(cur_ev - prev_ev) / max(1.0, prev_ev) >= 0.10:
        st.set_baseline(cur, ae_state)
        return None

    cur_f = cur.astype(np.float32)
    prev_f = st.prev_frame.astype(np.float32)
    cur_mean = float(cur_f.mean())
    prev_mean = float(prev_f.mean())
    luma_shift = abs(cur_mean - prev_mean)
    gain_ratio = max(0.5, min(2.0, cur_mean / max(1.0, prev_mean)))
    # Normalize multiplicative AE/IR exposure ramps so uniform brightening doesn't look like motion.
    diff = np.abs(cur_f - np.clip(prev_f * gain_ratio, 0.0, 255.0))
    changed_pct = float((diff >= pixel_thresh).mean() * 100.0)

    global_luma_jump = float(self._cfg.get("global_luma_jump", 18.0))
    max_changed_pct = float(self._cfg.get("max_changed_pct", 65.0))
    if luma_shift >= global_luma_jump or changed_pct >= max_changed_pct:
      st.set_baseline(cur, ae_state)
      return None

    if changed_pct >= min_changed_pct:
      st.consecutive_hits += 1
    else:
      st.set_baseline(cur, ae_state)
      return None

    if st.consecutive_hits < persistence:
      return None

    cooldown_sec = max(0.0, float(self._cfg.get("cooldown_sec", 30.0)))
    if st.last_trigger_time is not None and (ts - st.last_trigger_time) < cooldown_sec:
      return None

    st.set_baseline(cur, ae_state)
    st.last_trigger_time = ts
    return MotionEvent(
      camera=camera,
      changed_pct=changed_pct,
      mean_luma=mean_luma,
      timestamp=time.time(),
    )


class MockVisionMotionPoller:
  """Connects lazily to an active WSL/mock VisionIPC camerad stream for live motion testing."""

  def __init__(self, detector: MotionDetector):
    self.detector = detector
    self._clients: dict[str, Any] = {}
    self._last_probe = -100.0

  def _ensure_clients(self, cameras: list[str], now: float) -> None:
    if self._clients:
      return
    if (now - self._last_probe) < 5.0:
      return
    self._last_probe = now

    try:
      from msgq.visionipc import VisionIpcClient  # type: ignore[import-not-found]
      available = VisionIpcClient.available_streams("camerad", False)
      stream_map = get_vision_stream_map()
    except Exception:
      return

    if not available:
      return

    for cam in cameras:
      sid = stream_map.get(cam)
      if sid is None or sid not in available:
        continue
      try:
        client = VisionIpcClient("camerad", sid, True)
        if client.connect(False):
          self._clients[cam] = client
          log.info("Mock motion detector attached to VisionIPC stream: %s", cam)
      except Exception as exc:
        log.debug("Could not connect mock motion client for %s: %s", cam, exc)

  def _decode_latest_rgb(self, trigger_cam: str, trigger_buf: Any) -> dict[str, Any]:
    from tools.sentry.capture import _decode_vision_buf_to_rgb

    frames: dict[str, Any] = {}
    try:
      frames[trigger_cam] = _decode_vision_buf_to_rgb(trigger_buf)
    except Exception as exc:
      log.warning("Failed to decode triggering motion frame (%s): %s", trigger_cam, exc)

    for cam, client in list(self._clients.items()):
      if cam == trigger_cam:
        continue
      try:
        buf = client.recv(50)
        if buf is not None:
          frames[cam] = _decode_vision_buf_to_rgb(buf)
      except Exception:
        pass
    return frames

  def poll(self, motion_cfg: dict[str, Any], now: float | None = None) -> tuple[MotionEvent, dict[str, Any]] | None:
    ts = time.monotonic() if now is None else now
    cameras = [str(c).lower() for c in motion_cfg.get("cameras", ["front", "driver"])]
    self._ensure_clients(cameras, ts)
    if not self._clients:
      return None

    for cam in list(self._clients.keys()):
      client = self._clients[cam]
      try:
        buf = client.recv(50)
      except Exception as exc:
        log.debug("Mock motion recv failed for %s: %s", cam, exc)
        self._clients.pop(cam, None)
        continue
      if buf is None:
        continue
      try:
        y_plane = extract_y_plane(buf)
        event = self.detector.process_y_plane(cam, y_plane, now=ts)
      except Exception as exc:
        log.debug("Motion Y-plane check failed for %s: %s", cam, exc)
        continue
      if event is not None:
        rgb_frames = self._decode_latest_rgb(cam, buf)
        return event, rgb_frames

    return None

  def close(self) -> None:
    self._clients.clear()


_CAMERA_STATE_SOCKETS = {
  "front": "narrowRoadCameraState",
  "driver": "cabinCameraState",
  "wide": "wideRoadCameraState",
}


class _CameraAeTracker:
  """Tracks per-camera camerad auto-exposure convergence (integLines * gain and highConversionGain)."""

  def __init__(self) -> None:
    self._last: dict[str, tuple[float, bool]] = {}
    self._last_fid: dict[str, int] = {}
    self._stable: dict[str, int] = {}

  def update(
    self,
    cam: str,
    frame_id: int,
    integ_lines: int,
    gain: float,
    hcg: bool,
    *,
    rel_tol: float = 0.05,
    min_frame_id: int = 10,
  ) -> tuple[bool, bool]:
    """Return (settled_now, jumped) for the latest distinct AE reading on `cam`."""
    if integ_lines <= 0 or gain <= 0.0:
      return self.is_settled(cam), False
    fid = int(frame_id)
    prev_fid = self._last_fid.get(cam)
    if prev_fid is not None and fid <= prev_fid:
      return self.is_settled(cam), False
    self._last_fid[cam] = fid
    ev = float(integ_lines) * float(gain)
    cur_hcg = bool(hcg)
    prev = self._last.get(cam)
    self._last[cam] = (ev, cur_hcg)
    jumped = prev is None or cur_hcg != prev[1] or abs(ev - prev[0]) / max(1.0, prev[0]) >= rel_tol
    if fid < min_frame_id or jumped:
      self._stable[cam] = 0
      return False, jumped
    self._stable[cam] = self._stable.get(cam, 0) + 1
    return self._stable[cam] >= 2, False

  def latest_ae(self, cam: str) -> tuple[float, bool] | None:
    return self._last.get(cam)

  def is_settled(self, cam: str) -> bool:
    return self._stable.get(cam, 0) >= 2


def run_agnos_patrol_session(
  motion_cfg: dict[str, Any],
  detector: MotionDetector,
  stop_event: threading.Event,
  get_vigilant_until: Callable[[], float],
  on_motion: Callable[[MotionEvent, dict[str, Any]], None],
) -> None:
  """Lease camerad briefly for a duty-cycled Y-plane patrol burst (and stay awake while vigilant)."""
  from msgq.visionipc import VisionIpcClient  # type: ignore[import-not-found]
  from tools.sentry.capture import _decode_vision_buf_to_rgb

  cameras = [str(c).lower() for c in motion_cfg.get("cameras", ["front", "driver"])]
  stream_map = get_vision_stream_map()
  active_cams = [(c, stream_map[c]) for c in cameras if c in stream_map]
  if not active_cams:
    return

  ae_settle_sec = max(0.5, float(motion_cfg.get("ae_settle_sec", 3.5)))
  burst_frames = max(2, int(motion_cfg.get("burst_frames", 4)))
  burst_sample_sec = max(0.1, float(motion_cfg.get("burst_sample_sec", 0.4)))

  clients: dict[str, Any] = {}
  ae_socks: dict[str, Any] = {}
  ae_tracker = _CameraAeTracker()
  messaging_mod: Any = None
  try:
    import openpilot.cereal.messaging as _messaging  # type: ignore[import-not-found]
    messaging_mod = _messaging
  except Exception:
    messaging_mod = None

  def _poll_cam_ae(cam: str) -> tuple[float, bool] | None:
    sock = ae_socks.get(cam)
    if sock is None or messaging_mod is None:
      return None
    try:
      msg = messaging_mod.recv_one_or_none(sock)
    except Exception:
      return ae_tracker.latest_ae(cam)
    if msg is None:
      return ae_tracker.latest_ae(cam)
    try:
      cs = getattr(msg, msg.which())
      ae_tracker.update(
        cam,
        int(cs.frameId),
        int(cs.integLines),
        float(cs.gain),
        bool(cs.highConversionGain),
      )
    except Exception:
      pass
    return ae_tracker.latest_ae(cam)

  with CAMERAD_LEASE.lease(settle_sec=ae_settle_sec, stop_event=stop_event) as ok:
    if not ok:
      return
    try:
      connect_deadline = time.monotonic() + 2.0
      while not stop_event.is_set() and len(clients) < len(active_cams):
        for cam, sid in active_cams:
          if cam in clients or stop_event.is_set():
            continue
          try:
            client = VisionIpcClient("camerad", sid, True)
            if client.connect(False):
              clients[cam] = client
              if messaging_mod is not None and cam in _CAMERA_STATE_SOCKETS:
                try:
                  ae_socks[cam] = messaging_mod.sub_sock(_CAMERA_STATE_SOCKETS[cam], conflate=True)
                except Exception as exc:
                  log.debug("Could not subscribe to %s AE state: %s", cam, exc)
          except Exception as exc:
            log.debug("Patrol could not connect %s: %s", cam, exc)
        if len(clients) >= len(active_cams) or time.monotonic() >= connect_deadline:
          break
        stop_event.wait(0.2)

      if not clients:
        log.warning("Patrol burst found 0 VisionIPC camera streams")
        return

      # Wait for camerad AE (integLines * gain and highConversionGain) to settle before seeding baseline.
      # Falls back to a fixed 1.5s drain if cereal CameraState sockets are unavailable.
      max_warmup_sec = max(8.0, ae_settle_sec) if ae_socks else min(1.5, ae_settle_sec)
      warmup_deadline: float | None = None
      connect_end = time.monotonic() + max_warmup_sec
      while not stop_event.is_set():
        got_warmup = False
        for cam, client in clients.items():
          if stop_event.is_set():
            break
          try:
            if client.recv(50) is not None:
              got_warmup = True
          except Exception:
            continue
          if cam in ae_socks:
            _poll_cam_ae(cam)
        now_w = time.monotonic()
        if got_warmup and warmup_deadline is None:
          warmup_deadline = now_w + max_warmup_sec
        if ae_socks and all(ae_tracker.is_settled(c) for c in ae_socks):
          break
        if (warmup_deadline is not None and now_w >= warmup_deadline) or (warmup_deadline is None and now_w >= connect_end):
          break
        stop_event.wait(0.25 if ae_socks else 0.1)

      detector.reset_baseline()
      samples_taken = 0

      while not stop_event.is_set():
        now = time.monotonic()
        for cam, client in clients.items():
          try:
            buf = client.recv(200)
          except Exception as exc:
            log.debug("Patrol recv failed for %s: %s", cam, exc)
            continue
          if buf is None:
            continue
          cur_ae = _poll_cam_ae(cam) if cam in ae_socks else None
          y_plane = extract_y_plane(buf)
          event = detector.process_y_plane(cam, y_plane, now=now, ae_state=cur_ae)
          if event is not None:
            rgb_frames: dict[str, Any] = {}
            try:
              rgb_frames[cam] = _decode_vision_buf_to_rgb(buf)
            except Exception as exc:
              log.warning("Failed to decode patrol trigger frame (%s): %s", cam, exc)
            for other_cam, other_client in clients.items():
              if other_cam == cam:
                continue
              try:
                other_buf = other_client.recv(150)
                if other_buf is not None:
                  rgb_frames[other_cam] = _decode_vision_buf_to_rgb(other_buf)
              except Exception:
                pass
            on_motion(event, rgb_frames)

        samples_taken += 1
        if samples_taken >= burst_frames and time.monotonic() >= get_vigilant_until():
          break
        stop_event.wait(burst_sample_sec)
    finally:
      clients.clear()
      ae_socks.clear()
