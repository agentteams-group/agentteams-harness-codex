"""Exercise native-owned policy boundaries rather than Task business rules."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from agentteams_codex import admission, tool_hook
from task_recovery import RecoveryConflict


def frame():
    return {'context': {'sourceEvent': '$origin', 'role': 'worker'},
            'registrations': {'mcp__teamharness__task': admission.REGISTRATION},
            'recovery': {'kind': 'task', 'identity': {'task_id': 'actual'}}}


def hook(event='PreToolUse', name='mcp__teamharness__task'):
    return {'hook_event_name': event, 'tool_name': name,
            'tool_use_id': 'call-native', 'tool_input': {'registration': admission.REGISTRATION},
            'tool_response': {'error': 'ordinary returned error'}}


class AdmissionTests(unittest.TestCase):
    def test_yielded_cell_waits_for_own_receipt_without_replaying(self):
        state = frame()
        identity = state['recovery']['identity']
        state['native_tool'] = dict(identity=identity, operation='mine')
        started = {'task': {'execution': {'checkpoint': {
            'operation': {'id': 'mine', 'state': 'started'}}}}}
        with patch('task_recovery_rpc.execute', side_effect=[
                RecoveryConflict('pending'), started, {'receipts': ['verified']}]) as rpc, \
                patch('time.sleep') as sleep:
            self.assertEqual(admission.admit_model(state), {'receipts': ['verified']})
            self.assertEqual([c.args[0]['action'] for c in rpc.call_args_list],
                             ['admit_tools', 'current', 'admit_tools'])
            sleep.assert_called_once()

    def test_foreign_or_stuck_operation_stays_blocked(self):
        state = frame()
        state['native_tool'] = dict(identity=state['recovery']['identity'], operation='mine')
        for owner in ('foreign', 'mine'):
            def execute(request):
                if request['action'] == 'admit_tools':
                    raise RecoveryConflict('pending')
                self.assertEqual(request['action'], 'current')
                return {'task': {'execution': {'checkpoint': {
                    'operation': {'id': owner, 'state': 'started'}}}}}
            elapsed = []
            with patch('task_recovery_rpc.execute', side_effect=execute), \
                    patch('time.monotonic', side_effect=lambda: sum(elapsed)), \
                    patch('time.sleep', side_effect=elapsed.append):
                with self.assertRaises(RecoveryConflict):
                    admission.admit_model(state)
                self.assertEqual(sum(elapsed), 20 if owner == 'mine' else 0)

    def test_stuck_tool_wait_is_bounded_and_never_replaces_pending_work(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'scope.json'
            state = frame()
            identity = state['recovery']['identity']
            state['native_tool'] = dict(identity=identity, operation='pending')
            admission.write(path, state)
            current = {'task': {'execution': {'checkpoint': {'operation': dict(id='pending', state='started')}}}}
            elapsed = []
            with patch.object(tool_hook, 'time') as clock, patch('task_recovery_rpc.execute', return_value=current) as rpc:
                clock.monotonic.side_effect = lambda: sum(elapsed)
                clock.sleep.side_effect = elapsed.append
                with self.assertRaises(RecoveryConflict):
                    tool_hook.begin_scoped_tool(path, {'identity': identity}, {}, False)
            self.assertEqual(sum(elapsed), 60)
            self.assertLess(rpc.call_count, 25)
            self.assertTrue(all(c.args[0]['action'] == 'current' for c in rpc.call_args_list))
            self.assertEqual(json.loads(path.read_text()), state)

    def test_recovered_shell_replay_stops_before_begin_but_new_work_is_admitted(self):
        from task_recovery import Recovery
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'scope.json'
            state = frame()
            identity = state['recovery']['identity']
            args = {'command': 'echo done'}
            state['recovery']['completed_shell'] = [Recovery.digest(args)]
            admission.write(path, state)
            call = {'name': 'Bash', 'id': 'new-id', 'arguments': args}
            with patch.object(admission, 'admit'), patch('task_recovery_rpc.execute', return_value='op') as rpc:
                with self.assertRaises(SystemExit) as stopped:
                    tool_hook.begin_scoped_tool(path, {'identity': identity}, call, False)
                self.assertEqual(stopped.exception.code, 2)
                rpc.assert_not_called()
                call['arguments'] = {'command': 'echo next'}
                tool_hook.begin_scoped_tool(path, {'identity': identity}, call, False)
                rpc.assert_called_once()

    def test_terminal_phase_without_business_text_remains_quiet_after_restore(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            context = frame()['context']
            scope = admission.Scope(root / '.codex', root / 'plugin', context)
            self.assertIsNone(scope.presentation())
            self.assertIsNone(scope.reply())
            with patch.dict(os.environ, {admission.ENV: str(scope.path)}):
                admission.phase_complete({'phaseComplete': True, 'receiptId': 'planned',
                    'fact': '[Task system receipt] execution plan saved'}, context)
            restored = admission.Scope(root / '.codex', root / 'plugin', context)
            self.assertEqual(restored.presentation(), '')
            self.assertEqual(restored.reply(), '[Task system receipt] execution plan saved')
            self.assertEqual(json.loads(restored.path.read_text())['complete']['fact'],
                             '[Task system receipt] execution plan saved')
            with patch.dict(os.environ, {admission.ENV: str(scope.path)}):
                admission.phase_complete({'phaseComplete': True, 'receiptId': 'submitted',
                    'fact': 'submission saved', 'displayText': '已生成 result.json，检查通过。'}, context)
            self.assertEqual(scope.presentation(), '已生成 result.json，检查通过。')
            self.assertEqual(scope.reply(), '已生成 result.json，检查通过。')

    def test_only_private_factory_registration_delegates(self):
        from task_operation import tool_policy
        calls = []
        def execute(request):
            calls.append(request)
            return tool_policy(request.get('registration'))
        with patch('task_recovery_rpc.execute', side_effect=execute), patch.object(admission, 'admit') as gate:
            tool_hook.scoped_tool(frame(), hook())
            assert gate.call_count == 1
            assert [r['action'] for r in calls] == ['tool_policy']
            tool_hook.scoped_tool(frame(), hook(name='mcp__custom__task'))
        assert calls[-1]['action'] == 'begin_tools'
        assert calls[-2]['registration'] is None  # model input cannot forge registration


    def test_unknown_admission_blocks_before_tool_start(self):
        from task_operation import tool_policy
        requests = []
        def execute(request):
            requests.append(request)
            return tool_policy(request.get('registration'))
        with patch('task_recovery_rpc.execute', side_effect=execute), patch.object(
                admission, 'admit', side_effect=RecoveryConflict('unknown')):
            with self.assertRaises(RecoveryConflict):
                tool_hook.scoped_tool(frame(), hook(name='Bash'))
        assert [r['action'] for r in requests] == ['tool_policy']


    def test_post_tool_finishes_exact_owned_started_even_returned_error(self):
        from task_operation import tool_policy
        requests = []
        def execute(request):
            requests.append(request)
            if request['action'] == 'tool_policy':
                return tool_policy(request.get('registration'))
            if request['action'] == 'current':
                return {'task': {'execution': {'checkpoint': {'operation': {
                    'id': 'operation-owned', 'state': 'started',
                    'evidence': json.dumps([{'id': 'call-native'}])}}}}}
        with patch('task_recovery_rpc.execute', side_effect=execute), patch.object(admission, 'admit') as gate:
            tool_hook.scoped_tool(frame(), hook('PostToolUse', 'Bash'))
        gate.assert_not_called()  # started fences inference, but the exact finish is permitted
        assert requests[-1]['action'] == 'finish_tools'
        assert requests[-1]['operation_id'] == 'operation-owned'
        assert requests[-1]['results'][0]['content'] == {'error': 'ordinary returned error'}


    def test_scoped_mcp_receipt_preserves_native_success_and_failure(self):
        from task_operation import tool_policy
        from itertools import product
        for (response, failed), kind in product([
            ({'isError': True, 'content': [{'type': 'text', 'text': 'Concrete MCP failure'}]}, True),
            ({'isError': False, 'structuredContent': {'ok': True, 'idempotent_hit': True}}, False),
            ({'content': [], 'structuredContent': {'error': 'ordinary user field'}}, False),
        ], ['task', 'message']):
            with self.subTest(response=response, kind=kind):
                requests = []
                def execute(request):
                    requests.append(request)
                    if request['action'] == 'tool_policy':
                        return tool_policy(request.get('registration'))
                    if request['action'] in {'current', 'matrix.message.owned'}:
                        saved = {'execution': {'checkpoint': {'operation': {
                            'id': 'operation-owned', 'state': 'started',
                            'evidence': json.dumps([{'id': 'call-native'}])}}}}
                        return {'task': saved} if kind == 'task' else saved
                event = dict(hook('PostToolUse', 'mcp__fixture__write'), tool_response=response)
                with patch('task_recovery_rpc.execute', side_effect=execute):
                    context = frame()
                    context['recovery']['kind'] = kind
                    tool_hook.scoped_tool(context, event)
                result = requests[-1]['results'][0]
                self.assertEqual(result.get('status') == 'error', failed)
                self.assertEqual(result['content'], response)
                self.assertNotIn('effect', result)

    def test_wrong_tool_id_cannot_finish_started_operation(self):
        from task_operation import tool_policy
        def execute(request):
            if request['action'] == 'tool_policy':
                return tool_policy(request.get('registration'))
            return {'task': {'execution': {'checkpoint': {'operation': {
                'state': 'started', 'evidence': '[{"id":"other-call"}]'}}}}}
        with patch('task_recovery_rpc.execute', side_effect=execute):
            with self.assertRaises(RecoveryConflict):
                tool_hook.scoped_tool(frame(), hook('PostToolUse', 'Bash'))


    def test_private_callback_blocked_outcome_survives_scope_restore(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            scope = admission.Scope(root / '.codex', root / 'plugin', frame()['context'])
            with patch.dict(os.environ, {admission.ENV: str(scope.path)}):
                admission.mark_blocked(True)
                restored = admission.Scope(root / '.codex', root / 'plugin', frame()['context'])
                with self.assertRaisesRegex(RuntimeError, 'admission blocked'):
                    restored.require_admitted()
                admission.mark_blocked(False)
                restored.require_admitted()


    def test_manager_generic_tools_use_canonical_admission_without_a_worker_execution(self):
        from task_operation import tool_policy
        manager = {**frame(), 'context': {'sourceEvent': '$manager-dm', 'role': 'manager'}, 'recovery': None}
        with patch('task_recovery_rpc.execute', side_effect=lambda request: tool_policy(request.get('registration'))), \
                patch.object(admission, 'admit') as gate:
            tool_hook.scoped_tool(manager, hook(name='Bash'))
            gate.assert_called_once_with(manager)
            tool_hook.scoped_tool(manager, hook('PostToolUse', 'Bash'))
            tool_hook.scoped_tool(manager, hook())

    def test_worker_cannot_omit_its_durable_execution(self):
        from task_operation import tool_policy
        with patch('task_recovery_rpc.execute', side_effect=lambda request: tool_policy(request.get('registration'))), \
                patch.object(admission, 'admit'):
            with self.assertRaisesRegex(RecoveryConflict, 'durable execution admission'):
                tool_hook.scoped_tool({**frame(), 'recovery': None}, hook(name='Bash'))

    def test_nested_patch_is_bound_to_one_pending_shell_and_one_return(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'scope.json'
            state = frame()
            admission.write(path, state)
            identity = state['recovery']['identity']
            body = '*** Begin Patch\n*** Add File: demo\n+ok\n*** End Patch'
            args = {'command': "cd /work && apply_patch <<'PATCH'\n" + body + "\nPATCH"}
            parent = dict(id='parent', name='Bash', arguments=args)
            child = dict(tool_use_id='nested', parent_tool_use_id='parent', turn_id='t',
                         tool_name='apply_patch', tool_input={'command': body},
                         tool_target_is_remote=False, hook_event_name='PreToolUse')
            request = dict(identity=identity, action='begin_tools')
            evidence = dict(id='parent', name='Bash', arguments_sha256=tool_hook.Recovery.digest(args))
            operation = dict(state='started', id='op', evidence=json.dumps([evidence]))
            finishes = []
            def rpc(payload):
                if payload['action'] == 'begin_tools':
                    return 'op'
                if payload['action'] == 'current':
                    return {'task': {'execution': {'checkpoint': {'operation': operation}}}}
                self.assertEqual(payload['action'], 'finish_tools')
                finishes.append(payload)
                operation['state'] = 'verified'

            with patch.object(admission, 'admit'), patch('task_recovery_rpc.execute', side_effect=rpc):
                tool_hook.begin_scoped_tool(path, request, parent, False, 't')
                post = dict(child, hook_event_name='PostToolUse', tool_response='Exit code: 0\nOK')
                for invalid in [post, dict(child, turn_id='other'), dict(child, parent_tool_use_id='other'),
                                dict(child, tool_input={'command': body+'!'}), dict(child, tool_target_is_remote=True)]:
                    with self.assertRaises(RecoveryConflict):
                        tool_hook.nested_patch(path, request, invalid)
                tool_hook.nested_patch(path, request, child)
                for invalid in [child, dict(post, tool_use_id='other'), dict(post, tool_response='')]:
                    with self.assertRaises(RecoveryConflict):
                        tool_hook.nested_patch(path, request, invalid)
                self.assertEqual(finishes, [])
                tool_hook.nested_patch(path, request, post)
                self.assertEqual(finishes[0]['results'], [{'id': 'parent', 'content': post['tool_response']}])
                with self.assertRaises(RecoveryConflict):
                    tool_hook.nested_patch(path, request, post)
                self.assertEqual(len(finishes), 1)


def test_native_patch_event_owned_completion():
    from types import SimpleNamespace
    from task_recovery import Recovery

    for kind in ('task', 'message'):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "scope.json"
            context = frame()
            context["recovery"]["kind"] = kind
            admission.write(path, context)
            scope = SimpleNamespace(path=path, frame=context)
            call = dict(id="call-native", name="apply_patch", arguments={"command": "patch"})
            op = dict(id="op", state="started", evidence=json.dumps([
                dict(id=call["id"], name=call["name"], arguments_sha256=Recovery.digest(call["arguments"]))]))
            row = dict(execution=dict(checkpoint=dict(operation=op)))
            receipts = []
            def execute(r):
                if r["action"] == "tool_policy":
                    return {"mode":"journal"}
                if r["action"].endswith("begin_tools"):
                    return "op"
                if r["action"].endswith("finish_tools"):
                    receipts.append(r)
                    return
                return {"task": row} if kind == "task" else row
            event = dict(id=call["id"], type="fileChange", status="completed")
            with patch("task_recovery_rpc.execute",side_effect=execute), patch.object(admission,"admit"):
                tool_hook.begin_scoped_tool(path, dict(identity=context["recovery"]["identity"], action="begin_tools"), call, False, "turn")
                for change in (dict(id="other"),dict(status="failed"),dict(type="commandExecution")):
                    tool_hook.confirm_patch_event(scope,"turn",{**event,**change})
                tool_hook.confirm_patch_event(scope,"other",event)
                for k,v in (("state","unknown"),("id","other"),("state","verified"),
                            ("evidence",op["evidence"].replace("arguments_sha256","missing"))):
                    with patch.dict(op,{k:v}):
                        tool_hook.confirm_patch_event(scope,"turn",event)
                assert not receipts
                tool_hook.confirm_patch_event(scope,"turn",event)
                tool_hook.confirm_patch_event(scope,"turn",event)
                tool_hook.scoped_tool(context,hook("PostToolUse","apply_patch"),path)
                assert len(receipts)==1
                assert receipts[0]["action"]==("finish_tools" if kind=="task" else "matrix.message.finish_tools")
                assert receipts[0]["operation_id"]=="op"
