"""Minimal OLED-friendly Raylib touch UI unified with openpilot's native mici design language."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import raylib_nb as rl  # type: ignore[import-not-found]
from PIL import Image

from tools.sentry.capture import (
  CaptureEvent,
  DeleteRetentionStop,
)
from tools.sentry.mici_keyboard_ui import (
  load_keyboard_textures,
  unload_keyboard_textures,
)
from tools.sentry.power import BacklightController
from tools.sentry.ui_screens import (
  AlertsMenuScreen,
  DeleteConfirmScreen,
  DeleteMenuScreen,
  DisableConfirmScreen,
  EmailEditorScreen,
  FrameInput,
  GalleryScreen,
  MainScreen,
  QrOverlayScreen,
  Screen,
  SentryControllerProtocol,
  SettingsMenuScreen,
  WebSetupScreen,
  _NullController,
)

log = logging.getLogger("sentry.ui")

# Openpilot mici palette (pure OLED black + Inter white/grey hierarchy)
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

MICI_UI_ASSET_RELPATHS: dict[str, str] = {
  "btn_rect": "buttons/button_rectangle.png",
  "btn_rect_pressed": "buttons/button_rectangle_pressed.png",
  "btn_circle": "buttons/button_circle.png",
  "btn_circle_pressed": "buttons/button_circle_pressed.png",
  "btn_circle_red": "buttons/button_circle_red.png",
  "btn_circle_red_pressed": "buttons/button_circle_red_pressed.png",
  "small_btn": "setup/small_button.png",
  "small_btn_pressed": "setup/small_button_pressed.png",
  "forget_btn": "settings/network/new/forget_button.png",
  "forget_btn_pressed": "settings/network/new/forget_button_pressed.png",
  "toggle_pill_on": "buttons/toggle_pill_enabled.png",
  "toggle_pill_off": "buttons/toggle_pill_disabled.png",
  "toggle_dot_on": "buttons/toggle_dot_enabled.png",
  "toggle_dot_off": "buttons/toggle_dot_disabled.png",
  "cameras": "settings/device/cameras.png",
  "power": "settings/device/power.png",
  "phone": "settings/device/phone.png",
  "reboot": "settings/device/reboot.png",
  "alerts_bell": "alerts_bell.png",
  "settings": "settings.png",
  "lock": "settings/network/new/lock.png",
  "cell_full": "settings/network/cell_strength_full.png",
  "cell_medium": "settings/network/cell_strength_medium.png",
  "cell_none": "settings/network/cell_strength_none.png",
  "trash": "settings/network/new/trash.png",
  "warn_orange": "offroad_alerts/orange_warning.png",
  "warn_red": "offroad_alerts/red_warning.png",
  "cancel": "setup/cancel.png",
}


@dataclass
class SentryStatusSnapshot:
  last_trigger_reason: str = "None yet"
  last_trigger_time: str = "--"
  alert_count: int = 0
  capture_count: int = 0
  network_status: str = "Checking..."
  toast: str = ""
  toast_until: float = 0.0
  voltage_v: float | None = None
  voltage_low: bool = False
  shutdown_remaining_sec: float | None = None
  arming_remaining_sec: float = 0.0


class SentryState:
  """Thread-safe shared state between monitor thread and Raylib UI."""

  def __init__(self, initial_captures: int = 0, initial_network: str = "Checking..."):
    self._lock = threading.Lock()
    self._snap = SentryStatusSnapshot(capture_count=initial_captures, network_status=initial_network)

  def record_trigger(self, reason: str, ts_text: str, is_heartbeat: bool, capture_count: int, toast: str) -> None:
    with self._lock:
      self._snap.last_trigger_reason = reason
      self._snap.last_trigger_time = ts_text
      if not is_heartbeat:
        self._snap.alert_count += 1
      self._snap.capture_count = capture_count
      self._snap.toast = toast
      self._snap.toast_until = time.monotonic() + 5.0

  def set_network(self, status: str) -> None:
    with self._lock:
      self._snap.network_status = status

  def set_capture_count(self, count: int) -> None:
    with self._lock:
      self._snap.capture_count = count

  def set_toast(self, message: str, duration_sec: float = 4.0) -> None:
    with self._lock:
      self._snap.toast = message
      self._snap.toast_until = time.monotonic() + duration_sec

  def set_voltage(self, voltage_v: float | None, is_low: bool, remaining_sec: float | None) -> None:
    with self._lock:
      self._snap.voltage_v = voltage_v
      self._snap.voltage_low = is_low
      self._snap.shutdown_remaining_sec = remaining_sec

  def set_arming_remaining(self, remaining_sec: float) -> None:
    with self._lock:
      self._snap.arming_remaining_sec = max(0.0, float(remaining_sec))

  def snapshot(self) -> SentryStatusSnapshot:
    with self._lock:
      return SentryStatusSnapshot(
        last_trigger_reason=self._snap.last_trigger_reason,
        last_trigger_time=self._snap.last_trigger_time,
        alert_count=self._snap.alert_count,
        capture_count=self._snap.capture_count,
        network_status=self._snap.network_status,
        toast=self._snap.toast if time.monotonic() < self._snap.toast_until else "",
        toast_until=self._snap.toast_until,
        voltage_v=self._snap.voltage_v,
        voltage_low=self._snap.voltage_low,
        shutdown_remaining_sec=self._snap.shutdown_remaining_sec,
        arming_remaining_sec=self._snap.arming_remaining_sec,
      )


def _default_window_size(mock: bool) -> tuple[int, int]:
  env_w = os.environ.get("SENTRY_WIDTH")
  env_h = os.environ.get("SENTRY_HEIGHT")
  if env_w and env_h:
    try:
      return int(env_w), int(env_h)
    except ValueError:
      pass
  if os.environ.get("BIG") == "1":
    return (2160, 1080)
  return (536, 240)


def _load_fonts() -> tuple[rl.Font, rl.Font, rl.Font, rl.Font, list[rl.Font]]:
  """Load Audiowide + Inter fonts with bilinear filtering."""
  repo_root = Path(__file__).resolve().parents[2]
  font_dir = repo_root / "openpilot" / "selfdrive" / "assets" / "fonts"
  loaded: list[rl.Font] = []

  def _try_load(filename: str, px: int = 64) -> rl.Font | None:
    path = font_dir / filename
    if not path.is_file():
      return None
    try:
      font = rl.load_font_ex(str(path), px, None, 0)
      try:
        rl.set_texture_filter(font.texture, rl.TEXTURE_FILTER_BILINEAR)
      except Exception:
        pass
      loaded.append(font)
      return font
    except Exception:
      return None

  brand = _try_load("Audiowide-Regular.ttf")
  bold = _try_load("Inter-Bold.ttf")
  semibold = _try_load("Inter-SemiBold.ttf", px=96)
  regular = _try_load("Inter-Regular.ttf")
  default_font = rl.get_font_default()
  resolved_bold = bold or default_font
  resolved_semibold = semibold or resolved_bold
  resolved_reg = regular or default_font
  resolved_brand = brand or resolved_bold
  return resolved_brand, resolved_bold, resolved_semibold, resolved_reg, loaded


def _short_network_label(network_status: str, mock: bool) -> tuple[str, bool]:
  """Return (short_pill_text, is_connected)."""
  if mock:
    return "MOCK", False
  if "Connected" in network_status:
    return "LTE", True
  if "Standby" in network_status:
    return "STBY", False
  if "Down" in network_status or "Offline" in network_status:
    return "OFF", False
  cleaned = network_status.replace("Network:", "").strip().upper()
  return (cleaned[:6] if cleaned else "NET"), False


def _load_capture_texture(path: Path, max_w: int, max_h: int) -> rl.Texture | None:
  """Decode a JPEG via Pillow and upload RGBA pixels directly in memory (zero disk temp files)."""
  try:
    with Image.open(path) as im:
      rgba = im.convert("RGBA")
      resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
      rgba.thumbnail((max(1, max_w), max(1, max_h)), resample)
      w, h = rgba.width, rgba.height
      if w <= 0 or h <= 0:
        return None
      blank = rl.gen_image_color(w, h, rl.BLACK)
      tex = rl.load_texture_from_image(blank)
      rl.unload_image(blank)
      rl.update_texture(tex, rgba.tobytes())
    try:
      rl.set_texture_filter(tex, rl.TEXTURE_FILTER_BILINEAR)
    except Exception:
      pass
    return tex
  except Exception as exc:
    log.warning("Failed to load capture preview %s: %s", path, exc)
    return None


def _make_qr_texture(url: str) -> rl.Texture | None:
  """Generate a crisp black-on-white QR texture using openpilot's built-in QR encoder."""
  try:
    from openpilot.common.qrcode import make_texture  # type: ignore[import-not-found]
    tex = make_texture(url, inverted=False)
    try:
      rl.set_texture_filter(tex, rl.TEXTURE_FILTER_POINT)
    except Exception:
      pass
    return tex
  except Exception as exc:
    log.warning("Failed to generate QR texture: %s", exc)
    return None


