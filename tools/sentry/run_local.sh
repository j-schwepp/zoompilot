#!/usr/bin/env bash
# Copyright (c) 2026-, j-schwepp.
#
# This file is part of zoompilot and is licensed under the MIT License.
# See the LICENSE.md file in the root directory for more details.

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$REPO_ROOT" || exit 1

if [ -f "$REPO_ROOT/.venv/bin/activate" ]; then
  # shellcheck disable=SC1091
  source "$REPO_ROOT/.venv/bin/activate"
fi

export PC=1
export SENTRY_MOCK=1
export PYTHONPATH="$REPO_ROOT:${PYTHONPATH:-}"

IS_WSL=0
if [ -n "${WSL_DISTRO_NAME:-}" ] || grep -qi microsoft /proc/version 2>/dev/null; then
  IS_WSL=1
  export DISPLAY="${DISPLAY:-:0}"
  if [ -z "${GALLIUM_DRIVER:-}" ]; then
    export GALLIUM_DRIVER=d3d12
  fi
elif [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  export DISPLAY=":0"
fi

export SENTRY_FLAG_PATH="${SENTRY_FLAG_PATH:-$HOME/.comma/sentry_mode}"
export SENTRY_DATA_DIR="${SENTRY_DATA_DIR:-$HOME/.comma/sentry}"

TRANSITION_CODE=42
CHILD_PID=""

cleanup() {
  echo ""
  echo "[run_local] Caught signal; shutting down..."
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    wait "$CHILD_PID" 2>/dev/null || true
  fi
  exit 0
}

trap cleanup INT TERM

echo "[run_local] Repo root:        $REPO_ROOT"
if [ "$IS_WSL" -eq 1 ]; then
  echo "[run_local] Environment:      WSL (GALLIUM_DRIVER=${GALLIUM_DRIVER:-unset})"
else
  echo "[run_local] Environment:      Linux"
fi
echo "[run_local] SENTRY_FLAG_PATH: $SENTRY_FLAG_PATH"
echo "[run_local] SENTRY_DATA_DIR:  $SENTRY_DATA_DIR"
echo "[run_local] DISPLAY:          ${DISPLAY:-unset}"
echo "[run_local] Sentry keys:      [B] Bump  [T] Tilt  [H] Heartbeat  [F] Failed HB"
echo "[run_local]                   [C] Captures  [Q] ntfy QR  [E] Email  [W] Web Setup  [V] Voltage  [S] Sleep"

while true; do
  if [ -f "$SENTRY_FLAG_PATH" ]; then
    echo "[run_local] Flag present -> launching Sentry Mode UI (--mock)"
    python3 "$REPO_ROOT/tools/sentry/sentry_main.py" --mock &
  else
    echo "[run_local] Flag absent  -> launching openpilot UI"
    python3 "$REPO_ROOT/openpilot/selfdrive/ui/ui.py" &
  fi

  CHILD_PID=$!
  wait "$CHILD_PID"
  rc=$?
  CHILD_PID=""

  if [ "$rc" -eq "$TRANSITION_CODE" ]; then
    echo "[run_local] Transition requested (exit $TRANSITION_CODE); swapping mode..."
    continue
  fi

  if [ "$rc" -eq 0 ]; then
    echo "[run_local] Window closed cleanly (exit 0)."
    exit 0
  fi

  echo "[run_local] Process exited with code $rc; stopping loop."
  exit "$rc"
done
