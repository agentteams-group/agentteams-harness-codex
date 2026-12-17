import json
import queue
import sys
import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agentteams_codex.client import Client, CodexError, RequestRejected, completed_answer

FAKE = """import json, sys
for line in sys.stdin:
 m=json.loads(line)
 if "id" not in m: continue
 method=m["method"]
 if method=="initialize": result={}
 elif method=="thread/start": result={"thread":{"id":"thread-1"}}
 elif method=="turn/start":
  print(json.dumps({"method":"item/completed","params":{"item":{"type":"agentMessage","text":"result"}}}),flush=True)
  result={"turn":{"id":"turn-1"}}
 else:
  print(json.dumps({"id":m["id"],"error":{"message":"unsupported"}}),flush=True)
  continue
 print(json.dumps({"id":m["id"],"result":result}),flush=True)
"""


class ClientTests(unittest.TestCase):
    def test_reasoning_delta_only_queues_a_timestamped_activity_signal(self):
        client = Client.__new__(Client)
        client.messages = queue.Queue()
        ids = {"itemId": "r", "threadId": "thread", "turnId": "turn"}
        client.proc = Mock(stdout=[json.dumps({"method": "item/reasoning/textDelta",
                                   "params": {**ids, "delta": text, "contentIndex": 0}})
                                   for text in ("", "private")])
        client._read()
        event = client.messages.get_nowait()
        self.assertEqual(event["params"], ids)
        self.assertGreater(event["_agentteams_received_ns"], 0)
        self.assertIsInstance(client.messages.get_nowait(), CodexError)

    def test_bailian_summary_uses_one_delta_source_per_item(self):
        client = Client.__new__(Client)
        client.messages = queue.Queue()
        ids = {"threadId": "thread", "turnId": "turn"}
        def frame(item, source, text):
            index = "contentIndex" if source == "textDelta" else "summaryIndex"
            return json.dumps({"method": "item/reasoning/" + source,
                               "params": {**ids, "itemId": item, index: 0, "delta": text}})
        client.proc = Mock(stdout=[frame("a", "textDelta", ""), frame("a", "textDelta", "核对"),
                                   frame("b", "summaryTextDelta", "同步"),
                                   frame("a", "summaryTextDelta", "核对范围"),
                                   frame("a", "textDelta", "范围"), frame("b", "textDelta", "同步")])
        client._read(bailian_summaries=True)
        for item, text in [("a", "核对"), ("b", "同步"), ("a", "范围")]:
            event = client.messages.get_nowait()
            self.assertEqual(event["method"], "item/reasoning/summaryTextDelta")
            self.assertEqual(event["params"], {**ids, "itemId": item, "summaryIndex": 0, "delta": text})
            self.assertGreater(event["_agentteams_received_ns"], 0)
        self.assertIsInstance(client.messages.get_nowait(), CodexError)

    def test_recovered_public_reply_excludes_pre_tool_narration(self):
        items = [
            {"type": "userMessage", "text": "[AgentTeams event $tag]"},
            {"type": "agentMessage", "text": "I will check."},
            {"type": "commandExecution", "status": "completed"},
            {"type": "agentMessage", "text": "PUBLIC_REPLY\nDone."},
        ]
        thread = {"turns": [{"status": "completed", "items": items}]}
        self.assertEqual(completed_answer(thread, "$tag"), "Done.")
        items[-1]["text"] = "A literal PUBLIC_REPLY example."
        self.assertIn("A literal PUBLIC_REPLY example.", completed_answer(thread, "$tag"))

    def test_recovery_preserves_empty_final_for_an_optional_reply(self):
        thread = {"turns": [{"status": "completed", "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "[AgentTeams event $auto]"}]},
            {"type": "agentMessage", "phase": "commentary", "text": "No follow-up is needed."},
        ]}]}
        self.assertEqual(completed_answer(thread, "$auto", allow_empty=True), "")
        self.assertEqual(completed_answer(thread, "$auto"), "Codex completed the task.")

    def test_task_reply_keeps_only_answer_segments_after_last_tool(self):
        items = [
            {"type": "userMessage", "text": "[AgentTeams event $dispatch]"},
            {"type": "agentMessage", "text": "I need to dispatch work."},
            {"type": "mcpToolCall", "status": "failed"},
            {"type": "agentMessage", "text": "补充任务概览后重试。"},
            {"type": "mcpToolCall", "status": "completed"},
            {"type": "agentMessage", "text": "计划已提交。"},
            {"type": "agentMessage", "text": "正反方已收到任务。"},
        ]
        thread = {"turns": [{"status": "completed", "items": items}]}
        self.assertEqual(completed_answer(thread, "$dispatch"), "计划已提交。\n正反方已收到任务。")

    def test_recovery_excludes_tool_narration_from_the_optional_final(self):
        items = [
            {"type": "userMessage", "text": "[AgentTeams event $auto]"},
            {"type": "agentMessage", "text": "I'll relay this."},
            {"type": "mcpToolCall", "status": "completed"},
        ]
        thread = {"turns": [{"status": "completed", "items": items}]}
        self.assertEqual(completed_answer(thread, "$auto", allow_empty=True), "")
        items.append({"type": "agentMessage", "text": "Please choose B."})
        self.assertEqual(completed_answer(thread, "$auto", allow_empty=True), "Please choose B.")
        items[-1]["text"] = "NO_REPLY"
        self.assertEqual(completed_answer(thread, "$auto"), "NO_REPLY")

    def test_close_stops_children_after_clean_server_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "orphan-ran"
            child = f"import time,pathlib; time.sleep(1); pathlib.Path({str(marker)!r}).touch()"
            server = (
                "import subprocess,json,sys\n"
                f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL)\n"
                "for line in sys.stdin:\n"
                " m=json.loads(line)\n"
                " if 'id' in m: print(json.dumps({'id':m['id'],'result':{}}),flush=True)\n"
            )
            with Client(Path(temp), command=[sys.executable, "-u", "-c", server]):
                pass
            time.sleep(1.1)
            self.assertFalse(marker.exists(), "a child survived App Server shutdown")

    def test_rpc_preserves_notifications_before_response(self):
        with tempfile.TemporaryDirectory() as temp:
            with Client(
                Path(temp), command=[sys.executable, "-u", "-c", FAKE], timeout=1
            ) as client:
                thread = client.open_thread(None, Path(temp), "model", "instructions")
                self.assertEqual(thread["id"], "thread-1")
                self.assertEqual(client.start(thread["id"], "task")["id"], "turn-1")
                self.assertEqual(
                    client.next_event()["params"]["item"]["text"], "result"
                )
                with self.assertRaisesRegex(RequestRejected, "unsupported"):
                    client.request("unknown", {})

    def test_recovery_matches_event_and_does_not_replay_uncertain_turn(self):
        thread = {
            "turns": [
                {
                    "id": "turn-1",
                    "status": "completed",
                    "items": [
                        {
                            "type": "userMessage",
                            "content": [{"text": "[AgentTeams event $one] do work"}],
                        },
                        {
                            "type": "agentMessage",
                            "text": "working",
                            "phase": "commentary",
                        },
                        {
                            "type": "agentMessage",
                            "text": "done",
                            "phase": "final_answer",
                        },
                    ],
                }
            ]
        }
        self.assertEqual(completed_answer(thread, "$one"), "done")
        self.assertIsNone(completed_answer(thread, "$other"))
        thread["turns"][0]["status"] = "inProgress"
        self.assertIn("not replayed", completed_answer(thread, "$one"))

    def test_cold_mcp_retry_happens_only_before_turn_start(self):
        client = Client.__new__(Client)
        client.approval_policy = "never"
        with (
            patch.object(
                client,
                "request",
                side_effect=[
                    CodexError("required MCP servers failed to initialize"),
                    {"thread": {"id": "thread-1"}},
                ],
            ) as request,
            patch("agentteams_codex.client.time.sleep"),
        ):
            self.assertEqual(
                client.open_thread(None, Path("/tmp"), "model", "prompt")["id"],
                "thread-1",
            )
            self.assertEqual(
                [call.args[0] for call in request.call_args_list],
                ["thread/start", "thread/start"],
            )
        with patch.object(
            client, "request", side_effect=CodexError("model not available")
        ) as request:
            with self.assertRaises(CodexError):
                client.open_thread(None, Path("/tmp"), "model", "prompt")
            request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
