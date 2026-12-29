#!/usr/bin/env python3
"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Standalone entrypoint for low-power Sentry Mode daemon and touch UI.
"""

from __future__ import annotations

import argparse
import copy
import logging
import queue
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked directly as `python3 tools/sentry/sentry_main.py`.
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
  sys.path.insert(0, _REPO_ROOT)

from tools.sentry.capture import (
  CAMERAD_LEASE,
  capture_frames,
  count_capture_events,
  list_capture_events,
  primary_camera_for_reason,
  prune_captures,
  save_rgb_frames,
)
from tools.sentry.config import (
  generate_ntfy_topic,
  load_config,
  save_device_settings,
  save_gmail_settings,
  save_ntfy_settings,
)
from tools.sentry.discord_notifier import send_discord_alert
from tools.sentry.email_notifier import has_transport_credentials, is_email_configured, send_email_alert
from tools.sentry.env import disable_sentry_flag, get_data_dir, get_flag_path, is_mock_mode, trigger_transition
from tools.sentry.imu import ImuMonitor
from tools.sentry.motion import MockVisionMotionPoller, MotionDetector, MotionEvent, run_agnos_patrol_session
from tools.sentry.notifier import send_ntfy_alert
from tools.sentry.power import (
  AthenadProcess,
  BacklightController,
  SentryFanController,
  apply_power_saving,
  get_network_status,
  play_armed_chime,
  set_wifi_enabled,
  shutdown_device,
)
from tools.sentry.sentry_ui import SentryState, SentryUI
from tools.sentry.video import DailyVideoBudget, record_event_clips, should_upload_video, transcode_compact_clip
from tools.sentry.voltage_guard import VoltageGuard, read_supply_voltage_v
from tools.sentry.web_setup import SetupWebServer

log = logging.getLogger("sentry.main")

MAX_PENDING_ALERTS = 10
RETRY_INTERVAL_SEC = 30.0
RETENTION_CHECK_INTERVAL_SEC = 3600.0
SLOW_LTE_COOLDOWN_SEC = 1800.0
COMPACT_UPLOAD_MAX_BYTES = 180 * 1024


def _compact_email_photos(
  photo_files: dict[str, Path],
  tmp_root: Path,
  max_w: int = 640,
  quality: int = 60,
) -> dict[str, Path]:
  """Resize inline JPEGs into tmp_root for reliable delivery over throttled LTE (never mutates originals)."""
  out: dict[str, Path] = {}
  try:
    from PIL import Image
  except Exception:
    return dict(photo_files)
  for cam, src in photo_files.items():
    if not isinstance(src, Path) or not src.is_file():
      continue
    dst = tmp_root / src.name
    try:
      with Image.open(src) as im:
        rgb = im.convert("RGB")
        if rgb.width > max_w:
          new_h = max(1, int(round(rgb.height * (max_w / float(rgb.width)))))
          rgb = rgb.resize((max_w, new_h), Image.Resampling.LANCZOS)
        rgb.save(dst, format="JPEG", quality=quality, optimize=True)
      out[cam] = dst if dst.is_file() and dst.stat().st_size > 0 else src
    except Exception as exc:
      log.debug("Compact photo resize skipped for %s: %s", src.name, exc)
      out[cam] = src
  return out


def _configure_logging() -> None:
  logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
  )


def _put_drop_oldest(q: queue.Queue[Any], item: Any, label: str) -> None:
  try:
    q.put_nowait(item)
    return
  except queue.Full:
    try:
      q.get_nowait()
    except queue.Empty:
      pass
    try:
      q.put_nowait(item)
      log.warning("%s queue full; dropped oldest pending task", label)
    except queue.Full:
      log.warning("%s queue still full; dropping task", label)


class SentryController:
  """Coordinates IMU monitoring, heartbeat timer, camera capture, ntfy, Discord, and email alerts."""

  def __init__(self, cfg: dict[str, Any], cfg_path: Path, mock: bool):
    self.cfg = cfg
    self.cfg_path = cfg_path
    self.mock = mock
    self.stop_event = threading.Event()
    self._capture_queue: queue.Queue[tuple[str, str, bool, str, dict[str, Any] | None]] = queue.Queue(maxsize=16)
    self._capture_lock = threading.Lock()
    self._video_lock = threading.Lock()
    self._video_thread_lock = threading.Lock()
    self._active_video_reason = ""
    self._web_setup_lock = threading.Lock()
    self._video_budget = DailyVideoBudget(state_path=cfg_path.parent / "video_budget.json")
    self._cfg_lock = threading.Lock()
    self._pending_lock = threading.Lock()
    self._pending_emails: list[dict[str, Any]] = []
    self._pending_discord: list[dict[str, Any]] = []
    self._retry_enqueued = threading.Event()
    self._slow_lte_until: float = 0.0
    self._notify_queue: queue.Queue[Callable[[], None]] = queue.Queue(maxsize=32)
    self._capture_count_cache_mtime_ns: int | None = None
    self._capture_count_cache_val = 0
    self._web_setup: SetupWebServer | None = None
    self._athenad = AthenadProcess(mock=mock)
    self._fan = SentryFanController(cfg.get("power_and_ui", {}), mock=mock)
    self._mock_voltage_v = 13.4
    self._last_voltage_v: float | None = None
    self._vigilant_until = 0.0
    self.motion_detector = MotionDetector(cfg.get("motion", {}))
    self._mock_motion = MockVisionMotionPoller(self.motion_detector)
    self.low_voltage_shutdown = threading.Event()
    self.voltage_guard = VoltageGuard(cfg.get("voltage_guard", {}))
    self._force_voltage_poll = threading.Event()
    self.output_dir = Path(str(cfg["capture"]["output_dir"])).expanduser()

    self.imu = ImuMonitor(
      cfg["imu"],
      cooldown_sec=float(cfg["capture"].get("cooldown_sec", 60)),
      mock=mock,
    )
    configured_arm = max(0.0, float(cfg.get("capture", {}).get("arming_delay_sec", 90.0)))
    effective_arm = configured_arm
    self._arm_lock = threading.Lock()
    self._arm_at = time.monotonic() + effective_arm
    self._armed_notified = False
    self.imu.detector.set_startup_grace(max(self.imu.detector.startup_grace_sec, effective_arm))

    self.state = SentryState(
      initial_captures=self._cached_capture_count(force=True),
      initial_network=get_network_status(mock),
    )
    self.state.set_arming_remaining(effective_arm)
    self._thread: threading.Thread | None = None
    self._capture_thread: threading.Thread | None = None
    self._patrol_thread: threading.Thread | None = None
    self._notify_thread: threading.Thread | None = None
    self._video_thread: threading.Thread | None = None

  def _cached_capture_count(self, force: bool = False) -> int:
    try:
      mtime_ns = self.output_dir.stat().st_mtime_ns
    except OSError:
      self._capture_count_cache_mtime_ns = None
      self._capture_count_cache_val = 0
      return 0
    if not force and self._capture_count_cache_mtime_ns == mtime_ns:
      return self._capture_count_cache_val
    count = count_capture_events(self.output_dir)
    self._capture_count_cache_mtime_ns = mtime_ns
    self._capture_count_cache_val = count
    return count

  def _enqueue_or_run_notify(self, fn: Callable[[], None]) -> None:
    if self._notify_thread is not None and self._notify_thread.is_alive():
      _put_drop_oldest(self._notify_queue, fn, "Notification")
      return
    fn()

  def _run_notify_loop(self) -> None:
    while not self.stop_event.is_set():
      try:
        task = self._notify_queue.get(timeout=0.5)
      except queue.Empty:
        continue
      try:
        task()
      except Exception as exc:
        log.warning("Notification worker task failed: %s", exc)

  def _enqueue_or_run_capture(
    self,
    reason: str,
    delta_text: str,
    is_heartbeat: bool,
    force_heartbeat_failure: str = "",
    pre_captured_rgb: dict[str, Any] | None = None,
  ) -> None:
    if self._capture_thread is not None and self._capture_thread.is_alive():
      _put_drop_oldest(
        self._capture_queue,
        (reason, delta_text, is_heartbeat, force_heartbeat_failure, pre_captured_rgb),
        "Capture",
      )
      return
    self._execute_capture(
      reason,
      delta_text,
      is_heartbeat=is_heartbeat,
      force_heartbeat_failure=force_heartbeat_failure,
      pre_captured_rgb=pre_captured_rgb,
    )

  def _run_capture_loop(self) -> None:
    while not self.stop_event.is_set():
      try:
        reason, delta_text, is_heartbeat, force_hb_fail, pre_captured_rgb = self._capture_queue.get(timeout=0.5)
      except queue.Empty:
        continue
      try:
        self._execute_capture(
          reason,
          delta_text,
          is_heartbeat=is_heartbeat,
          force_heartbeat_failure=force_hb_fail,
          pre_captured_rgb=pre_captured_rgb,
        )
      except Exception as exc:
        log.warning("Capture worker task failed: %s", exc)

  def _play_armed_chime_async(self) -> None:
    with self._cfg_lock:
      p_cfg = dict(self.cfg.get("power_and_ui", {}))
    if not bool(p_cfg.get("arming_sound", True)):
      return
    vol = float(p_cfg.get("arming_sound_volume", 0.6))
    threading.Thread(
      target=play_armed_chime,
      kwargs={"volume": vol, "mock": self.mock},
      name="sentry-chime",
      daemon=True,
    ).start()

  def arm_now(self) -> None:
    with self._arm_lock:
      was_armed = self._armed_notified
      self._arm_at = time.monotonic()
      self._armed_notified = True
    self.imu.detector.set_startup_grace(0.0)
    self.motion_detector.reset_baseline()
    self.state.set_arming_remaining(0.0)
    self.state.set_toast("Sentry armed", duration_sec=3.0)
    if not was_armed:
      self._play_armed_chime_async()

  def enqueue_trigger(self, reason: str, delta_text: str, is_heartbeat: bool, force_heartbeat_failure: str = "") -> None:
    label = "failed heartbeat" if force_heartbeat_failure else reason
    self.state.set_toast(f"Capturing {label}...", duration_sec=3.0)
    _put_drop_oldest(
      self._capture_queue,
      (reason, delta_text, is_heartbeat, force_heartbeat_failure, None),
      "Capture",
    )

  def mock_bump(self) -> None:
    self.imu.inject_bump()

  def mock_tilt(self) -> None:
    self.imu.inject_tilt()

  def mock_heartbeat(self) -> None:
    self.enqueue_trigger("heartbeat", "manual", is_heartbeat=True)

  def mock_failed_heartbeat(self) -> None:
    self.enqueue_trigger("heartbeat", "manual", is_heartbeat=True, force_heartbeat_failure="simulated failed heartbeat")

  def toggle_mock_voltage(self) -> None:
    self._mock_voltage_v = 12.4 if self._mock_voltage_v >= 12.8 else 13.4
    self._force_voltage_poll.set()
    label = "low" if self._mock_voltage_v < 12.8 else "OK"
    self.state.set_toast(f"Mock supply: {self._mock_voltage_v:.1f}V ({label})", duration_sec=4.0)

  def toggle_mock_motion(self) -> None:
    cur = bool(self.get_settings_ui_state().get("motion_enabled", True))
    self.update_device_settings(motion_enabled=not cur)

  def get_alerts_summary(self) -> dict[str, bool]:
    with self._cfg_lock:
      n_cfg = dict(self.cfg.get("ntfy", {}))
      e_cfg = dict(self.cfg.get("email", {}))
      d_cfg = dict(self.cfg.get("discord", {}))
    ntfy_enabled = bool(n_cfg.get("enabled", False))
    ntfy_ready = ntfy_enabled and bool(str(n_cfg.get("topic") or "").strip())
    email_enabled = bool(e_cfg.get("enabled", False))
    to_raw = e_cfg.get("to_addrs", [])
    has_to = bool([a for a in to_raw if str(a).strip()]) if isinstance(to_raw, list) else bool(str(to_raw or "").strip())
    email_ready = email_enabled and has_to and has_transport_credentials(e_cfg)
    discord_enabled = bool(d_cfg.get("enabled", False))
    discord_ready = discord_enabled and bool(str(d_cfg.get("webhook_url") or "").strip())
    any_ready = ntfy_ready or email_ready or discord_ready
    any_needs_setup = (
      (ntfy_enabled and not ntfy_ready)
      or (email_enabled and not email_ready)
      or (discord_enabled and not discord_ready)
    )
    return {
      "ntfy_enabled": ntfy_enabled,
      "ntfy_ready": ntfy_ready,
      "email_enabled": email_enabled,
      "email_ready": email_ready,
      "discord_enabled": discord_enabled,
      "discord_ready": discord_ready,
      "any_ready": any_ready,
      "any_needs_setup": any_needs_setup,
    }

  def get_gmail_ui_state(self) -> tuple[str, bool, bool, bool]:
    with self._cfg_lock:
      email_cfg = dict(self.cfg.get("email", {}))
    raw_to = email_cfg.get("to_addrs", [])
    to_text = ", ".join(str(a) for a in raw_to) if isinstance(raw_to, list) else str(raw_to or "")
    enabled = bool(email_cfg.get("enabled", False))
    creds_ok = has_transport_credentials(email_cfg)
    has_password = bool(str(email_cfg.get("password") or "").strip() or str(email_cfg.get("api_key") or "").strip())
    return to_text, enabled, creds_ok, has_password

  def update_gmail_settings(
    self,
    addr: str | None = None,
    app_password: str | None = None,
    enabled: bool | None = None,
  ) -> str:
    try:
      updated = save_gmail_settings(
        self.cfg_path,
        gmail_addr=addr,
        app_password=app_password,
        enabled=enabled,
      )
      with self._cfg_lock:
        self.cfg["email"] = updated["email"]
      if app_password is not None:
        msg = "App password saved"
      elif enabled is not None and addr is None:
        msg = "Gmail alerts enabled" if enabled else "Gmail alerts OFF"
      elif enabled is True:
        msg = "Gmail alerts enabled"
      else:
        msg = "Gmail settings saved"
      self.state.set_toast(msg, duration_sec=4.0)
      return msg
    except Exception as exc:
      log.warning("Failed to save Gmail settings: %s", exc.__class__.__name__)
      msg = "Failed to save Gmail"
      self.state.set_toast(msg, duration_sec=4.0)
      return msg

  def get_settings_ui_state(self) -> dict[str, Any]:
    with self._cfg_lock:
      m_cfg = dict(self.cfg.get("motion", {}))
      v_cfg = dict(self.cfg.get("voltage_guard", {}))
      c_cfg = dict(self.cfg.get("capture", {}))
    return {
      "motion_enabled": bool(m_cfg.get("enabled", True)),
      "patrol_interval_sec": int(float(m_cfg.get("patrol_interval_sec", 30))),
      "voltage_enabled": bool(v_cfg.get("enabled", True)),
      "min_voltage_v": float(v_cfg.get("min_voltage_v", 12.8)),
      "voltage_sustain_sec": int(float(v_cfg.get("sustain_sec", 120))),
      "retention_days": int(float(c_cfg.get("retention_days", 14))),
    }

  def update_device_settings(
    self,
    motion_enabled: bool | None = None,
    patrol_interval_sec: int | None = None,
    voltage_enabled: bool | None = None,
    min_voltage_v: float | None = None,
    retention_days: int | None = None,
  ) -> dict[str, Any]:
    try:
      updated = save_device_settings(
        self.cfg_path,
        motion_enabled=motion_enabled,
        patrol_interval_sec=patrol_interval_sec,
        voltage_enabled=voltage_enabled,
        min_voltage_v=min_voltage_v,
        retention_days=retention_days,
      )
      with self._cfg_lock:
        self.cfg["motion"] = updated["motion"]
        self.cfg["voltage_guard"] = updated["voltage_guard"]
        self.cfg["capture"] = updated["capture"]
        self.motion_detector.update_config(updated["motion"])
        self.voltage_guard.update_config(updated["voltage_guard"])
      if motion_enabled is not None:
        toast = f"Camera motion {'ON' if motion_enabled else 'OFF'}"
      elif patrol_interval_sec is not None:
        toast = f"Patrol every {int(updated['motion']['patrol_interval_sec'])}s"
      elif voltage_enabled is False:
        toast = "Voltage guard OFF"
      elif min_voltage_v is not None:
        toast = f"Voltage cutoff {float(updated['voltage_guard']['min_voltage_v']):.1f}V"
      elif retention_days is not None:
        days = int(updated["capture"]["retention_days"])
        toast = "Auto-delete OFF" if days == 0 else f"Auto-delete after {days}d"
      else:
        toast = "Settings saved"
      self.state.set_toast(toast, duration_sec=3.0)
    except Exception as exc:
      log.warning("Failed to save device settings: %s", exc.__class__.__name__)
      self.state.set_toast("Failed to save settings", duration_sec=4.0)
    return self.get_settings_ui_state()

  def run_retention_sweep(self, now: float | None = None) -> int:
    """Enforce capture retention_days and max_storage_mb without blocking UI."""
    with self._cfg_lock:
      c_cfg = dict(self.cfg.get("capture", {}))
    max_mb = float(c_cfg.get("max_storage_mb", 1024.0))
    ret_days = int(float(c_cfg.get("retention_days", 14)))
    removed = prune_captures(self.output_dir, max_mb, retention_days=ret_days, now=now)
    if removed > 0:
      self.state.set_capture_count(count_capture_events(self.output_dir))
    return removed

  def _extend_vigilant_window(self) -> None:
    with self._cfg_lock:
      vig_sec = max(0.0, float(self.cfg.get("motion", {}).get("vigilant_window_sec", 45.0)))
    if vig_sec > 0:
      self._vigilant_until = max(self._vigilant_until, time.monotonic() + vig_sec)

  def _latest_capture_photo(self) -> Path | None:
    events = list_capture_events(self.output_dir)
    if not events:
      return None
    ev = events[0]
    if ev.primary_camera in ev.photos:
      return ev.photos[ev.primary_camera]
    return next(iter(ev.photos.values()), None)

  def _handle_low_voltage_shutdown(self, voltage_v: float | None, v_cfg: dict[str, Any]) -> None:
    min_v = float(v_cfg.get("min_voltage_v", 12.8))
    sustain_sec = int(float(v_cfg.get("sustain_sec", 120)))
    detail = f"supply voltage {voltage_v:.2f}V stayed below {min_v:.2f}V for {sustain_sec}s; shutting down cleanly"
    log.warning("LOW VOLTAGE GUARD: %s", detail)
    self.state.set_toast("Low voltage - shutting down...", duration_sec=10.0)

    if v_cfg.get("send_shutdown_alert", True):
      latest_photo = self._latest_capture_photo()
      sample_files = {"latest": latest_photo} if latest_photo is not None else {}
      with self._cfg_lock:
        ntfy_cfg = dict(self.cfg.get("ntfy", {}))
        email_cfg = dict(self.cfg.get("email", {}))
        discord_cfg = dict(self.cfg.get("discord", {}))
      alert_threads = [
        threading.Thread(
          target=send_ntfy_alert,
          args=(ntfy_cfg, sample_files),
          kwargs={"reason": "low_voltage", "delta_text": detail, "is_heartbeat": False, "mock": self.mock},
          daemon=True,
        ),
        threading.Thread(
          target=send_discord_alert,
          args=(discord_cfg, sample_files),
          kwargs={"reason": "low_voltage", "delta_text": detail, "is_heartbeat": False, "mock": self.mock},
          daemon=True,
        ),
        threading.Thread(
          target=send_email_alert,
          args=(email_cfg, sample_files),
          kwargs={"reason": "low_voltage", "delta_text": detail, "is_heartbeat": False, "mock": self.mock},
          daemon=True,
        ),
      ]
      for t in alert_threads:
        t.start()
      deadline = time.monotonic() + 5.0
      for t in alert_threads:
        remain = max(0.0, deadline - time.monotonic())
        t.join(timeout=remain)

    self._athenad.stop()
    self.low_voltage_shutdown.set()
    self.stop_event.set()

  def send_test_email(self) -> None:
    self.state.set_toast("Sending test email...", duration_sec=4.0)
    self._enqueue_or_run_notify(self._execute_test_email)

  def get_ntfy_qr_state(self) -> tuple[str, str, bool]:
    with self._cfg_lock:
      n_cfg = dict(self.cfg.get("ntfy", {}))
    server = str(n_cfg.get("server_url") or "https://ntfy.sh").strip().rstrip("/")
    topic = str(n_cfg.get("topic") or "").strip()
    enabled = bool(n_cfg.get("enabled", False))
    return server, topic, enabled

  def ensure_ntfy_topic(self) -> tuple[str, str, bool]:
    server, topic, enabled = self.get_ntfy_qr_state()
    if topic:
      return server, topic, enabled
    new_topic = generate_ntfy_topic()
    try:
      updated = save_ntfy_settings(self.cfg_path, topic=new_topic, enabled=True)
      with self._cfg_lock:
        self.cfg["ntfy"] = updated["ntfy"]
      self.state.set_toast("Generated ntfy topic", duration_sec=4.0)
      return server, new_topic, True
    except Exception as exc:
      log.warning("Failed to save generated ntfy topic: %s", exc)
      return server, new_topic, False

  def rotate_ntfy_topic(self) -> tuple[str, str, bool]:
    server, _, _ = self.get_ntfy_qr_state()
    new_topic = generate_ntfy_topic()
    try:
      updated = save_ntfy_settings(self.cfg_path, topic=new_topic, enabled=True)
      with self._cfg_lock:
        self.cfg["ntfy"] = updated["ntfy"]
      self.state.set_toast("Generated new ntfy topic", duration_sec=4.0)
      return server, new_topic, True
    except Exception as exc:
      log.warning("Failed to rotate ntfy topic: %s", exc)
      return server, new_topic, False

  def toggle_ntfy_enabled(self, enabled: bool) -> bool:
    try:
      updated = save_ntfy_settings(self.cfg_path, enabled=enabled)
      with self._cfg_lock:
        self.cfg["ntfy"] = updated["ntfy"]
      self.state.set_toast("ntfy enabled" if enabled else "ntfy disabled", duration_sec=3.0)
      return enabled
    except Exception as exc:
      log.warning("Failed to toggle ntfy enabled: %s", exc)
      return not enabled

  def send_test_ntfy(self) -> None:
    self.state.set_toast("Sending test push...", duration_sec=4.0)
    self._enqueue_or_run_notify(self._execute_test_ntfy)

  def _get_cfg_snapshot(self) -> dict[str, Any]:
    with self._cfg_lock:
      return copy.deepcopy(self.cfg)

  def apply_updated_config(self, new_cfg: dict[str, Any]) -> None:
    with self._cfg_lock:
      self.cfg = new_cfg
      self.motion_detector.update_config(new_cfg.get("motion", {}))
      self.voltage_guard.update_config(new_cfg.get("voltage_guard", {}))
      imu_cfg = new_cfg.get("imu", {})
      self.imu.detector.update_thresholds(
        float(imu_cfg.get("accel_delta_mps2", 0.6)),
        float(imu_cfg.get("tilt_delta_deg", 2.5)),
      )
      power_cfg = dict(new_cfg.get("power_and_ui", {}))
      enable_athenad = bool(power_cfg.get("enable_athenad", True))
    self._athenad.sync(enable_athenad)
    self._fan.update_config(power_cfg)
    self.state.set_toast("Config updated from browser", duration_sec=4.0)

  def _toast_test_result(self, label: str, dry_hint: str, res: dict[str, Any]) -> dict[str, Any]:
    if res.get("sent"):
      toast = f"Test {label} sent"
    elif res.get("dry_run"):
      toast = dry_hint
    else:
      toast = f"Test {label} failed"
    self.state.set_toast(toast, duration_sec=5.0)
    return res

  def run_channel_test(self, channel: str) -> dict[str, Any]:
    if channel == "email":
      return self._execute_test_email()
    if channel == "ntfy":
      return self._execute_test_ntfy()
    if channel == "discord":
      with self._cfg_lock:
        discord_cfg = dict(self.cfg.get("discord", {}))
      latest_photo = self._latest_capture_photo()
      sample_files = {"latest": latest_photo} if latest_photo is not None else {}
      res = send_discord_alert(discord_cfg, sample_files, reason="test", mock=self.mock)
      return self._toast_test_result("Discord", "Discord dry-run (enable + URL)", res)
    return {"sent": False, "dry_run": False, "error": "unknown_channel"}

  def is_web_setup_running(self) -> bool:
    with self._web_setup_lock:
      return self._web_setup is not None and self._web_setup.is_running

  def get_web_setup_urls(self) -> tuple[str, str]:
    with self._web_setup_lock:
      if self._web_setup is None or not self._web_setup.is_running:
        return "", ""
      return self._web_setup.full_url, self._web_setup.display_url

  def _on_web_setup_stopped(self) -> None:
    with self._web_setup_lock:
      self._web_setup = None
    with self._cfg_lock:
      disable_wifi = bool(self.cfg.get("power_and_ui", {}).get("disable_wifi", False))
    if not self.mock and disable_wifi:
      set_wifi_enabled(False, mock=False)

  def start_web_setup(self) -> tuple[str, str]:
    with self._web_setup_lock:
      if self._web_setup is None:
        self._web_setup = SetupWebServer(
          cfg_path=self.cfg_path,
          get_cfg=self._get_cfg_snapshot,
          on_cfg_updated=self.apply_updated_config,
          on_test_channel=self.run_channel_test,
          mock=self.mock,
          on_captures_changed=self.state.set_capture_count,
          on_stopped=self._on_web_setup_stopped,
        )
      srv = self._web_setup
    if not self.mock:
      set_wifi_enabled(True, mock=False)
    try:
      full_url, display_url = srv.start()
    except OSError as exc:
      with self._web_setup_lock:
        if self._web_setup is srv:
          self._web_setup = None
      with self._cfg_lock:
        disable_wifi = bool(self.cfg.get("power_and_ui", {}).get("disable_wifi", False))
      if not self.mock and disable_wifi:
        set_wifi_enabled(False, mock=False)
      log.warning("Phone setup server failed to start: %s", exc)
      self.state.set_toast("Phone setup failed to start", duration_sec=4.0)
      return "", ""
    if self.mock:
      log.info("Open in browser to configure alerts: %s", full_url)
    self.state.set_toast(f"Setup ready: {display_url}", duration_sec=4.0)
    return full_url, display_url

  def stop_web_setup(self) -> None:
    with self._web_setup_lock:
      srv = self._web_setup
      self._web_setup = None
    if srv is not None:
      srv.stop()
    else:
      with self._cfg_lock:
        disable_wifi = bool(self.cfg.get("power_and_ui", {}).get("disable_wifi", False))
      if not self.mock and disable_wifi:
        set_wifi_enabled(False, mock=False)

  def _release_video_lock(self) -> None:
    with self._video_thread_lock:
      self._active_video_reason = ""
    self._video_lock.release()

  def _queue_retry(
    self,
    target_list: list[dict[str, Any]],
    captured_files: dict[str, Path],
    reason: str,
    delta_text: str,
    *,
    is_heartbeat: bool = False,
    heartbeat_failed: bool = False,
    failure_detail: str = "",
    note: str = "",
  ) -> None:
    item = {
      "captured_files": dict(captured_files),
      "reason": reason,
      "delta_text": delta_text,
      "is_heartbeat": is_heartbeat,
      "heartbeat_failed": heartbeat_failed,
      "failure_detail": failure_detail,
      "note": note,
    }
    with self._pending_lock:
      if len(target_list) >= MAX_PENDING_ALERTS:
        target_list.pop(0)
      target_list.append(item)

  def _has_pending_alerts(self) -> bool:
    with self._pending_lock:
      return bool(self._pending_emails or self._pending_discord)

  def _retry_pending_alerts(self) -> None:
    self._retry_enqueued.clear()
    channels = (
      ("email", "_pending_emails", send_email_alert),
      ("discord", "_pending_discord", send_discord_alert),
    )
    for cfg_key, attr, send_fn in channels:
      with self._pending_lock:
        to_try = list(getattr(self, attr))
        setattr(self, attr, [])
      if not to_try:
        continue
      with self._cfg_lock:
        channel_cfg = dict(self.cfg.get(cfg_key, {}))
      remaining: list[dict[str, Any]] = []
      for item in to_try:
        extra: dict[str, Any] = {"note": item.get("note", "")} if cfg_key == "email" else {}
        res = send_fn(
          channel_cfg,
          item["captured_files"],
          reason=item["reason"],
          delta_text=item["delta_text"],
          is_heartbeat=item["is_heartbeat"],
          heartbeat_failed=item["heartbeat_failed"],
          failure_detail=item["failure_detail"],
          mock=self.mock,
          **extra,
        )
        if res.get("retryable"):
          remaining.append(item)
      if remaining:
        with self._pending_lock:
          merged = remaining + getattr(self, attr)
          setattr(self, attr, merged[-MAX_PENDING_ALERTS:])

  def _execute_test_email(self) -> dict[str, Any]:
    with self._cfg_lock:
      email_cfg = dict(self.cfg.get("email", {}))
    latest_photo = self._latest_capture_photo()
    sample_files = {"latest": latest_photo} if latest_photo is not None else {}
    res = send_email_alert(email_cfg, sample_files, reason="test", mock=self.mock)
    return self._toast_test_result("email", "Email dry-run (check setup)", res)

  def _execute_test_ntfy(self) -> dict[str, Any]:
    with self._cfg_lock:
      ntfy_cfg = dict(self.cfg.get("ntfy", {}))
      cap_cfg = dict(self.cfg.get("capture", {}))
    latest_photo = self._latest_capture_photo()
    if latest_photo is not None:
      sample_files = {"front": latest_photo}
    else:
      sample_files = capture_frames(cap_cfg, mock=self.mock, reason="test", delta_text="setup")
    res = send_ntfy_alert(ntfy_cfg, sample_files, reason="test", is_heartbeat=False, mock=self.mock)
    return self._toast_test_result("ntfy push", "ntfy dry-run (enable + topic)", res)

  def _execute_capture(
    self,
    reason: str,
    delta_text: str,
    is_heartbeat: bool,
    force_heartbeat_failure: str = "",
    pre_captured_rgb: dict[str, Any] | None = None,
  ) -> None:
    if reason in ("test", "test_email"):
      self._execute_test_email()
      return
    if reason == "test_ntfy":
      self._execute_test_ntfy()
      return

    with self._capture_lock:
      with self._cfg_lock:
        capture_cfg = dict(self.cfg.get("capture", {}))
        ntfy_cfg = dict(self.cfg.get("ntfy", {}))
        email_cfg = dict(self.cfg.get("email", {}))
        discord_cfg = dict(self.cfg.get("discord", {}))
        video_cfg = dict(self.cfg.get("video", {}))
      if pre_captured_rgb:
        saved = save_rgb_frames(capture_cfg, pre_captured_rgb, reason=reason)
      else:
        saved = capture_frames(capture_cfg, mock=self.mock, reason=reason, delta_text=delta_text, stop_event=self.stop_event)

      video_enabled = not is_heartbeat and bool(video_cfg.get("enabled", True))
      defer_email_to_video = False
      video_busy_note = ""
      if video_enabled:
        if self._video_lock.acquire(blocking=False):
          defer_email_to_video = True
          with self._video_thread_lock:
            self._active_video_reason = reason
        else:
          with self._video_thread_lock:
            active_reason = self._active_video_reason
          if active_reason:
            video_busy_note = (
              f"Video recording already in progress for an earlier {active_reason} event; "
              "clips will arrive in that email."
            )
          else:
            video_busy_note = (
              "Video recording already in progress for an earlier event; "
              "clips will arrive in that email."
            )
      video_lock_held = defer_email_to_video
      try:
        ts_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        cap_count = self._cached_capture_count(force=True)
        saved_copy = dict(saved)

        def _dispatch_notifications() -> None:
          notify_res = send_ntfy_alert(
            ntfy_cfg,
            saved_copy,
            reason=reason,
            delta_text=delta_text,
            is_heartbeat=is_heartbeat,
            mock=self.mock,
          )

          heartbeat_failed = False
          failure_detail = ""
          if is_heartbeat:
            if force_heartbeat_failure:
              heartbeat_failed = True
              failure_detail = force_heartbeat_failure
            elif not saved_copy:
              heartbeat_failed = True
              failure_detail = "camera capture returned 0 frames"
            elif not notify_res.get("dry_run") and not notify_res.get("sent"):
              heartbeat_failed = True
              failure_detail = "ntfy heartbeat upload failed"

          email_res: dict[str, Any] = {"sent": False, "dry_run": True, "skipped": True}
          if not defer_email_to_video:
            email_res = send_email_alert(
              email_cfg,
              saved_copy,
              reason=reason,
              delta_text=delta_text,
              is_heartbeat=is_heartbeat,
              heartbeat_failed=heartbeat_failed,
              failure_detail=failure_detail,
              note=video_busy_note,
              mock=self.mock,
            )
            if email_res.get("retryable"):
              self._queue_retry(
                self._pending_emails,
                saved_copy,
                reason,
                delta_text,
                is_heartbeat=is_heartbeat,
                heartbeat_failed=heartbeat_failed,
                failure_detail=failure_detail,
                note=video_busy_note,
              )

          discord_res = send_discord_alert(
            discord_cfg,
            saved_copy,
            reason=reason,
            delta_text=delta_text,
            is_heartbeat=is_heartbeat,
            heartbeat_failed=heartbeat_failed,
            failure_detail=failure_detail,
            mock=self.mock,
          )
          if discord_res.get("retryable"):
            self._queue_retry(
              self._pending_discord,
              saved_copy,
              reason,
              delta_text,
              is_heartbeat=is_heartbeat,
              heartbeat_failed=heartbeat_failed,
              failure_detail=failure_detail,
            )

          parts: list[str] = []
          if notify_res.get("sent"):
            parts.append("ntfy ok")
          elif not notify_res.get("dry_run"):
            parts.append("ntfy fail")
          if discord_res.get("sent"):
            parts.append("discord ok")
          elif not discord_res.get("dry_run") and not discord_res.get("skipped"):
            parts.append("discord fail")
          if defer_email_to_video:
            if email_cfg.get("enabled") and is_email_configured(email_cfg):
              parts.append("email pending")
          elif email_res.get("sent"):
            parts.append("email ok")
          elif not email_res.get("dry_run") and not email_res.get("skipped"):
            parts.append("email fail")
          if not parts:
            parts.append("dry-run")

          label = "HB FAIL" if heartbeat_failed else reason.upper()
          toast = f"Saved {len(saved_copy)} ({label.lower()}) - {', '.join(parts)}"
          self.state.record_trigger(label, ts_text, is_heartbeat=(is_heartbeat and not heartbeat_failed), capture_count=cap_count, toast=toast)

        self._enqueue_or_run_notify(_dispatch_notifications)
      except BaseException:
        if video_lock_held:
          self._release_video_lock()
          video_lock_held = False
        raise

    if defer_email_to_video:
      self._spawn_video_clip_locked(reason, delta_text, saved, send_combined_email=True)

  def _spawn_video_clip_locked(
    self,
    reason: str,
    delta_text: str,
    saved_jpgs: dict[str, Path],
    send_combined_email: bool = True,
  ) -> None:
    """Record dual-camera clips and send combined email (inline photos + attached clips). Caller must hold self._video_lock."""
    thread_started = False
    try:
      with self._cfg_lock:
        video_cfg = dict(self.cfg.get("video", {}))
        capture_cfg = dict(self.cfg.get("capture", {}))

      configured_cams = [str(c).strip().lower() for c in capture_cfg.get("cameras", ["front", "driver"]) if str(c).strip()]
      available_cams = list(dict.fromkeys(configured_cams + list(saved_jpgs.keys()))) or ["front", "driver"]
      preferred_cam = primary_camera_for_reason(reason, available_cams)
      cam_list = [preferred_cam] + [c for c in available_cams if c != preferred_cam]
    except BaseException:
      self._release_video_lock()
      raise

    def _worker() -> None:
      clips: dict[str, Path] = {}
      try:
        clips = record_event_clips(
          video_cfg=video_cfg,
          capture_cfg=capture_cfg,
          mock=self.mock,
          reason=reason,
          cameras=cam_list,
          stop_event=self.stop_event,
          paired_jpgs=saved_jpgs,
        )
      except Exception as exc:
        log.warning("Video clip recording failed: %s", exc)
      finally:
        self._release_video_lock()

      def _dispatch_video_uploads() -> None:
        try:
          uploadable_clips: dict[str, Path] = {}
          skip_reason = ""
          max_upload_bytes = float(video_cfg.get("max_upload_mb", 10.0)) * 1024.0 * 1024.0
          total_upload_bytes = 0
          for cam in cam_list:
            clip_path = clips.get(cam)
            if clip_path is None:
              continue
            ok_up, why = should_upload_video(video_cfg, reason, clip_path, self._video_budget)
            if not ok_up:
              if not skip_reason:
                skip_reason = why
              log.info("Video clip (%s) saved locally (%s): %s", cam, why, clip_path.name)
              continue
            try:
              sz = clip_path.stat().st_size
            except OSError:
              continue
            if uploadable_clips and (total_upload_bytes + sz) > max_upload_bytes:
              log.info("Linked video clip (%s) saved locally (combined_size_cap): %s", cam, clip_path.name)
              continue
            uploadable_clips[cam] = clip_path
            total_upload_bytes += sz

          with self._cfg_lock:
            ntfy_cfg = dict(self.cfg.get("ntfy", {}))
            email_cfg = dict(self.cfg.get("email", {}))
            discord_cfg = dict(self.cfg.get("discord", {}))

          # Order primary photo first, then linked photo(s), then uploadable MP4 clip(s).
          photo_only_files: dict[str, Path] = {}
          for cam in cam_list:
            if cam in saved_jpgs:
              photo_only_files[cam] = saved_jpgs[cam]
          for cam, jpg in saved_jpgs.items():
            if cam not in photo_only_files:
              photo_only_files[cam] = jpg
          email_files = dict(photo_only_files)
          for cam, clip_path in uploadable_clips.items():
            email_files[f"{cam}_video"] = clip_path

          r_email: dict[str, Any] = {"sent": False, "dry_run": True, "skipped": True}
          sent_video_email = False
          sent_compact = False
          sent_photo_fallback = False
          if send_combined_email:
            compact_enabled = bool(video_cfg.get("compact_upload_fallback", True))
            prefer_compact = compact_enabled and bool(uploadable_clips) and (time.monotonic() < self._slow_lte_until)
            if not prefer_compact:
              r_email = send_email_alert(
                email_cfg,
                email_files,
                reason=reason,
                delta_text=delta_text,
                is_heartbeat=False,
                mock=self.mock,
              )
              if r_email.get("sent"):
                sent_video_email = bool(uploadable_clips)
              elif r_email.get("retryable") and uploadable_clips and compact_enabled:
                self._slow_lte_until = time.monotonic() + SLOW_LTE_COOLDOWN_SEC
                log.warning("Full video email failed over slow link; falling back to compact LTE preview")
                prefer_compact = True

            if prefer_compact and not r_email.get("sent"):
              with tempfile.TemporaryDirectory(prefix="sentry_compact_") as tmpdir:
                tmp_root = Path(tmpdir)
                compact_photos = _compact_email_photos(photo_only_files, tmp_root)
                compact_clips: dict[str, Path] = {}
                compact_bytes = 0
                for cam, clip_path in uploadable_clips.items():
                  dst = tmp_root / f"{clip_path.stem}_compact.mp4"
                  out_clip = transcode_compact_clip(clip_path, dst)
                  if out_clip is None:
                    continue
                  try:
                    sz = out_clip.stat().st_size
                  except OSError:
                    continue
                  if compact_clips and (compact_bytes + sz) > COMPACT_UPLOAD_MAX_BYTES:
                    log.info("Linked compact clip (%s) skipped (compact_size_cap)", cam)
                    continue
                  compact_clips[cam] = out_clip
                  compact_bytes += sz
                if compact_clips:
                  compact_email_files = dict(compact_photos)
                  for cam, cpath in compact_clips.items():
                    compact_email_files[f"{cam}_video"] = cpath
                  r_email = send_email_alert(
                    email_cfg,
                    compact_email_files,
                    reason=reason,
                    delta_text=delta_text,
                    is_heartbeat=False,
                    note="Compact LTE preview attached (full 30s 720p clips saved on device).",
                    mock=self.mock,
                  )
                  if r_email.get("sent"):
                    sent_compact = True
                    sent_video_email = True

                if not r_email.get("sent") and not r_email.get("dry_run") and not r_email.get("skipped"):
                  r_photo = send_email_alert(
                    email_cfg,
                    compact_photos,
                    reason=reason,
                    delta_text=delta_text,
                    is_heartbeat=False,
                    note="LTE too slow for video upload; full 30s 720p clips saved on device.",
                    mock=self.mock,
                  )
                  if r_photo.get("sent"):
                    r_email = r_photo
                    sent_photo_fallback = True
                  elif r_photo.get("retryable"):
                    self._queue_retry(self._pending_emails, photo_only_files, reason, delta_text)
            elif not uploadable_clips and r_email.get("retryable"):
              self._queue_retry(self._pending_emails, photo_only_files, reason, delta_text)

          r_ntfy: dict[str, Any] = {"sent": False, "dry_run": True}
          r_disc: dict[str, Any] = {"sent": False, "dry_run": True}
          if uploadable_clips:
            vid_reason = f"{reason}-video"
            primary_clip_cam = next(iter(uploadable_clips.keys()))
            r_ntfy = send_ntfy_alert(
              ntfy_cfg,
              {primary_clip_cam: uploadable_clips[primary_clip_cam]},
              reason=vid_reason,
              delta_text=delta_text,
              is_heartbeat=False,
              mock=self.mock,
            )
            r_disc = send_discord_alert(discord_cfg, uploadable_clips, reason=vid_reason, delta_text=delta_text, is_heartbeat=False, mock=self.mock)
            if r_disc.get("retryable"):
              self._queue_retry(self._pending_discord, uploadable_clips, vid_reason, delta_text)
            if sent_video_email or r_ntfy.get("sent") or r_disc.get("sent"):
              used = self._video_budget.record_upload()
              max_daily = int(video_cfg.get("max_daily_uploads", 25))
              n_clips = len(uploadable_clips)
              if sent_compact:
                label = "Compact clip sent"
              else:
                label = f"{n_clips} clips sent" if n_clips > 1 else "Video clip sent"
              self.state.set_toast(f"{label} ({used}/{max_daily} today)", duration_sec=4.0)
            elif sent_photo_fallback:
              self.state.set_toast("Photos sent (videos saved on device)", duration_sec=4.0)
            else:
              self.state.set_toast("Video clips saved (dry-run)" if len(uploadable_clips) > 1 else "Video clip saved (dry-run)", duration_sec=4.0)
          elif clips and not uploadable_clips:
            suffix = " - email ok" if r_email.get("sent") else (" - email fail" if (not r_email.get("dry_run") and not r_email.get("skipped")) else "")
            reason_txt = (skip_reason or "local_only").replace("_", " ")
            self.state.set_toast(f"Video saved locally ({reason_txt}){suffix}", duration_sec=4.0)
          elif r_email.get("sent"):
            self.state.set_toast("Email alert sent", duration_sec=4.0)
          elif send_combined_email and not r_email.get("dry_run") and not r_email.get("skipped"):
            self.state.set_toast("Email alert failed", duration_sec=4.0)
        except Exception as exc:
          log.warning("Video upload worker failed: %s", exc)

      self._enqueue_or_run_notify(_dispatch_video_uploads)

    try:
      vt = threading.Thread(target=_worker, name="sentry-video", daemon=True)
      with self._video_thread_lock:
        self._video_thread = vt
      vt.start()
      thread_started = True
    except BaseException:
      if not thread_started:
        with self._video_thread_lock:
          self._video_thread = None
        self._release_video_lock()
      raise

  def _run_patrol_loop(self) -> None:
    """Dedicated duty-cycled camera motion patrol thread (never blocks IMU or voltage guard)."""
    with self._cfg_lock:
      init_motion_cfg = dict(self.cfg.get("motion", {}))
    next_patrol = time.monotonic() + max(10.0, float(init_motion_cfg.get("patrol_interval_sec", 30.0)))
    next_mock_motion = 0.0

    def _on_agnos_motion(ev: MotionEvent, rgb_frames: dict[str, Any]) -> None:
      self._extend_vigilant_window()
      reason = "cabin-motion" if ev.camera == "driver" else "road-motion"
      self._enqueue_or_run_capture(reason, ev.delta_text(), is_heartbeat=False, pre_captured_rgb=rgb_frames)

    while not self.stop_event.is_set():
      now = time.monotonic()
      with self._arm_lock:
        arm_at = self._arm_at
      arm_rem = max(0.0, arm_at - now)
      with self._cfg_lock:
        motion_cfg = dict(self.cfg.get("motion", {}))

      if not bool(motion_cfg.get("enabled", True)):
        self.stop_event.wait(0.5)
        continue

      if arm_rem > 0.0:
        if not self.mock:
          patrol_sec = max(10.0, float(motion_cfg.get("patrol_interval_sec", 30.0)))
          next_patrol = max(next_patrol, arm_at + patrol_sec)
        self.stop_event.wait(min(0.5, arm_rem))
        continue

      if self.mock:
        if now >= next_mock_motion:
          mock_poll_sec = max(0.1, float(motion_cfg.get("mock_poll_interval_sec", 0.5)))
          next_mock_motion = now + mock_poll_sec
          hit = self._mock_motion.poll(motion_cfg, now=now)
          if hit is not None:
            m_ev, rgb_frames = hit
            self._extend_vigilant_window()
            reason = "cabin-motion" if m_ev.camera == "driver" else "road-motion"
            self._enqueue_or_run_capture(reason, m_ev.delta_text(), is_heartbeat=False, pre_captured_rgb=rgb_frames)
        self.stop_event.wait(0.1)
      else:
        patrol_sec = max(10.0, float(motion_cfg.get("patrol_interval_sec", 30.0)))
        backoff_v = float(motion_cfg.get("low_voltage_backoff_v", 13.0))
        if self._last_voltage_v is not None and self._last_voltage_v < backoff_v:
          patrol_sec *= 2.0
        if now >= next_patrol or now < self._vigilant_until:
          run_agnos_patrol_session(
            motion_cfg,
            self.motion_detector,
            self.stop_event,
            lambda: self._vigilant_until,
            _on_agnos_motion,
          )
          next_patrol = time.monotonic() + patrol_sec
        else:
          self.stop_event.wait(min(0.5, max(0.05, next_patrol - now)))

  def _run_loop(self) -> None:
    with self._cfg_lock:
      init_imu_cfg = dict(self.cfg.get("imu", {}))
      init_cap_cfg = dict(self.cfg.get("capture", {}))
    poll_sec = max(0.05, float(init_imu_cfg.get("poll_interval_ms", 500)) / 1000.0)
    heartbeat_sec = max(0.0, float(init_cap_cfg.get("heartbeat_interval_sec", 3600)))
    next_heartbeat = (time.monotonic() + heartbeat_sec) if heartbeat_sec > 0 else None
    next_net_check = time.monotonic() + 10.0
    next_voltage_check = 0.0
    next_retry = time.monotonic() + RETRY_INTERVAL_SEC
    next_retention_check = 0.0

    while not self.stop_event.is_set():
      event = self.imu.poll()
      if event is not None:
        self._extend_vigilant_window()
        self._enqueue_or_run_capture(event.reason, event.delta_text(), is_heartbeat=False)

      now = time.monotonic()
      should_notify_armed = False
      with self._arm_lock:
        arm_rem = max(0.0, self._arm_at - now)
        if arm_rem <= 0.0 and not self._armed_notified:
          self._armed_notified = True
          should_notify_armed = True
      self.state.set_arming_remaining(arm_rem)
      if should_notify_armed:
        self.motion_detector.reset_baseline()
        self.state.set_toast("Sentry armed", duration_sec=3.0)
        self._play_armed_chime_async()

      if now >= next_voltage_check or self._force_voltage_poll.is_set():
        self._force_voltage_poll.clear()
        with self._cfg_lock:
          v_cfg = dict(self.cfg.get("voltage_guard", {}))
        v_interval = max(1.0, float(v_cfg.get("poll_interval_sec", 15)))
        voltage_v = None if self.mock else self._fan.read_voltage_v()
        if voltage_v is None:
          voltage_v = read_supply_voltage_v(
            self.mock,
            self._mock_voltage_v,
            allow_panda=not self._fan.enabled,
          )
        next_voltage_check = now + (min(2.0, v_interval) if voltage_v is None else v_interval)
        self._last_voltage_v = voltage_v
        v_status = self.voltage_guard.update(voltage_v, now=now)
        self.state.set_voltage(v_status.voltage_v, v_status.is_low, v_status.remaining_sec)
        if v_status.should_shutdown:
          self._handle_low_voltage_shutdown(v_status.voltage_v, v_cfg)
          break

      if next_heartbeat is not None and now >= next_heartbeat:
        overdue = now - next_heartbeat
        next_heartbeat = now + heartbeat_sec
        overdue_msg = f"heartbeat overdue by {int(overdue)}s" if overdue > max(30.0, heartbeat_sec * 0.5) else ""
        self._enqueue_or_run_capture("heartbeat", "periodic", is_heartbeat=True, force_heartbeat_failure=overdue_msg)

      if now >= next_retry:
        next_retry = now + RETRY_INTERVAL_SEC
        if self._has_pending_alerts() and not self._retry_enqueued.is_set():
          self._retry_enqueued.set()
          self._enqueue_or_run_notify(self._retry_pending_alerts)

      if now >= next_retention_check:
        next_retention_check = now + RETENTION_CHECK_INTERVAL_SEC
        self.run_retention_sweep()

      if now >= next_net_check:
        next_net_check = now + 10.0
        self.state.set_network(get_network_status(self.mock))
        self.state.set_capture_count(self._cached_capture_count())
        with self._cfg_lock:
          enable_athenad = bool(self.cfg.get("power_and_ui", {}).get("enable_athenad", True))
        self._athenad.sync(enable_athenad)

      self.stop_event.wait(poll_sec)

  def start(self) -> None:
    self.imu.start()
    with self._cfg_lock:
      enable_athenad = bool(self.cfg.get("power_and_ui", {}).get("enable_athenad", True))
    self._athenad.sync(enable_athenad)
    self._fan.start()
    self._notify_thread = threading.Thread(target=self._run_notify_loop, name="sentry-notify", daemon=True)
    self._notify_thread.start()
    self._capture_thread = threading.Thread(target=self._run_capture_loop, name="sentry-capture", daemon=True)
    self._capture_thread.start()
    self._patrol_thread = threading.Thread(target=self._run_patrol_loop, name="sentry-patrol", daemon=True)
    self._patrol_thread.start()
    self._thread = threading.Thread(target=self._run_loop, name="sentry-monitor", daemon=True)
    self._thread.start()

  def stop(self) -> None:
    self.stop_event.set()
    self._athenad.stop()
    self.stop_web_setup()
    for attr in ("_thread", "_patrol_thread", "_capture_thread", "_video_thread", "_notify_thread"):
      if attr == "_video_thread":
        with self._video_thread_lock:
          t = self._video_thread
          self._video_thread = None
      else:
        t = getattr(self, attr)
        setattr(self, attr, None)
      if t is not None:
        t.join(timeout=3.0)
    self._fan.stop()
    if not self.mock:
      CAMERAD_LEASE.force_shutdown()
    self._mock_motion.close()
    self.imu.stop()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  parser = argparse.ArgumentParser(description="Zoompilot Low-Power Sentry Mode")
  parser.add_argument("--mock", action="store_true", help="Run in PC/WSL mock mode (no hardware ops)")
  parser.add_argument("--headless", action="store_true", help="Run monitor daemon without opening UI window")
  parser.add_argument("--duration", type=float, default=0.0, help="Optional max runtime in seconds (headless)")
  parser.add_argument("--flag-path", type=str, default=None, help="Override SENTRY_FLAG_PATH")
  parser.add_argument("--data-dir", type=str, default=None, help="Override SENTRY_DATA_DIR")
  return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
  _configure_logging()
  args = parse_args(argv)

  mock = is_mock_mode(cli_mock=args.mock)
  flag_path = get_flag_path(mock=mock, override=args.flag_path)
  data_dir = get_data_dir(mock=mock, override=args.data_dir)
  cfg, cfg_path = load_config(data_dir)

  log.info("Starting Sentry Mode (mock=%s, flag=%s, config=%s)", mock, flag_path, cfg_path)
  apply_power_saving(cfg["power_and_ui"], mock=mock)

  controller = SentryController(cfg, cfg_path=cfg_path, mock=mock)
  backlight = BacklightController(mock=mock)
  disable_requested = False

  def _handle_sig(_signum: int, _frame: Any) -> None:
    controller.stop_event.set()

  signal.signal(signal.SIGTERM, _handle_sig)

  controller.start()
  try:
    if args.headless:
      start = time.monotonic()
      while not controller.stop_event.is_set():
        if args.duration > 0 and (time.monotonic() - start) >= args.duration:
          break
        time.sleep(0.1)
    else:
      if mock:
        log.info("Mock keyboard shortcuts:")
        log.info("  [B] Bump  [T] Tilt  [H] Heartbeat  [F] Failed heartbeat  [M] Motion  [A] Arm now")
        log.info("  [C] Captures  [Q] ntfy QR  [E] Email  [W] Web Setup  [V] 13.4V/12.4V  [S] Sleep")
      ui = SentryUI(
        state=controller.state,
        backlight=backlight,
        screen_timeout_sec=float(cfg["power_and_ui"].get("screen_timeout_sec", 15)),
        mock=mock,
        captures_dir=controller.output_dir,
        shutdown_event=controller.low_voltage_shutdown,
        controller=controller,
        stop_event=controller.stop_event,
      )
      disable_requested = ui.run()
  except KeyboardInterrupt:
    log.info("Interrupted by user; exiting cleanly")
  finally:
    controller.stop()
    backlight.wake()

  if controller.low_voltage_shutdown.is_set():
    shutdown_device(mock=mock)
    log.info("Sentry Mode shut down cleanly due to low supply voltage")
    return 0

  if disable_requested:
    disable_sentry_flag(flag_path)
    trigger_transition(mock=mock)

  log.info("Sentry Mode exited cleanly")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
