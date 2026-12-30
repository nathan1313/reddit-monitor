#!/bin/bash
# Quick launcher — creates venv if missing, installs deps, starts the server.
# Usage: ./run.sh            # start server in foreground
#        ./run.sh verify     # run the end-to-end verification
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
    echo "creating venv + installing deps..."
    if command -v uv >/dev/null 2>&1; then
        uv venv .venv
        uv pip install --python .venv/bin/python -r requirements.txt
    else
        python3 -m venv .venv
        .venv/bin/pip install -r requirements.txt
    fi
fi

PORT="${PORT:-8420}"
export PORT

# Load local .env if present (without overriding already-exported vars).
if [ -f ".env" ]; then
    set -a
    # shellcheck disable=SC1091
    source ".env"
    set +a
fi

if [ "${1:-}" = "verify" ]; then
    exec .venv/bin/python verify.py
else
    echo "starting reddit-monitor on http://localhost:${PORT}"
    exec .venv/bin/python server.py
fi
