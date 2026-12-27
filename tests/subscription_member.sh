#!/bin/bash
set -euo pipefail
test "$(id -u)" = 10302
test ! -r /var/lib/codex-chatgpt
/opt/venv/bin/python -I - <<'PY'
import socket
for op in ["grant", "refresh", "start", "status", "logout", "models"]:
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(5)
        peer.connect("/run/at-chatgpt.sock")
        peer.sendall(('["%s","11111111111111111111111111111111"]\n' % op).encode())
        assert peer.recv(4096) == b""
PY
touch /home/member/checked
exec sleep 40
