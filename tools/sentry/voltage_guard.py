"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Low-voltage supply guard for clean auto-shutdown when an external LiFePO4 pack drops out.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("sentry.voltage")

_PANDA_RESET_LOCK = threading.Lock()
_LAST_PANDA_RESET_AT = 0.0
_PANDA_RESET_COOLDOWN_SEC = 300.0


@dataclass(frozen=True)
class VoltageStatus:
  voltage_v: float | None
  is_low: bool
  low_elapsed_sec: float
  remaining_sec: float | None
  should_shutdown: bool


def _read_panda_voltage_v() -> float | None:
  try:
    from panda import Panda  # type: ignore[import-not-found]
    with Panda(claim=False, disable_checks=False, cli=False) as p:
      health = p.health()
      mv = float(health.get("voltage", 0) or 0)
      if mv > 0:
        return mv / 1000.0
  except Exception as exc:
    log.debug("Panda voltage read unavailable: %s", exc)
  return None


def maybe_reset_internal_panda(
  reason: str = "restore voltage readout",
  stop_event: threading.Event | None = None,
) -> bool:
  """Rate-limited reset of the internal STM32 Panda (shared cooldown across callers)."""
  global _LAST_PANDA_RESET_AT
  now = time.monotonic()
  do_reset = False
  with _PANDA_RESET_LOCK:
    if _LAST_PANDA_RESET_AT == 0.0 or (now - _LAST_PANDA_RESET_AT) >= _PANDA_RESET_COOLDOWN_SEC:
      _LAST_PANDA_RESET_AT = now
      do_reset = True

  if not do_reset:
    return False

  try:
    from openpilot.common.hardware import HARDWARE  # type: ignore[import-not-found]
    log.warning("Internal Panda unresponsive on SPI; resetting internal Panda to %s", reason)
    HARDWARE.reset_internal_panda()
    if stop_event is not None:
      stop_event.wait(1.0)
    else:
      time.sleep(1.0)
    return True
  except Exception as exc:
    log.debug("Internal Panda reset unavailable: %s", exc)
    return False


def read_supply_voltage_v(
  mock: bool,
  mock_voltage_v: float = 13.4,
  *,
  allow_panda: bool = True,
) -> float | None:
  """Read external 12V supply voltage in Volts (Comma 4 internal Panda, INA231 fallback)."""
  if mock:
    return float(mock_voltage_v)

  # Comma 4 (mici) has no INA231; read millivolts from internal Panda without
  # disabling power-save mode or blocking on CLI selection.
  if allow_panda:
    v = _read_panda_voltage_v()
    if v is not None:
      return v

  # Fallback for Comma 3/3X hardware with INA231.
  try:
    from openpilot.common.hardware import HARDWARE  # type: ignore[import-not-found]
    mv = float(HARDWARE.get_voltage())
    if mv > 0:
      return mv / 1000.0
  except Exception as exc:
    log.debug("Hardware INA231 voltage read unavailable: %s", exc)

  # On Comma 4 in Sentry Mode, pandad does not run at boot so the internal STM32
  # Panda may never have been reset (or may go silent on SPI). Attempt a
  # rate-limited reset once per cooldown window.
  if allow_panda and maybe_reset_internal_panda("restore voltage readout"):
    return _read_panda_voltage_v()

  return None


class VoltageGuard:
  """Triggers clean shutdown when supply voltage stays below threshold for sustain_sec."""

  def __init__(self, cfg: dict[str, Any], start_time: float | None = None):
    self._lock = threading.Lock()
    self.start_time = time.monotonic() if start_time is None else start_time
    self.low_since: float | None = None
    self.enabled = True
    self.min_voltage_v = 12.8
    self.sustain_sec = 120.0
    self.startup_grace_sec = 30.0
    self.ignore_below_v = 6.0
    self.update_config(cfg)

  def update_config(self, cfg: dict[str, Any]) -> None:
    with self._lock:
      self.enabled = bool(cfg.get("enabled", True))
      self.min_voltage_v = float(cfg.get("min_voltage_v", 12.8))
      self.sustain_sec = max(1.0, float(cfg.get("sustain_sec", 120)))
      self.startup_grace_sec = max(0.0, float(cfg.get("startup_grace_sec", 30)))
      self.ignore_below_v = max(0.0, float(cfg.get("ignore_below_v", 6.0)))

  def update(self, voltage_v: float | None, now: float | None = None) -> VoltageStatus:
    ts = time.monotonic() if now is None else now
    with self._lock:
      if not self.enabled or voltage_v is None or voltage_v < self.ignore_below_v:
        self.low_since = None
        return VoltageStatus(
          voltage_v=voltage_v,
          is_low=False,
          low_elapsed_sec=0.0,
          remaining_sec=None,
          should_shutdown=False,
        )

      if (ts - self.start_time) < self.startup_grace_sec:
        self.low_since = None
        return VoltageStatus(
          voltage_v=voltage_v,
          is_low=(voltage_v < self.min_voltage_v),
          low_elapsed_sec=0.0,
          remaining_sec=None,
          should_shutdown=False,
        )

      if voltage_v < self.min_voltage_v:
        if self.low_since is None:
          self.low_since = ts
          log.warning(
            "Supply voltage %.2fV dropped below %.2fV (shutdown in %.0fs if sustained)",
            voltage_v,
            self.min_voltage_v,
            self.sustain_sec,
          )
        elapsed = max(0.0, ts - self.low_since)
        remaining = max(0.0, self.sustain_sec - elapsed)
        return VoltageStatus(
          voltage_v=voltage_v,
          is_low=True,
          low_elapsed_sec=elapsed,
          remaining_sec=remaining,
          should_shutdown=(elapsed >= self.sustain_sec),
        )

      if self.low_since is not None:
        log.info("Supply voltage recovered to %.2fV (>= %.2fV); canceling shutdown timer", voltage_v, self.min_voltage_v)
        self.low_since = None

      return VoltageStatus(
        voltage_v=voltage_v,
        is_low=False,
        low_elapsed_sec=0.0,
        remaining_sec=None,
        should_shutdown=False,
      )
