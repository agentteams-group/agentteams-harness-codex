import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
source = Path(os.environ.get("AT_SOURCE", "/opt/agentteams/transport"))
sys.path.insert(
    0,
    str(
        source / "deepseek-harness/scripts"
        if (source / "deepseek-harness").exists()
        else source
    ),
)
from agentteams_codex.bridge import Bridge, Journal
from agentteams_codex.client import Client

FAKE = """import json,sys
def send(m): print(json.dumps(m),flush=True)
for line in sys.stdin:
 m=json.loads(line)
 if m.get("id")=="human-request":
  send({"method":"item/completed","params":{"item":{"type":"agentMessage","text":json.dumps(m["result"])}}})
  send({"method":"turn/completed","params":{"turn":{"id":"turn-1","status":"completed"}}})
  continue
 if "id" not in m: continue
 if m["method"]=="initialize": result={}
 elif m["method"]=="thread/start": result={"thread":{"id":"thread-1"}}
 elif m["method"]=="turn/start":
  result={"turn":{"id":"turn-1"}}
  send({"id":"human-request","method":METHOD,"params":{"threadId":"thread-1","turnId":"turn-1","command":"printf approved","questions":QUESTIONS}})
 elif m["method"]=="turn/interrupt":
  result={}
  send({"method":"turn/completed","params":{"turn":{"id":"turn-1","status":"interrupted"}}})
 else: result={}
 send({"id":m["id"],"result":result})
"""


