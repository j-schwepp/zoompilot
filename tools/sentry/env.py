"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Environment detection, configurable paths, flag state, and mode transitions.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("sentry.env")

TRANSITION_EXIT_CODE = 42


def _detect_hardware_pc() -> bool:
  try:
    from openpilot.common.hardware import PC  # type: ignore[import-not-found]
    return bool(PC)
  except Exception:
    return not os.path.isfile("/AGNOS")


def is_mock_mode(cli_mock: bool = False) -> bool:
  """Return True when running in PC/WSL/mock mode instead of AGNOS hardware."""
  if cli_mock:
    return True
  if os.environ.get("SENTRY_MOCK") == "1":
    return True
  if os.environ.get("PC") == "1":
    return True
  return _detect_hardware_pc()


def get_flag_path(mock: bool | None = None, override: str | None = None) -> Path:
  """Resolve SENTRY_FLAG_PATH."""
  if override:
    return Path(override).expanduser()
  env_val = os.environ.get("SENTRY_FLAG_PATH")
  if env_val:
    return Path(env_val).expanduser()
  use_mock = is_mock_mode() if mock is None else mock
  if use_mock:
    return Path.home() / ".comma" / "sentry_mode"
  return Path("/data/sentry_mode")


def get_data_dir(mock: bool | None = None, override: str | None = None) -> Path:
  """Resolve SENTRY_DATA_DIR."""
  if override:
    return Path(override).expanduser()
  env_val = os.environ.get("SENTRY_DATA_DIR")
  if env_val:
    return Path(env_val).expanduser()
  use_mock = is_mock_mode() if mock is None else mock
  if use_mock:
    return Path.home() / ".comma" / "sentry"
  return Path("/data/sentry")


def is_sentry_enabled(flag_path: Path | None = None) -> bool:
  """Return True if the Sentry Mode flag file exists."""
  path = flag_path if flag_path is not None else get_flag_path()
  return path.is_file()


def enable_sentry_flag(flag_path: Path | None = None) -> Path:
  """Atomically create the Sentry Mode flag file."""
  path = flag_path if flag_path is not None else get_flag_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  payload = f"enabled_at={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
  fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".sentry_flag_")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(payload)
      f.flush()
      try:
        os.fsync(f.fileno())
      except OSError:
        pass
    os.replace(tmp_name, path)
  except Exception:
    try:
      os.unlink(tmp_name)
    except OSError:
      pass
    raise
  log.info("Enabled Sentry flag at %s", path)
  return path


def disable_sentry_flag(flag_path: Path | None = None) -> None:
  """Remove the Sentry Mode flag file if present."""
  path = flag_path if flag_path is not None else get_flag_path()
  path.unlink(missing_ok=True)
  log.info("Disabled Sentry flag at %s", path)


def trigger_transition(mock: bool, close_ui_fn: Callable[[], None] | None = None) -> None:
  """Exit to swap modes on PC/WSL (exit 42), or reboot on AGNOS."""
  if close_ui_fn is not None:
    try:
      close_ui_fn()
    except Exception as exc:
      log.warning("Error closing UI before transition: %s", exc)

  if mock:
    log.info("Mock/PC mode transition: exiting with code %d", TRANSITION_EXIT_CODE)
    sys.exit(TRANSITION_EXIT_CODE)

  log.info("AGNOS transition: invoking sudo reboot")
  try:
    subprocess.run(["sudo", "-n", "reboot"], timeout=10, check=False)
  except (OSError, subprocess.SubprocessError) as exc:
    log.warning("sudo reboot failed or timed out: %s", exc)
  sys.exit(0)
