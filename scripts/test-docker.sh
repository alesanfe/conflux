#!/usr/bin/env bash
# Suite dentro de la imagen docker (host sin venv ni orjson).
# La imagen prod no lleva dev-deps: freezegun/schemathesis se instalan en el
# contenedor efímero (--rm) — la imagen queda intacta.
# Uso: scripts/test-docker.sh [args unittest]   (defecto: suite completa)
set -euo pipefail
cd "$(dirname "$0")/.."
docker run --rm -v "$PWD:/app" -w /app conflux-conflux sh -c '
  pip install -q freezegun==1.5.5 schemathesis==4.31.1 &&
  python -m unittest ${*:-discover -s tests -t .}
' -- "$@"
