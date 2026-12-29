"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Composable Screen stack with self-contained state, layout, input, and rendering.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import raylib_nb as rl  # type: ignore[import-not-found]

from tools.sentry.capture import (
  DELETE_RETENTION_STOPS,
  CaptureEvent,
  DeleteRetentionStop,
  delete_capture_events,
  list_capture_events,
  select_events_to_delete,
)
from tools.sentry.mici_keyboard_ui import MiciInputState, render_mici_input_dialog
from tools.sentry.video import VideoClipPlayer

log = logging.getLogger("sentry.ui.screens")

_COL_BG = rl.Color(0, 0, 0, 255)
_COL_LABEL = rl.Color(255, 255, 255, int(255 * 0.9))
_COL_SUBTEXT = rl.Color(170, 170, 170, 255)
_COL_MUTED = rl.Color(122, 122, 122, 255)
_COL_CARD_FALLBACK = rl.Color(29, 29, 29, 255)
_COL_CARD_PRESSED_FALLBACK = rl.Color(48, 48, 48, 255)
_COL_BORDER_FALLBACK = rl.Color(66, 66, 66, 255)
_COL_RED_FALLBACK = rl.Color(178, 36, 36, 255)
_COL_EMERALD = rl.Color(50, 215, 75, 255)
_COL_AMBER = rl.Color(255, 159, 10, 255)
_COL_RED = rl.Color(229, 57, 53, 255)


def _short_network_label(network_status: str, mock: bool) -> tuple[str, bool]:
  if mock:
    return "MOCK", False
  if "Connected" in network_status:
    return "LTE OK", True
  if "Standby" in network_status:
    return "LTE IDLE", False
  if "Offline" in network_status:
    return "OFFLINE", False
  return "NET", False


def _short_topic_hint(server_url: str, topic: str) -> str:
  host = server_url.replace("https://", "").replace("http://", "").rstrip("/") or "ntfy.sh"
  if not topic:
    return host
  if len(topic) <= 10:
    return f"{host}/{topic}"
  return f"{host}/{topic[:10]}...{topic[-4:]}"


@runtime_checkable
class SentryControllerProtocol(Protocol):
  """Typed facade between SentryUI and SentryController."""

  def mock_bump(self) -> None: ...
  def mock_tilt(self) -> None: ...
  def mock_heartbeat(self) -> None: ...
  def mock_failed_heartbeat(self) -> None: ...
  def toggle_mock_voltage(self) -> None: ...
  def toggle_mock_motion(self) -> None: ...
  def arm_now(self) -> None: ...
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
  def is_web_setup_running(self) -> bool: ...
  def get_web_setup_urls(self) -> tuple[str, str]: ...
  def get_alerts_summary(self) -> dict[str, bool]: ...
  def get_settings_ui_state(self) -> dict[str, object]: ...
  def update_device_settings(self, **kwargs: object) -> dict[str, object]: ...


class _NullController:
  """Minimal no-op default controller for standalone UI layout tests."""

  def mock_bump(self) -> None: pass
  def mock_tilt(self) -> None: pass
  def mock_heartbeat(self) -> None: pass
  def mock_failed_heartbeat(self) -> None: pass
  def toggle_mock_voltage(self) -> None: pass
  def toggle_mock_motion(self) -> None: pass
  def arm_now(self) -> None: pass
  def send_test_email(self) -> None: pass
  def get_gmail_ui_state(self) -> tuple[str, bool, bool, bool]: return "", False, False, False
  def update_gmail_settings(self, addr: str | None = None, app_password: str | None = None, enabled: bool | None = None) -> str: return ""
  def get_ntfy_qr_state(self) -> tuple[str, str, bool]: return "https://ntfy.sh", "", False
  def ensure_ntfy_topic(self) -> tuple[str, str, bool]: return "https://ntfy.sh", "", False
  def rotate_ntfy_topic(self) -> tuple[str, str, bool]: return "https://ntfy.sh", "", False
  def toggle_ntfy_enabled(self, enabled: bool) -> bool: return enabled
  def send_test_ntfy(self) -> None: pass
  def start_web_setup(self) -> tuple[str, str]: return "", ""
  def stop_web_setup(self) -> None: pass
  def is_web_setup_running(self) -> bool: return True
  def get_web_setup_urls(self) -> tuple[str, str]: return "", ""
  def get_alerts_summary(self) -> dict[str, bool]:
    return {
      "ntfy_enabled": False, "ntfy_ready": False,
      "email_enabled": False, "email_ready": False,
      "discord_enabled": False, "discord_ready": False,
      "any_ready": False, "any_needs_setup": False,
    }
  def get_settings_ui_state(self) -> dict[str, object]:
    return {
      "motion_enabled": True, "patrol_interval_sec": 30,
      "voltage_enabled": True, "min_voltage_v": 12.8, "retention_days": 14,
    }
  def update_device_settings(self, **kwargs: object) -> dict[str, object]:
    st = self.get_settings_ui_state()
    st.update(kwargs)
    return st


@dataclass(frozen=True)
class FrameInput:
  """Normalized pointer and timing input passed to the top Screen each frame."""

  mouse_pos: Any
  lx: float
  ly: float
  clicked: bool
  mouse_down: bool
  released: bool
  dt: float
  now: float


class Screen:
  """Base class for composable stack-managed UI screens and modal overlays."""

  name: str = "screen"
  renders_underlay: bool = False

  def needs_60fps(self, ui: Any) -> bool:  # noqa: ARG002
    return False

  def is_interacting(self, ui: Any) -> bool:  # noqa: ARG002
    return False

  def on_enter(self, ui: Any) -> None:
    pass

  def on_exit(self, ui: Any) -> None:
    pass

  def on_resume(self, ui: Any) -> None:
    pass

  def on_sleep(self, ui: Any) -> None:
    pass

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    pass

  def render(self, ui: Any, inp: FrameInput) -> None:
    pass


def _handle_mock_shortcuts(ui: Any) -> None:
  if not ui.mock:
    return
  if rl.is_key_pressed(rl.KEY_B):
    ui.controller.mock_bump()
  if rl.is_key_pressed(rl.KEY_T):
    ui.controller.mock_tilt()
  if rl.is_key_pressed(rl.KEY_H):
    ui.controller.mock_heartbeat()
  if rl.is_key_pressed(rl.KEY_F):
    ui.controller.mock_failed_heartbeat()
  if rl.is_key_pressed(rl.KEY_V):
    ui.controller.toggle_mock_voltage()
  if rl.is_key_pressed(rl.KEY_M):
    ui.controller.toggle_mock_motion()
  if rl.is_key_pressed(rl.KEY_A):
    ui.controller.arm_now()


