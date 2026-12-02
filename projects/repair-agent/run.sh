#!/usr/bin/env bash
# One-command bootstrap and evaluation runner for RepairAgent.
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="${VENV_DIR:-$ROOT_DIR/.venv}"
VENV_PYTHON="$VENV_DIR/bin/python"
REPEATS="${REPEATS:-3}"

fail() {
  printf 'error: %s\n' "$1" >&2
  exit 1
}

command -v "$PYTHON_BIN" >/dev/null 2>&1 || fail "Python 3 is required but was not found."

if [[ ! -x "$VENV_PYTHON" ]]; then
  printf 'Creating virtual environment in %s\n' "$VENV_DIR"
  "$PYTHON_BIN" -m venv "$VENV_DIR" || fail "Could not create the virtual environment. Install python3-venv."
fi

printf 'Installing project dependencies...\n'
"$VENV_PYTHON" -m pip install -e '.[dev]'

if [[ ! -f .env ]]; then
  if [[ "$#" -eq 0 || "${1:-}" == "eval" || "${1:-}" == "run" ]]; then
    fail "Missing .env. Copy .env.example to .env and add your model API key."
  fi
else
  chmod 600 .env 2>/dev/null || true
fi

printf '\nRunning selfcheck...\n'
"$VENV_PYTHON" -m repairagent selfcheck

if [[ "$#" -eq 0 ]]; then
  set -- eval --repeats "$REPEATS"
fi

printf '\nRunning: python -m repairagent %s\n' "$*"
exec "$VENV_PYTHON" -m repairagent "$@"
