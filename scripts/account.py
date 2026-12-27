"""Container-private Codex account control. Only the bridge PID can request a turn grant."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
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
    def __init__(self, cli, generation_path=None):
        self.generation_path = generation_path
        self.rotate()
        self.paused = ROOT / "signed-out"
        self.cli = cli
        self.pending = None

    def rotate(self):
        # Non-secret revocation marker. Only the root supervisor can replace it.
        self.generation = secrets.token_hex(16)
        if self.generation_path:
            temp = self.generation_path.with_suffix(".tmp")
            temp.write_text(self.generation)
            temp.chmod(0o644)
            temp.replace(self.generation_path)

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
                if message["params"].get("success") is True:
                    self.paused.unlink(missing_ok=True)
                return
        if time.monotonic() > self.pending[2]:
            self.cancel()

    def cancel(self):
        self.paused.touch(mode=0o600)
        result = self.cli.request("account/login/cancel", {"loginId": self.pending[1]})
        if result.get("status") not in ("canceled", "notFound"):
            raise ValueError()
        if result.get("status") == "notFound" and self.authenticated():
            # A completion raced cancellation. Do not adopt the late session.
            self.cli.request("account/logout", {})
        self.pending = None

    def authenticated(self, *, force=False):
        account = self.cli.request("account/read", {"refreshToken": force}).get("account") or {}
        return account.get("type") == "chatgpt"

    def action(self, action, ticket):
        if action == "cancel":
            if self.pending and self.pending[0] == ticket:
                self.cancel()
            elif not self.pending and not self.paused.exists() and self.authenticated():
                raise ValueError("already signed in")
            return {}
        if action == "logout":
            # Stop existing tasks before touching the network. Failed logout must
            # not re-enable old turns, even after a supervisor restart.
            self.paused.touch(mode=0o600)
            self.rotate()
            if self.pending:
                self.cancel()
            self.cli.request("account/logout", {})
            if self.authenticated():
                raise ValueError()
            return {"authenticated": False}
        self.poll()
        if self.pending:
            if action == "status":
                return {"reason": "pending"}
            raise ValueError()
        if action == "refresh":
            generation, _, previous = ticket.partition(":")
            if generation != self.generation or not re.fullmatch("[a-f0-9]{64}", previous):
                raise ValueError()
        if self.paused.exists():
            if action == "status":
                return {"authenticated": False}
            if action != "start":
                raise ValueError()
            if self.authenticated():
                self.cli.request("account/logout", {})
        # A turn grant uses the CLI cache. Only a rejected access token
        # requests a forced rotation from the owning CLI.
        force = False
        if action == "refresh":
            # Another active turn may have already rotated the credential.
            current = json.loads((ROOT / "auth.json").read_text())["tokens"]["access_token"]
            force = hashlib.sha256(current.encode()).hexdigest() == previous
        signed_in = self.authenticated(force=force)
        if action == "status":
            return {"authenticated": signed_in}
        if action == "start" and not signed_in:
            self.paused.touch(mode=0o600)
            self.rotate()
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
        if action in ("grant", "refresh") and signed_in:
            # Only the CLI manages and refreshes its own private file. Never
            # forward the refresh token, ID token, profile or login challenge.
            tokens = json.loads((ROOT / "auth.json").read_text())["tokens"]
            if action == "refresh" and hashlib.sha256(tokens["access_token"].encode()).hexdigest() == previous:
                raise ValueError("renewal failed")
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
            if action in ("grant", "refresh"):
                if uid != MEMBER or pid != self.server.member.pid or self.server.member.poll() is not None:
                    return
            elif uid != 0 or not re.fullmatch("[a-f0-9]{32}", ticket):
                return
            result = self.server.account.action(action, ticket)
            if action in ("grant", "refresh"):
                result["generation"] = self.server.account.generation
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
        server.account = Account(cli, Path("/run/at-chatgpt.generation"))
        server.timeout = 1
        member = server.member = subprocess.Popen(["/bin/bash", "/opt/agentteams/entrypoint.sh"],
            user=MEMBER, group=MEMBER, extra_groups=[], cwd=home,
            env={**os.environ, "HOME": str(home), "AGENTTEAMS_WORKER_HOME": str(home),
                 "AGENTTEAMS_LOG_DIR": "/home/member/.runtime-logs"})
        signal.signal(signal.SIGTERM, lambda *_: member.terminate())
        while member.poll() is None:
            server.handle_request()
            try:
                server.account.poll()
            except (TimeoutError, OSError, ValueError, RuntimeError):
                # Keep serving logout and status if the CLI is temporarily unavailable.
                time.sleep(0.25)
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