class MainScreen(Screen):
  name = "main"

  @staticmethod
  def compute_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    dock_y = s(144)
    dock_h = s(84)
    return (
      rl.Rectangle(s(14), dock_y, s(224), dock_h),
      rl.Rectangle(s(250), dock_y, s(84), dock_h),
      rl.Rectangle(s(344), dock_y, s(84), dock_h),
      rl.Rectangle(s(438), dock_y, s(84), dock_h),
    )

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    c_r, a_r, s_r, d_r = self.compute_rects(ui)
    if ui.mock:
      if rl.is_key_pressed(rl.KEY_S):
        ui.backlight.sleep()
        return
      if rl.is_key_pressed(rl.KEY_C):
        ui._open_gallery()
        return
      if rl.is_key_pressed(rl.KEY_Q):
        ui._open_qr_overlay()
        return
      if rl.is_key_pressed(rl.KEY_E):
        ui._open_email_editor()
        return
      if rl.is_key_pressed(rl.KEY_W):
        ui._open_web_setup()
        return
      _handle_mock_shortcuts(ui)

    if inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, a_r):
        ui._open_alerts_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, s_r):
        ui._open_settings_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, c_r):
        ui._open_gallery()
      elif rl.check_collision_point_rec(inp.mouse_pos, d_r):
        ui._open_confirm_disable()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_semibold is not None and ui._font_regular is not None
    snap = ui.state.snapshot()
    captures_rect, alerts_rect, settings_rect, disable_rect = self.compute_rects(ui)
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down

    rl.clear_background(_COL_BG)

    if not ui._draw_icon_fitted("sentry", s(32), s(33), s(32), s(34), _COL_LABEL):
      rl.draw_circle(int(s(32)), int(s(33)), s(8.0), _COL_RED)
    ui._draw_text(ui._font_bold, "sentry", s(56), s(10), s(42), _COL_LABEL)

    if "Connected" in snap.network_status and not ui.mock:
      cell_key = "cell_full"
    elif ui.mock or "Standby" in snap.network_status:
      cell_key = "cell_medium"
    else:
      cell_key = "cell_none"
    if not ui._draw_icon_fitted(cell_key, s(505), s(31), s(34), s(23), _COL_LABEL):
      pill_text, _ = _short_network_label(snap.network_status, ui.mock)
      ui._draw_text(ui._font_semibold, pill_text.lower(), s(486), s(22), s(14), _COL_SUBTEXT)
    if ui.mock:
      mw, _ = ui._text_size(ui._font_semibold, "mock", s(11), spacing=0.5)
      rl.draw_text_ex(ui._font_semibold, "mock", rl.Vector2(s(505) - mw / 2.0, s(45)), s(11), 0.5, _COL_MUTED)

    if snap.voltage_v is not None:
      right_edge = s(478)
      if snap.voltage_low and snap.shutdown_remaining_sec is not None:
        v_text = f"{snap.voltage_v:.1f}V ({int(round(snap.shutdown_remaining_sec))}s)"
        is_crit = snap.shutdown_remaining_sec <= 30
        v_color = _COL_RED if is_crit else _COL_AMBER
        warn_key = "warn_red" if is_crit else "warn_orange"
        vw, vh = ui._text_size(ui._font_semibold, v_text, s(17))
        vx = right_edge - vw
        ui._draw_text(ui._font_semibold, v_text, vx, s(31) - vh / 2.0, s(17), v_color)
        ui._draw_icon_fitted(warn_key, vx - s(15), s(31), s(20), s(20), rl.WHITE)
      elif snap.voltage_low:
        v_text = f"{snap.voltage_v:.1f}V"
        vw, vh = ui._text_size(ui._font_semibold, v_text, s(17))
        vx = right_edge - vw
        ui._draw_text(ui._font_semibold, v_text, vx, s(31) - vh / 2.0, s(17), _COL_AMBER)
        ui._draw_icon_fitted("warn_orange", vx - s(15), s(31), s(20), s(20), rl.WHITE)
      else:
        v_text = f"{snap.voltage_v:.1f}V"
        vw, vh = ui._text_size(ui._font_semibold, v_text, s(18))
        ui._draw_text(ui._font_semibold, v_text, right_edge - vw, s(31) - vh / 2.0, s(18), _COL_SUBTEXT)

    inner_x = s(18)
    inner_w = ui.width - s(36)
    has_event = snap.last_trigger_time != "--" or (snap.last_trigger_reason and snap.last_trigger_reason != "None yet")
    if has_event and snap.last_trigger_time != "--":
      line1 = f"{snap.last_trigger_reason.lower().replace('-', ' ')} at {snap.last_trigger_time}"
      line1_col = _COL_LABEL
    elif has_event:
      line1 = snap.last_trigger_reason.lower().replace("-", " ")
      line1_col = _COL_LABEL
    elif snap.arming_remaining_sec > 0.0:
      line1 = f"arming in {int(math.ceil(snap.arming_remaining_sec))}s"
      line1_col = _COL_AMBER
    else:
      line1 = "armed  |  no triggers"
      line1_col = _COL_LABEL
    line1 = ui._fit_text(ui._font_semibold, line1, s(26), inner_w)
    ui._draw_text(ui._font_semibold, line1, inner_x, s(62), s(26), line1_col)

    line2 = f"alerts {snap.alert_count}   |   captures {snap.capture_count}"
    line2 = ui._fit_text(ui._font_regular, line2, s(19), inner_w)
    ui._draw_text(ui._font_regular, line2, inner_x, s(94), s(19), _COL_SUBTEXT)

    if snap.toast:
      t_low = snap.toast.lower()
      toast_color = _COL_EMERALD if (" ok" in t_low or "sent" in t_low or "enabled" in t_low or "saved" in t_low) else _COL_AMBER
      toast_text = ui._fit_text(ui._font_semibold, snap.toast, s(15), inner_w)
      ui._draw_text(ui._font_semibold, toast_text, inner_x, s(120), s(15), toast_color)

    cap_pressed = ui._is_pressed(captures_rect, mouse_pos, mouse_down)
    ui._draw_mici_rect_button(captures_rect, pressed=cap_pressed)
    ui._draw_text(ui._font_regular, f"{snap.capture_count} saved", captures_rect.x + s(18), captures_rect.y + s(14), s(15), _COL_SUBTEXT)
    ui._draw_icon_fitted("cameras", captures_rect.x + captures_rect.width - s(30), captures_rect.y + s(26), s(28), s(28), _COL_LABEL)
    ui._draw_text(ui._font_bold, "captures", captures_rect.x + s(18), captures_rect.y + s(46), s(24), _COL_LABEL)

    summary = ui.controller.get_alerts_summary()
    ui._draw_mici_circle_button(alerts_rect, pressed=ui._is_pressed(alerts_rect, mouse_pos, mouse_down))
    a_cx = alerts_rect.x + alerts_rect.width / 2.0
    if summary.get("any_ready"):
      ui._draw_icon_fitted("toggle_dot_on", a_cx, alerts_rect.y + s(13), s(24), s(24), rl.WHITE)
    elif summary.get("any_needs_setup"):
      ui._draw_amber_glow_dot(a_cx, alerts_rect.y + s(13))
    else:
      ui._draw_icon_fitted("toggle_dot_off", a_cx, alerts_rect.y + s(13), s(24), s(24), rl.WHITE)
    ui._draw_icon_fitted("alerts_bell", a_cx, alerts_rect.y + alerts_rect.height / 2.0 + s(5), s(30), s(32), _COL_LABEL)

    ui._draw_mici_circle_button(settings_rect, pressed=ui._is_pressed(settings_rect, mouse_pos, mouse_down))
    s_cx = settings_rect.x + settings_rect.width / 2.0
    ui._draw_icon_fitted("settings", s_cx, settings_rect.y + settings_rect.height / 2.0, s(34), s(34), _COL_LABEL)

    ui._draw_mici_circle_button(disable_rect, pressed=ui._is_pressed(disable_rect, mouse_pos, mouse_down), red=True)
    d_cx = disable_rect.x + disable_rect.width / 2.0
    ui._draw_icon_fitted("power", d_cx, disable_rect.y + disable_rect.height / 2.0, s(36), s(38), _COL_LABEL)


class DisableConfirmScreen(Screen):
  name = "disable_confirm"
  renders_underlay = True

  def __init__(self, dialog: Any) -> None:
    self.dialog = dialog

  def needs_60fps(self, ui: Any) -> bool:  # noqa: ARG002
    return True

  def is_interacting(self, ui: Any) -> bool:  # noqa: ARG002
    return bool(self.dialog.is_interacting)

  def on_enter(self, ui: Any) -> None:  # noqa: ARG002
    self.dialog.open(time.monotonic())

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.dialog.close_immediately()

  def on_sleep(self, ui: Any) -> None:
    ui._close_confirm_disable()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if rl.is_key_pressed(rl.KEY_ESCAPE):
      self.dialog.dismiss()
    outcome = self.dialog.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, dt=inp.dt, now=inp.now
    )
    if outcome == "confirmed":
      ui.disable_requested = True
      ui._exit_requested = True
    elif outcome == "dismissed":
      ui._close_confirm_disable()

  def render(self, ui: Any, inp: FrameInput) -> None:  # noqa: ARG002
    ui._render_slider_dialog(
      self.dialog,
      ["slide to", "enable", "zoompilot"],
      ui._slider_textures.get("icon"),
      red=False,
      max_icon_px=110.0,
    )


