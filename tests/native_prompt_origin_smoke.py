"""Run a real Codex shell command with a turn relay and an unprivileged tool UID."""

from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from agentteams_codex.client import Client
from native_model_fixture import Model


def run(cli, target, source_file, etag):
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory(prefix="codex-prompt-origin-", dir="/home/node")))
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        codex_home = root / ".codex"
        workspace = root / "workspace"
        codex_home.mkdir()
        workspace.mkdir()
        prompt = workspace / "AGENTS.md"
        shutil.copyfile(source_file, prompt)
        (codex_home / "config.toml").write_text(
            'model = "test-model"\nmodel_provider = "fixture"\napproval_policy = "never"\n'
            'sandbox_mode = "workspace-write"\n'
            '[model_providers.fixture]\nname = "fixture"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}"\n'
            'env_key = "CODEX_GATEWAY_KEY"\nwire_api = "responses"\n'
            '[sandbox_workspace_write]\nnetwork_access = true\n'
        )
        for path in (root, codex_home, codex_home / "config.toml", workspace, prompt):
            os.chown(path, 1000, 1000)
        root.chmod(0o755)
        environment = {name: os.environ[name] for name in (
            "PATH", "PYTHONPATH", "AGENTTEAMS_CONTROLLER_URL", "AGENTTEAMS_AUTH_TOKEN", "AGENTTEAMS_PROMPT_ORIGIN_SOCKET",
        )}
        environment.update(HOME=str(root), CODEX_HOME=str(codex_home), CODEX_SANDBOX_MODE="workspace-write",
                           CODEX_GATEWAY_KEY="fixture", CODEX_APPROVAL_POLICY="never")
        arguments = [cli, "prompt", "set", "--worker", target, "--file", str(prompt), "--etag", etag]
        Model.tool_command = shlex.join(arguments)
        foreign_uid = subprocess.run(
            ["setpriv", "--reuid", "65534", "--regid", "65534", "--clear-groups", "--no-new-privs", *arguments],
            env=environment, capture_output=True, text=True, timeout=10,
        )
        assert foreign_uid.returncode != 0 and "connect to Harness prompt relay: " in foreign_uid.stderr, foreign_uid

        tool_command = ["setpriv", "--reuid", "1000", "--regid", "1000", "--clear-groups", "--no-new-privs",
                        "codex-app-server"]
        outputs = []
        completed_types = []
        # The fixture uses a different Linux UID for the native tool process.
        # The parent test owns the signing key and the protected relay.
        with Client(workspace, command=tool_command, env=environment) as client:
            thread = client.open_thread(None, workspace, "test-model", "Run the fixture command")["id"]
            client.start(thread, "Run the fixture command")
            while True:
                event = client.next_event(20)
                if event.get("method") == "item/completed":
                    item = event["params"]["item"]
                    completed_types.append(item["type"])
                    if item["type"] == "commandExecution":
                        outputs.append((item.get("exitCode"), item.get("aggregatedOutput")))
                if event.get("method") == "turn/completed":
                    assert event["params"]["turn"]["status"] == "completed", event
                    break
        returned = [item.get("output") for request in Model.requests for item in request.get("input", [])
                    if isinstance(item, dict) and item.get("type") == "function_call_output"]
        assert len(outputs) == 1 and outputs[0][0] == 0, (outputs, completed_types, returned)
        print("PASS: native Codex shell used the protected prompt relay")


if __name__ == "__main__":
    run(*sys.argv[1:])
