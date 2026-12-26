"""The subscription is a launch mode, never inferred from workspace content."""
import json
import os
import socket


def member_runtime():
    return "codex-chatgpt" if os.getenv("AGENTTEAMS_CODEX_SUBSCRIPTION") == "1" else "codex"


def turn_grant():
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30)
        stream.connect("/run/at-chatgpt.sock")
        stream.sendall(b'["grant",""]\n')
        return json.loads(stream.makefile().readline(65536))
