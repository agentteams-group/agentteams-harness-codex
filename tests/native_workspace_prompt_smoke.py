"""Exercise workspace-prompt updates with a real App Server and Controller HTTP API."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from urllib.request import Request, urlopen

from agentteams_codex.client import Client
from agentteams_codex.config import prepare
from agentteams_codex.task_protocol import CONTEXT_ENV
from agentteams_codex.user_prompt import workspace_prompt_for_turn
from native_task_protocol_smoke import Collector


class ModelGateway(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append(payload)
        sequence = len(self.requests)
        item = {"id": f"msg_{sequence}", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": f"Fixture response {sequence}", "annotations": []}]}
        response = {"id": f"resp_{sequence}", "object": "response", "status": "completed", "output": [item],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event, data in (("response.created", {"response": {**response, "status": "in_progress"}}),
                            ("response.output_item.added", {"output_index": 0, "item": item}),
                            ("response.output_item.done", {"output_index": 0, "item": item}),
                            ("response.completed", {"response": response})):
            self.wfile.write(f"event: {event}\ndata: {json.dumps({'type': event, **data})}\n\n".encode())

    def log_message(self, *_):
        pass


def revision(content=None):
    address = os.environ["AGENTTEAMS_CONTROLLER_URL"].rstrip("/")
    name = os.environ["AGENTTEAMS_WORKER_CR_NAME"]
    url = f"{address}/api/v1/workers/{name}/prompt"
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["PROMPT_EDITOR_TOKEN"]})
    with urlopen(request, timeout=5) as response:
        prompt = json.load(response)
    if content is not None:
        request = Request(url, method="PUT", headers={**request.headers, "Content-Type": "application/json"},
                          data=json.dumps({"content": content, "etag": prompt["etag"]}).encode())
        with urlopen(request, timeout=5) as response:
            assert response.status == 204
    return prompt


def main():
    previous, updated = "workspace-prompt-old-53a9", "workspace-prompt-new-98c2"
    os.environ["CODEX_GATEWAY_KEY"] = "fixture-model-key"
    os.environ[CONTEXT_ENV] = json.dumps({"role": "worker", "sourceEvent": "$fixture", "sources": []})
    plugin = Path(os.environ["AGENTTEAMS_PLUGIN_DIR"])
    with (ThreadingHTTPServer(("127.0.0.1", 0), ModelGateway) as gateway,
          ThreadingHTTPServer(("127.0.0.1", 0), Collector) as collector,
          tempfile.TemporaryDirectory() as directory):
        for server in (gateway, collector):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        os.environ.update(AGENTTEAMS_OTEL_ENABLED="true", AGENTTEAMS_OTEL_CAPTURE_CONTENT="true",
                          OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=f"http://127.0.0.1:{collector.server_port}/v1/traces",
                          OTEL_EXPORTER_OTLP_TRACES_HEADERS="")
        try:
            root = Path(directory)
            home, workspace = root / ".codex", root / "workspace"
            workspace.mkdir()
            (root / "AGENTS.md").write_text("stale-agent-workspace-marker", encoding="utf-8")
            (workspace / "AGENTS.md").write_text("native-project-instructions-marker", encoding="utf-8")
            os.environ["CODEX_HOME"] = str(home)
            config = {"member": {"name": os.environ["AGENTTEAMS_WORKER_CR_NAME"], "role": "worker", "runtime": "codex"},
                      "desired": {"inlineConfig": {"identity": "legacy-inline-marker"},
                                  "model": {"model": "fixture-model", "gatewayUrl": f"http://127.0.0.1:{gateway.server_port}"}}}
            thread_id = None
            for sequence, marker in enumerate((None, previous, updated, ""), start=1):
                if marker is not None:
                    config["desired"]["promptSource"] = "workspace-v1"
                    revision(marker)
                    assert revision()["content"] == marker
                model, instructions = prepare(config, home, workspace, plugin)
                # The Bridge opens one App Server connection per turn and keeps
                # the native thread ID in its room journal.
                prompt = workspace_prompt_for_turn(config, "worker")
                with Client(workspace, env=os.environ.copy(), workspace_prompt=prompt) as client:
                    thread = client.open_thread(thread_id, workspace, model, instructions)
                    assert thread_id is None or thread["id"] == thread_id
                    thread_id = thread["id"]
                    turn = client.start(thread_id, f"Smoke run {sequence}")
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        event = client.next_event(deadline - time.monotonic())
                        if event.get("method") == "turn/completed" and event["params"]["turn"]["id"] == turn["id"]:
                            assert event["params"]["turn"]["status"] == "completed", event
                            break
                    else:
                        raise AssertionError("App Server did not finish the turn")
            legacy, first, second, empty = ModelGateway.requests
            assert "legacy-inline-marker" in json.dumps(legacy, ensure_ascii=False)
            for request, expected, forbidden in ((first, previous, updated), (second, updated, previous)):
                payload = json.dumps(request, ensure_ascii=False)
                counts = {marker: payload.count(marker) for marker in (expected, forbidden, "stale-agent-workspace-marker",
                          "legacy-inline-marker", "native-project-instructions-marker")}
                assert list(counts.values()) == [1, 0, 0, 0, 1], counts
                assert payload.count("Use your native TeamHarness task tool") == 1
            empty_request = json.dumps(empty, ensure_ascii=False)
            assert previous not in empty_request and updated not in empty_request, "Cleared prompt returned"
            assert empty_request.count("native-project-instructions-marker") == 1
            assert empty_request.count("Use your native TeamHarness task tool") == 1
            rollouts = list((home / "sessions").rglob("*.jsonl"))
            assert rollouts, "No native session archive found"
            for path in rollouts:
                history = path.read_text()
                assert previous not in history and updated not in history, "Workspace prompt persisted in native history"
            deadline = time.monotonic() + 10
            while "gen_ai.chat" not in json.dumps(Collector.payloads) and time.monotonic() < deadline:
                time.sleep(0.05)
            traces = json.dumps(Collector.payloads)
            assert "gen_ai.chat" in traces, "Native model trace missing"
            assert previous not in traces and updated not in traces, "Workspace prompt exported in traces"
            print(json.dumps({"threadId": thread_id, "modelRequests": 4, "promptHotUpdate": True, "clearedPrompt": True,
                              "nativeProjectInstructionsOnce": True, "teamHarnessPreserved": True,
                              "promptStoredInHistory": False, "promptExportedInTrace": False}))
        finally:
            gateway.shutdown()
            collector.shutdown()


if __name__ == "__main__":
    main()
