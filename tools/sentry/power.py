"""
Copyright (c) 2026-, j-schwepp.

This file is part of zoompilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Best-effort AGNOS power tuning, backlight/bl_power control, IR LEDs, and network status.
"""

from __future__ import annotations

import logging
import math
import os
import shlex
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("sentry.power")

CELLULAR_IFACES = ("ppp0", "wwan0", "rmnet_data0")
CELLULAR_SAFE_MTU = 1400


def _collect_cellular_mtu_ops(
  target_mtu: int = CELLULAR_SAFE_MTU,
  *,
  net_root: Path = Path("/sys/class/net"),
  tcp_mtu_probing_path: Path = Path("/proc/sys/net/ipv4/tcp_mtu_probing"),
) -> list[tuple[str, Path, tuple[str, ...]]]:
  """Collect sysfs/sysctl ops to clamp cellular MTU and enable TCP MTU probing."""
  ops: list[tuple[str, Path, tuple[str, ...]]] = []
  if _safe_exists(tcp_mtu_probing_path):
    try:
      cur_probing = tcp_mtu_probing_path.read_text(encoding="utf-8").strip()
    except OSError:
      cur_probing = ""
    if cur_probing not in ("1", "2"):
      ops.append(("tcp_mtu_probing", tcp_mtu_probing_path, ("1",)))

  for iface in CELLULAR_IFACES:
    mtu_path = net_root / iface / "mtu"
    if _safe_exists(mtu_path):
      try:
        cur_mtu = int(mtu_path.read_text(encoding="utf-8").strip())
      except (OSError, ValueError):
        continue
      if cur_mtu > target_mtu:
        ops.append((f"mtu_{iface}", mtu_path, (str(target_mtu),)))

  return ops


def tune_cellular_mtu(
  mock: bool = False,
  target_mtu: int = CELLULAR_SAFE_MTU,
  *,
  net_root: Path = Path("/sys/class/net"),
  tcp_mtu_probing_path: Path = Path("/proc/sys/net/ipv4/tcp_mtu_probing"),
) -> dict[str, str]:
  """Clamp cellular interface MTU and enable TCP MTU probing to prevent LTE PMTU blackholes."""
  if mock:
    return {"tcp_mtu_probing": "skipped (mock)"}

  ops = _collect_cellular_mtu_ops(
    target_mtu=target_mtu,
    net_root=net_root,
    tcp_mtu_probing_path=tcp_mtu_probing_path,
  )
  if not ops:
    return {}

  res = _batch_write_sysfs(ops)
  log.info("Applied cellular MTU tuning: %s", res)
  return res


def _safe_exists(path: Path) -> bool:
  """Return True if path exists, catching PermissionError/OSError."""
  try:
    return path.exists()
  except OSError:
    return False


def _safe_is_dir(path: Path) -> bool:
  """Return True if path is a directory, catching PermissionError/OSError."""
  try:
    return path.is_dir()
  except OSError:
    return False


def _write_sysfs(path: Path, value: str, use_sudo: bool = False) -> bool:
  """Write a sysfs/debugfs value directly, falling back to `sudo -n tee` when needed."""
  payload = f"{value}\n"
  try:
    path.write_text(payload, encoding="utf-8")
    return True
  except OSError as exc:
    if not use_sudo:
      log.debug("sysfs write skipped for %s: %s", path, exc)
      return False
  try:
    res = subprocess.run(
      ["sudo", "-n", "tee", str(path)],
      input=payload,
      text=True,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=5,
      check=False,
    )
    return res.returncode == 0
  except Exception as exc:
    log.debug("sudo sysfs write skipped for %s: %s", path, exc)
    return False


