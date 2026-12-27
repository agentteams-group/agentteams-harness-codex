#!/bin/bash
# Exercise the actual CLI and kernel peer checks without login, storage or network.
set -euo pipefail
cd "$(dirname "$0")/.."
image=${1:?supply a local Codex Harness image}
docker run --pull never --rm -i --network none --entrypoint /bin/bash \
    --tmpfs /var/lib/codex-chatgpt:mode=0700 \
    -v "$PWD/src/agentteams_codex:/opt/venv/lib/python3.11/site-packages/agentteams_codex:ro" \
    -v "$PWD/scripts/account.py:/opt/at/account.py:ro" \
    -v "$PWD/tests/subscription_member.sh:/opt/agentteams/entrypoint.sh:ro" \
    -e AGENTTEAMS_CODEX_SUBSCRIPTION=1 "$image" <<'OFFLINE'
set -euo pipefail
codex --version
ctl() { /opt/venv/bin/python -I /opt/at/account.py "$@" ; }
ctl serve &
broker=$!
for attempt in {1..100}; do
    kill -0 "$broker"
    if test -f /home/member/checked; then break; fi
    sleep 0.1
done
test -f /home/member/checked
ticket=11111111111111111111111111111111
ctl status "$ticket" | grep -q '"authenticated": false'
if ctl models "$ticket"; then exit 1; fi
if ctl grant "$ticket"; then exit 1; fi
ctl cancel "$ticket" >/dev/null
/opt/venv/bin/python -I - <<'PYTEST' &
from agentteams_codex.client import Client
from pathlib import Path
import signal, subprocess, threading
client = object.__new__(Client)
client._generation = Path("/run/at-chatgpt.generation").read_text()
client._lease_closed = threading.Event()
client.proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
threading.Thread(target=client._watch_lease, daemon=True).start()
Path("/tmp/lease-ready").touch()
assert client.proc.wait(timeout=10) == -signal.SIGKILL
PYTEST
watcher=$!
for attempt in {1..50}; do
    if test -f /tmp/lease-ready; then break; fi
    sleep 0.1
done
test -f /tmp/lease-ready
ctl logout "$ticket" | grep -q '"authenticated": false'
wait "$watcher"
test ! -e /home/member/.codex/auth.json
echo "Offline subscription isolation passed"
OFFLINE