def _short_topic_hint(server_url: str, topic: str) -> str:
  host = server_url.replace("https://", "").replace("http://", "").rstrip("/")
  if not topic:
    return host
  if len(topic) > 16:
    return f"{host}/{topic[:9]}...{topic[-4:]}"
  return f"{host}/{topic}"


def _load_png_texture(path: Path) -> rl.Texture | None:
  """Load a PNG file into a Raylib GPU texture with bilinear filtering."""
  if not path.is_file():
    log.warning("Missing texture asset: %s", path)
    return None
  try:
    img = rl.load_image(str(path))
    if img.width <= 0 or img.height <= 0:
      rl.unload_image(img)
      return None
    tex = rl.load_texture_from_image(img)
    rl.unload_image(img)
    try:
      rl.set_texture_filter(tex, rl.TEXTURE_FILTER_BILINEAR)
    except Exception:
      pass
    return tex
  except Exception as exc:
    log.warning("Failed to load texture %s: %s", path, exc)
    return None


def _load_mici_slider_textures() -> dict[str, rl.Texture]:
  """Load openpilot mici slider textures from assets."""
  repo_root = Path(__file__).resolve().parents[2]
  assets_dir = repo_root / "openpilot" / "selfdrive" / "assets"
  spec = {
    "bg": assets_dir / "icons_mici" / "buttons" / "slider_bg.png",
    "circle": assets_dir / "icons_mici" / "buttons" / "button_circle.png",
    "circle_pressed": assets_dir / "icons_mici" / "buttons" / "button_circle_pressed.png",
    "icon": assets_dir / "icons_mici" / "settings" / "device" / "lkas.png",
  }
  textures: dict[str, rl.Texture] = {}
  for key, path in spec.items():
    tex = _load_png_texture(path)
    if tex is not None:
      textures[key] = tex
  return textures


def _load_mici_ui_textures() -> dict[str, rl.Texture]:
  """Load shared openpilot mici icons and button textures from assets."""
  repo_root = Path(__file__).resolve().parents[2]
  icons_dir = repo_root / "openpilot" / "selfdrive" / "assets" / "icons_mici"
  textures: dict[str, rl.Texture] = {}
  for key, rel_path in MICI_UI_ASSET_RELPATHS.items():
    tex = _load_png_texture(icons_dir / rel_path)
    if tex is not None:
      textures[key] = tex
  sentry_icon = _load_png_texture(Path(__file__).with_name("sentry.png"))
  if sentry_icon is not None:
    textures["sentry"] = sentry_icon
  return textures


def _first_order(cur: float, target: float, rc: float, dt: float) -> float:
  alpha = dt / (rc + dt)
  return (1.0 - alpha) * cur + alpha * target


def _bounce(cur: float, vel: float, target: float, rc: float, dt: float, bounce: float) -> tuple[float, float]:
  cur = _first_order(cur, target, rc, dt)
  scale = dt / (1.0 / 60.0)
  vel += (target - cur) * bounce * scale * dt
  vel = _first_order(vel, 0.0, 0.15, dt)
  if abs(vel) < 1e-3:
    vel = 0.0
  cur += vel
  return cur, vel


