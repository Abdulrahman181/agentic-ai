#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if ! command -v docker >/dev/null 2>&1; then
  echo "Error: Docker is not installed or not available in PATH." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Error: Docker Compose v2 is required (docker compose)." >&2
  exit 1
fi

if [[ ! -f .env ]]; then
  echo "Creating .env from the local safe defaults..."
  cat > .env <<'EOF'
# Local-only defaults. The stub model does not need an API key.
ANALYST_ENV=demo
ANALYST_DAILY_MAX_RUNS=200
ANALYST_RATE_LIMIT_PER_MIN=6000
ANALYST_RATE_LIMIT_BURST=1000
EOF
  chmod 600 .env 2>/dev/null || true
fi

BASE=(-f docker-compose.yml)
STUB=(-f docker-compose.stub.yml)

usage() {
  cat <<'EOF'
Usage: ./run.sh [command]

Commands:
  stub      Run the service with the bundled stub model (default)
  real      Run the service with the provider configured in .env
  down      Stop and remove the local containers
  logs      Follow service logs
  ps        Show container status
  config    Validate the merged Compose configuration
  rebuild   Rebuild and start the stub stack
  help      Show this help

Before using 'real', set LLM_PROVIDER, LLM_MODEL and the matching API key in .env.
Do not put real credentials in this script or commit them to source control.
EOF
}

command_name="${1:-stub}"
case "$command_name" in
  stub)
    exec docker compose "${BASE[@]}" "${STUB[@]}" up --build
    ;;
  real)
    exec docker compose "${BASE[@]}" up --build
    ;;
  rebuild)
    exec docker compose "${BASE[@]}" "${STUB[@]}" up --build --force-recreate
    ;;
  down)
    exec docker compose "${BASE[@]}" "${STUB[@]}" down
    ;;
  logs)
    exec docker compose "${BASE[@]}" "${STUB[@]}" logs -f
    ;;
  ps)
    exec docker compose "${BASE[@]}" "${STUB[@]}" ps
    ;;
  config)
    docker compose "${BASE[@]}" config --quiet
    docker compose "${BASE[@]}" "${STUB[@]}" config --quiet
    echo "Compose configuration: OK"
    ;;
  help|-h|--help)
    usage
    ;;
  *)
    echo "Unknown command: $command_name" >&2
    usage >&2
    exit 2
    ;;
esac