class InteractionTests(unittest.TestCase):
    def run_case(self, method, command, stale_context=False, questions=None, responses=None, structured=False, termination=None, elapsed=0):
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(os.environ, {}, clear=True),
        ):
            root = Path(temporary)
            runtime = root / "runtime.yaml"
            runtime.write_text("member:\n  runtime: codex\n")
            bridge = Bridge.__new__(Bridge)
            bridge.name = "codex"
            bridge.user_id = "@codex:matrix"
            bridge.runtime_path = runtime
            bridge.workspace = root
            bridge.home = root / ".codex"
            bridge.plugin = root
            bridge.config = {}
            bridge.agent_ids = set()
            bridge.rooms = {"!room:matrix": "team"}
            bridge.journal = Journal(root / "journal.json")
            bridge.config_lock = threading.RLock()
            bridge.stop = threading.Event()
            bridge.room_turns = {}
            bridge.matrix = Mock()
            event = {
                "event_id": "$request",
                "sender": "@human:matrix",
                "room_id": "!room:matrix",
                "body": "task",
                "kind": "text",
            }
            if termination == 'expired':
                os.environ['CODEX_TASK_TIMEOUT_SECONDS'] = '1'

            def respond(_event, text, _suffix, approval=None):
                if "needs human input" in text:
                    if structured:
                        answer = {"kind": "tool_approval", "agent_id": bridge.user_id,
                            "confirmation_id": approval["request_id"], "context_id": approval["context_id"],
                            "answer": "approved" if command.startswith("/approve") else "rejected"}
                        bridge.handle_control({**event, "body": "Human decision", "answer": {**answer, "agent_id": "@other:matrix"}})
                        self.assertTrue(bridge.room_turns[event["room_id"]]["controls"].empty())
                        bridge.handle_control({**event, "sender": "@intruder:matrix", "body": "Human decision", "answer": answer})
                        self.assertTrue(bridge.room_turns[event["room_id"]]["controls"].empty())
                        bridge.handle_control({**event, "body": "Human decision", "answer": answer})
                        return
                    if stale_context:
                        bridge.handle_control({**event, "body": "/approve human-request old:turn"})
                    bridge.handle_control({**event, "body": command})

            bridge.reply = Mock(side_effect=respond)

            def respond_card(_room, content, _transaction):
                card = content["org.agentteams.run"]["blocks"][0]
                if card['type'] == 'tool_call':
                    return '$tool'
                if card.get("status") in {"answered", "cancelled", "expired"}:
                    self.assertEqual(card["status"], termination or "answered")
                    return
                self.assertEqual(card["requested_of"], event["sender"])
                self.assertEqual(content["m.mentions"], {"user_ids": [event["sender"]]})
                self.assertNotIn("/answer", content["body"])
                if termination:
                    if termination == 'cancelled':
                        bridge.handle_control({**event, 'body': '/cancel'})
                    return
                if responses is None:
                    bridge.handle_control({**event, "body": command})
                else:
                    answer = {"confirmation_id": card["confirmation_id"], "responses": responses}
                    bridge.handle_control({**event, "body": "已提交选择", "answer": {**answer, "confirmation_id": "old-card"}})
                    self.assertTrue(bridge.room_turns[event["room_id"]]["controls"].empty())
                    bridge.handle_control({**event, "sender": "@intruder:matrix", "body": "已提交选择", "answer": answer})
                    self.assertTrue(bridge.room_turns[event["room_id"]]["controls"].empty())
                    bridge.handle_control({**event, "body": "已提交选择", "answer": answer})
            bridge.matrix.send_content.side_effect = respond_card

            clock = time.monotonic
            offset = [0]
            def factory(*args, **kwargs):
                client = Client(
                    *args,
                    command=[
                        sys.executable,
                        "-u",
                        "-c",
                        "METHOD=" + repr(method) + "\nQUESTIONS=" + repr(questions or [{"id": "q", "question": "Choose"}]) + "\n" + FAKE,
                    ],
                    **kwargs,
                )

                next_event = client.next_event
                def advance(*args, **kwargs):
                    event = next_event(*args, **kwargs)
                    offset[0] = elapsed
                    return event
                client.next_event = advance
                return client

            with (
                patch(
                    "agentteams_codex.bridge.prepare",
                    return_value=("test", "instructions"),
                ),
                patch("agentteams_codex.bridge.prepare_turn", return_value=({'role': 'worker', 'sources': [], 'sourceEvent': '$request'}, '', None)),
                patch("agentteams_codex.bridge.Client", side_effect=factory),
                patch("agentteams_codex.bridge.time.monotonic", side_effect=lambda: clock() + offset[0]),
            ):
                if termination == 'expired':
                    with self.assertRaises(TimeoutError):
                        bridge.run_turn(event, {"status": "queued"})
                else:
                    result = bridge.run_turn(event, {"status": "queued"})
            if termination:
                receipts = [call.args[1]['org.agentteams.run']['blocks'][0]
                            for call in bridge.matrix.send_content.call_args_list
                            if 'status' in call.args[1]['org.agentteams.run']['blocks'][0]]
                self.assertEqual([card['status'] for card in receipts], ['pending', termination])
                self.assertEqual(receipts[0]['confirmation_id'], receipts[1]['confirmation_id'])
                self.assertEqual(bridge.room_turns, {})
                return
            approvals = [call.args[3] for call in bridge.reply.call_args_list if len(call.args) > 3 and call.args[3]]
            if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
                self.assertEqual([data["status"] for data in approvals], ["pending", "approved" if command.startswith("/approve") else "rejected"])
                for data in approvals:
                    self.assertEqual(data["request_id"], "human-request")
                    self.assertEqual(data["context_id"], "thread-1:turn-1")
                    self.assertEqual(data["runtime"], "codex")
                self.assertEqual(json.loads(approvals[0]["parameters"])["command"], "printf approved")
                self.assertGreater(approvals[0]["expires_at"], 0)
                if stale_context:
                    self.assertTrue(any("belongs to another turn" in str(call) for call in bridge.reply.call_args_list))
            else:
                self.assertEqual(approvals, [])
            return json.loads(result)

    def test_normal_native_turn_has_no_implicit_one_hour_cutoff(self):
        self.assertEqual(self.run_case("item/commandExecution/requestApproval",
            "/approve human-request", elapsed=3601), {"decision": "accept"})

    def test_human_accepts_command_approval(self):
        self.assertEqual(
            self.run_case(
                "item/commandExecution/requestApproval", "/approve human-request"
            ),
            {"decision": "accept"},
        )

    def test_human_rejects_file_approval(self):
        self.assertEqual(
            self.run_case("item/fileChange/requestApproval", "/reject human-request"),
            {"decision": "decline"},
        )

    def test_card_context_rejects_a_stale_turn_before_accepting_current_turn(self):
        self.assertEqual(self.run_case("item/commandExecution/requestApproval", "/approve human-request thread-1:turn-1", stale_context=True), {"decision": "accept"})

    def test_question_never_targets_agent_or_private_inspection(self):
        bridge = Bridge.__new__(Bridge)
        bridge.user_id = "@codex:test"
        bridge.agent_ids = {"@worker:test"}
        bridge.config = {"team": {"admin": {"matrixUserId": "@owner:test"}}}
        bridge.matrix = Mock()
        event = {"room_id": "!task:test", "sender": "@worker:test"}
        bridge.matrix.request.return_value = {"joined": {"@owner:test": {}}}
        self.assertIsNone(bridge.question_recipient({**event, "_task_protocol_meta": {"private_inspection": True}}))
        bridge.matrix.request.assert_not_called()
        self.assertEqual(bridge.question_recipient(event), "@owner:test")
        bridge.matrix.request.return_value = {"joined": {}}
        self.assertIsNone(bridge.question_recipient(event))

    def test_human_answers_question(self):
        self.assertEqual(
            self.run_case(
                "item/tool/requestUserInput", "/answer human-request chosen option"
            ),
            {"answers": {"q": {"answers": ["chosen option"]}}},
        )

    def test_question_cancellation_settles_the_original_card(self):
        self.run_case('item/tool/requestUserInput', '', termination='cancelled')

    def test_question_timeout_settles_the_original_card(self):
        self.run_case('item/tool/requestUserInput', '', termination='expired')

    def test_structured_approval_resumes_the_original_native_turn(self):
        self.assertEqual(self.run_case("item/commandExecution/requestApproval", "/approve human-request", structured=True), {"decision": "accept"})
        self.assertEqual(self.run_case("item/fileChange/requestApproval", "/reject human-request", structured=True), {"decision": "decline"})

    def test_reply_serializes_contract_into_matrix_event(self):
        bridge = Bridge.__new__(Bridge)
        bridge.matrix = Mock()
        event = {"room_id": "!room:test", "event_id": "$turn"}
        approval = {"version": 1, "runtime": "codex", "request_id": "1", "context_id": "thread:turn", "status": "pending", "tool_name": "fileChange"}
        bridge.reply(event, "Please approve", "request:1", approval)
        args = bridge.matrix.send_content.call_args.args
        self.assertEqual(args[1]["org.agentteams.approval"], approval)
        self.assertEqual(args[1]["m.relates_to"]["m.in_reply_to"]["event_id"], "$turn")
        bridge.matrix.send_text.assert_not_called()

    def test_question_card_returns_each_exact_answer_without_slash_commands(self):
        self.assertEqual(self.run_case("item/tool/requestUserInput", "", questions=[
            {"id": "choice", "question": "选一个", "options": [{"label": "甲"}, {"label": "乙"}]},
            {"id": "free", "question": "补充内容"},
        ], responses=[{"id": "choice", "selected": ["乙"]}, {"id": "free", "selected": [], "custom": "补充说明"}]),
            {"answers": {"choice": {"answers": ["乙"]}, "free": {"answers": ["补充说明"]}}})

    def test_only_requesting_human_or_admin_can_resolve(self):
        bridge = Bridge.__new__(Bridge)
        bridge.config = {"team": {"admin": {"matrixUserId": "@admin:test"}}}
        bridge.user_id = "@codex:test"
        bridge.agent_ids = {"@worker:test"}
        controls = queue.Queue()
        bridge.room_turns = {"!room:test": {"event": {"room_id": "!room:test", "sender": "@human:test"}, "thread_id": "thread", "turn_id": "turn", "controls": controls, "pending_requests": {}}}
        bridge.reply = Mock()
        for sender in ["@worker:test", "@stranger:test"]:
            bridge.handle_control({"room_id": "!room:test", "sender": sender, "body": "/approve req-1"})
        self.assertTrue(controls.empty())
        bridge.handle_control({"room_id": "!room:test", "sender": "@human:test", "body": "/approve req-1"})
        self.assertEqual(controls.get_nowait()[1:3], ("/approve", "req-1"))

    def test_terminal_approval_retries_after_restart_without_repeating_the_request(self):
        event = {"room_id": "!room:test", "event_id": "$turn"}
        for status in ("approved", "rejected", "expired", "cancelled"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                bridge = Bridge.__new__(Bridge)
                bridge.journal = Journal(Path(temporary) / "journal.json")
                bridge.matrix = Mock()
                bridge.matrix.send_content.side_effect = OSError("offline")
                approval = {"version": 1, "runtime": "codex", "request_id": "1",
                            "context_id": "thread:turn", "status": status}
                bridge.reply(event, "Decision", "approval:1:resolved", approval)
                original = bridge.matrix.send_content.call_args.args
                self.assertEqual(original[1]["org.agentteams.approval"], approval)
                self.assertEqual(original[2], "codex:$turn:approval:1:resolved")
                restored = Bridge.__new__(Bridge)
                restored.journal = Journal(bridge.journal.path)
                restored.matrix = Mock()
                restored.flush_question_receipts()
                restored.flush_question_receipts()
                restored.matrix.send_content.assert_called_once_with(*original)
                self.assertFalse(Journal(bridge.journal.path).data["question_receipts"])

    def test_question_receipt_retries_from_persisted_journal_after_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.matrix = Mock()
            bridge.matrix.send_content.side_effect = OSError("offline")
            bridge.question_receipt({"room_id": "!room:test", "event_id": "$turn"}, {"_confirmation_id": "question-1"}, "answered")
            self.assertTrue(bridge.journal.data["question_receipts"])
            restored = Bridge.__new__(Bridge)
            restored.journal = Journal(bridge.journal.path)
            restored.matrix = Mock()
            restored.flush_question_receipts()
            self.assertFalse(restored.journal.data["question_receipts"])
            args = restored.matrix.send_content.call_args.args
            self.assertEqual(args[0], "!room:test")
            self.assertEqual(args[1]["msgtype"], "m.notice")
            self.assertTrue(args[1]["org.agentteams.progress_only"])
            self.assertEqual(args[1]["org.agentteams.run"]["run_id"], "codex:message:!room:test:$turn")
            self.assertEqual(args[1]["org.agentteams.run"]["blocks"][0]["status"], "answered")
            self.assertEqual(args[2], bridge.matrix.send_content.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
