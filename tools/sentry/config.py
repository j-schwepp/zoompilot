"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Configuration loading, deep-merge defaults, atomic writes, and secret redaction.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("sentry.config")

_WEBHOOK_RE = re.compile(r"(/webhooks/)[^?\s#]+")
_CONFIG_IO_LOCK = threading.RLock()

AUTO_RETENTION_DAY_OPTIONS: tuple[int, ...] = (0, 3, 7, 14, 30)

DEFAULT_CONFIG: dict[str, Any] = {
  "imu": {
    "accel_delta_mps2": 0.6,
    "tilt_delta_deg": 2.5,
    "tilt_sustain_sec": 3.0,
    "ema_alpha": 0.005,
    "poll_interval_ms": 500,
    "startup_grace_sec": 30,
  },
  "capture": {
    "output_dir": "",
    "cameras": ["front", "driver"],
    "jpeg_quality": 80,
    "cooldown_sec": 60,
    "arming_delay_sec": 90,
    "heartbeat_interval_sec": 3600,
    "max_storage_mb": 1024,
    "retention_days": 14,
  },
  "ntfy": {
    "enabled": False,
    "server_url": "https://ntfy.sh",
    "topic": "",
    "token": "",
    "attach_camera": "front",
    "bump_priority": 4,
    "heartbeat_priority": 2,
    "bump_tags": ["rotating_light", "car"],
    "heartbeat_tags": ["white_check_mark"],
    "timeout_sec": 15,
  },
  "discord": {
    "enabled": False,
    "webhook_url": "",
    "username": "Zoompilot Sentry",
    "attach_all_cameras": True,
    "send_on_heartbeat": False,
    "send_on_failed_heartbeat": True,
    "timeout_sec": 15,
  },
  "email": {
    "enabled": False,
    "provider": "smtp",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "use_tls": True,
    "username": "",
    "password": "",
    "api_key": "",
    "from_addr": "",
    "to_addrs": [],
    "attach_all_cameras": True,
    "send_on_heartbeat": False,
    "send_on_failed_heartbeat": True,
    "timeout_sec": 90,
  },
  "power_and_ui": {
    "screen_timeout_sec": 15,
    "disable_wifi": False,
    "offline_big_cores": True,
    "cpu_governor": "powersave",
    "arming_sound": True,
    "arming_sound_volume": 0.6,
    "enable_athenad": True,
    "fan_on_demand": True,
    "fan_on_temp_c": 62.0,
    "fan_off_temp_c": 58.0,
    "fan_max_temp_c": 92.0,
  },
  "voltage_guard": {
    "enabled": True,
    "min_voltage_v": 12.8,
    "sustain_sec": 120,
    "poll_interval_sec": 15,
    "startup_grace_sec": 30,
    "ignore_below_v": 6.0,
    "send_shutdown_alert": True,
  },
  "motion": {
    "enabled": True,
    "patrol_interval_sec": 30,
    "vigilant_window_sec": 45,
    "burst_frames": 5,
    "burst_sample_sec": 0.4,
    "ae_settle_sec": 3.5,
    "mock_poll_interval_sec": 0.5,
    "cameras": ["front", "driver"],
    "driver_pixel_diff_threshold": 18,
    "driver_min_changed_pct": 1.0,
    "driver_persistence_frames": 2,
    "road_pixel_diff_threshold": 28,
    "road_min_changed_pct": 6.0,
    "road_persistence_frames": 3,
    "pixel_diff_threshold": 24,
    "min_changed_pct": 2.5,
    "max_changed_pct": 65.0,
    "global_luma_jump": 18.0,
    "persistence_frames": 2,
    "roi_top_frac": 0.35,
    "min_luma": 12.0,
    "cooldown_sec": 30,
    "low_voltage_backoff_v": 13.0,
  },
  "video": {
    "enabled": True,
    "duration_sec": 30,
    "fps": 20,
    "bitrate_bps": 1000000,
    "width": 640,
    "height": 360,
    "crf": 28,
    "upload_on_high_priority": True,
    "upload_on_road_motion": False,
    "max_daily_uploads": 25,
    "max_upload_mb": 10.0,
    "compact_upload_fallback": True,
  },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
  """Recursively merge override onto a deep copy of base."""
  result = copy.deepcopy(base)
  for key, value in override.items():
    if isinstance(value, dict) and isinstance(result.get(key), dict):
      result[key] = deep_merge(result[key], value)
    else:
      result[key] = copy.deepcopy(value)
  return result


def redact_secret(value: str, keep_tail: int = 0) -> str:
  """Redact a sensitive string (token or topic) for safe logging."""
  if not value:
    return "<empty>"
  if keep_tail <= 0 or len(value) <= keep_tail + 3:
    return "<redacted>"
  return f"***{value[-keep_tail:]}"


def redact_email(addr: str) -> str:
  """Redact an email address local-part for safe logging."""
  cleaned = str(addr or "").strip()
  if not cleaned:
    return "<empty>"
  if "@" not in cleaned:
    return "<redacted>"
  _, domain = cleaned.rsplit("@", 1)
  return f"<redacted>@{domain}" if domain else "<redacted>"


def redact_webhook_url(url: str) -> str:
  """Redact Discord webhook ID and token for safe logging."""
  cleaned = str(url or "").strip()
  if not cleaned:
    return "<empty>"
  if _WEBHOOK_RE.search(cleaned):
    base = cleaned.split("?", 1)[0].split("#", 1)[0]
    return _WEBHOOK_RE.sub(r"\1<redacted>", base)
  if "://" in cleaned:
    scheme, rest = cleaned.split("://", 1)
    host = rest.split("/", 1)[0]
    return f"{scheme}://{host}/<redacted>"
  return "<redacted>"


def generate_ntfy_topic() -> str:
  """Generate a high-entropy (96-bit) private ntfy topic name."""
  return f"zp-sentry-{secrets.token_hex(12)}"


def write_config_atomic(config_path: Path, data: dict[str, Any]) -> None:
  """Atomically write JSON config with 0600 permissions (best-effort)."""
  config_path.parent.mkdir(parents=True, exist_ok=True)
  content = json.dumps(data, indent=2) + "\n"
  fd, tmp_name = tempfile.mkstemp(dir=str(config_path.parent), prefix=".sentry_cfg_")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(content)
      f.flush()
      try:
        os.fsync(f.fileno())
      except OSError:
        pass
    try:
      os.chmod(tmp_name, 0o600)
    except OSError:
      pass
    os.replace(tmp_name, config_path)
  except Exception:
    try:
      os.unlink(tmp_name)
    except OSError:
      pass
    raise


def _resolve_output_dir(merged: dict[str, Any], data_dir: Path) -> dict[str, Any]:
  output_dir = str(merged.get("capture", {}).get("output_dir") or "").strip()
  if not output_dir:
    output_dir = str(data_dir / "captures")
    merged["capture"]["output_dir"] = output_dir
  Path(output_dir).expanduser().mkdir(parents=True, exist_ok=True)
  return merged


def _read_raw_config(config_path: Path) -> dict[str, Any]:
  if not config_path.is_file():
    return {}
  try:
    loaded = json.loads(config_path.read_text(encoding="utf-8"))
    if isinstance(loaded, dict):
      return loaded
    log.warning("Config at %s is not a JSON object; using defaults", config_path)
  except Exception as exc:
    log.warning("Failed to parse %s (%s); using defaults", config_path, exc)
  return {}


def load_config(data_dir: Path) -> tuple[dict[str, Any], Path]:
  """Load {data_dir}/config.json deep-merged over defaults; auto-create if missing."""
  data_dir.mkdir(parents=True, exist_ok=True)
  config_path = data_dir / "config.json"

  user_cfg: dict[str, Any] = {}
  if config_path.is_file():
    user_cfg = _read_raw_config(config_path)
  else:
    try:
      write_config_atomic(config_path, DEFAULT_CONFIG)
      log.info("Created default Sentry config at %s (alerts disabled)", config_path)
    except OSError as exc:
      log.warning("Could not write default config to %s: %s", config_path, exc)

  merged = deep_merge(DEFAULT_CONFIG, user_cfg)
  return _resolve_output_dir(merged, data_dir), config_path


def update_config_atomic(config_path: Path, mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
  """Serialize read-merge-mutate-write on config.json under a single process-wide lock."""
  with _CONFIG_IO_LOCK:
    merged = deep_merge(DEFAULT_CONFIG, _read_raw_config(config_path))
    mutator(merged)
    write_config_atomic(config_path, merged)
    return _resolve_output_dir(copy.deepcopy(merged), config_path.parent)


def save_ntfy_settings(config_path: Path, topic: str | None = None, enabled: bool | None = None) -> dict[str, Any]:
  """Persist ntfy.topic and/or ntfy.enabled without altering other settings or credentials."""
  def _mutate(merged: dict[str, Any]) -> None:
    merged.setdefault("ntfy", {})
    if topic is not None:
      merged["ntfy"]["topic"] = str(topic).strip()
    if enabled is not None:
      merged["ntfy"]["enabled"] = bool(enabled)

  return update_config_atomic(config_path, _mutate)


def save_gmail_settings(
  config_path: Path,
  gmail_addr: str | None = None,
  app_password: str | None = None,
  enabled: bool | None = None,
) -> dict[str, Any]:
  """Persist simple Gmail SMTP settings on-device without logging or breaking custom providers."""
  def _mutate(merged: dict[str, Any]) -> None:
    e_cfg = merged.setdefault("email", {})
    prev_to = e_cfg.get("to_addrs", [])
    prev_primary = str(prev_to[0]).strip() if isinstance(prev_to, list) and prev_to else ""

    def _ensure_gmail_smtp() -> None:
      e_cfg["provider"] = "smtp"
      e_cfg["smtp_host"] = "smtp.gmail.com"
      e_cfg["smtp_port"] = 587
      e_cfg["use_tls"] = True

    if gmail_addr is not None:
      recipients = [addr.strip() for addr in gmail_addr.split(",") if addr.strip()]
      e_cfg["to_addrs"] = recipients
      primary = recipients[0] if recipients else ""
      cur_provider = str(e_cfg.get("provider") or "smtp").strip().lower()
      cur_user = str(e_cfg.get("username") or "").strip()
      cur_from = str(e_cfg.get("from_addr") or "").strip()
      if primary and cur_provider in ("", "smtp"):
        is_gmail = primary.lower().endswith(("@gmail.com", "@googlemail.com"))
        if is_gmail or not cur_user:
          _ensure_gmail_smtp()
          if not cur_user or cur_user == prev_primary:
            e_cfg["username"] = primary
          if not cur_from or cur_from == prev_primary:
            e_cfg["from_addr"] = primary

    if app_password is not None:
      cleaned_pw = "".join(str(app_password).split())
      e_cfg["password"] = cleaned_pw
      cur_provider = str(e_cfg.get("provider") or "").strip().lower()
      cur_host = str(e_cfg.get("smtp_host") or "").strip()
      if cur_provider != "smtp" or not cur_host:
        _ensure_gmail_smtp()

    if enabled is not None:
      e_cfg["enabled"] = bool(enabled)

  return update_config_atomic(config_path, _mutate)


def save_device_settings(
  config_path: Path,
  motion_enabled: bool | None = None,
  patrol_interval_sec: int | None = None,
  voltage_enabled: bool | None = None,
  min_voltage_v: float | None = None,
  retention_days: int | None = None,
) -> dict[str, Any]:
  """Persist on-device camera motion, voltage guard, and retention settings atomically."""
  def _mutate(merged: dict[str, Any]) -> None:
    m_cfg = merged.setdefault("motion", {})
    v_cfg = merged.setdefault("voltage_guard", {})
    c_cfg = merged.setdefault("capture", {})

    if motion_enabled is not None:
      m_cfg["enabled"] = bool(motion_enabled)
    if patrol_interval_sec is not None:
      m_cfg["patrol_interval_sec"] = max(10, min(600, int(patrol_interval_sec)))
    if voltage_enabled is not None:
      v_cfg["enabled"] = bool(voltage_enabled)
    if min_voltage_v is not None:
      v_cfg["min_voltage_v"] = round(max(6.0, min(16.0, float(min_voltage_v))), 2)
    if retention_days is not None:
      c_cfg["retention_days"] = max(0, min(365, int(retention_days)))

  return update_config_atomic(config_path, _mutate)
