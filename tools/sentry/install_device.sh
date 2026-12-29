#!/usr/bin/env bash
# Copyright (c) 2026-, j-schwepp.
#
# This file is part of zoompilot and is licensed under the MIT License.
# See the LICENSE.md file in the root directory for more details.

set -euo pipefail

CONTINUE_PATH="/data/continue.sh"
DATA_DIR="/data/sentry"
REPO_DIR="/data/openpilot"
UNINSTALL=0

while [ $# -gt 0 ]; do
  case "$1" in
    --continue-path)
      CONTINUE_PATH="$2"
      shift 2
      ;;
    --data-dir)
      DATA_DIR="$2"
      shift 2
      ;;
    --repo-dir)
      REPO_DIR="$2"
      shift 2
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    *)
      echo "Usage: $0 [--continue-path PATH] [--data-dir DIR] [--repo-dir DIR] [--uninstall]" >&2
      exit 1
      ;;
  esac
done

BACKUP_PATH="${CONTINUE_PATH}.bak"
START_MARKER="# >>> SENTRY MODE BOOT GATE"
END_MARKER="# <<< SENTRY MODE BOOT GATE"

if [ "$UNINSTALL" -eq 1 ]; then
  if [ -f "$BACKUP_PATH" ]; then
    cp -p "$BACKUP_PATH" "$CONTINUE_PATH"
    echo "[install_device] Restored $CONTINUE_PATH from $BACKUP_PATH"
  else
    echo "[install_device] No backup found at $BACKUP_PATH" >&2
    exit 1
  fi
  rm -f /data/sentry_mode
  echo "[install_device] Removed /data/sentry_mode (if present)"
  exit 0
fi

if [ ! -f "$CONTINUE_PATH" ]; then
  echo "[install_device] Error: $CONTINUE_PATH does not exist." >&2
  exit 1
fi

if [ ! -f "$BACKUP_PATH" ]; then
  cp -p "$CONTINUE_PATH" "$BACKUP_PATH"
  echo "[install_device] Created backup at $BACKUP_PATH"
else
  echo "[install_device] Backup already exists at $BACKUP_PATH (leaving untouched)"
fi

