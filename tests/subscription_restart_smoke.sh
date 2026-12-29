#!/bin/bash
# Run in a disposable image as the isolated member. Reuse its log directory.
set -euo pipefail
export AGENTTEAMS_CODEX_SUBSCRIPTION=1 AGENTTEAMS_LOG_CAPTURED=1
export AGENTTEAMS_LOG_DIR="$(mktemp -d)"
trap 'rm -rf "$AGENTTEAMS_LOG_DIR"' EXIT
for boot in first second; do
    export AGENTTEAMS_BOOT_ID="$boot"
    source <(sed '/^source \/etc\/profile.d/,$d' /opt/agentteams/entrypoint.sh)
    python3 - <<'PY'
import json
import os
from pathlib import Path
from runtime_observability import event

path = Path(os.environ["AGENTTEAMS_LOG_DIR"]) / "status.json"
status = json.loads(path.read_text())
assert status["boot_id"] == os.environ["AGENTTEAMS_BOOT_ID"] and status["state"] == "starting", status
event("runtime.ready", evidence="matrix_sync")
assert json.loads(path.read_text())["state"] == "ready"
PY
    /opt/agentteams/harness-health --readiness | jq -e '.status == "ready" and .matrix_verified'
done
