"""Native process/transport bindings; shared Task policy is exercised separately."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess
import sys
import pytest

from agentteams_codex import task_protocol
from agentteams_codex.config import prepare


def test_mcp_context_is_inherited_by_the_dedicated_child_without_global_env(tmp_path):
    plugin = tmp_path / 'plugin'
    plugin.mkdir()
    (plugin / 'plugin.yaml').write_text('skills: {}\n')
    config = {'member': {'runtime': 'codex', 'role': 'worker'},
              'desired': {'model': {'model': 'test', 'gatewayUrl': 'http://gateway'}}}
    with patch.dict(os.environ, {}, clear=True):
        prepare(config, tmp_path / '.codex', tmp_path / 'work', plugin)
        assert task_protocol.CONTEXT_ENV not in os.environ
    import tomllib
    server = tomllib.loads((tmp_path / '.codex/config.toml').read_text())['mcp_servers']['teamharness']
    assert task_protocol.CONTEXT_ENV in server['env_vars']
    assert server['args'] == ['-m', 'agentteams_codex.task_protocol']
    assert server['default_tools_approval_mode'] == 'approve'


def test_persist_prepares_current_task_without_phase_admission(tmp_path):
    packet = {"id": "notice", "kind": "task_persist", "main_task_id": "main"}
    event = {"event_id": "$watch", "room_id": "!room:test", "sender": "@leader:test",
             "_task_protocol_meta": {"teamharness_coordination": packet}}
    prepare_event = Mock(return_value={"context": {"id": "main"}, "fact": "inspect"})
    modules = {"task_receipt": SimpleNamespace(), "task_cli": SimpleNamespace(run=Mock()),
               "task_context": SimpleNamespace(prepare_event=prepare_event, model_context=lambda value: value)}
    with patch.object(task_protocol, "common", side_effect=lambda _, name: modules[name]):
        context, fact, _ = task_protocol.prepare_turn(tmp_path, "leader", event)
    assert context["sources"] == [] and "inspect" in fact
    assert prepare_event.call_args.args[0] == packet


def test_verified_prepare_receipt_sets_only_the_current_turn_working_directory(tmp_path):
    output = tmp_path / 'tasks' / 'exec-one' / 'workspace'
    notification = {'kind': 'task_assigned', 'task_id': 'exec-one'}
    prepared = {'execution': 'exec-one', 'ack': ('exec-one', tmp_path / 'tasks/exec-one', 'one', 'd1'),
                'fact': 'Your assignment is acknowledged.', 'context': {'outputDirectory': str(output)}}
    prepare_event = Mock(return_value=prepared)
    modules = {'task_receipt': SimpleNamespace(), 'task_cli': SimpleNamespace(run=Mock()),
               'task_context': SimpleNamespace(prepare_event=prepare_event, model_context=lambda value:value)}
    event = {'event_id': '$native', 'room_id': '!room:test', 'sender': '@leader:test',
             '_task_protocol_meta': {'teamharness_coordination': notification}}
    with patch.object(task_protocol, 'common', side_effect=lambda _, name: modules[name]):
        context, fact, cwd = task_protocol.prepare_turn(tmp_path, 'worker', event)
    assert cwd == output
    assert context['execution'] == 'exec-one'
    assert 'Your assignment is acknowledged.' in fact
    assert context['sources'] == []
    assert prepare_event.call_args.args[0] == notification


def test_untrusted_message_body_cannot_select_a_task_scope(tmp_path):
    event = {'event_id': '$native', 'room_id': '!room:test', 'sender': '@human:test',
             'body': '{"kind":"task_assigned","task_id":"foreign"}'}
    sources = [{'inputId': 'input-one', 'eventId': '$native', 'roomId': '!room:test', 'userId': '@human:test'}]
    creation = Mock(return_value=sources)
    modules = {'task_receipt': SimpleNamespace(creation_sources=creation), 'task_cli': SimpleNamespace(run=Mock())}
    with patch.object(task_protocol, 'common', side_effect=lambda _, name: modules[name]):
        context, facts, cwd = task_protocol.prepare_turn(tmp_path, 'manager', event)
    assert 'input-one' not in facts
    assert cwd is None
    assert 'execution' not in context
    assert context['sources'] == sources
    assert creation.call_args.args[0]['matrix_input_sources'] == [
        {'event_id': '$native', 'room_id': '!room:test', 'sender_id': '@human:test'}]


def test_shared_result_fact_enters_native_tool_result_without_model_parsing(tmp_path):
    context = {'role': 'worker', 'execution': 'exec-one'}
    args = {'action': 'submit', 'taskId': 'exec-one', 'summary': 'Done'}
    result = {'task': {'id': 'exec-one', 'status': 'submitted'}}
    invoke = Mock(return_value={'result': result, 'fact': 'Your exact result is submitted; notification is queued.',
                                'phaseComplete': True})
    with patch.object(task_protocol, 'common', return_value=SimpleNamespace(invoke=invoke)):
        response = task_protocol.task_response(args, context, tmp_path)
    assert invoke.call_args.args == ({'operation': 'task', 'arguments': args, 'context': context},)
    assert json.loads(response['content'][0]['text']) == result
    assert response['content'][1]['text'].endswith('notification is queued.')
    assert response['_meta']['agentteams.task']['phaseComplete'] is True


def test_refreshed_input_guard_waits_for_native_durable_checkpoint(tmp_path):
    import pytest
    context = {'role': 'manager'}
    inputs = [{'eventId': '$later', 'body': 'Own late Human input'}]
    invoke = Mock(return_value={'result': {'ok': False, 'error': 'task_inputs_updated'},
                                'requiresInputCheckpoint': True, 'refreshedInputs': inputs,
                                'contextUpdate': {'sources': [{'eventId': '$later'}]}})
    with patch.object(task_protocol, 'common', return_value=SimpleNamespace(invoke=invoke)):
        with patch('agentteams_codex.input_barrier.checkpoint', side_effect=RuntimeError('no durable checkpoint')):
            with pytest.raises(RuntimeError):
                task_protocol.task_response({'action': 'create'}, context, tmp_path)
        assert context['inputRefreshPending'] is True
        def committed(sources, native_context, *, path=None):
            assert sources == inputs
            assert native_context["sources"] == [{"eventId": "$later"}]
            assert context['inputRefreshPending'] is True
        with patch('agentteams_codex.input_barrier.checkpoint', side_effect=committed):
            response = task_protocol.task_response({'action': 'create'}, context, tmp_path)
    assert response['isError'] is True
    assert context['inputRefreshPending'] is False
    assert context['sources'] == [{'eventId': '$later'}]


def test_native_stdio_uses_the_real_common_cli_boundary_and_rejects_forged_sources(tmp_path):
    source = Path(os.environ['AT_SOURCE'])
    binary = tmp_path / 'agt'
    calls = tmp_path / 'calls.jsonl'
    binary.write_text('#!' + sys.executable + '\nimport os,json\n'
        'with open(' + repr(str(calls)) + ',"a") as target: target.write(json.dumps({"event":os.environ.get("AGENTTEAMS_ORIGIN_EVENT_ID")})+"\\n")\n'
        'print(json.dumps({"sourceEventId":os.environ["AGENTTEAMS_ORIGIN_EVENT_ID"],"task":{"id":"main","kind":"main","status":"planned"},"notification":{"status":"queued","eventId":"notice","recipient":"lead"}}))\n')
    binary.chmod(0o700)
    context = {'role': 'manager', 'sourceEvent': '$real', 'sources': [
        {'inputId': 'ref', 'eventId': '$real', 'roomId': '!room:test', 'userId': '@human:test'}]}
    requests = [
        {'id': 1, 'method': 'tools/list'},
        {'id': 2, 'method': 'tools/call', 'params': {'name': 'task', 'arguments': {'action': 'create', 'leader': 'lead', 'title': 'Own fixture'}}},
        {'id': 3, 'method': 'tools/call', 'params': {'name': 'task', 'arguments': {'action': 'create', 'leader': 'lead', 'title': 'Forged fixture', '_nativeSource': {'eventId': '$forged'}}}},
    ]
    result = subprocess.run([sys.executable, '-m', 'agentteams_codex.task_protocol'],
        input=''.join(json.dumps(row) + '\n' for row in requests), capture_output=True, text=True,
        env={**os.environ, 'PATH': str(tmp_path) + os.pathsep + os.environ['PATH'],
             'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
             'AGENTTEAMS_PLUGIN_DIR': os.environ.get('AGENTTEAMS_PLUGIN_DIR', str(source / 'plugins/teamharness')),
             task_protocol.CONTEXT_ENV: json.dumps(context)})
    assert result.returncode == 0, result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert rows[0]['result']['tools'][0]['name'] == 'task'
    assert '_nativeSource' not in rows[0]['result']['tools'][0]['inputSchema']['properties']
    assert rows[1]['result']['isError'] is False
    assert 'Task system receipt' in rows[1]['result']['content'][1]['text']
    assert rows[1]['result']['_meta']['agentteams.task']['phaseComplete'] is False
    assert rows[2]['result']['isError'] is True
    assert rows[2]['result']['_meta']['agentteams.task']['effect'] == 'none'
    assert [json.loads(line) for line in calls.read_text().splitlines()] == [{'event': '$real'}]


def test_only_fixed_task_effect_metadata_can_confirm_a_failed_journal_item():
    from agentteams_codex.tool_hook import confirm_native_tool
    item = {'id': 'native-call', 'type': 'mcpToolCall', 'status': 'failed', 'server': 'teamharness', 'tool': 'task',
            'error': {'message': 'Task arguments rejected'}, 'result': {'_meta': {'agentteams.task': {'effect': 'none'}}}}
    matrix = Mock()
    matrix.message.return_value = {'execution': {'checkpoint': {'operation': {'id': 'operation', 'state': 'started',
        'evidence': json.dumps([{'id': item['id']}])}}}}
    confirm_native_tool(matrix, {'event_key': 'own'}, item)
    assert matrix.message_finish_tools.call_count == 1
    for replacement in [{'server': 'other'}, {'tool': 'taskflow'}, {'result': {'_meta': {'agentteams.task': {'effect': 'unknown'}}}}]:
        matrix.reset_mock()
        confirm_native_tool(matrix, {'event_key': 'own'}, {**item, **replacement})
        matrix.message_finish_tools.assert_not_called()


def test_native_trace_attributes_use_trusted_ids_and_authoritative_generation():
    from agentteams_codex.native_telemetry import trace_attributes
    config = {'member': {'runtimeName': 'worker-one'}, 'team': {'name': 'team'}}
    event = {'event_id': '$matrix', 'room_id': '!room:test',
             '_task_protocol_meta': {'teamharness_coordination': {'id': 'coord', 'kind': 'task_assigned'}}}
    scope = {'execution': 'task-one', 'context': {'generation': 7, 'task': {'mainTaskId': 'main-one'}},
             'sources': [{'eventId': '$original'}]}
    attrs = trace_attributes(config, event, scope)
    assert attrs['agentteams.execution.generation'] == '7'
    assert attrs['agentteams.main_task.id'] == 'main-one'
    assert attrs['gen_ai.agent.id'] == 'worker-one'
    assert attrs['agentteams.coordination.id'] == 'coord'
    assert attrs['agentteams.input.event_ids'] == '["$original"]'
    assert attrs['agentteams.event.id'] == '$matrix'
    assert 'agentteams.execution.generation' not in trace_attributes(config, event, {})


def test_native_phase_hook_blocks_shell_without_changing_execution_permissions():
    import pytest
    from agentteams_codex.tool_hook import check_phase_tool, PhaseToolDenied
    from agentteams_codex.task_protocol import phase_config_args
    for key in ('planning', 'review', 'completion', 'leaderCheck'):
        context = {key: ['main']}
        check_phase_tool(context, {'tool_name': 'mcp__teamharness__task'})
        assert "features.shell_tool=false" in phase_config_args(context)
        assert "features.unified_exec=false" in phase_config_args(context)
        with pytest.raises(PhaseToolDenied, match="files_read"):
            check_phase_tool(context, {'tool_name': 'Bash'})
    assert not phase_config_args({'execution': 'task'})
    assert not phase_config_args({})
    check_phase_tool({'execution': 'task'}, {'tool_name': 'Bash'})


def test_private_input_barrier_requires_exact_durable_sdk_ack_before_responding(tmp_path):
    import threading
    import time
    from agentteams_codex.input_barrier import InputBarrier, checkpoint, ENV
    for acknowledged in (True, False):
        client = Mock()
        client.request.return_value = {'persistedToActiveTurn': 'turn'} if acknowledged else {}
        persist = Mock()
        completed = []
        context = {'sourceEvent': '$original', 'sources': [{'eventId': '$original'}, {'eventId': '$source'}]}
        with InputBarrier() as barrier, patch.dict(os.environ, {ENV: barrier.path}), patch('agentteams_codex.native_input.saved_input', return_value='own-row-proof'):
            def sender():
                try:
                    checkpoint([{'eventId': '$source', 'body': 'Own fixture body'}], context)
                    completed.append('persisted')
                except RuntimeError:
                    completed.append('blocked')
            thread = threading.Thread(target=sender)
            thread.start()
            deadline = time.monotonic() + 5
            while thread.is_alive() and time.monotonic() < deadline:
                barrier.serve(client, 'thread', 'turn', persist, context=context, home=tmp_path)
                time.sleep(.01)
            thread.join(1)
        assert completed == ['persisted' if acknowledged else 'blocked']
        assert persist.call_count == int(acknowledged)
        args = client.request.call_args.args
        assert args[0] == 'thread/inject_items'
        assert args[1]['persistToActiveTurn'] == 'turn'
        assert args[1]['items'][0]['role'] == 'user'
        assert args[1]['spanAttributes']['agentteams.input.event_ids'] == '["$original","$source"]'


def test_task_execution_does_not_load_ordinary_matrix_outbox_instructions(tmp_path):
    plugin = tmp_path / 'plugin'
    plugin.mkdir()
    (plugin / 'plugin.yaml').write_text('skills: {}\n')
    config = {'member': {'runtime': 'codex', 'role': 'worker'},
              'desired': {'model': {'model': 'test', 'gatewayUrl': 'http://gateway'}}}
    _, instructions = prepare(config, tmp_path / '.codex', tmp_path / 'work', plugin,
                              task_scope={'execution': 'execution-task'})
    assert 'Put files you intend to return in outbox/' not in instructions


def test_native_mcp_and_parent_prepare_use_the_same_configured_task_storage(tmp_path):
    import tomllib
    plugin = tmp_path / 'plugin'
    plugin.mkdir()
    (plugin / 'plugin.yaml').write_text('skills: {}\n')
    config = {'member': {'runtime': 'codex', 'role': 'worker'},
              'desired': {'model': {'model': 'test', 'gatewayUrl': 'http://gateway'}}}
    shared = str(tmp_path / 'operator-configured-shared')
    with patch.dict(os.environ, {'TEAMHARNESS_SHARED_DIR': shared}):
        prepare(config, tmp_path / '.codex', tmp_path / 'work', plugin)
    native = tomllib.loads((tmp_path / '.codex/config.toml').read_text())
    assert native['mcp_servers']['teamharness']['env']['TEAMHARNESS_SHARED_DIR'] == shared


def test_coordination_admission_sends_the_raw_matrix_id_over_http(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    source = Path(os.environ['AT_SOURCE']).resolve()
    phase = task_protocol.common(os.environ.get('AGENTTEAMS_PLUGIN_DIR', str(source / 'plugins/teamharness')), 'phase_recovery')
    received = []
    class Admission(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append(body)
            valid = body['native_event_id'] == '$native-contract'
            self.send_response(200 if valid else 400)
            self.end_headers()
            self.wfile.write(json.dumps({'active': valid}).encode())
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Admission)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / 'token'; token.write_text('own-fixture-token')
    monkeypatch.setenv('AGENTTEAMS_CONTROLLER_URL', f'http://127.0.0.1:{server.server_port}')
    monkeypatch.setenv('AGENTTEAMS_AUTH_TOKEN_FILE', str(token))
    monkeypatch.setenv('AGENTTEAMS_PROCESS_ID', 'own-fixture-process')
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    modules = {'task_receipt': SimpleNamespace(), 'task_cli': SimpleNamespace(run=Mock()),
               'phase_recovery': phase, 'task_context': SimpleNamespace(prepare_event=Mock(return_value={
                   'execution': 'exec-one', 'context': {}}))}
    event = {'event_id': '$native-contract', 'room_id': '!own:test', 'sender': '@leader:test',
             '_task_protocol_meta': {'teamharness_coordination': {
                 'id': '1' * 32, 'kind': 'task_assigned', 'task_id': 'exec-one'}}}
    try:
        with patch.object(task_protocol, 'common', side_effect=lambda _, name: modules[name]):
            context, _, _ = task_protocol.prepare_turn(tmp_path, 'worker', event)
        assert context['execution'] == 'exec-one'
        assert received == [{'action': 'begin', 'native_event_id': '$native-contract',
                             'process_id': 'own-fixture-process'}]
    finally:
        server.shutdown(); server.server_close(); thread.join()


def test_finalized_task_result_returns_receipt_not_full_snapshot(tmp_path):
    result={'task':{'id':'exec-one','status':'completed','spec':'large original repeated',
                    'candidate':{'report':'large report','artifacts':[{'artifactId':'file-one'}]},'submissionId':'s1'},
            'notification':{'status':'queued','recipient':'tester','eventId':'event'}}
    outcome={'result':result,'fact':'[Task system receipt] Submission s1 saved; next worker queued.',
             'receiptId':'receipt-one','phaseComplete':True}
    with patch.object(task_protocol,'common',return_value=SimpleNamespace(invoke=Mock(return_value=outcome))):
        response=task_protocol.task_response({'action':'submit','taskId':'exec-one'}, {'role':'worker'},tmp_path)
    text=response['content'][0]['text']
    assert 'large original' not in text and 'large report' not in text
    assert json.loads(text)['task']=={'id':'exec-one','status':'completed','submissionId':'s1'}
    assert json.loads(text)['notification']==result['notification']
    assert response['content'][1]['text']==outcome['fact']
    assert response['_meta']['agentteams.task']['receiptId']=='receipt-one'


def test_native_presentation_is_saved_separately_from_canonical_receipt(tmp_path):
    from agentteams_codex.admission import Scope, phase_complete, ENV
    context={'role':'leader','sourceEvent':'$source'}
    scope=Scope(tmp_path,tmp_path,context)
    with patch.dict(os.environ,{ENV:str(scope.path)}):
        phase_complete({'phaseComplete':True,'receiptId':'r','fact':'[Task system receipt] saved',
                        'displayText':'已受理。','extraReceipts':[{'receiptId':'sent','fact':'Already notified downstream.'}]},context)
    saved=json.loads(scope.path.read_text())['complete']
    assert saved['fact']=='[Task system receipt] saved'
    assert saved['receiptId']=='r'
    assert scope.presentation()=='已受理。'
    restored=Scope(tmp_path,tmp_path,context)
    assert restored.presentation()=='已受理。'
    assert restored.frame['complete']['fact']==saved['fact']
    assert restored.frame['dispatch_receipts']==[{'receiptId':'sent','fact':'Already notified downstream.'}]


def test_planning_trace_uses_the_same_run_as_matrix_and_only_one_authoritative_task():
    from agentteams_codex.native_telemetry import trace_attributes
    from agentteams_codex.tool_progress import run_id
    config = {'member': {'runtimeName': 'leader'}}
    event = {'event_id': '$planning', 'room_id': '!task:test'}
    one = trace_attributes(config, event, {'planning': ['main-one']})
    assert one['agentteams.task.id'] == 'main-one'
    assert one['agentteams.run.id'] == run_id(event)
    multiple = trace_attributes(config, event, {'planning': ['main-one', 'main-two']})
    assert 'agentteams.task.id' not in multiple


@pytest.mark.parametrize('reason', ['settled', 'reused', 'replaced', 'failed'])
def test_terminal_phase_admission_has_a_distinct_no_model_disposition(tmp_path, reason):
    async def notify(*args):
        return {'active': False, reason: True}
    prepare = Mock()
    modules = {'task_receipt': SimpleNamespace(), 'task_cli': SimpleNamespace(run=Mock()),
               'phase_recovery': SimpleNamespace(notify=notify),
               'task_context': SimpleNamespace(prepare_event=prepare)}
    event = {'event_id': '$old-phase', 'room_id': '!old:test', 'sender': '@leader:test',
             '_task_protocol_meta': {'teamharness_coordination': {'id':'a'*32,'kind':'handoff'}}}
    with patch.object(task_protocol, 'common', side_effect=lambda _,name: modules[name]):
        with pytest.raises(task_protocol.InactiveTaskPhase):
            task_protocol.prepare_turn(tmp_path, 'team_leader', event)
    prepare.assert_not_called()


def test_unknown_inactive_phase_is_not_retired_as_terminal(tmp_path):
    async def notify(*args):
        return {'active': False}
    modules = {'task_receipt': SimpleNamespace(), 'task_cli': SimpleNamespace(run=Mock()),
               'phase_recovery': SimpleNamespace(notify=notify)}
    event = {'event_id': '$unknown', 'room_id': '!room:test', 'sender': '@leader:test',
             '_task_protocol_meta': {'teamharness_coordination': {'id':'a'*32,'kind':'handoff'}}}
    with patch.object(task_protocol, 'common', side_effect=lambda _,name: modules[name]):
        with pytest.raises(ValueError) as error:
            task_protocol.prepare_turn(tmp_path, 'team_leader', event)
    assert not isinstance(error.value, task_protocol.InactiveTaskPhase)


def test_native_stdio_reads_large_task_context_from_existing_private_scope(tmp_path):
    source = Path(os.environ['AT_SOURCE'])
    scope = tmp_path / 'native-scope.json'
    context = {'role': 'leader', 'planning': 'main', 'sourceEvent': '$source',
               'retained': '原始记录' * 20000}
    scope.write_text(json.dumps({'context': context}))
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
           'AGENTTEAMS_PLUGIN_DIR': os.environ.get('AGENTTEAMS_PLUGIN_DIR', str(source / 'plugins/teamharness')),
           'AGENTTEAMS_CODEX_NATIVE_SCOPE': str(scope)}
    env.pop(task_protocol.CONTEXT_ENV, None)
    result = subprocess.run([sys.executable, '-m', 'agentteams_codex.task_protocol'],
        input=json.dumps({'id': 1, 'method': 'tools/list'}) + '\n', capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    schema = json.loads(result.stdout)['result']['tools'][0]
    assert schema['name'] == 'task'
    assert 'overview' in schema['description']
    assert schema['inputSchema']['type'] == 'object'
    assert not {'oneOf', 'anyOf', 'allOf', 'enum', 'const', 'not'}.intersection(schema['inputSchema'])
    assert 'overview' in schema['inputSchema']['properties']
    assert json.loads(scope.read_text())['context'] == context


def test_planning_still_rejects_blank_overview_before_dispatch(tmp_path):
    with patch.object(task_protocol, 'common') as common:
        result = task_protocol.task_response({'action': 'plan', 'overview': '  '},
                                             {'planning': 'main'}, tmp_path)
    assert result['isError'] and 'overview' in result['content'][0]['text']
    common.assert_not_called()


def test_failed_leader_creation_cannot_fall_back_to_message_dispatch(tmp_path, monkeypatch, capsys):
    from agentteams_codex import admission
    scope = tmp_path / "scope.json"
    scope.write_text(json.dumps({"context": {"role": "leader", "sourceEvent": "$work", "sources": []}}))
    monkeypatch.setenv(admission.ENV, str(scope))
    monkeypatch.setenv("AGENTTEAMS_PLUGIN_DIR", str(tmp_path))
    monkeypatch.delenv(task_protocol.CONTEXT_ENV, raising=False)
    monkeypatch.setattr(admission, "admit", Mock())
    tools = Mock()
    tools.list_tools.return_value = [{"name": "message"}]
    tools.call_tool.return_value = {"ok": True}
    cli = Mock()
    cli.schema.return_value = {}
    cli.invoke.return_value = {"result": {"ok": False, "error": "invalid_task_handoff", "effect": "none"}}
    monkeypatch.setattr(task_protocol, "common", lambda *_: cli)
    calls = [("task", {"action": "create"}), ("message", {"message": "@worker implement it"}),
             ("task", {"action": "create", "leader": "lead"})]
    monkeypatch.setattr(sys, "stdin", iter(json.dumps({"id": i, "method": "tools/call", "params":
        {"name": name, "arguments": arguments}}) for i, (name, arguments) in enumerate(calls)))
    with patch.object(task_protocol.importlib, "import_module", return_value=tools):
        task_protocol.main()
    replies = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    tools.call_tool.assert_not_called()
    assert "Task" in replies[1]["error"]["message"]
    assert cli.invoke.call_count == 2


def test_current_turn_binding_uses_only_authoritative_live_sources():
    a = {'inputId': 'input-one', 'eventId': '$one', 'userId': '@me:test'}
    b = {'inputId': 'input-two', 'eventId': '$two', 'userId': '@me:test'}
    context = {'role': 'leader', 'sources': [a, b]}
    hint = task_protocol.creation_hint(context)
    assert 'input-one' in hint and '$one' in hint and 'input-two' in hint and '$two' in hint
    assert '@me:test' not in hint
    context['sources'] = [b]
    hint = task_protocol.creation_hint(context)
    assert 'Omit inputId and relatedInputIds' in hint and 'input-' not in hint
    assert not task_protocol.creation_hint({'role': 'manager', 'sources': []})
    assert not task_protocol.creation_hint({'role': 'worker', 'sources': [b]})


def test_current_inputs_are_bound_to_the_latest_preparation(tmp_path):
    import hashlib
    root = tmp_path / "tasks/exec-one"
    output = root / "workspace"
    output.mkdir(parents=True)
    original = root / "inputs/prepare-12/exec-long-id/outline.md"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"current contents")
    alias = original.parent.parent / "input-1-1"
    os.link(original, alias)
    file = {"name": "outline.md", "localPath": str(original), "shortPath": "../inputs/prepare-12/input-1-1",
            "sha256": hashlib.sha256(original.read_bytes()).hexdigest()}
    scope = {"execution": "exec-one", "context": {"task": {"id": "exec-one"}, "taskDirectory": str(root),
             "outputDirectory": str(output), "inputs": [{"readOnly": True, "files": [file]}]}}
    index = task_protocol.current_inputs(scope)
    assert file["shortPath"] in index and "current contents" in index and "exec-long-id" not in index
    alias.unlink()
    assert str(original) in task_protocol.current_inputs(scope, retry=True)
    original.write_bytes(b"other content")
    assert "unavailable" in task_protocol.current_inputs(scope) and "other content" not in task_protocol.current_inputs(scope)
    original.unlink()
    original.symlink_to(tmp_path / "other")
    assert "unavailable" in task_protocol.current_inputs(scope)
    assert not task_protocol.current_inputs({})
    assert task_protocol.input_lookup_failed({"type":"commandExecution","exitCode":1,"aggregatedOutput":"cat: No such file or directory"})
    assert not task_protocol.input_lookup_failed({"type":"commandExecution","exitCode":0,"aggregatedOutput":"No such file or directory"})


def test_leader_discovery_is_scoped_and_never_acts_for_workers():
    from agentteams_codex.tool_hook import check_phase_tool
    from task_recovery import RecoveryConflict
    check = dict(task_id="exec-1", main_task_id="main", room_id="!room:test", generation=7, reply_event="$r")
    event = task_protocol.leader_check_event(check, "@leader:test")
    assert event["event_id"] == task_protocol.leader_check_event(check, "@leader:test")["event_id"]
    assert event["sender"] == "@leader:test" and event["room_id"] == "!room:test"
    from agentteams_codex.managed_matrix import turn_slot
    from agentteams_codex.tool_progress import ToolProgress
    from unittest.mock import Mock
    assert turn_slot(event) == event["coordination_session"] != event["room_id"]
    revised = dict(check, amendment="amended-new", reply_event="$new")
    slot = turn_slot(task_protocol.leader_check_event(revised, "@leader:test"))
    assert slot != turn_slot(event)
    assert slot == turn_slot(task_protocol.leader_check_event(revised, "@leader:test"))
    assert turn_slot(task_protocol.leader_check_event(dict(check, generation=8), "@leader:test")) != turn_slot(event)
    for kind in ("completed", "quiet", "failed", "cancelled"):
        matrix = Mock()
        progress = ToolProgress(matrix, event, "check")
        item = dict(type="mcpToolCall", id="probe", server="teamharness", tool="task", arguments={"action":"get"})
        progress.update("item/started", item)
        progress.update("item/completed", dict(item, status="completed"))
        progress.finish(kind)
        matrix.send_content.assert_not_called()
    matrix = Mock()
    progress = ToolProgress(matrix, {"room_id":event["room_id"], "event_id":"$real"}, "normal")
    progress.update("item/started", item)
    assert matrix.send_content.called
    context = {"leaderCheck":check}
    with pytest.raises(RecoveryConflict):
        check_phase_tool(context, {"tool_name":"Bash"})
    for args in [dict(action="submit",taskId="exec-1"),dict(action="amend",taskId="exec-1",remove=True),
                 dict(action="get",taskId="foreign"),dict(action="amend",taskId="foreign")]:
        with patch("agentteams_codex.admission.load", return_value=None):
            assert task_protocol.task_response(args,context,".")["isError"]


def test_leader_scan_interval_and_scope():
    from agentteams_codex.bridge import Bridge
    bridge = Bridge.__new__(Bridge)
    bridge.config = {"member": {"role": "worker"}}
    assert not bridge.leader_check_due(None, 0)
    bridge.config["member"]["role"] = "team_leader"
    assert not bridge.leader_check_due("target", 0)
    assert [t for t in range(0, 35, 5) if bridge.leader_check_due(None, t)] == [0, 15, 30]
    bridge.agent_ids = {"@worker:test"}
    from unittest.mock import Mock
    bridge.matrix = Mock()
    reply = {"room_id": "!a", "event_id": "$a", "sender": "@worker:test", "type": "m.room.message",
             "content": {"msgtype": "m.text", "body": "evidence"}}
    bridge.matrix.request.return_value = reply
    check = {"room_id": "!a", "reply_event": "$a"}
    assert "evidence" in bridge.leader_reply_evidence(check)
    reply["room_id"] = "!b"
    assert not bridge.leader_reply_evidence(check)


def test_empty_delivery_review_is_scoped_and_never_selects_files():
    asset = {"name": "report.md", "artifactId": "id1"}
    task = {"spec": "Send report.md", "acceptedResults": [{"candidate": {"artifacts": [asset]}}]}
    ctx = {"completion": "main", "context": task}
    args = {"taskId": "main", "action": "complete", "artifacts": []}
    review = task_protocol._report_only_review
    assert not review(dict(args, taskId="elsewhere"), ctx)
    assert not review(dict(args, artifacts=["id1"]), ctx)
    assert "id1" in review(args, ctx)
    assert args["artifacts"] == []
    assert not review(args, ctx)
    asset["artifactId"] = "id2"
    assert "id2" in review(args, ctx)
    task["spec"] = "Give me the verdict"
    assert not review(args, {"completion": "main", "context": task})


def test_new_request_cannot_report_creation_from_a_rejected_plan(tmp_path):
    from agentteams_codex.admission import Scope
    context = dict(role='leader', sourceEvent='$new', sources=[{'eventId': '$new'}])
    scope = Scope(tmp_path, tmp_path, context.copy())
    assert 'action=create first' in task_protocol.creation_hint(context)
    with patch('agentteams_codex.admission.admit'), patch.object(task_protocol, 'common') as shared:
        result = task_protocol.task_response(dict(action='plan', title='New', nodes=[]),
                                              context.copy(), tmp_path, scope=scope.path)
        shared.assert_not_called()
        assert result['isError'] and 'action=create' in result['content'][0]['text']
        assert scope.creation_unconfirmed()
        restored = Scope(tmp_path, tmp_path, context.copy())
        assert restored.creation_unconfirmed()
        shared.return_value.invoke.return_value = dict(result={'ok': True}, phaseComplete=True,
                                                      receiptId='new', fact='saved', displayText='accepted')
        task_protocol.task_response(dict(action='create', title='New'), context.copy(),
                                    tmp_path, scope=restored.path)
        assert not restored.creation_unconfirmed()
        assert restored.presentation() == 'accepted'
    assert not Scope(tmp_path, tmp_path, dict(context, sourceEvent='$other')).creation_unconfirmed()