GATE_BLOCK="$(cat <<EOF
${START_MARKER}
if [ -f "\${SENTRY_FLAG_PATH:-/data/sentry_mode}" ]; then
  echo "[sentry] Sentry flag detected; entering low-power Sentry Mode..."
  export PYTHONPATH="${REPO_DIR}:\${PYTHONPATH:-}"
  if [ -x /usr/local/venv/bin/python ]; then
    _SENTRY_PY="/usr/local/venv/bin/python"
  else
    _SENTRY_PY="python3"
  fi

  # Capture pre-Sentry CPU scaling governor for clean boot-loop fallback restoration.
  # Hardware power tuning itself lives in power.apply_power_saving() so config.json flags are respected.
  _SENTRY_PREV_GOV="\$(cat /sys/devices/system/cpu/cpufreq/policy0/scaling_governor 2>/dev/null || echo schedutil)"
  [ -n "\$_SENTRY_PREV_GOV" ] && [ "\$_SENTRY_PREV_GOV" != "powersave" ] || _SENTRY_PREV_GOV="schedutil"

  _sentry_restore_hw() {
    nmcli radio wifi on 2>/dev/null || true
    rfkill unblock bluetooth 2>/dev/null || true
    sudo -n sh -c '
      for _c in 4 5 6 7; do
        echo 1 > "/sys/devices/system/cpu/cpu\${_c}/online" 2>/dev/null || true
      done
      echo "\$1" > /sys/devices/system/cpu/cpufreq/policy0/scaling_governor 2>/dev/null || echo performance > /sys/devices/system/cpu/cpufreq/policy0/scaling_governor 2>/dev/null || true
      for _c in 0 1 2 3 4 5 6 7; do
        echo "\$1" > "/sys/devices/system/cpu/cpu\${_c}/cpufreq/scaling_governor" 2>/dev/null || true
      done
      echo 0 > /sys/class/kgsl/kgsl-3d0/force_bus_on 2>/dev/null || true
      echo 0 > /sys/class/kgsl/kgsl-3d0/force_clk_on 2>/dev/null || true
      echo 0 > /sys/class/kgsl/kgsl-3d0/force_rail_on 2>/dev/null || true
      echo msm-adreno-tz > /sys/class/kgsl/kgsl-3d0/devfreq/governor 2>/dev/null || true
      echo bw_hwmon > /sys/class/devfreq/soc:qcom,cpubw/governor 2>/dev/null || true
      echo mem_latency > /sys/class/devfreq/soc:qcom,memlat-cpu0/governor 2>/dev/null || true
      echo mem_latency > /sys/class/devfreq/soc:qcom,memlat-cpu4/governor 2>/dev/null || true
    ' _ "\$_SENTRY_PREV_GOV" || true
  }

  # Boot safety fallback: if sentry_main.py crashes 3 times within 30s,
  # remove the flag and fall through to launching normal openpilot.
  _SENTRY_CRASHES=()
  while [ -f "\${SENTRY_FLAG_PATH:-/data/sentry_mode}" ]; do
    "\$_SENTRY_PY" "${REPO_DIR}/tools/sentry/sentry_main.py"
    _SENTRY_RC=\$?
    if [ ! -f "\${SENTRY_FLAG_PATH:-/data/sentry_mode}" ]; then
      echo "[sentry] Sentry flag removed; restoring hardware and continuing to openpilot..."
      _sentry_restore_hw
      break
    fi
    if [ "\$_SENTRY_RC" -eq 0 ]; then
      echo "[sentry] sentry_main.py exited cleanly (0); stopping boot script."
      exit 0
    fi
    _NOW="\$(date +%s)"
    _RECENT=()
    for _t in "\${_SENTRY_CRASHES[@]}"; do
      if [ \$(( _NOW - _t )) -le 30 ]; then
        _RECENT+=("\$_t")
      fi
    done
    _RECENT+=("\$_NOW")
    _SENTRY_CRASHES=("\${_RECENT[@]}")
    echo "[sentry] Crash detected (rc=\$_SENTRY_RC, recent=\${#_SENTRY_CRASHES[@]}/3 in 30s)"
    if [ "\${#_SENTRY_CRASHES[@]}" -ge 3 ]; then
      echo "[sentry] Boot-loop safety triggered; removing flag and falling back to openpilot!"
      rm -f "\${SENTRY_FLAG_PATH:-/data/sentry_mode}"
      _sentry_restore_hw
      break
    fi
    sleep 1
  done
fi
${END_MARKER}
EOF
)"

python3 - "$CONTINUE_PATH" "$START_MARKER" "$END_MARKER" "$GATE_BLOCK" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1])
start_marker = sys.argv[2]
end_marker = sys.argv[3]
block = sys.argv[4]

text = path.read_text(encoding="utf-8")

# Remove any existing boot gate block for idempotency.
if start_marker in text and end_marker in text:
  before, rest = text.split(start_marker, 1)
  _, after = rest.split(end_marker, 1)
  text = before.rstrip("\n") + "\n" + after.lstrip("\n")

lines = text.splitlines(keepends=True)
if lines and lines[0].startswith("#!"):
  new_text = lines[0] + "\n" + block + "\n\n" + "".join(lines[1:]).lstrip("\n")
else:
  new_text = block + "\n\n" + text

path.write_text(new_text, encoding="utf-8")
PYEOF

chmod +x "$CONTINUE_PATH"
echo "[install_device] Installed Sentry Mode boot gate in $CONTINUE_PATH"

mkdir -p "$DATA_DIR"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXAMPLE_CFG="$SCRIPT_DIR/config.example.json"
LIVE_CFG="$DATA_DIR/config.json"
if [ ! -f "$LIVE_CFG" ] && [ -f "$EXAMPLE_CFG" ]; then
  cp "$EXAMPLE_CFG" "$LIVE_CFG"
  chmod 600 "$LIVE_CFG"
  echo "[install_device] Created $LIVE_CFG from config.example.json (ntfy.enabled=false)"
else
  echo "[install_device] Config already exists at $LIVE_CFG (leaving untouched)"
fi
