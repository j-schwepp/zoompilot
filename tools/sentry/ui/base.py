"""Base Screen abstraction and normalized per-frame input bundle."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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
