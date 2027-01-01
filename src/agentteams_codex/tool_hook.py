"""Fence native Codex tool execution for a claimed ordinary Matrix message."""
import json
import re
import os
from .subscription import member_runtime
import sys
import time
from pathlib import Path

from task_recovery import Recovery, RecoveryConflict
from worker_matrix_state import WorkerMatrix
from .task_protocol import native_task_metadata, task_tools_only

COMMAND = "/opt/venv/bin/python -m agentteams_codex.tool_hook"


def require_hooks(client, workspace):
    reply = client.request("hooks/list", {"cwds": [str(workspace)]})
    active = {h["eventName"] for entry in reply["data"] if not entry["errors"]
              for h in entry["hooks"] if h["enabled"] and h["isManaged"] and h["trustStatus"] == "managed"
              and h["command"] == COMMAND}
    if not {"preToolUse", "postToolUse"}.issubset(active):
        raise RecoveryConflict("Codex native Worker tool hooks are unavailable")


def checkpoint_tool(matrix, identity, hook):
    call = {"id": hook["tool_use_id"], "name": hook["tool_name"], "arguments": hook["tool_input"]}
    if hook["hook_event_name"] != "PreToolUse":
        raise RecoveryConflict("Unexpected Codex tool hook")
    matrix.message_begin_tools(identity, [call])


def confirm_native_tool(matrix, identity, item):
    """Settle terminal native outcomes, including failures with possible partial effects."""
    kind = item.get("type")
    no_effect = native_task_metadata(item).get('effect') == 'none'
    if item.get("status") not in {"completed", "failed"}:
        return
    failed = False
    if kind == "commandExecution":
        if type(item.get("exitCode")) is not int:
            return
        failed = item["exitCode"] != 0
    elif kind == "mcpToolCall":
        if not no_effect and (item.get("status") != "completed" or item.get("error") or not isinstance(item.get("result"), dict)):
            return
        failed = no_effect or item["result"].get("isError") is True
    elif kind == "dynamicToolCall":
        if item.get("status") != "completed" or item.get("success") is not True:
            return
    elif kind != "fileChange" or item.get("status") != "completed":
        return
    execution = matrix.message(identity["event_key"])["execution"]
    operation = (execution.get("checkpoint") or {}).get("operation") or {}
    if operation.get("state") != "started":
        return
    calls = json.loads(operation["evidence"])
    if len(calls) == 1 and calls[0]["id"] == item["id"]:
        receipt = {"id": item["id"], "content": item}
        if failed:
            receipt["status"] = "error"
        matrix.message_finish_tools(identity, operation["id"], [receipt])


class PhaseToolDenied(RecoveryConflict):
    """The requested tool is unavailable in this coordination phase."""


def check_phase_tool(context, hook):
    if task_tools_only(context) and hook.get("tool_name") != "mcp__teamharness__task":
        raise PhaseToolDenied("This phase permits only mcp__teamharness__task. Use get or files_read to inspect evidence.")


def patch_digest(command):
    """Recognize only a single shell heredoc that Codex can lift into a patch."""
    if not isinstance(command, str):
        return None
    first, _, body = command.strip().partition("\n")
    header = re.fullmatch(r"""(?:cd\s+(?:[\w./-]+|'[^']+'|"[\w ./-]+")\s*&&\s*)?apply_patch\s*<<\s*(['"]?)(\w+)\1""", first)
    patch, _, end = body.rpartition("\n")
    if (not header or end != header[2] or header[2] in patch.splitlines()
            or not patch.startswith("*** Begin Patch\n") or not patch.endswith("*** End Patch")):
        return None
    return Recovery.digest(patch)


