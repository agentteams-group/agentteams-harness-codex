"""Codex rollout and input persistence at the Worker recovery boundary."""
import hashlib
import json
import time
import uuid

from task_recovery import RecoveryConflict, RecoveryUnavailable


def rollout_metadata(home, thread_id):
    """Resolve an actual Codex rollout with its native session identity."""
    if not thread_id:
        return None
    try:
        if str(uuid.UUID(thread_id)) != thread_id:
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    files = list((home / "sessions").rglob(f"rollout-*-{thread_id}.jsonl"))
    if len(files) != 1:
        return None
    try:
        with files[0].open("rb") as rollout:
            meta = json.loads(rollout.readline())
        if meta.get("type") == "session_meta" and meta.get("payload", {}).get("id") == thread_id:
            return files[0], meta["payload"]
    except (OSError, ValueError):
        pass
    return None


def rollout_path(home, thread_id):
    match = rollout_metadata(home, thread_id)
    return match[0] if match else None


def completed_commands(home, thread_id, team, task_id, checkpoint):
    """Use local shell history only when Core attests both the call and its exact return."""
    from task_operation import begin, result_bytes
    steps = set(checkpoint.get('completed_steps') or [])
    artifacts = {(a['sha256'], a['size']) for a in checkpoint.get('artifacts') or []}
    path = rollout_path(home, thread_id)
    if not path or not steps or not artifacts:
        return []
    pending, completed = {}, []
    with path.open('rb') as stream:
        for line in stream:
            if not line.endswith(b'\n'):
                continue
            row = json.loads(line)
            item = row.get('payload', {})
            key = item.get('call_id')
            if row.get('type') != 'response_item' or not key:
                continue
            if item.get('type') == 'function_call' and item.get('name') == 'exec_command':
                try:
                    cmd = json.loads(item['arguments'])['cmd']
                except (ValueError, KeyError, TypeError):
                    continue
                call = {'id': key, 'name': 'Bash', 'arguments': {'command': cmd}}
                op, cp = begin({}, [team, task_id], [call])
                if op in steps:
                    pending[key] = (op, cp, cmd)
            elif item.get('type') == 'function_call_output' and key in pending:
                op, cp, cmd = pending.pop(key)
                output = item.get('output')
                if not isinstance(output, str):
                    continue
                header, _, body = output.partition('\nOutput:\n')
                if 'Process exited with code 0' not in header.splitlines():
                    continue
                data = result_bytes(cp, op, [{'id': key, 'content': output}])
                if (hashlib.sha256(data).hexdigest(), len(data)) in artifacts:
                    completed.append({'command': cmd, 'output': body})
    return completed


def rollout_digest(home, thread_id):
    path = rollout_path(home, thread_id)
    if path:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    return None


def saved_message(home, thread_id, role, text, *, image=False):
    path = rollout_path(home, thread_id)
    if path:
        with path.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    continue  # The native writer has not completed this row.
                row = json.loads(line)
                item = row.get("payload", {})
                if (row.get("type") != "response_item" or item.get("type") != "message"
                        or item.get("role") != role):
                    continue
                parts = item.get("content")
                if not isinstance(parts, list) or parts[:1] != [{"type": "input_text", "text": text}]:
                    continue
                # A localImage is persisted as an image between two native tags.
                # Text-only checkpoints must still match the entire input exactly.
                if image:
                    if not (len(parts) == 4 and all(isinstance(part, dict) for part in parts)
                            and parts[1].get("type") == "input_text"
                            and str(parts[1].get("text")).startswith("<image ")
                            and parts[2].get("type") == "input_image" and parts[2].get("image_url")
                            and parts[3] == {"type": "input_text", "text": "</image>"}):
                        continue
                elif len(parts) != 1:
                    continue
                return hashlib.sha256(line).hexdigest()
    return None


def saved_input(home, thread_id, text):
    return saved_message(home, thread_id, "user", text)


def commit_source(client, home, thread_id, matrix, key, view, persist, *, active_turn_id=None):
    """Persist the exact original source without requesting an extra model turn."""
    entry = view["input"]
    source = {"room_id": entry["room_id"], "event_id": entry["event_id"], **entry["input"]}
    wire = (entry['input'].get('content') or {}).get('org.agentteams.coordination')
    if isinstance(wire, dict):
        # The admitted control packet is retained exactly in the shared input
        # ledger. Native history needs its identity, not a second full copy of
        # the Task specification and all transport snapshots.
        meta = (wire.get('channel_meta') or {}).get('teamharness_coordination') or {}
        source = {'room_id': entry['room_id'], 'event_id': entry['event_id'],
                  'sender': entry['input']['sender'],
                  'coordination': {key: meta[key] for key in ('id', 'kind', 'task_id', 'main_task_id', 'submission_id') if meta.get(key)}}
    text = "Original Matrix input\n" + json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = saved_input(home, thread_id, text)
    if not digest:
        request = {"threadId": thread_id, "items": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": text}]}]}
        if active_turn_id:
            request["persistToActiveTurn"] = active_turn_id
        receipt = client.request("thread/inject_items", request)
        if active_turn_id and receipt.get("persistedToActiveTurn") != active_turn_id:
            raise RecoveryUnavailable("Codex did not confirm persistence to the active turn")
        # The RPC accepted the item. Wait for Codex's native writer before
        # publishing a receipt or admitting inference.
        for _ in range(40):
            digest = saved_input(home, thread_id, text)
            if digest:
                break
            time.sleep(0.05)
        if not digest:
            raise RecoveryUnavailable("Codex did not persist the original Matrix input")
    if not matrix.native_current(view, thread_id, digest):
        persist(include_workspace=False)
        view = matrix.native_committed(key, view, thread_id, digest)
        if not matrix.native_current(view, thread_id, digest):
            raise RecoveryConflict("Codex native input belongs to a different Worker start")
    return digest


def checkpoint_rows_present(home, thread_id, digests):
    """Verify owned native row receipts without interpreting User message bodies."""
    if not digests:
        return False
    path = rollout_path(home, thread_id)
    if path is None:
        return False
    with path.open('rb') as stream:
        present = {hashlib.sha256(row).hexdigest() for row in stream if row.endswith(b'\n')}
    return set(digests).issubset(present)