class MiciSliderDialogState:
  """Pure-Python state machine replicating openpilot mici BigConfirmationDialog + BigSlider + NavWidget."""

  SCREEN_W = 536.0
  SCREEN_H = 240.0
  SLIDER_BG_W = 520.0
  SLIDER_BG_H = 180.0
  CIRCLE_SIZE = 180.0
  HORIZONTAL_PADDING = 8.0
  ACTIVATED_X = -(SLIDER_BG_W - CIRCLE_SIZE)
  DRAG_THRESHOLD = -(SLIDER_BG_W + 2.0 * HORIZONTAL_PADDING) / 2.0
  PRESSED_SCALE = 1.07
  CONFIRM_DELAY = 0.2
  PRESS_HOLD_FLASH = 0.075

  SWIPE_AWAY_THRESHOLD = 80.0
  START_DISMISSING_THRESHOLD = 40.0
  BLOCK_SWIPE_AWAY_THRESHOLD = 60.0
  BACK_TOUCH_AREA_PERCENTAGE = 0.65

  NAV_BAR_MARGIN = 6.0
  NAV_BAR_WIDTH = 205.0
  NAV_BAR_HEIGHT = 8.0
  DISMISS_PUSH_OFFSET = NAV_BAR_MARGIN + NAV_BAR_HEIGHT + 50.0
  NAV_BAR_FADE_AFTER = 2.0

  def __init__(self) -> None:
    self.active = False
    self.y_pos = self.SCREEN_H
    self.y_vel = 0.0
    self.y_rc = 0.1
    self.drag_start_pos: tuple[float, float] | None = None
    self.dragging_down = False
    self.playing_dismiss_animation = False

    self.dragging_circle = False
    self.start_x_circle = 0.0
    self.scroll_x_circle = 0.0
    self.scroll_x_filtered = 0.0
    self.circle_scale = 1.0
    self.circle_scale_vel = 0.0
    self.circle_press_time: float | None = None
    self.confirmed_time = 0.0

    self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    self.nav_bar_alpha = 1.0
    self.nav_bar_target_alpha = 1.0
    self.nav_bar_show_time = 0.0
    self.nav_bar_fade_time = 0.0
    self.shimmer_start_time = 0.0
    self._prev_down = False

  def open(self, now: float) -> None:
    self.active = True
    self.reset_slider(now=now)
    self.scroll_x_filtered = 0.0
    self.circle_scale = 1.0
    self.circle_scale_vel = 0.0
    self.y_pos = self.SCREEN_H
    self.y_vel = 0.0
    self.y_rc = 0.1
    self.drag_start_pos = None
    self.dragging_down = False
    self.playing_dismiss_animation = False
    self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    self.nav_bar_alpha = 1.0
    self.nav_bar_target_alpha = 1.0
    self.nav_bar_show_time = now
    self.nav_bar_fade_time = now
    self._prev_down = False

  def reset_slider(self, now: float | None = None) -> None:
    self.dragging_circle = False
    self.circle_press_time = None
    self.confirmed_time = 0.0
    self.scroll_x_circle = 0.0
    if now is not None:
      self.shimmer_start_time = now

  def dismiss(self) -> None:
    if not self.playing_dismiss_animation:
      self.playing_dismiss_animation = True
      self.y_rc = 0.2
      self.drag_start_pos = None
      self.dragging_down = False
      self.dragging_circle = False

  def close_immediately(self) -> None:
    self.active = False
    self.drag_start_pos = None
    self.dragging_down = False
    self.playing_dismiss_animation = False
    self.dragging_circle = False
    self.circle_press_time = None
    self.confirmed_time = 0.0
    self.scroll_x_circle = 0.0
    self.scroll_x_filtered = 0.0
    self._prev_down = False

  @property
  def confirmed(self) -> bool:
    return self.confirmed_time > 0.0

  @property
  def is_dismissing(self) -> bool:
    return self.dragging_down or self.playing_dismiss_animation

  @property
  def is_interacting(self) -> bool:
    return self.dragging_circle or self.drag_start_pos is not None

  @property
  def slider_percentage(self) -> float:
    return min(max(-self.scroll_x_filtered / abs(self.ACTIVATED_X), 0.0), 1.0)

  def circle_pressed(self, now: float) -> bool:
    return (
      self.dragging_circle
      or self.confirmed
      or (self.circle_press_time is not None and (now - self.circle_press_time) < self.PRESS_HOLD_FLASH)
    )

  def update(
    self,
    pointer_x: float,
    pointer_y: float,
    pressed: bool,
    pointer_down: bool,
    dt: float,
    now: float,
  ) -> str | None:
    """Advance dialog and slider state for one frame in logical 536x240 coords.

    Returns 'confirmed', 'dismissed', or None.
    """
    step_dt = min(0.05, max(1.0 / 120.0, float(dt)))
    released = (self._prev_down and not pointer_down) or (pressed and not pointer_down)

    if not self.playing_dismiss_animation:
      if pressed:
        self.y_rc = 0.04
        if not self.confirmed and pointer_y < self.SCREEN_H * self.BACK_TOUCH_AREA_PERCENTAGE:
          self.drag_start_pos = (pointer_x, pointer_y)

        bg_x = (self.SCREEN_W - self.SLIDER_BG_W) / 2.0
        hit_left = bg_x + (self.SLIDER_BG_W - self.CIRCLE_SIZE) + self.scroll_x_filtered - self.HORIZONTAL_PADDING * 2.0
        hit_right = hit_left + self.CIRCLE_SIZE + self.HORIZONTAL_PADDING * 2.0
        if (
          not self.is_dismissing
          and not self.confirmed
          and hit_left <= pointer_x <= hit_right
          and self.y_pos <= pointer_y <= self.y_pos + self.SCREEN_H
        ):
          self.dragging_circle = True
          self.start_x_circle = pointer_x
          self.circle_press_time = now

      if pointer_down:
        if self.drag_start_pos is not None:
          dx = pointer_x - self.drag_start_pos[0]
          dy = pointer_y - self.drag_start_pos[1]
          horiz_block = abs(dx) > self.BLOCK_SWIPE_AWAY_THRESHOLD
          up_block = dy < -self.BLOCK_SWIPE_AWAY_THRESHOLD
          if not (horiz_block or up_block):
            if dy > self.START_DISMISSING_THRESHOLD:
              self.dragging_down = True
              if not self.confirmed:
                self.dragging_circle = False
                self.scroll_x_circle = 0.0
                self.circle_press_time = None
          else:
            if not self.dragging_down:
              self.drag_start_pos = None

        if self.dragging_circle and not self.is_dismissing:
          self.scroll_x_circle = max(self.ACTIVATED_X, min(0.0, pointer_x - self.start_x_circle))
          if self.scroll_x_circle < -30.0 and not self.dragging_down:
            self.drag_start_pos = None

      if released:
        self.y_rc = 0.1
        if self.drag_start_pos is not None:
          if not self.confirmed and (pointer_y - self.drag_start_pos[1]) > self.SWIPE_AWAY_THRESHOLD:
            self.playing_dismiss_animation = True
            self.dragging_circle = False
            self.scroll_x_circle = 0.0
            self.circle_press_time = None
          self.drag_start_pos = None
          self.dragging_down = False

        if self.dragging_circle:
          if not self.is_dismissing and self.scroll_x_filtered < self.DRAG_THRESHOLD:
            self.confirmed_time = now
          self.dragging_circle = False

    self._prev_down = pointer_down and not released

    # Slider horizontal filtering
    if self.confirmed:
      self.scroll_x_filtered = _first_order(self.scroll_x_filtered, self.ACTIVATED_X, 0.05, step_dt)
      if self.scroll_x_filtered < (self.ACTIVATED_X + 1.0) and (now - self.confirmed_time) >= self.CONFIRM_DELAY:
        return "confirmed"
    elif self.dragging_circle:
      self.scroll_x_filtered = self.scroll_x_circle
    else:
      self.scroll_x_filtered = _first_order(self.scroll_x_filtered, 0.0, 0.05, step_dt)
      if abs(self.scroll_x_filtered) < 0.5:
        self.scroll_x_filtered = 0.0

    # Circle scale bounce
    target_scale = self.PRESSED_SCALE if self.circle_pressed(now) else 1.0
    self.circle_scale, self.circle_scale_vel = _bounce(
      self.circle_scale, self.circle_scale_vel, target_scale, 0.1, step_dt, bounce=2.0
    )

    # Dialog vertical position bounce
    target_y = 0.0
    if self.drag_start_pos is not None:
      raw_y = max(0.0, pointer_y - self.drag_start_pos[1])
      target_y = raw_y / 2.0 if raw_y < self.SWIPE_AWAY_THRESHOLD else raw_y
    if self.playing_dismiss_animation:
      target_y = self.SCREEN_H + self.DISMISS_PUSH_OFFSET
    self.y_pos, self.y_vel = _bounce(self.y_pos, self.y_vel, target_y, self.y_rc, step_dt, bounce=1.0)
    if target_y == 0.0 and abs(self.y_pos) < 1.0 and abs(self.y_vel) < 0.5:
      self.y_pos = 0.0
      self.y_vel = 0.0
    if self.playing_dismiss_animation and self.y_pos > self.SCREEN_H + self.DISMISS_PUSH_OFFSET - 10.0:
      self.close_immediately()
      return "dismissed"

    # Top white NavBar animation
    if self.dragging_down:
      self.nav_bar_target_alpha = 1.0
      self.nav_bar_fade_time = now
    elif (now - self.nav_bar_fade_time) > self.NAV_BAR_FADE_AFTER:
      self.nav_bar_target_alpha = 0.0
    self.nav_bar_alpha = _first_order(self.nav_bar_alpha, self.nav_bar_target_alpha, 0.1, step_dt)

    if self.drag_start_pos is not None or self.playing_dismiss_animation:
      self.nav_bar_y = self.NAV_BAR_MARGIN + self.y_pos
    elif (now - self.nav_bar_show_time) < 0.4:
      self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    else:
      self.nav_bar_y = _first_order(self.nav_bar_y, self.NAV_BAR_MARGIN, 0.1, step_dt)

    return None


class MiciOverlaySwipeState:
  """Pure-Python top NavBar + swipe-down-to-dismiss gesture matching openpilot mici NavWidget."""

  NAV_BAR_WIDTH = 205.0
  NAV_BAR_HEIGHT = 8.0
  NAV_BAR_Y = 5.0
  TOP_ZONE_H = 56.0
  DISMISS_DY = 72.0
  HORIZONTAL_CANCEL_DX = 60.0

  def __init__(self) -> None:
    self.opened_at = 0.0
    self.drag_start_x: float | None = None
    self.drag_start_y: float | None = None
    self.is_dragging = False
    self.drag_dy = 0.0

  def open(self, now: float) -> None:
    self.opened_at = now
    self.reset_drag()

  def reset_drag(self) -> None:
    self.drag_start_x = None
    self.drag_start_y = None
    self.is_dragging = False
    self.drag_dy = 0.0

  def update(self, lx: float, ly: float, pressed: bool, pointer_down: bool, now: float) -> bool:
    """Return True when the user completes a swipe-down dismiss gesture."""
    del now
    if pressed and ly <= self.TOP_ZONE_H:
      self.drag_start_x = lx
      self.drag_start_y = ly
      self.is_dragging = False
      self.drag_dy = 0.0
      return False

    if self.drag_start_x is None or self.drag_start_y is None:
      return False

    if pointer_down:
      dx = lx - self.drag_start_x
      dy = ly - self.drag_start_y
      if not self.is_dragging and abs(dx) > self.HORIZONTAL_CANCEL_DX and dy <= 24.0:
        self.reset_drag()
        return False
      if dy > 16.0:
        self.is_dragging = True
      self.drag_dy = max(0.0, dy)
      if self.is_dragging and dy >= (self.DISMISS_DY + 20.0):
        self.reset_drag()
        return True
      return False

    should_dismiss = self.is_dragging and self.drag_dy >= self.DISMISS_DY
    self.reset_drag()
    return should_dismiss

  def bar_alpha(self, now: float) -> float:
    if self.is_dragging:
      return 0.85
    if (now - self.opened_at) < 2.5:
      return 0.85
    return 0.28