class AlertsMenuScreen(Screen):
  name = "alerts_menu"

  @staticmethod
  def compute_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    return (
      rl.Rectangle(ui.width - s(48), s(10), s(38), s(38)),
      rl.Rectangle(s(14), s(56), s(248), s(78)),
      rl.Rectangle(s(274), s(56), s(248), s(78)),
      rl.Rectangle(s(14), s(146), ui.width - s(28), s(78)),
    )

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    ui._overlay_swipe.open(time.monotonic())

  def on_resume(self, ui: Any) -> None:
    ui._overlay_swipe.open(time.monotonic())

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    back_r, ntfy_r, gmail_r, phone_r = self.compute_rects(ui)
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_alerts_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_alerts_menu()
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_alerts_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, ntfy_r):
        ui._open_qr_overlay()
      elif rl.check_collision_point_rec(inp.mouse_pos, gmail_r):
        ui._open_email_editor()
      elif rl.check_collision_point_rec(inp.mouse_pos, phone_r):
        ui._open_web_setup()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    back_r, ntfy_r, gmail_r, phone_r = self.compute_rects(ui)
    summary = ui.controller.get_alerts_summary()

    rl.clear_background(_COL_BG)
    ui._draw_icon_fitted("alerts_bell", s(27), s(29), s(22), s(24), _COL_LABEL)
    ui._draw_text(ui._font_bold, "alerts", s(46), s(16), s(25), _COL_LABEL)

    ui._draw_mici_small_button(back_r, pressed=ui._is_pressed(back_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(16), s(16), _COL_LABEL)

    ui._draw_mici_rect_button(ntfy_r, pressed=ui._is_pressed(ntfy_r, mouse_pos, mouse_down))
    n_on = bool(summary.get("ntfy_enabled"))
    n_status = "ready" if summary.get("ntfy_ready") else ("setup needed" if n_on else "off")
    n_col = _COL_EMERALD if summary.get("ntfy_ready") else (_COL_AMBER if n_on else _COL_SUBTEXT)
    ui._draw_text(ui._font_regular, n_status, ntfy_r.x + s(18), ntfy_r.y + s(13), s(15), n_col)
    ui._draw_icon_fitted("toggle_pill_on" if n_on else "toggle_pill_off", ntfy_r.x + ntfy_r.width - s(32), ntfy_r.y + s(24), s(36), s(28), rl.WHITE)
    ui._draw_text(ui._font_bold, "ntfy push", ntfy_r.x + s(18), ntfy_r.y + s(40), s(23), _COL_LABEL)

    ui._draw_mici_rect_button(gmail_r, pressed=ui._is_pressed(gmail_r, mouse_pos, mouse_down))
    e_on = bool(summary.get("email_enabled"))
    e_status = "ready" if summary.get("email_ready") else ("setup needed" if e_on else "off")
    e_col = _COL_EMERALD if summary.get("email_ready") else (_COL_AMBER if e_on else _COL_SUBTEXT)
    ui._draw_text(ui._font_regular, e_status, gmail_r.x + s(18), gmail_r.y + s(13), s(15), e_col)
    ui._draw_icon_fitted("toggle_pill_on" if e_on else "toggle_pill_off", gmail_r.x + gmail_r.width - s(32), gmail_r.y + s(24), s(36), s(28), rl.WHITE)
    ui._draw_text(ui._font_bold, "gmail alerts", gmail_r.x + s(18), gmail_r.y + s(40), s(23), _COL_LABEL)

    ui._draw_mici_rect_button(phone_r, pressed=ui._is_pressed(phone_r, mouse_pos, mouse_down))
    d_sub = "discord on  |  other email & advanced alerts" if summary.get("discord_ready") else "discord, resend & other email"
    ui._draw_text(ui._font_regular, d_sub, phone_r.x + s(18), phone_r.y + s(13), s(15), _COL_SUBTEXT)
    ui._draw_icon_fitted("phone", phone_r.x + phone_r.width - s(34), phone_r.y + s(26), s(28), s(22), _COL_LABEL)
    ui._draw_text(ui._font_bold, "phone setup", phone_r.x + s(18), phone_r.y + s(40), s(23), _COL_LABEL)

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class SettingsMenuScreen(Screen):
  name = "settings_menu"

  def __init__(self, initial_state: dict[str, object] | None = None) -> None:
    self.draft: dict[str, object] = dict(initial_state) if initial_state else {
      "motion_enabled": True,
      "patrol_interval_sec": 30,
      "voltage_enabled": True,
      "min_voltage_v": 12.8,
      "retention_days": 14,
    }

  @staticmethod
  def compute_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    return (
      rl.Rectangle(ui.width - s(48), s(10), s(38), s(38)),
      rl.Rectangle(s(14), s(54), s(248), s(78)),
      rl.Rectangle(s(274), s(54), s(248), s(78)),
      rl.Rectangle(s(14), s(142), s(248), s(78)),
      rl.Rectangle(s(274), s(142), s(248), s(78)),
      rl.Rectangle(s(284), s(10), s(194), s(38)),
    )

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    self.draft = dict(ui.controller.get_settings_ui_state())
    ui._overlay_swipe.open(time.monotonic())

  def on_resume(self, ui: Any) -> None:
    self.on_enter(ui)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    back_r, motion_r, patrol_r, voltage_r, phone_r, retention_r = self.compute_rects(ui)
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_settings_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_settings_menu()
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_settings_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, retention_r):
        r_cycle = (0, 3, 7, 14, 30)
        cur_r = int(float(self.draft.get("retention_days", 14)))
        nxt_r = r_cycle[(r_cycle.index(cur_r) + 1) % len(r_cycle)] if cur_r in r_cycle else 14
        self.draft = dict(ui.controller.update_device_settings(retention_days=nxt_r))
      elif rl.check_collision_point_rec(inp.mouse_pos, motion_r):
        new_motion = not bool(self.draft.get("motion_enabled", True))
        self.draft = dict(ui.controller.update_device_settings(motion_enabled=new_motion))
      elif rl.check_collision_point_rec(inp.mouse_pos, patrol_r):
        cycle = (15, 30, 60, 120)
        cur_p = int(float(self.draft.get("patrol_interval_sec", 30)))
        nxt_p = cycle[(cycle.index(cur_p) + 1) % len(cycle)] if cur_p in cycle else 30
        self.draft = dict(ui.controller.update_device_settings(patrol_interval_sec=nxt_p))
      elif rl.check_collision_point_rec(inp.mouse_pos, voltage_r):
        v_cycle = ((True, 12.8), (True, 12.6), (True, 12.4), (True, 12.2), (True, 12.0), (True, 11.8), (False, 12.8))
        cur_v = (bool(self.draft.get("voltage_enabled", True)), round(float(self.draft.get("min_voltage_v", 12.8)), 1))
        nxt_en, nxt_v = v_cycle[(v_cycle.index(cur_v) + 1) % len(v_cycle)] if cur_v in v_cycle else (True, 12.8)
        self.draft = dict(ui.controller.update_device_settings(voltage_enabled=nxt_en, min_voltage_v=nxt_v))
      elif rl.check_collision_point_rec(inp.mouse_pos, phone_r):
        ui._open_web_setup()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    back_r, motion_r, patrol_r, voltage_r, phone_r, retention_r = self.compute_rects(ui)
    st = self.draft
    m_on = bool(st.get("motion_enabled", True))
    patrol_sec = int(float(st.get("patrol_interval_sec", 30)))
    v_on = bool(st.get("voltage_enabled", True))
    min_v = float(st.get("min_voltage_v", 12.8))
    ret_days = int(float(st.get("retention_days", 14)))

    rl.clear_background(_COL_BG)
    ui._draw_icon_fitted("settings", s(27), s(29), s(24), s(24), _COL_LABEL)
    ui._draw_text(ui._font_bold, "settings", s(46), s(16), s(25), _COL_LABEL)

    ui._draw_mici_rect_button(retention_r, pressed=ui._is_pressed(retention_r, mouse_pos, mouse_down))
    ret_txt = "auto-del: off" if ret_days == 0 else f"auto-del: {ret_days}d"
    ret_col = _COL_SUBTEXT if ret_days == 0 else _COL_EMERALD
    ui._draw_text_centered(ui._font_semibold, ret_txt, retention_r, s(15), ret_col)

    ui._draw_mici_small_button(back_r, pressed=ui._is_pressed(back_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(16), s(16), _COL_LABEL)

    ui._draw_mici_rect_button(motion_r, pressed=ui._is_pressed(motion_r, mouse_pos, mouse_down))
    m_sub = f"on  |  {patrol_sec}s patrol" if m_on else "off  |  imu only"
    ui._draw_text(ui._font_regular, m_sub, motion_r.x + s(18), motion_r.y + s(13), s(15), _COL_EMERALD if m_on else _COL_SUBTEXT)
    ui._draw_icon_fitted("toggle_pill_on" if m_on else "toggle_pill_off", motion_r.x + motion_r.width - s(32), motion_r.y + s(24), s(36), s(28), rl.WHITE)
    ui._draw_text(ui._font_bold, "camera motion", motion_r.x + s(18), motion_r.y + s(40), s(22), _COL_LABEL)

    ui._draw_mici_rect_button(patrol_r, pressed=ui._is_pressed(patrol_r, mouse_pos, mouse_down))
    p_sub = f"every {patrol_sec}s" if m_on else "paused"
    ui._draw_text(ui._font_regular, p_sub, patrol_r.x + s(18), patrol_r.y + s(13), s(15), _COL_SUBTEXT)
    ui._draw_icon_fitted("cameras", patrol_r.x + patrol_r.width - s(30), patrol_r.y + s(25), s(26), s(26), _COL_LABEL)
    ui._draw_text(ui._font_bold, f"patrol  {patrol_sec}s", patrol_r.x + s(18), patrol_r.y + s(40), s(22), _COL_LABEL)

    ui._draw_mici_rect_button(voltage_r, pressed=ui._is_pressed(voltage_r, mouse_pos, mouse_down))
    v_sub = f"cutoff {min_v:.1f}V" if v_on else "disabled"
    ui._draw_text(ui._font_regular, v_sub, voltage_r.x + s(18), voltage_r.y + s(13), s(15), _COL_EMERALD if v_on else _COL_SUBTEXT)
    ui._draw_icon_fitted("toggle_pill_on" if v_on else "toggle_pill_off", voltage_r.x + voltage_r.width - s(32), voltage_r.y + s(24), s(36), s(28), rl.WHITE)
    ui._draw_text(ui._font_bold, "voltage guard", voltage_r.x + s(18), voltage_r.y + s(40), s(22), _COL_LABEL)

    ui._draw_mici_rect_button(phone_r, pressed=ui._is_pressed(phone_r, mouse_pos, mouse_down))
    ui._draw_text(ui._font_regular, "advanced & imu", phone_r.x + s(18), phone_r.y + s(13), s(15), _COL_SUBTEXT)
    ui._draw_icon_fitted("phone", phone_r.x + phone_r.width - s(30), phone_r.y + s(25), s(26), s(20), _COL_LABEL)
    ui._draw_text(ui._font_bold, "phone setup", phone_r.x + s(18), phone_r.y + s(40), s(22), _COL_LABEL)

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class _QrTextureCache:
  """Lazy single-URL QR GPU texture cache with safe unload."""

  def __init__(self) -> None:
    self._url: str | None = None
    self._tex: rl.Texture | None = None

  def unload(self) -> None:
    if self._tex is not None:
      try:
        rl.unload_texture(self._tex)
      except Exception:
        pass
      self._tex = None
    self._url = None

  def get(self, ui: Any, url: str) -> rl.Texture | None:
    if not url:
      self.unload()
      return None
    if self._url == url and self._tex is not None:
      return self._tex
    self.unload()
    self._tex = ui.make_qr_texture(url)
    self._url = url
    return self._tex


class WebSetupScreen(Screen):
  name = "web_setup"

  def __init__(self) -> None:
    self.full_url = ""
    self.display_url = ""
    self.server_active = True
    self._qr = _QrTextureCache()

  @staticmethod
  def compute_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle]:
    s = ui._s
    qr_rect = rl.Rectangle(s(14), s(24), s(196), s(196))
    rx = s(224)
    rw = ui.width - rx - s(14)
    back_rect = rl.Rectangle(rx, s(168), rw, s(52))
    return qr_rect, back_rect

  def unload_qr(self) -> None:
    self._qr.unload()

  def _ensure_qr(self, ui: Any) -> rl.Texture | None:
    return self._qr.get(ui, self.full_url)

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    self.full_url, self.display_url = ui.controller.start_web_setup()
    self.server_active = True
    ui._overlay_swipe.open(time.monotonic())

  def on_exit(self, ui: Any) -> None:
    self.unload_qr()
    ui.controller.stop_web_setup()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, back_r = self.compute_rects(ui)
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_web_setup()
    elif rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_W):
      ui._close_web_setup()
    elif inp.clicked and rl.check_collision_point_rec(inp.mouse_pos, back_r):
      ui._close_web_setup()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_semibold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    qr_rect, back_rect = self.compute_rects(ui)
    rx = s(224)
    rw = ui.width - rx - s(14)

    rl.clear_background(_COL_BG)
    self.server_active = bool(ui.controller.is_web_setup_running())
    if self.server_active:
      live_full, live_disp = ui.controller.get_web_setup_urls()
      if live_full and live_full != self.full_url:
        self.full_url = live_full
        self.display_url = live_disp
        self.unload_qr()
    else:
      self.unload_qr()

    rl.draw_rectangle_rounded(qr_rect, 0.08, 8, rl.WHITE if self.server_active else _COL_CARD_FALLBACK)
    if self.server_active:
      tex = self._ensure_qr(ui)
      if tex is not None and tex.width > 0 and tex.height > 0:
        pad = s(6)
        dst = rl.Rectangle(qr_rect.x + pad, qr_rect.y + pad, qr_rect.width - 2 * pad, qr_rect.height - 2 * pad)
        src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
        rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
      else:
        ui._draw_text_centered(ui._font_bold, "qr error", qr_rect, s(20), _COL_RED)
    else:
      ui._draw_text_centered(ui._font_semibold, "idle timeout", qr_rect, s(20), _COL_AMBER)

    ui._draw_icon_fitted("phone", rx + s(13), s(35), s(24), s(18), _COL_LABEL)
    ui._draw_text(ui._font_bold, "phone setup", rx + s(32), s(22), s(25), _COL_LABEL)
    ui._draw_text(ui._font_regular, "scan to configure email,", rx, s(55), s(15), _COL_SUBTEXT)
    ui._draw_text(ui._font_regular, "discord, or ntfy", rx, s(74), s(15), _COL_SUBTEXT)

    disp_url = ui._fit_text(ui._font_semibold, self.display_url if self.server_active else "tap done to exit", s(15), rw)
    ui._draw_text(ui._font_semibold, disp_url, rx, s(100), s(15), _COL_LABEL if self.server_active else _COL_MUTED)

    if self.server_active:
      snap = ui.state.snapshot()
      status_line = snap.toast if snap.toast else "setup server active"
      status_line = ui._fit_text(ui._font_regular, status_line, s(14), rw - s(22))
      ui._draw_icon_fitted("toggle_dot_on", rx + s(8), s(138), s(16), s(16), rl.WHITE)
      ui._draw_text(ui._font_regular, status_line, rx + s(22), s(130), s(14), _COL_EMERALD)
    else:
      ui._draw_amber_glow_dot(rx + s(8), s(138))
      ui._draw_text(ui._font_regular, "server stopped (idle)", rx + s(22), s(130), s(14), _COL_AMBER)

    ui._draw_mici_rect_button(back_rect, pressed=ui._is_pressed(back_rect, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0 - s(28), back_rect.y + back_rect.height / 2.0, s(16), s(16), _COL_LABEL)
    _, d_th = ui._text_size(ui._font_bold, "done", s(18))
    ui._draw_text(ui._font_bold, "done", back_rect.x + back_rect.width / 2.0 - s(10), back_rect.y + (back_rect.height - d_th) / 2.0, s(18), _COL_LABEL)

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class QrOverlayScreen(Screen):
  name = "qr_overlay"

  def __init__(self) -> None:
    self.server = "https://ntfy.sh"
    self.topic = ""
    self.enabled = False
    self._qr = _QrTextureCache()

  @staticmethod
  def compute_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    qr_rect = rl.Rectangle(s(14), s(24), s(196), s(196))
    rx = s(224)
    rw = ui.width - rx - s(14)
    gap = s(8)
    row_y = s(104)
    row_h = s(52)
    tog_rect = rl.Rectangle(rx, row_y, s(96), row_h)
    test_rect = rl.Rectangle(tog_rect.x + tog_rect.width + gap, row_y, s(92), row_h)
    new_x = test_rect.x + test_rect.width + gap
    new_rect = rl.Rectangle(new_x, row_y, max(s(76), rx + rw - new_x), row_h)
    back_rect = rl.Rectangle(rx, s(168), rw, s(52))
    return qr_rect, tog_rect, test_rect, new_rect, back_rect

  def unload_qr(self) -> None:
    self._qr.unload()

  def _ensure_qr(self, ui: Any) -> rl.Texture | None:
    url = f"{self.server.rstrip('/')}/{self.topic}" if self.topic else ""
    return self._qr.get(ui, url)

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    self.server, self.topic, self.enabled = ui.controller.ensure_ntfy_topic()
    ui._overlay_swipe.open(time.monotonic())

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.unload_qr()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, tog_r, test_r, new_r, back_r = self.compute_rects(ui)
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_qr_overlay()
      return
    if rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_Q):
      ui._close_qr_overlay()
      return
    if inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_qr_overlay()
      elif rl.check_collision_point_rec(inp.mouse_pos, tog_r):
        self.enabled = ui.controller.toggle_ntfy_enabled(not self.enabled)
      elif rl.check_collision_point_rec(inp.mouse_pos, test_r):
        ui.controller.send_test_ntfy()
        ui._close_qr_overlay()
      elif rl.check_collision_point_rec(inp.mouse_pos, new_r):
        self.server, self.topic, self.enabled = ui.controller.rotate_ntfy_topic()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    qr_rect, tog_rect, test_rect, new_rect, back_rect = self.compute_rects(ui)

    rl.clear_background(_COL_BG)
    rl.draw_rectangle_rounded(qr_rect, 0.08, 8, rl.WHITE)
    tex = self._ensure_qr(ui)
    if tex is not None and tex.width > 0 and tex.height > 0:
      pad = s(6)
      dst = rl.Rectangle(qr_rect.x + pad, qr_rect.y + pad, qr_rect.width - 2 * pad, qr_rect.height - 2 * pad)
      src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
      rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
    else:
      ui._draw_text_centered(ui._font_bold, "qr error", qr_rect, s(20), _COL_RED)

    rx = s(224)
    rw = ui.width - rx - s(14)
    ui._draw_icon_fitted("alerts_bell", rx + s(11), s(35), s(20), s(22), _COL_LABEL)
    ui._draw_text(ui._font_bold, "ntfy alerts", rx + s(28), s(22), s(25), _COL_LABEL)
    ui._draw_text(ui._font_regular, "scan with phone or ntfy app", rx, s(55), s(15), _COL_SUBTEXT)
    short_url = ui._fit_text(ui._font_regular, _short_topic_hint(self.server, self.topic), s(13), rw)
    ui._draw_text(ui._font_regular, short_url, rx, s(77), s(13), _COL_MUTED)

    ui._draw_mici_rect_button(tog_rect, pressed=ui._is_pressed(tog_rect, mouse_pos, mouse_down))
    pill_key = "toggle_pill_on" if self.enabled else "toggle_pill_off"
    ui._draw_icon_fitted(pill_key, tog_rect.x + s(28), tog_rect.y + tog_rect.height / 2.0, s(34), s(27), rl.WHITE)
    tog_txt = "on" if self.enabled else "off"
    _, t_th = ui._text_size(ui._font_bold, tog_txt, s(15))
    ui._draw_text(ui._font_bold, tog_txt, tog_rect.x + s(52), tog_rect.y + (tog_rect.height - t_th) / 2.0, s(15), _COL_LABEL)

    ui._draw_mici_rect_button(test_rect, pressed=ui._is_pressed(test_rect, mouse_pos, mouse_down))
    ui._draw_text_centered(ui._font_bold, "test", test_rect, s(16), _COL_LABEL)

    ui._draw_mici_rect_button(new_rect, pressed=ui._is_pressed(new_rect, mouse_pos, mouse_down))
    ui._draw_icon_fitted("reboot", new_rect.x + s(24), new_rect.y + new_rect.height / 2.0, s(16), s(17), _COL_LABEL)
    _, n_th = ui._text_size(ui._font_bold, "new", s(15))
    ui._draw_text(ui._font_bold, "new", new_rect.x + s(40), new_rect.y + (new_rect.height - n_th) / 2.0, s(15), _COL_LABEL)

    ui._draw_mici_rect_button(back_rect, pressed=ui._is_pressed(back_rect, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0 - s(28), back_rect.y + back_rect.height / 2.0, s(16), s(16), _COL_LABEL)
    _, d_th = ui._text_size(ui._font_bold, "done", s(18))
    ui._draw_text(ui._font_bold, "done", back_rect.x + back_rect.width / 2.0 - s(10), back_rect.y + (back_rect.height - d_th) / 2.0, s(18), _COL_LABEL)

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class EmailEditorScreen(Screen):
  name = "email_editor"

  def __init__(self) -> None:
    self.kb_open = False
    self.kb_field = "addr"
    self.input_state = MiciInputState()
    self.addr_draft = ""
    self.enabled_draft = False
    self.creds_ok = False
    self.has_password = False

  @staticmethod
  def compute_rects(
    ui: Any,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    pad = s(14)
    addr_rect = rl.Rectangle(pad, s(48), s(292), s(78))
    pw_rect = rl.Rectangle(addr_rect.x + addr_rect.width + s(10), s(48), s(206), s(78))
    gap = s(10)
    row_y = s(138)
    row_h = s(86)
    toggle_rect = rl.Rectangle(pad, row_y, s(122), row_h)
    test_rect = rl.Rectangle(toggle_rect.x + toggle_rect.width + gap, row_y, s(108), row_h)
    web_rect = rl.Rectangle(test_rect.x + test_rect.width + gap, row_y, s(164), row_h)
    back_rect = rl.Rectangle(web_rect.x + web_rect.width + gap, row_y, s(84), row_h)
    return addr_rect, pw_rect, toggle_rect, test_rect, web_rect, back_rect

  def refresh(self, ui: Any) -> None:
    addr, enabled, creds_ok, has_pw = ui.controller.get_gmail_ui_state()
    self.addr_draft = addr
    self.enabled_draft = enabled
    self.creds_ok = creds_ok
    self.has_password = has_pw

  def _commit_kb_input(self, ui: Any) -> None:
    raw = self.input_state.text.strip()
    if self.kb_field == "password":
      if raw:
        ui.controller.update_gmail_settings(app_password=raw)
      self.refresh(ui)
    else:
      self.addr_draft = raw
      ui.controller.update_gmail_settings(addr=self.addr_draft, enabled=self.enabled_draft)
      self.refresh(ui)

  def close_keyboard(self) -> None:
    self.kb_open = False
    self.input_state.close_immediately()

  def needs_60fps(self, ui: Any) -> bool:
    return bool(self.kb_open or ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(self.input_state.is_interacting or ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    self.refresh(ui)
    ui._overlay_swipe.open(time.monotonic())
    while rl.get_char_pressed() > 0:
      pass

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.close_keyboard()

  def on_sleep(self, ui: Any) -> None:  # noqa: ARG002
    if self.kb_open:
      self.close_keyboard()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if self.kb_open:
      while True:
        ch = int(rl.get_char_pressed())
        if ch <= 0:
          break
        if 32 <= ch <= 126:
          self.input_state.type_char(chr(ch))
          ui._last_activity = time.monotonic()
      if rl.is_key_pressed(rl.KEY_BACKSPACE):
        self.input_state.backspace()
        ui._last_activity = time.monotonic()
      elif rl.is_key_pressed(rl.KEY_ENTER):
        self._commit_kb_input(ui)
        self.close_keyboard()
      elif rl.is_key_pressed(rl.KEY_ESCAPE):
        self.input_state.dismiss()

      if self.kb_open:
        outcome = self.input_state.update(
          inp.lx,
          inp.ly,
          pressed=inp.clicked,
          pointer_down=inp.mouse_down,
          dt=inp.dt,
          now=inp.now,
        )
        if outcome == "confirmed":
          self._commit_kb_input(ui)
          self.kb_open = False
        elif outcome == "dismissed":
          self.kb_open = False
      return

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_email_editor()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_email_editor()
    elif inp.clicked:
      addr_r, pw_r, toggle_r, test_r, web_r, back_r = self.compute_rects(ui)
      if rl.check_collision_point_rec(inp.mouse_pos, addr_r):
        self.kb_field = "addr"
        self.kb_open = True
        while rl.get_char_pressed() > 0:
          pass
        self.input_state.open(self.addr_draft, time.monotonic(), hint="you@gmail.com", minimum_length=0)
      elif rl.check_collision_point_rec(inp.mouse_pos, pw_r):
        self.kb_field = "password"
        self.kb_open = True
        while rl.get_char_pressed() > 0:
          pass
        self.input_state.open("", time.monotonic(), hint="gmail app password", minimum_length=0)
      elif rl.check_collision_point_rec(inp.mouse_pos, toggle_r):
        self.enabled_draft = not self.enabled_draft
        ui.controller.update_gmail_settings(enabled=self.enabled_draft)
        self.refresh(ui)
      elif rl.check_collision_point_rec(inp.mouse_pos, test_r):
        ui.controller.update_gmail_settings(addr=self.addr_draft.strip(), enabled=self.enabled_draft)
        ui.controller.send_test_email()
        ui._close_email_editor()
      elif rl.check_collision_point_rec(inp.mouse_pos, web_r):
        ui._open_web_setup(replace_top=True)
      elif rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_email_editor()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_semibold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    addr_r, pw_r, toggle_r, test_r, web_r, back_r = self.compute_rects(ui)

    rl.clear_background(_COL_BG)
    ui._draw_text(ui._font_bold, "gmail alerts", s(16), s(14), s(24), _COL_LABEL)
    if self.creds_ok:
      status_txt = "ready"
      sw, sh = ui._text_size(ui._font_semibold, status_txt, s(15))
      sx = ui.width - s(16) - sw
      ui._draw_text(ui._font_semibold, status_txt, sx, s(27) - sh / 2.0, s(15), _COL_EMERALD)
      ui._draw_icon_fitted("toggle_dot_on", sx - s(14), s(27), s(18), s(18), rl.WHITE)
    else:
      status_txt = "setup needed"
      sw, sh = ui._text_size(ui._font_semibold, status_txt, s(15))
      sx = ui.width - s(16) - sw
      ui._draw_text(ui._font_semibold, status_txt, sx, s(27) - sh / 2.0, s(15), _COL_AMBER)
      ui._draw_amber_glow_dot(sx - s(12), s(27))

    ui._draw_mici_rect_button(addr_r, pressed=ui._is_pressed(addr_r, mouse_pos, mouse_down))
    ui._draw_text(ui._font_regular, "gmail address", addr_r.x + s(16), addr_r.y + s(12), s(14), _COL_SUBTEXT)
    ew, _ = ui._text_size(ui._font_semibold, "edit", s(13))
    ui._draw_text(ui._font_semibold, "edit", addr_r.x + addr_r.width - s(16) - ew, addr_r.y + s(13), s(13), _COL_SUBTEXT)
    val_max_w = addr_r.width - s(32)
    if self.addr_draft.strip():
      shown = ui._fit_text(ui._font_bold, self.addr_draft.strip(), s(19), val_max_w)
      val_col = _COL_LABEL
    else:
      shown = "tap to enter"
      val_col = _COL_MUTED
    ui._draw_text(ui._font_bold, shown, addr_r.x + s(16), addr_r.y + s(39), s(19), val_col)

    ui._draw_mici_rect_button(pw_r, pressed=ui._is_pressed(pw_r, mouse_pos, mouse_down))
    ui._draw_text(ui._font_regular, "app password", pw_r.x + s(16), pw_r.y + s(12), s(14), _COL_SUBTEXT)
    ui._draw_icon_fitted("lock", pw_r.x + pw_r.width - s(24), pw_r.y + s(22), s(16), s(20), _COL_LABEL)
    pw_txt, pw_col = ("saved", _COL_EMERALD) if self.has_password else ("tap to enter", _COL_AMBER)
    ui._draw_text(ui._font_bold, pw_txt, pw_r.x + s(16), pw_r.y + s(39), s(19), pw_col)

    ui._draw_mici_rect_button(toggle_r, pressed=ui._is_pressed(toggle_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted(
      "toggle_pill_on" if self.enabled_draft else "toggle_pill_off",
      toggle_r.x + toggle_r.width - s(30),
      toggle_r.y + s(24),
      s(38),
      s(30),
      rl.WHITE,
    )
    ui._draw_text(ui._font_bold, "enabled" if self.enabled_draft else "off", toggle_r.x + s(16), toggle_r.y + s(50), s(19), _COL_LABEL)

    ui._draw_mici_rect_button(test_r, pressed=ui._is_pressed(test_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted("alerts_bell", test_r.x + test_r.width - s(26), test_r.y + s(24), s(24), s(26), _COL_LABEL)
    ui._draw_text(ui._font_bold, "test", test_r.x + s(16), test_r.y + s(50), s(19), _COL_LABEL)

    ui._draw_mici_rect_button(web_r, pressed=ui._is_pressed(web_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted("phone", web_r.x + web_r.width - s(28), web_r.y + s(24), s(26), s(20), _COL_LABEL)
    ui._draw_text(ui._font_bold, "other / phone", web_r.x + s(16), web_r.y + s(50), s(18), _COL_LABEL)

    ui._draw_mici_circle_button(back_r, pressed=ui._is_pressed(back_r, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(26), s(26), _COL_LABEL)

    if not self.kb_open:
      ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))
    else:
      render_mici_input_dialog(
        self.input_state,
        ui._kb_textures,
        ui._font_regular,
        ui._font_semibold,
        ui._font_bold,
        ui.width,
        ui.height,
        ui._scale,
        ui._text_size,
        time.monotonic(),
      )


class GalleryScreen(Screen):
  name = "gallery"

  def __init__(self, swipe_state: Any) -> None:
    self.swipe = swipe_state
    self.events: list[CaptureEvent] = []
    self.idx = 0
    self.cam_idx = 0
    self._loaded_path: Path | None = None
    self._loaded_tex: rl.Texture | None = None
    self.video_player: VideoClipPlayer | None = None
    self._press_seen = False
    self._dir_mtime_ns: int | None = None

  @staticmethod
  def compute_rects(
    ui: Any,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    back_rect = rl.Rectangle(s(8), s(7), s(44), s(44))
    del_rect = rl.Rectangle(ui.width - s(8) - s(46), s(7), s(46), s(44))
    vp_y = s(54)
    vp_h = ui.height - vp_y
    nav_sz = s(46)
    nav_y = vp_y + (vp_h - nav_sz) / 2.0
    prev_rect = rl.Rectangle(s(10), nav_y, nav_sz, nav_sz)
    next_rect = rl.Rectangle(ui.width - s(10) - nav_sz, nav_y, nav_sz, nav_sz)
    vp_rect = rl.Rectangle(0, vp_y, ui.width, vp_h)
    return back_rect, del_rect, prev_rect, next_rect, vp_rect

  @staticmethod
  def compute_hit_rects(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = ui._s
    return (
      rl.Rectangle(0, 0, s(66), s(56)),
      rl.Rectangle(ui.width - s(68), 0, s(68), s(56)),
      rl.Rectangle(0, s(60), s(78), ui.height - s(60)),
      rl.Rectangle(ui.width - s(78), s(60), s(78), ui.height - s(60)),
    )

  @staticmethod
  def compute_cam_pill_rect(ui: Any) -> tuple[rl.Rectangle, rl.Rectangle]:
    s = ui._s
    dw, dh = s(188), s(28)
    draw_rect = rl.Rectangle((ui.width - dw) / 2.0, ui.height - s(36), dw, dh)
    hw, hh = s(216), s(44)
    hit_rect = rl.Rectangle((ui.width - hw) / 2.0, ui.height - s(46), hw, hh)
    return draw_rect, hit_rect

  def unload_preview(self) -> None:
    if self._loaded_tex is not None:
      try:
        rl.unload_texture(self._loaded_tex)
      except Exception:
        pass
      self._loaded_tex = None
    self._loaded_path = None

  def stop_video(self) -> None:
    if self.video_player is not None:
      self.video_player.close()
      self.video_player = None

  def refresh(self, ui: Any, preserve_event_id: str | None = None, close_confirm: bool = True) -> None:
    if ui.captures_dir is None:
      self.events = []
      self._dir_mtime_ns = None
    else:
      try:
        self._dir_mtime_ns = ui.captures_dir.stat().st_mtime_ns
      except OSError:
        self._dir_mtime_ns = None
      self.events = list_capture_events(ui.captures_dir)
    ui.state.set_capture_count(len(self.events))
    if not self.events:
      self.idx = 0
      self.cam_idx = 0
      self.unload_preview()
      return
    if preserve_event_id is not None:
      found = next((i for i, ev in enumerate(self.events) if ev.event_id == preserve_event_id), None)
      self.idx = found if found is not None else min(self.idx, len(self.events) - 1)
    else:
      self.idx = min(self.idx, len(self.events) - 1)
    cur_ev = self.events[self.idx]
    self.cam_idx = min(self.cam_idx, max(0, len(cur_ev.cameras) - 1))
    if close_confirm:
      ui._close_confirm_delete()

  def _sync_events_if_dir_changed(self, ui: Any) -> None:
    if ui.captures_dir is None or self.video_player is not None or self.swipe.is_dragging:
      return
    try:
      cur_mtime = ui.captures_dir.stat().st_mtime_ns
    except OSError:
      return
    if cur_mtime != self._dir_mtime_ns:
      cur_ev_id = self.events[self.idx].event_id if self.events else None
      self.refresh(ui, preserve_event_id=cur_ev_id, close_confirm=False)

  def current_event_and_media(self) -> tuple[CaptureEvent | None, str, Path | None, Path | None]:
    if not self.events:
      return None, "", None, None
    ev = self.events[self.idx]
    if not ev.cameras:
      return ev, "", None, None
    idx = max(0, min(self.cam_idx, len(ev.cameras) - 1))
    cam = ev.cameras[idx]
    return ev, cam, ev.photos.get(cam), ev.videos.get(cam)

  def toggle_camera(self) -> None:
    ev = self.events[self.idx] if self.events else None
    if ev is None or len(ev.cameras) <= 1:
      return
    self.stop_video()
    self.cam_idx = (self.cam_idx + 1) % len(ev.cameras)

  def step(self, ui: Any, delta: int) -> None:
    if len(self.events) <= 1:
      return
    self.stop_video()
    self.idx = (self.idx + delta) % len(self.events)
    self.cam_idx = 0
    ui._close_confirm_delete()

  def delete_current(self, ui: Any) -> None:
    if not self.events:
      ui._close_confirm_delete()
      return
    ev = self.events[self.idx]
    self.stop_video()
    self.unload_preview()
    for target in ev.all_files():
      try:
        target.unlink(missing_ok=True)
      except OSError as exc:
        log.warning("Failed to delete %s: %s", target, exc)
    ui._close_confirm_delete()
    self.refresh(ui)

  def _ensure_preview_loaded(self, ui: Any, vp_w: int, vp_h: int) -> rl.Texture | None:
    ev, _cam, photo_path, _video_path = self.current_event_and_media()
    if ev is None or photo_path is None:
      self.unload_preview()
      return None
    if not photo_path.is_file():
      self.refresh(ui)
      ev, _cam, photo_path, _video_path = self.current_event_and_media()
      if ev is None or photo_path is None:
        return None
    if self._loaded_path == photo_path and self._loaded_tex is not None:
      return self._loaded_tex
    self.unload_preview()
    self._loaded_tex = ui.load_capture_texture(photo_path, vp_w, vp_h)
    self._loaded_path = photo_path
    return self._loaded_tex

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging or self.swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging or self.swipe.is_dragging or self.video_player is not None)

  def on_enter(self, ui: Any) -> None:
    self.idx = 0
    self.cam_idx = 0
    self._press_seen = False
    self.refresh(ui)
    self.swipe.reset()
    self.swipe.last_drag_consumed = False
    ui._overlay_swipe.open(time.monotonic())

  def on_resume(self, ui: Any) -> None:  # noqa: ARG002
    self._press_seen = False
    self.swipe.reset()
    self.swipe.last_drag_consumed = False

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.stop_video()
    self._press_seen = False
    self.swipe.reset()
    self.swipe.last_drag_consumed = False
    self.unload_preview()

  def on_sleep(self, ui: Any) -> None:  # noqa: ARG002
    self.stop_video()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, _, _, _, vp_rect = self.compute_rects(ui)
    back_hit, del_hit, prev_hit, next_hit = self.compute_hit_rects(ui)
    _, cam_pill_hit = self.compute_cam_pill_rect(ui)

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_gallery()
      return
    if rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_C):
      ui._close_gallery()
      return
    if rl.is_key_pressed(rl.KEY_LEFT):
      self.step(ui, -1)
    elif rl.is_key_pressed(rl.KEY_RIGHT):
      self.step(ui, 1)

    if ui.mock:
      if rl.is_key_pressed(rl.KEY_S):
        ui.backlight.sleep()
        return
      _handle_mock_shortcuts(ui)

    swipe_step = self.swipe.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, can_swipe=(len(self.events) > 1)
    )
    if swipe_step != 0:
      self.step(ui, swipe_step)

    if inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_hit):
        ui._close_gallery()
        return
      if self.events and rl.check_collision_point_rec(inp.mouse_pos, del_hit):
        ui._open_delete_menu()
        return
      if not ui._overlay_swipe.is_dragging and rl.check_collision_point_rec(inp.mouse_pos, vp_rect):
        self._press_seen = True

    if inp.released:
      saw_press = self._press_seen
      self._press_seen = False
      if saw_press and not self.swipe.last_drag_consumed:
        self._sync_events_if_dir_changed(ui)
        cur_ev, _cur_cam, _cur_photo, cur_video = self.current_event_and_media()
        if len(self.events) > 1 and rl.check_collision_point_rec(inp.mouse_pos, prev_hit):
          self.step(ui, -1)
        elif len(self.events) > 1 and rl.check_collision_point_rec(inp.mouse_pos, next_hit):
          self.step(ui, 1)
        elif cur_ev is not None and len(cur_ev.cameras) > 1 and rl.check_collision_point_rec(inp.mouse_pos, cam_pill_hit):
          self.toggle_camera()
        elif cur_ev is not None and rl.check_collision_point_rec(inp.mouse_pos, vp_rect):
          if self.video_player is not None:
            self.stop_video()
          elif cur_video is not None:
            player = VideoClipPlayer()
            if player.open(cur_video, int(vp_rect.width), int(vp_rect.height)):
              self.video_player = player

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_semibold is not None and ui._font_regular is not None
    if ui.top_screen is self:
      self._sync_events_if_dir_changed(ui)
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    back_rect, del_rect, prev_rect, next_rect, vp_rect = self.compute_rects(ui)
    back_hit, del_hit, prev_hit, next_hit = self.compute_hit_rects(ui)

    rl.clear_background(_COL_BG)
    ui._draw_mici_small_button(back_rect, pressed=ui._is_pressed(back_hit, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0, back_rect.y + back_rect.height / 2.0, s(18), s(18), _COL_LABEL)

    ev, cur_cam, _photo_path, paired_mp4 = self.current_event_and_media()
    if self.events:
      ui._draw_mici_small_button(del_rect, pressed=ui._is_pressed(del_hit, mouse_pos, mouse_down), forget=True)
      ui._draw_icon_fitted("trash", del_rect.x + del_rect.width / 2.0, del_rect.y + del_rect.height / 2.0, s(18), s(21), _COL_LABEL)

    cap_x = back_rect.x + back_rect.width + s(8)
    cap_w = max(s(40), del_rect.x - cap_x - s(8))
    if ev is not None:
      headline = ev.headline(cur_cam)
      ts_str = ev.timestamp_str
      top_text = f"{self.idx + 1}/{len(self.events)}  {headline.lower()}"
      if self.video_player is not None:
        bot_text = "playing  |  tap to stop"
      elif paired_mp4 is not None:
        bot_text = f"{ts_str}  |  video" if ts_str else "video  |  tap to play"
      else:
        bot_text = ts_str
      if bot_text:
        top_rect = rl.Rectangle(cap_x, s(15), cap_w, s(19))
        bot_rect = rl.Rectangle(cap_x, s(34), cap_w, s(17))
        ui._draw_text_centered(ui._font_semibold, ui._fit_text(ui._font_semibold, top_text, s(15), cap_w), top_rect, s(15), _COL_LABEL)
        ui._draw_text_centered(ui._font_regular, ui._fit_text(ui._font_regular, bot_text, s(13), cap_w), bot_rect, s(13), _COL_EMERALD if self.video_player is not None else _COL_SUBTEXT)
      else:
        cap_rect = rl.Rectangle(cap_x, s(12), cap_w, s(38))
        ui._draw_text_centered(ui._font_semibold, ui._fit_text(ui._font_semibold, top_text, s(16), cap_w), cap_rect, s(16), _COL_LABEL)
    else:
      cap_rect = rl.Rectangle(cap_x, s(12), cap_w, s(38))
      ui._draw_text_centered(ui._font_bold, "captures", cap_rect, s(18), _COL_LABEL)

    if ev is None:
      ui._draw_text_centered(ui._font_semibold, "no captures yet", vp_rect, s(22), _COL_MUTED)
      ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))
      return

    tex = self.video_player.get_texture(time.monotonic()) if self.video_player is not None else self._ensure_preview_loaded(ui, int(vp_rect.width), int(vp_rect.height))
    if tex is not None and tex.width > 0 and tex.height > 0:
      scale = min(vp_rect.width / float(tex.width), vp_rect.height / float(tex.height))
      draw_w = tex.width * scale
      draw_h = tex.height * scale
      drag_offset = ui._s(self.swipe.drag_dx) if self.swipe.is_dragging else 0.0
      dst_x = vp_rect.x + (vp_rect.width - draw_w) / 2.0 + drag_offset
      dst_y = vp_rect.y + (vp_rect.height - draw_h) / 2.0
      src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
      dst = rl.Rectangle(dst_x, dst_y, draw_w, draw_h)
      rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
    else:
      ui._draw_text_centered(ui._font_semibold, "video clip — tap to play" if paired_mp4 is not None else "preview unavailable", vp_rect, s(20), _COL_SUBTEXT if paired_mp4 is not None else _COL_AMBER)

    if paired_mp4 is not None and self.video_player is None:
      pcx = vp_rect.x + vp_rect.width / 2.0
      pcy = vp_rect.y + vp_rect.height / 2.0
      play_rect = rl.Rectangle(pcx - s(27), pcy - s(27), s(54), s(54))
      ui._draw_mici_circle_button(play_rect, pressed=False, tint=rl.Color(255, 255, 255, 210))
      v1 = rl.Vector2(pcx - s(7), pcy - s(10))
      v2 = rl.Vector2(pcx - s(7), pcy + s(10))
      v3 = rl.Vector2(pcx + s(11), pcy)
      rl.draw_triangle_fan([v1, v2, v3], 3, _COL_LABEL)

    if len(self.events) > 1:
      nav_tint = rl.Color(255, 255, 255, 215)
      for rect, hit_rect, label in ((prev_rect, prev_hit, "<"), (next_rect, next_hit, ">")):
        ui._draw_mici_circle_button(rect, pressed=ui._is_pressed(hit_rect, mouse_pos, mouse_down), tint=nav_tint)
        ui._draw_text_centered(ui._font_bold, label, rect, s(24), _COL_LABEL)

    if len(ev.cameras) > 1:
      pill_rect, pill_hit = self.compute_cam_pill_rect(ui)
      rl.draw_rectangle_rounded(pill_rect, 0.5, 12, rl.Color(12, 14, 18, 220))
      rl.draw_rectangle_rounded_lines_ex(pill_rect, 0.5, 12, max(1.0, s(1.0)), rl.Color(255, 255, 255, 55))
      seg_w = (pill_rect.width - s(6)) / float(len(ev.cameras))
      pill_pressed = ui._is_pressed(pill_hit, mouse_pos, mouse_down)
      for i, cam in enumerate(ev.cameras):
        seg_rect = rl.Rectangle(pill_rect.x + s(3) + i * seg_w, pill_rect.y + s(3), seg_w, pill_rect.height - s(6))
        is_active = i == self.cam_idx
        if is_active:
          fill_alpha = 85 if pill_pressed else 62
          rl.draw_rectangle_rounded(seg_rect, 0.5, 10, rl.Color(255, 255, 255, fill_alpha))
        short_name = "cabin" if cam in ("driver", "cabin") else cam
        if ev.is_linked(cam):
          short_name = f"{short_name}*"
        ui._draw_text_centered(
          ui._font_semibold if is_active else ui._font_regular,
          short_name,
          seg_rect,
          s(13),
          _COL_LABEL if is_active else _COL_SUBTEXT,
        )

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class DeleteMenuScreen(Screen):
  name = "delete_menu"

  def __init__(self) -> None:
    self.stop_idx = 0
    self.slider_dragging = False

  @staticmethod
  def compute_rects(
    ui: Any,
  ) -> tuple[
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
  ]:
    s = ui._s
    return (
      rl.Rectangle(s(12), s(10), s(40), s(40)),
      rl.Rectangle(0, 0, s(66), s(60)),
      rl.Rectangle(ui.width - s(126), s(10), s(114), s(40)),
      rl.Rectangle(ui.width - s(134), 0, s(134), s(60)),
      rl.Rectangle(s(16), s(120), s(42), s(42)),
      rl.Rectangle(0, s(108), s(64), s(62)),
      rl.Rectangle(ui.width - s(58), s(120), s(42), s(42)),
      rl.Rectangle(ui.width - s(64), s(108), s(64), s(62)),
      rl.Rectangle(s(76), s(136), ui.width - s(152), s(10)),
      rl.Rectangle(s(64), s(108), ui.width - s(128), s(62)),
      rl.Rectangle(s(48), s(178), ui.width - s(96), s(48)),
      rl.Rectangle(s(36), s(172), ui.width - s(72), s(62)),
    )

  def step_stop(self, delta: int) -> None:
    self.stop_idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self.stop_idx + int(delta)))

  def set_stop_from_x(self, ui: Any, px_x: float) -> None:
    _, _, _, _, _, _, _, _, track_r, _, _, _ = self.compute_rects(ui)
    if track_r.width <= 0:
      return
    frac = max(0.0, min(1.0, (float(px_x) - float(track_r.x)) / float(track_r.width)))
    self.stop_idx = int(round(frac * (len(DELETE_RETENTION_STOPS) - 1)))

  def preview(self, gallery: GalleryScreen, now: float | None = None) -> tuple[DeleteRetentionStop, int, int, int]:
    idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self.stop_idx))
    stop = DELETE_RETENTION_STOPS[idx]
    total = len(gallery.events)
    del_count = len(select_events_to_delete(gallery.events, stop.key, now=now))
    keep_count = max(0, total - del_count)
    return stop, del_count, keep_count, total

  def needs_60fps(self, ui: Any) -> bool:
    return bool(self.slider_dragging or ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(self.slider_dragging or ui._overlay_swipe.is_dragging)

  def on_enter(self, ui: Any) -> None:
    self.stop_idx = 0
    self.slider_dragging = False
    ui._overlay_swipe.open(time.monotonic())

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.slider_dragging = False

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _back_r, back_hit, _this_r, this_hit, _minus_r, minus_hit, _plus_r, plus_hit, _track_r, slider_hit, _action_r, action_hit = (
      self.compute_rects(ui)
    )
    if inp.clicked and rl.check_collision_point_rec(inp.mouse_pos, slider_hit):
      self.slider_dragging = True
      self.set_stop_from_x(ui, float(inp.mouse_pos.x))
      return
    if self.slider_dragging:
      if inp.mouse_down:
        self.set_stop_from_x(ui, float(inp.mouse_pos.x))
      else:
        self.slider_dragging = False
      return

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_delete_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_delete_menu()
    elif rl.is_key_pressed(rl.KEY_LEFT):
      self.step_stop(-1)
    elif rl.is_key_pressed(rl.KEY_RIGHT):
      self.step_stop(1)
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_hit):
        ui._close_delete_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, this_hit):
        ui._open_confirm_delete()
      elif rl.check_collision_point_rec(inp.mouse_pos, minus_hit):
        self.step_stop(-1)
      elif rl.check_collision_point_rec(inp.mouse_pos, plus_hit):
        self.step_stop(1)
      elif rl.check_collision_point_rec(inp.mouse_pos, action_hit):
        ui._open_bulk_confirm_delete()

  def render(self, ui: Any, inp: FrameInput) -> None:
    assert ui._font_bold is not None and ui._font_semibold is not None and ui._font_regular is not None
    s = ui._s
    mouse_pos, mouse_down = inp.mouse_pos, inp.mouse_down
    back_r, back_hit, this_r, this_hit, minus_r, minus_hit, plus_r, plus_hit, track_r, _slider_hit, action_r, action_hit = (
      self.compute_rects(ui)
    )
    stop, del_count, keep_count, total = self.preview(ui._gallery_screen)
    idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self.stop_idx))
    count_stops = max(1, len(DELETE_RETENTION_STOPS) - 1)
    frac = float(idx) / float(count_stops)

    rl.clear_background(_COL_BG)
    ui._draw_mici_small_button(back_r, pressed=ui._is_pressed(back_hit, mouse_pos, mouse_down))
    ui._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(18), s(18), _COL_LABEL)

    title_x = back_r.x + back_r.width + s(8)
    title_w = max(s(80), this_r.x - title_x - s(8))
    title_rect = rl.Rectangle(title_x, s(10), title_w, s(40))
    ui._draw_text_centered(ui._font_bold, "delete captures", title_rect, s(18), _COL_LABEL)

    ui._draw_mici_rect_button(this_r, pressed=ui._is_pressed(this_hit, mouse_pos, mouse_down))
    ui._draw_text_centered(ui._font_semibold, "this one", this_r, s(15), _COL_LABEL)

    policy_rect = rl.Rectangle(s(16), s(58), ui.width - s(32), s(26))
    ui._draw_text_centered(ui._font_bold, stop.menu_label, policy_rect, s(20), _COL_LABEL)

    preview_rect = rl.Rectangle(s(16), s(84), ui.width - s(32), s(20))
    if del_count > 0:
      preview_txt = f"removes {del_count} of {total}  |  keeps {keep_count}"
      preview_col = _COL_AMBER
    else:
      preview_txt = f"nothing older to delete  |  keeps all {total}"
      preview_col = _COL_MUTED
    ui._draw_text_centered(ui._font_regular, preview_txt, preview_rect, s(14), preview_col)

    ui._draw_mici_circle_button(minus_r, pressed=ui._is_pressed(minus_hit, mouse_pos, mouse_down))
    ui._draw_text_centered(ui._font_bold, "-", minus_r, s(24), _COL_LABEL if idx > 0 else _COL_MUTED)
    ui._draw_mici_circle_button(plus_r, pressed=ui._is_pressed(plus_hit, mouse_pos, mouse_down))
    ui._draw_text_centered(ui._font_bold, "+", plus_r, s(22), _COL_LABEL if idx < count_stops else _COL_MUTED)

    rl.draw_rectangle_rounded(track_r, 1.0, 8, rl.Color(44, 44, 48, 255))
    fill_w = max(0.0, track_r.width * frac)
    active_col = _COL_RED if stop.key == "all" else _COL_AMBER
    if fill_w > s(2):
      rl.draw_rectangle_rounded(rl.Rectangle(track_r.x, track_r.y, fill_w, track_r.height), 1.0, 8, active_col)

    track_cy = track_r.y + track_r.height / 2.0
    for i in range(len(DELETE_RETENTION_STOPS)):
      tx = track_r.x + (track_r.width * float(i) / float(count_stops))
      dot_col = rl.Color(255, 255, 255, 200) if i <= idx else rl.Color(120, 120, 126, 170)
      rl.draw_circle(int(tx), int(track_cy), s(2.5), dot_col)

    thumb_x = track_r.x + track_r.width * frac
    thumb_r = s(13.5 if self.slider_dragging else 11.5)
    rl.draw_circle(int(thumb_x), int(track_cy), thumb_r + s(2.0), rl.Color(0, 0, 0, 170))
    rl.draw_circle(int(thumb_x), int(track_cy), thumb_r, _COL_LABEL)

    ui._draw_text(ui._font_regular, "all", track_r.x - s(2), track_r.y + track_r.height + s(6), s(12), _COL_MUTED)
    end_lbl = "30d"
    end_w, _ = ui._text_size(ui._font_regular, end_lbl, s(12))
    ui._draw_text(ui._font_regular, end_lbl, track_r.x + track_r.width - end_w + s(2), track_r.y + track_r.height + s(6), s(12), _COL_MUTED)

    action_pressed = ui._is_pressed(action_hit, mouse_pos, mouse_down)
    if del_count > 0:
      bg_col = rl.Color(200, 44, 44, 255) if action_pressed else _COL_RED_FALLBACK
      border_col = rl.Color(255, 110, 105, 175)
      if stop.key == "all":
        btn_label = f"delete all {del_count} {'event' if del_count == 1 else 'events'}"
      else:
        btn_label = f"delete {del_count} {'event' if del_count == 1 else 'events'}"
      rl.draw_rectangle_rounded(action_r, 0.32, 12, bg_col)
      rl.draw_rectangle_rounded_lines_ex(action_r, 0.32, 12, max(1.0, s(1.5)), border_col)
      tw, th = ui._text_size(ui._font_bold, btn_label, s(18))
      icon_gap = s(8)
      icon_w = s(18)
      total_w = icon_w + icon_gap + tw
      start_x = action_r.x + (action_r.width - total_w) / 2.0
      ui._draw_icon_fitted("trash", start_x + icon_w / 2.0, action_r.y + action_r.height / 2.0, icon_w, s(20), _COL_LABEL)
      ui._draw_text(ui._font_bold, btn_label, start_x + icon_w + icon_gap, action_r.y + (action_r.height - th) / 2.0, s(18), _COL_LABEL)
    else:
      rl.draw_rectangle_rounded(action_r, 0.32, 12, _COL_CARD_FALLBACK)
      rl.draw_rectangle_rounded_lines_ex(action_r, 0.32, 12, 1.0, _COL_BORDER_FALLBACK)
      ui._draw_text_centered(ui._font_semibold, "no matching events", action_r, s(17), _COL_MUTED)

    ui._draw_nav_bar(ui._overlay_swipe.bar_alpha(time.monotonic()))


