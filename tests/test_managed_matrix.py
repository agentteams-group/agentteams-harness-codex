import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

root = Path(os.environ["AT_SOURCE"])
sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"),
                str(root / "deepseek-harness/scripts") if (root / "deepseek-harness").exists() else str(root)]
from agentteams_codex.bridge import Bridge, Journal, actionable_events
from agentteams_codex.managed_matrix import ManagedMatrix
from agentteams_codex.tool_progress import ToolProgress
from agentteams_codex.tool_hook import checkpoint_tool, confirm_native_tool
from agentteams_receipts import Receipts
from task_recovery import RecoveryConflict, RecoveryUnavailable
from worker_matrix_state import matrix_event_key


class ManagedTests(unittest.TestCase):
    def test_confirmed_return_is_committed_by_shared_claim_before_failure_reply(self):
        from task_operation import begin
        from native_tool_returns import stage
        from worker_matrix_state import WorkerMatrix
        key = matrix_event_key("!room:test", "$msg")
        op, cp = begin(None, key, [{"id": "a", "name": "write", "arguments": {}}])
        previous = dict(event_key=key, generation=1, instance_id="old", process_id="previous")
        execution = dict(previous, state="needs_verification", runtime="codex", checkpoint=cp)
        view = dict(execution=execution, recovery="verify", instance_id="new", etag="v1",
                    runtime="codex", input={"room_id": "!room:test", "event_id": "$msg"})
        actions = []

        def request(method, path, *args):
            if method == "POST":
                body = args[0]
                actions.append(body["action"])
                if body["action"] == "claim":
                    execution.update(instance_id="new", process_id="current", generation=2)
                else:
                    execution.update(state="active", checkpoint=body["checkpoint"])
                    view["recovery"] = "resume"
            return view

        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.bridge, managed.receipt_checks = Mock(), {}
        managed.matrix = WorkerMatrix("codex", recovery=Mock(process="current", request=request))
        managed.matrix._message_artifact = Mock(return_value={"key": "evidence"})
        managed.matrix.message_save_reply = Mock(return_value={"recovery": "done"})
        with tempfile.TemporaryDirectory() as root, patch.dict(
                os.environ, TEAMHARNESS_RUNTIME_CONFIG=str(Path(root) / "runtime.yaml"),
                AGENTTEAMS_STORAGE_PREFIX=""), patch("worker_activity.record"):
            stage(previous, op, [{"id": "a", "content": "done"}])
            managed.message_turn({"event": {"shared_key": key}, "native_admission_failed": True})
        self.assertEqual(actions, ["claim", "checkpoint"])
        self.assertEqual(execution["checkpoint"]["completed_steps"], [op])
        self.assertEqual(execution["checkpoint"]["operation"]["state"], "verified")
        managed.matrix.message_save_reply.assert_called_once()
        managed.bridge.run_turn.assert_not_called()

    def test_staged_return_recovery_only_for_verified_native_calls(self):
        from task_operation import begin
        from native_tool_returns import stage
        key = matrix_event_key("!room:test", "$msg")
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.joined = {"!room:test"}
        managed.raw, managed.bridge, managed.matrix = Mock(), Mock(), Mock()
        managed.bridge.user_id = "@worker:test"
        managed.matrix.recovery.process = "current"
        managed.event = Mock(return_value={"body": "hello", "room_id": "!room:test", "event_id": "$msg"})
        managed.control = Mock()
        identity = dict(event_key=key, generation=1, instance_id="old", process_id="previous")
        for tool, call_id, allowed in (("codex.control", "a", False), ("Bash", "wrong", False),
                                       ("Bash", None, False), ("Bash", "a", True)):
            with self.subTest(tool=tool, call=call_id), tempfile.TemporaryDirectory() as root, patch.dict(
                    os.environ, TEAMHARNESS_RUNTIME_CONFIG=str(Path(root) / "runtime.yaml"),
                    AGENTTEAMS_STORAGE_PREFIX=""):
                op, cp = begin(None, key, [{"id": "a", "name": tool, "arguments": {}}])
                if call_id:
                    stage(identity, op, [{"id": call_id, "content": "done"}])
                execution = dict(identity, state="needs_verification", checkpoint=cp)
                item = dict(room_id="!room:test", event_id="$msg", intent="message", execution=execution,
                            input={"type": "m.room.message", "content": {"body": "hello"}})
                managed.matrix.message.return_value = dict(execution=execution, recovery="verify")
                managed.matrix.message_claim.return_value = {
                    "recovery": "resume", "identity": identity,
                    "execution": {"checkpoint": {"completed_steps": [op]}}}
                managed.receipt_checks = {}
                managed.matrix.reset_mock()
                event = managed.pending_event({"state": {"rooms": {}}}, key, item)
                if event:
                    if call_id == "wrong":
                        with self.assertRaises(RecoveryConflict):
                            managed.message_turn({"event": event})
                    else:
                        managed.matrix.message_save_reply.return_value = {"recovery": "done"}
                        managed.message_turn({"event": event, "native_admission_failed": True})
                    self.assertIsNone(managed.pending_event({"state": {"rooms": {}}}, key, item))
                self.assertEqual(managed.matrix.message_claim.called, allowed)
                managed.control.assert_not_called()
                if allowed:
                    managed.matrix.message_claim.assert_called_once_with(key)
                    managed.matrix.message_save_reply.assert_called_once()
                    managed.bridge.run_turn.assert_not_called()

    def test_promoted_supplement_in_a_joined_task_room_is_an_ordinary_input(self):
        room, worker, sender, event_id = "!task:test", "@worker:test", "@human:test", "$supplement"
        key = matrix_event_key(room, event_id)
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.receipt_checks = {}
        managed.joined = {room}
        managed.bridge = Mock(user_id=worker, agent_ids={worker}, config={}, rooms={room: "team"})
        managed.raw = Mock()
        managed.raw.poll.return_value = ({"state": {"pending": [key], "rooms": {}}}, [])
        managed.matrix = Mock()
        managed.receipts = Mock()
        managed.decode = actionable_events
        managed.bridge.config = {
            "member": {"matrixUserId": worker},
            "team": {"name": "team", "admin": {"matrixUserId": sender}},
        }
        managed.bridge.room_turns = {room: {"event": {
            "event_id": "$unrelated", "room_id": room,
            "recovery": {"task_id": "other", "team_id": "team"},
        }}}
        managed.bridge.task_supplement = lambda event: Bridge.task_supplement(managed.bridge, event)
        managed.matrix.message_claim.return_value = {"recovery": "busy"}
        managed.matrix.input.return_value = {
            "room_id": room, "event_id": event_id, "intent": "message", "promoted_for": worker,
            "input": {"sender": sender, "type": "com.agentteams.group_control", "content": {
                "version": 1, "action": "steer", "body": "reply independently",
                "targets": [{"agent_id": worker, "run_id": "finished"}],
            }},
        }

        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN": "test"}):
            events, failures = managed.poll()

        self.assertEqual(failures, {})
        self.assertEqual([(event["event_id"], event["sender"], event["body"], event["shared_key"])
                          for event in events], [(event_id, sender, "reply independently", key)])
        managed.matrix.message_claim.assert_not_called()

    def test_connection_switch_ignores_worker_room_and_task_fallback_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = ManagedMatrix.__new__(ManagedMatrix)
            root = Path(tmp)
            bridge = managed.bridge = Mock(home=root, user_id="@dev:hs", journal=Journal(root / "journal"))
            bridge.config = {"desired": {"model": {"gatewayUrl": "https://gateway.test"}}}
            cwd = root / "tasks" / "task-1"
            cwd.mkdir(parents=True)
            thread = "445a4b30-92ca-4fd8-91e4-000000000001"
            path = root / "sessions" / ("rollout-test-" + thread + ".jsonl")
            path.parent.mkdir()
            event = {"event_id": "$one", "room_id": "!room:hs", "sender": bridge.user_id,
                     "recovery": {"task_id": "task-1"}}
            record = {"event": event, "status": "completed", "thread_id": thread}
            bridge.journal.data["events"]["$one"] = record
            for provider in ("agentteams", "openai"):
                path.write_text(json.dumps({"type": "session_meta", "payload": {
                    "id": thread, "model_provider": provider, "cwd": str(cwd)}}) + "\n")
                managed.remember_room_thread(record)
                bridge.journal.save()
                bridge.journal = Journal(bridge.journal.path)
                for subscription in ("0", "1"):
                    with patch.dict(os.environ, AGENTTEAMS_CODEX_SUBSCRIPTION=subscription,
                                    CODEX_AUTH_MODE="gateway"):
                        same = (provider == "openai") == (subscription == "1")
                        self.assertEqual(managed.room_thread({"room_id": "!room:hs"}), thread if same else None)
                        self.assertEqual(managed.task_room_session("!room:hs"), (thread, cwd) if same else None)

    def test_room_thread_continues_chat_and_task_phases_only_for_the_same_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            managed = ManagedMatrix.__new__(ManagedMatrix)
            bridge = managed.bridge = Mock(home=Path(tmp), user_id="@dev:hs", journal=Journal(Path(tmp)/"journal"))
            thread = "445a4b30-92ca-4fd8-91e4-000000000001"
            path = bridge.home / "sessions" / ("rollout-test-" + thread + ".jsonl")
            path.parent.mkdir()
            path.write_text(json.dumps({"type":"session_meta","payload":{"id":thread}})+"\n")
            first = {"event_id": "$one", "room_id": "!room:hs"}
            second = {**first, "event_id": "$two"}
            record = {"event": first, "status": "running", "thread_id": thread}
            bridge.journal.data["events"]["$one"] = record
            managed.remember_room_thread(record)
            self.assertIsNone(managed.room_thread(second))
            record["status"] = "completed"
            bridge.journal.save()
            bridge.journal = Journal(bridge.journal.path)
            self.assertEqual(managed.room_thread(second), thread)
            self.assertIsNone(managed.room_thread({**second, "room_id":"!other:hs"}))
            bridge.user_id = "@tester:hs"
            self.assertIsNone(managed.room_thread(second))
            bridge.user_id = "@dev:hs"
            binding = bridge.journal.data["room_threads"][second["room_id"]]
            self.assertNotIn("config", binding)
            binding["config"] = "legacy"
            self.assertEqual(managed.room_thread(second), thread)
            for kind in ("handoff", "task_submitted", "main_task_ready", "task_assigned", "assistant_digest", "task_persist"):
                event = {**second, "coordination_session":"session", "_task_protocol_meta":{
                    "teamharness_coordination": {"kind": kind}}}
                self.assertEqual(managed.room_thread(event), None if kind in {"assistant_digest", "task_persist"} else thread)
            managed.remember_room_thread({"event":event, "thread_id":"background"})
            self.assertEqual(managed.room_thread(second), thread)
            task = {"task_id": "exec-b", "team_id": "team"}
            previous = bridge.journal.data["events"]["$one"]
            previous["event"]["recovery"] = task
            previous["supplement_event_id"] = "$steer"
            self.assertEqual(managed.room_thread({**second, "recovery": task}), thread)
            self.assertIsNone(managed.room_thread({**second, "recovery": {**task, "task_id": "exec-a"}}))
            self.assertIsNone(managed.room_thread({**second, "recovery": {**task, "team_id": "other"}}))
            self.assertEqual(managed.room_thread(second), thread)
            path.write_text(path.read_text()+"{}\n")
            self.assertIsNone(managed.room_thread(second))

    def test_unmentioned_human_message_uses_leader_intake_without_mutating_event(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        room = "!team:test"
        managed.joined = {room}
        managed.decode = actionable_events
        managed.bridge = Mock(user_id="@leader:test", agent_ids={"@worker:test"}, rooms={room: "team"},
                              config={"member": {"role": "team_leader"}})
        raw = {"type": "m.room.message", "event_id": "$input", "sender": "@human:test",
               "content": {"msgtype": "m.text", "body": "Please update the result"}}
        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN": "test"}), patch(
            "agentteams_codex.managed_matrix.leader_room_input", return_value={"eligible": True},
        ) as route:
            event = managed.event(room, raw)
            self.assertEqual(event["leader_intake"], {"eligible": True})
            self.assertEqual(event["body"], raw["content"]["body"])
            self.assertNotIn("m.mentions", raw["content"])
            self.assertEqual(managed.bridge.rooms[room], "team")
            route.assert_called_once()
            managed.bridge.config["member"]["role"] = "worker"
            self.assertIsNone(managed.event(room, raw))
            route.assert_called_once()

    def test_null_optional_matrix_fields_do_not_drop_a_shared_batch(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        room = "!team:test"
        managed.decode = actionable_events
        managed.bridge = Mock(user_id="@lead:test", agent_ids=set(), rooms={room: "team"},
                              config={"team": {"admin": None}, "desired": {"channelPolicy": None}})
        managed.bridge.matrix.request.return_value = {"joined_rooms": [room]}
        managed.observe({})
        raw = {"type": "m.room.message", "event_id": "$input", "sender": "@lead:test", "unsigned": None,
               "content": {"msgtype": "m.text", "body": "ok", "m.teamharness.trigger": None}}
        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN": "test"}):
            self.assertIsNone(managed.classify(room, raw))
            raw["sender"] = "@human:test"
            raw["content"]["m.mentions"] = {"user_ids": ["@lead:test"]}
            self.assertEqual(managed.classify(room, raw), ("message", None))

    def test_saved_no_reply_closes_leader_intake_without_any_room_message(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        event = {"leader_intake": {"eligible": True}, "shared_key": "key",
                 "room_id": "!team:test", "event_id": "$input"}
        managed.bridge = Mock()
        managed.matrix = Mock()
        managed.matrix.message.return_value = {"recovery": "deliver"}
        managed.matrix.message_claim.return_value = {"recovery": "deliver", "identity": {},
            "saved_result": "NO_REPLY"}
        with patch("agentteams_codex.managed_matrix.publish_raw_saved") as send:
            managed.message_turn({"event": event})
        send.assert_not_called()
        managed.matrix.message_complete.assert_called_once_with({})
        wire = Mock()
        progress = ToolProgress(wire, event, "run")
        progress.update("item/completed", {"type": "reasoning", "id": "thought", "summary": ["done"]})
        progress.finish("quiet")
        wire.send_content.assert_not_called()

    def test_handoff_without_native_plan_defers_to_controller_not_model_text(self):
        for answer in ("[Task system receipt] Plan saved", "NO_REPLY"):
            with self.subTest(answer=answer), patch("agentteams_codex.managed_matrix.common") as common:
                managed = ManagedMatrix.__new__(ManagedMatrix)
                managed.bridge = Mock()
                managed.matrix = Mock()
                managed.matrix.message.return_value = {"recovery": "deliver"}
                managed.matrix.message_claim.return_value = {
                    "recovery": "deliver", "identity": {}, "saved_result": answer}
                event = {"shared_key": "key", "event_id": "$handoff", "room_id": "!team:test",
                         "_task_protocol_meta": {"teamharness_coordination": {"id": "a" * 32, "kind": "handoff"}}}
                common.return_value.invoke.return_value = {"active": True}
                with self.assertRaises(RecoveryUnavailable):
                    managed.message_turn({"event": event})
                managed.matrix.message_complete.assert_not_called()
                common.return_value.invoke.return_value = {"retry_queued": True}
                managed.message_turn({"event": event})
                common.return_value.invoke.assert_called_with({
                    "operation": "admit_event", "action": "retry",
                    "eventId": "a" * 32, "nativeEventId": "$handoff"})
                managed.matrix.message_complete.assert_called_once()
                common.reset_mock()
                managed.message_turn({"event": event, "task_presentation": ""})
                common.assert_not_called()

    def test_silent_leader_without_completion_requests_phase_retry(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.bridge = Mock()
        managed.matrix = Mock()
        managed.matrix.message.return_value = {"recovery": "deliver"}
        managed.matrix.message_claim.return_value = {"recovery": "deliver", "identity": {},
                                                     "saved_result": "NO_REPLY"}
        event = {"shared_key": "key", "event_id": "$ready", "room_id": "!task:test",
                 "_task_protocol_meta": {"teamharness_coordination": {
                     "id": "a" * 32, "kind": "main_task_ready"}}}
        with patch("agentteams_codex.managed_matrix.common") as common:
            common.return_value.invoke.return_value = {"active": True}
            with self.assertRaises(RecoveryUnavailable):
                managed.message_turn({"event": event})
            managed.matrix.message_complete.assert_not_called()
            common.reset_mock()
            common.return_value.invoke.return_value = {"retry_queued": True}
            managed.message_turn({"event": event})
            common.return_value.invoke.assert_called_once_with({
                "operation": "admit_event", "action": "retry",
                "eventId": "a" * 32, "nativeEventId": "$ready"})
            common.reset_mock()
            managed.message_turn({"event": event, "task_presentation": ""})
            common.assert_not_called()
        self.assertEqual(managed.matrix.message_complete.call_count, 2)

    def test_saved_no_reply_to_worker_is_silent_without_leader_intake(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        event = {"shared_key": "key", "room_id": "!task:test", "event_id": "$worker",
                 "sender": "@worker:test", "auto_source_mention": True}
        managed.bridge = Mock()
        managed.matrix = Mock()
        managed.matrix.message.return_value = {"recovery": "deliver"}
        managed.matrix.message_claim.return_value = {"recovery": "deliver", "identity": {},
            "saved_result": "  NO_REPLY\n"}
        with patch("agentteams_codex.managed_matrix.publish_raw_saved") as send:
            managed.message_turn({"event": event})
        send.assert_not_called()
        managed.matrix.message_complete.assert_called_once_with({})

    def test_history_degradation_dispatches_new_work_replies_and_does_not_block_scan(self):
        legacy, degraded, active, healthy = "!legacy:t", "!degraded:t", "!active:t", "!healthy:t"
        def coverage(**details):
            return {"gaps": ["g"], "backfill": {"g": details}}
        def item(room, event, **checkpoint):
            return {"room_id": room, "event_id": event, "intent": "message", "input": {},
                    "execution": {"checkpoint": checkpoint}}
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.receipt_checks = {}
        managed.scan_confirmed = False
        managed.joined = {legacy, degraded, active, healthy}
        managed.bridge = Mock(user_id="@worker:t")
        managed.receipts = Mock()
        managed.matrix = Mock()
        managed.raw = Mock()
        managed.event = Mock(side_effect=lambda room, row: {"room_id": room, **row})
        managed.control = Mock(return_value=False)
        rows = {
            "legacy": item(legacy, "$legacy"),
            "recent": item(degraded, "$recent"),
            "blocked": item(active, "$blocked"),
            "saved": item(active, "$saved", delivery="pending", result={"sha256": "saved"}),
            "uncertain": item(degraded, "$uncertain", operation={"state": "unknown"}),
            "healthy": item(healthy, "$healthy"),
        }
        state = {"pending": list(rows), "rooms": {legacy: coverage(boundary=True),
                 degraded: coverage(degraded="budget"), active: coverage(from_token="more"), healthy: {}}}
        managed.matrix.input.side_effect = rows.get
        managed.raw.poll.return_value = {"state": state}, {}
        with patch("agentteams_codex.managed_matrix.requires_room_history", return_value=True):
            events, failures = managed.poll()
            self.assertEqual([event["event_id"] for event in events], ["$legacy", "$recent", "$saved", "$healthy"])
            self.assertEqual(failures, {})
            self.assertFalse(managed.scan_confirmed)
            self.assertEqual(managed.degraded_history_rooms, {legacy, degraded})
            self.assertNotIn("$saved", [call.args[0]["event_id"] for call in managed.control.call_args_list])
            state["rooms"][active] = coverage(boundary=True)
            events, failures = managed.poll()
        self.assertIn("$blocked", managed.available)
        self.assertNotIn("$uncertain", managed.available)
        self.assertEqual(failures, {})
        self.assertTrue(managed.scan_confirmed)

    def test_pending_room_failure_retains_authority_gate_and_leaves_healthy_work(self):
        blocked, healthy = "!blocked:t", "!healthy:t"
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.receipt_checks = {}
        managed.scan_confirmed = False
        managed.joined = {blocked, healthy}
        managed.bridge = Mock(user_id="@worker:t")
        managed.receipts = Mock()
        managed.matrix = Mock()
        managed.matrix.input.side_effect = lambda key: {
            "room_id": key, "event_id": "$" + key, "intent": "message", "input": {}}
        managed.raw = Mock()
        managed.raw.poll.return_value = {"state": {"pending": [blocked, healthy], "rooms": {}}}, {}
        failure = RecoveryConflict("room encryption or authority unavailable")
        managed.raw.require_room.side_effect = [failure, None]
        managed.event = Mock(side_effect=lambda room, row: {"room_id": room, **row})
        managed.control = Mock(return_value=False)
        events, failures = managed.poll()
        self.assertEqual([event["room_id"] for event in events], [healthy])
        self.assertEqual(failures, {blocked: failure})
        self.assertFalse(managed.scan_confirmed)
        managed.control.assert_called_once()

    def test_degraded_room_can_start_a_new_native_thread_without_reloading_unavailable_history(self):
        room = "!room:t"
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.degraded_history_rooms = {room}
        managed.matrix = Mock()
        managed.bridge = Mock(user_id="@worker:t", agent_ids=set(), rooms={}, config={}, workspace=Path("/tmp"))
        managed.bridge.journal.data = {"events": {}}
        managed.bridge.run_turn.return_value = "New answer"
        event = {"room_id": room, "event_id": "$new", "shared_key": "key", "sender": "@user:t", "body": "New request"}
        identity = {"generation": 3}
        managed.matrix.message.return_value = {"recovery": "resume"}
        admitted = {"identity": identity, "recovery": "resume", "execution": {},
                    "checkpoint_digest": "digest", "input": {}}
        managed.matrix.message_claim.side_effect = [admitted, {**admitted, "recovery": "done"}]
        managed.save_outputs = Mock(return_value={"recovery": "deliver", "saved_result": "New answer",
                                                   "execution": {"checkpoint": {}}})
        sessions = Mock()
        sessions.load.return_value = {"generation": 3, "checkpoint_digest": "digest", "config_generation": 1}
        sessions.usable.return_value = False
        record = {"event": event, "outbox_before": []}
        with patch("agentteams_codex.managed_matrix.WorkerSessions", return_value=sessions), \
             patch("agentteams_codex.managed_matrix.rollout_digest", return_value=None), \
             patch("agentteams_codex.managed_matrix.raw_room_history", side_effect=RecoveryConflict("old gap")) as history, \
             patch("agentteams_codex.managed_matrix.changed_outbox_files", return_value=[]), \
             patch("agentteams_codex.managed_matrix.publish_raw_saved", return_value="$reply") as send:
            managed.message_turn(record)
            managed.message_turn(record)
        history.assert_not_called()
        managed.bridge.run_turn.assert_called_once()
        self.assertEqual(managed.bridge.run_turn.call_args.args[0]["body"], "New request")
        send.assert_called_once()
        managed.matrix.message_delivered.assert_called_once_with(identity, "$reply")

    def test_recovered_turn_refreshes_missing_membership_without_bypassing_matrix(self):
        room = "!new-task:test"
        event = {"room_id": room, "recovery": {"task_id": "task", "team_id": "team"}}
        for current in ([], [room]):
            with self.subTest(joined=bool(current)):
                managed = ManagedMatrix.__new__(ManagedMatrix)
                managed.joined = {"!other:test"}
                managed.bridge = Mock(rooms={})
                managed.bridge.matrix.request.return_value = {"joined_rooms": current}
                managed.matrix = Mock()
                managed.matrix.load.return_value = {"state": {"pending": []}}
                if current:
                    managed.commit_for_turn(Mock(), "thread", event)
                    managed.matrix.load.assert_called_once_with()
                    self.assertEqual(managed.bridge.rooms[room], "team")
                else:
                    with self.assertRaisesRegex(RecoveryConflict, "left the Matrix room"):
                        managed.commit_for_turn(Mock(), "thread", event)
                    managed.matrix.load.assert_not_called()
                managed.bridge.matrix.request.assert_called_once_with("GET", "/_matrix/client/v3/joined_rooms")

    def test_joined_task_room_survives_runtime_room_cache_refresh(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.joined = {"!task:test"}
        managed.bridge = Mock(rooms={}, user_id="@dev:test", agent_ids=set(), config={})
        managed.decode = Mock(return_value=[{"event_id": "$next"}])
        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN": "test"}):
            self.assertEqual(managed.event("!task:test", {"sender": "@leader:test"}),
                             {"event_id": "$next"})
        self.assertEqual(managed.bridge.rooms, {"!task:test": "team"})
        managed.decode.reset_mock()
        self.assertIsNone(managed.event("!unjoined:test", {}))
        managed.decode.assert_not_called()

    def test_task_room_followup_finds_only_own_assignment_and_workspace(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            cwd = home / "tasks" / "exec-1" / "workspace"
            cwd.mkdir(parents=True)
            thread = "00000000-0000-4000-8000-000000000001"
            sessions = home / "sessions"
            sessions.mkdir()
            (sessions / f"rollout-old-{thread}.jsonl").write_text(json.dumps({
                "type": "session_meta", "payload": {"id": thread, "cwd": str(cwd)}}) + "\n")
            records = {"assignment": {"thread_id": thread, "event": {"sender": "@dev:hs",
                       "room_id": "!task:hs", "recovery": {"task_id": "exec-1"}}},
                       "chat": {"thread_id": "unrelated", "event": {"room_id": "!task:hs"}}}
            managed.bridge = Mock(home=home, user_id="@dev:hs")
            managed.bridge.journal.data = {"events": records}
            self.assertEqual(managed.task_room_session("!task:hs"), (thread, cwd))
            self.assertIsNone(managed.task_room_session("!other:hs"))
            records["assignment"]["event"]["sender"] = "@other:hs"
            self.assertIsNone(managed.task_room_session("!task:hs"))

    def test_private_reply_mentions_projected_sender_without_team_roster_membership(self):
        for room_kind, sender, automatic, expected in [
            ("personal", "@manager:test", False, ["@manager:test"]),
            ("personal", "@human:test", False, ["@human:test"]),
            ("team", "@manager:test", False, []),
            ("personal", "@stranger:test", False, []),
            ("personal", "@worker:test", False, []),
            ("personal", "@manager:test", True, []),
        ]:
            with self.subTest(room=room_kind, sender=sender, automatic=automatic):
                managed = ManagedMatrix.__new__(ManagedMatrix)
                event = {"room_id": "!private:test", "event_id": "$request", "shared_key": "key",
                         "sender": sender, "auto_source_mention": automatic}
                bridge = managed.bridge = Mock(user_id="@worker:test", agent_ids={"@worker:test"},
                    rooms={event["room_id"]: room_kind}, config={"matrix": {"transport": {"dm": {
                        "policy": "allowlist", "allowFrom": ["@manager:test", "@human:test"]}}}})
                managed.matrix = Mock()
                managed.matrix.message.return_value = {"recovery": "deliver"}
                managed.matrix.message_claim.return_value = {"recovery": "deliver", "identity": {},
                    "saved_result": "Configuration applied", "execution": {"checkpoint": {}}}
                with patch("agentteams_codex.managed_matrix.publish_raw_saved", return_value="$reply") as send:
                    managed.message_turn({"event": event})
                content = send.call_args.kwargs["content"]
                self.assertEqual(content.get("m.mentions", {}).get("user_ids", []), expected)
                self.assertEqual(bool(content.get("com.agentteams.auto_source_mention")), bool(expected))
                managed.matrix.message_delivered.assert_called_once_with({}, "$reply")
                if sender == "@manager:test" and expected:
                    # The registered Worker room also contains the Human admin.
                    # Its "personal" projection does not make it a two-person
                    # DM for the Manager receiving this reply.
                    reply = {"type": "m.room.message", "event_id": "$reply",
                             "sender": bridge.user_id, "content": {
                                 **content, "msgtype": "m.text", "body": "Configuration applied"}}
                    payload = {"rooms": {"join": {event["room_id"]: {
                        "timeline": {"events": [reply]}}}}}
                    received = actionable_events(payload, {event["room_id"]: "team"},
                                                 sender, {bridge.user_id})
                    self.assertEqual(len(received), 1)
                    self.assertTrue(received[0]["auto_source_mention"])

    def test_native_task_reply_renders_business_presentation_and_keeps_delivery_body(self):
        managed=ManagedMatrix.__new__(ManagedMatrix)
        event={"room_id":"!private:test","event_id":"$request","shared_key":"key","sender":"@human:test"}
        managed.bridge=Mock(user_id="@worker:test",agent_ids={"@worker:test"},rooms={event["room_id"]:"personal"},config={})
        managed.matrix=Mock()
        managed.matrix.message.return_value={"recovery":"deliver"}
        managed.matrix.message_claim.return_value={"recovery":"deliver","identity":{},"saved_result":"[Task system receipt] canonical", "execution":{"checkpoint":{}}}
        with patch("agentteams_codex.managed_matrix.publish_raw_saved",return_value="$reply") as send:
            managed.message_turn({"event":event,"task_presentation":"已受理，接下来在任务房间处理。"})
        self.assertEqual(send.call_args.args[2],"[Task system receipt] canonical")
        content=send.call_args.kwargs['content']
        self.assertEqual(content['org.agentteams.run']['blocks'][0]['text'],"已受理，接下来在任务房间处理。")
        self.assertTrue(content['org.agentteams.progress_only'])

    def test_quiet_task_presentation_closes_the_run_without_a_receipt_bubble(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        event = {'room_id': '!task:test', 'event_id': '$planning', 'shared_key': 'key',
                 'sender': '@human:test'}
        managed.bridge = Mock(user_id='@leader:test', agent_ids={'@leader:test'},
                              rooms={event['room_id']: 'team'}, config={})
        managed.matrix = Mock()
        managed.matrix.message.return_value = {'recovery': 'deliver'}
        managed.matrix.message_claim.return_value = {'recovery': 'deliver', 'identity': {},
            'saved_result': '[Task system receipt] execution plan saved',
            'execution': {'checkpoint': {}}}
        with patch('agentteams_codex.managed_matrix.publish_raw_saved', return_value='$quiet') as send:
            managed.message_turn({'event': event, 'task_presentation': ''})
        send.assert_not_called()
        managed.matrix.message_complete.assert_called_once_with({})
        managed.matrix.message_delivered.assert_not_called()
        self.assertEqual(managed.bridge.journal.save.call_count, 1)

    def test_manager_invite_uses_projected_direct_sender_allowlist(self):
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.receipts = Mock()
        managed.bridge = Mock(user_id="@worker:test", rooms={}, agent_ids={"@leader:test"},
            config={"matrix": {"transport": {"dm": {"policy": "allowlist", "allowFrom": ["@manager:test"]}}}})
        managed.bridge.matrix.request.return_value = {"joined_rooms": []}
        managed.observe({"rooms": {}})
        trusted = managed.bridge.join_invites.call_args.args[1]
        self.assertIn("@manager:test", trusted)
        self.assertNotIn("@stranger:test", trusted)

    def test_restored_input_obeys_current_room_sender_policy(self):
        matrix = ManagedMatrix.__new__(ManagedMatrix)
        room, direct = "!team:test", "!personal:test"
        matrix.joined = {room, direct}
        matrix.decode = actionable_events
        transport = {"groupPolicy": "allowlist", "groupAllowFrom": ["@leader:test"],
                     "dm": {"policy": "allowlist", "allowFrom": ["@owner:test"]}}
        matrix.bridge = Mock(user_id="@worker:test", agent_ids={"@leader:test"},
                             rooms={room: "team", direct: "personal"},
                             config={"matrix": {"transport": transport}})
        message = {"event_id": "$old", "type": "m.room.message",
                   "content": {"body": "Continue", "msgtype": "m.text", "m.mentions": {"user_ids": ["@worker:test"]}}}
        with patch.dict(os.environ, {"AGENTTEAMS_MATRIX_DOMAIN": "test"}):
            self.assertIsNone(matrix.classify(room, {**message, "sender": "@owner:test"}))
            self.assertEqual(matrix.classify(room, {**message, "sender": "@leader:test"}), ("message", None))
            self.assertIsNone(matrix.classify(direct, {**message, "sender": "@leader:test"}))
            self.assertEqual(matrix.classify(direct, {**message, "sender": "@owner:test"}), ("message", None))
            transport["groupAllowFrom"] = ["*"]
            self.assertEqual(matrix.classify(room, {**message, "sender": "@owner:test"}), ("message", None))
            transport["groupPolicy"] = "disabled"
            self.assertIsNone(matrix.classify(room, {**message, "sender": "@owner:test"}))
            packet = {**message, "sender": "@controller:test",
                      "content": {**message["content"], "org.agentteams.coordination": {"id": "signed"}}}
            with patch("task_coordination.notification", return_value={"text": "Task assignment", "session_id": "coordination-task:T:assign"}) as verified:
                self.assertEqual(matrix.classify(room, packet), ("task_notification", "T"))
                self.assertEqual(verified.call_args.kwargs["event_id"], "$old")
            typed = {**packet, "type": "org.agentteams.coordination"}
            with patch("task_coordination.notification", return_value={"text": "Plan the admitted task", "session_id": "coordination-handoff:signed"}):
                self.assertEqual(matrix.classify(room, typed), ("message", None))
            with patch("task_coordination.notification", side_effect=ValueError("wrong sender")):
                self.assertIsNone(matrix.classify(room, packet))
                self.assertIsNone(matrix.classify(room, typed))

    def test_media_stages_stable_bytes_and_requires_a_confirmed_matrix_event(self):
        event = {"room_id": "!room:test", "sender": "@manager:test", "event_id": "$source"}
        for response in ("$media", ""):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as directory:
                managed = ManagedMatrix.__new__(ManagedMatrix)
                bridge = managed.bridge = Mock(user_id="@worker:test", agent_ids={"@manager:test"},
                                               workspace=Path(directory))
                managed.matrix = Mock()
                bridge.matrix.request.return_value = {"user_id": bridge.user_id, "device_id": "one"}
                outbox = bridge.workspace / "outbox"
                outbox.mkdir()
                file = outbox / "report.txt"
                file.write_bytes(b"original")
                def stage(identity, calls, *, reply, output_bytes):
                    self.assertEqual(list(output_bytes), [b"original"])
                    self.assertEqual(reply, "Done")
                    file.write_bytes(b"later unrelated write")
                    return "operation"
                def send(room, path, parent, txn, mentions, automatic, *, before_send):
                    before_send()
                    self.assertEqual((room, parent, path.name, path.read_bytes()),
                                     (event["room_id"], "$source", file.name, b"original"))
                    return response
                managed.matrix.message_begin_tools.side_effect = stage
                bridge.matrix.send_file.side_effect = send
                with patch("agentteams_codex.managed_matrix.require_unencrypted_room") as encryption:
                    if response:
                        managed.save_outputs({"event_key": "key"}, event, "Done", [file.name])
                        args, kwargs = managed.matrix.message_finish_tools.call_args
                        self.assertEqual(args[2][0]["content"]["event_id"], response)
                        self.assertEqual(kwargs, {"deliver_result": True})
                    else:
                        with self.assertRaises(RecoveryConflict):
                            managed.save_outputs({"event_key": "key"}, event, "Done", [file.name])
                        managed.matrix.message_finish_tools.assert_not_called()
                    self.assertEqual(encryption.call_count, 3)
                    self.assertEqual(managed.matrix.message_pending_tools.call_count, 2)

    def test_receipts_follow_the_authenticated_worker_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            managed = ManagedMatrix.__new__(ManagedMatrix)
            managed.receipt_checks = {}
            managed.receipts = Receipts(directory)
            managed.bridge = Mock(user_id="@worker:test", rooms={}, config={}, agent_ids=set())
            managed.bridge.matrix.request.return_value = {"joined_rooms": ["!room:test"]}
            event = {"sender": "@human:test", "event_id": "$source", "type": "m.room.message"}
            joined = {"timeline": {"events": [event, {**event, "sender": "@worker:test", "event_id": "$own"}]}}
            managed.observe({"rooms": {"join": {"!room:test": joined, "!left:test": joined}}})
            managed.raw = Mock()
            managed.raw.poll.side_effect = RecoveryConflict("credential no longer belongs to this Worker")
            with self.assertRaises(RecoveryConflict):
                managed.poll()
            self.assertEqual(managed.bridge.matrix.request.call_count, 1)
            managed.raw.poll.side_effect = None
            managed.raw.poll.return_value = ({"state": {"pending": [], "rooms": {}}}, {})
            replacement = Mock()
            managed.bridge.matrix = replacement
            managed.poll()
            sent = replacement.request.call_args.args
            self.assertEqual((sent[0], sent[2]["status"], sent[2]["m.relates_to"]["event_id"]), ("PUT", "received", "$source"))
            managed.receipts.committed(["$source"])
            managed.poll()
            self.assertEqual([call.args[2]["status"] for call in replacement.request.call_args_list], ["received", "read"])

    def test_private_admission_needs_verification_before_new_work(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Mock()
            bridge.journal = Journal(Path(directory) / "codex.json")
            event = {"room_id": "!r:test", "event_id": "$old", "kind": "text", "body": "text"}
            key = matrix_event_key(event["room_id"], event["event_id"])
            bridge.journal.ingest([event], "old cursor")
            bridge.journal.data["events"]["$old"]["status"] = "running"
            managed = ManagedMatrix.__new__(ManagedMatrix)
            managed.bridge = bridge
            managed.matrix = Mock()
            managed.schedule([{**event, "shared_key": key}])
            record = bridge.journal.data["events"]["$old"]
            claim = {"identity": {"event_key": key}, "execution": {}, "recovery": "resume"}
            managed.matrix.message.return_value = {"recovery": "resume"}
            managed.matrix.message_claim.return_value = claim
            managed.message_turn(record)
            op = managed.matrix.message_checkpoint.call_args.args[1]["operation"]
            self.assertEqual(op["state"], "unknown")
            bridge.run_turn.assert_not_called()
            self.assertEqual(bridge.journal.data["cursor"], "old cursor")

    def test_successful_native_completion_must_match_started_operation(self):
        matrix = Mock()
        identity = {"event_key": "key"}
        hook = {"hook_event_name": "PreToolUse", "tool_use_id": "call1", "tool_name": "Bash", "tool_input": {"cmd": "echo ok"}}
        checkpoint_tool(matrix, identity, hook)
        matrix.message_begin_tools.assert_called_once_with(identity, [{"id": "call1", "name": "Bash", "arguments": {"cmd": "echo ok"}}])
        matrix.message.return_value = {"execution": {"checkpoint": {"operation": {"state":"started", "id":"op",
            "evidence": json.dumps([{"id":"call1"}])}}}}
        item = {"id":"call1","type":"commandExecution","status":"completed","exitCode":0}
        for change in ({"status":"inProgress"}, {"exitCode":None}, {"id":"stale"}):
            confirm_native_tool(matrix, identity, {**item, **change})
            matrix.message_finish_tools.assert_not_called()
        confirm_native_tool(matrix, identity, item)
        matrix.message_finish_tools.assert_called_once_with(identity,"op",[{"id":"call1","content":item}])

    def test_terminal_command_failure_and_mcp_error_do_not_fence_following_tools(self):
        matrix = Mock()
        identity = {"event_key": "key"}
        matrix.message.return_value = {"execution": {"checkpoint": {"operation": {"state":"started", "id":"op",
            "evidence": json.dumps([{"id":"call1"}])}}}}
        for item in [
            {"id":"call1", "type":"commandExecution", "status":"completed", "exitCode":7},
            {"id":"call1", "type":"commandExecution", "status":"failed", "exitCode":7},
            {"id":"call1", "type":"mcpToolCall", "status":"completed", "result":{"isError":True, "content":[]}},
        ]:
            with self.subTest(item=item):
                matrix.reset_mock()
                confirm_native_tool(matrix, identity, item)
                matrix.message_finish_tools.assert_called_once_with(identity, "op", [{"id":"call1", "content":item, "status":"error"}])
        matrix.reset_mock()
        confirm_native_tool(matrix, identity, {"id":"call1", "type":"mcpToolCall", "status":"failed", "error":{"message":"connection lost"}})
        matrix.message_finish_tools.assert_not_called()


class InactivePhaseTests(unittest.TestCase):
    def test_unverified_coordination_input_sends_one_failure_without_repeating_inference(self):
        from agentteams_codex.admission import NativeAdmissionBlocked
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.matrix = matrix = Mock()
        identity = {'generation': 3}
        matrix.message.return_value = {'recovery': 'resume'}
        resumed = {'identity': identity, 'recovery': 'resume', 'execution': {'checkpoint': {}},
                   'checkpoint_digest': 'digest', 'input': {'room_id': '!old:test', 'event_id': '$old'}}
        delivering = {'identity': identity, 'recovery': 'deliver', 'execution': {'checkpoint': {}},
                      'saved_result': '处理失败：此前的任务操作尚需核验，本轮已停止。后续消息可以继续处理。'}
        matrix.message_claim.side_effect = [resumed, {**delivering, 'recovery': 'done'}]
        matrix.message_save_reply.return_value = delivering
        managed.bridge = bridge = Mock(workspace=Path('/tmp'), user_id='@leader:test', agent_ids=set(), rooms={}, config={})
        bridge.run_turn.side_effect = NativeAdmissionBlocked('unknown review')
        record = {'event': {'shared_key': 'key', 'room_id': '!old:test', 'event_id': '$old',
                           'sender': '@browser:test', 'body': 'old notification', 'coordination_session': 'review-1'},
                  'outbox_before': [], 'task_presentation': ''}
        sessions = Mock()
        sessions.load.return_value = {'generation': 3, 'checkpoint_digest': 'digest', 'config_generation': 1}
        sessions.usable.return_value = False
        with patch('agentteams_codex.managed_matrix.WorkerSessions', return_value=sessions), \
             patch('agentteams_codex.managed_matrix.rollout_digest', return_value=None), \
             patch('agentteams_codex.managed_matrix.requires_room_history', return_value=False), \
             patch('agentteams_codex.managed_matrix.publish_raw_saved', return_value='$failure') as send:
            managed.message_turn(record)
            managed.message_turn(record)
        bridge.run_turn.assert_called_once()
        matrix.message_save_reply.assert_called_once_with(identity, delivering['saved_result'])
        matrix.message_delivered.assert_called_once_with(identity, '$failure')
        send.assert_called_once()
        self.assertNotIn('org.agentteams.progress_only', send.call_args.kwargs['content'])

    def test_retired_phase_retires_input_without_model_delivery_or_retry(self):
        from agentteams_codex.task_protocol import InactiveTaskPhase
        managed = ManagedMatrix.__new__(ManagedMatrix)
        managed.matrix = matrix = Mock()
        identity = {'generation': 3}
        matrix.message.return_value = {'recovery': 'resume'}
        matrix.message_claim.return_value = {'identity': identity, 'recovery': 'resume',
            'execution': {'checkpoint': {}}, 'checkpoint_digest': 'digest',
            'input': {'room_id': '!old:test', 'event_id': '$old'}}
        managed.bridge = bridge = Mock()
        bridge.run_turn.side_effect = InactiveTaskPhase('Controller retired phase')
        record = {'event': {'shared_key':'key', 'room_id':'!old:test', 'event_id':'$old',
                  'body':'old notification', '_task_protocol_meta': {'teamharness_coordination': {'id':'a'*32}}},
                  'outbox_before': []}
        sessions = Mock()
        sessions.load.return_value = {'generation':3, 'checkpoint_digest':'digest', 'config_generation':1}
        sessions.usable.return_value = False
        with patch('agentteams_codex.managed_matrix.WorkerSessions', return_value=sessions), \
             patch('agentteams_codex.managed_matrix.rollout_digest', return_value=None), \
             patch('agentteams_codex.managed_matrix.requires_room_history', return_value=False), \
             patch('agentteams_codex.managed_matrix.raw_room_history', return_value=[]):
            managed.message_turn(record)
        self.assertEqual(record['status'], 'superseded')
        matrix.message_cancel.assert_called_once_with(identity)
        bridge.persist_codex.assert_not_called()
        matrix.message_delivered.assert_not_called()
        bridge.journal.save.assert_called_once()
