"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Minimal openpilot UI hook for enabling low-power Sentry Mode.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import raylib_nb as rl  # type: ignore[import-not-found]

from openpilot.selfdrive.ui.mici.widgets.button import BigCircleButton  # type: ignore[import-not-found]
from openpilot.selfdrive.ui.mici.widgets.dialog import BigConfirmationDialog  # type: ignore[import-not-found]
from openpilot.selfdrive.ui.ui_state import ui_state  # type: ignore[import-not-found]
from openpilot.system.ui.lib.application import gui_app  # type: ignore[import-not-found]

from tools.sentry.env import enable_sentry_flag, is_mock_mode, trigger_transition

_CACHED_SENTRY_ICON: Any = None


def _confirm_enable_sentry() -> None:
  enable_sentry_flag()
  trigger_transition(mock=is_mock_mode(), close_ui_fn=gui_app.close)


def _load_sentry_icon():
  global _CACHED_SENTRY_ICON
  if _CACHED_SENTRY_ICON is not None and int(getattr(_CACHED_SENTRY_ICON, "width", 0)) > 0:
    return _CACHED_SENTRY_ICON
  icon_path = Path(__file__).with_name("sentry.png")
  if icon_path.is_file():
    img = None
    try:
      img = rl.load_image(str(icon_path))
      if img.width > 0 and img.height > 0:
        rl.image_resize(img, 64, 68)
        tex = rl.load_texture_from_image(img)
        rl.unload_image(img)
        img = None
        try:
          rl.set_texture_filter(tex, rl.TEXTURE_FILTER_BILINEAR)
        except Exception:
          pass
        _CACHED_SENTRY_ICON = tex
        return tex
    except Exception:
      pass
    finally:
      if img is not None:
        try:
          rl.unload_image(img)
        except Exception:
          pass
  _CACHED_SENTRY_ICON = gui_app.texture("icons_mici/settings/device/cameras.png", 64, 68)
  return _CACHED_SENTRY_ICON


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