def nested_patch(path, request, hook):
    """Codex 0.180 emits Bash pre, patch pre, patch post, with no Bash post."""
    from .admission import locked, load, write
    from task_recovery_rpc import execute

    with locked(path):
        frame = load(path)
        recovery = frame.get("recovery") or {}
        pending = frame.get("native_tool") or {}
        child = hook["tool_use_id"]
        parent = hook["parent_tool_use_id"]
        if (frame.get("complete") or recovery.get("identity") != request["identity"]
                or pending.get("identity") != request["identity"]
                or not child or not parent or child == parent
                or not pending.get("patch_digest") or hook.get("tool_target_is_remote") is not False
                or pending["patch_digest"] != Recovery.digest(hook["tool_input"]["command"].strip())
                or not hook.get("turn_id") or pending.get("turn_id") != hook["turn_id"]):
            raise RecoveryConflict("Nested patch has no matching shell admission")
        task = recovery["kind"] == "task"
        current = execute({**request, "action": "current" if task else "matrix.message.owned"})
        execution = (current["task"] if task else current)["execution"]
        op = (execution.get("checkpoint") or {}).get("operation") or {}
        calls = json.loads(op.get("evidence") or "[]")
        if (op.get("state") != "started" or op["id"] != pending["operation"]
                or len(calls) != 1 or calls[0]["name"] != "Bash" or calls[0]["id"] != parent
                or calls[0]["arguments_sha256"] != pending["shell_digest"]):
            raise RecoveryConflict("Nested patch does not own the pending shell")
        if hook["hook_event_name"] == "PreToolUse":
            if "patch_child" in pending:
                raise RecoveryConflict("Repeated nested patch")
            pending["patch_child"] = child
            write(path, frame)
            return
        response = hook.get("tool_response")
        status = re.match(r"Exit code: (-?\d+)\b", response) if isinstance(response, str) else None
        if pending.get("patch_child") != child or not status:
            raise RecoveryConflict("Missing or mismatched nested patch result")
        receipt = {"id": parent, "content": hook["tool_response"]}
        if int(status[1]) != 0:
            receipt["status"] = "error"
        execute({**request, "action": "finish_tools" if task else "matrix.message.finish_tools",
                 "operation_id": op["id"], "results": [receipt]})


def begin_scoped_tool(path, request, call, delegated, turn_id=None):
    """Let the currently running tool settle before admitting the next hook."""
    from task_recovery_rpc import execute
    from .admission import admit, locked, write

    # Leave room for the final authority read before the managed hook's
    # 120-second deadline. A timed-out waiter cannot clear the owner's tool.
    deadline = time.monotonic() + 60
    delay = 0.25
    while time.monotonic() < deadline:
        with locked(path):
            frame = json.loads(path.read_text())
            recovery = frame.get("recovery")
            if not recovery or recovery["identity"] != request["identity"]:
                raise RecoveryConflict("Native tool execution was replaced while waiting")
            pending = frame.get("native_tool")
            if pending and pending["identity"] == recovery["identity"]:
                current = execute({**request, "action": "current" if recovery["kind"] == "task"
                                   else "matrix.message.owned"})
                task = current["task"] if recovery["kind"] == "task" else current
                operation = (task["execution"].get("checkpoint") or {}).get("operation") or {}
            else:
                operation = {}
            if operation.get("state") != "started" or operation.get("id") != pending["operation"]:
                admit(frame)
                if call.get("name", "").startswith("mcp__"):
                    # Native approval can run another guarded model request.
                    # Save only the review identity until the SDK accepts the call.
                    reviews = frame.setdefault("mcp_reviews", {})
                    if call["id"] in reviews:
                        raise RecoveryConflict("Duplicate native MCP call")
                    reviews[call["id"]] = {"name": call["name"], "digest": Recovery.digest(call["arguments"]),
                                           "delegated": delegated}
                    write(path, frame)
                    return
                if not delegated:
                    # Only fence the restart boundary. A later command (e.g. a test
                    # after another edit) can legitimately reuse the same input.
                    if (not pending and call["name"] == "Bash" and recovery["kind"] == "task"
                            and Recovery.digest(call["arguments"]) in recovery.get("completed_shell", ())):
                        print("This command succeeded before restart. Use its saved result and continue.",
                              file=sys.stderr)
                        sys.exit(2)
                    admitted = execute({**request, "calls": [call]})
                    frame["native_tool"] = {"identity": request["identity"], "operation": admitted}
                    if call["name"] == "apply_patch" and turn_id:
                        frame["native_tool"].update(turn_id=turn_id, patch_call=call["id"],
                                                    patch_digest=Recovery.digest(call["arguments"]))
                    if call["name"] == "Bash" and turn_id:
                        digest = patch_digest(call["arguments"].get("command"))
                        if digest:
                            frame["native_tool"].update(turn_id=turn_id, patch_digest=digest,
                                                        shell_digest=Recovery.digest(call["arguments"]))
                    write(path, frame)
                return
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(delay * 2, 4)
    raise RecoveryConflict("Previous tool still requires verification")


def dispatch_mcp(path, request):
    """Claim the approved call immediately before native argument preparation."""
    # Multiple pre-hooks may pass before the first approved call claims its
    # operation. Release the scope lock between checks so its post-hook can run.
    deadline = time.monotonic() + 20
    delay = 0.25
    owner = None
    while time.monotonic() < deadline:
        owner = _try_dispatch_mcp(path, request, owner)
        if owner is None:
            return
        time.sleep(min(delay, max(0, deadline - time.monotonic())))
        delay = min(delay * 2, 2)
    raise RecoveryConflict("Previous operation still requires verification")


