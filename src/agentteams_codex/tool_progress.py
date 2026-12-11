"""Project native tool items into the shared Matrix tool-card protocol."""
import math
import time

from run_progress import progress_text, progress_value as bounded


def run_id(event):
    task = event.get('recovery')
    if task:
        from runtime_control import task_run_id
        return task_run_id(task['team_id'], task['task_id'], task['generation'])
    return f"codex:message:{event['room_id']}:{event['event_id']}"


def continuation_reply(event, record):
    supplement = record.get("supplement_event_id")
    if not supplement:
        return {}
    return {
        "m.relates_to": {"m.in_reply_to": {"event_id": supplement}},
        "org.agentteams.run": {"version": "1", "run_id": run_id(event), "supplement_event_id": supplement},
    }


class ToolProgress:
    def __init__(self, matrix, event, run_id, *, defer=False):
        self.matrix, self.event, self.run_id = matrix, event, run_id
        self.calls = {}
        self.supplements = []
        self.acknowledgements = {}
        self.native_intro_closed = set()
        # An automatic reply can end silently. Keep only the latest card per
        # item up to the point where this turn has a visible result.
        self.pending = {} if defer else None
        self.background = bool(event.get("leader_intake")) or (
            (event.get("_task_protocol_meta") or {}).get("teamharness_coordination", {})
            .get("kind") == "assistant_digest")

    def _publish(self, key, content, transaction):
        if self.pending is not None:
            self.pending[key] = (content, transaction)
            return None
        return self.matrix.send_content(self.event["room_id"], content, transaction)

    def _run(self, blocks, supplement):
        run = {"version": "1", "run_id": self.run_id, "blocks": blocks}
        if supplement:
            run["supplement_event_id"] = supplement
        return run

    def continue_after(self, event_id, *, received_ns=None):
        self.supplements.append((time.monotonic_ns() if received_ns is None else received_ns, event_id))

    def publish_feedback(self, event_id, text):
        if text and not self.background and event_id not in self.acknowledgements:
            self.acknowledgements[event_id] = self._send_ack(event_id, progress_text(text))

    def recent_tool_states(self):
        return [
            {"tool": call["item"]["type"], "status": call["item"].get("status", "inProgress")}
            for call in list(self.calls.values())[-4:]
        ]

    def _send_ack(self, event_id, text, previous=None):
        run = self._run([{"type": "text", "text": text}], event_id)
        run["supplement_ack"] = True
        content = {
            "msgtype": "m.notice", "body": text, "org.agentteams.progress_only": True,
            "m.mentions": {"user_ids": []},
            "m.relates_to": {"m.in_reply_to": {"event_id": event_id}},
            "org.agentteams.run": run,
        }
        transaction = f"codex:{self.event['event_id']}:{self.run_id}:supplement:{event_id}"
        if previous:
            content = {**content, "m.new_content": content,
                       "m.relates_to": {"rel_type": "m.replace", "event_id": previous}}
            transaction += ":commentary"
        return self._publish(("supplement", event_id), content, transaction)

    def finish(self, kind, *, silent=False):
        if self.background or silent:
            return
        for content, transaction in (self.pending or {}).values():
            self.matrix.send_content(self.event["room_id"], content, transaction)
        text = {"quiet": "本轮已结束", "cancelled": "本轮已停止", "failed": "本轮执行已中断，请核查失败记录"}[kind]
        supplement = self.supplements[-1][1] if self.supplements else None
        self.matrix.send_content(self.event["room_id"], {
            "msgtype": "m.notice", "body": text, "org.agentteams.progress_only": True,
            "org.agentteams.run": self._run([{"type": "error", "payload": {"kind": kind}, "message": text}], supplement),
        }, f"codex:{self.event['event_id']}:{self.run_id}:end:{kind}")

    def update(self, method, item, *, received_ns=None):
        if self.background:
            return
        kind, identity = item.get('type'), item.get('id')
        # Use the native notification time even when the reader queued events
        # while waiting for the steer RPC or a Matrix send.
        observed_ns = time.monotonic_ns() if received_ns is None else received_ns
        supplement = next((event_id for cutoff, event_id in reversed(self.supplements) if cutoff <= observed_ns), None)
        if identity and method == 'item/completed' and (kind == 'reasoning' or (kind == 'agentMessage' and item.get('phase') == 'commentary')):
            text = '\n\n'.join(item.get('summary') or []) if kind == 'reasoning' else item.get('text', '')
            if text:
                if kind == 'agentMessage' and supplement and supplement not in self.native_intro_closed:
                    self.native_intro_closed.add(supplement)
                    self.acknowledgements[supplement] = self._send_ack(
                        supplement, progress_text(text), self.acknowledgements.get(supplement))
                    return
                content = {'msgtype': 'm.notice', 'body': progress_text(text),
                    'org.agentteams.progress_only': True, 'm.mentions': {'user_ids': []},
                    'org.agentteams.run': self._run([{'type': 'thinking', 'content': progress_text(text)}], supplement)}
                self._publish(("summary", identity), content,
                    f"codex:{self.event['event_id']}:{self.run_id}:summary:{identity}")
            return
        if kind not in {'commandExecution', 'mcpToolCall', 'fileChange'} or not identity:
            return
        if method not in {'item/started', 'item/completed'}:
            return
        now = int(time.time() * 1000)
        call = self.calls.setdefault(identity, {'item': {}, 'supplement': supplement})
        self.native_intro_closed.add(call['supplement'])
        call['item'].update(item)
        item = call['item']
        if method == 'item/started':
            if 'started_at' in call:
                return
            call['started_at'] = now
            call['started_ns'] = observed_ns
        if kind == 'commandExecution':
            name = 'execute_command'
            arguments = {key: item[key] for key in ('command', 'cwd') if key in item}
            result = {key: item[key] for key in ('exitCode', 'processId') if key in item}
            if 'exitCode' in result:
                result['exit_code'] = result.pop('exitCode')
            if 'aggregatedOutput' in item:
                result['output'] = item['aggregatedOutput']
        elif kind == 'mcpToolCall':
            name = '.'.join(filter(None, (item.get('server'), item.get('tool')))) or kind
            arguments, result = item.get('arguments') or {}, item.get('result')
        else:
            name, arguments, result = 'apply_patch', {'changes': item.get('changes', [])}, None
        failed = bool(item.get('error')) or item.get('exitCode') not in (None, 0) or item.get('status') in {'failed', 'declined'}
        failed = failed or (isinstance(result, dict) and result.get('isError') is True)
        status = 'running'
        if method == 'item/completed':
            if failed:
                status = 'failed'
            elif item.get('status') == 'completed' and (kind != 'commandExecution' or item.get('exitCode') == 0):
                status = 'succeeded'
        block = {'type': 'tool_call', 'tool_name': name, 'tool_call_id': identity,
                 'arguments': bounded(arguments if isinstance(arguments, dict) else {'value': arguments}), 'status': status}
        if 'started_at' in call:
            block['started_at'] = call['started_at']
        if status != 'running':
            block['finished_at'] = now
            if 'started_at' in call:
                duration = item.get('durationMs')
                if not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
                    duration = max(0, observed_ns - call['started_ns']) / 1_000_000
                # Matrix canonical JSON only admits integer timestamps.
                elapsed_ms = max(1, round(duration)) if duration > 0 else 0
                block['finished_at'] = call['started_at'] + elapsed_ms
        if method == 'item/completed':
            if item.get('error'):
                result = {'error': item['error'], 'result': result}
            if result is not None:
                block['result'] = bounded(result)
        body = f'Codex {kind}: {name} · {status}'
        content = {'msgtype': 'm.text', 'body': body, 'org.agentteams.progress_only': True,
                   'm.mentions': {'user_ids': []},
                   'm.relates_to': {'m.in_reply_to': {'event_id': self.event['event_id']}},
                   'org.agentteams.run': self._run([block], call['supplement'])}
        if call.get('event_id'):
            content = {**content, 'm.new_content': content,
                       'm.relates_to': {'rel_type': 'm.replace', 'event_id': call['event_id']}}
        event_id = self._publish(("tool", identity), content,
            f"codex:{self.event['event_id']}:{self.run_id}:tool:{identity}:{method}")
        if not call.get('event_id') and event_id:
            call['event_id'] = event_id
