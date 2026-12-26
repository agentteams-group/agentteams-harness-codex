"""Container-private Codex account control. Only the bridge PID can request a turn grant."""
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import time

from agentteams_codex.client import Client

ROOT = Path("/var/lib/codex-chatgpt")
SOCKET = "/run/at-chatgpt.sock"
PAGE = "https://auth.openai.com/codex/device"
MEMBER = 10302


class Account:
    def __init__(self, cli):
        self.cli = cli
        self.pending = None

    def poll(self):
        if not self.pending:
            return
        while True:
            try:
                message = self.cli.next_event(timeout=0.02)
            except TimeoutError:
                break
            if (message.get("method") == "account/login/completed"
                    and message["params"].get("loginId") == self.pending[1]):
                self.pending = None
                return
        if time.monotonic() > self.pending[2]:
            self.cancel()

    def cancel(self):
        self.cli.request("account/login/cancel", {"loginId": self.pending[1]})
        self.pending = None

    def authenticated(self):
        account = self.cli.request("account/read", {"refreshToken": True}).get("account") or {}
        return account.get("type") == "chatgpt"

    def action(self, action, ticket):
        self.poll()
        if action == "cancel":
            if self.pending and self.pending[0] == ticket:
                self.cancel()
            return {}
        if action == "logout":
            if self.pending:
                self.cancel()
            self.cli.request("account/logout", {})
            if self.authenticated():
                raise ValueError()
            return {"authenticated": False}
        if self.pending:
            if action == "status" and self.pending[0] == ticket:
                return {"reason": "pending"}
            raise ValueError()
        signed_in = self.authenticated()
        if action == "status":
            return {"authenticated": signed_in}
        if action == "start" and not signed_in:
            challenge = self.cli.request("account/login/start", {"type": "chatgptDeviceCode"})
            self.pending = (ticket, challenge["loginId"], time.monotonic() + 600)
            if (challenge.get("type") != "chatgptDeviceCode" or challenge.get("verificationUrl") != PAGE
                    or not re.fullmatch("[A-Z0-9]{4}-[A-Z0-9]{4,5}", challenge.get("userCode", ""))):
                self.cancel()
                raise ValueError()
            return {"url": PAGE, "deviceCode": challenge["userCode"]}
        if action == "models" and signed_in:
            models = []
            cursor = None
            for _ in range(8):
                page = self.cli.request("model/list", {"cursor": cursor, "includeHidden": False})
                for row in page["data"]:
                    model = row["model"]
                    if row.get("hidden") or not re.fullmatch("[a-z0-9][a-z0-9._-]{0,95}", model):
                        continue
                    efforts = [e["reasoningEffort"] for e in row.get("supportedReasoningEfforts", [])
                               if e.get("reasoningEffort") in {"low", "medium", "high", "xhigh", "max", "ultra", "persistent"}]
                    models.append({"id": model, "name": model, "efforts": efforts})
                cursor = page.get("nextCursor")
                if not cursor:
                    return {"models": models}
            raise ValueError()
        if action == "grant" and signed_in:
            # Only the CLI manages and refreshes its own private file. Never
            # forward the refresh token, ID token, profile or login challenge.
            tokens = json.loads((ROOT / "auth.json").read_text())["tokens"]
            if tokens.get("account_id") and tokens.get("access_token"):
                return {"type": "chatgptAuthTokens", "chatgptAccountId": tokens["account_id"],
                        "accessToken": tokens["access_token"]}
        raise ValueError()


class Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            pid, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            action, ticket = json.loads(self.rfile.readline(256))
            if action == "grant":
                if uid != MEMBER or pid != self.server.member.pid or self.server.member.poll() is not None:
                    return
            elif uid != 0 or not re.fullmatch("[a-f0-9]{32}", ticket):
                return
            result = self.server.account.action(action, ticket)
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except Exception:
            # Never echo RPC errors or credentials.
            return


def run():
    if os.getuid() or not ROOT.is_mount():
        raise RuntimeError("private account mount required")
    os.umask(0o077)
    ROOT.chmod(0o700)
    if ROOT.stat().st_uid:
        raise ValueError()
    home = Path("/home/member")
    home.mkdir(mode=0o700, exist_ok=True)
    os.chown(home, MEMBER, MEMBER)
    if ready := os.getenv("AGENTTEAMS_SUPERVISOR_READY_FILE"):
        os.chown(Path(ready).parent, MEMBER, MEMBER)
    Path(SOCKET).unlink(missing_ok=True)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(ROOT), "CODEX_HOME": str(ROOT)}
    with Client(Path("/"), command=["/usr/local/bin/codex", "app-server"], env=env,
                config_args=["-c", 'cli_auth_credentials_store="file"'], private=True, timeout=25) as cli, \
            socketserver.UnixStreamServer(SOCKET, Handler) as server:
        os.chmod(SOCKET, 0o660)
        os.chown(SOCKET, 0, MEMBER)
        server.account = Account(cli)
        server.timeout = 1
        member = server.member = subprocess.Popen(["/bin/bash", "/opt/agentteams/entrypoint.sh"],
            user=MEMBER, group=MEMBER, extra_groups=[], cwd=home,
            env={**os.environ, "HOME": str(home), "AGENTTEAMS_WORKER_HOME": str(home),
                 "AGENTTEAMS_LOG_DIR": "/home/member/.runtime-logs"})
        signal.signal(signal.SIGTERM, lambda *_: member.terminate())
        while member.poll() is None:
            server.handle_request()
            server.account.poll()
        return member.returncode


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["serve"]:
            sys.exit(run())
        if len(sys.argv) != 3 or sys.argv[1] not in {"start", "cancel", "status", "logout", "models"}:
            sys.exit(1)
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(50)
            stream.connect(SOCKET)
            stream.sendall(json.dumps(sys.argv[1:]).encode() + b"\n")
            print(json.dumps(json.loads(stream.makefile().readline(65536))))
    except Exception:
        sys.exit(1)
