"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Standalone replica of openpilot's mici MiciKeyboard and BigInputDialog for Sentry Mode.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from enum import IntEnum
from pathlib import Path

import raylib_nb as rl  # type: ignore[import-not-found]

log = logging.getLogger("sentry.keyboard")

ANIMATION_SCALE = 0.65
KEY_TOUCH_AREA_OFFSET = 10.0


def _first_order(cur: float, target: float, rc: float, dt: float) -> float:
  alpha = dt / (rc + dt)
  return (1.0 - alpha) * cur + alpha * target


def _bounce(cur: float, vel: float, target: float, rc: float, dt: float, bounce: float = 2.0) -> tuple[float, float]:
  cur = _first_order(cur, target, rc, dt)
  scale = dt / (1.0 / 60.0)
  vel += (target - cur) * bounce * scale * dt
  vel = _first_order(vel, 0.0, 0.15, dt)
  if abs(vel) < 1e-3:
    vel = 0.0
  cur += vel
  return cur, vel


def _interp(val: float, x0: float, x1: float, y0: float, y1: float) -> float:
  if x1 == x0:
    return y0
  t = max(0.0, min(1.0, (val - x0) / (x1 - x0)))
  return y0 + (y1 - y0) * t


def _fast_euclidean_distance(dx: float, dy: float) -> float:
  max_d, min_d = abs(dx), abs(dy)
  if max_d < min_d:
    max_d, min_d = min_d, max_d
  return 0.941246 * max_d + 0.41 * min_d


def _zip_repeat(a: list[KeyState], b: list[KeyState]):
  la, lb = len(a), len(b)
  for i in range(max(la, lb)):
    yield (a[i] if i < la else a[-1], b[i] if i < lb else b[-1])


class CapsState(IntEnum):
  LOWER = 0
  UPPER = 1
  LOCK = 2


class KeyState:
  """Pure-Python animated key state mirroring openpilot mici Key/SmallKey/IconKey."""

  def __init__(
    self,
    char: str,
    kind: str = "char",
    icon_key: str = "",
    icon_size: tuple[float, float] = (38.0, 38.0),
    vertical_align: str = "center",
    base_size: float = 42.0,
    small_ratio: float = 24.0 / 42.0,
  ) -> None:
    self.char = char
    self.kind = kind
    self.icon_key = icon_key
    self.icon_size = icon_size
    self.vertical_align = vertical_align
    self._small_ratio = small_ratio

    self.x = 0.0
    self.y = 0.0
    self.x_vel = 0.0
    self.y_vel = 0.0
    self.size = base_size * small_ratio if kind == "small" else base_size
    self.size_vel = 0.0
    self.alpha = 1.0
    self.alpha_vel = 0.0

    self.target_x = 0.0
    self.target_y = 0.0
    self.target_size = self.size
    self.target_alpha = 1.0

    self.pos_initialized = False
    self.orig_x = 0.0
    self.orig_y = 0.0

  def set_target(self, x: float, y: float, size: float, alpha: float, dt: float, smooth: bool = True) -> None:
    self.target_x = x
    self.target_y = y
    self.target_size = size * self._small_ratio if self.kind == "small" else size
    self.target_alpha = alpha

    if not self.pos_initialized:
      self.x = x
      self.y = y
      self.x_vel = 0.0
      self.y_vel = 0.0
      self.orig_x = x
      self.orig_y = y + KEY_TOUCH_AREA_OFFSET
      self.pos_initialized = True
      return

    if not smooth:
      self.x = x
      self.y = y
      self.x_vel = 0.0
      self.y_vel = 0.0
      return

    rc_pos = 0.1 * ANIMATION_SCALE
    rc_alpha = 0.075 * ANIMATION_SCALE
    self.x, self.x_vel = _bounce(self.x, self.x_vel, self.target_x, rc_pos, dt)
    self.y, self.y_vel = _bounce(self.y, self.y_vel, self.target_y, rc_pos, dt)
    self.size, self.size_vel = _bounce(self.size, self.size_vel, self.target_size, rc_pos, dt)
    self.alpha, self.alpha_vel = _bounce(self.alpha, self.alpha_vel, self.target_alpha, rc_alpha, dt)

  def snap_position(self, x: float, y: float) -> None:
    self.x = x
    self.y = y
    self.x_vel = 0.0
    self.y_vel = 0.0


