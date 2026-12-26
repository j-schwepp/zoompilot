"""Narrow typed controller protocol and legacy callback adapter for SentryUI."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable


@runtime_checkable
class SentryControllerProtocol(Protocol):
  """Typed facade replacing raw 27-callback wiring between SentryUI and SentryController."""

  def mock_bump(self) -> None: ...
  def mock_tilt(self) -> None: ...
  def mock_heartbeat(self) -> None: ...
  def mock_failed_heartbeat(self) -> None: ...
  def toggle_mock_voltage(self) -> None: ...
  def toggle_mock_motion(self) -> None: ...
  def arm_now(self) -> None: ...
  def get_email_ui_state(self) -> tuple[str, bool, bool]: ...
  def update_email_settings(self, to_addr: str, enabled: bool) -> str: ...
  def send_test_email(self) -> None: ...
  def get_gmail_ui_state(self) -> tuple[str, bool, bool, bool]: ...
  def update_gmail_settings(self, addr: str | None = None, app_password: str | None = None, enabled: bool | None = None) -> str: ...
  def get_ntfy_qr_state(self) -> tuple[str, str, bool]: ...
  def ensure_ntfy_topic(self) -> tuple[str, str, bool]: ...
  def rotate_ntfy_topic(self) -> tuple[str, str, bool]: ...
  def toggle_ntfy_enabled(self, enabled: bool) -> bool: ...
  def send_test_ntfy(self) -> None: ...
  def start_web_setup(self) -> tuple[str, str]: ...
  def stop_web_setup(self) -> None: ...
  def get_alerts_summary(self) -> dict[str, bool]: ...
  def get_settings_ui_state(self) -> dict[str, object]: ...
  def update_device_settings(self, **kwargs: object) -> dict[str, object]: ...


class CallbackControllerAdapter:
  """Adapts optional individual callbacks into SentryControllerProtocol for tests/standalone UI."""

  def __init__(
    self,
    *,
    on_mock_bump: Callable[[], None] | None = None,
    on_mock_tilt: Callable[[], None] | None = None,
    on_mock_heartbeat: Callable[[], None] | None = None,
    on_mock_failed_heartbeat: Callable[[], None] | None = None,
    on_mock_toggle_voltage: Callable[[], None] | None = None,
    on_mock_toggle_motion: Callable[[], None] | None = None,
    on_mock_arm_now: Callable[[], None] | None = None,
    get_email_state: Callable[[], tuple[str, bool, bool]] | None = None,
    on_save_email: Callable[[str, bool], str] | None = None,
    on_test_email: Callable[[], None] | None = None,
    get_ntfy_state: Callable[[], tuple[str, str, bool]] | None = None,
    on_ensure_ntfy_topic: Callable[[], tuple[str, str, bool]] | None = None,
    on_rotate_ntfy_topic: Callable[[], tuple[str, str, bool]] | None = None,
    on_toggle_ntfy: Callable[[bool], bool] | None = None,
    on_test_ntfy: Callable[[], None] | None = None,
    on_start_web_setup: Callable[[], tuple[str, str]] | None = None,
    on_stop_web_setup: Callable[[], None] | None = None,
    get_alerts_summary: Callable[[], dict[str, bool]] | None = None,
    get_gmail_state: Callable[[], tuple[str, bool, bool, bool]] | None = None,
    on_save_gmail: Callable[..., str] | None = None,
    get_settings_state: Callable[[], dict[str, object]] | None = None,
    on_update_settings: Callable[..., dict[str, object]] | None = None,
  ) -> None:
    self._on_mock_bump = on_mock_bump
    self._on_mock_tilt = on_mock_tilt
    self._on_mock_heartbeat = on_mock_heartbeat
    self._on_mock_failed_heartbeat = on_mock_failed_heartbeat
    self._on_mock_toggle_voltage = on_mock_toggle_voltage
    self._on_mock_toggle_motion = on_mock_toggle_motion
    self._on_mock_arm_now = on_mock_arm_now
    self._get_email_state = get_email_state
    self._on_save_email = on_save_email
    self._on_test_email = on_test_email
    self._get_ntfy_state = get_ntfy_state
    self._on_ensure_ntfy_topic = on_ensure_ntfy_topic
    self._on_rotate_ntfy_topic = on_rotate_ntfy_topic
    self._on_toggle_ntfy = on_toggle_ntfy
    self._on_test_ntfy = on_test_ntfy
    self._on_start_web_setup = on_start_web_setup
    self._on_stop_web_setup = on_stop_web_setup
    self._get_alerts_summary = get_alerts_summary
    self._get_gmail_state = get_gmail_state
    self._on_save_gmail = on_save_gmail
    self._get_settings_state = get_settings_state
    self._on_update_settings = on_update_settings

  def mock_bump(self) -> None:
    if self._on_mock_bump is not None:
      self._on_mock_bump()

  def mock_tilt(self) -> None:
    if self._on_mock_tilt is not None:
      self._on_mock_tilt()

  def mock_heartbeat(self) -> None:
    if self._on_mock_heartbeat is not None:
      self._on_mock_heartbeat()

  def mock_failed_heartbeat(self) -> None:
    if self._on_mock_failed_heartbeat is not None:
      self._on_mock_failed_heartbeat()

  def toggle_mock_voltage(self) -> None:
    if self._on_mock_toggle_voltage is not None:
      self._on_mock_toggle_voltage()

  def toggle_mock_motion(self) -> None:
    if self._on_mock_toggle_motion is not None:
      self._on_mock_toggle_motion()

  def arm_now(self) -> None:
    if self._on_mock_arm_now is not None:
      self._on_mock_arm_now()

  def get_email_ui_state(self) -> tuple[str, bool, bool]:
    return self._get_email_state() if self._get_email_state is not None else ("", False, False)

  def update_email_settings(self, to_addr: str, enabled: bool) -> str:
    return self._on_save_email(to_addr, enabled) if self._on_save_email is not None else ""

  def send_test_email(self) -> None:
    if self._on_test_email is not None:
      self._on_test_email()

  def get_gmail_ui_state(self) -> tuple[str, bool, bool, bool]:
    if self._get_gmail_state is not None:
      return self._get_gmail_state()
    addr, en, creds = self.get_email_ui_state()
    return addr, en, creds, creds

  def update_gmail_settings(self, addr: str | None = None, app_password: str | None = None, enabled: bool | None = None) -> str:
    if self._on_save_gmail is not None:
      return self._on_save_gmail(addr=addr, app_password=app_password, enabled=enabled)
    if self._on_save_email is not None and addr is not None and enabled is not None:
      return self._on_save_email(addr, enabled)
    return ""

  def get_ntfy_qr_state(self) -> tuple[str, str, bool]:
    return self._get_ntfy_state() if self._get_ntfy_state is not None else ("https://ntfy.sh", "", False)

  def ensure_ntfy_topic(self) -> tuple[str, str, bool]:
    if self._on_ensure_ntfy_topic is not None:
      return self._on_ensure_ntfy_topic()
    return self.get_ntfy_qr_state()

  def rotate_ntfy_topic(self) -> tuple[str, str, bool]:
    if self._on_rotate_ntfy_topic is not None:
      return self._on_rotate_ntfy_topic()
    return self.get_ntfy_qr_state()

  def toggle_ntfy_enabled(self, enabled: bool) -> bool:
    return self._on_toggle_ntfy(enabled) if self._on_toggle_ntfy is not None else enabled

  def send_test_ntfy(self) -> None:
    if self._on_test_ntfy is not None:
      self._on_test_ntfy()

  def start_web_setup(self) -> tuple[str, str]:
    return self._on_start_web_setup() if self._on_start_web_setup is not None else ("", "")

  def stop_web_setup(self) -> None:
    if self._on_stop_web_setup is not None:
      self._on_stop_web_setup()

  def get_alerts_summary(self) -> dict[str, bool]:
    if self._get_alerts_summary is not None:
      return self._get_alerts_summary()
    _, n_topic, n_enabled = self.get_ntfy_qr_state()
    e_addr, e_enabled, e_creds = self.get_email_ui_state()
    n_ready = bool(n_enabled and n_topic)
    e_ready = bool(e_enabled and e_addr and e_creds)
    return {
      "ntfy_enabled": bool(n_enabled),
      "ntfy_ready": n_ready,
      "email_enabled": bool(e_enabled),
      "email_ready": e_ready,
      "discord_enabled": False,
      "discord_ready": False,
      "any_ready": n_ready or e_ready,
      "any_needs_setup": (bool(n_enabled) and not n_ready) or (bool(e_enabled) and not e_ready),
    }

  def get_settings_ui_state(self) -> dict[str, object]:
    if self._get_settings_state is not None:
      return dict(self._get_settings_state())
    return {
      "motion_enabled": True,
      "patrol_interval_sec": 30,
      "voltage_enabled": True,
      "min_voltage_v": 12.8,
      "retention_days": 14,
    }

  def update_device_settings(self, **kwargs: object) -> dict[str, object]:
    if self._on_update_settings is not None:
      return dict(self._on_update_settings(**kwargs))
    st = self.get_settings_ui_state()
    st.update(kwargs)
    return st
