"""Launch the prompt-enabled App Server as a separate Linux principal."""

from contextlib import contextmanager, nullcontext
from itertools import count
import os
from pathlib import Path
import stat
from threading import Lock
import tempfile

from agentteams_prompt_origin import prompt_origin_relay


SIGNER_ENV = "AGENTTEAMS_CODEX_PROMPT_ORIGIN_SIGNER"
SOCKET_ENV = "AGENTTEAMS_PROMPT_ORIGIN_SOCKET"


class ProtectedTurns:
    def __init__(self, home, workspace):
        self.home = home
        self.workspace = workspace
        self.signer = os.getenv(SIGNER_ENV)
        self.uids = count(20000)
        self.lock = Lock()
        if self.signer:
            parent = home.parent
            if os.geteuid() != 0 or parent.is_relative_to("/root"):
                raise RuntimeError("Protected Codex turns require a dedicated home outside /root")
            info = Path(self.signer).stat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                raise RuntimeError("Protected Codex turns require a root-only external signer socket")
            parent.chmod(0o755)

    @contextmanager
    def launch(self, env, event_id="", agent="", scope=None, barrier=None, origin_active=lambda: True):
        """Reserve a distinct user until the App Server and its tools exit."""
        if not self.signer:
            yield env, None
            return
        with self.lock:
            uid = next(self.uids)
            if uid >= 60000:
                raise RuntimeError("The protected Codex process reached its native turn identity limit")
            for directory in (self.home, self.workspace):
                for root, dirs, files, fd in os.fwalk(directory, follow_symlinks=False):
                    os.fchown(fd, uid, 1000)
                    for name in files:
                        os.chown(name, uid, 1000, dir_fd=fd, follow_symlinks=False)
                    for name in dirs:
                        if os.path.islink(Path(root) / name):
                            os.chown(name, uid, 1000, dir_fd=fd, follow_symlinks=False)
            if barrier:
                os.chown(barrier.directory.name, uid, 1000)
                os.chown(barrier.path, uid, 1000)
            env = {name: value for name, value in env.items() if name not in (SIGNER_ENV, SOCKET_ENV)}
            if scope:
                os.chown(scope.path, uid, 1000, follow_symlinks=False)
            skills = self.home.parent / ".agents"
            if skills.is_dir():
                skills.chmod(0o755)
                (skills / "skills").chmod(0o755)
            relay = (prompt_origin_relay(self.signer, agent, event_id, uid, active=origin_active)
                     if event_id else nullcontext())
            with tempfile.TemporaryDirectory(prefix="at-codex-tool-") as directory, relay as path:
                directory = Path(directory)
                directory.chmod(0o711)
                runtime = directory / "runtime.yaml"
                runtime.write_bytes(Path(env["TEAMHARNESS_RUNTIME_CONFIG"]).read_bytes())
                os.chown(runtime, 0, 1000)
                runtime.chmod(0o640)
                env["TEAMHARNESS_RUNTIME_CONFIG"] = str(runtime)
                # Stage only this turn's archive under its own UID. Keep the
                # bridge journal and runtime configuration private.
                staging = directory / "checkpoint"
                staging.mkdir(mode=0o700)
                os.chown(staging, uid, 1000)
                env["AGENTTEAMS_CODEX_CHECKPOINT_DIR"] = str(staging)
                returns = directory / "native-tool-returns"
                returns.mkdir(mode=0o700)
                os.chown(returns, uid, 1000)
                mc_home = Path(env.get("MC_CONFIG_DIR") or self.home.parent / ".mc")
                mc_config = mc_home / "config.json"
                if mc_config.is_file():
                    mc = directory / "mc"
                    mc.mkdir(mode=0o700)
                    os.chown(mc, uid, 1000)
                    (mc / "config.json").write_bytes(mc_config.read_bytes())
                    os.chown(mc / "config.json", uid, 1000)
                    (mc / "config.json").chmod(0o600)
                    env["MC_CONFIG_DIR"] = str(mc)
                token_path = Path(env.get("AGENTTEAMS_AUTH_TOKEN_FILE") or "/var/run/secrets/agentteams/token")
                if token_path.is_file():
                    token = directory / "token"
                    token.write_bytes(token_path.read_bytes())
                    os.chown(token, uid, 1000)
                    token.chmod(0o400)
                    env["AGENTTEAMS_AUTH_TOKEN_FILE"] = str(token)
                if path:
                    env[SOCKET_ENV] = path
                yield env, ["setpriv", "--reuid", str(uid), "--regid", "1000",
                            "--clear-groups", "--no-new-privs", "codex-app-server"]