class MiciInputState:
  """Pure-Python state machine replicating openpilot mici BigInputDialog + MiciKeyboard."""

  SCREEN_W = 536.0
  SCREEN_H = 240.0
  KB_W = 520.0
  KB_H = 170.0
  KB_Y = SCREEN_H - KB_H  # 70.0

  CHAR_FONT_SIZE = 42.0
  CHAR_NEAR_FONT_SIZE = 84.0
  SELECTED_CHAR_FONT_SIZE = 128.0
  NUMBER_LAYER_SWITCH_FONT_SIZE = 24.0
  KEYBOARD_COLUMN_PADDING = 33.0
  KEYBOARD_ROW_PADDING = {0: 44.0, 1: 33.0, 2: 44.0}
  KEY_DRAG_HYSTERESIS = 5.0
  KEY_MIN_ANIMATION_TIME = 0.075

  PADDING = 20.0
  ENTER_W = 76.0
  ENTER_H = 62.0
  BACKSPACE_W = 42.0
  BACKSPACE_H = 36.0
  TEXT_INPUT_SIZE = 35.0
  TEXT_X = PADDING / 2.0 + ENTER_W + PADDING  # 106.0
  TEXT_FIELD_W = SCREEN_W - TEXT_X * 2.0  # 324.0
  BACKSPACE_HOLD_DELAY = 0.5
  BACKSPACE_INTERVAL = 1.0 / 25.0

  BACK_TOUCH_AREA_PERCENTAGE = 0.2
  SWIPE_AWAY_THRESHOLD = 80.0
  START_DISMISSING_THRESHOLD = 40.0
  BLOCK_SWIPE_AWAY_THRESHOLD = 60.0

  NAV_BAR_MARGIN = 6.0
  NAV_BAR_WIDTH = 205.0
  NAV_BAR_HEIGHT = 8.0
  DISMISS_PUSH_OFFSET = NAV_BAR_MARGIN + NAV_BAR_HEIGHT + 50.0
  NAV_BAR_FADE_AFTER = 2.0

  def __init__(self, auto_return_to_letters: str = "") -> None:
    self._auto_return_to_letters = auto_return_to_letters

    lower_chars = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]
    upper_chars = [row.upper() for row in lower_chars]
    special_chars = ["1234567890", "-/:;()$&@\"", "~.,?!'#%"]
    super_special_chars = ["1234567890", "`[]{}^*+=_", "\\|<>¥€£•"]

    self._lower_keys = [[KeyState(ch) for ch in row] for row in lower_chars]
    self._upper_keys = [[KeyState(ch) for ch in row] for row in upper_chars]
    self._special_keys = [[KeyState(ch) for ch in row] for row in special_chars]
    self._super_special_keys = [[KeyState(ch) for ch in row] for row in super_special_chars]

    self._space_key = KeyState(" ", kind="icon", icon_key="space", icon_size=(43.0, 14.0), vertical_align="bottom")
    self._caps_key = KeyState("", kind="icon", icon_key="caps_lower", icon_size=(38.0, 33.0), vertical_align="center")
    self._123_key = KeyState("123", kind="small")
    self._123_key2 = KeyState("123", kind="small")
    self._abc_key = KeyState("abc", kind="small")
    self._super_special_key = KeyState("#+=", kind="small")

    for keys in (self._lower_keys, self._upper_keys):
      keys[2].insert(0, self._caps_key)
      keys[2].append(self._123_key)
    for keys in (self._lower_keys, self._upper_keys, self._special_keys, self._super_special_keys):
      keys[1].append(self._space_key)
    for keys in (self._special_keys, self._super_special_keys):
      keys[2].append(self._abc_key)
    self._special_keys[2].insert(0, self._super_special_key)
    self._super_special_keys[2].insert(0, self._123_key2)

    self.active = False
    self.text = ""
    self.hint = "email address"
    self.minimum_length = 0
    self.caps_state = CapsState.LOWER
    self.current_keys: list[list[KeyState]] = self._lower_keys

    self.y_pos = self.SCREEN_H
    self.y_vel = 0.0
    self.y_rc = 0.1
    self._drag_start_pos: tuple[float, float] | None = None
    self._dragging_down = False
    self._playing_dismiss_animation = False

    self._kb_active = False
    self._enter_armed = False
    self._backspace_held_time: float | None = None
    self._last_backspace_repeat = 0.0
    self.closest_key: KeyState | None = None
    self._selected_key_t: float | None = None
    self._unselect_key_t: float | None = None

    self.bg_scale = 1.0
    self.bg_scale_vel = 0.0
    self.selected_key_alpha = 0.0
    self.enter_alpha = 255.0
    self.backspace_alpha = 0.0

    self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    self.nav_bar_alpha = 1.0
    self.nav_bar_target_alpha = 1.0
    self.nav_bar_show_time = 0.0
    self.nav_bar_fade_time = 0.0
    self._prev_down = False

    self._initialize_all_layouts()

  def _initialize_all_layouts(self) -> None:
    for keys in (self._lower_keys, self._upper_keys, self._special_keys, self._super_special_keys):
      bg_x = (self.SCREEN_W - self.KB_W) / 2.0
      for r_idx, row in enumerate(keys):
        pad = self.KEYBOARD_ROW_PADDING[r_idx]
        step_y = (self.KB_H - 2.0 * self.KEYBOARD_COLUMN_PADDING) / (len(keys) - 1)
        for k_idx, key in enumerate(row):
          kx = bg_x + pad + k_idx * ((self.KB_W - 2.0 * pad) / (len(row) - 1))
          ky = self.KB_Y + self.KEYBOARD_COLUMN_PADDING + r_idx * step_y
          key.pos_initialized = False
          key.set_target(kx, ky, self.CHAR_FONT_SIZE, 1.0, 1.0 / 60.0, smooth=False)

  def _set_keys(self, target_keys: list[list[KeyState]]) -> None:
    if self.current_keys is target_keys:
      return
    for cur_row, new_row in zip(self.current_keys, target_keys, strict=False):
      for cur_key, new_key in _zip_repeat(cur_row, new_row):
        new_key.snap_position(cur_key.x, cur_key.y)
    self.current_keys = target_keys

  def _set_uppercase(self, cycle: bool) -> None:
    if not cycle:
      self._set_keys(self._lower_keys)
      self.caps_state = CapsState.LOWER
      self._caps_key.icon_key = "caps_lower"
      self._caps_key.icon_size = (38.0, 33.0)
      return

    self._set_keys(self._upper_keys)
    if self.caps_state == CapsState.LOWER:
      self.caps_state = CapsState.UPPER
      self._caps_key.icon_key = "caps_upper"
      self._caps_key.icon_size = (38.0, 33.0)
    elif self.caps_state == CapsState.UPPER:
      self.caps_state = CapsState.LOCK
      self._caps_key.icon_key = "caps_lock"
      self._caps_key.icon_size = (39.0, 38.0)
    else:
      self._set_uppercase(False)

  def open(self, initial_text: str, now: float, hint: str = "email address", minimum_length: int = 0) -> None:
    self.active = True
    self.text = initial_text
    self.hint = hint
    self.minimum_length = minimum_length
    self._set_uppercase(False)
    self._initialize_all_layouts()

    self.y_pos = self.SCREEN_H
    self.y_vel = 0.0
    self.y_rc = 0.1
    self._drag_start_pos = None
    self._dragging_down = False
    self._playing_dismiss_animation = False

    self._kb_active = False
    self._enter_armed = False
    self._backspace_held_time = None
    self._last_backspace_repeat = 0.0
    self.closest_key = None
    self._selected_key_t = None
    self._unselect_key_t = None

    self.bg_scale = 1.0
    self.bg_scale_vel = 0.0
    self.selected_key_alpha = 0.0
    self.enter_alpha = 255.0 if len(self.text) >= self.minimum_length else 0.0
    self.backspace_alpha = 255.0 if self.text else 0.0

    self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    self.nav_bar_alpha = 1.0
    self.nav_bar_target_alpha = 1.0
    self.nav_bar_show_time = now
    self.nav_bar_fade_time = now
    self._prev_down = False

  def dismiss(self) -> None:
    if not self._playing_dismiss_animation:
      self._playing_dismiss_animation = True
      self.y_rc = 0.2
      self._drag_start_pos = None
      self._dragging_down = False
      self._kb_active = False
      self._enter_armed = False
      self._backspace_held_time = None
      self.closest_key = None

  def close_immediately(self) -> None:
    self.active = False
    self._drag_start_pos = None
    self._dragging_down = False
    self._playing_dismiss_animation = False
    self._kb_active = False
    self._enter_armed = False
    self._backspace_held_time = None
    self.closest_key = None
    self._selected_key_t = None
    self._unselect_key_t = None
    self._prev_down = False

  def type_char(self, ch: str) -> None:
    self.text += ch

  def backspace(self) -> None:
    if self.text:
      self.text = self.text[:-1]

  @property
  def is_valid(self) -> bool:
    return len(self.text) >= self.minimum_length

  @property
  def candidate_char(self) -> str:
    if self._kb_active and self.closest_key is not None and self.closest_key.kind == "char":
      return self.closest_key.char
    return ""

  @property
  def is_dismissing(self) -> bool:
    return self._dragging_down or self._playing_dismiss_animation

  @property
  def is_interacting(self) -> bool:
    return self._kb_active or self._drag_start_pos is not None or self._backspace_held_time is not None

  def _find_closest_key(self, lx: float, ly: float) -> KeyState | None:
    best_key: KeyState | None = None
    best_dist = float("inf")
    cur_key = self.closest_key
    cur_dist: float | None = None
    for row in self.current_keys:
      for key in row:
        dist = abs(key.orig_x - lx) + abs(key.orig_y - ly)
        if cur_key is not None and key is cur_key:
          cur_dist = dist
        if dist < best_dist:
          best_key = key
          best_dist = dist
    if cur_key is not None and cur_dist is not None and best_key is not cur_key:
      if best_dist >= cur_dist - self.KEY_DRAG_HYSTERESIS:
        return cur_key
    return best_key

  def _commit_key(self, now: float) -> None:
    key = self.closest_key
    if key is not None:
      if key is self._caps_key:
        self._set_uppercase(True)
      elif key in (self._123_key, self._123_key2):
        self._set_keys(self._special_keys)
      elif key is self._abc_key:
        self._set_uppercase(False)
      elif key is self._super_special_key:
        self._set_keys(self._super_special_keys)
      else:
        self.text += key.char
        if self.caps_state == CapsState.UPPER:
          self._set_uppercase(False)
        if key.char in self._auto_return_to_letters and self.current_keys in (self._special_keys, self._super_special_keys):
          self._set_uppercase(False)

    elapsed = now - (self._selected_key_t or now)
    self._unselect_key_t = now + self.KEY_MIN_ANIMATION_TIME if elapsed < self.KEY_MIN_ANIMATION_TIME else now

  def _lay_out_keys(self, dt: float) -> None:
    bg_x = (self.SCREEN_W - self.KB_W) / 2.0
    for r_idx, row in enumerate(self.current_keys):
      pad = self.KEYBOARD_ROW_PADDING[r_idx]
      step_y = (self.KB_H - 2.0 * self.KEYBOARD_COLUMN_PADDING) / (len(self.current_keys) - 1)
      for k_idx, key in enumerate(row):
        kx = bg_x + pad + k_idx * ((self.KB_W - 2.0 * pad) / (len(row) - 1))
        ky = self.KB_Y + self.KEYBOARD_COLUMN_PADDING + r_idx * step_y

        if self.closest_key is None:
          size = self.CHAR_FONT_SIZE
          alpha = 1.0
        elif key is self.closest_key:
          ky = max(ky - 120.0, 40.0)
          kx += _interp(kx, 0.0, self.SCREEN_W, 100.0, -100.0)
          size = self.SELECTED_CHAR_FONT_SIZE
          alpha = 1.0
        else:
          dx = key.orig_x - self.closest_key.orig_x
          dy = key.orig_y - self.closest_key.orig_y
          dist = _fast_euclidean_distance(dx, dy)
          inv = 1.0 / (dist or 1.0)
          push = _interp(dist, 0.0, 250.0, 20.0, 0.0)
          kx += dx * inv * push
          ky += dy * inv * push
          size = _interp(dist, 0.0, 150.0, self.CHAR_NEAR_FONT_SIZE, self.CHAR_FONT_SIZE)
          alpha = _interp(dist, 0.0, 100.0, 1.0, 0.35)

        key.set_target(kx, ky, size, alpha, dt, smooth=True)

  def update(
    self,
    pointer_x: float,
    pointer_y: float,
    pressed: bool,
    pointer_down: bool,
    dt: float,
    now: float,
  ) -> str | None:
    """Advance keyboard dialog state in logical 536x240 coords. Returns 'confirmed', 'dismissed', or None."""
    step_dt = min(0.05, max(1.0 / 120.0, float(dt)))
    released = (self._prev_down and not pointer_down) or (pressed and not pointer_down)
    confirmed_now = False

    in_enter_rect = 0.0 <= pointer_x <= self.TEXT_X and 0.0 <= pointer_y <= self.KB_Y
    in_bs_rect = (self.SCREEN_W - self.TEXT_X) <= pointer_x <= self.SCREEN_W and 0.0 <= pointer_y <= self.KB_Y

    if not self._playing_dismiss_animation:
      if pressed:
        self.y_rc = 0.04
        if pointer_y < self.SCREEN_H * self.BACK_TOUCH_AREA_PERCENTAGE:
          self._drag_start_pos = (pointer_x, pointer_y)

        if pointer_y > self.KB_Y:
          if self._kb_active:
            self._commit_key(now)
          self.closest_key = None
          self._selected_key_t = None
          self._unselect_key_t = None
          self._kb_active = True
        elif in_enter_rect and self.is_valid:
          self._enter_armed = True
        elif in_bs_rect and self.text:
          self.backspace()
          self._backspace_held_time = now
          self._last_backspace_repeat = now

      if pointer_down:
        if self._drag_start_pos is not None:
          dx = pointer_x - self._drag_start_pos[0]
          dy = pointer_y - self._drag_start_pos[1]
          horiz_block = abs(dx) > self.BLOCK_SWIPE_AWAY_THRESHOLD
          up_block = dy < -self.BLOCK_SWIPE_AWAY_THRESHOLD
          if not (horiz_block or up_block):
            if dy > self.START_DISMISSING_THRESHOLD:
              self._dragging_down = True
              self._kb_active = False
              self._enter_armed = False
              self._backspace_held_time = None
              self.closest_key = None
          elif not self._dragging_down:
            self._drag_start_pos = None

        if self._kb_active and not self.is_dismissing:
          if pointer_y <= self.KB_Y:
            self.closest_key = None
          else:
            self.closest_key = self._find_closest_key(pointer_x, pointer_y)
            if self._selected_key_t is None and self.closest_key is not None:
              self._selected_key_t = now

        if self._backspace_held_time is not None and not self.is_dismissing:
          if not in_bs_rect:
            self._backspace_held_time = None
          elif (now - self._backspace_held_time) > self.BACKSPACE_HOLD_DELAY:
            while (now - self._last_backspace_repeat) >= self.BACKSPACE_INTERVAL:
              self.backspace()
              self._last_backspace_repeat += self.BACKSPACE_INTERVAL

      if released:
        self.y_rc = 0.1
        swiped_away = False
        if self._drag_start_pos is not None:
          if (pointer_y - self._drag_start_pos[1]) > self.SWIPE_AWAY_THRESHOLD:
            swiped_away = True
            self._playing_dismiss_animation = True
            self._kb_active = False
            self._enter_armed = False
            self._backspace_held_time = None
            self.closest_key = None
          self._drag_start_pos = None
          self._dragging_down = False

        if not swiped_away and self._kb_active:
          self._kb_active = False
          self._commit_key(now)
        elif not swiped_away and self._enter_armed and in_enter_rect and self.is_valid:
          confirmed_now = True

        self._enter_armed = False
        self._backspace_held_time = None

    self._prev_down = pointer_down and not released

    if confirmed_now:
      self.close_immediately()
      return "confirmed"

    if self._unselect_key_t is not None and now >= self._unselect_key_t and not self._kb_active:
      self.closest_key = None
      self._unselect_key_t = None
      self._selected_key_t = None

    # Update filters
    bg_target = 1.0307692307692307 if self.closest_key is not None else 1.0
    self.bg_scale, self.bg_scale_vel = _bounce(self.bg_scale, self.bg_scale_vel, bg_target, 0.1 * ANIMATION_SCALE, step_dt)
    self.selected_key_alpha = _first_order(
      self.selected_key_alpha, 1.0 if self.closest_key is not None else 0.0, 0.075 * ANIMATION_SCALE, step_dt
    )
    self.enter_alpha = _first_order(self.enter_alpha, 255.0 if self.is_valid else 0.0, 0.05, step_dt)
    self.backspace_alpha = _first_order(self.backspace_alpha, 255.0 if self.text else 0.0, 0.05, step_dt)

    self._lay_out_keys(step_dt)

    # Dialog vertical bounce
    target_y = 0.0
    if self._drag_start_pos is not None:
      raw_y = max(0.0, pointer_y - self._drag_start_pos[1])
      target_y = raw_y / 2.0 if raw_y < self.SWIPE_AWAY_THRESHOLD else raw_y
    if self._playing_dismiss_animation:
      target_y = self.SCREEN_H + self.DISMISS_PUSH_OFFSET
    self.y_pos, self.y_vel = _bounce(self.y_pos, self.y_vel, target_y, self.y_rc, step_dt, bounce=1.0)
    if target_y == 0.0 and abs(self.y_pos) < 1.0 and abs(self.y_vel) < 0.5:
      self.y_pos = 0.0
      self.y_vel = 0.0
    if self._playing_dismiss_animation and self.y_pos > self.SCREEN_H + self.DISMISS_PUSH_OFFSET - 10.0:
      self.close_immediately()
      return "dismissed"

    # NavBar animation
    if self._dragging_down:
      self.nav_bar_target_alpha = 1.0
      self.nav_bar_fade_time = now
    elif (now - self.nav_bar_fade_time) > self.NAV_BAR_FADE_AFTER:
      self.nav_bar_target_alpha = 0.0
    self.nav_bar_alpha = _first_order(self.nav_bar_alpha, self.nav_bar_target_alpha, 0.1, step_dt)

    if self._drag_start_pos is not None or self._playing_dismiss_animation:
      self.nav_bar_y = self.NAV_BAR_MARGIN + self.y_pos
    elif (now - self.nav_bar_show_time) < 0.4:
      self.nav_bar_y = -(self.NAV_BAR_MARGIN + self.NAV_BAR_HEIGHT)
    else:
      self.nav_bar_y = _first_order(self.nav_bar_y, self.NAV_BAR_MARGIN, 0.1, step_dt)

    return None