class DeleteConfirmScreen(Screen):
  name = "delete_confirm"
  renders_underlay = True

  def __init__(self, dialog: Any) -> None:
    self.dialog = dialog
    self.mode = "single"
    self.policy = "all"
    self.lines: list[str] = ["slide to", "delete", "capture"]

  def configure_single(self) -> None:
    self.mode = "single"
    self.policy = "all"
    self.lines = ["slide to", "delete", "capture"]

  def configure_bulk(self, policy: str, del_count: int) -> None:
    self.mode = "bulk"
    self.policy = policy
    if policy == "all":
      self.lines = ["slide to", "delete", f"all {del_count}"]
    else:
      noun = "event" if del_count == 1 else "events"
      self.lines = ["slide to", "delete", f"{del_count} {noun}"]

  def needs_60fps(self, ui: Any) -> bool:  # noqa: ARG002
    return True

  def is_interacting(self, ui: Any) -> bool:  # noqa: ARG002
    return bool(self.dialog.is_interacting)

  def on_enter(self, ui: Any) -> None:  # noqa: ARG002
    self.dialog.open(time.monotonic())

  def on_exit(self, ui: Any) -> None:  # noqa: ARG002
    self.dialog.close_immediately()

  def on_sleep(self, ui: Any) -> None:
    ui._close_confirm_delete()

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if rl.is_key_pressed(rl.KEY_ESCAPE):
      self.dialog.dismiss()
    outcome = self.dialog.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, dt=inp.dt, now=inp.now
    )
    if outcome == "confirmed":
      self.execute(ui)
    elif outcome == "dismissed":
      ui._close_confirm_delete()

  def execute(self, ui: Any, now: float | None = None) -> int:
    if self.mode == "bulk":
      ui._gallery_screen.stop_video()
      ui._gallery_screen.unload_preview()
      deleted_events = 0
      if ui.captures_dir is not None:
        deleted_events, _ = delete_capture_events(ui.captures_dir, self.policy, now=now)
      ui._close_delete_menu()
      ui._gallery_screen.refresh(ui)
      noun = "event" if deleted_events == 1 else "events"
      ui.state.set_toast(f"Deleted {deleted_events} {noun}")
      return deleted_events
    ui._gallery_screen.delete_current(ui)
    ui.pop_screen("delete_menu")
    ui._delete_menu_screen.slider_dragging = False
    return 1

  def render(self, ui: Any, inp: FrameInput) -> None:  # noqa: ARG002
    ui._render_slider_dialog(
      self.dialog,
      self.lines,
      ui._ui_textures.get("trash"),
      red=True,
      max_icon_px=86.0,
    )
