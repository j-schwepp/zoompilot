"""Composable Screen stack, controller protocol, and concrete screens for SentryUI."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import raylib_nb as rl  # type: ignore[import-not-found]

from tools.sentry.mici_keyboard_ui import render_mici_input_dialog
from tools.sentry.video import VideoClipPlayer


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

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    c_r, a_r, s_r, d_r = ui._compute_main_rects()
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
    snap = ui.state.snapshot()
    c_r, a_r, s_r, d_r = ui._compute_main_rects()
    ui._render_main(snap, c_r, a_r, s_r, d_r, mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class DisableConfirmScreen(Screen):
  name = "disable_confirm"
  renders_underlay = True

  def needs_60fps(self, ui: Any) -> bool:
    return True

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._disable_dialog.is_interacting)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._disable_dialog.dismiss()
    outcome = ui._disable_dialog.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, dt=inp.dt, now=inp.now
    )
    if outcome == "confirmed":
      ui.disable_requested = True
      ui._exit_requested = True
    elif outcome == "dismissed":
      ui._close_confirm_disable()

  def render(self, ui: Any, inp: FrameInput) -> None:  # noqa: ARG002
    ui._render_confirm_overlay()


class AlertsMenuScreen(Screen):
  name = "alerts_menu"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    back_r, ntfy_r, gmail_r, phone_r = ui._compute_alerts_menu_rects()
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_alerts_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_alerts_menu()
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_alerts_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, ntfy_r):
        ui._open_qr_overlay(return_menu="alerts")
      elif rl.check_collision_point_rec(inp.mouse_pos, gmail_r):
        ui._open_email_editor(return_menu="alerts")
      elif rl.check_collision_point_rec(inp.mouse_pos, phone_r):
        ui._open_web_setup(return_menu="alerts")

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_alerts_menu(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class SettingsMenuScreen(Screen):
  name = "settings_menu"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    back_r, motion_r, patrol_r, voltage_r, phone_r, retention_r = ui._compute_settings_menu_rects()
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_settings_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_settings_menu()
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_settings_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, retention_r):
        r_cycle = (0, 3, 7, 14, 30)
        cur_r = int(float(ui._settings_draft.get("retention_days", 14)))
        nxt_r = r_cycle[(r_cycle.index(cur_r) + 1) % len(r_cycle)] if cur_r in r_cycle else 14
        ui._settings_draft = dict(ui.controller.update_device_settings(retention_days=nxt_r))
      elif rl.check_collision_point_rec(inp.mouse_pos, motion_r):
        new_motion = not bool(ui._settings_draft.get("motion_enabled", True))
        ui._settings_draft = dict(ui.controller.update_device_settings(motion_enabled=new_motion))
      elif rl.check_collision_point_rec(inp.mouse_pos, patrol_r):
        cycle = (15, 30, 60, 120)
        cur_p = int(float(ui._settings_draft.get("patrol_interval_sec", 30)))
        nxt_p = cycle[(cycle.index(cur_p) + 1) % len(cycle)] if cur_p in cycle else 30
        ui._settings_draft = dict(ui.controller.update_device_settings(patrol_interval_sec=nxt_p))
      elif rl.check_collision_point_rec(inp.mouse_pos, voltage_r):
        v_cycle = ((True, 12.8), (True, 12.6), (True, 12.4), (True, 12.2), (True, 12.0), (True, 11.8), (False, 12.8))
        cur_v = (bool(ui._settings_draft.get("voltage_enabled", True)), round(float(ui._settings_draft.get("min_voltage_v", 12.8)), 1))
        nxt_en, nxt_v = v_cycle[(v_cycle.index(cur_v) + 1) % len(v_cycle)] if cur_v in v_cycle else (True, 12.8)
        ui._settings_draft = dict(ui.controller.update_device_settings(voltage_enabled=nxt_en, min_voltage_v=nxt_v))
      elif rl.check_collision_point_rec(inp.mouse_pos, phone_r):
        ui._open_web_setup(return_menu="settings")

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_settings_menu(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class WebSetupScreen(Screen):
  name = "web_setup"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, back_r = ui._compute_web_setup_rects()
    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_web_setup()
    elif rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_W):
      ui._close_web_setup()
    elif inp.clicked and rl.check_collision_point_rec(inp.mouse_pos, back_r):
      ui._close_web_setup()

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_web_setup_overlay(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class QrOverlayScreen(Screen):
  name = "qr_overlay"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, tog_r, test_r, new_r, back_r = ui._compute_qr_rects()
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
        ui._qr_enabled = ui.controller.toggle_ntfy_enabled(not ui._qr_enabled)
      elif rl.check_collision_point_rec(inp.mouse_pos, test_r):
        ui.controller.send_test_ntfy()
        ui._close_qr_overlay()
      elif rl.check_collision_point_rec(inp.mouse_pos, new_r):
        ui._qr_server, ui._qr_topic, ui._qr_enabled = ui.controller.rotate_ntfy_topic()

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_qr_overlay(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class EmailEditorScreen(Screen):
  name = "email_editor"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._email_kb_open or ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._email_input.is_interacting or ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if ui._email_kb_open:
      while True:
        ch = int(rl.get_char_pressed())
        if ch <= 0:
          break
        if 32 <= ch <= 126:
          ui._email_input.type_char(chr(ch))
          ui._last_activity = time.monotonic()
      if rl.is_key_pressed(rl.KEY_BACKSPACE):
        ui._email_input.backspace()
        ui._last_activity = time.monotonic()
      elif rl.is_key_pressed(rl.KEY_ENTER):
        ui._commit_email_kb_input()
        ui._email_kb_open = False
        ui._email_input.close_immediately()
      elif rl.is_key_pressed(rl.KEY_ESCAPE):
        ui._email_input.dismiss()

      if ui._email_kb_open:
        outcome = ui._email_input.update(
          inp.lx,
          inp.ly,
          pressed=inp.clicked,
          pointer_down=inp.mouse_down,
          dt=inp.dt,
          now=inp.now,
        )
        if outcome == "confirmed":
          ui._commit_email_kb_input()
          ui._email_kb_open = False
        elif outcome == "dismissed":
          ui._email_kb_open = False
      return

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_email_editor()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_email_editor()
    elif inp.clicked:
      addr_r, pw_r, toggle_r, test_r, web_r, back_r = ui._compute_email_rects()
      if rl.check_collision_point_rec(inp.mouse_pos, addr_r):
        ui._email_kb_field = "addr"
        ui._email_kb_open = True
        while rl.get_char_pressed() > 0:
          pass
        ui._email_input.open(ui._email_draft, time.monotonic(), hint="you@gmail.com", minimum_length=0)
      elif rl.check_collision_point_rec(inp.mouse_pos, pw_r):
        ui._email_kb_field = "password"
        ui._email_kb_open = True
        while rl.get_char_pressed() > 0:
          pass
        ui._email_input.open("", time.monotonic(), hint="gmail app password", minimum_length=0)
      elif rl.check_collision_point_rec(inp.mouse_pos, toggle_r):
        ui._email_enabled_draft = not ui._email_enabled_draft
        ui.controller.update_gmail_settings(enabled=ui._email_enabled_draft)
        ui._refresh_email_state()
      elif rl.check_collision_point_rec(inp.mouse_pos, test_r):
        ui.controller.update_gmail_settings(addr=ui._email_draft.strip(), enabled=ui._email_enabled_draft)
        ui.controller.send_test_email()
        ui._close_email_editor()
      elif rl.check_collision_point_rec(inp.mouse_pos, web_r):
        ui._open_web_setup(return_menu=ui._return_menu or "alerts")
      elif rl.check_collision_point_rec(inp.mouse_pos, back_r):
        ui._close_email_editor()

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_email_editor(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)
    if ui._email_kb_open:
      assert ui._font_regular is not None and ui._font_semibold is not None and ui._font_bold is not None
      render_mici_input_dialog(
        ui._email_input,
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

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging or ui._gallery_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._overlay_swipe.is_dragging or ui._gallery_swipe.is_dragging or ui._video_player is not None)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _, _, _, _, vp_rect = ui._compute_gallery_rects()
    back_hit, del_hit, prev_hit, next_hit = ui._compute_gallery_hit_rects()
    _, cam_pill_hit = ui._compute_gallery_cam_pill_rect()

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_gallery()
      return
    if rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_C):
      ui._close_gallery()
      return
    if rl.is_key_pressed(rl.KEY_LEFT):
      ui._step_gallery(-1)
    elif rl.is_key_pressed(rl.KEY_RIGHT):
      ui._step_gallery(1)

    if ui.mock:
      if rl.is_key_pressed(rl.KEY_S):
        ui.backlight.sleep()
        return
      _handle_mock_shortcuts(ui)

    swipe_step = ui._gallery_swipe.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, can_swipe=(len(ui._capture_events) > 1)
    )
    if swipe_step != 0:
      ui._step_gallery(swipe_step)

    if inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_hit):
        ui._close_gallery()
        return
      if ui._capture_events and rl.check_collision_point_rec(inp.mouse_pos, del_hit):
        ui._open_delete_menu()
        return

    if inp.released and not ui._gallery_swipe.last_drag_consumed:
      cur_ev, _cur_cam, _cur_photo, cur_video = ui._current_gallery_event_and_media()
      if len(ui._capture_events) > 1 and rl.check_collision_point_rec(inp.mouse_pos, prev_hit):
        ui._step_gallery(-1)
      elif len(ui._capture_events) > 1 and rl.check_collision_point_rec(inp.mouse_pos, next_hit):
        ui._step_gallery(1)
      elif cur_ev is not None and len(cur_ev.cameras) > 1 and rl.check_collision_point_rec(inp.mouse_pos, cam_pill_hit):
        ui._toggle_gallery_camera()
      elif cur_ev is not None and rl.check_collision_point_rec(inp.mouse_pos, vp_rect):
        if ui._video_player is not None:
          ui._stop_video_playback()
        elif cur_video is not None:
          player = VideoClipPlayer()
          if player.open(cur_video, int(vp_rect.width), int(vp_rect.height)):
            ui._video_player = player
            ui._playing_video_path = cur_video

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_gallery(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class DeleteMenuScreen(Screen):
  name = "delete_menu"

  def needs_60fps(self, ui: Any) -> bool:
    return bool(ui._delete_slider_dragging or ui._overlay_swipe.is_dragging)

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._delete_slider_dragging or ui._overlay_swipe.is_dragging)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    _back_r, back_hit, _this_r, this_hit, _minus_r, minus_hit, _plus_r, plus_hit, _track_r, slider_hit, _action_r, action_hit = (
      ui._compute_delete_menu_rects()
    )
    if inp.clicked and rl.check_collision_point_rec(inp.mouse_pos, slider_hit):
      ui._delete_slider_dragging = True
      ui._set_delete_stop_from_x(float(inp.mouse_pos.x))
      return
    if ui._delete_slider_dragging:
      if inp.mouse_down:
        ui._set_delete_stop_from_x(float(inp.mouse_pos.x))
      else:
        ui._delete_slider_dragging = False
      return

    if ui._overlay_swipe.update(inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, now=inp.now):
      ui._close_delete_menu()
    elif rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._close_delete_menu()
    elif rl.is_key_pressed(rl.KEY_LEFT):
      ui._step_delete_stop(-1)
    elif rl.is_key_pressed(rl.KEY_RIGHT):
      ui._step_delete_stop(1)
    elif inp.clicked:
      if rl.check_collision_point_rec(inp.mouse_pos, back_hit):
        ui._close_delete_menu()
      elif rl.check_collision_point_rec(inp.mouse_pos, this_hit):
        ui._open_confirm_delete()
      elif rl.check_collision_point_rec(inp.mouse_pos, minus_hit):
        ui._step_delete_stop(-1)
      elif rl.check_collision_point_rec(inp.mouse_pos, plus_hit):
        ui._step_delete_stop(1)
      elif rl.check_collision_point_rec(inp.mouse_pos, action_hit):
        ui._open_bulk_confirm_delete()

  def render(self, ui: Any, inp: FrameInput) -> None:
    ui._render_delete_menu(mouse_pos=inp.mouse_pos, mouse_down=inp.mouse_down)


class DeleteConfirmScreen(Screen):
  name = "delete_confirm"
  renders_underlay = True

  def needs_60fps(self, ui: Any) -> bool:
    return True

  def is_interacting(self, ui: Any) -> bool:
    return bool(ui._delete_dialog.is_interacting)

  def handle_input(self, ui: Any, inp: FrameInput) -> None:
    if rl.is_key_pressed(rl.KEY_ESCAPE):
      ui._delete_dialog.dismiss()
    outcome = ui._delete_dialog.update(
      inp.lx, inp.ly, pressed=inp.clicked, pointer_down=inp.mouse_down, dt=inp.dt, now=inp.now
    )
    if outcome == "confirmed":
      ui._execute_confirmed_delete()
    elif outcome == "dismissed":
      ui._close_confirm_delete()

  def render(self, ui: Any, inp: FrameInput) -> None:  # noqa: ARG002
    ui._render_delete_confirm_overlay()
