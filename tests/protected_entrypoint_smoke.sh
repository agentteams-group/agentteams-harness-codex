#!/bin/bash
# Run in a disposable Harness image as root with no network or live credentials.
set -euo pipefail
export AGENTTEAMS_WORKER_NAME=fixture
export AGENTTEAMS_MATRIX_DOMAIN=localhost
export AGENTTEAMS_CODEX_PROMPT_ORIGIN_SIGNER=/tmp/fixture.sock
unset AGENTTEAMS_WORKER_HOME MC_CONFIG_DIR
# Exercise the image's startup environment, stopping before remote storage.
ensure_mc_credentials() { return 0; }
agentteams_mc_host_configured() { mc alias ls >/dev/null; }
source <(sed -n '/^AGENTTEAMS_WORKER_NAME=/,/^for attempt in /{ /^for attempt in /d; p; }' /opt/agentteams/entrypoint.sh)
python - <<'PY'
import os, socket, subprocess
from pathlib import Path
from agentteams_codex.protected_turn import ProtectedTurns, SIGNER_ENV

home = Path(os.environ["CODEX_HOME"])
workspace = Path(os.environ["TEAMHARNESS_WORKSPACE"])
runtime = Path(os.environ["TEAMHARNESS_RUNTIME_CONFIG"])
runtime.write_text("{}")
signer = socket.socket(socket.AF_UNIX)
signer.bind(os.environ[SIGNER_ENV])
os.chmod(os.environ[SIGNER_ENV], 0o600)
turns = ProtectedTurns(home, workspace)
with turns.launch(dict(os.environ)) as (env, prefix):
    assert prefix and SIGNER_ENV not in env
    subprocess.run(prefix[:-1] + ["sh","-ec",
        'test "$(id -u)" != 0 && test -r "$TEAMHARNESS_RUNTIME_CONFIG" && '
        'test -w "$TEAMHARNESS_WORKSPACE" && test -w "$CODEX_HOME" && test -r "$MC_CONFIG_DIR/config.json"'],
        env=env, check=True)
PY
