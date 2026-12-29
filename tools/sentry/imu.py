"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

IMU monitoring with slow EMA baseline for bump and tilt/tow detection.
"""

from __future__ import annotations

import logging
import math
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("sentry.imu")


@dataclass(frozen=True)
class ImuEvent:
  reason: str
  accel_delta_mps2: float
  tilt_delta_deg: float
  timestamp: float

  def delta_text(self) -> str:
    return f"accel={self.accel_delta_mps2:.2f} m/s^2, tilt={self.tilt_delta_deg:.2f} deg"


def _vec_norm(v: tuple[float, float, float]) -> float:
  return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _angle_deg(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
  na = _vec_norm(a)
  nb = _vec_norm(b)
  if na < 1e-6 or nb < 1e-6:
    return 0.0
  dot = (a[0] * b[0] + a[1] * b[1] + a[2] * b[2]) / (na * nb)
  dot = max(-1.0, min(1.0, dot))
  return math.degrees(math.acos(dot))


class ImuDetector:
  """Detects bump (accel delta) and tilt/tow (angle delta) events against a slow EMA baseline."""

  def __init__(self, imu_cfg: dict[str, Any], cooldown_sec: float, start_time: float | None = None):
    self._lock = threading.Lock()
    self.accel_threshold = float(imu_cfg.get("accel_delta_mps2", 0.6))
    self.tilt_threshold = float(imu_cfg.get("tilt_delta_deg", 2.5))
    self.tilt_sustain_sec = max(0.0, float(imu_cfg.get("tilt_sustain_sec", 3.0)))
    self.ema_alpha = float(imu_cfg.get("ema_alpha", 0.005))
    self.startup_grace_sec = float(imu_cfg.get("startup_grace_sec", 30))
    self.cooldown_sec = float(cooldown_sec)

    self.start_time = time.monotonic() if start_time is None else start_time
    self.ema_vec: tuple[float, float, float] | None = None
    self._tilt_since: float | None = None
    self._tilt_peak_accel: float = 0.0
    self._tilt_peak_deg: float = 0.0
    self.last_trigger_time: float | None = None

  def update_thresholds(self, accel_delta_mps2: float, tilt_delta_deg: float) -> None:
    with self._lock:
      self.accel_threshold = float(accel_delta_mps2)
      self.tilt_threshold = float(tilt_delta_deg)

  def set_startup_grace(self, grace_sec: float) -> None:
    with self._lock:
      self.startup_grace_sec = max(0.0, float(grace_sec))

  def _reset_tilt_state(self) -> None:
    self._tilt_since = None
    self._tilt_peak_accel = 0.0
    self._tilt_peak_deg = 0.0

  def process_sample(self, ax: float, ay: float, az: float, now: float | None = None) -> ImuEvent | None:
    ts = time.monotonic() if now is None else now
    sample = (float(ax), float(ay), float(az))

    if not all(math.isfinite(c) for c in sample):
      return None

    with self._lock:
      return self._process_sample_locked(sample, ts)

  def _process_sample_locked(self, sample: tuple[float, float, float], ts: float) -> ImuEvent | None:
    if self.ema_vec is None:
      self.ema_vec = sample
      return None

    bx, by, bz = self.ema_vec
    accel_delta = math.sqrt((sample[0] - bx) ** 2 + (sample[1] - by) ** 2 + (sample[2] - bz) ** 2)
    tilt_delta = _angle_deg(sample, self.ema_vec)
    mag_delta = abs(_vec_norm(sample) - _vec_norm(self.ema_vec))

    is_spike = accel_delta >= self.accel_threshold or tilt_delta >= self.tilt_threshold

    # Only pull baseline slowly when not actively spiking (or always during startup grace).
    in_grace = (ts - self.start_time) < self.startup_grace_sec
    if in_grace or not is_spike:
      a = self.ema_alpha
      self.ema_vec = (
        (1.0 - a) * bx + a * sample[0],
        (1.0 - a) * by + a * sample[1],
        (1.0 - a) * bz + a * sample[2],
      )

    if in_grace:
      self._reset_tilt_state()
      return None

    in_cooldown = self.last_trigger_time is not None and (ts - self.last_trigger_time) < self.cooldown_sec
    if in_cooldown:
      self._reset_tilt_state()
      return None

    if tilt_delta >= self.tilt_threshold:
      if self._tilt_since is None:
        self._tilt_since = ts
      self._tilt_peak_accel = max(self._tilt_peak_accel, accel_delta)
      self._tilt_peak_deg = max(self._tilt_peak_deg, tilt_delta)
      if accel_delta >= self.accel_threshold and mag_delta >= self.accel_threshold * 0.5:
        self._reset_tilt_state()
        self.last_trigger_time = ts
        return ImuEvent(reason="bump", accel_delta_mps2=accel_delta, tilt_delta_deg=tilt_delta, timestamp=time.time())
      if (ts - self._tilt_since) >= self.tilt_sustain_sec:
        self._reset_tilt_state()
        self.last_trigger_time = ts
        return ImuEvent(reason="tilt", accel_delta_mps2=accel_delta, tilt_delta_deg=tilt_delta, timestamp=time.time())
      return None

    peak_a, peak_t = self._tilt_peak_accel, self._tilt_peak_deg
    self._reset_tilt_state()
    if accel_delta >= self.accel_threshold:
      self.last_trigger_time = ts
      return ImuEvent(reason="bump", accel_delta_mps2=accel_delta, tilt_delta_deg=tilt_delta, timestamp=time.time())
    if peak_a >= self.accel_threshold:
      self.last_trigger_time = ts
      return ImuEvent(reason="bump", accel_delta_mps2=peak_a, tilt_delta_deg=peak_t, timestamp=time.time())
    return None


class _IioAccelReader:
  """Direct Linux IIO accelerometer reader if exposed on /sys/bus/iio/devices/."""

  def __init__(self, device_dir: Path):
    self._x = device_dir / "in_accel_x_raw"
    self._y = device_dir / "in_accel_y_raw"
    self._z = device_dir / "in_accel_z_raw"
    self._scale_path = device_dir / "in_accel_scale"

  @classmethod
  def probe(cls) -> _IioAccelReader | None:
    iio_root = Path("/sys/bus/iio/devices")
    if not iio_root.is_dir():
      return None
    for entry in sorted(iio_root.iterdir()):
      if (entry / "in_accel_x_raw").exists() and (entry / "in_accel_y_raw").exists() and (entry / "in_accel_z_raw").exists():
        log.info("Using Linux IIO accelerometer at %s", entry)
        return cls(entry)
    return None

  def read(self) -> tuple[float, float, float] | None:
    try:
      scale = float(self._scale_path.read_text(encoding="utf-8").strip()) if self._scale_path.exists() else 1.0
      ax = float(self._x.read_text(encoding="utf-8").strip()) * scale
      ay = float(self._y.read_text(encoding="utf-8").strip()) * scale
      az = float(self._z.read_text(encoding="utf-8").strip()) * scale
      return (ax, ay, az)
    except (OSError, ValueError):
      return None


class ImuMonitor:
  """Unified IMU source: injected events in mock mode, IIO or managed sensord on AGNOS."""

  def __init__(self, imu_cfg: dict[str, Any], cooldown_sec: float, mock: bool):
    self.imu_cfg = imu_cfg
    self.mock = mock
    self.detector = ImuDetector(imu_cfg, cooldown_sec=cooldown_sec)
    self._mock_queue: queue.Queue[ImuEvent] = queue.Queue()
    self._iio: _IioAccelReader | None = None
    self._sensord_proc: subprocess.Popen[bytes] | None = None
    self._sm: Any = None
    self._started = False

  def start(self) -> None:
    if self._started:
      return
    self._started = True

    if self.mock:
      log.info("IMU monitor started in mock mode (manual B/T triggers)")
      return

    self._iio = _IioAccelReader.probe()
    if self._iio is not None:
      return

    try:
      import openpilot.cereal.messaging as messaging  # type: ignore[import-not-found]
      repo_root = str(Path(__file__).resolve().parents[2])
      self._sensord_proc = subprocess.Popen(
        [sys.executable, "-m", "openpilot.system.sensord.sensord"],
        cwd=repo_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
      )
      self._sm = messaging.SubMaster(["accelerometer"])
      log.info("Started standalone sensord subprocess (pid=%d)", self._sensord_proc.pid)
    except Exception as exc:
      log.warning("Could not start AGNOS IMU source (continuing with heartbeat only): %s", exc)
      self.stop()

  def inject_bump(self) -> None:
    with self.detector._lock:
      thresh = self.detector.accel_threshold
    delta = max(thresh * 1.5, 0.9)
    self._mock_queue.put(ImuEvent(reason="bump", accel_delta_mps2=delta, tilt_delta_deg=0.4, timestamp=time.time()))

  def inject_tilt(self) -> None:
    with self.detector._lock:
      thresh = self.detector.tilt_threshold
    tilt = max(thresh * 1.6, 4.0)
    self._mock_queue.put(ImuEvent(reason="tilt", accel_delta_mps2=0.3, tilt_delta_deg=tilt, timestamp=time.time()))

  def poll(self) -> ImuEvent | None:
    try:
      return self._mock_queue.get_nowait()
    except queue.Empty:
      pass

    if self.mock:
      return None

    if self._iio is not None:
      sample = self._iio.read()
      if sample is not None:
        return self.detector.process_sample(*sample)
      return None

    if self._sm is not None:
      try:
        self._sm.update(0)
        if self._sm.updated["accelerometer"]:
          v = self._sm["accelerometer"].acceleration.v
          if len(v) >= 3:
            return self.detector.process_sample(v[0], v[1], v[2])
      except Exception as exc:
        log.debug("IMU poll error: %s", exc)
    return None

  def stop(self) -> None:
    from tools.sentry.power import terminate_process_group

    proc = self._sensord_proc
    self._sensord_proc = None
    self._sm = None
    terminate_process_group(proc, "standalone sensord", term_timeout=5.0, kill_timeout=3.0)
    self._started = False
