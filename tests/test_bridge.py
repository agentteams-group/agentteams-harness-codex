import hashlib
import io
from importlib.util import find_spec
import os
from pathlib import Path
import queue
import sqlite3
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
source = Path(os.environ.get("AT_SOURCE", "/opt/agentteams/transport"))
transport = (
    source / "deepseek-harness/scripts"
    if (source / "deepseek-harness").is_dir()
    else source
)
sys.path.insert(0, str(transport))
from agentteams_codex.bridge import (
    Bridge,
    Journal,
    snapshot_codex,
    restore_codex,
    actionable_events,
)
from agentteams_codex.client import CodexError


class StateTests(unittest.TestCase):
    def test_runtime_watch_retries_after_an_error_without_replacing_the_live_config(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.name = "worker"
            bridge.home = Path(directory)
            bridge.runtime_path = bridge.home / "runtime.yaml"
            bridge.config_lock = threading.RLock()
            bridge.stop = Mock()
            bridge.stop.is_set.side_effect = [False, False, True]
            old = {"metadata": {"generation": 1}}
            new = {"metadata": {"generation": 2}}
            bridge.config = old
            bridge.refresh_context = Mock()

            def refresh(*args):
                self.assertIs(bridge.config, old)
                if refresh.attempts == 0:
                    refresh.attempts += 1
                    raise OSError("temporary storage failure")
                return new

            refresh.attempts = 0
            with patch.dict(os.environ, {"AGENTTEAMS_STORAGE_PREFIX": "fixture/worker"}), \
                    patch("agentteams_codex.bridge.refresh_worker_snapshot", side_effect=refresh), \
                    patch("agentteams_codex.bridge.trace_event") as trace:
                bridge.watch_runtime_config()

            self.assertIs(bridge.config, new)
            bridge.refresh_context.assert_called_once_with()
            trace.assert_any_call("runtime.config_refresh_failed", error_type="OSError")
            self.assertEqual([call.args for call in bridge.stop.wait.call_args_list], [(5,), (5,)])

    def test_worker_starts_every_ready_room_while_preserving_room_order(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.stop = threading.Event()
            bridge.journal = Journal(Path(directory) / "journal.json")
            bridge.managed = Mock(available={"$first", "$second", "$private", "$team", "$other"})
            bridge.journal.ingest([
                {"event_id": "$first", "room_id": "!task", "recovery": {"task_id": "task"}},
                {"event_id": "$second", "room_id": "!task"},
                {"event_id": "$private", "room_id": "!private"},
                {"event_id": "$team", "room_id": "!team"},
                {"event_id": "$other", "room_id": "!other"},
            ], "cursor")
            rooms_ready = threading.Barrier(5)
            released = threading.Event()

            def process(event_id, record):
                if event_id != "$second":
                    rooms_ready.wait(timeout=3)
                    released.wait()
                record["status"] = "completed"

            bridge.process_room = process
            records = bridge.journal.data["events"]
            running = {}
            try:
                bridge.schedule_rooms(running)
                rooms_ready.wait(timeout=3)
                self.assertEqual(set(running), {"!task", "!private", "!team", "!other"})
                self.assertTrue(all(thread.is_alive() for thread in running.values()))
                self.assertEqual(records["$second"]["status"], "queued")
                self.assertEqual(Journal(bridge.journal.path).data["cursor"], "cursor")
            finally:
                released.set()
                for thread in running.values():
                    thread.join()
            self.assertEqual(records["$first"]["status"], "completed")
            running.clear()
            bridge.schedule_rooms(running)
            running["!task"].join(timeout=3)
            self.assertEqual(records["$second"]["status"], "completed")

    def test_assignment_notification_runs_its_recovered_task_before_later_room_work(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.stop = threading.Event()
            bridge.journal = Journal(Path(directory) / "journal.json")
            bridge.managed = Mock(available={"$assigned", "$later"})
            bridge.journal.ingest([
                {"event_id": "$assigned", "room_id": "!task", "shared_key": "retained",
                 "coordination_session": "coordination-task:exec-one:delivery-one"},
                {"event_id": "$later", "room_id": "!task"},
                {"event_id": "recovery:dev-team/exec-one:1", "room_id": "!task",
                 "recovery": {"task_id": "exec-one"}, "session_source_event_ids": ["$assigned"]},
            ], "cursor")
            records = bridge.journal.data["events"]
            bridge.process_room = Mock()
            running = {}
            bridge.schedule_rooms(running)
            running["!task"].join(timeout=3)
            key = "recovery:dev-team/exec-one:1"
            bridge.process_room.assert_called_once_with(key, records[key])
            self.assertEqual(records["$assigned"]["status"], "queued")
            self.assertEqual(records["$later"]["status"], "queued")

    def test_rate_limited_turn_defers_its_room_and_keeps_the_same_input(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.stop = threading.Event()
            bridge.journal = Journal(Path(directory) / "journal.json")
            bridge.managed = Mock(available={"$first", "$later", "$other"})
            bridge.journal.ingest([
                {"event_id": "$first", "room_id": "!task"},
                {"event_id": "$later", "room_id": "!task"},
                {"event_id": "$other", "room_id": "!other"},
            ], "cursor")
            records = bridge.journal.data["events"]
            bridge.process = Mock(side_effect=CodexError("rate limited", http_status=429))

            with patch("agentteams_codex.bridge.time.time", return_value=100):
                bridge.process_room("$first", records["$first"])
                saved = Journal(bridge.journal.path).data["events"]["$first"]
                self.assertEqual(saved["status"], "queued")
                self.assertEqual(saved["model_retry_at"], 130)
                bridge.process_room = Mock()
                running = {}
                bridge.schedule_rooms(running)
                running["!other"].join(timeout=3)
                bridge.process_room.assert_called_once_with("$other", records["$other"])

            with patch("agentteams_codex.bridge.time.time", return_value=130):
                bridge.schedule_rooms(running)
                running["!task"].join(timeout=3)
                bridge.process_room.assert_called_with("$first", records["$first"])

    def test_manager_skips_completed_source_from_another_runtime_before_native_dispatch(self):
        from agentteams_receipts import Receipts
        with tempfile.TemporaryDirectory() as temporary:
            receipts = Receipts(temporary)
            receipts.enqueue('!private:test', '$done', 'completed')
            bridge = Bridge.__new__(Bridge)
            bridge.manager_receipts = receipts
            bridge.journal = Mock()
            record = {'event': {'room_id': '!private:test', 'event_id': '$done'}, 'status': 'queued'}
            bridge.process('$done', record)
            self.assertEqual(record['status'], 'completed')
            bridge.journal.save.assert_called_once()

    def test_recovered_quiet_phase_retains_delivery_body_without_restarting_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / 'runtime.yaml'
            bridge.runtime_path.write_text('member:\n  runtime: codex\n')
            bridge.config_lock = threading.RLock()
            bridge.config = {}
            bridge.journal = Journal(Path(temporary) / 'journal.json')
            bridge.matrix = Mock()
            event = {'event_id': '$planning', 'room_id': '!task', 'sender': '@human:test',
                     'body': 'plan the task', 'kind': 'text'}
            bridge.journal.ingest([event], 'cursor')
            with patch('agentteams_codex.bridge.prepare', return_value=('model', 'instructions')), \
                 patch('agentteams_codex.bridge.prepare_turn', return_value=(
                     {'role': 'leader', 'sources': [], 'sourceEvent': '$planning', 'retained': 'x' * 200000}, '', None)), \
                 patch('agentteams_codex.bridge.NativeScope') as scope, \
                 patch('agentteams_codex.bridge.completed_answer', return_value='[Task system receipt] saved'), \
                 patch('agentteams_codex.bridge.Client') as factory:
                scope.return_value.presentation.return_value = ''
                scope.return_value.reply.return_value = '[Task system receipt] saved'
                client = factory.return_value.__enter__.return_value
                client.open_thread.return_value = {'id': 'thread-1', 'turns': []}
                self.assertEqual(bridge.run_turn(event, bridge.journal.data['events']['$planning']),
                                 '[Task system receipt] saved')
                self.assertEqual(Journal(bridge.journal.path).data['events']['$planning']['task_presentation'], '')
                client.start.assert_not_called()
                native_env = factory.call_args.kwargs['env']
                self.assertNotIn('AGENTTEAMS_CODEX_TASK_CONTEXT', native_env)
                self.assertIn('AGENTTEAMS_CODEX_NATIVE_SCOPE', native_env)
                self.assertEqual(scope.call_args.args[2]['retained'], 'x' * 200000)

    def test_read_checkpoint_requires_native_user_input_and_a_successful_snapshot(self):
        bridge = Bridge.__new__(Bridge)
        bridge.journal = Mock()
        bridge.persist_codex = Mock()
        client = Mock()
        client.request.return_value = {"thread": {"turns": [{"id": "turn", "items": []}]}}
        record = {}
        bridge.checkpoint_input(client, "thread", "turn", record)
        self.assertNotIn("input_checkpointed", record)
        client.request.return_value["thread"]["turns"][0]["items"] = [{"type": "userMessage"}]
        bridge.persist_codex.side_effect = OSError("checkpoint unavailable")
        bridge.checkpoint_input(client, "thread", "turn", record)
        self.assertNotIn("input_checkpointed", record)
        bridge.persist_codex.side_effect = None
        bridge.checkpoint_input(client, "thread", "turn", record)
        self.assertTrue(record["input_checkpointed"])
        bridge.journal.save.assert_called_once()

    def test_supplement_is_not_lost_when_completion_wins_interrupt(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / "runtime.yaml"
            bridge.runtime_path.write_text("member:\n  runtime: codex\n")
            bridge.config = {}
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.config_lock = threading.RLock()
            bridge.stop = threading.Event()
            bridge.reply = Mock()
            bridge.matrix = Mock()
            bridge.direct_member = Mock(return_value=False)
            bridge.persist_codex = Mock()
            event = {"event_id": "$original", "room_id": "!dm", "sender": "@human:test", "body": "original", "kind": "text"}
            supplement = {**event, "event_id": "$supplement", "body": "additional input", "control": True,
                          "execution_control": {"action": "steer"}}
            bridge.journal.ingest([event, supplement], "cursor")
            controls = queue.Queue()
            controls.put((supplement, "/steer", "additional input", "thread-1", "turn-1"))
            bridge.room_turns = {"!dm": {"event": event, "thread_id": "thread-1", "turn_id": "turn-1",
                                        "controls": controls, "pending_requests": {}}}
            with patch("agentteams_codex.bridge.prepare", return_value=("model", "instructions")), patch("agentteams_codex.bridge.prepare_turn", return_value=({'role': 'worker', 'sources': [], 'sourceEvent': '$request'}, '', None)), patch("agentteams_codex.bridge.Client") as factory:
                client = factory.return_value.__enter__.return_value
                client.open_thread.return_value = {"id": "thread-1", "turns": []}
                client.start.return_value = {"id": "turn-1"}
                client.control.side_effect = CodexError("turn already completed")
                client.next_event.return_value = {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}}
                bridge.run_turn(event, bridge.journal.data["events"]["$original"])
            pending = Journal(bridge.journal.path).data["events"]["$supplement"]
            self.assertEqual(pending["status"], "queued")
            self.assertFalse(pending["event"]["control"])
            self.assertEqual(pending["event"]["body"], "additional input")

    def test_image_steering_uses_native_input_without_interrupting(self):
        bridge = Bridge.__new__(Bridge)
        bridge.matrix = Mock()
        client = Mock()
        workspace = Path("/agent/workspace")
        image = workspace / "diagram.png"
        source = {"event_id": "$image", "room_id": "!dm", "kind": "image"}
        with patch("agentteams_codex.bridge.materialize_attachment", return_value=("inspect diagram.png", image)):
            text = bridge.steer_input(client, "thread", "turn", source, "diagram.png", workspace)
        self.assertIn("$image", text)
        client.control.assert_called_once_with("turn/steer", "thread", "turn", text, image=image)

    def test_dashboard_supplements_steer_the_same_turn_in_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / "runtime.yaml"
            bridge.runtime_path.write_text("member:\n  runtime: codex\n")
            bridge.config, bridge.agent_ids, bridge.user_id = {}, set(), "@agent:test"
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.config_lock, bridge.stop = threading.RLock(), threading.Event()
            bridge.reply, bridge.execution_status = Mock(), Mock()
            bridge.matrix = Mock()
            bridge.direct_member = Mock(return_value=True)
            event = {"event_id": "$original", "room_id": "!dm", "sender": "@human:test", "body": "original", "kind": "text"}
            bridge.journal.ingest([event], "cursor")
            bridge.room_turns = {"!dm": {"event": event, "thread_id": "thread-1", "turn_id": "turn-1", "controls": queue.Queue(), "pending_requests": {}}}
            for index in range(2):
                self.assertTrue(bridge.handle_control({**event, "event_id": f"$supplement-{index}",
                    "body": "additional input", "execution_control": {
                        "action": "steer", "agent_id": bridge.user_id, "run_id": "$original"}}))
            bridge.persist_codex = Mock()
            with patch("agentteams_codex.bridge.prepare", return_value=("model", "instructions")), patch("agentteams_codex.bridge.prepare_turn", return_value=({'role': 'worker', 'sources': [], 'sourceEvent': '$request'}, '', None)), patch("agentteams_codex.bridge.Client") as factory, patch("agentteams_codex.bridge.saved_message", side_effect=lambda _home, _thread, _role, text: "native-row" if "$supplement-0" in text else None):
                client = factory.return_value.__enter__.return_value
                client.open_thread.return_value = {"id": "thread-1", "turns": []}
                client.start.return_value = {"id": "turn-1"}
                client.next_event.return_value = {"method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed"}}}
                bridge.run_turn(event, bridge.journal.data["events"]["$original"])
            calls = [call.args for call in client.control.call_args_list]
            self.assertEqual([call[:3] for call in calls], [("turn/steer", "thread-1", "turn-1")] * 2)
            for index, (_, _, _, text) in enumerate(calls):
                self.assertTrue(text.startswith(f"[Matrix $supplement-{index}]\n"))
                self.assertIn("Keep earlier requirements unless the user explicitly changes or withdraws them.", text)
                self.assertIn("one final response", text)
                self.assertTrue(text.endswith("\nadditional input"))
            client.start.assert_called_once()
            self.assertEqual([call.args[1] for call in bridge.execution_status.call_args_list], ["running"])
            restored = Journal(bridge.journal.path)
            for index in range(2):
                self.assertEqual(restored.data["events"][f"$supplement-{index}"]["status"], "completed")
            self.assertTrue(restored.data["events"]["$supplement-0"]["input_checkpointed"])
            self.assertNotIn("input_checkpointed", restored.data["events"]["$supplement-1"])
            bridge.persist_codex.assert_called_with(include_workspace=False)

    @unittest.skipUnless(find_spec("group_matrix"), "shared group control protocol unavailable")
    def test_group_steer_and_stop_use_the_same_native_turn(self):
        self.exercise_advertised_controls()

    @unittest.skipUnless(find_spec("group_matrix"), "shared group control protocol unavailable")
    def test_task_room_stop_reports_blocked_after_the_native_turn_is_interrupted(self):
        self.exercise_advertised_controls(task={"task_id": "exec-1", "team_id": "team", "generation": 2})

    def exercise_advertised_controls(self, task=None):
        from group_matrix import GroupRun

        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / "runtime.yaml"
            bridge.runtime_path.write_text("member:\n  runtime: codex\n")
            bridge.config = {}
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.config_lock, bridge.stop = threading.RLock(), threading.Event()
            bridge.room_turns, bridge.matrix = {}, Mock()
            bridge.direct_member = Mock(return_value=False)
            event = {"event_id": "$original", "room_id": "!team:test", "sender": "@human:test", "body": "original",
                     "kind": "text", "message_execution": {"event_key": "source", "generation": 1}, "thread_id": None}
            if task:
                event.pop("message_execution")
                event.update(recovery=task, coordination_session="recovery:team/exec-1", room_id="!task:test")
            report = Mock(return_value=True)
            bridge.report_interrupted_task = report
            steer = {"action": "steer", "event_id": "$steer", "body": "updated input"}
            stop = {"action": "stop", "event_id": "$stop"}
            group = Mock()
            group.poll.return_value = [steer, stop]
            with (
                patch.object(GroupRun, "start", return_value=group) as advertise,
                patch("agentteams_codex.bridge.prepare", return_value=("model", "instructions")),
                patch("agentteams_codex.bridge.prepare_turn", return_value=({"sourceEvent": "$original", "role": "worker"}, "", None)),
                patch("agentteams_codex.bridge.require_hooks"),
                patch("agentteams_codex.bridge.saved_message", return_value=True),
                patch("agentteams_codex.bridge.NativeScope.require_admitted",
                      side_effect=RuntimeError("unverified interrupted tool") if task else None) as admission,
                patch("agentteams_codex.bridge.Client") as factory,
            ):
                client = factory.return_value.__enter__.return_value
                client.open_thread.return_value = {"id": "thread-1", "turns": []}
                client.start.return_value = {"id": "turn-1"}
                client.next_event.return_value = {"method": "turn/completed", "params": {
                    "turn": {"id": "turn-1", "status": "interrupted"}}}
                record = {"status": "queued"}
                bridge.run_turn(event, record)
            calls = [call.args for call in client.control.call_args_list]
            self.assertEqual(calls[0][:3], ("turn/steer", "thread-1", "turn-1"))
            self.assertTrue(calls[0][3].startswith("[Matrix $steer]\n"))
            self.assertIn("Address the original request and all applicable supplements in one final response.", calls[0][3])
            self.assertTrue(calls[0][3].endswith("\n\nupdated input"))
            self.assertEqual(calls[1:], [("turn/interrupt", "thread-1", "turn-1")])
            client.start.assert_called_once()
            self.assertEqual([call.args[:2] for call in group.settle.call_args_list], [(steer, "accepted"), (stop, "stopped")])
            group.close.assert_called_once_with("stopped")
            if task:
                admission.assert_not_called()
                self.assertEqual(advertise.call_args.kwargs["task"], task)
                report.assert_called_once_with(task)
                self.assertTrue(record["task_result_delivered"])
            else:
                admission.assert_called_once()
                report.assert_not_called()

    def test_only_valid_cross_session_self_trigger_bypasses_self_filter(self):
        event = {
            "type": "m.room.message",
            "sender": "@leader:matrix",
            "event_id": "$trigger",
            "content": {
                "msgtype": "m.text",
                "body": "continue project",
                "m.teamharness.trigger": {
                    "type": "PROJECT_REQUESTED",
                    "kind": "self_cross_session",
                    "agentId": "@leader:matrix",
                    "sourceSession": "matrix:!source",
                    "targetSession": "matrix:!target",
                    "targetRoomId": "!target",
                },
            },
        }
        payload = {"rooms": {"join": {"!target": {"timeline": {"events": [event]}}}}}
        self.assertEqual(
            len(
                actionable_events(payload, {"!target": "team"}, "@leader:matrix", set())
            ),
            1,
        )
        event["content"]["m.teamharness.trigger"]["agentId"] = "@other:matrix"
        self.assertEqual(
            actionable_events(payload, {"!target": "team"}, "@leader:matrix", set()), []
        )

    def test_ingress_is_durable_and_duplicate_keeps_original_status(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(os.environ, {}, clear=True),
        ):
            path = Path(temporary) / "journal.json"
            journal = Journal(path)
            journal.ingest([{"event_id": "$one", "body": "task"}], "cursor-1")
            journal.data["events"]["$one"]["status"] = "completed"
            journal.ingest([{"event_id": "$one", "body": "duplicate"}], "cursor-2")
            restored = Journal(path)
            self.assertEqual(restored.data["events"]["$one"]["status"], "completed")
            self.assertEqual(restored.data["events"]["$one"]["event"]["body"], "task")
            self.assertEqual(restored.data["cursor"], "cursor-2")

    def test_native_snapshot_restores_sqlite_and_sessions_without_auth(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            (home / "sessions").mkdir(parents=True)
            (home / "sessions/turn.jsonl").write_text("session history\n")
            (home / "auth.json").write_text("never-export-this-secret")
            with sqlite3.connect(home / "state.sqlite") as database:
                database.execute("create table threads (id text)")
                database.execute("insert into threads values ('thread-1')")
            snapshot_codex(home, root / "state.tar.gz")
            restored = root / "restored"
            restored.mkdir()
            restore_codex(root / "state.tar.gz", restored)
            self.assertFalse((restored / "auth.json").exists())
            self.assertEqual(
                (restored / "sessions/turn.jsonl").read_text(), "session history\n"
            )
            with sqlite3.connect(restored / "state.sqlite") as database:
                self.assertEqual(
                    database.execute("select id from threads").fetchone(), ("thread-1",)
                )

    def test_snapshot_rejects_path_escape_and_auth(self):
        for filename in ("../escape", "auth.json"):
            with (
                self.subTest(filename=filename),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                with tarfile.open(root / "bad.tar.gz", "w:gz") as archive:
                    info = tarfile.TarInfo(filename)
                    info.size = 1
                    archive.addfile(info, io.BytesIO(b"x"))
                with self.assertRaises(ValueError):
                    restore_codex(root / "bad.tar.gz", root / "home")

    def test_delivery_retry_does_not_repeat_model_or_side_effects(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(os.environ, {}, clear=True),
        ):
            bridge = Bridge.__new__(Bridge)
            bridge.name = "worker"
            bridge.workspace = Path(temporary)
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.matrix = Mock()
            bridge.matrix.send_content.side_effect = [
                OSError("temporary delivery failure"),
                "$reply",
            ]
            bridge.agent_ids = set()
            bridge.user_id = "@worker:matrix"
            bridge.run_turn = Mock(return_value="completed result")
            bridge.persist_codex = Mock(side_effect=[OSError("temporary checkpoint failure"), None])
            event = {
                "event_id": "$one",
                "room_id": "!room:matrix",
                "sender": "@human:matrix",
                "body": "do work",
                "kind": "text",
            }
            bridge.journal.ingest([event], "cursor")
            record = bridge.journal.data["events"]["$one"]
            with self.assertRaises(OSError):
                bridge.process("$one", record)
            bridge.journal = Journal(bridge.journal.path)
            record = bridge.journal.data["events"]["$one"]
            with self.assertRaises(OSError):
                bridge.process("$one", record)
            bridge.process("$one", record)
            bridge.run_turn.assert_called_once()
            self.assertEqual(record["status"], "completed")
            self.assertEqual(
                bridge.matrix.send_content.call_args_list[0],
                bridge.matrix.send_content.call_args_list[1],
            )

    def test_private_message_stops_after_interrupted_attempts_and_allows_the_next(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {}, clear=True):
            bridge = Bridge.__new__(Bridge)
            bridge.name = "manager"
            bridge.workspace = Path(temporary)
            bridge.journal = Journal(bridge.workspace / "journal.json")
            bridge.matrix = Mock()
            bridge.matrix.send_content.side_effect = ["$failure", "$next-reply"]
            bridge.agent_ids = set()
            bridge.user_id = "@manager:matrix"
            bridge.run_turn = Mock(side_effect=[KeyboardInterrupt] * 4 + ["next reply"])
            bridge.persist_codex = Mock()
            event = {"event_id": "$dm", "room_id": "!private:matrix", "sender": "@human:matrix", "body": "hello"}
            next_event = {**event, "event_id": "$next"}
            bridge.journal.ingest([event, next_event], "cursor")
            for _ in range(4):
                with self.assertRaises(KeyboardInterrupt):
                    bridge.process("$dm", bridge.journal.data["events"]["$dm"])
                bridge.journal = Journal(bridge.journal.path)

            bridge.process("$dm", bridge.journal.data["events"]["$dm"])
            self.assertEqual(bridge.run_turn.call_count, 4)
            self.assertIn("已停止重试", bridge.matrix.send_content.call_args.args[1]["body"])
            bridge.process("$next", bridge.journal.data["events"]["$next"])
            self.assertEqual(bridge.matrix.send_content.call_args.args[1]["body"], "next reply")

    def test_verified_private_peer_can_steer_a_self_originated_turn(self):
        bridge = Bridge.__new__(Bridge)
        bridge.user_id = '@worker:matrix'
        bridge.config = {}
        bridge.agent_ids = {'@other-agent:matrix'}
        bridge.rooms = {'!dm': 'personal'}
        bridge.matrix = Mock()
        bridge.matrix.request.return_value = {'joined': {'@worker:matrix': {}, '@human:matrix': {}}}
        scheduled = {'event_id': '$scheduled', 'room_id': '!dm', 'sender': bridge.user_id}
        self.assertTrue(bridge.direct_member(scheduled))
        controls = queue.Queue()
        bridge.room_turns = {'!dm': {'event': scheduled, 'thread_id': 'thread', 'turn_id': 'turn', 'controls': controls, 'pending_requests': {}}}
        bridge.journal = Mock()
        bridge.journal.data = {'cursor': 'verified-cursor'}
        bridge.reply = Mock()
        bridge.task_supplement = Mock(return_value=False)
        event = {'event_id': '$human', 'room_id': '!dm', 'sender': '@human:matrix', 'body': 'new input',
                 'execution_control': {'action': 'steer', 'agent_id': bridge.user_id, 'run_id': '$scheduled'}}
        self.assertTrue(bridge.handle_control(event))
        self.assertEqual(controls.get()[1], '/steer')
        bridge.matrix.request.return_value['joined']['@third:matrix'] = {}
        self.assertFalse(bridge.direct_member(scheduled))
        bridge.handle_control(event)
        self.assertTrue(controls.empty())

    def test_turn_recreates_a_missing_room_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / "runtime.yaml"
            bridge.runtime_path.write_text("member:\n  runtime: codex\n")
            bridge.config_lock = threading.RLock()
            bridge.config = {}
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.matrix = Mock()
            event = {"event_id": "$room", "room_id": "!task", "sender": "@human:test",
                     "body": "work", "kind": "text"}
            bridge.journal.ingest([event], "cursor")
            missing = bridge.workspace / ".rooms" / hashlib.sha256(event["room_id"].encode()).hexdigest()
            turn_event = {**event, "message_workspace": missing}
            with patch("agentteams_codex.bridge.prepare", return_value=("model", "instructions")), \
                 patch("agentteams_codex.bridge.prepare_turn", return_value=(
                     {"role": "worker", "sources": [], "sourceEvent": "$room"}, "", None)), \
                 patch("agentteams_codex.bridge.NativeScope") as scope, \
                 patch("agentteams_codex.bridge.completed_answer", return_value="receipt"), \
                 patch("agentteams_codex.bridge.Client") as factory:
                scope.return_value.presentation.return_value = ""
                scope.return_value.reply.return_value = "receipt"
                factory.return_value.__enter__.return_value.open_thread.return_value = {"id": "thread-1", "turns": []}
                self.assertEqual(bridge.run_turn(turn_event, bridge.journal.data["events"]["$room"]), "receipt")
            self.assertTrue(missing.is_dir())
            self.assertEqual(factory.call_args.args[0], missing)

    def test_turn_refuses_a_missing_task_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            bridge = Bridge.__new__(Bridge)
            bridge.workspace = bridge.home = bridge.plugin = Path(temporary)
            bridge.runtime_path = Path(temporary) / "runtime.yaml"
            bridge.runtime_path.write_text("member:\n  runtime: codex\n")
            bridge.config_lock = threading.RLock()
            bridge.config = {}
            bridge.journal = Journal(Path(temporary) / "journal.json")
            bridge.matrix = Mock()
            event = {"event_id": "$task", "room_id": "!task", "sender": "@human:test",
                     "body": "work", "kind": "text"}
            bridge.journal.ingest([event], "cursor")
            missing = bridge.workspace / "tasks" / "exec" / ".rooms" / "workspace"
            with patch("agentteams_codex.bridge.prepare", return_value=("model", "instructions")), \
                 patch("agentteams_codex.bridge.prepare_turn", return_value=(
                     {"role": "worker", "sources": [], "sourceEvent": "$task"}, "", str(missing))), \
                 patch("agentteams_codex.bridge.Client") as factory:
                with self.assertRaises(CodexError):
                    bridge.run_turn(event, bridge.journal.data["events"]["$task"])
                factory.assert_not_called()
            self.assertFalse(missing.exists())

    def test_control_is_scoped_to_room_and_requesting_human(self):
        bridge = Bridge.__new__(Bridge)
        bridge.config = {"team": {"admin": {"matrixUserId": "@admin:matrix"}}}
        bridge.agent_ids = {"@other-agent:matrix"}
        controls = queue.Queue()
        bridge.reply = Mock()
        bridge.room_turns = {"!one": {"event": {"room_id": "!one", "sender": "@human:matrix"}, "controls": controls, "pending_requests": {}}}
        event = {"body": "/cancel", "room_id": "!one", "sender": "@other-agent:matrix"}
        self.assertFalse(bridge.handle_control({**event, "body": "/redirect ordinary text"}))
        self.assertTrue(bridge.handle_control(event))
        self.assertTrue(controls.empty())
        bridge.handle_control({**event, "sender": "@human:matrix", "room_id": "!other"})
        self.assertTrue(controls.empty())
        bridge.handle_control({**event, "sender": "@human:matrix"})
        self.assertEqual(controls.get()[1], "/cancel")


if __name__ == "__main__":
    unittest.main()
