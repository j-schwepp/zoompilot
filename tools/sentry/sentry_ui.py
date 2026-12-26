"""Minimal OLED-friendly Raylib touch UI unified with openpilot's native mici design language."""

from __future__ import annotations

import logging
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import raylib_nb as rl  # type: ignore[import-not-found]
from PIL import Image

from tools.sentry.capture import (
  DELETE_RETENTION_STOPS,
  CaptureEvent,
  DeleteRetentionStop,
  delete_capture_events,
  list_capture_events,
  select_events_to_delete,
)
from tools.sentry.mici_keyboard_ui import (
  MiciInputState,
  load_keyboard_textures,
  render_mici_input_dialog,
  unload_keyboard_textures,
)
from tools.sentry.power import BacklightController
from tools.sentry.video import VideoClipPlayer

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
  """Decode a JPEG via Pillow into a temporary PNG because raylib_nb lacks JPEG decoding."""
  tmp_png: str | None = None
  try:
    with Image.open(path) as im:
      rgb = im.convert("RGB")
      resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
      rgb.thumbnail((max(1, max_w), max(1, max_h)), resample)
      fd, tmp_png = tempfile.mkstemp(prefix="sentry_preview_", suffix=".png")
      os.close(fd)
      rgb.save(tmp_png, format="PNG")
    img = rl.load_image(tmp_png)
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
    log.warning("Failed to load capture preview %s: %s", path, exc)
    return None
  finally:
    if tmp_png:
      try:
        os.unlink(tmp_png)
      except OSError:
        pass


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
  """Reads AGNOS touchslot 0 via get_touch_position(0) with latching across low-FPS idle loops."""

  def __init__(self, use_thread: bool = True):
    self._use_thread = use_thread
    self._lock = threading.Lock()
    self._stop = threading.Event()
    self._sleeping = False
    self._thread: threading.Thread | None = None
    self._pos = rl.Vector2(0.0, 0.0)
    self._last_touch_pos = rl.Vector2(0.0, 0.0)
    self._down = False
    self._latched_pressed = False
    self._latched_released = False
    self._latched_press_pos = rl.Vector2(0.0, 0.0)
    self._latched_release_pos = rl.Vector2(0.0, 0.0)

  def start(self) -> None:
    if not self._use_thread:
      return
    if self._thread is None or not self._thread.is_alive():
      self._stop.clear()
      self._thread = threading.Thread(target=self._run, name="sentry-touch", daemon=True)
      self._thread.start()

  def stop(self) -> None:
    self._stop.set()
    if self._thread is not None and self._thread.is_alive():
      self._thread.join(timeout=1.0)
    self._thread = None

  def set_sleeping(self, sleeping: bool) -> None:
    self._sleeping = sleeping

  def _read_point(self) -> tuple[rl.Vector2, bool, bool, bool]:
    tp = rl.get_touch_position(0)
    px, py = float(tp.x), float(tp.y)
    if not self._use_thread and px == 0.0 and py == 0.0:
      mp = rl.get_mouse_position()
      px, py = float(mp.x), float(mp.y)
    pressed = bool(rl.is_mouse_button_pressed(0))
    released = bool(rl.is_mouse_button_released(0))
    down = bool(rl.is_mouse_button_down(0))
    return rl.Vector2(px, py), pressed, down, released

  def _sample_once(self) -> None:
    pos, pressed, down, released = self._read_point()
    with self._lock:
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

  def _run(self) -> None:
    while not self._stop.is_set():
      try:
        rl.poll_input_events()
        self._sample_once()
      except Exception:
        pass
      self._stop.wait(0.033 if self._sleeping else 0.016)

  def consume(self) -> tuple[rl.Vector2, bool, bool, bool]:
    if not self._use_thread:
      pos, pressed, down, released = self._read_point()
      return pos, pressed, down, released
    with self._lock:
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
    on_mock_bump: Callable[[], None] | None = None,
    on_mock_tilt: Callable[[], None] | None = None,
    on_mock_heartbeat: Callable[[], None] | None = None,
    on_mock_failed_heartbeat: Callable[[], None] | None = None,
    on_mock_toggle_voltage: Callable[[], None] | None = None,
    on_mock_toggle_motion: Callable[[], None] | None = None,
    on_mock_arm_now: Callable[[], None] | None = None,
    shutdown_event: threading.Event | None = None,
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
  ):
    self.state = state
    self.backlight = backlight
    self.screen_timeout_sec = max(1.0, float(screen_timeout_sec))
    self.mock = mock
    self.captures_dir = captures_dir
    self.on_mock_bump = on_mock_bump
    self.on_mock_tilt = on_mock_tilt
    self.on_mock_heartbeat = on_mock_heartbeat
    self.on_mock_failed_heartbeat = on_mock_failed_heartbeat
    self.on_mock_toggle_voltage = on_mock_toggle_voltage
    self.on_mock_toggle_motion = on_mock_toggle_motion
    self.on_mock_arm_now = on_mock_arm_now
    self.shutdown_event = shutdown_event
    self.get_email_state = get_email_state
    self.on_save_email = on_save_email
    self.on_test_email = on_test_email
    self.get_ntfy_state = get_ntfy_state
    self.on_ensure_ntfy_topic = on_ensure_ntfy_topic
    self.on_rotate_ntfy_topic = on_rotate_ntfy_topic
    self.on_toggle_ntfy = on_toggle_ntfy
    self.on_test_ntfy = on_test_ntfy
    self.on_start_web_setup = on_start_web_setup
    self.on_stop_web_setup = on_stop_web_setup
    self.get_alerts_summary = get_alerts_summary
    self.get_gmail_state = get_gmail_state
    self.on_save_gmail = on_save_gmail
    self.get_settings_state = get_settings_state
    self.on_update_settings = on_update_settings

    self.width, self.height = _default_window_size(mock)
    self._scale = min(self.width / 536.0, self.height / 240.0)
    self.disable_requested = False
    self._confirming_disable = False
    self._disable_dialog = MiciSliderDialogState()
    self._slider_textures: dict[str, rl.Texture] = {}
    self._ui_textures: dict[str, rl.Texture] = {}
    self._kb_textures: dict[str, rl.Texture] = {}
    self._overlay_swipe = MiciOverlaySwipeState()
    self._gallery_swipe = MiciGallerySwipeState()
    self._alerts_menu_open = False
    self._settings_menu_open = False
    self._return_menu = ""
    self._gallery_open = False
    self._email_open = False
    self._email_kb_open = False
    self._email_kb_field = "addr"
    self._email_has_password = False
    self._email_input = MiciInputState()
    self._settings_draft: dict[str, object] = {
      "motion_enabled": True,
      "patrol_interval_sec": 30,
      "voltage_enabled": True,
      "min_voltage_v": 12.8,
      "retention_days": 14,
    }
    self._qr_open = False
    self._web_setup_open = False
    self._web_setup_full_url = ""
    self._web_setup_display_url = ""
    self._web_setup_qr_url: str | None = None
    self._web_setup_qr_tex: rl.Texture | None = None
    self._qr_server = "https://ntfy.sh"
    self._qr_topic = ""
    self._qr_enabled = False
    self._qr_url: str | None = None
    self._qr_texture: rl.Texture | None = None
    self._email_draft = ""
    self._email_enabled_draft = False
    self._email_creds_ok = False
    self._capture_events: list[CaptureEvent] = []
    self._gallery_idx = 0
    self._gallery_cam_idx = 0
    self._confirming_delete = False
    self._delete_menu_open = False
    self._delete_stop_idx = 0
    self._delete_slider_dragging = False
    self._delete_confirm_mode = "single"
    self._delete_confirm_policy = "all"
    self._delete_confirm_lines: list[str] = ["slide to", "delete", "capture"]
    self._delete_dialog = MiciSliderDialogState()
    self._loaded_path: Path | None = None
    self._loaded_texture: rl.Texture | None = None
    self._video_player: VideoClipPlayer | None = None
    self._playing_video_path: Path | None = None
    self._last_activity = time.monotonic()
    self._last_mouse_pos: tuple[float, float] = (-1.0, -1.0)
    self._font_brand: rl.Font | None = None
    self._font_bold: rl.Font | None = None
    self._font_semibold: rl.Font | None = None
    self._font_regular: rl.Font | None = None
    self._owned_fonts: list[rl.Font] = []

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

  def _unload_preview(self) -> None:
    if self._loaded_texture is not None:
      try:
        rl.unload_texture(self._loaded_texture)
      except Exception:
        pass
      self._loaded_texture = None
    self._loaded_path = None

  def _unload_qr(self) -> None:
    if self._qr_texture is not None:
      try:
        rl.unload_texture(self._qr_texture)
      except Exception:
        pass
      self._qr_texture = None
    self._qr_url = None

  def _ensure_qr_loaded(self) -> rl.Texture | None:
    if not self._qr_topic:
      self._unload_qr()
      return None
    url = f"{self._qr_server.rstrip('/')}/{self._qr_topic}"
    if self._qr_url == url and self._qr_texture is not None:
      return self._qr_texture
    self._unload_qr()
    self._qr_texture = _make_qr_texture(url)
    self._qr_url = url
    return self._qr_texture

  def _restore_return_menu(self) -> None:
    dest = self._return_menu
    self._return_menu = ""
    if dest == "alerts":
      self._alerts_menu_open = True
      self._overlay_swipe.open(time.monotonic())
    elif dest == "settings":
      if self.get_settings_state is not None:
        self._settings_draft = dict(self.get_settings_state())
      self._settings_menu_open = True
      self._overlay_swipe.open(time.monotonic())

  def _open_alerts_menu(self) -> None:
    self._settings_menu_open = False
    self._alerts_menu_open = True
    self._return_menu = ""
    self._overlay_swipe.open(time.monotonic())

  def _close_alerts_menu(self) -> None:
    self._alerts_menu_open = False
    self._return_menu = ""

  def _open_settings_menu(self) -> None:
    self._alerts_menu_open = False
    if self.get_settings_state is not None:
      self._settings_draft = dict(self.get_settings_state())
    self._settings_menu_open = True
    self._return_menu = ""
    self._overlay_swipe.open(time.monotonic())

  def _close_settings_menu(self) -> None:
    self._settings_menu_open = False
    self._return_menu = ""

  def _open_qr_overlay(self, return_menu: str = "") -> None:
    self._alerts_menu_open = False
    self._settings_menu_open = False
    self._return_menu = return_menu
    if self.on_ensure_ntfy_topic is not None:
      self._qr_server, self._qr_topic, self._qr_enabled = self.on_ensure_ntfy_topic()
    elif self.get_ntfy_state is not None:
      self._qr_server, self._qr_topic, self._qr_enabled = self.get_ntfy_state()
    self._qr_open = True
    self._overlay_swipe.open(time.monotonic())

  def _close_qr_overlay(self) -> None:
    self._qr_open = False
    self._unload_qr()
    self._restore_return_menu()

  def _unload_web_setup_qr(self) -> None:
    if self._web_setup_qr_tex is not None:
      try:
        rl.unload_texture(self._web_setup_qr_tex)
      except Exception:
        pass
      self._web_setup_qr_tex = None
    self._web_setup_qr_url = None

  def _ensure_web_setup_qr(self) -> rl.Texture | None:
    if not self._web_setup_full_url:
      return None
    if self._web_setup_qr_url == self._web_setup_full_url and self._web_setup_qr_tex is not None:
      return self._web_setup_qr_tex
    self._unload_web_setup_qr()
    self._web_setup_qr_tex = _make_qr_texture(self._web_setup_full_url)
    self._web_setup_qr_url = self._web_setup_full_url
    return self._web_setup_qr_tex

  def _open_web_setup(self, return_menu: str = "") -> None:
    self._alerts_menu_open = False
    self._settings_menu_open = False
    self._email_open = False
    self._qr_open = False
    self._gallery_open = False
    if return_menu:
      self._return_menu = return_menu
    if self.on_start_web_setup is not None:
      self._web_setup_full_url, self._web_setup_display_url = self.on_start_web_setup()
    self._web_setup_open = True
    self._overlay_swipe.open(time.monotonic())

  def _close_web_setup(self) -> None:
    self._web_setup_open = False
    self._unload_web_setup_qr()
    if self.on_stop_web_setup is not None:
      self.on_stop_web_setup()
    self._restore_return_menu()

  def _refresh_gallery_files(self, preserve_event_id: str | None = None) -> None:
    if self.captures_dir is None:
      self._capture_events = []
    else:
      self._capture_events = list_capture_events(self.captures_dir)
    self.state.set_capture_count(len(self._capture_events))
    if not self._capture_events:
      self._gallery_idx = 0
      self._gallery_cam_idx = 0
      self._unload_preview()
      return
    if preserve_event_id is not None:
      idx = next((i for i, ev in enumerate(self._capture_events) if ev.event_id == preserve_event_id), None)
      self._gallery_idx = idx if idx is not None else min(self._gallery_idx, len(self._capture_events) - 1)
    else:
      self._gallery_idx = min(self._gallery_idx, len(self._capture_events) - 1)
    cur_ev = self._capture_events[self._gallery_idx]
    self._gallery_cam_idx = min(self._gallery_cam_idx, max(0, len(cur_ev.cameras) - 1))
    self._close_confirm_delete()

  def _current_gallery_event_and_media(self) -> tuple[CaptureEvent | None, str, Path | None, Path | None]:
    if not self._capture_events:
      return None, "", None, None
    ev = self._capture_events[self._gallery_idx]
    if not ev.cameras:
      return ev, "", None, None
    idx = max(0, min(self._gallery_cam_idx, len(ev.cameras) - 1))
    cam = ev.cameras[idx]
    return ev, cam, ev.photos.get(cam), ev.videos.get(cam)

  def _toggle_gallery_camera(self) -> None:
    ev = self._capture_events[self._gallery_idx] if self._capture_events else None
    if ev is None or len(ev.cameras) <= 1:
      return
    self._stop_video_playback()
    self._gallery_cam_idx = (self._gallery_cam_idx + 1) % len(ev.cameras)

  def _open_gallery(self) -> None:
    self._gallery_open = True
    self._gallery_idx = 0
    self._gallery_cam_idx = 0
    self._close_confirm_delete()
    self._refresh_gallery_files()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._overlay_swipe.open(time.monotonic())

  def _stop_video_playback(self) -> None:
    if self._video_player is not None:
      self._video_player.close()
      self._video_player = None
    self._playing_video_path = None

  def _close_gallery(self) -> None:
    self._stop_video_playback()
    self._gallery_open = False
    self._close_delete_menu()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._unload_preview()

  def _refresh_email_state(self) -> None:
    if self.get_gmail_state is not None:
      addr, enabled, creds_ok, has_pw = self.get_gmail_state()
      self._email_draft = addr
      self._email_enabled_draft = enabled
      self._email_creds_ok = creds_ok
      self._email_has_password = has_pw
    elif self.get_email_state is not None:
      addr, enabled, creds_ok = self.get_email_state()
      self._email_draft = addr
      self._email_enabled_draft = enabled
      self._email_creds_ok = creds_ok
      self._email_has_password = creds_ok

  def _open_email_editor(self, return_menu: str = "") -> None:
    self._alerts_menu_open = False
    self._settings_menu_open = False
    self._return_menu = return_menu
    self._refresh_email_state()
    self._email_open = True
    self._overlay_swipe.open(time.monotonic())
    while rl.get_char_pressed() > 0:
      pass

  def _close_email_editor(self) -> None:
    self._email_open = False
    self._email_kb_open = False
    self._email_input.close_immediately()
    self._restore_return_menu()

  def _save_email_editor(self) -> None:
    if self.on_save_gmail is not None:
      self.on_save_gmail(addr=self._email_draft.strip(), enabled=self._email_enabled_draft)
    elif self.on_save_email is not None:
      self.on_save_email(self._email_draft.strip(), self._email_enabled_draft)
    self._email_open = False
    self._email_kb_open = False
    self._email_input.close_immediately()
    self._restore_return_menu()

  def _commit_email_kb_input(self) -> None:
    raw = self._email_input.text.strip()
    if self._email_kb_field == "password":
      if raw and self.on_save_gmail is not None:
        self.on_save_gmail(app_password=raw)
      self._refresh_email_state()
    else:
      self._email_draft = raw
      if self.on_save_gmail is not None:
        self.on_save_gmail(addr=self._email_draft, enabled=self._email_enabled_draft)
      elif self.on_save_email is not None:
        self.on_save_email(self._email_draft, self._email_enabled_draft)
      self._refresh_email_state()

  def _step_gallery(self, delta: int) -> None:
    if len(self._capture_events) <= 1:
      return
    self._stop_video_playback()
    self._gallery_idx = (self._gallery_idx + delta) % len(self._capture_events)
    self._gallery_cam_idx = 0
    self._close_confirm_delete()

  def _open_delete_menu(self) -> None:
    if not self._capture_events:
      return
    self._stop_video_playback()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._delete_menu_open = True
    self._delete_stop_idx = 0
    self._delete_slider_dragging = False
    self._overlay_swipe.open(time.monotonic())

  def _close_delete_menu(self) -> None:
    self._delete_menu_open = False
    self._delete_slider_dragging = False
    self._close_confirm_delete()

  def _step_delete_stop(self, delta: int) -> None:
    self._delete_stop_idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self._delete_stop_idx + int(delta)))

  def _delete_menu_preview(self, now: float | None = None) -> tuple[DeleteRetentionStop, int, int, int]:
    idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self._delete_stop_idx))
    stop = DELETE_RETENTION_STOPS[idx]
    total = len(self._capture_events)
    del_count = len(select_events_to_delete(self._capture_events, stop.key, now=now))
    keep_count = max(0, total - del_count)
    return stop, del_count, keep_count, total

  def _compute_delete_menu_rects(
    self,
  ) -> tuple[
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
    rl.Rectangle, rl.Rectangle,
  ]:
    s = self._s
    back_r = rl.Rectangle(s(12), s(10), s(40), s(40))
    back_hit = rl.Rectangle(0, 0, s(66), s(60))
    this_r = rl.Rectangle(self.width - s(126), s(10), s(114), s(40))
    this_hit = rl.Rectangle(self.width - s(134), 0, s(134), s(60))
    minus_r = rl.Rectangle(s(16), s(120), s(42), s(42))
    minus_hit = rl.Rectangle(0, s(108), s(64), s(62))
    plus_r = rl.Rectangle(self.width - s(58), s(120), s(42), s(42))
    plus_hit = rl.Rectangle(self.width - s(64), s(108), s(64), s(62))
    track_r = rl.Rectangle(s(76), s(136), self.width - s(152), s(10))
    slider_hit = rl.Rectangle(s(64), s(108), self.width - s(128), s(62))
    action_r = rl.Rectangle(s(48), s(178), self.width - s(96), s(48))
    action_hit = rl.Rectangle(s(36), s(172), self.width - s(72), s(62))
    return back_r, back_hit, this_r, this_hit, minus_r, minus_hit, plus_r, plus_hit, track_r, slider_hit, action_r, action_hit

  def _set_delete_stop_from_x(self, px_x: float) -> None:
    _, _, _, _, _, _, _, _, track_r, _, _, _ = self._compute_delete_menu_rects()
    if track_r.width <= 0:
      return
    frac = max(0.0, min(1.0, (float(px_x) - float(track_r.x)) / float(track_r.width)))
    self._delete_stop_idx = int(round(frac * (len(DELETE_RETENTION_STOPS) - 1)))

  def _open_confirm_delete(self) -> None:
    if not self._capture_events:
      return
    self._stop_video_playback()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._delete_confirm_mode = "single"
    self._delete_confirm_policy = "all"
    self._delete_confirm_lines = ["slide to", "delete", "capture"]
    self._confirming_delete = True
    self._delete_dialog.open(time.monotonic())

  def _open_bulk_confirm_delete(self, now: float | None = None) -> bool:
    stop, del_count, _keep_count, _total = self._delete_menu_preview(now=now)
    if del_count <= 0:
      return False
    self._stop_video_playback()
    self._gallery_swipe.reset()
    self._gallery_swipe.last_drag_consumed = False
    self._delete_confirm_mode = "bulk"
    self._delete_confirm_policy = stop.key
    if stop.key == "all":
      self._delete_confirm_lines = ["slide to", "delete", f"all {del_count}"]
    else:
      noun = "event" if del_count == 1 else "events"
      self._delete_confirm_lines = ["slide to", "delete", f"{del_count} {noun}"]
    self._confirming_delete = True
    self._delete_dialog.open(time.monotonic())
    return True

  def _close_confirm_delete(self) -> None:
    self._confirming_delete = False
    self._delete_dialog.close_immediately()

  def _execute_confirmed_delete(self, now: float | None = None) -> int:
    if self._delete_confirm_mode == "bulk":
      self._stop_video_playback()
      self._unload_preview()
      deleted_events = 0
      if self.captures_dir is not None:
        deleted_events, _ = delete_capture_events(self.captures_dir, self._delete_confirm_policy, now=now)
      self._close_confirm_delete()
      self._delete_menu_open = False
      self._delete_slider_dragging = False
      self._refresh_gallery_files()
      noun = "event" if deleted_events == 1 else "events"
      self.state.set_toast(f"Deleted {deleted_events} {noun}")
      return deleted_events
    self._delete_current_capture()
    self._delete_menu_open = False
    self._delete_slider_dragging = False
    return 1

  def _delete_current_capture(self) -> None:
    if not self._capture_events:
      self._close_confirm_delete()
      return
    ev = self._capture_events[self._gallery_idx]
    self._stop_video_playback()
    self._unload_preview()
    for target in ev.all_files():
      try:
        target.unlink(missing_ok=True)
      except OSError as exc:
        log.warning("Failed to delete %s: %s", target, exc)
    self._close_confirm_delete()
    self._refresh_gallery_files()

  def _ensure_preview_loaded(self, vp_w: int, vp_h: int) -> rl.Texture | None:
    ev, _cam, photo_path, _video_path = self._current_gallery_event_and_media()
    if ev is None or photo_path is None:
      self._unload_preview()
      return None
    if not photo_path.is_file():
      self._refresh_gallery_files()
      ev, _cam, photo_path, _video_path = self._current_gallery_event_and_media()
      if ev is None or photo_path is None:
        return None
    if self._loaded_path == photo_path and self._loaded_texture is not None:
      return self._loaded_texture
    self._unload_preview()
    self._loaded_texture = _load_capture_texture(photo_path, vp_w, vp_h)
    self._loaded_path = photo_path
    return self._loaded_texture

  def _any_key_pressed(self) -> bool:
    keys = (
      rl.KEY_A, rl.KEY_B, rl.KEY_T, rl.KEY_H, rl.KEY_F, rl.KEY_C, rl.KEY_Q, rl.KEY_E, rl.KEY_W, rl.KEY_V, rl.KEY_M, rl.KEY_S,
      rl.KEY_LEFT, rl.KEY_RIGHT, rl.KEY_ESCAPE, rl.KEY_SPACE, rl.KEY_ENTER, rl.KEY_BACKSPACE,
    )
    return any(rl.is_key_pressed(k) for k in keys)

  def _open_confirm_disable(self) -> None:
    self._confirming_disable = True
    self._disable_dialog.open(time.monotonic())

  def _close_confirm_disable(self) -> None:
    self._confirming_disable = False
    self._disable_dialog.close_immediately()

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
      self._stop_video_playback()
      if self._confirming_disable:
        self._close_confirm_disable()
      if self._confirming_delete:
        self._close_confirm_delete()
      if self._email_kb_open:
        self._email_kb_open = False
        self._email_input.close_immediately()
      self.backlight.sleep()
      return True

    return False

  def _compute_main_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = self._s
    dock_y = s(144)
    dock_h = s(84)
    captures_rect = rl.Rectangle(s(14), dock_y, s(224), dock_h)
    alerts_rect = rl.Rectangle(s(250), dock_y, s(84), dock_h)
    settings_rect = rl.Rectangle(s(344), dock_y, s(84), dock_h)
    disable_rect = rl.Rectangle(s(438), dock_y, s(84), dock_h)
    return captures_rect, alerts_rect, settings_rect, disable_rect

  def _compute_alerts_menu_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = self._s
    back_rect = rl.Rectangle(self.width - s(48), s(10), s(38), s(38))
    ntfy_rect = rl.Rectangle(s(14), s(56), s(248), s(78))
    gmail_rect = rl.Rectangle(s(274), s(56), s(248), s(78))
    phone_rect = rl.Rectangle(s(14), s(146), self.width - s(28), s(78))
    return back_rect, ntfy_rect, gmail_rect, phone_rect

  def _compute_settings_menu_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = self._s
    back_rect = rl.Rectangle(self.width - s(48), s(10), s(38), s(38))
    retention_rect = rl.Rectangle(s(284), s(10), s(194), s(38))
    motion_rect = rl.Rectangle(s(14), s(54), s(248), s(78))
    patrol_rect = rl.Rectangle(s(274), s(54), s(248), s(78))
    voltage_rect = rl.Rectangle(s(14), s(142), s(248), s(78))
    phone_rect = rl.Rectangle(s(274), s(142), s(248), s(78))
    return back_rect, motion_rect, patrol_rect, voltage_rect, phone_rect, retention_rect

  def _compute_gallery_rects(
    self,
    confirm_del: bool = False,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    del confirm_del
    s = self._s
    back_rect = rl.Rectangle(s(8), s(7), s(44), s(44))
    del_rect = rl.Rectangle(self.width - s(8) - s(46), s(7), s(46), s(44))
    vp_y = s(54)
    vp_h = self.height - vp_y
    nav_sz = s(46)
    nav_y = vp_y + (vp_h - nav_sz) / 2.0
    prev_rect = rl.Rectangle(s(10), nav_y, nav_sz, nav_sz)
    next_rect = rl.Rectangle(self.width - s(10) - nav_sz, nav_y, nav_sz, nav_sz)
    vp_rect = rl.Rectangle(0, vp_y, self.width, vp_h)
    return back_rect, del_rect, prev_rect, next_rect, vp_rect

  def _compute_gallery_hit_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    """Return generous edge-to-edge touch hitboxes for gallery corner and nav buttons."""
    s = self._s
    back_hit = rl.Rectangle(0, 0, s(66), s(56))
    del_hit = rl.Rectangle(self.width - s(68), 0, s(68), s(56))
    prev_hit = rl.Rectangle(0, s(60), s(78), self.height - s(60))
    next_hit = rl.Rectangle(self.width - s(78), s(60), s(78), self.height - s(60))
    return back_hit, del_hit, prev_hit, next_hit

  def _compute_gallery_cam_pill_rect(self) -> tuple[rl.Rectangle, rl.Rectangle]:
    """Return (draw_rect, hit_rect) for the bottom-center primary/linked camera toggle pill."""
    s = self._s
    dw, dh = s(188), s(28)
    draw_rect = rl.Rectangle((self.width - dw) / 2.0, self.height - s(36), dw, dh)
    hw, hh = s(216), s(44)
    hit_rect = rl.Rectangle((self.width - hw) / 2.0, self.height - s(46), hw, hh)
    return draw_rect, hit_rect

  def _compute_qr_rects(self) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = self._s
    qr_rect = rl.Rectangle(s(14), s(24), s(196), s(196))
    rx = s(224)
    rw = self.width - rx - s(14)
    gap = s(8)
    row_y = s(104)
    row_h = s(52)
    tog_rect = rl.Rectangle(rx, row_y, s(96), row_h)
    test_rect = rl.Rectangle(tog_rect.x + tog_rect.width + gap, row_y, s(92), row_h)
    new_x = test_rect.x + test_rect.width + gap
    new_rect = rl.Rectangle(new_x, row_y, max(s(76), rx + rw - new_x), row_h)
    back_rect = rl.Rectangle(rx, s(168), rw, s(52))
    return qr_rect, tog_rect, test_rect, new_rect, back_rect

  def _compute_web_setup_rects(self) -> tuple[rl.Rectangle, rl.Rectangle]:
    s = self._s
    qr_rect = rl.Rectangle(s(14), s(24), s(196), s(196))
    rx = s(224)
    rw = self.width - rx - s(14)
    back_rect = rl.Rectangle(rx, s(168), rw, s(52))
    return qr_rect, back_rect

  def _compute_email_rects(
    self,
  ) -> tuple[rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle, rl.Rectangle]:
    s = self._s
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

  def _get_alerts_summary_safe(self) -> dict[str, bool]:
    if self.get_alerts_summary is not None:
      return self.get_alerts_summary()
    _, n_topic, n_enabled = self.get_ntfy_state() if self.get_ntfy_state else ("", "", False)
    e_addr, e_enabled, e_creds = self.get_email_state() if self.get_email_state else ("", False, False)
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

  def _render_main(
    self,
    snap: SentryStatusSnapshot,
    captures_rect: rl.Rectangle,
    alerts_rect: rl.Rectangle,
    settings_rect: rl.Rectangle,
    disable_rect: rl.Rectangle,
    mouse_pos: rl.Vector2 | None = None,
    mouse_down: bool = False,
  ) -> None:
    assert self._font_bold is not None and self._font_semibold is not None and self._font_regular is not None
    s = self._s

    rl.clear_background(_COL_BG)

    # Top-left mici hero: sentry icon + lowercase Inter-Bold display title
    if not self._draw_icon_fitted("sentry", s(32), s(33), s(32), s(34), _COL_LABEL):
      rl.draw_circle(int(s(32)), int(s(33)), s(8.0), _COL_RED)
    self._draw_text(self._font_bold, "sentry", s(56), s(10), s(42), _COL_LABEL)

    # Top-right mici status strip: cellular signal icon (+ mock tag) and supply voltage
    if "Connected" in snap.network_status and not self.mock:
      cell_key = "cell_full"
    elif self.mock or "Standby" in snap.network_status:
      cell_key = "cell_medium"
    else:
      cell_key = "cell_none"
    if not self._draw_icon_fitted(cell_key, s(505), s(31), s(34), s(23), _COL_LABEL):
      pill_text, _ = _short_network_label(snap.network_status, self.mock)
      self._draw_text(self._font_semibold, pill_text.lower(), s(486), s(22), s(14), _COL_SUBTEXT)
    if self.mock:
      mw, _ = self._text_size(self._font_semibold, "mock", s(11), spacing=0.5)
      rl.draw_text_ex(self._font_semibold, "mock", rl.Vector2(s(505) - mw / 2.0, s(45)), s(11), 0.5, _COL_MUTED)

    if snap.voltage_v is not None:
      right_edge = s(478)
      if snap.voltage_low and snap.shutdown_remaining_sec is not None:
        v_text = f"{snap.voltage_v:.1f}V ({int(round(snap.shutdown_remaining_sec))}s)"
        is_crit = snap.shutdown_remaining_sec <= 30
        v_color = _COL_RED if is_crit else _COL_AMBER
        warn_key = "warn_red" if is_crit else "warn_orange"
        vw, vh = self._text_size(self._font_semibold, v_text, s(17))
        vx = right_edge - vw
        self._draw_text(self._font_semibold, v_text, vx, s(31) - vh / 2.0, s(17), v_color)
        self._draw_icon_fitted(warn_key, vx - s(15), s(31), s(20), s(20), rl.WHITE)
      elif snap.voltage_low:
        v_text = f"{snap.voltage_v:.1f}V"
        vw, vh = self._text_size(self._font_semibold, v_text, s(17))
        vx = right_edge - vw
        self._draw_text(self._font_semibold, v_text, vx, s(31) - vh / 2.0, s(17), _COL_AMBER)
        self._draw_icon_fitted("warn_orange", vx - s(15), s(31), s(20), s(20), rl.WHITE)
      else:
        v_text = f"{snap.voltage_v:.1f}V"
        vw, vh = self._text_size(self._font_semibold, v_text, s(18))
        self._draw_text(self._font_semibold, v_text, right_edge - vw, s(31) - vh / 2.0, s(18), _COL_SUBTEXT)

    # Middle openpilot-style status text directly on pure black canvas
    inner_x = s(18)
    inner_w = self.width - s(36)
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
    line1 = self._fit_text(self._font_semibold, line1, s(26), inner_w)
    self._draw_text(self._font_semibold, line1, inner_x, s(62), s(26), line1_col)

    line2 = f"alerts {snap.alert_count}   |   captures {snap.capture_count}"
    line2 = self._fit_text(self._font_regular, line2, s(19), inner_w)
    self._draw_text(self._font_regular, line2, inner_x, s(94), s(19), _COL_SUBTEXT)

    if snap.toast:
      t_low = snap.toast.lower()
      toast_color = _COL_EMERALD if (" ok" in t_low or "sent" in t_low or "enabled" in t_low or "saved" in t_low) else _COL_AMBER
      toast_text = self._fit_text(self._font_semibold, snap.toast, s(15), inner_w)
      self._draw_text(self._font_semibold, toast_text, inner_x, s(120), s(15), toast_color)

    # Bottom action dock: Captures card + Alerts + Settings + Exit (icon-only mici circles)
    cap_pressed = self._is_pressed(captures_rect, mouse_pos, mouse_down)
    self._draw_mici_rect_button(captures_rect, pressed=cap_pressed)
    self._draw_text(self._font_regular, f"{snap.capture_count} saved", captures_rect.x + s(18), captures_rect.y + s(14), s(15), _COL_SUBTEXT)
    self._draw_icon_fitted("cameras", captures_rect.x + captures_rect.width - s(30), captures_rect.y + s(26), s(28), s(28), _COL_LABEL)
    self._draw_text(self._font_bold, "captures", captures_rect.x + s(18), captures_rect.y + s(46), s(24), _COL_LABEL)

    summary = self._get_alerts_summary_safe()
    self._draw_mici_circle_button(alerts_rect, pressed=self._is_pressed(alerts_rect, mouse_pos, mouse_down))
    a_cx = alerts_rect.x + alerts_rect.width / 2.0
    if summary.get("any_ready"):
      self._draw_icon_fitted("toggle_dot_on", a_cx, alerts_rect.y + s(13), s(24), s(24), rl.WHITE)
    elif summary.get("any_needs_setup"):
      self._draw_amber_glow_dot(a_cx, alerts_rect.y + s(13))
    else:
      self._draw_icon_fitted("toggle_dot_off", a_cx, alerts_rect.y + s(13), s(24), s(24), rl.WHITE)
    self._draw_icon_fitted("alerts_bell", a_cx, alerts_rect.y + alerts_rect.height / 2.0 + s(5), s(30), s(32), _COL_LABEL)

    self._draw_mici_circle_button(settings_rect, pressed=self._is_pressed(settings_rect, mouse_pos, mouse_down))
    s_cx = settings_rect.x + settings_rect.width / 2.0
    self._draw_icon_fitted("settings", s_cx, settings_rect.y + settings_rect.height / 2.0, s(34), s(34), _COL_LABEL)

    self._draw_mici_circle_button(disable_rect, pressed=self._is_pressed(disable_rect, mouse_pos, mouse_down), red=True)
    d_cx = disable_rect.x + disable_rect.width / 2.0
    self._draw_icon_fitted("power", d_cx, disable_rect.y + disable_rect.height / 2.0, s(36), s(38), _COL_LABEL)

  def _render_alerts_menu(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_regular is not None
    s = self._s
    back_r, ntfy_r, gmail_r, phone_r = self._compute_alerts_menu_rects()
    summary = self._get_alerts_summary_safe()

    rl.clear_background(_COL_BG)
    self._draw_icon_fitted("alerts_bell", s(27), s(29), s(22), s(24), _COL_LABEL)
    self._draw_text(self._font_bold, "alerts", s(46), s(16), s(25), _COL_LABEL)

    self._draw_mici_small_button(back_r, pressed=self._is_pressed(back_r, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(16), s(16), _COL_LABEL)

    # ntfy push card
    self._draw_mici_rect_button(ntfy_r, pressed=self._is_pressed(ntfy_r, mouse_pos, mouse_down))
    n_on = bool(summary.get("ntfy_enabled"))
    n_status = "ready" if summary.get("ntfy_ready") else ("setup needed" if n_on else "off")
    n_col = _COL_EMERALD if summary.get("ntfy_ready") else (_COL_AMBER if n_on else _COL_SUBTEXT)
    self._draw_text(self._font_regular, n_status, ntfy_r.x + s(18), ntfy_r.y + s(13), s(15), n_col)
    self._draw_icon_fitted("toggle_pill_on" if n_on else "toggle_pill_off", ntfy_r.x + ntfy_r.width - s(32), ntfy_r.y + s(24), s(36), s(28), rl.WHITE)
    self._draw_text(self._font_bold, "ntfy push", ntfy_r.x + s(18), ntfy_r.y + s(40), s(23), _COL_LABEL)

    # Gmail alerts card
    self._draw_mici_rect_button(gmail_r, pressed=self._is_pressed(gmail_r, mouse_pos, mouse_down))
    e_on = bool(summary.get("email_enabled"))
    e_status = "ready" if summary.get("email_ready") else ("setup needed" if e_on else "off")
    e_col = _COL_EMERALD if summary.get("email_ready") else (_COL_AMBER if e_on else _COL_SUBTEXT)
    self._draw_text(self._font_regular, e_status, gmail_r.x + s(18), gmail_r.y + s(13), s(15), e_col)
    self._draw_icon_fitted("toggle_pill_on" if e_on else "toggle_pill_off", gmail_r.x + gmail_r.width - s(32), gmail_r.y + s(24), s(36), s(28), rl.WHITE)
    self._draw_text(self._font_bold, "gmail alerts", gmail_r.x + s(18), gmail_r.y + s(40), s(23), _COL_LABEL)

    # Phone setup card (Discord, Resend & other email)
    self._draw_mici_rect_button(phone_r, pressed=self._is_pressed(phone_r, mouse_pos, mouse_down))
    d_sub = "discord on  |  other email & advanced alerts" if summary.get("discord_ready") else "discord, resend & other email"
    self._draw_text(self._font_regular, d_sub, phone_r.x + s(18), phone_r.y + s(13), s(15), _COL_SUBTEXT)
    self._draw_icon_fitted("phone", phone_r.x + phone_r.width - s(34), phone_r.y + s(26), s(28), s(22), _COL_LABEL)
    self._draw_text(self._font_bold, "phone setup", phone_r.x + s(18), phone_r.y + s(40), s(23), _COL_LABEL)

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_settings_menu(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_regular is not None
    s = self._s
    back_r, motion_r, patrol_r, voltage_r, phone_r, retention_r = self._compute_settings_menu_rects()
    st = self._settings_draft
    m_on = bool(st.get("motion_enabled", True))
    patrol_sec = int(float(st.get("patrol_interval_sec", 30)))
    v_on = bool(st.get("voltage_enabled", True))
    min_v = float(st.get("min_voltage_v", 12.8))
    ret_days = int(float(st.get("retention_days", 14)))

    rl.clear_background(_COL_BG)
    self._draw_icon_fitted("settings", s(27), s(29), s(24), s(24), _COL_LABEL)
    self._draw_text(self._font_bold, "settings", s(46), s(16), s(25), _COL_LABEL)

    self._draw_mici_rect_button(retention_r, pressed=self._is_pressed(retention_r, mouse_pos, mouse_down))
    ret_txt = "auto-del: off" if ret_days == 0 else f"auto-del: {ret_days}d"
    ret_col = _COL_SUBTEXT if ret_days == 0 else _COL_EMERALD
    self._draw_text_centered(self._font_semibold, ret_txt, retention_r, s(15), ret_col)

    self._draw_mici_small_button(back_r, pressed=self._is_pressed(back_r, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(16), s(16), _COL_LABEL)

    # Camera Motion toggle card
    self._draw_mici_rect_button(motion_r, pressed=self._is_pressed(motion_r, mouse_pos, mouse_down))
    m_sub = f"on  |  {patrol_sec}s patrol" if m_on else "off  |  imu only"
    self._draw_text(self._font_regular, m_sub, motion_r.x + s(18), motion_r.y + s(13), s(15), _COL_EMERALD if m_on else _COL_SUBTEXT)
    self._draw_icon_fitted("toggle_pill_on" if m_on else "toggle_pill_off", motion_r.x + motion_r.width - s(32), motion_r.y + s(24), s(36), s(28), rl.WHITE)
    self._draw_text(self._font_bold, "camera motion", motion_r.x + s(18), motion_r.y + s(40), s(22), _COL_LABEL)

    # Patrol interval card
    self._draw_mici_rect_button(patrol_r, pressed=self._is_pressed(patrol_r, mouse_pos, mouse_down))
    p_sub = f"every {patrol_sec}s" if m_on else "paused"
    self._draw_text(self._font_regular, p_sub, patrol_r.x + s(18), patrol_r.y + s(13), s(15), _COL_SUBTEXT)
    self._draw_icon_fitted("cameras", patrol_r.x + patrol_r.width - s(30), patrol_r.y + s(25), s(26), s(26), _COL_LABEL)
    self._draw_text(self._font_bold, f"patrol  {patrol_sec}s", patrol_r.x + s(18), patrol_r.y + s(40), s(22), _COL_LABEL)

    # Voltage Guard card
    self._draw_mici_rect_button(voltage_r, pressed=self._is_pressed(voltage_r, mouse_pos, mouse_down))
    v_sub = f"cutoff {min_v:.1f}V" if v_on else "disabled"
    self._draw_text(self._font_regular, v_sub, voltage_r.x + s(18), voltage_r.y + s(13), s(15), _COL_EMERALD if v_on else _COL_SUBTEXT)
    self._draw_icon_fitted("toggle_pill_on" if v_on else "toggle_pill_off", voltage_r.x + voltage_r.width - s(32), voltage_r.y + s(24), s(36), s(28), rl.WHITE)
    self._draw_text(self._font_bold, "voltage guard", voltage_r.x + s(18), voltage_r.y + s(40), s(22), _COL_LABEL)

    # Phone setup card (advanced settings & IMU)
    self._draw_mici_rect_button(phone_r, pressed=self._is_pressed(phone_r, mouse_pos, mouse_down))
    self._draw_text(self._font_regular, "advanced & imu", phone_r.x + s(18), phone_r.y + s(13), s(15), _COL_SUBTEXT)
    self._draw_icon_fitted("phone", phone_r.x + phone_r.width - s(30), phone_r.y + s(25), s(26), s(20), _COL_LABEL)
    self._draw_text(self._font_bold, "phone setup", phone_r.x + s(18), phone_r.y + s(40), s(22), _COL_LABEL)

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_qr_overlay(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_regular is not None
    s = self._s
    qr_rect, tog_rect, test_rect, new_rect, back_rect = self._compute_qr_rects()

    rl.clear_background(_COL_BG)

    rl.draw_rectangle_rounded(qr_rect, 0.08, 8, rl.WHITE)
    tex = self._ensure_qr_loaded()
    if tex is not None and tex.width > 0 and tex.height > 0:
      pad = s(6)
      dst = rl.Rectangle(qr_rect.x + pad, qr_rect.y + pad, qr_rect.width - 2 * pad, qr_rect.height - 2 * pad)
      src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
      rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
    else:
      self._draw_text_centered(self._font_bold, "qr error", qr_rect, s(20), _COL_RED)

    rx = s(224)
    rw = self.width - rx - s(14)
    self._draw_icon_fitted("alerts_bell", rx + s(11), s(35), s(20), s(22), _COL_LABEL)
    self._draw_text(self._font_bold, "ntfy alerts", rx + s(28), s(22), s(25), _COL_LABEL)
    self._draw_text(self._font_regular, "scan with phone or ntfy app", rx, s(55), s(15), _COL_SUBTEXT)
    short_url = self._fit_text(self._font_regular, _short_topic_hint(self._qr_server, self._qr_topic), s(13), rw)
    self._draw_text(self._font_regular, short_url, rx, s(77), s(13), _COL_MUTED)

    self._draw_mici_rect_button(tog_rect, pressed=self._is_pressed(tog_rect, mouse_pos, mouse_down))
    pill_key = "toggle_pill_on" if self._qr_enabled else "toggle_pill_off"
    self._draw_icon_fitted(pill_key, tog_rect.x + s(28), tog_rect.y + tog_rect.height / 2.0, s(34), s(27), rl.WHITE)
    tog_txt = "on" if self._qr_enabled else "off"
    _, t_th = self._text_size(self._font_bold, tog_txt, s(15))
    self._draw_text(self._font_bold, tog_txt, tog_rect.x + s(52), tog_rect.y + (tog_rect.height - t_th) / 2.0, s(15), _COL_LABEL)

    self._draw_mici_rect_button(test_rect, pressed=self._is_pressed(test_rect, mouse_pos, mouse_down))
    self._draw_text_centered(self._font_bold, "test", test_rect, s(16), _COL_LABEL)

    self._draw_mici_rect_button(new_rect, pressed=self._is_pressed(new_rect, mouse_pos, mouse_down))
    self._draw_icon_fitted("reboot", new_rect.x + s(24), new_rect.y + new_rect.height / 2.0, s(16), s(17), _COL_LABEL)
    _, n_th = self._text_size(self._font_bold, "new", s(15))
    self._draw_text(self._font_bold, "new", new_rect.x + s(40), new_rect.y + (new_rect.height - n_th) / 2.0, s(15), _COL_LABEL)

    self._draw_mici_rect_button(back_rect, pressed=self._is_pressed(back_rect, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0 - s(28), back_rect.y + back_rect.height / 2.0, s(16), s(16), _COL_LABEL)
    _, d_th = self._text_size(self._font_bold, "done", s(18))
    self._draw_text(self._font_bold, "done", back_rect.x + back_rect.width / 2.0 - s(10), back_rect.y + (back_rect.height - d_th) / 2.0, s(18), _COL_LABEL)

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_web_setup_overlay(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_semibold is not None and self._font_regular is not None
    s = self._s
    qr_rect, back_rect = self._compute_web_setup_rects()
    rx = s(224)
    rw = self.width - rx - s(14)

    rl.clear_background(_COL_BG)
    rl.draw_rectangle_rounded(qr_rect, 0.08, 8, rl.WHITE)
    tex = self._ensure_web_setup_qr()
    if tex is not None and tex.width > 0 and tex.height > 0:
      pad = s(6)
      dst = rl.Rectangle(qr_rect.x + pad, qr_rect.y + pad, qr_rect.width - 2 * pad, qr_rect.height - 2 * pad)
      src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
      rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
    else:
      self._draw_text_centered(self._font_bold, "qr error", qr_rect, s(20), _COL_RED)

    self._draw_icon_fitted("phone", rx + s(13), s(35), s(24), s(18), _COL_LABEL)
    self._draw_text(self._font_bold, "phone setup", rx + s(32), s(22), s(25), _COL_LABEL)
    self._draw_text(self._font_regular, "scan to configure email,", rx, s(55), s(15), _COL_SUBTEXT)
    self._draw_text(self._font_regular, "discord, or ntfy", rx, s(74), s(15), _COL_SUBTEXT)

    disp_url = self._fit_text(self._font_semibold, self._web_setup_display_url or "starting...", s(15), rw)
    self._draw_text(self._font_semibold, disp_url, rx, s(100), s(15), _COL_LABEL)

    snap = self.state.snapshot()
    status_line = snap.toast if snap.toast else "setup server active"
    status_line = self._fit_text(self._font_regular, status_line, s(14), rw - s(22))
    self._draw_icon_fitted("toggle_dot_on", rx + s(8), s(138), s(16), s(16), rl.WHITE)
    self._draw_text(self._font_regular, status_line, rx + s(22), s(130), s(14), _COL_EMERALD)

    self._draw_mici_rect_button(back_rect, pressed=self._is_pressed(back_rect, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0 - s(28), back_rect.y + back_rect.height / 2.0, s(16), s(16), _COL_LABEL)
    _, d_th = self._text_size(self._font_bold, "done", s(18))
    self._draw_text(self._font_bold, "done", back_rect.x + back_rect.width / 2.0 - s(10), back_rect.y + (back_rect.height - d_th) / 2.0, s(18), _COL_LABEL)

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_email_editor(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_semibold is not None and self._font_regular is not None
    s = self._s
    addr_r, pw_r, toggle_r, test_r, web_r, back_r = self._compute_email_rects()

    rl.clear_background(_COL_BG)

    self._draw_text(self._font_bold, "gmail alerts", s(16), s(14), s(24), _COL_LABEL)
    if self._email_creds_ok:
      status_txt = "ready"
      sw, sh = self._text_size(self._font_semibold, status_txt, s(15))
      sx = self.width - s(16) - sw
      self._draw_text(self._font_semibold, status_txt, sx, s(27) - sh / 2.0, s(15), _COL_EMERALD)
      self._draw_icon_fitted("toggle_dot_on", sx - s(14), s(27), s(18), s(18), rl.WHITE)
    else:
      status_txt = "setup needed"
      sw, sh = self._text_size(self._font_semibold, status_txt, s(15))
      sx = self.width - s(16) - sw
      self._draw_text(self._font_semibold, status_txt, sx, s(27) - sh / 2.0, s(15), _COL_AMBER)
      self._draw_amber_glow_dot(sx - s(12), s(27))

    # Tappable Gmail address card
    self._draw_mici_rect_button(addr_r, pressed=self._is_pressed(addr_r, mouse_pos, mouse_down))
    self._draw_text(self._font_regular, "gmail address", addr_r.x + s(16), addr_r.y + s(12), s(14), _COL_SUBTEXT)
    ew, _ = self._text_size(self._font_semibold, "edit", s(13))
    self._draw_text(self._font_semibold, "edit", addr_r.x + addr_r.width - s(16) - ew, addr_r.y + s(13), s(13), _COL_SUBTEXT)
    val_max_w = addr_r.width - s(32)
    if self._email_draft.strip():
      shown = self._fit_text(self._font_bold, self._email_draft.strip(), s(19), val_max_w)
      val_col = _COL_LABEL
    else:
      shown = "tap to enter"
      val_col = _COL_MUTED
    self._draw_text(self._font_bold, shown, addr_r.x + s(16), addr_r.y + s(39), s(19), val_col)

    # Tappable Gmail App Password card (write-only: never shows plaintext secret)
    self._draw_mici_rect_button(pw_r, pressed=self._is_pressed(pw_r, mouse_pos, mouse_down))
    self._draw_text(self._font_regular, "app password", pw_r.x + s(16), pw_r.y + s(12), s(14), _COL_SUBTEXT)
    self._draw_icon_fitted("lock", pw_r.x + pw_r.width - s(24), pw_r.y + s(22), s(16), s(20), _COL_LABEL)
    if self._email_has_password:
      pw_txt, pw_col = "saved", _COL_EMERALD
    else:
      pw_txt, pw_col = "tap to enter", _COL_AMBER
    self._draw_text(self._font_bold, pw_txt, pw_r.x + s(16), pw_r.y + s(39), s(19), pw_col)

    # Bottom action row using authentic mici textures
    self._draw_mici_rect_button(toggle_r, pressed=self._is_pressed(toggle_r, mouse_pos, mouse_down))
    self._draw_icon_fitted(
      "toggle_pill_on" if self._email_enabled_draft else "toggle_pill_off",
      toggle_r.x + toggle_r.width - s(30),
      toggle_r.y + s(24),
      s(38),
      s(30),
      rl.WHITE,
    )
    self._draw_text(self._font_bold, "enabled" if self._email_enabled_draft else "off", toggle_r.x + s(16), toggle_r.y + s(50), s(19), _COL_LABEL)

    self._draw_mici_rect_button(test_r, pressed=self._is_pressed(test_r, mouse_pos, mouse_down))
    self._draw_icon_fitted("alerts_bell", test_r.x + test_r.width - s(26), test_r.y + s(24), s(24), s(26), _COL_LABEL)
    self._draw_text(self._font_bold, "test", test_r.x + s(16), test_r.y + s(50), s(19), _COL_LABEL)

    self._draw_mici_rect_button(web_r, pressed=self._is_pressed(web_r, mouse_pos, mouse_down))
    self._draw_icon_fitted("phone", web_r.x + web_r.width - s(28), web_r.y + s(24), s(26), s(20), _COL_LABEL)
    self._draw_text(self._font_bold, "other / phone", web_r.x + s(16), web_r.y + s(50), s(18), _COL_LABEL)

    self._draw_mici_circle_button(back_r, pressed=self._is_pressed(back_r, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(26), s(26), _COL_LABEL)

    if not self._email_kb_open:
      self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_gallery(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_semibold is not None and self._font_regular is not None
    s = self._s
    back_rect, del_rect, prev_rect, next_rect, vp_rect = self._compute_gallery_rects()
    back_hit, del_hit, prev_hit, next_hit = self._compute_gallery_hit_rects()

    rl.clear_background(_COL_BG)

    self._draw_mici_small_button(back_rect, pressed=self._is_pressed(back_hit, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_rect.x + back_rect.width / 2.0, back_rect.y + back_rect.height / 2.0, s(18), s(18), _COL_LABEL)

    ev, cur_cam, _photo_path, paired_mp4 = self._current_gallery_event_and_media()

    if self._capture_events:
      self._draw_mici_small_button(del_rect, pressed=self._is_pressed(del_hit, mouse_pos, mouse_down), forget=True)
      self._draw_icon_fitted("trash", del_rect.x + del_rect.width / 2.0, del_rect.y + del_rect.height / 2.0, s(18), s(21), _COL_LABEL)

    cap_x = back_rect.x + back_rect.width + s(8)
    cap_w = max(s(40), del_rect.x - cap_x - s(8))
    if ev is not None:
      headline = ev.headline(cur_cam)
      ts_str = ev.timestamp_str
      top_text = f"{self._gallery_idx + 1}/{len(self._capture_events)}  {headline.lower()}"
      if self._video_player is not None:
        bot_text = "playing  |  tap to stop"
      elif paired_mp4 is not None:
        bot_text = f"{ts_str}  |  video" if ts_str else "video  |  tap to play"
      else:
        bot_text = ts_str
      if bot_text:
        top_rect = rl.Rectangle(cap_x, s(15), cap_w, s(19))
        bot_rect = rl.Rectangle(cap_x, s(34), cap_w, s(17))
        self._draw_text_centered(self._font_semibold, self._fit_text(self._font_semibold, top_text, s(15), cap_w), top_rect, s(15), _COL_LABEL)
        self._draw_text_centered(self._font_regular, self._fit_text(self._font_regular, bot_text, s(13), cap_w), bot_rect, s(13), _COL_EMERALD if self._video_player is not None else _COL_SUBTEXT)
      else:
        cap_rect = rl.Rectangle(cap_x, s(12), cap_w, s(38))
        self._draw_text_centered(self._font_semibold, self._fit_text(self._font_semibold, top_text, s(16), cap_w), cap_rect, s(16), _COL_LABEL)
    else:
      cap_rect = rl.Rectangle(cap_x, s(12), cap_w, s(38))
      self._draw_text_centered(self._font_bold, "captures", cap_rect, s(18), _COL_LABEL)

    if ev is None:
      self._draw_text_centered(self._font_semibold, "no captures yet", vp_rect, s(22), _COL_MUTED)
      self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))
      return

    tex = self._video_player.get_texture(time.monotonic()) if self._video_player is not None else self._ensure_preview_loaded(int(vp_rect.width), int(vp_rect.height))
    if tex is not None and tex.width > 0 and tex.height > 0:
      scale = min(vp_rect.width / float(tex.width), vp_rect.height / float(tex.height))
      draw_w = tex.width * scale
      draw_h = tex.height * scale
      drag_offset = self._s(self._gallery_swipe.drag_dx) if self._gallery_swipe.is_dragging else 0.0
      dst_x = vp_rect.x + (vp_rect.width - draw_w) / 2.0 + drag_offset
      dst_y = vp_rect.y + (vp_rect.height - draw_h) / 2.0
      src = rl.Rectangle(0, 0, float(tex.width), float(tex.height))
      dst = rl.Rectangle(dst_x, dst_y, draw_w, draw_h)
      rl.draw_texture_pro(tex, src, dst, rl.Vector2(0, 0), 0.0, rl.WHITE)
    else:
      self._draw_text_centered(self._font_semibold, "video clip — tap to play" if paired_mp4 is not None else "preview unavailable", vp_rect, s(20), _COL_SUBTEXT if paired_mp4 is not None else _COL_AMBER)

    if paired_mp4 is not None and self._video_player is None:
      pcx = vp_rect.x + vp_rect.width / 2.0
      pcy = vp_rect.y + vp_rect.height / 2.0
      play_rect = rl.Rectangle(pcx - s(27), pcy - s(27), s(54), s(54))
      self._draw_mici_circle_button(play_rect, pressed=False, tint=rl.Color(255, 255, 255, 210))
      v1 = rl.Vector2(pcx - s(7), pcy - s(10))
      v2 = rl.Vector2(pcx - s(7), pcy + s(10))
      v3 = rl.Vector2(pcx + s(11), pcy)
      rl.draw_triangle_fan([v1, v2, v3], 3, _COL_LABEL)

    if len(self._capture_events) > 1:
      nav_tint = rl.Color(255, 255, 255, 215)
      for rect, hit_rect, label in ((prev_rect, prev_hit, "<"), (next_rect, next_hit, ">")):
        self._draw_mici_circle_button(rect, pressed=self._is_pressed(hit_rect, mouse_pos, mouse_down), tint=nav_tint)
        self._draw_text_centered(self._font_bold, label, rect, s(24), _COL_LABEL)

    if len(ev.cameras) > 1:
      pill_rect, pill_hit = self._compute_gallery_cam_pill_rect()
      rl.draw_rectangle_rounded(pill_rect, 0.5, 12, rl.Color(12, 14, 18, 220))
      rl.draw_rectangle_rounded_lines_ex(pill_rect, 0.5, 12, max(1.0, s(1.0)), rl.Color(255, 255, 255, 55))
      seg_w = (pill_rect.width - s(6)) / float(len(ev.cameras))
      pill_pressed = self._is_pressed(pill_hit, mouse_pos, mouse_down)
      for i, cam in enumerate(ev.cameras):
        seg_rect = rl.Rectangle(pill_rect.x + s(3) + i * seg_w, pill_rect.y + s(3), seg_w, pill_rect.height - s(6))
        is_active = i == self._gallery_cam_idx
        if is_active:
          fill_alpha = 85 if pill_pressed else 62
          rl.draw_rectangle_rounded(seg_rect, 0.5, 10, rl.Color(255, 255, 255, fill_alpha))
        short_name = "cabin" if cam in ("driver", "cabin") else cam
        if ev.is_linked(cam):
          short_name = f"{short_name}*"
        self._draw_text_centered(
          self._font_semibold if is_active else self._font_regular,
          short_name,
          seg_rect,
          s(13),
          _COL_LABEL if is_active else _COL_SUBTEXT,
        )

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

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

  def _render_confirm_overlay(self) -> None:
    self._render_slider_dialog(
      self._disable_dialog,
      ["slide to", "enable", "zoompilot"],
      self._slider_textures.get("icon"),
      red=False,
      max_icon_px=110.0,
    )

  def _render_delete_menu(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    assert self._font_bold is not None and self._font_semibold is not None and self._font_regular is not None
    s = self._s
    back_r, back_hit, this_r, this_hit, minus_r, minus_hit, plus_r, plus_hit, track_r, _slider_hit, action_r, action_hit = (
      self._compute_delete_menu_rects()
    )
    stop, del_count, keep_count, total = self._delete_menu_preview()
    idx = max(0, min(len(DELETE_RETENTION_STOPS) - 1, self._delete_stop_idx))
    count_stops = max(1, len(DELETE_RETENTION_STOPS) - 1)
    frac = float(idx) / float(count_stops)

    rl.clear_background(_COL_BG)

    # Top row: back/cancel | title | single-event shortcut
    self._draw_mici_small_button(back_r, pressed=self._is_pressed(back_hit, mouse_pos, mouse_down))
    self._draw_icon_fitted("cancel", back_r.x + back_r.width / 2.0, back_r.y + back_r.height / 2.0, s(18), s(18), _COL_LABEL)

    title_x = back_r.x + back_r.width + s(8)
    title_w = max(s(80), this_r.x - title_x - s(8))
    title_rect = rl.Rectangle(title_x, s(10), title_w, s(40))
    self._draw_text_centered(self._font_bold, "delete captures", title_rect, s(18), _COL_LABEL)

    self._draw_mici_rect_button(this_r, pressed=self._is_pressed(this_hit, mouse_pos, mouse_down))
    self._draw_text_centered(self._font_semibold, "this one", this_r, s(15), _COL_LABEL)

    # Policy summary
    policy_rect = rl.Rectangle(s(16), s(58), self.width - s(32), s(26))
    self._draw_text_centered(self._font_bold, stop.menu_label, policy_rect, s(20), _COL_LABEL)

    preview_rect = rl.Rectangle(s(16), s(84), self.width - s(32), s(20))
    if del_count > 0:
      preview_txt = f"removes {del_count} of {total}  |  keeps {keep_count}"
      preview_col = _COL_AMBER
    else:
      preview_txt = f"nothing older to delete  |  keeps all {total}"
      preview_col = _COL_MUTED
    self._draw_text_centered(self._font_regular, preview_txt, preview_rect, s(14), preview_col)

    # Step buttons (- / +)
    self._draw_mici_circle_button(minus_r, pressed=self._is_pressed(minus_hit, mouse_pos, mouse_down))
    self._draw_text_centered(self._font_bold, "-", minus_r, s(24), _COL_LABEL if idx > 0 else _COL_MUTED)
    self._draw_mici_circle_button(plus_r, pressed=self._is_pressed(plus_hit, mouse_pos, mouse_down))
    self._draw_text_centered(self._font_bold, "+", plus_r, s(22), _COL_LABEL if idx < count_stops else _COL_MUTED)

    # Retention slider track + ticks + active fill + thumb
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
    thumb_r = s(13.5 if self._delete_slider_dragging else 11.5)
    rl.draw_circle(int(thumb_x), int(track_cy), thumb_r + s(2.0), rl.Color(0, 0, 0, 170))
    rl.draw_circle(int(thumb_x), int(track_cy), thumb_r, _COL_LABEL)

    self._draw_text(self._font_regular, "all", track_r.x - s(2), track_r.y + track_r.height + s(6), s(12), _COL_MUTED)
    end_lbl = "30d"
    end_w, _ = self._text_size(self._font_regular, end_lbl, s(12))
    self._draw_text(self._font_regular, end_lbl, track_r.x + track_r.width - end_w + s(2), track_r.y + track_r.height + s(6), s(12), _COL_MUTED)

    # Bottom action button
    action_pressed = self._is_pressed(action_hit, mouse_pos, mouse_down)
    if del_count > 0:
      bg_col = rl.Color(200, 44, 44, 255) if action_pressed else _COL_RED_FALLBACK
      border_col = rl.Color(255, 110, 105, 175)
      if stop.key == "all":
        btn_label = f"delete all {del_count} {'event' if del_count == 1 else 'events'}"
      else:
        btn_label = f"delete {del_count} {'event' if del_count == 1 else 'events'}"
      rl.draw_rectangle_rounded(action_r, 0.32, 12, bg_col)
      rl.draw_rectangle_rounded_lines_ex(action_r, 0.32, 12, max(1.0, s(1.5)), border_col)
      tw, th = self._text_size(self._font_bold, btn_label, s(18))
      icon_gap = s(8)
      icon_w = s(18)
      total_w = icon_w + icon_gap + tw
      start_x = action_r.x + (action_r.width - total_w) / 2.0
      self._draw_icon_fitted("trash", start_x + icon_w / 2.0, action_r.y + action_r.height / 2.0, icon_w, s(20), _COL_LABEL)
      self._draw_text(self._font_bold, btn_label, start_x + icon_w + icon_gap, action_r.y + (action_r.height - th) / 2.0, s(18), _COL_LABEL)
    else:
      rl.draw_rectangle_rounded(action_r, 0.32, 12, _COL_CARD_FALLBACK)
      rl.draw_rectangle_rounded_lines_ex(action_r, 0.32, 12, 1.0, _COL_BORDER_FALLBACK)
      self._draw_text_centered(self._font_semibold, "no matching events", action_r, s(17), _COL_MUTED)

    self._draw_nav_bar(self._overlay_swipe.bar_alpha(time.monotonic()))

  def _render_delete_confirm_overlay(self) -> None:
    self._render_slider_dialog(
      self._delete_dialog,
      self._delete_confirm_lines,
      self._ui_textures.get("trash"),
      red=True,
      max_icon_px=86.0,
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

  def _render_active_main(self, mouse_pos: rl.Vector2 | None = None, mouse_down: bool = False) -> None:
    snap = self.state.snapshot()
    c_r, n_r, e_r, d_r = self._compute_main_rects()
    self._render_main(snap, c_r, n_r, e_r, d_r, mouse_pos=mouse_pos, mouse_down=mouse_down)

  def run(self) -> bool:
    """Run UI loop. Returns True if user confirmed Disable Sentry Mode."""
    title = "Sentry Mode [MOCK]" if self.mock else "Sentry Mode"
    rl.init_window(self.width, self.height, title)
    if self.mock:
      rl.set_target_fps(10)
    else:
      rl.set_target_fps(0)
    self._font_brand, self._font_bold, self._font_semibold, self._font_regular, self._owned_fonts = _load_fonts()
    self._slider_textures = _load_mici_slider_textures()
    self._ui_textures = _load_mici_ui_textures()
    self._kb_textures = load_keyboard_textures()
    self._last_activity = time.monotonic()

    touch_poller = _TouchPoller(use_thread=not self.mock)
    touch_poller.start()
    prev_mouse_down = False
    try:
      while not rl.window_should_close():
        if self.shutdown_event is not None and self.shutdown_event.is_set():
          break
        mouse_pos, clicked, mouse_down, polled_released = touch_poller.consume()
        released = polled_released or (prev_mouse_down and not mouse_down)
        prev_mouse_down = mouse_down
        lx = float(mouse_pos.x) / self._scale if self._scale > 0 else float(mouse_pos.x)
        ly = float(mouse_pos.y) / self._scale if self._scale > 0 else float(mouse_pos.y)
        now = time.monotonic()
        active_video = self._video_player is not None
        sleeping_or_woke = self._handle_sleep_wake(
          mouse_pos,
          clicked,
          active_interaction=(
            self._disable_dialog.is_interacting
            or self._delete_dialog.is_interacting
            or self._delete_slider_dragging
            or self._email_input.is_interacting
            or self._overlay_swipe.is_dragging
            or self._gallery_swipe.is_dragging
            or active_video
          ),
        )
        touch_poller.set_sleeping(self.backlight.is_asleep)

        if sleeping_or_woke:
          if self.mock:
            rl.set_target_fps(5)
            rl.begin_drawing()
            self._render_sleep_overlay()
            rl.end_drawing()
          else:
            time.sleep(0.08)
          continue

        needs_60fps = (
          self._confirming_disable
          or self._confirming_delete
          or self._delete_slider_dragging
          or self._email_kb_open
          or mouse_down
          or self._overlay_swipe.is_dragging
          or self._gallery_swipe.is_dragging
        )
        if self.mock:
          rl.set_target_fps(60 if needs_60fps else (20 if active_video else 10))
        elif not needs_60fps and not active_video:
          time.sleep(0.06)

        if self._alerts_menu_open:
          back_r, ntfy_r, gmail_r, phone_r = self._compute_alerts_menu_rects()
          if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
            self._close_alerts_menu()
          elif rl.is_key_pressed(rl.KEY_ESCAPE):
            self._close_alerts_menu()
          elif clicked:
            if rl.check_collision_point_rec(mouse_pos, back_r):
              self._close_alerts_menu()
            elif rl.check_collision_point_rec(mouse_pos, ntfy_r):
              self._open_qr_overlay(return_menu="alerts")
            elif rl.check_collision_point_rec(mouse_pos, gmail_r):
              self._open_email_editor(return_menu="alerts")
            elif rl.check_collision_point_rec(mouse_pos, phone_r):
              self._open_web_setup(return_menu="alerts")

          rl.begin_drawing()
          if self._alerts_menu_open:
            self._render_alerts_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._qr_open:
            self._render_qr_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._email_open:
            self._render_email_editor(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._web_setup_open:
            self._render_web_setup_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        if self._settings_menu_open:
          back_r, motion_r, patrol_r, voltage_r, phone_r, retention_r = self._compute_settings_menu_rects()
          if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
            self._close_settings_menu()
          elif rl.is_key_pressed(rl.KEY_ESCAPE):
            self._close_settings_menu()
          elif clicked:
            if rl.check_collision_point_rec(mouse_pos, back_r):
              self._close_settings_menu()
            elif rl.check_collision_point_rec(mouse_pos, retention_r):
              r_cycle = (0, 3, 7, 14, 30)
              cur_r = int(float(self._settings_draft.get("retention_days", 14)))
              nxt_r = r_cycle[(r_cycle.index(cur_r) + 1) % len(r_cycle)] if cur_r in r_cycle else 14
              if self.on_update_settings is not None:
                self._settings_draft = dict(self.on_update_settings(retention_days=nxt_r))
              else:
                self._settings_draft["retention_days"] = nxt_r
            elif rl.check_collision_point_rec(mouse_pos, motion_r):
              new_motion = not bool(self._settings_draft.get("motion_enabled", True))
              if self.on_update_settings is not None:
                self._settings_draft = dict(self.on_update_settings(motion_enabled=new_motion))
              else:
                self._settings_draft["motion_enabled"] = new_motion
            elif rl.check_collision_point_rec(mouse_pos, patrol_r):
              cycle = (15, 30, 60, 120)
              cur_p = int(float(self._settings_draft.get("patrol_interval_sec", 30)))
              nxt_p = cycle[(cycle.index(cur_p) + 1) % len(cycle)] if cur_p in cycle else 30
              if self.on_update_settings is not None:
                self._settings_draft = dict(self.on_update_settings(patrol_interval_sec=nxt_p))
              else:
                self._settings_draft["patrol_interval_sec"] = nxt_p
            elif rl.check_collision_point_rec(mouse_pos, voltage_r):
              v_cycle = ((True, 12.8), (True, 12.6), (True, 12.4), (True, 12.2), (True, 12.0), (True, 11.8), (False, 12.8))
              cur_v = (bool(self._settings_draft.get("voltage_enabled", True)), round(float(self._settings_draft.get("min_voltage_v", 12.8)), 1))
              nxt_en, nxt_v = v_cycle[(v_cycle.index(cur_v) + 1) % len(v_cycle)] if cur_v in v_cycle else (True, 12.8)
              if self.on_update_settings is not None:
                self._settings_draft = dict(self.on_update_settings(voltage_enabled=nxt_en, min_voltage_v=nxt_v))
              else:
                self._settings_draft["voltage_enabled"] = nxt_en
                self._settings_draft["min_voltage_v"] = nxt_v
            elif rl.check_collision_point_rec(mouse_pos, phone_r):
              self._open_web_setup(return_menu="settings")

          rl.begin_drawing()
          if self._settings_menu_open:
            self._render_settings_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._web_setup_open:
            self._render_web_setup_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        if self._web_setup_open:
          _, back_r = self._compute_web_setup_rects()
          if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
            self._close_web_setup()
          elif rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_W):
            self._close_web_setup()
          elif clicked and rl.check_collision_point_rec(mouse_pos, back_r):
            self._close_web_setup()

          rl.begin_drawing()
          if self._web_setup_open:
            self._render_web_setup_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._alerts_menu_open:
            self._render_alerts_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._settings_menu_open:
            self._render_settings_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        if self._qr_open:
          _, tog_r, test_r, new_r, back_r = self._compute_qr_rects()
          if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
            self._close_qr_overlay()
          elif rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_Q):
            self._close_qr_overlay()
          if clicked and self._qr_open:
            if rl.check_collision_point_rec(mouse_pos, back_r):
              self._close_qr_overlay()
            elif rl.check_collision_point_rec(mouse_pos, tog_r):
              new_val = not self._qr_enabled
              if self.on_toggle_ntfy is not None:
                self._qr_enabled = self.on_toggle_ntfy(new_val)
              else:
                self._qr_enabled = new_val
            elif rl.check_collision_point_rec(mouse_pos, test_r):
              if self.on_test_ntfy is not None:
                self.on_test_ntfy()
              self._close_qr_overlay()
            elif rl.check_collision_point_rec(mouse_pos, new_r):
              if self.on_rotate_ntfy_topic is not None:
                self._qr_server, self._qr_topic, self._qr_enabled = self.on_rotate_ntfy_topic()

          rl.begin_drawing()
          if self._qr_open:
            self._render_qr_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._alerts_menu_open:
            self._render_alerts_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        if self._email_open:
          if self._email_kb_open:
            while True:
              ch = int(rl.get_char_pressed())
              if ch <= 0:
                break
              if 32 <= ch <= 126:
                self._email_input.type_char(chr(ch))
                self._last_activity = time.monotonic()
            if rl.is_key_pressed(rl.KEY_BACKSPACE):
              self._email_input.backspace()
              self._last_activity = time.monotonic()
            elif rl.is_key_pressed(rl.KEY_ENTER):
              self._commit_email_kb_input()
              self._email_kb_open = False
              self._email_input.close_immediately()
            elif rl.is_key_pressed(rl.KEY_ESCAPE):
              self._email_input.dismiss()

            if self._email_kb_open:
              outcome = self._email_input.update(
                lx,
                ly,
                pressed=clicked,
                pointer_down=mouse_down,
                dt=rl.get_frame_time(),
                now=now,
              )
              if outcome == "confirmed":
                self._commit_email_kb_input()
                self._email_kb_open = False
              elif outcome == "dismissed":
                self._email_kb_open = False
          else:
            if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
              self._close_email_editor()
            elif rl.is_key_pressed(rl.KEY_ESCAPE):
              self._close_email_editor()
            elif clicked:
              addr_r, pw_r, toggle_r, test_r, web_r, back_r = self._compute_email_rects()
              if rl.check_collision_point_rec(mouse_pos, addr_r):
                self._email_kb_field = "addr"
                self._email_kb_open = True
                while rl.get_char_pressed() > 0:
                  pass
                self._email_input.open(self._email_draft, time.monotonic(), hint="you@gmail.com", minimum_length=0)
              elif rl.check_collision_point_rec(mouse_pos, pw_r):
                self._email_kb_field = "password"
                self._email_kb_open = True
                while rl.get_char_pressed() > 0:
                  pass
                self._email_input.open("", time.monotonic(), hint="gmail app password", minimum_length=0)
              elif rl.check_collision_point_rec(mouse_pos, toggle_r):
                self._email_enabled_draft = not self._email_enabled_draft
                if self.on_save_gmail is not None:
                  self.on_save_gmail(enabled=self._email_enabled_draft)
                elif self.on_save_email is not None:
                  self.on_save_email(self._email_draft.strip(), self._email_enabled_draft)
                self._refresh_email_state()
              elif rl.check_collision_point_rec(mouse_pos, test_r):
                if self.on_save_gmail is not None:
                  self.on_save_gmail(addr=self._email_draft.strip(), enabled=self._email_enabled_draft)
                elif self.on_save_email is not None:
                  self.on_save_email(self._email_draft.strip(), self._email_enabled_draft)
                if self.on_test_email is not None:
                  self.on_test_email()
                self._close_email_editor()
              elif rl.check_collision_point_rec(mouse_pos, web_r):
                self._open_web_setup(return_menu=self._return_menu or "alerts")
              elif rl.check_collision_point_rec(mouse_pos, back_r):
                self._close_email_editor()

          rl.begin_drawing()
          if self._email_open:
            self._render_email_editor(mouse_pos=mouse_pos, mouse_down=mouse_down)
            if self._email_kb_open:
              assert self._font_regular is not None and self._font_semibold is not None and self._font_bold is not None
              render_mici_input_dialog(
                self._email_input,
                self._kb_textures,
                self._font_regular,
                self._font_semibold,
                self._font_bold,
                self.width,
                self.height,
                self._scale,
                self._text_size,
                time.monotonic(),
              )
          elif self._web_setup_open:
            self._render_web_setup_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
          elif self._alerts_menu_open:
            self._render_alerts_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        if self._gallery_open:
          _, _, _, _, vp_rect = self._compute_gallery_rects()
          back_hit, del_hit, prev_hit, next_hit = self._compute_gallery_hit_rects()
          _, cam_pill_hit = self._compute_gallery_cam_pill_rect()
          if self._confirming_delete:
            if rl.is_key_pressed(rl.KEY_ESCAPE):
              self._delete_dialog.dismiss()
            outcome = self._delete_dialog.update(
              lx,
              ly,
              pressed=clicked,
              pointer_down=mouse_down,
              dt=rl.get_frame_time(),
              now=now,
            )
            if outcome == "confirmed":
              self._execute_confirmed_delete()
            elif outcome == "dismissed":
              self._close_confirm_delete()
            rl.begin_drawing()
            if self._delete_menu_open:
              self._render_delete_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
            else:
              self._render_gallery(mouse_pos=mouse_pos, mouse_down=mouse_down)
            if self._confirming_delete:
              self._render_delete_confirm_overlay()
            rl.end_drawing()
            continue

          if self._delete_menu_open:
            _back_r, back_hit, _this_r, this_hit, _minus_r, minus_hit, _plus_r, plus_hit, _track_r, slider_hit, _action_r, action_hit = (
              self._compute_delete_menu_rects()
            )
            if clicked and rl.check_collision_point_rec(mouse_pos, slider_hit):
              self._delete_slider_dragging = True
              self._set_delete_stop_from_x(float(mouse_pos.x))
            elif self._delete_slider_dragging:
              if mouse_down:
                self._set_delete_stop_from_x(float(mouse_pos.x))
              else:
                self._delete_slider_dragging = False

            if not self._delete_slider_dragging:
              if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
                self._close_delete_menu()
              elif rl.is_key_pressed(rl.KEY_ESCAPE):
                self._close_delete_menu()
              elif rl.is_key_pressed(rl.KEY_LEFT):
                self._step_delete_stop(-1)
              elif rl.is_key_pressed(rl.KEY_RIGHT):
                self._step_delete_stop(1)
              elif clicked and self._delete_menu_open:
                if rl.check_collision_point_rec(mouse_pos, back_hit):
                  self._close_delete_menu()
                elif rl.check_collision_point_rec(mouse_pos, this_hit):
                  self._open_confirm_delete()
                elif rl.check_collision_point_rec(mouse_pos, minus_hit):
                  self._step_delete_stop(-1)
                elif rl.check_collision_point_rec(mouse_pos, plus_hit):
                  self._step_delete_stop(1)
                elif rl.check_collision_point_rec(mouse_pos, action_hit):
                  self._open_bulk_confirm_delete()

            rl.begin_drawing()
            if self._delete_menu_open:
              self._render_delete_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
              if self._confirming_delete:
                self._render_delete_confirm_overlay()
            else:
              self._render_gallery(mouse_pos=mouse_pos, mouse_down=mouse_down)
            rl.end_drawing()
            continue

          if self._overlay_swipe.update(lx, ly, pressed=clicked, pointer_down=mouse_down, now=now):
            self._close_gallery()
          elif rl.is_key_pressed(rl.KEY_ESCAPE) or rl.is_key_pressed(rl.KEY_C):
            self._close_gallery()
          elif rl.is_key_pressed(rl.KEY_LEFT):
            self._step_gallery(-1)
          elif rl.is_key_pressed(rl.KEY_RIGHT):
            self._step_gallery(1)

          if self.mock:
            if rl.is_key_pressed(rl.KEY_S):
              self.backlight.sleep()
              rl.begin_drawing()
              self._render_sleep_overlay()
              rl.end_drawing()
              continue
            if rl.is_key_pressed(rl.KEY_B) and self.on_mock_bump:
              self.on_mock_bump()
            if rl.is_key_pressed(rl.KEY_T) and self.on_mock_tilt:
              self.on_mock_tilt()
            if rl.is_key_pressed(rl.KEY_H) and self.on_mock_heartbeat:
              self.on_mock_heartbeat()
            if rl.is_key_pressed(rl.KEY_F) and self.on_mock_failed_heartbeat:
              self.on_mock_failed_heartbeat()

          if self._gallery_open:
            swipe_step = self._gallery_swipe.update(
              lx,
              ly,
              pressed=clicked,
              pointer_down=mouse_down,
              can_swipe=(len(self._capture_events) > 1),
            )
            if swipe_step != 0:
              self._step_gallery(swipe_step)

          if clicked and self._gallery_open:
            if rl.check_collision_point_rec(mouse_pos, back_hit):
              self._close_gallery()
            elif self._capture_events and rl.check_collision_point_rec(mouse_pos, del_hit):
              self._open_delete_menu()

          if released and self._gallery_open and not self._gallery_swipe.last_drag_consumed:
            cur_ev, _cur_cam, _cur_photo, cur_video = self._current_gallery_event_and_media()
            if len(self._capture_events) > 1 and rl.check_collision_point_rec(mouse_pos, prev_hit):
              self._step_gallery(-1)
            elif len(self._capture_events) > 1 and rl.check_collision_point_rec(mouse_pos, next_hit):
              self._step_gallery(1)
            elif cur_ev is not None and len(cur_ev.cameras) > 1 and rl.check_collision_point_rec(mouse_pos, cam_pill_hit):
              self._toggle_gallery_camera()
            elif cur_ev is not None and rl.check_collision_point_rec(mouse_pos, vp_rect):
              if self._video_player is not None:
                self._stop_video_playback()
              elif cur_video is not None:
                player = VideoClipPlayer()
                if player.open(cur_video, int(vp_rect.width), int(vp_rect.height)):
                  self._video_player = player
                  self._playing_video_path = cur_video

          rl.begin_drawing()
          if self._gallery_open:
            self._render_gallery(mouse_pos=mouse_pos, mouse_down=mouse_down)
          else:
            self._render_active_main(mouse_pos=mouse_pos, mouse_down=mouse_down)
          rl.end_drawing()
          continue

        snap = self.state.snapshot()
        captures_rect, alerts_rect, settings_rect, disable_rect = self._compute_main_rects()

        if self.mock:
          if rl.is_key_pressed(rl.KEY_S):
            self.backlight.sleep()
            rl.begin_drawing()
            self._render_sleep_overlay()
            rl.end_drawing()
            continue
          if rl.is_key_pressed(rl.KEY_C):
            self._open_gallery()
            continue
          if rl.is_key_pressed(rl.KEY_Q):
            self._open_qr_overlay()
            continue
          if rl.is_key_pressed(rl.KEY_E):
            self._open_email_editor()
            continue
          if rl.is_key_pressed(rl.KEY_W):
            self._open_web_setup()
            continue
          if rl.is_key_pressed(rl.KEY_B) and self.on_mock_bump:
            self.on_mock_bump()
          if rl.is_key_pressed(rl.KEY_T) and self.on_mock_tilt:
            self.on_mock_tilt()
          if rl.is_key_pressed(rl.KEY_H) and self.on_mock_heartbeat:
            self.on_mock_heartbeat()
          if rl.is_key_pressed(rl.KEY_F) and self.on_mock_failed_heartbeat:
            self.on_mock_failed_heartbeat()
          if rl.is_key_pressed(rl.KEY_V) and self.on_mock_toggle_voltage:
            self.on_mock_toggle_voltage()
          if rl.is_key_pressed(rl.KEY_M) and self.on_mock_toggle_motion:
            self.on_mock_toggle_motion()
          if rl.is_key_pressed(rl.KEY_A) and self.on_mock_arm_now:
            self.on_mock_arm_now()

        if self._confirming_disable:
          if rl.is_key_pressed(rl.KEY_ESCAPE):
            self._disable_dialog.dismiss()
          outcome = self._disable_dialog.update(
            lx,
            ly,
            pressed=clicked,
            pointer_down=mouse_down,
            dt=rl.get_frame_time(),
            now=now,
          )
          if outcome == "confirmed":
            self.disable_requested = True
            break
          if outcome == "dismissed":
            self._confirming_disable = False
        elif clicked:
          if rl.check_collision_point_rec(mouse_pos, alerts_rect):
            self._open_alerts_menu()
          elif rl.check_collision_point_rec(mouse_pos, settings_rect):
            self._open_settings_menu()
          elif rl.check_collision_point_rec(mouse_pos, captures_rect):
            self._open_gallery()
          elif rl.check_collision_point_rec(mouse_pos, disable_rect):
            self._open_confirm_disable()

        rl.begin_drawing()
        if self._alerts_menu_open:
          self._render_alerts_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
        elif self._settings_menu_open:
          self._render_settings_menu(mouse_pos=mouse_pos, mouse_down=mouse_down)
        elif self._web_setup_open:
          self._render_web_setup_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
        elif self._qr_open:
          self._render_qr_overlay(mouse_pos=mouse_pos, mouse_down=mouse_down)
        elif self._gallery_open:
          self._render_gallery(mouse_pos=mouse_pos, mouse_down=mouse_down)
        elif self._email_open:
          self._render_email_editor(mouse_pos=mouse_pos, mouse_down=mouse_down)
        else:
          self._render_main(
            snap,
            captures_rect,
            alerts_rect,
            settings_rect,
            disable_rect,
            mouse_pos=mouse_pos,
            mouse_down=mouse_down,
          )
          if self._confirming_disable:
            self._render_confirm_overlay()
        rl.end_drawing()
    finally:
      touch_poller.stop()
      self._stop_video_playback()
      self._unload_preview()
      self._unload_qr()
      self._unload_web_setup_qr()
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
      if self._web_setup_open and self.on_stop_web_setup is not None:
        self.on_stop_web_setup()
        self._web_setup_open = False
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
