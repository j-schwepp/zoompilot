#!/usr/bin/env bash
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
export DISPLAY="${DISPLAY:-:0}"
if [ -z "${GALLIUM_DRIVER:-}" ]; then
  export GALLIUM_DRIVER=d3d12
fi
export SENTRY_FLAG_PATH="${SENTRY_FLAG_PATH:-$HOME/.comma/sentry_mode}"
export SENTRY_DATA_DIR="${SENTRY_DATA_DIR:-$HOME/.comma/sentry}"

TRANSITION_CODE=42
CHILD_PID=""

cleanup() {
  echo ""
  echo "[run_local_wsl] Caught signal; shutting down..."
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
    wait "$CHILD_PID" 2>/dev/null || true
  fi
  exit 0
}

trap cleanup INT TERM

echo "[run_local_wsl] Repo root:        $REPO_ROOT"
echo "[run_local_wsl] SENTRY_FLAG_PATH: $SENTRY_FLAG_PATH"
echo "[run_local_wsl] SENTRY_DATA_DIR:  $SENTRY_DATA_DIR"
echo "[run_local_wsl] DISPLAY:          $DISPLAY"
echo "[run_local_wsl] Sentry keys:      [B] Bump  [T] Tilt  [H] Heartbeat  [F] Failed HB"
echo "[run_local_wsl]                   [C] Captures  [Q] ntfy QR  [E] Email  [W] Web Setup  [V] Voltage  [S] Sleep"

while true; do
  if [ -f "$SENTRY_FLAG_PATH" ]; then
    echo "[run_local_wsl] Flag present -> launching Sentry Mode UI (--mock)"
    python3 "$REPO_ROOT/tools/sentry/sentry_main.py" --mock &
  else
    echo "[run_local_wsl] Flag absent  -> launching openpilot UI"
    python3 "$REPO_ROOT/openpilot/selfdrive/ui/ui.py" &
  fi

  CHILD_PID=$!
  wait "$CHILD_PID"
  rc=$?
  CHILD_PID=""

  if [ "$rc" -eq "$TRANSITION_CODE" ]; then
    echo "[run_local_wsl] Transition requested (exit $TRANSITION_CODE); swapping mode..."
    continue
  fi

  if [ "$rc" -eq 0 ]; then
    echo "[run_local_wsl] Window closed cleanly (exit 0)."
    exit 0
  fi

  echo "[run_local_wsl] Process exited with code $rc; stopping loop."
  exit "$rc"
done
