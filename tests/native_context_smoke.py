"""Offline: actual App Server, local fixture Responses endpoint, isolated Codex home."""
import json
import os
from pathlib import Path
from http.server import ThreadingHTTPServer
import tempfile
import threading
from unittest.mock import patch

from agentteams_codex.bridge import Bridge, Journal
from agentteams_codex.chat_context import ChatContext
from agentteams_codex.client import Client
from agentteams_codex.config import prepare
from agentteams_codex.task_protocol import CONTEXT_ENV
from native_model_fixture import Model


def send(client, thread):
    turn = client.start(thread, "Test user request")
    while True:
        event = client.next_event(30)
        if event.get("method") == "turn/completed" and event["params"]["turn"]["id"] == turn["id"]:
            assert event["params"]["turn"]["status"] == "completed"
            return


def main():
    Model.sent_tool = True
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server, tempfile.TemporaryDirectory() as directory:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        root = Path(directory)
        home, workspace = root / ".codex", root / "work"
        home.mkdir()
        workspace.mkdir()
        plugin = Path("/opt/agentteams/plugins/teamharness")
        room = "!fixture:test"
        config = {"member": {"role": "manager", "runtime": "codex"}, "desired": {"model": {
            "model": "gpt-5.3-codex", "gatewayKey": "fixture", "gatewayUrl": f"http://127.0.0.1:{server.server_port}"}}}
        env = {**os.environ, "HOME": str(root), "CODEX_HOME": str(home), "CODEX_GATEWAY_KEY": "fixture",
               "AGENTTEAMS_PLUGIN_DIR": str(plugin),
               CONTEXT_ENV: json.dumps({"role": "manager", "sourceEvent": "$fixture", "sources": []})}
        with patch.dict(os.environ, env, clear=True):
            model, instructions = prepare(config, home, workspace, plugin)
            with Client(workspace, env=env) as client:
                thread = client.open_thread(None, workspace, model, instructions)["id"]
                send(client, thread)
            bridge = Bridge.__new__(Bridge)
            bridge.home, bridge.workspace, bridge.plugin = home, workspace, plugin
            bridge.config, bridge.runtime_path = config, root / "runtime.yaml"
            bridge.managed, bridge.rooms = None, {room: "personal"}
            bridge.room_turns, bridge.running = {}, {}
            bridge.config_lock, bridge.stop = threading.RLock(), threading.Event()
            bridge.journal = Journal(root / "journal.json")
            bridge.journal.data["rooms"][room] = thread
            control = ChatContext(bridge)
            before = control.request(room, "get")
            print("before", before, flush=True)
            assert before["status"] == "ready"
            assert control.request(room, "compact")["status"] == "compacting"
            control.schedule(bridge.running)
            bridge.running[room].join(40)
            assert not bridge.running[room].is_alive()
            after = control.request(room, "get")
            print("after", after, flush=True)
            assert after["status"] == "ready" and after["used_tokens"] != before["used_tokens"]
            assert (root / "codex-state.tar.gz").exists()
            assert control.request(room, "compact") == after
            assert not control.queued
            assert len(Model.requests) == 2
            with Client(workspace, env=env) as client:
                assert client.open_thread(thread, workspace, model, instructions)["id"] == thread
                send(client, thread)
            assert len(Model.requests) == 3 and "CONTINUED_OK" in json.dumps(Model.requests[-1]["input"])
        server.shutdown()
    print("Native context smoke passed")


if __name__ == "__main__":
    main()