class MiciGallerySwipeState:
  """Pure-Python horizontal swipe state for stepping through Capture Gallery images."""

  VIEWPORT_TOP_Y = 54.0
  LOCK_DX = 14.0
  VERTICAL_CANCEL_DY = 40.0
  SWIPE_STEP_DX = 64.0

  def __init__(self) -> None:
    self.drag_start_x: float | None = None
    self.drag_start_y: float | None = None
    self.is_dragging = False
    self.drag_dx = 0.0
    self.press_started_in_vp = False
    self.last_drag_consumed = False

  def reset(self) -> None:
    self.drag_start_x = None
    self.drag_start_y = None
    self.is_dragging = False
    self.drag_dx = 0.0
    self.press_started_in_vp = False

  def update(self, lx: float, ly: float, pressed: bool, pointer_down: bool, can_swipe: bool) -> int:
    """Return +1 (swipe left -> next), -1 (swipe right -> prev), or 0."""
    if pressed:
      self.last_drag_consumed = False
      if can_swipe and ly >= self.VIEWPORT_TOP_Y:
        self.drag_start_x = lx
        self.drag_start_y = ly
        self.is_dragging = False
        self.drag_dx = 0.0
        self.press_started_in_vp = True
      else:
        self.reset()
      return 0

    if not self.press_started_in_vp or self.drag_start_x is None or self.drag_start_y is None:
      return 0

    if pointer_down:
      dx = lx - self.drag_start_x
      dy = ly - self.drag_start_y
      if not self.is_dragging and abs(dy) > self.VERTICAL_CANCEL_DY and abs(dx) < 20.0:
        self.reset()
        return 0
      if not self.is_dragging and abs(dx) >= self.LOCK_DX and abs(dx) > abs(dy):
        self.is_dragging = True
      if self.is_dragging:
        self.drag_dx = dx
      return 0

    step = 0
    if self.is_dragging:
      self.last_drag_consumed = True
      if self.drag_dx <= -self.SWIPE_STEP_DX:
        step = 1
      elif self.drag_dx >= self.SWIPE_STEP_DX:
        step = -1
    self.reset()
    return step


class _TouchPoller:
  """Main-thread-only Raylib input poller with press/release latching across low-FPS idle waits.

  Raylib's global input state is NOT thread-safe, so all poll_input_events() and input
  getters execute strictly on the UI main thread.
  """

  def __init__(self) -> None:
    self._pos = rl.Vector2(0.0, 0.0)
    self._last_touch_pos = rl.Vector2(0.0, 0.0)
    self._down = False
    self._latched_pressed = False
    self._latched_released = False
    self._latched_press_pos = rl.Vector2(0.0, 0.0)
    self._latched_release_pos = rl.Vector2(0.0, 0.0)

  def _read_point(self) -> tuple[rl.Vector2, bool, bool, bool]:
    tp = rl.get_touch_position(0)
    px, py = float(tp.x), float(tp.y)
    if px == 0.0 and py == 0.0:
      mp = rl.get_mouse_position()
      px, py = float(mp.x), float(mp.y)
    pressed = bool(rl.is_mouse_button_pressed(0))
    released = bool(rl.is_mouse_button_released(0))
    down = bool(rl.is_mouse_button_down(0))
    return rl.Vector2(px, py), pressed, down, released

  def _sample_once(self) -> None:
    pos, pressed, down, released = self._read_point()
    has_pos = pos.x != 0.0 or pos.y != 0.0
    if (pressed or down) and has_pos:
      self._last_touch_pos = rl.Vector2(pos.x, pos.y)
    if pressed:
      self._latched_pressed = True
      press_src = pos if has_pos else self._last_touch_pos
      self._latched_press_pos = rl.Vector2(press_src.x, press_src.y)
    if released:
      self._latched_released = True
      rel_src = pos if has_pos else self._last_touch_pos
      self._latched_release_pos = rl.Vector2(rel_src.x, rel_src.y)
    self._pos = pos
    self._down = down

  def poll_wait(
    self,
    duration_sec: float,
    step_sec: float = 0.015,
    should_stop: Callable[[], bool] | None = None,
  ) -> None:
    """Sleep in short slices on the main thread while pumping Raylib input events safely."""
    deadline = time.monotonic() + max(0.0, float(duration_sec))
    slice_sec = max(0.005, float(step_sec))
    while True:
      try:
        rl.poll_input_events()
        self._sample_once()
      except Exception:
        pass
      if self._latched_pressed or self._latched_released or self._down:
        return
      if should_stop is not None and should_stop():
        return
      remain = deadline - time.monotonic()
      if remain <= 0.0:
        return
      time.sleep(min(slice_sec, remain))

  def consume(self) -> tuple[rl.Vector2, bool, bool, bool]:
    pressed = self._latched_pressed
    released = self._latched_released
    down = self._down
    if pressed and not down:
      pos = rl.Vector2(self._latched_press_pos.x, self._latched_press_pos.y)
    elif released and not down:
      pos = rl.Vector2(self._latched_release_pos.x, self._latched_release_pos.y)
    else:
      pos = rl.Vector2(self._pos.x, self._pos.y)
    self._latched_pressed = False
    self._latched_released = False
    return pos, pressed, down, released


