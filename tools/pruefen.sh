#!/usr/bin/env bash
# Prüfung wie in der CI: Format, Linter, Typprüfung, Tests.
#   tools/pruefen.sh           – in der aktuellen Umgebung (uv)
#   tools/pruefen.sh --docker  – im Prüf-Image als Dienst-Benutzer (wie Server und CI)
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "${1:-}" == "--docker" ]]; then
  docker build --target test -t rmv-monitor:test .
  exec docker run --rm --shm-size=512m rmv-monitor:test
fi

run() { if command -v uv >/dev/null && [[ -f uv.lock && -z "${IN_IMAGE:-}" && ! -d /opt/venv ]]; then uv run --frozen "$@"; else "$@"; fi; }

echo "== Format";     run ruff format --check src tests tools
echo "== Linter";     run ruff check src tests tools
echo "== Typprüfung"; run mypy
echo "== Tests";      run pytest -q
