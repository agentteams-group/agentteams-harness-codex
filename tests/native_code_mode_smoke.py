"""Exercise the packaged App Server, its sibling host and a nested command offline."""
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading

from agentteams_codex.client import Client
from native_model_fixture import Model


with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
    home = Path(tmp) / "home"
    work = Path(tmp) / "workspace"
    home.mkdir()
    work.mkdir()
    Model.code_mode = True
    Model.tool_command = "agt get teams --help >/dev/null && printf 'host-%s' ok"
    (home / "config.toml").write_text(
        'model = "test-model"\nmodel_provider = "fixture"\n'
        '[sandbox_workspace_write]\nnetwork_access = true\nexclude_slash_tmp = true\n'
        '[features]\ncode_mode = true\ncode_mode_only = true\n'
        '[model_providers.fixture]\nname = "fixture"\n'
        f'base_url = "http://127.0.0.1:{model.server_port}"\n'
        'env_key = "CODEX_GATEWAY_KEY"\nwire_api = "responses"\n'
    )
    env = dict(os.environ, HOME=str(home), CODEX_HOME=str(home), CODEX_GATEWAY_KEY="fixture")
    threading.Thread(target=model.serve_forever, daemon=True).start()
    try:
        with Client(work, env=env, command=["/usr/local/bin/codex-app-server"]) as client:
            thread = client.open_thread(None, work, "test-model", "Check tool availability")["id"]
            client.start(thread, "Run the fixture command")
            while client.next_event(30).get("method") != "turn/completed":
                pass
    finally:
        model.shutdown()
    outputs = [item.get("output") for req in Model.requests for item in req.get("input", [])
               if item.get("type") == "custom_tool_call_output" and item.get("call_id") == "call_control"]
    assert "host-ok" in json.dumps(outputs), outputs
    print("Code mode command confirmed")