def load_png_texture(path: Path) -> rl.Texture | None:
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


def load_keyboard_textures() -> dict[str, rl.Texture]:
  """Load all openpilot mici keyboard PNG textures."""
  repo_root = Path(__file__).resolve().parents[2]
  kb_dir = repo_root / "openpilot" / "selfdrive" / "assets" / "icons_mici" / "settings" / "keyboard"
  spec = {
    "bg": kb_dir / "keyboard_background.png",
    "space": kb_dir / "space.png",
    "caps_lower": kb_dir / "caps_lower.png",
    "caps_upper": kb_dir / "caps_upper.png",
    "caps_lock": kb_dir / "caps_lock.png",
    "enter": kb_dir / "enter.png",
    "enter_disabled": kb_dir / "enter_disabled.png",
    "backspace": kb_dir / "backspace.png",
  }
  textures: dict[str, rl.Texture] = {}
  for key, path in spec.items():
    tex = load_png_texture(path)
    if tex is not None:
      textures[key] = tex
  return textures


def unload_keyboard_textures(textures: dict[str, rl.Texture]) -> None:
  for tex in textures.values():
    try:
      rl.unload_texture(tex)
    except Exception:
      pass
  textures.clear()


def _draw_key(
  key: KeyState,
  textures: dict[str, rl.Texture],
  font_semibold: rl.Font,
  font_bold: rl.Font,
  scale: float,
  y_off: float,
  measure_fn: Callable[[rl.Font, str, float, float], tuple[float, float]],
) -> None:
  alpha = max(0, min(255, int(255.0 * key.alpha)))
  color = rl.Color(255, 255, 255, alpha)
  kx = key.x * scale
  ky = y_off + key.y * scale

  if key.kind == "icon":
    tex = textures.get(key.icon_key)
    if tex is None or tex.width <= 0 or tex.height <= 0:
      return
    k_scale = _interp(key.size, MiciInputState.CHAR_FONT_SIZE, MiciInputState.CHAR_NEAR_FONT_SIZE, 1.0, 1.5)
    dw = key.icon_size[0] * k_scale * scale
    dh = key.icon_size[1] * k_scale * scale
    dx = kx - dw / 2.0
    dy = ky if key.vertical_align == "bottom" else ky - dh / 2.0
    rl.draw_texture_pro(
      tex,
      rl.Rectangle(0, 0, float(tex.width), float(tex.height)),
      rl.Rectangle(dx, dy, dw, dh),
      rl.Vector2(0, 0),
      0.0,
      color,
    )
    return

  font = font_bold if key.kind == "small" else font_semibold
  font_sz = max(1.0, key.size * scale)
  tw, th = measure_fn(font, key.char, font_sz, 0.0)
  rl.draw_text_ex(font, key.char, rl.Vector2(kx - tw / 2.0, ky - th / 2.0), font_sz, 0.0, color)