def _batch_write_sysfs(ops: list[tuple[str, Path, tuple[str, ...]]]) -> dict[str, str]:
  """Try direct writes first, then execute all remaining root-only writes in one sudo call."""
  results: dict[str, str] = {}
  pending: list[tuple[str, Path, tuple[str, ...]]] = []

  for key, path, candidates in ops:
    wrote = ""
    try:
      if path.exists():
        for cand in candidates:
          try:
            path.write_text(f"{cand}\n", encoding="utf-8")
            wrote = cand
            break
          except OSError:
            continue
        results[key] = wrote if wrote else "warn"
        if wrote:
          continue
      else:
        results[key] = "n/a"
        continue
    except PermissionError:
      pending.append((key, path, candidates))
      continue
    except OSError:
      results[key] = "n/a"
      continue
    pending.append((key, path, candidates))

  if not pending:
    return results

  lines = []
  for key, path, candidates in pending:
    q_path = shlex.quote(str(path))
    checks = " || ".join(f"(printf '%s\\n' {shlex.quote(c)} > {q_path} 2>/dev/null && echo {shlex.quote(key)}={shlex.quote(c)})" for c in candidates)
    lines.append(f"if [ -e {q_path} ]; then {checks} || echo {shlex.quote(key)}=warn; else echo {shlex.quote(key)}=n/a; fi")

  script = "\n".join(lines)
  try:
    res = subprocess.run(
      ["sudo", "-n", "sh", "-c", script],
      capture_output=True,
      text=True,
      timeout=10,
      check=False,
    )
    if res.returncode == 0 and res.stdout:
      for line in res.stdout.splitlines():
        if "=" in line:
          k, v = line.split("=", 1)
          results[k.strip()] = v.strip()
    else:
      for key, _path, _cands in pending:
        results[key] = "n/a" if res.returncode != 0 else results.get(key, "warn")
  except Exception as exc:
    log.debug("batched sudo sysfs write skipped: %s", exc)
    for key, _path, _cands in pending:
      results[key] = "warn"

  return results


def _iface_has_ipv4(iface_name: str) -> bool:
  """Check IPv4 assignment in-process via SIOCGIFADDR without forking `ip`."""
  try:
    import fcntl  # type: ignore[import-not-found]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
      ifreq = struct.pack("256s", iface_name.encode("utf-8")[:15])
      fcntl.ioctl(sock.fileno(), 0x8915, ifreq)  # SIOCGIFADDR
    return True
  except Exception:
    return False


def set_wifi_enabled(enabled: bool, mock: bool) -> bool:
  """Toggle AGNOS Wi-Fi radio best-effort; strict no-op in mock/PC mode."""
  if mock:
    return True
  state = "on" if enabled else "off"
  try:
    res = subprocess.run(
      ["nmcli", "radio", "wifi", state],
      capture_output=True,
      text=True,
      timeout=10,
      check=False,
    )
    return res.returncode == 0
  except Exception as exc:
    log.warning("Wi-Fi toggle (%s) skipped: %s", state, exc)
    return False


def shutdown_device(mock: bool) -> None:
  """Cleanly power off AGNOS on low supply voltage; strict no-op in mock/PC mode."""
  if mock:
    log.info("Mock mode: skipping sudo poweroff")
    return
  log.warning("Invoking sudo poweroff for clean low-voltage shutdown")
  try:
    subprocess.run(["sudo", "-n", "poweroff"], timeout=10, check=False)
  except (OSError, subprocess.SubprocessError) as exc:
    log.warning("sudo poweroff failed or timed out: %s", exc)