def _try_dispatch_mcp(path, request, owner):
    from task_recovery_rpc import execute
    from .admission import admit, locked, load, write

    with locked(path):
        frame = load(path)
        recovery = frame.get("recovery")
        if owner is not None and owner != recovery:
            raise RecoveryConflict("Native MCP execution changed while waiting")
        if not recovery and frame["context"].get("role") == "manager":
            return  # Managers have no Worker journal.
        key = request["callId"]
        review = frame.get("mcp_reviews", {}).get(key)
        if (not recovery or not review or review.get("dispatched")
                or review["digest"] != Recovery.digest(request["arguments"])):
            raise RecoveryConflict("Missing, changed or already dispatched MCP call")
        check_phase_tool(frame["context"], {"tool_name": review["name"]})
        pending = frame.get("native_tool")
        if pending and pending["identity"] == recovery["identity"]:
            task_mode = recovery["kind"] == "task"
            current = execute({"action": "current" if task_mode else "matrix.message.owned",
                               "identity": recovery["identity"], "runtime": member_runtime(),
                               "device_delivery": True})
            task = current["task"] if task_mode else current
            op = (task["execution"].get("checkpoint") or {}).get("operation") or {}
            if op.get("state") == "started" and op.get("id") == pending["operation"]:
                return recovery
        admit(frame)
        if not review["delegated"]:
            call = {"id": key, "name": review["name"], "arguments": request["arguments"],
                    "pre_effect_error_codes": ["MCP_NOT_DISPATCHED"]}
            action = "begin_tools" if recovery["kind"] == "task" else "matrix.message.begin_tools"
            operation = execute({"action": action, "identity": recovery["identity"],
                                 "runtime": member_runtime(), "device_delivery": True, "calls": [call]})
            frame["native_tool"] = {"identity": recovery["identity"], "operation": operation,
                                    "mcp_call_id": key}
        review["dispatched"] = True
        write(path, frame)


def confirm_patch_event(scope, turn_id, item):
    """Use a successful native fileChange when the SDK omitted the post hook."""
    if not turn_id or item.get("type") != "fileChange" or item.get("status") != "completed" or not item.get("id"):
        return
    from .admission import locked, load, write
    from task_recovery_rpc import execute

    with locked(scope.path):
        frame = load(scope.path)
        recovery = frame.get("recovery") or {}
        pending = frame.get("native_tool") or {}
        if (not recovery or recovery != scope.frame.get("recovery") or frame.get("complete")
                or pending.get("identity") != recovery.get("identity")
                or pending.get("turn_id") != turn_id or pending.get("patch_call") != item["id"]
                or pending.get("settled_patch") or not pending.get("operation")):
            return
        task = recovery["kind"] == "task"
        request = dict(identity=recovery["identity"], runtime=member_runtime(), device_delivery=True)
        current = execute({**request, "action": "current" if task else "matrix.message.owned"})
        execution = (current["task"] if task else current)["execution"]
        op = (execution.get("checkpoint") or {}).get("operation") or {}
        if op.get("state") != "started" or op.get("id") != pending["operation"]:
            return
        calls = json.loads(op.get("evidence") or "[]")
        if (len(calls) != 1 or calls[0].get("name") != "apply_patch" or calls[0].get("id") != item["id"]
                or not pending.get("patch_digest") or calls[0].get("arguments_sha256") != pending["patch_digest"]):
            return
        execute({**request, "action": "finish_tools" if task else "matrix.message.finish_tools",
                 "operation_id": op["id"], "results": [{"id": item["id"], "content":
                 {"type": "fileChange", "status": "completed"}}]})
        pending["settled_patch"] = item["id"]
        write(scope.path, frame)


