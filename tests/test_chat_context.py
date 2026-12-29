import hmac
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from agentteams_codex.chat_context import ChatContext, context_handler, usage, compact_thread
from agentteams_codex.tool_progress import ToolProgress
from agentteams_codex.native_input import rollout_digest


ROOM = "!conversation:test"
TOKEN = "matrix-access"
AUTH = {"Authorization": "Bearer " + hmac.digest(TOKEN.encode(), b"agentteams:chat-context:v1", "sha256").hex()}
ROOT = "/api/v1/chat/context"


class ContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.thread = str(uuid4())
        path = self.path = home / "sessions" / f"rollout-test-{self.thread}.jsonl"
        path.parent.mkdir()
        self.write("session_meta", {"id": self.thread})
        self.count(342)
        self.bridge = SimpleNamespace(
            home=home, workspace=home, matrix=SimpleNamespace(token=TOKEN), rooms={ROOM: "personal"},
            room_turns={}, running={}, managed=None, user_id="@agent:test", config={},
            journal=SimpleNamespace(data={"rooms": {ROOM: self.thread}, "events": {}}, save=Mock()),
            native_client=Mock(), stop=threading.Event(), last_sync=time.time(), persist_codex=Mock())
        self.context = self.bridge.context = ChatContext(self.bridge)

    def write(self, kind, payload):
        with self.path.open("a") as f:
            f.write(json.dumps({"type": kind, "payload": payload}) + "\n")

    def count(self, value):
        self.write("event_msg", {"type": "token_count", "info": {
            "total_token_usage": {"total_tokens": 900000},
            "last_token_usage": {"total_tokens": value}, "model_context_window": 4096}})

    def test_switch_isolates_native_thread_without_mutating_history(self):
        for previous in ("agentteams", "openai"):
            self.path.write_text("")
            self.write("session_meta", {"id": self.thread, "model_provider": previous,
                                        "cwd": "/root/previous/workspace"})
            self.count(342)
            for current in ("agentteams", "openai"):
                with self.subTest(previous=previous, current=current), patch(
                        "agentteams_codex.chat_context.responses_gateway",
                        return_value="https://gateway.test/v1" if current == "agentteams" else None):
                    if previous == current:
                        self.assertEqual(self.context._thread(ROOM), self.thread)
                    else:
                        self.assertIsNone(self.context._thread(ROOM))
                        self.assertEqual(self.context.request(ROOM, "get"), {"status": "unavailable"})
                    self.assertEqual(self.bridge.journal.data["rooms"][ROOM], self.thread)
                    self.assertTrue(self.path.exists())

    def test_latest_usage_skips_large_images_partial_and_precompact_counts(self):
        self.write("response_item", {"text": "X" * 500000})
        self.assertEqual(self.context.request(ROOM, "get"),
                         {"status": "ready", "used_tokens": 342, "window_tokens": 4096})
        self.write("compacted", {"text": "history" * 50000})
        self.assertEqual(usage(self.path), {})
        self.count(100)
        self.write("event_msg", {"type": "token_count", "info": None})
        with self.path.open("a") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"total_tokens": 42}, "model_context_window": 999}}}))
        self.assertEqual(usage(self.path), {"used_tokens": 100, "window_tokens": 4096})

    def test_fresh_joined_room_has_empty_context_without_compaction(self):
        self.bridge.config = {"desired":{"model":{"model":"qwen3.6-plus"}}}
        self.bridge.journal.data["rooms"].clear()
        self.assertEqual(self.context.request(ROOM,"get"),
                         dict(status="unavailable",used_tokens=0,window_tokens=258400))
        self.assertEqual(self.context.request("!other:test","get"),dict(status="unavailable"))
        self.assertEqual(self.context.request(ROOM,"compact"),dict(status="unavailable"))
        self.assertFalse(self.context.queued)

    def test_isolation_and_queue(self):
        self.assertEqual(self.context.request("!not-joined:test", "compact"), {"status": "unavailable"})
        self.bridge.room_turns[ROOM] = {"thread_id": self.thread, "event": {"room_id": ROOM, "event_id": "$source"}}
        self.bridge.running[ROOM] = threading.current_thread()
        self.assertEqual(self.context.request(ROOM, "get")["status"], "busy")
        for action in ("compact", "compact", "get"):
            self.assertEqual(self.context.request(ROOM, action)["status"], "queued")
        self.context.schedule(self.bridge.running)
        self.bridge.native_client.assert_not_called()
        self.assertEqual(self.context.request(ROOM, "cancel")["status"], "busy")
        self.assertEqual(self.context.request(ROOM, "compact")["status"], "queued")
        self.bridge.room_turns.clear()
        self.bridge.running.clear()
        self.bridge.journal.data["rooms"][ROOM] = str(uuid4())
        self.context.schedule(self.bridge.running)
        self.bridge.running[ROOM].join()
        self.bridge.native_client.assert_not_called()

    def test_managed_usage_and_compaction_survive_config_updates(self):
        self.bridge.managed = SimpleNamespace(joined={ROOM})
        self.bridge.config = {"metadata": {"generation": 40}, "member": {"role": "leader"}}
        self.bridge.native_client = MagicMock()
        binding = {"owner": self.bridge.user_id, "config": 38, "event_id": "$previous",
                   "digest": rollout_digest(self.bridge.home, self.thread)}
        self.bridge.journal.data.update(room_threads={ROOM: binding},
            events={"$previous": {"event": {"room_id": ROOM}, "thread_id": self.thread, "status": "completed"}})
        self.assertEqual(self.context.request(ROOM, "get")["status"], "ready")
        with patch("agentteams_codex.chat_context.compact_thread", side_effect=lambda *_: self.count(100)) as compact:
            self.assertEqual(self.context.request(ROOM, "compact")["status"], "compacting")
            self.context.schedule(self.bridge.running)
            self.bridge.running[ROOM].join()
            self.assertEqual(compact.call_args.args[1], self.thread)
        self.assertEqual(binding["digest"], rollout_digest(self.bridge.home, self.thread))
        self.assertEqual(self.context.request(ROOM, "get")["used_tokens"], 100)
        binding["owner"] = "@other:test"
        self.assertEqual(self.context.request(ROOM, "get")["status"], "unavailable")

    def test_managed_digest_guard(self):
        self.bridge.managed = SimpleNamespace(joined={ROOM})
        self.bridge.journal.data.update(room_threads={ROOM: {
            "owner": self.bridge.user_id, "event_id": "$previous", "digest": "stale"}},
            events={"$previous": {"event": {"room_id": ROOM}, "thread_id": self.thread, "status": "completed"}})
        self.context.request(ROOM, "compact")
        self.context.schedule(self.bridge.running)
        if ROOM in self.bridge.running:
            self.bridge.running[ROOM].join()
        self.bridge.native_client.assert_not_called()

    def test_authenticated_http(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), context_handler(self.bridge)) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            def send(method, path, body=None, headers=AUTH):
                conn.request(method, path, body, headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            try:
                self.assertEqual(send("GET", "/healthz", headers={})[0], 200)
                self.assertEqual(send("GET", ROOT+"?room_id="+ROOM, headers={})[0], 401)
                self.assertEqual(send("POST", ROOT+"/compact", "{}", {"Authorization":"Bearer "+TOKEN})[0], 401)
                self.assertEqual(send("POST", ROOT+"/compact", "{}")[0], 400)
                code, data = send("GET", ROOT+"?room_id="+ROOM)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(data)["used_tokens"], 342)
                self.assertNotIn(self.thread.encode(), data)
                self.assertNotIn(TOKEN.encode(), data)
            finally:
                server.shutdown()

    def test_native_turn_requires_matching_completed_compaction(self):
        client = Mock()
        client.request.return_value = {"thread": {"id": self.thread}}
        client.next_event.side_effect = [
            {"method": "turn/started", "params": {"threadId": self.thread, "turn": {"id":"one"}}},
            {"method": "item/completed", "params": {"threadId": "another", "turnId":"one", "item": {"type":"contextCompaction"}}},
            {"method": "turn/completed", "params": {"threadId": self.thread, "turn": {"id":"one", "status":"completed"}}}]
        with self.assertRaises(RuntimeError):
            compact_thread(client, self.thread, self.bridge.stop)

    def test_progress_stays_on_original_run_no_raw_context(self):
        matrix = Mock()
        matrix.send_content.return_value = "$card"
        tool = ToolProgress(matrix, {"room_id": ROOM, "event_id": "$source"}, "run")
        item = {"type":"contextCompaction", "id":"compact-1", "summary":"PRIVATE"}
        tool.update("item/started", item)
        tool.update("item/completed", item)
        start, end = (call.args[1] for call in matrix.send_content.call_args_list)
        self.assertEqual(end["m.relates_to"]["event_id"], "$card")
        for content, status in ((start, "running"), (end, "succeeded")):
            run = content["org.agentteams.run"]
            self.assertEqual(run["run_id"], "run")
            block, = run["blocks"]
            self.assertEqual((block["tool_name"], block["status"]), ("context_compaction", status))
            self.assertNotIn("PRIVATE", json.dumps(content))
