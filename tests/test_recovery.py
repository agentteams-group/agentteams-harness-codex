"""Recovery adapter unit regressions; these do not run the native model."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

source = Path(os.environ["AT_SOURCE"])
lib = source / "shared/lib" if (source / "shared/lib").is_dir() else Path("/opt/agentteams/scripts/lib")
transport = source / "deepseek-harness/scripts" if (source / "deepseek-harness").is_dir() else source
sys.path[:0] = [str(lib), str(transport), str(Path(__file__).resolve().parents[1] / "src")]
from task_recovery import Recovery, RecoveryConflict
from worker_sessions import WorkerSessions
from agentteams_codex.bridge import Bridge, Journal
from agentteams_codex.managed_matrix import ManagedMatrix


class RecoveryTests(unittest.TestCase):
    def test_resumed_commands_require_task_checkpoint_and_terminal_result(self):
        from agentteams_codex.native_input import completed_commands
        from task_operation import begin, finish, result_bytes
        thread = '11111111-1111-4111-8111-111111111111'
        sessions = self.bridge.home / 'sessions'
        sessions.mkdir(exist_ok=True)
        path = sessions / ('rollout-test-' + thread + '.jsonl')
        rows = [{'type': 'session_meta', 'payload': {'id': thread}}]
        cp = {}
        for i, status in enumerate(['Process exited with code 0', 'Process running with session ID 5',
                                    'Process exited with code 1']):
            cmd, key = f'echo {i}', f'call-{i}'
            out = f'Chunk ID: 123\n{status}\nOutput:\n{i}\n'
            call = {'id': key, 'name': 'Bash', 'arguments': {'command': cmd}}
            op, cp = begin(cp, ['team', 't1'], [call])
            data = result_bytes(cp, op, [{'id': key, 'content': out}])
            digest = hashlib.sha256(data).hexdigest()
            cp = finish(cp, op, {'key': 'tools-' + digest, 'sha256': digest, 'size': len(data)})
            rows.extend([{'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec_command',
                         'call_id': key, 'arguments': json.dumps({'cmd': cmd})}},
                         {'type': 'response_item', 'payload': {'type': 'function_call_output',
                         'call_id': key, 'output': out}}])
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
        def restored(task):
            return completed_commands(self.bridge.home, thread, 'team', task, cp)
        self.assertEqual(restored('t1'), [{'command': 'echo 0', 'output': '0\n'}])
        self.assertEqual(restored('other'), [])
        path.write_text(path.read_text().replace('Chunk ID: 123', 'Chunk ID: 999'))
        self.assertEqual(restored('t1'), [])

    def test_submitted_task_displays_its_saved_business_result_in_the_same_run(self):
        for status, summary in [
            ('SUCCESS', '已生成 quiet-result.txt，逐字节验证通过。'),
            ('REVISION_NEEDED', '检查发现内容与要求不符，需修正后复审。'),
            ('BLOCKED', '输入文件缺失，当前无法执行验证。'),
        ]:
            with self.subTest(status=status):
                self.recovery.current.return_value = {
                    **self.task, 'status': 'submitted', 'task_plan_id': 'plan',
                    'submission_id': 'submission', 'result_status': status}
                with patch('agentteams_codex.bridge.publish_raw_saved', return_value='$result') as send:
                    self.bridge.deliver_task(self.recovery, 't1', 'team', '!task:test',
                                             self.task['execution'], summary)
                self.assertEqual(send.call_args.args[2], summary)
                content = send.call_args.kwargs['content']
                self.assertEqual(content['org.agentteams.run']['blocks'],
                                 [{'type': 'text', 'text': summary}])
                self.assertEqual(content['org.agentteams.run']['run_id'],
                                 content['org.agentteams.run_id'])

    def test_stage_delivery_precedes_handoff_context_injection_without_a_model_call(self):
        from types import SimpleNamespace
        order = []
        outgoing = {'task': {'id': 't1', 'submissionId': 's1'}, 'notification': {'status': 'queued', 'eventId': 'n1'}}
        scope_path = Path(self.tmp.name) / 'scope.json'
        scope_path.write_text(json.dumps({'outgoing': outgoing}))
        scope = SimpleNamespace(path=scope_path, reply=lambda: '业务结论')
        self.bridge.plugin = Path(self.tmp.name)
        self.bridge.persist_codex = Mock(side_effect=lambda **kw: order.append('persist'))
        self.bridge.deliver_task = Mock(side_effect=lambda *a: order.append('publish-result') or '$result')
        self.recovery.prepare_reply.return_value = ({'execution': {'checkpoint': {'reply_txn': 'one'}}}, '业务结论')
        self.recovery.delivered.side_effect = lambda *a: order.append('ack-result')
        receipt = {'receiptId': 'sent-one', 'fact': '已向下游发送真实交接，不需要回复。'}
        native = SimpleNamespace(controller_json=Mock(), dispatched_receipts=Mock(side_effect=lambda *a, **kw: order.append('confirm-handoff') or [receipt]))
        client = Mock()
        client.request.side_effect = lambda *a: order.append('inject')
        with patch('agentteams_codex.bridge.common', return_value=native), patch('agentteams_codex.bridge.saved_message', side_effect=[None, 'digest']):
            self.bridge.finish_task_delivery(client, {'event_id': '$source', 'recovery': {'task_id': 't1', 'team_id': 'team'}, 'room_id': '!task:test'}, {}, scope, 'native-thread')
        self.assertLess(order.index('publish-result'), order.index('confirm-handoff'))
        self.assertLess(order.index('ack-result'), order.index('inject'))
        client.start.assert_not_called()
        self.assertEqual(client.request.call_args.args[0], 'thread/inject_items')
        self.assertEqual(json.loads(scope_path.read_text())['observed']['sent-one']['rows'], ['digest'])

    def test_late_handoff_receipt_survives_restart_and_injects_without_inference(self):
        from types import SimpleNamespace
        thread = '445a4b30-92ca-4fd8-91e4-000000000002'
        rollout = self.bridge.home / 'sessions' / ('rollout-test-' + thread + '.jsonl')
        rollout.parent.mkdir()
        rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': thread}}) + '\n')
        pending = {'thread_id': thread, 'scope_file': str(self.bridge.home / 'missing-scope.json'), 'observed': {},
                   'outgoing': {'task': {'id': 't1', 'submissionId': 's1'}, 'notification': {'status': 'queued', 'eventId': 'n1'}}}
        self.bridge.workspace = self.bridge.home
        self.bridge.config['member'] = {'role': 'worker', 'runtime': 'codex'}
        self.bridge.plugin = self.bridge.home
        self.bridge.persist_codex = Mock()
        self.bridge.journal.data['handoff_context'] = {'$source': pending}
        self.bridge.managed = ManagedMatrix.__new__(ManagedMatrix)
        self.bridge.managed.bridge = self.bridge
        event = {"room_id": "!task:test", "event_id": "$source", "recovery": {"task_id": "t1"}}
        record = {"event": event, "status": "completed", "thread_id": thread}
        self.bridge.journal.data["events"]["$source"] = record
        self.bridge.managed.remember_room_thread(record)
        self.bridge.journal.save()
        native = SimpleNamespace(controller_json=Mock(), dispatched_receipts=Mock(return_value=[]))
        with patch('agentteams_codex.bridge.common', return_value=native), patch('agentteams_codex.bridge.Client') as factory:
            self.bridge.flush_handoff_context()
            factory.assert_not_called()
            self.assertIn('$source', self.bridge.journal.data['handoff_context'])
            self.bridge.journal = Journal(self.bridge.journal.path)
            receipt = {'receiptId': json.dumps(['dispatch', 'n1', 'matrix:$sent']), 'fact': 'Confirmed actual downstream notification.'}
            native.dispatched_receipts.return_value = [receipt]
            client = factory.return_value.__enter__.return_value
            def persist_native(method, request):
                if method == 'thread/inject_items':
                    with rollout.open('a') as stream:
                        stream.write(json.dumps({'type': 'response_item', 'payload': request['items'][0]}) + '\n')
                return {}
            client.request.side_effect = persist_native
            self.bridge.flush_handoff_context()
            self.assertEqual(self.bridge.journal.data['handoff_context'], {})
            self.assertEqual([call.args[0] for call in client.request.call_args_list], ['thread/resume', 'thread/inject_items'])
            client.start.assert_not_called()
            self.bridge.run_turn.assert_not_called()
            self.bridge.journal = Journal(self.bridge.journal.path)
            self.bridge.flush_handoff_context()
            self.assertEqual(client.request.call_count, 2)
            self.assertEqual(self.bridge.managed.room_thread({"room_id": "!task:test"}), thread)

    def test_late_assignment_initializes_task_server_context_without_model_turn(self):
        from agentteams_codex.task_protocol import CONTEXT_ENV
        event = {"shared_key": "late", "event_id": "$late", "room_id": "!task:test"}
        work = {"kind": "task", "task_id": "t1", "team_id": "team"}
        self.bridge.workspace = self.bridge.home
        self.bridge.plugin = self.bridge.home
        self.bridge.runtime_path = self.bridge.home / "runtime.yaml"
        self.bridge.managed = Mock()
        self.bridge.managed.matrix.recovery = self.recovery
        self.bridge.managed.matrix.native_input.return_value = {"input": {
            "intent": "task_notification", "work": work, "room_id": "!task:test",
            "event_id": "$late", "input": {"sender": "@leader:test"}}}
        self.bridge.managed.classify.return_value = ("task_notification", "t1")
        self.bridge.journal.data["events"]["recovery:team/t1:2"] = {"status": "completed"}
        config = {"member": {"role": "worker"}, "desired": {"model": {"gatewayKey": "fixture"}}}
        with patch("agentteams_codex.bridge.read_runtime", return_value=config), \
                patch("agentteams_codex.bridge.prepare", return_value=("fixture", "instructions")), \
                patch("agentteams_codex.bridge.task_thread", return_value=("native-thread", self.view)), \
                patch("agentteams_codex.bridge.rollout_digest", return_value=None), \
                patch("agentteams_codex.bridge.Client") as factory:
            client = factory.return_value.__enter__.return_value
            client.open_thread.return_value = {"id": "native-thread"}
            self.assertTrue(self.bridge.attach_late_assignment(event))
            context = json.loads(factory.call_args.kwargs["env"][CONTEXT_ENV])
            self.assertEqual(context, {"role": "worker", "sourceEvent": "$late", "sourceRoom": "!task:test", "sources": []})
            self.bridge.managed.commit_for_turn.assert_called_once_with(client, "native-thread", {"room_id": "!task:test", "recovery": work})
            client.start.assert_not_called()
            self.bridge.run_turn.assert_not_called()

    def test_task_stdio_survives_missing_scope_and_accepts_later_context(self):
        import io
        from types import SimpleNamespace
        from agentteams_codex import task_protocol
        scope = self.bridge.home / "late-scope.json"
        def lines():
            yield json.dumps({"id": 1, "method": "initialize"})
            yield json.dumps({"id": 2, "method": "tools/list"})
            scope.write_text(json.dumps({"context": {"role": "worker", "sourceEvent": "$late", "sources": []}}))
            yield json.dumps({"id": 3, "method": "tools/list"})
        output = io.StringIO()
        env = {"AGENTTEAMS_PLUGIN_DIR": str(self.bridge.home), "AGENTTEAMS_CODEX_NATIVE_SCOPE": str(scope)}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(task_protocol.sys, "stdin", lines()), \
                patch.object(task_protocol.sys, "stdout", output), \
                patch.object(task_protocol, "common", return_value=SimpleNamespace(schema=lambda role: {"description": "Task", "inputSchema": {}})), \
                patch.object(task_protocol.importlib, "import_module", return_value=SimpleNamespace(list_tools=lambda: [])):
            task_protocol.main()
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(replies[0]["id"], 1)
        self.assertIn("serverInfo", replies[0]["result"])
        self.assertEqual(replies[1]["error"]["code"], -32000)
        self.assertEqual(replies[2]["result"]["tools"][0]["name"], "task")

    def test_previous_worker_without_membership_does_not_claim(self):
        self.task["execution"]["instance_id"] = "old-instance"
        self.bridge.matrix.request.return_value = {"joined_rooms": []}
        self.bridge.recover_tasks()
        self.recovery.claim.assert_not_called()
        self.bridge.matrix.send_content.assert_not_called()
        self.bridge.matrix.request.return_value = {"joined_rooms": ["!task:test"]}
        self.bridge.recover_tasks()
        self.recovery.claim.assert_called_once()

    def test_sync_starts_before_task_recovery(self):
        self.bridge.stop = threading.Event()
        with patch.dict(os.environ, {"AGENTTEAMS_STORAGE_PREFIX": "store"}), patch("agentteams_codex.bridge.threading.Thread") as factory:
            def recover():
                factory.assert_called_once_with(target=self.bridge.watch_runtime_config, daemon=True)
                factory.return_value.start.assert_called_once()
                self.bridge.stop.set()
            self.bridge.recover_tasks = recover
            self.bridge.run()

    def test_initial_recovery_disconnect_does_not_exit_bridge(self):
        import threading
        from task_recovery import RecoveryUnavailable
        self.bridge.stop = threading.Event()
        self.bridge.stop.wait = Mock(return_value=False)
        self.bridge.managed = self.bridge.manager_receipts = None
        self.bridge.poll = Mock()
        self.bridge.recover_tasks = Mock(side_effect=[RecoveryUnavailable("Controller restarting"), None])
        with patch("agentteams_codex.bridge.threading.Thread") as factory:
            factory.return_value.start.side_effect = self.bridge.stop.set
            self.bridge.run()
        self.assertEqual(self.bridge.recover_tasks.call_count, 2)
        factory.return_value.start.assert_called_once()
        self.bridge.run_turn.assert_not_called()

    def test_confirmed_inner_delivery_does_not_repeat_outer_reply_preparation(self):
        event = {'room_id': '!task:test', 'event_id': '$source', 'recovery': {
            'task_id': 't1', 'team_id': 'team', 'spec': 'requirements',
            **{k: self.task['execution'][k] for k in ('instance_id', 'generation', 'process_id')}}}
        record = {'event': event}
        self.bridge.persist_codex = Mock()
        self.bridge.run_turn.side_effect = lambda *a: record.update(task_result_delivered='$business-result') or '业务结果'
        with patch('agentteams_codex.bridge.task_thread', return_value=('existing-thread', self.view)):
            self.bridge.process_recovered_task('$source', record)
        self.recovery.prepare_reply.assert_not_called()
        self.assertEqual(record['status'], 'completed')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = Bridge.__new__(Bridge)
        self.bridge.config_lock = threading.RLock()
        self.bridge.config = {"team": {"name": "team"}}
        self.bridge.home = Path(self.tmp.name)
        self.bridge.user_id = "@alice:test"
        self.bridge.journal = Journal(Path(self.tmp.name)/"journal.json")
        self.bridge.journal.data["cursor"] = "keep-all-backlog"
        self.bridge.matrix = Mock()
        self.bridge.matrix.request.return_value = {"joined_rooms": ["!task:test"]}
        self.bridge.run_turn = Mock()
        self.task = {"task_id": "t1", "status": "in_progress", "room_id": "!task:test", "execution": {
            "generation": 2, "process_id": "process", "runtime": "codex", "state": "active", "instance_id": "new-start", "checkpoint": {"version": 3, "completed_steps": ["one"], "remaining_steps": ["two", "three"]}}}
        self.recovery = Mock()
        self.recovery.process = "process"
        self.view = {"compatible": False, "runtime": "codex", "work": {"kind": "task", "team_id": "team", "task_id": "t1"}, "cache": None,
                     "instance_id": "new-start", "config_generation": "yaml1", "checkpoint_version": 3, "generation": 2}
        self.session_get = patch.object(WorkerSessions, "load", side_effect=self.session_view)
        self.session_get.start()
        self.addCleanup(self.session_get.stop)
        self.registration = patch("worker_matrix_state.WorkerMatrix.start")
        self.registration.start()
        self.addCleanup(self.registration.stop)
        self.recovery.resume_text.side_effect = Recovery.resume_text
        self.recovery.digest.side_effect = Recovery.digest
        self.recovery.discover.return_value = {"tasks": [{"task": self.task, "team_id": "team", "etag": "e"}], "instance_id": "new-start"}
        self.recovery.claim.return_value = {"task": self.task, "spec": "Do one, two, three", "saved_result": "Saved answer"}
        self.recovery.current.return_value = self.task
        self.factory = patch("task_recovery.Recovery", return_value=self.recovery)
        self.factory.start().digest.side_effect = Recovery.digest
        self.addCleanup(self.factory.stop)
        self.enable = patch("task_recovery.enabled", return_value=True)
        self.enable.start()
        self.addCleanup(self.enable.stop)

    def test_startup_recovers_task_without_new_matrix_input(self):
        self.bridge.journal.ingest([{"event_id": "$unrelated", "body": "keep me"},
            {"event_id": "$assignment", "room_id": "!task:test", "coordination_session": "coordination-task:t1:d1"},
            {"event_id": "$other-team", "room_id": "!other:test", "coordination_session": "coordination-task:t1:d2"}], "keep-all-backlog")
        self.bridge.recover_tasks()
        events = self.bridge.journal.data["events"]
        recovered = events["recovery:team/t1:2"]["event"]
        self.assertIn('"completed_steps": ["one"]', recovered["body"])
        self.assertEqual(recovered["recovery"]["task_id"], "t1")
        self.assertIsNone(recovered["recovery"]["thread_id"])
        self.assertEqual(events["$unrelated"]["status"], "queued")
        self.assertEqual(events["$assignment"]["status"], "superseded")
        self.assertEqual(events["$other-team"]["status"], "queued")
        self.assertEqual(recovered["session_source_event_ids"], ["$assignment"])
        self.assertEqual(self.bridge.journal.data["cursor"], "keep-all-backlog")
        self.bridge.matrix.send_text.assert_not_called()

    def test_self_discovery_does_not_depend_on_local_team_cache(self):
        self.bridge.config = {"member": {"role": "standalone"}}
        self.bridge.recover_tasks()
        self.recovery.discover.assert_called_once()
        self.assertIn("recovery:team/t1:2", self.bridge.journal.data["events"])

    def test_recovery_sources_survive_another_generation_without_synthetic_receipts(self):
        self.bridge.journal.ingest([{"event_id": "recovery:team/t1:1", "room_id": "!task:test",
            "session_source_event_ids": ["$assignment", "recovery:team/t1:0"],
            "recovery": {"task_id": "t1", "team_id": "team"}}], "keep-all-backlog")
        self.bridge.recover_tasks()
        recovered = self.bridge.journal.data["events"]["recovery:team/t1:2"]["event"]
        self.assertEqual(recovered["session_source_event_ids"], ["$assignment"])

    def session_view(self, work):
        cp = self.task["execution"]["checkpoint"]
        return {**self.view, "checkpoint_digest": Recovery.digest(cp),
                "checkpoint_version": cp["version"], "generation": self.task["execution"]["generation"]}

    def test_new_assignment_continues_room_but_recovery_uses_its_checkpoint(self):
        self.bridge.managed = ManagedMatrix.__new__(ManagedMatrix)
        self.bridge.managed.bridge = self.bridge
        self.bridge.persist_codex = Mock()
        thread = "445a4b30-92ca-4fd8-91e4-000000000007"
        rollout = self.bridge.home / "sessions" / ("rollout-test-" + thread + ".jsonl")
        rollout.parent.mkdir()
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
        def execute(event, record):
            record.update(thread_id=thread, task_result_delivered="$done")
            return "ok"
        self.bridge.run_turn.side_effect = execute
        for task_id, checkpoint, expected in [("first", None, None), ("next", None, thread),
                                               ("retry", {"version": 1}, "recovery-thread")]:
            key = "recovery:team/" + task_id
            self.task.update(task_id=task_id)
            self.task["execution"]["checkpoint"] = checkpoint
            event = {"event_id": key, "room_id": "!task:test", "coordination_session": key, "recovery": {
                "task_id": task_id, "team_id": "team", "spec": "task",
                **{k: self.task["execution"][k] for k in ("instance_id", "generation", "process_id")}}}
            record = {"event": event, "status": "queued"}
            self.bridge.journal.data["events"][key] = record
            with patch("agentteams_codex.bridge.task_thread", return_value=("recovery-thread" if checkpoint else None, self.view)):
                self.bridge.process_recovered_task(key, record)
            self.assertEqual(event["recovery"]["thread_id"], expected)
            self.assertEqual(record["status"], "completed")

    def test_only_shared_descriptor_and_matching_native_bytes_can_resume(self):
        thread = "445a4b30-92ca-4fd8-91e4-000000000001"
        data = (json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n").encode()
        path = self.bridge.home / "sessions" / ("rollout-test-" + thread + ".jsonl")
        path.parent.mkdir()
        path.write_bytes(data)
        self.view.update(compatible=True, cache={"runtime": "codex", "native_ref": thread, "expires_at": 10**12,
            "native_digest": hashlib.sha256(data).hexdigest(), "config_generation": "yaml1",
            "checkpoint_version": 3, "checkpoint_digest": Recovery.digest(self.task["execution"]["checkpoint"])})
        self.bridge.journal.data["task_sessions"] = {"team/t1": {"thread_id": "obsolete"}}
        work = self.view["work"]
        from agentteams_codex.bridge import task_thread
        def select():
            return task_thread(self.bridge.home, self.recovery, self.task, work)[0]
        self.assertEqual(select(), thread)
        path.write_bytes(data + b'{}\n')
        self.assertIsNone(select())
        path.unlink()
        self.assertIsNone(select())
        path.write_bytes(data)
        self.task["execution"]["checkpoint"]["version"] += 1
        self.assertIsNone(select())

    def test_uncertain_operation_cannot_start_inference_from_journal(self):
        self.task["execution"]["state"] = "needs_verification"
        self.bridge.recover_tasks()
        self.assertFalse(self.bridge.journal.data["events"])
        self.bridge.run_turn.assert_not_called()

    def test_unknown_waits_for_late_receipt_before_reporting_once(self):
        execution = self.task["execution"]
        execution.update(state="needs_verification", verification={"attempts": 1})
        execution["checkpoint"]["operation"] = {"state": "unknown", "id": "op"}
        with patch.object(self.bridge, "report_unverified_task", return_value=True) as report, \
                patch("agentteams_codex.bridge.time.monotonic", return_value=100) as clock:
            self.bridge.recover_tasks()
            report.assert_not_called()
            execution["verification"]["attempts"] = 3
            clock.return_value += 185
            self.bridge.recover_tasks()
            report.assert_called_once()
        self.bridge.run_turn.assert_not_called()

    def test_failed_blocker_backs_off_only_for_the_same_unverified_operation(self):
        execution = self.task["execution"]
        execution["state"] = "needs_verification"
        execution["checkpoint"]["operation"] = {"state": "started", "id": "previous"}
        with patch.object(self.bridge, "report_unverified_task", return_value=False) as report, \
                patch("agentteams_codex.bridge.time.monotonic", return_value=100) as clock:
            self.bridge.recover_tasks()
            self.bridge.recover_tasks()
            self.recovery.claim.assert_called_once()
            clock.return_value += 61
            self.bridge.recover_tasks()
            execution["checkpoint"]["operation"]["id"] = "new"
            self.bridge.recover_tasks()
            execution["generation"] += 1
            self.bridge.recover_tasks()
            self.assertEqual(report.call_count, 4)
        self.bridge.run_turn.assert_not_called()

    def test_unverified_managed_task_submits_blocker_to_leader_without_replaying_tool(self):
        self.task["task_plan_id"] = "plan"
        execution = self.task["execution"]
        execution["state"] = "needs_verification"
        operation = {"state": "started", "id": "operation", "evidence": json.dumps([
            {"id": "call", "name": "mcp__example__lookup", "arguments_sha256": "a" * 64},
        ])}
        execution["checkpoint"]["operation"] = operation.copy()
        self.bridge.plugin = source / "plugins/teamharness"
        receipt = {"task": {"id": "t1", "status": "submitted", "resultStatus": "BLOCKED",
                            "submissionId": "submission"},
                   "notification": {"status": "queued", "recipient": "leader", "eventId": "notify"}}
        cli = Mock()
        cli.run.side_effect = [{"ok": False, "error": "unavailable"}, receipt]
        from agentteams_codex.bridge import common
        import worker_activity
        with tempfile.TemporaryDirectory() as directory, patch.object(worker_activity, "ROOT", Path(directory)), \
                patch.dict(os.environ, AGENTTEAMS_PROCESS_ID="test", AGENTTEAMS_LOG_RUNTIME="codex"), \
                patch("agentteams_codex.bridge.common",
                      side_effect=lambda plugin, name: cli if name == "task_cli" else common(plugin, name)):
            worker_activity.record("task:t1", True)
            worker_activity.record("task:parallel", True)
            self.assertFalse(self.bridge.report_unverified_task(self.task, "team"))
            self.assertEqual(worker_activity.snapshot()["runningTaskCount"], 2)
            self.bridge.recover_tasks()
            self.task["status"] = "submitted"
            self.bridge.recover_tasks()
            self.assertEqual(worker_activity.snapshot()["runningTaskCount"], 1)
            worker_activity.record("task:parallel", False)
            self.assertEqual(worker_activity.snapshot()["agentStatus"], "idle")

        self.assertEqual(cli.run.call_count, 2)
        report = cli.run.call_args.args[0]
        self.assertEqual((report["action"], report["status"], report["taskId"], report["team"]),
                         ("submit", "BLOCKED", "t1", "team"))
        self.assertIn("mcp__example__lookup", report["summary"])
        self.assertIn("Do not repeat", report["summary"])
        self.assertNotIn("a" * 64, report["summary"])
        self.assertEqual(execution["checkpoint"]["operation"], operation)
        self.assertFalse(self.bridge.journal.data["events"])
        self.bridge.run_turn.assert_not_called()
        self.recovery.finish_tools.assert_not_called()

    def test_saved_result_only_resends_stable_transaction(self):
        self.task["status"] = "submitted"
        cp = self.task["execution"]["checkpoint"]
        cp.update(delivery="pending", reply_txn="stable-reply")
        self.bridge.matrix.request.side_effect = [
            {"device_id": "B", "user_id": "@alice:test"},
            {"chunk": [{"type": "m.room.message", "room_id": "!task:test", "event_id": "$sent", "sender": "@alice:test",
                        "content": {"msgtype": "m.text", "body": "Saved answer", "org.agentteams.reply_txn": "stable-reply"}}]}]
        cp.update(result={"size": 12, "sha256": hashlib.sha256(b"Saved answer").hexdigest()},
                  reply_attempt={"state": "sending", "user_id": "@alice:test", "device_id": "A"})
        self.bridge.recover_tasks()
        self.bridge.matrix.send_content.assert_not_called()
        self.bridge.matrix.send_text.assert_not_called()
        self.recovery.delivered.assert_called_once_with("t1", "team", "$sent")
        self.bridge.run_turn.assert_not_called()
        self.assertFalse(self.bridge.journal.data["events"])

    def test_delivered_progress_is_not_authoritative_task_completion(self):
        self.task["execution"]["checkpoint"].update(delivery="delivered", reply_txn="step-one-reply")
        self.bridge.recover_tasks()
        record = self.bridge.journal.data["events"]["recovery:team/t1:2"]
        self.assertIn('"remaining_steps": ["two", "three"]', record["event"]["body"])

    def test_pending_progress_is_delivered_before_resuming_active_task(self):
        self.task["execution"]["checkpoint"].update(delivery="pending", reply_txn="step-one-reply")
        self.bridge.deliver_task = Mock(return_value="$old")
        self.recovery.current.return_value = self.task
        self.bridge.recover_tasks()
        self.recovery.delivered.assert_called_once()
        self.assertIn("recovery:team/t1:2", self.bridge.journal.data["events"])

    def test_next_generation_runs_after_progress_but_its_delivered_turn_is_not_repeated(self):
        cp = self.task["execution"]["checkpoint"]
        cp.update(delivery="delivered", reply_txn="step-one-reply")
        self.recovery.process = "process"
        self.bridge.persist_codex = Mock()
        self.bridge.deliver_task = Mock(return_value="$new")
        self.bridge.run_turn.return_value = "Step two done"
        saved = {**cp, "version": 4, "delivery": "pending", "reply_txn": "step-two-reply"}
        self.recovery.prepare_reply.return_value = ({"execution": {"checkpoint": saved}}, "Step two done")
        delivered = {**saved, "version": 5, "delivery": "delivered"}
        self.recovery.delivered.return_value = {"execution": {"checkpoint": delivered}}
        record = {"event": {"room_id": "!task:test", "recovery": {"task_id": "t1", "team_id": "team", "spec": "Three steps", "process_id": "process", "instance_id": "new-start", "generation": 2}},
                  "status": "queued", "thread_id": "native"}
        self.bridge.process_recovered_task("recovery:team/t1:2", record)
        self.bridge.run_turn.assert_called_once()
        self.assertEqual(record["reply_txn"], "step-two-reply")
        self.task["execution"]["checkpoint"] = delivered
        record["status"] = "running"  # Crash after delivery, before local completion persisted.
        self.bridge.process_recovered_task("recovery:team/t1:2", record)
        self.bridge.run_turn.assert_called_once()
        self.assertEqual(record["status"], "completed")

    def test_reassignment_prevents_model_execution(self):
        self.recovery.current.return_value = None
        record = {"event": {"recovery": {"task_id": "t1", "team_id": "team"}}, "status": "queued"}
        self.bridge.process_recovered_task("recovery:t1", record)
        self.assertEqual(record["status"], "superseded")
        self.bridge.run_turn.assert_not_called()

    def test_interrupted_running_turn_returns_to_authoritative_recovery(self):
        identity = {'task_id': 't1', 'team_id': 'team', 'spec': 'Three steps',
                    **{k: self.task['execution'][k] for k in ('instance_id', 'generation', 'process_id')}}
        record = {'event': {'room_id': '!task:test', 'recovery': identity}, 'status': 'queued'}
        def interrupted(*args):
            record['status'] = 'running'
            raise RuntimeError('native admission unavailable during Core restart')
        self.bridge.run_turn.side_effect = interrupted
        with patch('agentteams_codex.bridge.task_thread', return_value=('existing-thread', self.view)):
            with self.assertRaisesRegex(RuntimeError, 'Core restart'):
                self.bridge.process_recovered_task('recovery:team/t1:2', record)
        self.recovery.release_failed_turn.return_value = True
        self.bridge.process_recovered_task('recovery:team/t1:2', record)
        self.recovery.release_failed_turn.assert_called_once_with(identity)
        self.bridge.run_turn.assert_called_once()  # A new claim must precede another native run.
        self.recovery.prepare_reply.assert_not_called()

    def test_released_claim_is_retired_without_inference(self):
        self.task["execution"]["state"] = "released"
        identity = {"task_id":"t1", "team_id":"team",
                    **{k:self.task["execution"][k] for k in ("instance_id","generation","process_id")}}
        record = {"event":{"room_id":"!task:test","recovery":identity},"status":"running"}
        self.bridge.process_recovered_task("recovery:team/t1:2",record)
        self.assertEqual(record["status"],"superseded")
        self.bridge.run_turn.assert_not_called()

    def test_quota_defers_only_the_failed_claim(self):
        from agentteams_codex.bridge import CodexError
        identity = {"task_id":"t1","team_id":"team","spec":"test",
                    **{k:self.task["execution"][k] for k in ("instance_id","generation","process_id")}}
        record = {"event":{"room_id":"!task:test","recovery":identity},"status":"queued"}
        def failed(*args):
            record["status"]="running"
            raise CodexError("stream disconnected: You have no credits remaining.")
        self.bridge.run_turn.side_effect=failed
        with patch("agentteams_codex.bridge.task_thread",return_value=("existing-thread",self.view)), patch("time.time",return_value=100):
            with self.assertRaises(CodexError):
                self.bridge.process_recovered_task("recovery:team/t1:2",record)
        self.assertEqual(record["claim_after"],400)

    def test_unverified_interrupted_turn_stays_fenced_without_replay(self):
        identity = {'task_id': 't1', 'team_id': 'team',
                    **{k: self.task['execution'][k] for k in ('instance_id', 'generation', 'process_id')}}
        record = {'event': {'room_id': '!task:test', 'recovery': identity}, 'status': 'running'}
        self.recovery.release_failed_turn.return_value = False
        self.bridge.process_recovered_task('recovery:team/t1:2', record)
        self.recovery.release_failed_turn.assert_called_once_with(identity)
        self.bridge.run_turn.assert_not_called()
        self.assertEqual(record['status'], 'running')


if __name__ == "__main__":
    unittest.main()
