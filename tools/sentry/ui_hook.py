"""Minimal openpilot UI hook for enabling low-power Sentry Mode."""

from __future__ import annotations

from pathlib import Path

from openpilot.selfdrive.ui.mici.widgets.button import BigCircleButton  # type: ignore[import-not-found]
from openpilot.selfdrive.ui.mici.widgets.dialog import BigConfirmationDialog  # type: ignore[import-not-found]
from openpilot.selfdrive.ui.ui_state import ui_state  # type: ignore[import-not-found]
from openpilot.system.ui.lib.application import gui_app  # type: ignore[import-not-found]

from tools.sentry.env import enable_sentry_flag, is_mock_mode, trigger_transition


def _confirm_enable_sentry() -> None:
  enable_sentry_flag()
  trigger_transition(mock=is_mock_mode(), close_ui_fn=gui_app.close)


def _load_sentry_icon():
  icon_path = Path(__file__).with_name("sentry.png")
  if icon_path.is_file():
    try:
      image_obj = gui_app._load_image_from_path(str(icon_path), 64, 68)
      texture_obj = gui_app._load_texture_from_image(image_obj)
      if getattr(gui_app, "_scale", 1.0) != 1.0:
        texture_obj.width = 64
        texture_obj.height = 68
      return texture_obj
    except Exception:
      pass
  return gui_app.texture("icons_mici/settings/device/cameras.png", 64, 68)


def build_sentry_mode_button() -> BigCircleButton:
  """Return the offroad-only Enable Sentry Mode button for DeviceLayoutMici."""
  icon = _load_sentry_icon()
  btn = BigCircleButton(
    icon,
    red=False,
    description="Stop zoompilot and switch to low-power Sentry Mode monitoring.",
    title="sentry mode",
  )
  btn.set_visible(lambda: ui_state.is_offroad())
  btn.set_enabled(lambda: ui_state.is_offroad())
  btn.set_click_callback(
    lambda: gui_app.push_widget(
      BigConfirmationDialog(
        "slide to\nenter\nsentry",
        icon,
        _confirm_enable_sentry,
        exit_on_confirm=False,
        red=True,
      )
    )
  )
  return btn
