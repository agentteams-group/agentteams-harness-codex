"""Codex consumes the public Teams reminder as ordinary work, not a Task."""
import os
import queue
import tempfile
import threading
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import Mock

core = Path(os.environ["AT_SOURCE"])
support = Path(os.environ.get("AT_ASSISTANT_TEST_SUPPORT", core / "tests/lib"))
transport = core / "deepseek-harness/scripts" if (core / "deepseek-harness").is_dir() else core
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"),
                str(support), str(core / "shared/lib"), str(transport)]
from assistant_fixture import AssistantFixture
from agentteams_codex.bridge import actionable_events
from agentteams_codex.managed_matrix import ManagedMatrix
from agentteams_codex.task_protocol import prepare_turn


class AssistantProtocolTest(TestCase):
    def test_digest_does_not_advertise_direct_controls_or_consume_chat(self):
        from agentteams_codex.bridge import Bridge
        bridge = Bridge.__new__(Bridge)
        room, own, human = "!assistant:test", "@manager:test", "@admin:test"
        bridge.user_id, bridge.rooms, bridge.agent_ids = own, {room: "personal"}, set()
        bridge.matrix, bridge.journal, bridge.config = Mock(), Mock(), {}
        bridge.matrix.request.return_value = {"joined": {own: {}, human: {}}}
        digest = {"event_id": "$wake", "room_id": room, "sender": own,
                  "_task_protocol_meta": {"teamharness_coordination": {"kind": "assistant_digest"}}}
        controls = Mock()
        bridge.room_turns = {room: {"event": digest, "controls": controls, "pending_requests": {}}}
        self.assertFalse(bridge.direct_member(digest))
        for action in ("steer", "stop"):
            event = {"event_id": "$chat", "room_id": room, "sender": human, "body": "new request",
                     "execution_control": {"action": action, "run_id": "$wake", "agent_id": own}}
            self.assertEqual(bridge.handle_control(event), action == "stop")
        bridge.reply = Mock()
        for command in ("/steer new request", "/cancel"):
            self.assertTrue(bridge.handle_control({"room_id": room, "sender": human, "body": command}))
        controls.put.assert_not_called()
        bridge.journal.ingest.assert_not_called()

    def test_digest_and_chat_run_concurrently_but_do_not_overtake_their_own_queue(self):
        from agentteams_codex.bridge import Bridge, Journal
        room = "!assistant:test"
        meta = {"teamharness_coordination": {"kind": "assistant_digest"}}
        for managed in (False, True):
            with self.subTest(managed=managed), tempfile.TemporaryDirectory() as tmp:
                bridge = Bridge.__new__(Bridge)
                bridge.stop = threading.Event()
                bridge.journal = Journal(Path(tmp) / "journal")
                digest = {"room_id": room, "_task_protocol_meta": meta, "coordination_session": "coordination-assistant:one"}
                bridge.journal.ingest([
                    {**digest, "event_id": "$wake"},
                    {**digest, "event_id": "$more"},
                    {**digest, "event_id": "$other", "coordination_session": "coordination-assistant:two"},
                    {"event_id": "$team", "room_id": "!team:test"},
                    {"event_id": "$chat", "room_id": room},
                    {"event_id": "$later", "room_id": room},
                ], "cursor")
                bridge.managed = Mock(available=set(bridge.journal.data["events"])) if managed else None
                bridge.process_room = Mock()
                running = {}
                bridge.schedule_rooms(running)
                for thread in running.values():
                    thread.join(timeout=2)
                self.assertCountEqual([c.args[0] for c in bridge.process_room.call_args_list], ["$wake", "$chat", "$other", "$team"])
                bridge.schedule_rooms(running)
                self.assertEqual(bridge.process_room.call_count, 4)

    def test_concurrent_digest_controls_match_the_exact_pending_request(self):
        from agentteams_codex.bridge import Bridge, turn_slot
        bridge = Bridge.__new__(Bridge)
        room, own, human = "!assistant:test", "@manager:test", "@admin:test"
        bridge.user_id, bridge.agent_ids, bridge.config = own, set(), {"team": {"admin": {"matrixUserId": human}}}
        bridge.reply = Mock()
        bridge.direct_member = Mock(return_value=True)
        bridge.task_supplement = Mock(return_value=False)
        digest = {"room_id": room, "event_id": "$wake", "sender": own,
                  "_task_protocol_meta": {"teamharness_coordination": {"kind": "assistant_digest"}}}
        chat = {"room_id": room, "event_id": "$chat", "sender": human}
        bridge.room_turns = {}
        for event, tid in [(digest, "timer"), (chat, "user")]:
            bridge.room_turns[turn_slot(event)] = {"event": event, "controls": queue.Queue(),
                "thread_id": tid, "turn_id": "turn", "pending_requests": {"1": {"_confirmation_id": tid}}}
        timer = bridge.room_turns[turn_slot(digest)]["controls"]
        user = bridge.room_turns[room]["controls"]
        bridge.handle_control({**chat, "body": "/cancel"})
        self.assertEqual(user.get_nowait()[1], "/cancel")
        bridge.handle_control({**chat, "body": "/approve 1"})
        self.assertTrue(user.empty() and timer.empty())
        bridge.handle_control({**chat, "body": "/approve 1 timer:turn"})
        self.assertEqual(timer.get_nowait()[1:3], ("/approve", "1 timer:turn"))
        bridge.handle_control({**chat, "body": "", "answer": {"confirmation_id": "timer", "responses": []}})
        self.assertEqual(timer.get_nowait()[1], "/answer")
        self.assertTrue(user.empty())

    def test_background_tool_progress_is_silent_and_approval_is_visible(self):
        from agentteams_codex.bridge import Bridge
        bridge = Bridge.__new__(Bridge)
        bridge.matrix = Mock()
        event = {'room_id': '!assistant:test', 'event_id': '$assistant',
            '_task_protocol_meta': {'teamharness_coordination': {'kind': 'assistant_digest'}}}
        bridge.reply(event, 'Codex is working: commandExecution.', 'progress')
        bridge.matrix.send_text.assert_not_called()
        bridge.reply(event, 'Approve?', 'approval', approval={'request_id': 'one'})
        bridge.matrix.send_content.assert_called_once()

    def test_background_tool_finish_does_not_send_a_chat_notice(self):
        from agentteams_codex.tool_progress import ToolProgress
        matrix = Mock()
        event = {"room_id": "!assistant:test", "event_id": "$wake",
                 "_task_protocol_meta": {"teamharness_coordination": {"kind": "assistant_digest"}}}
        progress = ToolProgress(matrix, event, "run")
        for result in ("quiet", "failed", "cancelled"):
            progress.finish(result)
        matrix.send_content.assert_not_called()

    def test_short_reply_retains_the_original_assistant_reminder(self):
        from agentteams_codex.bridge import Bridge
        room = "!assistant:test"
        own, human = "@leader:test", "@admin:test"
        raw = {"type": "m.room.message", "event_id": "$reply", "sender": human,
               "content": {"msgtype": "m.text", "body": "好的",
                           "m.relates_to": {"m.in_reply_to": {"event_id": "$reminder"}}}}
        payload = {"rooms": {"join": {room: {"timeline": {"events": [raw]}}}}}
        event, = actionable_events(payload, {room: "personal"}, own, set(), {human})
        self.assertEqual(event["reply_to"], "$reminder")
        bridge = Bridge.__new__(Bridge)
        bridge.user_id = own
        parent = {"event_id": "$reminder", "type": "m.room.message", "sender": own,
                  "content": {"msgtype": "m.text", "body": "Issue #42 — follow up?",
                              "org.agentteams.assistant_reminder": {"recipient": human, "requestId": "cycle"}}}
        bridge.matrix = Mock()
        bridge.matrix.request.return_value = parent
        self.assertIn("Issue #42", bridge.reply_context(event))
        bridge.matrix.request.assert_called_once_with(
            "GET", "/_matrix/client/v3/rooms/%21assistant%3Atest/event/%24reminder", timeout=5)
        parent["content"]["org.agentteams.assistant_reminder"]["recipient"] = "@other:test"
        self.assertEqual(bridge.reply_context(event), "")
        parent["content"]["org.agentteams.assistant_reminder"]["recipient"] = human
        parent["unsigned"] = {"redacted_because": {}}
        self.assertEqual(bridge.reply_context(event), "")

    def test_mention_only_reply_loads_the_senders_original_request(self):
        from agentteams_codex.bridge import Bridge
        bridge = Bridge.__new__(Bridge)
        bridge.user_id, bridge.agent_ids = "@leader:test", set()
        bridge.matrix = Mock()
        bridge.matrix.request.return_value = {
            "event_id": "$request", "type": "m.room.message", "sender": "@admin:test",
            "content": {"msgtype": "m.text", "body": "Create an issue"},
        }
        event = {"room_id": "!team:test", "event_id": "$ping", "sender": "@admin:test",
                 "reply_to": "$request", "body": "@leader", "mentions": [bridge.user_id], "kind": "text"}
        context = bridge.reply_context(event)
        self.assertIn("Create an issue", context)
        self.assertIn("report the result rather than repeating", context)
        bridge.matrix.request.assert_called_once_with(
            "GET", "/_matrix/client/v3/rooms/%21team%3Atest/event/%24request", timeout=5)
        self.assertIn("Create an issue", bridge.reply_context({**event, "body": "@leader Any update?"}))
        self.assertEqual(bridge.reply_context({**event, "mentions": []}), "")
        bridge.matrix.request.return_value["sender"] = "@other:test"
        self.assertEqual(bridge.reply_context(event), "")

    def test_saved_native_reply_is_not_sent_for_background_assistant(self):
        from agentteams_codex.bridge import Bridge
        from unittest.mock import patch
        bridge = Bridge.__new__(Bridge)
        bridge.workspace, bridge.name = core, "leader"
        bridge.matrix, bridge.journal = Mock(), Mock()
        record = {"event":{"event_id":"$assistant","room_id":"!assistant:test","_task_protocol_meta":{"teamharness_coordination":{"kind":"assistant_digest"}}},"answer":"No new updates","outputs":[]}
        with patch("agentteams_codex.bridge.restore_output_paths"):
            bridge.process("$assistant",record)
        self.assertEqual(record["status"],"completed")
        bridge.matrix.send_text.assert_not_called()

    def test_managed_saved_reply_is_closed_without_native_delivery(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.matrix, managed.bridge = Mock(), Mock()
        managed.matrix.message.return_value={"recovery":"deliver"}
        managed.matrix.message_claim.return_value={"recovery":"deliver","identity":{"event_key":"assistant"}}
        record={"event":{"shared_key":"assistant","_task_protocol_meta":{"teamharness_coordination":{"kind":"assistant_digest"}}}}
        managed.message_turn(record)
        managed.matrix.message_cancel.assert_called_once_with({"event_key":"assistant"})
        managed.matrix.message_delivered.assert_not_called()
        self.assertEqual(record["status"],"completed")

    def test_assistant_preparation_does_not_enter_business_task_phase(self):
        with AssistantFixture() as f:
            from unittest.mock import patch
            with patch("agentteams_codex.task_protocol.asyncio.run", side_effect=AssertionError("assistant entered Task phase")):
                plugin = Path(os.environ.get("AGENTTEAMS_PLUGIN_DIR", core / "plugins/teamharness"))
                context, _fact, cwd = prepare_turn(plugin, "leader", {
                    "event_id": "$assistant", "room_id": f.room, "sender": f.own,
                    "_task_protocol_meta": f.control["channel_meta"],
                })
            self.assertIsNone(cwd)
            self.assertFalse(context.get("execution"))
    def test_reminder_uses_standard_ingress_and_retains_canonical_input(self):
        with AssistantFixture() as f:
            matrix = ManagedMatrix.__new__(ManagedMatrix)
            matrix.joined = {f.room}
            matrix.decode = actionable_events
            matrix.bridge = Mock(user_id=f.own, agent_ids=set(), rooms={f.room: "personal"},
                config={"matrix": {"transport": {"dm": {"policy": "allowlist", "allowFrom": ["@admin:test"]}}}})
            raw = {"event_id": "$assistant", "type": "m.room.message", "sender": f.own, "content": f.content()}
            self.assertIsNone(matrix.classify(f.room, {**raw, "event_id": "$superseded"}))
            self.assertEqual(matrix.classify(f.room, raw), ("message", None))
            event = matrix.event(f.room, raw)
            self.assertEqual(event["body"], f.text)
            self.assertEqual(event["coordination_session"], f.control["session_id"])
            f.context["owner"] = "replaced"
            self.assertIsNone(matrix.classify(f.room, raw))