def render_mici_input_dialog(
  state: MiciInputState,
  textures: dict[str, rl.Texture],
  font_regular: rl.Font,
  font_semibold: rl.Font,
  font_bold: rl.Font,
  width: int,
  height: int,
  scale: float,
  measure_fn: Callable[[rl.Font, str, float, float], tuple[float, float]],
  now: float,
) -> None:
  """Render the full-screen openpilot mici BigInputDialog + MiciKeyboard."""
  y_off = state.y_pos * scale

  if state.y_pos != 0.0:
    dim_alpha = int(200 * max(0.0, min(1.0, 1.0 - state.y_pos / state.SCREEN_H)))
    rl.draw_rectangle(0, 0, width, height, rl.Color(0, 0, 0, dim_alpha))

  rl.draw_rectangle(0, int(y_off), width, int(height + 20.0 * scale), rl.Color(0, 0, 0, 255))

  # Top input field
  text = state.text
  cand = state.candidate_char
  font_sz = state.TEXT_INPUT_SIZE * scale
  shown_for_measure = (text + cand) if (text or cand) else state.hint
  tw, th = measure_fn(font_regular, shown_for_measure, font_sz, 0.0)
  text_x = state.TEXT_X * scale
  field_w = state.TEXT_FIELD_W * scale
  text_y = y_off + (state.PADDING - 5.0) * scale

  draw_x = text_x
  if tw > field_w:
    draw_x -= tw - field_w

  rl.begin_scissor_mode(int(text_x), int(text_y), max(1, int(field_w)), max(1, int(th + 4.0 * scale)))
  if text:
    rl.draw_text_ex(font_regular, text, rl.Vector2(draw_x, text_y), font_sz, 0.0, rl.WHITE)
  if cand:
    cand_w, _ = measure_fn(font_regular, cand, font_sz, 0.0)
    cand_x = min(draw_x + tw, text_x + field_w) - cand_w
    rl.draw_text_ex(font_regular, cand, rl.Vector2(cand_x, text_y), font_sz, 0.0, rl.Color(255, 255, 255, 128))
  if not text and not cand and state.hint:
    rl.draw_text_ex(font_regular, state.hint, rl.Vector2(text_x, text_y), font_sz, 0.0, rl.Color(255, 255, 255, 90))
  rl.end_scissor_mode()

  if tw > field_w:
    fade_w = 80.0 * scale
    rl.draw_rectangle_gradient_ex(
      rl.Rectangle(text_x, text_y, fade_w, th),
      rl.BLACK,
      rl.BLACK,
      rl.BLANK,
      rl.BLANK,
    )

  # Blinking cursor
  blink_alpha = int(255 * ((math.sin(now * 6.0) + 1.0) / 2.0))
  if text:
    cur_x = min(draw_x + tw + 3.0 * scale, text_x + field_w)
  else:
    cur_x = text_x - 6.0 * scale
  rl.draw_rectangle_rounded(
    rl.Rectangle(cur_x, text_y, max(1.5, 4.0 * scale), th),
    1.0,
    4,
    rl.Color(255, 255, 255, blink_alpha),
  )

  # Top-left Enter / disabled Enter icons with crossfade
  ent_a = max(0, min(255, int(state.enter_alpha)))
  ent_dst = rl.Rectangle(
    (state.PADDING / 2.0) * scale,
    y_off,
    state.ENTER_W * scale,
    state.ENTER_H * scale,
  )
  ent_tex = textures.get("enter")
  if ent_tex is not None and ent_a > 0:
    rl.draw_texture_pro(
      ent_tex,
      rl.Rectangle(0, 0, float(ent_tex.width), float(ent_tex.height)),
      ent_dst,
      rl.Vector2(0, 0),
      0.0,
      rl.Color(255, 255, 255, ent_a),
    )
  ent_dis_tex = textures.get("enter_disabled")
  if ent_dis_tex is not None and (255 - ent_a) > 0:
    rl.draw_texture_pro(
      ent_dis_tex,
      rl.Rectangle(0, 0, float(ent_dis_tex.width), float(ent_dis_tex.height)),
      ent_dst,
      rl.Vector2(0, 0),
      0.0,
      rl.Color(255, 255, 255, 255 - ent_a),
    )

  # Top-right Backspace icon with fade
  bs_a = max(0, min(255, int(state.backspace_alpha)))
  bs_tex = textures.get("backspace")
  if bs_tex is not None and bs_a > 1:
    bs_dst = rl.Rectangle(
      (state.SCREEN_W - state.BACKSPACE_W - 27.0) * scale,
      y_off + 14.0 * scale,
      state.BACKSPACE_W * scale,
      state.BACKSPACE_H * scale,
    )
    rl.draw_texture_pro(
      bs_tex,
      rl.Rectangle(0, 0, float(bs_tex.width), float(bs_tex.height)),
      bs_dst,
      rl.Vector2(0, 0),
      0.0,
      rl.Color(255, 255, 255, bs_a),
    )

  # Keyboard background PNG with subtle scale animation when pressing
  bg_tex = textures.get("bg")
  kb_w = state.KB_W * state.bg_scale * scale
  kb_h = state.KB_H * scale
  kb_x = (width - kb_w) / 2.0
  kb_y = y_off + state.KB_Y * scale
  if bg_tex is not None and bg_tex.width > 0 and bg_tex.height > 0:
    rl.draw_texture_pro(
      bg_tex,
      rl.Rectangle(0, 0, float(bg_tex.width), float(bg_tex.height)),
      rl.Rectangle(kb_x, kb_y, kb_w, kb_h),
      rl.Vector2(0, 0),
      0.0,
      rl.WHITE,
    )
  else:
    rl.draw_rectangle_rounded(rl.Rectangle(kb_x, kb_y, kb_w, kb_h), 0.16, 12, rl.Color(24, 24, 28, 255))

  # Render non-selected keys first
  selected = state.closest_key
  for row in state.current_keys:
    for key in row:
      if key is selected:
        continue
      _draw_key(key, textures, font_semibold, font_bold, scale, y_off, measure_fn)

  # Radial black halo + selected key on top
  if selected is not None:
    halo_alpha = max(0, min(255, int(state.selected_key_alpha * 225.0)))
    rl.draw_circle_gradient(
      rl.Vector2(selected.x * scale, y_off + selected.y * scale),
      state.SELECTED_CHAR_FONT_SIZE * scale,
      rl.Color(0, 0, 0, halo_alpha),
      rl.BLANK,
    )
    _draw_key(selected, textures, font_semibold, font_bold, scale, y_off, measure_fn)

  # Top white NavBar pill
  if state.nav_bar_alpha > 0.01:
    bar_w = state.NAV_BAR_WIDTH * scale
    bar_h = state.NAV_BAR_HEIGHT * scale
    bar_rect = rl.Rectangle((width - bar_w) / 2.0, state.nav_bar_y * scale, bar_w, bar_h)
    rl.draw_rectangle_rounded(bar_rect, 1.0, 6, rl.Color(255, 255, 255, int(255 * 0.9 * state.nav_bar_alpha)))
    rl.draw_rectangle_rounded_lines_ex(
      bar_rect, 1.0, 6, max(1.0, 2.0 * scale), rl.Color(0, 0, 0, int(255 * 0.3 * state.nav_bar_alpha))
    )