def scoped_tool(frame, hook, path=None):
    """Use private SDK registration and the common operation journal."""
    from task_recovery_rpc import execute
    from .admission import admit
    policy = execute({'action': 'tool_policy',
                      'registration': frame['registrations'].get(hook['tool_name'])})
    before = hook['hook_event_name'] == 'PreToolUse'
    if hook['hook_event_name'] not in {'PreToolUse', 'PostToolUse'}:
        raise RecoveryConflict('Unexpected native tool hook')
    if before:
        check_phase_tool(frame['context'], hook)
        if path is None or not frame.get('recovery'):
            admit(frame)
    delegated = policy['mode'] == 'delegate'
    recovery = frame.get('recovery')
    if delegated and not recovery:
        return
    if not recovery:
        # Manager turns use canonical Task authority and native tool permissions;
        # they do not own the Worker execution journal.
        if frame['context'].get('role') == 'manager':
            return
        raise RecoveryConflict('Native tool requires a durable execution admission')
    request = {'identity': recovery['identity'], 'runtime': member_runtime(), 'device_delivery': True}
    if path is not None and hook['tool_name'] == 'apply_patch' and hook.get('parent_tool_use_id'):
        return nested_patch(path, request, hook)
    prefix = '' if recovery['kind'] == 'task' else 'matrix.message.'
    if before:
        call = {'id': hook['tool_use_id'], 'name': hook['tool_name'], 'arguments': hook['tool_input']}
        if hook['tool_name'].startswith('mcp__'):
            call['pre_effect_error_codes'] = ['MCP_NOT_DISPATCHED']
        request['action'] = prefix + 'begin_tools'
        if path is not None:
            begin_scoped_tool(path, request, call, delegated, hook.get('turn_id'))
        elif not delegated:
            execute({**request, 'calls': [call]})
        return
    if path is not None and hook["tool_name"] == "apply_patch" and not delegated:
        from .admission import locked, load
        with locked(path):
            saved = load(path)
            if saved.get("recovery") != recovery:
                raise RecoveryConflict("Patch scope changed")
            pending = saved.get("native_tool") or {}
            if pending.get("settled_patch") == hook["tool_use_id"]:
                return
            finish_scoped_tool(request, recovery, hook, prefix)
        return
    if path is not None and hook["tool_name"].startswith("mcp__"):
        from .admission import locked, load, write
        with locked(path):
            saved = load(path)
            review = saved.get("mcp_reviews", {}).pop(hook["tool_use_id"], None)
            if saved.get("recovery") != recovery or not review or review["name"] != hook["tool_name"]:
                raise RecoveryConflict("Unmatched MCP response")
            write(path, saved)
            if not review.get("dispatched"):
                return  # Declined or cancelled while still awaiting approval.
    if delegated:
        return
    # A started operation blocks normal admission. Only the owned finish path
    # may inspect it after the SDK has returned an actual tool response.
    current = execute({**request, 'action': 'current' if recovery['kind'] == 'task'
                       else 'matrix.message.owned'})
    task = current['task'] if recovery['kind'] == 'task' else current
    operation = (task['execution'].get('checkpoint') or {}).get('operation') or {}
    calls = json.loads(operation.get('evidence', '[]')) if operation.get('state') == 'started' else []
    if len(calls) != 1 or calls[0]['id'] != hook['tool_use_id']:
        raise RecoveryConflict('Native tool response does not own the started operation')
    response = hook['tool_response']
    receipt = {'id': hook['tool_use_id'], 'content': response}
    # Native MCP PostToolUse exposes CallToolResult directly. User content
    # inside structuredContent is not the protocol's failure flag.
    if hook['tool_name'].startswith('mcp__') and isinstance(response, dict) and response.get('isError') is True:
        receipt['status'] = 'error'
        outcome = (response.get('_meta') or {}).get('agentteams.mcpOutcome')
        if outcome == 'unconfirmed':
            # Preserve the native failure with the original operation open.
            # The normal admission check fences any following inference.
            return
        if outcome == 'not_dispatched':
            receipt.update(effect='none', error_code='MCP_NOT_DISPATCHED')
    execute({**request, 'action': prefix + 'finish_tools', 'operation_id': operation['id'],
             'results': [receipt]})


def main():
    from .admission import ENV, load
    frame = load()
    scoped = os.getenv("AGENTTEAMS_CODEX_MESSAGE_EXECUTION")
    context = json.loads(os.getenv("AGENTTEAMS_CODEX_TASK_CONTEXT", "{}"))
    if not frame and not scoped and not context:
        return
    try:
        hook = json.load(sys.stdin)
        if frame:
            scoped_tool(frame, hook, Path(os.environ[ENV]))
        else:
            check_phase_tool(context, hook)
            if scoped:
                checkpoint_tool(WorkerMatrix(member_runtime(), device_delivery=True), json.loads(scoped), hook)
    except Exception as error:
        if frame and hook.get("hook_event_name") == "PreToolUse":
            from .admission import locked, write
            from task_recovery import Recovery
            path = Path(os.environ[ENV])
            with locked(path):
                saved = json.loads(path.read_text())
                denied = saved.setdefault("denied_tools", {})
                denied[hook["tool_use_id"]] = {
                    "id": hook["tool_use_id"], "name": hook["tool_name"],
                    "arguments_sha256": Recovery.digest(hook["tool_input"]),
                    "error": type(error).__name__}
                write(path, saved)
        if isinstance(error, PhaseToolDenied):
            print(str(error), file=sys.stderr)
        else:
            print(f"Worker tool checkpoint requires verification ({type(error).__name__})", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
