#!/usr/bin/env bash
# Run the migrated RepairAgent project from the portfolio repository root.
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "$ROOT_DIR/projects/repair-agent/run.sh" "$@"