class SentryUI:
  """Self-contained Raylib UI loop unified with openpilot mici design."""

  def __init__(
    self,
    state: SentryState,
    backlight: BacklightController,
    screen_timeout_sec: float,
    mock: bool,
    captures_dir: Path | None = None,
    shutdown_event: threading.Event | None = None,
    controller: SentryControllerProtocol | None = None,
  ):
    self.state = state
    self.backlight = backlight
    self.screen_timeout_sec = max(1.0, float(screen_timeout_sec))
    self.mock = mock
    self.captures_dir = captures_dir
    self.shutdown_event = shutdown_event
    self.controller: SentryControllerProtocol = controller if controller is not None else _NullController()

    self.width, self.height = _default_window_size(mock)
    self._scale = min(self.width / 536.0, self.height / 240.0)
    self.disable_requested = False
    self._exit_requested = False
    self._slider_textures: dict[str, rl.Texture] = {}
    self._ui_textures: dict[str, rl.Texture] = {}
    self._kb_textures: dict[str, rl.Texture] = {}
    self._overlay_swipe = MiciOverlaySwipeState()
    self._gallery_swipe = MiciGallerySwipeState()
    self._return_menu = ""

    # Screen instances own their state, layout, input handling, and rendering.
    self._main_screen = MainScreen()
    self._disable_confirm_screen = DisableConfirmScreen(MiciSliderDialogState())
    self._alerts_menu_screen = AlertsMenuScreen()
    self._settings_menu_screen = SettingsMenuScreen()
    self._web_setup_screen = WebSetupScreen()
    self._qr_overlay_screen = QrOverlayScreen()
    self._email_editor_screen = EmailEditorScreen()
    self._gallery_screen = GalleryScreen(self._gallery_swipe)
    self._delete_menu_screen = DeleteMenuScreen()
    self._delete_confirm_screen = DeleteConfirmScreen(MiciSliderDialogState())
    self._screen_stack: list[Screen] = [self._main_screen]

    self._last_activity = time.monotonic()
    self._last_mouse_pos: tuple[float, float] = (-1.0, -1.0)
    self._font_brand: rl.Font | None = None
    self._font_bold: rl.Font | None = None
    self._font_semibold: rl.Font | None = None
    self._font_regular: rl.Font | None = None
    self._owned_fonts: list[rl.Font] = []

  # --- Shared texture/media factories for screens ---
  @staticmethod
  def load_capture_texture(path: Path, max_w: int, max_h: int) -> rl.Texture | None:
    return _load_capture_texture(path, max_w, max_h)

  @staticmethod
  def make_qr_texture(url: str) -> rl.Texture | None:
    return _make_qr_texture(url)

  # --- Screen stack helpers ---
  @property
  def top_screen(self) -> Screen:
    return self._screen_stack[-1] if self._screen_stack else self._main_screen

  def has_screen(self, name: str) -> bool:
    return any(scr.name == name for scr in self._screen_stack)

  def push_screen(self, screen: Screen) -> None:
    self._screen_stack.append(screen)
    screen.on_enter(self)

  def pop_screen(self, name: str | None = None) -> Screen | None:
    if len(self._screen_stack) <= 1:
      return None
    if name is not None:
      for i in range(len(self._screen_stack) - 1, 0, -1):
        if self._screen_stack[i].name == name:
          removed = self._screen_stack.pop(i)
          removed.on_exit(self)
          return removed
      return None
    removed = self._screen_stack.pop()
    removed.on_exit(self)
    return removed

  def pop_to_root(self) -> None:
    while len(self._screen_stack) > 1:
      removed = self._screen_stack.pop()
      removed.on_exit(self)

  # Backwards-compatible read-only screen state properties backed by the Screen stack.
  @property
  def _alerts_menu_open(self) -> bool:
    return self.has_screen("alerts_menu")

  @property
  def _settings_menu_open(self) -> bool:
    return self.has_screen("settings_menu")

  @property
  def _gallery_open(self) -> bool:
    return self.has_screen("gallery")

  @property
  def _delete_menu_open(self) -> bool:
    return self.has_screen("delete_menu")

  @property
  def _confirming_delete(self) -> bool:
    return self.has_screen("delete_confirm")

  @property
  def _confirming_disable(self) -> bool:
    return self.has_screen("disable_confirm")

  @property
  def _qr_open(self) -> bool:
    return self.has_screen("qr_overlay")

  @property
  def _web_setup_open(self) -> bool:
    return self.has_screen("web_setup")

  @property
  def _email_open(self) -> bool:
    return self.has_screen("email_editor")

  @property
  def _delete_dialog(self) -> MiciSliderDialogState:
    return self._delete_confirm_screen.dialog

  @property
  def _delete_confirm_mode(self) -> str:
    return self._delete_confirm_screen.mode

  @property
  def _delete_stop_idx(self) -> int:
    return self._delete_menu_screen.stop_idx

  @_delete_stop_idx.setter
  def _delete_stop_idx(self, value: int) -> None:
    self._delete_menu_screen.stop_idx = int(value)

  @property
  def _video_player(self) -> Any:
    return self._gallery_screen.video_player

  @property
  def _capture_events(self) -> list[CaptureEvent]:
    return self._gallery_screen.events

  def _s(self, value: float) -> float:
    return value * self._scale

  def _text_size(self, font: rl.Font, text: str, size: float, spacing: float = 1.0) -> tuple[float, float]:
    vec = rl.measure_text_ex(font, text, float(size), float(spacing))
    return float(vec.x), float(vec.y)

  def _fit_text(self, font: rl.Font, text: str, size: float, max_width: float) -> str:
    tw, _ = self._text_size(font, text, size)
    if tw <= max_width:
      return text
    ellipsis = "..."
    lo, hi = 0, len(text)
    best = ellipsis
    while lo <= hi:
      mid = (lo + hi) // 2
      cand = text[:mid].rstrip() + ellipsis
      cw, _ = self._text_size(font, cand, size)
      if cw <= max_width:
        best = cand
        lo = mid + 1
      else:
        hi = mid - 1
    return best

  def _tail_text(self, font: rl.Font, text: str, size: float, max_width: float) -> str:
    tw, _ = self._text_size(font, text, size)
    if tw <= max_width:
      return text
    for i in range(1, len(text)):
      cand = "..." + text[i:]
      if self._text_size(font, cand, size)[0] <= max_width:
        return cand
    return text[-8:]

  def _draw_text(self, font: rl.Font, text: str, x: float, y: float, size: float, color: rl.Color) -> None:
    rl.draw_text_ex(font, text, rl.Vector2(float(x), float(y)), float(size), 1.0, color)

  def _draw_text_centered(self, font: rl.Font, text: str, rect: rl.Rectangle, size: float, color: rl.Color) -> None:
    tw, th = self._text_size(font, text, size)
    tx = rect.x + (rect.width - tw) / 2.0
    ty = rect.y + (rect.height - th) / 2.0
    self._draw_text(font, text, tx, ty, size, color)

  def _draw_multiline_centered(self, font: rl.Font, lines: list[str], rect: rl.Rectangle, size: float, color: rl.Color, line_gap: float = 1.25) -> None:
    step = size * line_gap
    total_h = step * len(lines)
    start_y = rect.y + (rect.height - total_h) / 2.0
    for idx, line in enumerate(lines):
      tw, _ = self._text_size(font, line, size)
      tx = rect.x + (rect.width - tw) / 2.0
      self._draw_text(font, line, tx, start_y + idx * step, size, color)

  @staticmethod
  def _is_pressed(rect: rl.Rectangle, mouse_pos: rl.Vector2 | None, mouse_down: bool) -> bool:
    return bool(mouse_down and mouse_pos is not None and rl.check_collision_point_rec(mouse_pos, rect))

  def _draw_nav_bar(self, alpha: float) -> None:
    s = self._s
    clamped = max(0.0, min(1.0, alpha))
    bar_w = s(MiciOverlaySwipeState.NAV_BAR_WIDTH)
    bar_h = s(MiciOverlaySwipeState.NAV_BAR_HEIGHT)
    bar_y = s(MiciOverlaySwipeState.NAV_BAR_Y + min(24.0, self._overlay_swipe.drag_dy * 0.35))
    bar_rect = rl.Rectangle((self.width - bar_w) / 2.0, bar_y, bar_w, bar_h)
    rl.draw_rectangle_rounded(bar_rect, 1.0, 6, rl.Color(255, 255, 255, int(255 * clamped)))

  def _draw_icon_fitted(
    self,
    key: str,
    cx: float,
    cy: float,
    max_w: float,
    max_h: float,
    tint: rl.Color | None = None,
  ) -> bool:
    tex = self._ui_textures.get(key)
    if tex is None or tex.width <= 0 or tex.height <= 0:
      return False
    fit = min(max_w / float(tex.width), max_h / float(tex.height))
    dw = float(tex.width) * fit
    dh = float(tex.height) * fit
    src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
    dst = rl.Rectangle(cx - dw / 2.0, cy - dh / 2.0, dw, dh)
    rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, tint if tint is not None else _COL_LABEL)
    return True

  def _draw_tex_scaled(self, tex: rl.Texture, rect: rl.Rectangle, scale: float, tint: rl.Color | None = None) -> None:
    sw = rect.width * scale
    sh = rect.height * scale
    dst = rl.Rectangle(rect.x + (rect.width - sw) / 2.0, rect.y + (rect.height - sh) / 2.0, sw, sh)
    src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
    rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, tint if tint is not None else rl.WHITE)

  def _draw_mici_rect_button(self, rect: rl.Rectangle, pressed: bool = False) -> None:
    key = "btn_rect_pressed" if pressed else "btn_rect"
    tex = self._ui_textures.get(key) or self._ui_textures.get("btn_rect")
    scale = 1.04 if pressed else 1.0
    if tex is not None and tex.width > 0 and tex.height > 0:
      self._draw_tex_scaled(tex, rect, scale)
      return
    sw = rect.width * scale
    sh = rect.height * scale
    dst = rl.Rectangle(rect.x + (rect.width - sw) / 2.0, rect.y + (rect.height - sh) / 2.0, sw, sh)
    rl.draw_rectangle_rounded(dst, 0.28, 10, _COL_CARD_PRESSED_FALLBACK if pressed else _COL_CARD_FALLBACK)
    rl.draw_rectangle_rounded_lines_ex(dst, 0.28, 10, 1.0, _COL_BORDER_FALLBACK)

  def _draw_mici_circle_button(
    self,
    rect: rl.Rectangle,
    pressed: bool = False,
    red: bool = False,
    tint: rl.Color | None = None,
  ) -> None:
    if red:
      key = "btn_circle_red_pressed" if pressed else "btn_circle_red"
      fallback_key = "btn_circle_red"
    else:
      key = "btn_circle_pressed" if pressed else "btn_circle"
      fallback_key = "btn_circle"
    tex = self._ui_textures.get(key) or self._ui_textures.get(fallback_key)
    scale = 1.05 if pressed else 1.0
    if tex is not None and tex.width > 0 and tex.height > 0:
      self._draw_tex_scaled(tex, rect, scale, tint=tint)
      return
    cx = int(rect.x + rect.width / 2.0)
    cy = int(rect.y + rect.height / 2.0)
    r = (min(rect.width, rect.height) / 2.0) * scale
    col = _COL_RED_FALLBACK if red else (_COL_CARD_PRESSED_FALLBACK if pressed else _COL_CARD_FALLBACK)
    rl.draw_circle(cx, cy, r, col)

  def _draw_mici_small_button(self, rect: rl.Rectangle, pressed: bool = False, forget: bool = False) -> None:
    if forget:
      key = "forget_btn_pressed" if pressed else "forget_btn"
      fallback_key = "forget_btn"
    else:
      key = "small_btn_pressed" if pressed else "small_btn"
      fallback_key = "small_btn"
    tex = self._ui_textures.get(key) or self._ui_textures.get(fallback_key)
    scale = 1.05 if pressed else 1.0
    if tex is not None and tex.width > 0 and tex.height > 0:
      self._draw_tex_scaled(tex, rect, scale)
      return
    sw = rect.width * scale
    sh = rect.height * scale
    dst = rl.Rectangle(rect.x + (rect.width - sw) / 2.0, rect.y + (rect.height - sh) / 2.0, sw, sh)
    rl.draw_rectangle_rounded(dst, 0.35, 8, _COL_CARD_PRESSED_FALLBACK if pressed else _COL_CARD_FALLBACK)
    rl.draw_rectangle_rounded_lines_ex(dst, 0.35, 8, 1.0, _COL_BORDER_FALLBACK)

  def _draw_amber_glow_dot(self, cx: float, cy: float) -> None:
    """Draw a soft-glowing amber status dot matching toggle_dot_on.png weight."""
    s = self._s
    rl.draw_circle(int(cx), int(cy), s(6.5), rl.Color(255, 159, 10, 65))
    rl.draw_circle(int(cx), int(cy), s(3.2), _COL_AMBER)

  # --- Navigation & thin delegators to Screen instances ---
  def _restore_return_menu(self) -> None:
    dest = self._return_menu
    self._return_menu = ""
    if dest == "alerts":
      self.pop_to_root()
      self.push_screen(self._alerts_menu_screen)
    elif dest == "settings":
      self.pop_to_root()
      self.push_screen(self._settings_menu_screen)

  def _open_alerts_menu(self) -> None:
    self.pop_to_root()
    self._return_menu = ""
    self.push_screen(self._alerts_menu_screen)

  def _close_alerts_menu(self) -> None:
    self.pop_screen("alerts_menu")
    self._return_menu = ""

  def _open_settings_menu(self) -> None:
    self.pop_to_root()
    self._return_menu = ""
    self.push_screen(self._settings_menu_screen)

  def _close_settings_menu(self) -> None:
    self.pop_screen("settings_menu")
    self._return_menu = ""

  def _open_qr_overlay(self, return_menu: str = "") -> None:
    self.pop_to_root()
    self._return_menu = return_menu
    self.push_screen(self._qr_overlay_screen)

  def _close_qr_overlay(self) -> None:
    self.pop_screen("qr_overlay")
    self._restore_return_menu()

  def _open_web_setup(self, return_menu: str = "") -> None:
    self.pop_to_root()
    if return_menu:
      self._return_menu = return_menu
    self.push_screen(self._web_setup_screen)

  def _close_web_setup(self) -> None:
    self.pop_screen("web_setup")
    self._restore_return_menu()

  def _open_gallery(self) -> None:
    self.pop_to_root()
    self.push_screen(self._gallery_screen)

  def _close_gallery(self) -> None:
    self._close_delete_menu()
    self.pop_screen("gallery")

  def _open_email_editor(self, return_menu: str = "") -> None:
    self.pop_to_root()
    self._return_menu = return_menu
    self.push_screen(self._email_editor_screen)

  def _close_email_editor(self) -> None:
    self.pop_screen("email_editor")
    self._restore_return_menu()

  def _open_delete_menu(self) -> None:
    if not self._gallery_screen.events:
      return
    self._gallery_screen.stop_video()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    if not self.has_screen("delete_menu"):
      self.push_screen(self._delete_menu_screen)
    else:
      self._delete_menu_screen.on_enter(self)

  def _close_delete_menu(self) -> None:
    self._close_confirm_delete()
    self.pop_screen("delete_menu")

  def _open_confirm_delete(self) -> None:
    if not self._gallery_screen.events:
      return
    self._gallery_screen.stop_video()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._delete_confirm_screen.configure_single()
    if not self.has_screen("delete_confirm"):
      self.push_screen(self._delete_confirm_screen)
    else:
      self._delete_confirm_screen.on_enter(self)

  def _open_bulk_confirm_delete(self, now: float | None = None) -> bool:
    stop, del_count, _keep_count, _total = self._delete_menu_preview(now=now)
    if del_count <= 0:
      return False
    self._gallery_screen.stop_video()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._delete_confirm_screen.configure_bulk(stop.key, del_count)
    if not self.has_screen("delete_confirm"):
      self.push_screen(self._delete_confirm_screen)
    else:
      self._delete_confirm_screen.on_enter(self)
    return True

  def _close_confirm_delete(self) -> None:
    self.pop_screen("delete_confirm")

  def _open_confirm_disable(self) -> None:
    if not self.has_screen("disable_confirm"):
      self.push_screen(self._disable_confirm_screen)
    else:
      self._disable_confirm_screen.on_enter(self)

  def _close_confirm_disable(self) -> None:
    self.pop_screen("disable_confirm")

  def _current_gallery_event_and_media(self) -> tuple[CaptureEvent | None, str, Path | None, Path | None]:
    return self._gallery_screen.current_event_and_media()

  def _toggle_gallery_camera(self) -> None:
    self._gallery_screen.toggle_camera()

  def _delete_current_capture(self) -> None:
    self._gallery_screen.delete_current(self)

  def _step_delete_stop(self, delta: int) -> None:
    self._delete_menu_screen.step_stop(delta)

  def _set_delete_stop_from_x(self, px_x: float) -> None:
    self._delete_menu_screen.set_stop_from_x(self, px_x)

  def _delete_menu_preview(self, now: float | None = None) -> tuple[DeleteRetentionStop, int, int, int]:
    return self._delete_menu_screen.preview(self._gallery_screen, now=now)

  def _execute_confirmed_delete(self, now: float | None = None) -> int:
    return self._delete_confirm_screen.execute(self, now=now)

  def _compute_main_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return MainScreen.compute_rects(self)

  def _compute_alerts_menu_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return AlertsMenuScreen.compute_rects(self)

  def _compute_settings_menu_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return SettingsMenuScreen.compute_rects(self)

  def _compute_gallery_rects(
    self,
    confirm_del: bool = False,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return GalleryScreen.compute_rects(self, confirm_del=confirm_del)

  def _compute_gallery_hit_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return GalleryScreen.compute_hit_rects(self)

  def _compute_gallery_cam_pill_rect(self) -> tuple[rl.Rectangle, rl.Rectangle]:
    return GalleryScreen.compute_cam_pill_rect(self)

  def _compute_qr_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return QrOverlayScreen.compute_rects(self)

  def _compute_web_setup_rects(self) -> tuple[rl.Rectangle, rl.Rectangle]:
    return WebSetupScreen.compute_rects(self)

  def _compute_email_rects(
    self,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    return EmailEditorScreen.compute_rects(self)

  def _compute_delete_menu_rects(self):
    return DeleteMenuScreen.compute_rects(self)

  def _any_key_pressed(self) -> bool:
    keys = (
      rl.KEY_A, rl.KEY_B, rl.KEY_T, rl.KEY_H, rl.KEY_F, rl.KEY_C, rl.KEY_Q, rl.KEY_E, rl.KEY_W, rl.KEY_V, rl.KEY_M, rl.KEY_S,
      rl.KEY_LEFT, rl.KEY_RIGHT, rl.KEY_ESCAPE, rl.KEY_SPACE, rl.KEY_ENTER, rl.KEY_BACKSPACE,
    )
    return any(rl.is_key_pressed(k) for k in keys)

  def _handle_sleep_wake(self, mouse_pos: rl.Vector2, clicked: bool, active_interaction: bool = False) -> bool:
    """Return True if screen is asleep or this frame consumed a wake gesture."""
    now = time.monotonic()
    cur_pos = (float(mouse_pos.x), float(mouse_pos.y))
    moved = self._last_mouse_pos != (-1.0, -1.0) and (
      abs(cur_pos[0] - self._last_mouse_pos[0]) > 2.0 or abs(cur_pos[1] - self._last_mouse_pos[1]) > 2.0
    )
    self._last_mouse_pos = cur_pos

    if self.backlight.is_asleep:
      if clicked or self._any_key_pressed():
        self.backlight.wake()
        self._last_activity = now
        return True
      return True

    if clicked or moved or active_interaction or self._any_key_pressed():
      self._last_activity = now

    if (now - self._last_activity) >= self.screen_timeout_sec:
      for scr in list(self._screen_stack):
        scr.on_sleep(self)
      self.backlight.sleep()
      return True

    return False

  @staticmethod
  def _shimmer_alpha(char_x: float, shimmer_left: float, shimmer_width: float, elapsed: float) -> float:
    """Right-to-left character shimmer matching openpilot UnifiedLabel._shimmer_alpha."""
    band_width = 0.3
    blur_radius = 0.12
    cycle_period = 2.5
    sweep_fraction = 0.9
    low_opacity = 0.65

    sigma = shimmer_width * blur_radius
    if sigma <= 0:
      return low_opacity
    t_raw = (elapsed % cycle_period) / cycle_period
    t_clamped = max(0.0, min(t_raw / sweep_fraction, 1.0))
    t = t_clamped * t_clamped * (3.0 - 2.0 * t_clamped)
    margin = shimmer_width * band_width
    center = shimmer_left + shimmer_width + margin - t * (shimmer_width + 2.0 * margin)
    d = char_x - center
    shimmer = math.exp(-0.5 * d * d / (sigma * sigma))
    return low_opacity + (1.0 - low_opacity) * shimmer

  def _render_slider_dialog(
    self,
    dlg: MiciSliderDialogState,
    lines: list[str],
    icon_tex: rl.Texture | None,
    red: bool = False,
    max_icon_px: float = 110.0,
  ) -> None:
    assert self._font_bold is not None
    s = self._s
    now = time.monotonic()
    y_off = s(dlg.y_pos)

    if dlg.y_pos != 0.0:
      overlay_alpha = int(200 * max(0.0, min(1.0, 1.0 - dlg.y_pos / dlg.SCREEN_H)))
      rl.draw_rectangle(0, 0, self.width, self.height, rl.Color(0, 0, 0, overlay_alpha))

    rl.draw_rectangle(0, int(y_off), self.width, int(self.height + s(20)), _COL_BG)

    bg_w = s(dlg.SLIDER_BG_W)
    bg_h = s(dlg.SLIDER_BG_H)
    circle_sz = s(dlg.CIRCLE_SIZE)
    bg_x = (self.width - bg_w) / 2.0
    bg_y = y_off + (self.height - bg_h) / 2.0

    bg_tex = self._slider_textures.get("bg")
    if bg_tex is not None and bg_tex.width > 0 and bg_tex.height > 0:
      rl.draw_texture_pro(
        bg_tex,
        rl.Rectangle(0, 0, float(bg_tex.width), float(bg_tex.height)),
        rl.Rectangle(bg_x, bg_y, bg_w, bg_h),
        rl.Vector2(0, 0),
        0.0,
        rl.WHITE,
      )
    else:
      bg_rect = rl.Rectangle(bg_x, bg_y, bg_w, bg_h)
      rl.draw_rectangle_rounded(bg_rect, 1.0, 24, rl.Color(26, 26, 26, 255))
      rl.draw_rectangle_rounded_lines_ex(bg_rect, 1.0, 24, max(1.0, s(2.0)), rl.Color(60, 60, 60, 255))

    label_alpha_base = 1.0 - dlg.slider_percentage
    if label_alpha_base > 0.005:
      font_sz = s(48)
      label_rect = rl.Rectangle(s(20), y_off, self.width - circle_sz - s(50), self.height)
      sizes = [self._text_size(self._font_bold, line, font_sz, spacing=0.0) for line in lines]
      line_heights = [sz[1] * 0.875 * 0.9 for sz in sizes]
      total_h = sum(line_heights[:-1]) + sizes[-1][1]
      max_w = max(sz[0] for sz in sizes)
      shimmer_left = label_rect.x + label_rect.width - max_w
      elapsed = max(0.0, now - dlg.shimmer_start_time)

      cur_y = label_rect.y + (label_rect.height - total_h) / 2.0
      for idx, (line, sz) in enumerate(zip(lines, sizes, strict=True)):
        cursor_x = label_rect.x + label_rect.width - sz[0]
        for ch in line:
          ch_w = self._text_size(self._font_bold, ch, font_sz, spacing=0.0)[0]
          alpha = int(255 * self._shimmer_alpha(cursor_x + ch_w / 2.0, shimmer_left, max_w, elapsed) * label_alpha_base)
          rl.draw_text_ex(
            self._font_bold,
            ch,
            rl.Vector2(cursor_x, cur_y),
            font_sz,
            0.0,
            rl.Color(255, 255, 255, max(0, min(255, alpha))),
          )
          cursor_x += ch_w
        if idx < len(lines) - 1:
          cur_y += line_heights[idx]

    btn_x = bg_x + bg_w - circle_sz + s(dlg.scroll_x_filtered)
    btn_y = y_off + (self.height - circle_sz) / 2.0
    scale = dlg.circle_scale
    scaled_btn_x = btn_x + (circle_sz * (1.0 - scale)) / 2.0
    scaled_btn_y = btn_y + (circle_sz * (1.0 - scale)) / 2.0
    scaled_sz = circle_sz * scale

    if red:
      circle_key = "btn_circle_red_pressed" if dlg.circle_pressed(now) else "btn_circle_red"
      circle_tex = self._ui_textures.get(circle_key) or self._ui_textures.get("btn_circle_red")
      fallback_col = _COL_RED_FALLBACK
    else:
      circle_key = "circle_pressed" if dlg.circle_pressed(now) else "circle"
      circle_tex = self._slider_textures.get(circle_key)
      fallback_col = rl.Color(42, 42, 42, 255)
    if circle_tex is not None and circle_tex.width > 0 and circle_tex.height > 0:
      rl.draw_texture_pro(
        circle_tex,
        rl.Rectangle(0, 0, float(circle_tex.width), float(circle_tex.height)),
        rl.Rectangle(scaled_btn_x, scaled_btn_y, scaled_sz, scaled_sz),
        rl.Vector2(0, 0),
        0.0,
        rl.WHITE,
      )
    else:
      rl.draw_circle(
        int(scaled_btn_x + scaled_sz / 2.0),
        int(scaled_btn_y + scaled_sz / 2.0),
        scaled_sz / 2.0,
        fallback_col,
      )

    if icon_tex is not None and icon_tex.width > 0 and icon_tex.height > 0:
      max_icon = s(max_icon_px)
      fit = min(max_icon / float(icon_tex.width), max_icon / float(icon_tex.height))
      iw = float(icon_tex.width) * fit
      ih = float(icon_tex.height) * fit
      ix = btn_x + (circle_sz - iw) / 2.0
      iy = scaled_btn_y + (scaled_sz - ih) / 2.0
      rl.draw_texture_pro(
        icon_tex,
        rl.Rectangle(0, 0, float(icon_tex.width), float(icon_tex.height)),
        rl.Rectangle(ix, iy, iw, ih),
        rl.Vector2(0, 0),
        0.0,
        rl.WHITE,
      )

    if dlg.nav_bar_alpha > 0.01:
      bar_w = s(dlg.NAV_BAR_WIDTH)
      bar_h = s(dlg.NAV_BAR_HEIGHT)
      bar_rect = rl.Rectangle((self.width - bar_w) / 2.0, s(dlg.nav_bar_y), bar_w, bar_h)
      rl.draw_rectangle_rounded(bar_rect, 1.0, 6, rl.Color(255, 255, 255, int(255 * 0.9 * dlg.nav_bar_alpha)))
      rl.draw_rectangle_rounded_lines_ex(
        bar_rect, 1.0, 6, max(1.0, s(2.0)), rl.Color(0, 0, 0, int(255 * 0.3 * dlg.nav_bar_alpha))
      )

  def _render_sleep_overlay(self) -> None:
    assert self._font_regular is not None
    rl.clear_background(_COL_BG)
    if self.mock:
      s = self._s
      self._draw_icon_fitted("sentry", self.width / 2.0, self.height / 2.0 - s(22), s(40), s(43), rl.Color(255, 255, 255, 64))
      tw, th = self._text_size(self._font_regular, "tap to wake", s(18))
      self._draw_text(
        self._font_regular,
        "tap to wake",
        (self.width - tw) / 2.0,
        self.height / 2.0 + s(16) - th / 2.0,
        s(18),
        rl.Color(102, 102, 102, 255),
      )

  def _render_stack(self, inp: FrameInput) -> None:
    if not self._screen_stack:
      self._main_screen.render(self, inp)
      return
    start_idx = len(self._screen_stack) - 1
    while start_idx > 0 and self._screen_stack[start_idx].renders_underlay:
      start_idx -= 1
    for scr in self._screen_stack[start_idx:]:
      scr.render(self, inp)

  def run(self) -> bool:
    """Run single-threaded Raylib UI loop driving the composable Screen stack."""
    title = "Sentry Mode [MOCK]" if self.mock else "Sentry Mode"
    rl.init_window(self.width, self.height, title)
    rl.set_target_fps(10 if self.mock else 0)
    self._font_brand, self._font_bold, self._font_semibold, self._font_regular, self._owned_fonts = _load_fonts()
    self._slider_textures = _load_mici_slider_textures()
    self._ui_textures = _load_mici_ui_textures()
    self._kb_textures = load_keyboard_textures()
    self._last_activity = time.monotonic()
    self._exit_requested = False

    touch_poller = _TouchPoller()
    prev_mouse_down = False
    try:
      while not rl.window_should_close() and not self._exit_requested:
        if self.shutdown_event is not None and self.shutdown_event.is_set():
          break
        touch_poller._sample_once()
        mouse_pos, clicked, mouse_down, polled_released = touch_poller.consume()
        released = polled_released or (prev_mouse_down and not mouse_down)
        prev_mouse_down = mouse_down
        lx = float(mouse_pos.x) / self._scale if self._scale > 0 else float(mouse_pos.x)
        ly = float(mouse_pos.y) / self._scale if self._scale > 0 else float(mouse_pos.y)
        now = time.monotonic()
        top = self.top_screen
        active_video = self._gallery_screen.video_player is not None
        sleeping_or_woke = self._handle_sleep_wake(
          mouse_pos,
          clicked,
          active_interaction=(top.is_interacting(self) or active_video),
        )

        if sleeping_or_woke:
          if self.mock:
            rl.set_target_fps(5)
            rl.begin_drawing()
            self._render_sleep_overlay()
            rl.end_drawing()
          else:
            touch_poller.poll_wait(
              0.08,
              step_sec=0.033,
              should_stop=(lambda: self.shutdown_event.is_set() if self.shutdown_event is not None else False),
            )
          continue

        needs_60fps = top.needs_60fps(self) or mouse_down
        if self.mock:
          rl.set_target_fps(60 if needs_60fps else (20 if active_video else 10))
        elif not needs_60fps and not active_video:
          touch_poller.poll_wait(
            0.06,
            step_sec=0.015,
            should_stop=(lambda: self.shutdown_event.is_set() if self.shutdown_event is not None else False),
          )
          w_pos, w_clicked, w_down, w_released = touch_poller.consume()
          if w_clicked or w_released or w_down:
            mouse_pos = w_pos
            clicked = clicked or w_clicked
            released = released or w_released
            mouse_down = w_down
            prev_mouse_down = mouse_down
            lx = float(mouse_pos.x) / self._scale if self._scale > 0 else float(mouse_pos.x)
            ly = float(mouse_pos.y) / self._scale if self._scale > 0 else float(mouse_pos.y)
            now = time.monotonic()

        inp = FrameInput(
          mouse_pos=mouse_pos,
          lx=lx,
          ly=ly,
          clicked=clicked,
          mouse_down=mouse_down,
          released=released,
          dt=rl.get_frame_time(),
          now=now,
        )
        self.top_screen.handle_input(self, inp)
        if self._exit_requested:
          break

        rl.begin_drawing()
        self._render_stack(inp)
        rl.end_drawing()
    finally:
      self._gallery_screen.stop_video()
      self._gallery_screen.unload_preview()
      self._qr_overlay_screen.unload_qr()
      self._web_setup_screen.unload_qr()
      for tex in self._slider_textures.values():
        try:
          rl.unload_texture(tex)
        except Exception:
          pass
      self._slider_textures.clear()
      for tex in self._ui_textures.values():
        try:
          rl.unload_texture(tex)
        except Exception:
          pass
      self._ui_textures.clear()
      unload_keyboard_textures(self._kb_textures)
      if self._web_setup_open:
        self.pop_screen("web_setup")
      self.backlight.wake()
      for font in self._owned_fonts:
        try:
          rl.unload_font(font)
        except Exception:
          pass
      self._owned_fonts.clear()
      if rl.is_window_ready():
        rl.close_window()

    return self.disable_requested