def play_armed_chime(volume: float = 0.6, sound_file: str = "engage.wav", mock: bool = False) -> bool:
  """Play openpilot's chime once when Sentry arms, restoring amp shutdown on 3/3X afterward."""
  import shutil
  import wave

  wav_path = Path(__file__).resolve().parents[2] / "openpilot" / "selfdrive" / "assets" / "sounds" / sound_file
  if not wav_path.is_file():
    log.warning("Armed chime asset not found: %s", wav_path)
    return False

  amp = None
  if not mock:
    try:
      from openpilot.common.hardware import HARDWARE  # type: ignore[import-not-found]
      amp = getattr(HARDWARE, "amplifier", None)
      if amp is not None:
        amp.set_global_shutdown(amp_disabled=False)
    except Exception as exc:
      log.debug("Audio amplifier wake skipped: %s", exc)
      amp = None

  gain = max(0.0, min(1.0, float(volume)))
  try:
    # 1. Preferred: sounddevice (openpilot's native audio stack on AGNOS)
    try:
      import numpy as np
      import sounddevice as sd  # type: ignore[import-not-found]
      if not mock:
        try:
          from openpilot.system import micd  # type: ignore[import-not-found]
          micd.patch_sounddevice(sd)
        except Exception:
          pass
      with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
      if sampwidth == 2:
        samples = (np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0) * gain
        if channels > 1:
          samples = samples.reshape((-1, channels))
        sd.play(samples, samplerate=rate, blocking=True)
        log.info("Played armed chime (%s) via sounddevice", wav_path.name)
        return True
    except Exception as exc:
      log.debug("sounddevice chime playback unavailable: %s", exc)

    # 2. Fallback: paplay / aplay CLI utilities
    for cmd_name, args in (("paplay", [str(wav_path)]), ("aplay", ["-q", str(wav_path)])):
      exe = shutil.which(cmd_name)
      if exe:
        res = subprocess.run([exe, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=False)
        if res.returncode == 0:
          log.info("Played armed chime (%s) via %s", wav_path.name, cmd_name)
          return True

    log.info("Armed chime skipped: no audio playback backend available")
    return False
  except Exception as exc:
    log.debug("Armed chime playback failed: %s", exc)
    return False
  finally:
    if amp is not None:
      try:
        amp.set_global_shutdown(amp_disabled=True)
      except Exception:
        pass


def disable_ir_leds(mock: bool) -> bool:
  """Turn off cabin IR LEDs at idle (matches HardwareComma.set_ir_power(0))."""
  if mock:
    return True
  ok_switch = _write_sysfs(Path("/sys/class/leds/led:switch_2/brightness"), "0", use_sudo=True)
  ok_torch = _write_sysfs(Path("/sys/class/leds/led:torch_2/brightness"), "0", use_sudo=True)
  return ok_switch or ok_torch


def apply_power_saving(power_cfg: dict[str, Any], mock: bool) -> dict[str, str]:
  """Apply safe AGNOS low-power tuning without affecting IMU, camerad, LTE, touch, or fan."""
  if mock:
    log.info("Power saving skipped in mock/PC mode")
    return {
      "wifi": "skipped (mock)",
      "bluetooth": "skipped (mock)",
      "cores": "skipped (mock)",
      "governor": "skipped (mock)",
      "gpu": "skipped (mock)",
      "devfreq": "skipped (mock)",
      "ir_leds": "skipped (mock)",
      "amp": "skipped (mock)",
      "vidc": "skipped (mock)",
      "cellular_mtu": "skipped (mock)",
    }

  status: dict[str, str] = {}

  # 1. Wi-Fi off (keep LTE wwan0 up)
  if power_cfg.get("disable_wifi", False):
    status["wifi"] = "off" if set_wifi_enabled(False, mock=False) else "warn"
  else:
    status["wifi"] = "unchanged"

  # 2. Bluetooth off
  if power_cfg.get("disable_bluetooth", True):
    try:
      res = subprocess.run(
        ["rfkill", "block", "bluetooth"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
      )
      status["bluetooth"] = "off" if res.returncode == 0 else f"warn ({res.returncode})"
    except Exception as exc:
      log.debug("Bluetooth disable skipped: %s", exc)
      status["bluetooth"] = "unavailable"
  else:
    status["bluetooth"] = "unchanged"

  # Collect all sysfs/debugfs tuning writes into a single batched sudo call.
  ops: list[tuple[str, Path, tuple[str, ...]]] = []

  # 3. Offline big CPU cluster (cpu4-cpu7); keep cpu0-cpu3 online for IMU, touch, UI, and camerad bursts
  if power_cfg.get("offline_big_cores", True):
    for cpu in (4, 5, 6, 7):
      ops.append((f"cpu{cpu}", Path(f"/sys/devices/system/cpu/cpu{cpu}/online"), ("0",)))

  # 4. Little cluster scaling governor
  governor = str(power_cfg.get("cpu_governor") or "").strip()
  if governor:
    ops.append(("gov_policy0", Path("/sys/devices/system/cpu/cpufreq/policy0/scaling_governor"), (governor,)))
    for cpu in (0, 1, 2, 3):
      ops.append((f"gov_cpu{cpu}", Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor"), (governor,)))

  # 5. GPU (kgsl-3d0) idle power collapse
  kgsl_root = Path("/sys/class/kgsl/kgsl-3d0")
  if _safe_is_dir(kgsl_root):
    ops.append(("gpu_bus", kgsl_root / "force_bus_on", ("0",)))
    ops.append(("gpu_clk", kgsl_root / "force_clk_on", ("0",)))
    ops.append(("gpu_rail", kgsl_root / "force_rail_on", ("0",)))
    ops.append(("gpu_idle", kgsl_root / "idle_timer", ("80",)))
    ops.append(("gpu_gov", kgsl_root / "devfreq" / "governor", ("msm-adreno-tz", "powersave")))

  # 6. Memory bus / DDR devfreq governors
  ops.append(("cpubw", Path("/sys/class/devfreq/soc:qcom,cpubw/governor"), ("powersave", "bw_hwmon")))
  ops.append(("ml0", Path("/sys/class/devfreq/soc:qcom,memlat-cpu0/governor"), ("powersave", "mem_latency")))
  ops.append(("ml4", Path("/sys/class/devfreq/soc:qcom,memlat-cpu4/governor"), ("powersave",)))

  # 7. IR LEDs off at idle
  ops.append(("ir_switch", Path("/sys/class/leds/led:switch_2/brightness"), ("0",)))
  ops.append(("ir_torch", Path("/sys/class/leds/led:torch_2/brightness"), ("0",)))

  # 9. Re-enable video codec dynamic clock scaling (/sys/kernel/debug is root-only on AGNOS)
  ops.append(("vidc", Path("/sys/kernel/debug/msm_vidc/clock_scaling"), ("Y",)))

  # 10. Clamp cellular MTU and enable tcp_mtu_probing in the same batched sudo call
  mtu_ops = _collect_cellular_mtu_ops()
  ops.extend(mtu_ops)

  batched = _batch_write_sysfs(ops)

  if power_cfg.get("offline_big_cores", True):
    offlined = sum(1 for cpu in (4, 5, 6, 7) if batched.get(f"cpu{cpu}") == "0")
    status["cores"] = f"offlined {offlined}/4"
  else:
    status["cores"] = "unchanged"

  if governor:
    set_count = sum(1 for k in ("gov_policy0", "gov_cpu0", "gov_cpu1", "gov_cpu2", "gov_cpu3") if batched.get(k) == governor)
    status["governor"] = f"{governor} ({set_count})"
  else:
    status["governor"] = "unchanged"

  if _safe_is_dir(kgsl_root):
    collapse = int(batched.get("gpu_bus") == "0" and batched.get("gpu_clk") == "0" and batched.get("gpu_rail") == "0")
    status["gpu"] = f"collapse={collapse} gov={batched.get('gpu_gov', 'n/a')}"
  else:
    status["gpu"] = "n/a"

  status["devfreq"] = f"cpubw={batched.get('cpubw', 'n/a')} ml0={batched.get('ml0', 'n/a')} ml4={batched.get('ml4', 'n/a')}"
  status["ir_leds"] = "off" if (batched.get("ir_switch") == "0" or batched.get("ir_torch") == "0") else "n/a"

  # 8. Audio amplifier shutdown (comma 3/3X; None on comma 4)
  try:
    from openpilot.common.hardware import HARDWARE  # type: ignore[import-not-found]
    amp = getattr(HARDWARE, "amplifier", None)
    if amp is not None:
      amp.set_global_shutdown(amp_disabled=True)
      status["amp"] = "off"
    else:
      status["amp"] = "none"
  except Exception as exc:
    log.debug("Audio amplifier shutdown skipped: %s", exc)
    status["amp"] = "n/a"

  status["vidc"] = "auto" if batched.get("vidc") == "Y" else batched.get("vidc", "n/a")

  mtu_keys = [k for k, _p, _c in mtu_ops]
  status["cellular_mtu"] = ",".join(f"{k}={batched.get(k, 'n/a')}" for k in mtu_keys) if mtu_keys else "ok"

  log.info("Applied power settings: %s", status)
  return status


class BacklightController:
  """Display power controller using both brightness and bl_power (FB_BLANK_POWERDOWN=4)."""

  def __init__(self, mock: bool, backlight_root: Path | None = None):
    self.mock = mock
    self.is_asleep = False
    self._brightness_path: Path | None = None
    self._bl_power_path: Path | None = None
    self._saved_brightness: int | None = None

    if not self.mock:
      root = backlight_root if backlight_root is not None else Path("/sys/class/backlight")
      if _safe_is_dir(root):
        preferred = root / "panel0-backlight"
        candidates = [preferred] if _safe_is_dir(preferred) else []
        candidates.extend(entry for entry in sorted(root.iterdir()) if entry != preferred)
        for entry in candidates:
          bright = entry / "brightness"
          bl_pow = entry / "bl_power"
          bright_ok = _safe_exists(bright)
          bl_pow_ok = _safe_exists(bl_pow)
          if bright_ok or bl_pow_ok:
            self._brightness_path = bright if bright_ok else None
            self._bl_power_path = bl_pow if bl_pow_ok else None
            if self._brightness_path is not None:
              try:
                raw = int(self._brightness_path.read_text(encoding="utf-8").strip())
                if raw > 0:
                  self._saved_brightness = raw
              except (OSError, ValueError):
                self._saved_brightness = 128
            break

  def sleep(self) -> None:
    if self.is_asleep:
      return
    self.is_asleep = True
    if self.mock:
      return
    if self._brightness_path is not None:
      try:
        raw = int(self._brightness_path.read_text(encoding="utf-8").strip())
        if raw > 0:
          self._saved_brightness = raw
      except (OSError, ValueError):
        pass
      _write_sysfs(self._brightness_path, "0", use_sudo=True)
    if self._bl_power_path is not None:
      _write_sysfs(self._bl_power_path, "4", use_sudo=True)

  def wake(self) -> None:
    if not self.is_asleep:
      return
    self.is_asleep = False
    if self.mock:
      return
    if self._bl_power_path is not None:
      _write_sysfs(self._bl_power_path, "0", use_sudo=True)
    if self._brightness_path is not None:
      target = self._saved_brightness if self._saved_brightness and self._saved_brightness > 0 else 128
      _write_sysfs(self._brightness_path, str(target), use_sudo=True)


def get_network_status(mock: bool, net_root: Path | None = None) -> str:
  """Return concise LTE/network status string."""
  if mock:
    return "LTE: Simulated (MOCK)"

  root = net_root if net_root is not None else Path("/sys/class/net")
  cell_fallback: str | None = None
  for iface_name in ("wwan0", "ppp0", "rmnet_data0"):
    oper_path = root / iface_name / "operstate"
    if not _safe_exists(oper_path):
      continue
    try:
      state = oper_path.read_text(encoding="utf-8").strip().lower()
      if state in ("up", "unknown"):
        if _iface_has_ipv4(iface_name):
          return "LTE: Connected"
        if cell_fallback is None or cell_fallback != "LTE: Standby":
          cell_fallback = "LTE: Standby"
      elif cell_fallback is None:
        cell_fallback = f"LTE: {state.title()}"
    except Exception:
      if cell_fallback is None:
        cell_fallback = "LTE: Unknown"

  if cell_fallback is not None:
    return cell_fallback

  if _safe_is_dir(root):
    for iface in sorted(root.iterdir()):
      if iface.name == "lo":
        continue
      oper = iface / "operstate"
      if _safe_exists(oper):
        try:
          if oper.read_text(encoding="utf-8").strip().lower() == "up":
            return f"Network: {iface.name}"
        except OSError:
          continue
  return "Network: Offline"


def terminate_process_group(
  proc: subprocess.Popen[bytes] | None,
  label: str,
  term_timeout: float = 3.0,
  kill_timeout: float = 1.0,
) -> None:
  """Gracefully terminate a session-leading subprocess group, escalating to SIGKILL on timeout."""
  if proc is None:
    return
  try:
    if proc.poll() is None:
      log.info("Stopping %s (pid=%d)", label, proc.pid)
      if hasattr(os, "killpg") and hasattr(os, "getpgid"):
        try:
          os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
          proc.terminate()
      else:
        proc.terminate()
      try:
        proc.wait(timeout=term_timeout)
      except subprocess.TimeoutExpired:
        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
          try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
          except OSError:
            proc.kill()
        else:
          proc.kill()
        proc.wait(timeout=kill_timeout)
  except (OSError, subprocess.SubprocessError) as exc:
    log.debug("%s stop cleanup warning: %s", label, exc)


class AthenadProcess:
  """Optional managed standalone athenad subprocess for remote SSH (ssh.comma.ai) while armed."""

  def __init__(self, mock: bool, repo_root: Path | None = None, restart_backoff_sec: float = 10.0):
    self.mock = mock
    self.repo_root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    self.restart_backoff_sec = max(1.0, float(restart_backoff_sec))
    self._proc: subprocess.Popen[bytes] | None = None
    self._last_spawn_at = 0.0

  @property
  def is_running(self) -> bool:
    return self._proc is not None and self._proc.poll() is None

  def start(self) -> bool:
    if self.mock:
      return False
    if self.is_running:
      return True
    now = time.monotonic()
    if self._last_spawn_at > 0.0 and (now - self._last_spawn_at) < self.restart_backoff_sec:
      return False
    script = self.repo_root / "openpilot" / "system" / "athena" / "athenad.py"
    if not script.is_file():
      log.warning("athenad not found at %s; skipping remote SSH daemon", script)
      return False
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(self.repo_root)
    env["PYTHONPATH"] = f"{repo_str}:{existing_pp}" if existing_pp else repo_str
    self._last_spawn_at = now
    tune_cellular_mtu(mock=False)
    try:
      self._proc = subprocess.Popen(
        [sys.executable, "-m", "openpilot.system.athena.athenad"],
        cwd=repo_str,
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
      )
      log.info("Started standalone athenad (pid=%d) for remote SSH", self._proc.pid)
      return True
    except Exception as exc:
      log.warning("Failed to start standalone athenad: %s", exc)
      self._proc = None
      return False

  def stop(self) -> None:
    proc = self._proc
    self._proc = None
    terminate_process_group(proc, "standalone athenad", term_timeout=3.0, kill_timeout=1.0)

  def sync(self, enabled: bool) -> bool:
    if enabled:
      return self.start()
    self.stop()
    return False


_THERMAL_ZONE_CACHE_LOCK = threading.Lock()
_THERMAL_ZONE_CACHE: dict[Path, list[Path]] = {}


def _finite_float(value: Any, default: float) -> float:
  if value is None or isinstance(value, bool):
    return float(default)
  try:
    out = float(value)
  except (TypeError, ValueError):
    return float(default)
  return out if math.isfinite(out) else float(default)


def _get_soc_thermal_temp_paths(root: Path) -> list[Path]:
  """Discover and cache allowlisted SoC/PMIC thermal zone temp paths (excludes lmh-dcvs*)."""
  with _THERMAL_ZONE_CACHE_LOCK:
    cached = _THERMAL_ZONE_CACHE.get(root)
    if cached is not None:
      return cached

  if not _safe_is_dir(root):
    return []

  try:
    entries = sorted(root.iterdir())
  except OSError:
    return []

  found: list[Path] = []
  for zone in entries:
    if not zone.name.startswith("thermal_zone"):
      continue
    type_path = zone / "type"
    temp_path = zone / "temp"
    if not _safe_exists(type_path) or not _safe_exists(temp_path):
      continue
    try:
      ztype = type_path.read_text(encoding="utf-8").strip()
    except OSError:
      continue
    allowed = (
      (ztype.startswith(("cpu", "gpu", "ddr")) and ztype.endswith("-usr"))
      or ztype in ("pm8998_tz", "pm8005_tz")
    )
    if allowed:
      found.append(temp_path)

  if found:
    with _THERMAL_ZONE_CACHE_LOCK:
      _THERMAL_ZONE_CACHE[root] = found
  return found


def read_soc_max_temp_c(mock: bool = False, thermal_root: Path | None = None) -> float | None:
  """Read max SoC/PMIC temperature in C from cached sysfs paths (excludes lmh-dcvs*)."""
  if mock:
    return 40.0

  root = thermal_root if thermal_root is not None else Path("/sys/class/thermal")
  temp_paths = _get_soc_thermal_temp_paths(root)
  if not temp_paths:
    return None

  temps: list[float] = []
  for temp_path in temp_paths:
    try:
      raw = float(temp_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
      continue
    temp_c = raw / 1000.0 if abs(raw) > 200.0 else raw
    if math.isfinite(temp_c) and -30.0 < temp_c < 150.0:
      temps.append(temp_c)

  return max(temps) if temps else None


def compute_fan_power_pct(
  temp_c: float | None,
  prev_power_pct: int,
  *,
  on_temp_c: float = 62.0,
  off_temp_c: float = 58.0,
  max_temp_c: float = 92.0,
  min_power_pct: int = 25,
  failsafe_power_pct: int = 30,
) -> int:
  """Compute on-demand fan duty cycle (%) with hysteresis and safe fallback on missing temp."""
  if temp_c is None or not math.isfinite(temp_c):
    return int(failsafe_power_pct)

  on_t = float(on_temp_c)
  off_t = min(float(off_temp_c), on_t - 1.0)
  max_t = max(float(max_temp_c), on_t + 5.0)

  if prev_power_pct <= 0 and temp_c < on_t:
    return 0
  if prev_power_pct > 0 and temp_c <= off_t:
    return 0

  frac = max(0.0, min(1.0, (temp_c - on_t) / (max_t - on_t)))
  pct = int(round(min_power_pct + frac * (100 - min_power_pct)))
  return max(int(min_power_pct), min(100, pct))


def _default_panda_factory() -> Any:
  from panda import Panda  # type: ignore[import-not-found]
  return Panda(claim=False, disable_checks=False, cli=False)


def _safe_close_panda(p: Any) -> None:
  if p is None:
    return
  try:
    close_fn = getattr(p, "close", None)
    if callable(close_fn):
      close_fn()
  except Exception as exc:
    log.debug("Panda close warning: %s", exc)


class SentryFanController:
  """On-demand Panda fan controller that keeps Panda's 2 s heartbeat failsafe intact.

  Holds a single persistent Panda handle under a lock so heartbeat keepalive, fan PWM
  updates, and supply voltage reads do not contend on /dev/spidev0.0.
  """

  def __init__(
    self,
    power_cfg: dict[str, Any],
    mock: bool = False,
    *,
    temp_fn: Callable[[], float | None] | None = None,
    panda_factory: Callable[[], Any] | None = None,
    heartbeat_interval_sec: float = 0.5,
    temp_poll_interval_sec: float = 5.0,
    fan_refresh_interval_sec: float = 30.0,
    reconnect_backoff_sec: float = 5.0,
  ) -> None:
    self.mock = mock
    self._temp_fn = temp_fn if temp_fn is not None else (lambda: read_soc_max_temp_c(mock=False))
    self._panda_factory = panda_factory
    self._heartbeat_interval_sec = max(0.01, float(heartbeat_interval_sec))
    self._temp_poll_interval_sec = max(0.01, float(temp_poll_interval_sec))
    self._fan_refresh_interval_sec = max(0.05, float(fan_refresh_interval_sec))
    self._reconnect_backoff_sec = max(0.01, float(reconnect_backoff_sec))

    self._cfg_lock = threading.Lock()
    self._enabled = True
    self._on_temp_c = 62.0
    self._off_temp_c = 58.0
    self._max_temp_c = 92.0
    self._started = False

    self._panda_lock = threading.Lock()
    self._panda: Any | None = None

    self._stop_event = threading.Event()
    self._thread: threading.Thread | None = None
    self._last_power_pct = -1

    self._apply_cfg_locked(power_cfg)

  @property
  def enabled(self) -> bool:
    with self._cfg_lock:
      return self._enabled

  def _apply_cfg_locked(self, power_cfg: dict[str, Any]) -> None:
    self._enabled = bool(power_cfg.get("fan_on_demand", True))
    self._on_temp_c = _finite_float(power_cfg.get("fan_on_temp_c"), 62.0)
    self._off_temp_c = _finite_float(power_cfg.get("fan_off_temp_c"), 58.0)
    self._max_temp_c = _finite_float(power_cfg.get("fan_max_temp_c"), 92.0)

  def update_config(self, power_cfg: dict[str, Any]) -> None:
    should_stop = False
    with self._cfg_lock:
      self._apply_cfg_locked(power_cfg)
      if self._started and not self.mock:
        if self._enabled:
          self._ensure_thread_running_locked()
        else:
          should_stop = True
    if should_stop:
      self._stop_thread_and_close()

  def start(self) -> None:
    with self._cfg_lock:
      self._started = True
      if not self.mock and self._enabled:
        self._ensure_thread_running_locked()

  def stop(self) -> None:
    with self._cfg_lock:
      self._started = False
    self._stop_thread_and_close()

  def _ensure_thread_running_locked(self) -> None:
    if self._thread is not None and self._thread.is_alive():
      return
    self._stop_event.clear()
    t = threading.Thread(target=self._run_loop, name="sentry-fan", daemon=True)
    self._thread = t
    t.start()

  def _close_panda_locked(self) -> None:
    p = self._panda
    self._panda = None
    self._last_power_pct = -1
    _safe_close_panda(p)

  def _stop_thread_and_close(self) -> None:
    self._stop_event.set()
    with self._cfg_lock:
      t = self._thread
      self._thread = None
    if t is not None:
      t.join(timeout=2.5)
    # Close without forcing fan_power=0 so Panda's 2 s heartbeat failsafe or pandad takes over.
    with self._panda_lock:
      self._close_panda_locked()

  def read_voltage_v(self) -> float | None:
    """Read supply voltage from the persistent Panda handle without opening a second SPI session."""
    with self._panda_lock:
      p = self._panda
      if p is None:
        return None
      try:
        health = p.health()
        mv = float(health.get("voltage", 0) or 0)
        return (mv / 1000.0) if mv > 0 else None
      except Exception as exc:
        log.debug("Shared Panda voltage read failed: %s", exc)
        self._close_panda_locked()
        return None

  def _connect_panda(self) -> Any | None:
    factory = self._panda_factory if self._panda_factory is not None else _default_panda_factory
    use_default = self._panda_factory is None
    p = None
    try:
      p = factory()
    except Exception as exc:
      log.warning("Sentry fan controller Panda connect failed: %s", exc)
      if use_default:
        from tools.sentry.voltage_guard import maybe_reset_internal_panda
        if maybe_reset_internal_panda("restore fan control", stop_event=self._stop_event):
          try:
            p = factory()
          except Exception as retry_exc:
            log.warning("Sentry fan controller Panda reconnect after reset failed: %s", retry_exc)
            return None
        else:
          return None
      else:
        return None

    with self._panda_lock:
      if self._stop_event.is_set():
        _safe_close_panda(p)
        return None
      try:
        p.set_power_save(1)
      except Exception as exc:
        log.debug("Sentry fan controller set_power_save(1) skipped: %s", exc)
      self._panda = p
      self._last_power_pct = -1
      return p

  def _run_loop(self) -> None:
    next_temp_poll = 0.0
    next_fan_refresh = 0.0

    while not self._stop_event.is_set():
      with self._panda_lock:
        p = self._panda
      if p is None:
        p = self._connect_panda()
        if p is None:
          self._stop_event.wait(self._reconnect_backoff_sec)
          continue
        next_temp_poll = 0.0
        next_fan_refresh = 0.0

      now = time.monotonic()
      next_hb = now + self._heartbeat_interval_sec
      target_pct: int | None = None
      temp_c: float | None = None
      if now >= next_temp_poll:
        # Read SoC temp outside _panda_lock so sysfs/hardware I/O never blocks SPI reads.
        temp_c = self._temp_fn()
        with self._panda_lock:
          prev_pct = max(0, self._last_power_pct)
        with self._cfg_lock:
          on_t = self._on_temp_c
          off_t = self._off_temp_c
          max_t = self._max_temp_c
        target_pct = compute_fan_power_pct(
          temp_c,
          prev_pct,
          on_temp_c=on_t,
          off_temp_c=off_t,
          max_temp_c=max_t,
        )
        next_temp_poll = now + self._temp_poll_interval_sec

      spi_failed = False
      reopen_now = False
      with self._panda_lock:
        active = self._panda
        if active is None:
          reopen_now = True
        else:
          try:
            active.send_heartbeat(engaged=False)
            if target_pct is not None and (target_pct != self._last_power_pct or now >= next_fan_refresh):
              active.set_fan_power(target_pct)
              if target_pct != self._last_power_pct:
                temp_label = f"{temp_c:.1f}C" if temp_c is not None else "unknown/failsafe"
                log.info("Sentry fan -> %d%% (SoC %s)", target_pct, temp_label)
              self._last_power_pct = target_pct
              next_fan_refresh = now + self._fan_refresh_interval_sec
          except Exception as exc:
            log.warning("Sentry fan controller SPI error; reconnecting: %s", exc)
            self._close_panda_locked()
            spi_failed = True

      if spi_failed:
        self._stop_event.wait(self._reconnect_backoff_sec)
        continue
      if reopen_now:
        continue

      self._stop_event.wait(max(0.0, next_hb - time.monotonic()))
