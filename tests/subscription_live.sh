#!/bin/bash
# Run only as the unprivileged test bridge in a disposable, explicitly authorized container.
set -euo pipefail
test "$(id -u)" = 10302
export CODEX_HOME=/home/member/.codex
mkdir -p -m 700 "$CODEX_HOME"
exec /opt/venv/bin/python -I /opt/at/live.py
