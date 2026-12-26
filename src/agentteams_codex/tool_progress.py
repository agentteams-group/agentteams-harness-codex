"""Project native tool items into the shared Matrix tool-card protocol."""
import json
import math
import time

from run_progress import progress_text, progress_value as bounded

try:
    from run_file_activity import FileActivity
except ImportError:  # Older Core build contexts
    FileActivity = None

FIRST_ANSWER_FLUSH_NS = 100_000_000
FIRST_TEXT_FLUSH_NS = 500_000_000
TEXT_FLUSH_NS = 2_000_000_000
COLLAB_TOOLS = {
    "spawnAgent": "spawn_agent",
    "sendInput": "send_input",
    "resumeAgent": "resume_agent",
    "wait": "wait_agent",
    "closeAgent": "close_agent",
}
COLLAB_STATUSES = {"pendingInit", "running", "interrupted", "completed", "errored", "shutdown", "notFound"}


def private_inspection(event):
    # The adapter sets protocol metadata only after notification verification.
    meta = event.get("_task_protocol_meta") or {}
    return meta.get("private_inspection") is True or (meta.get("teamharness_coordination") or {}).get("kind") == "task_persist"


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


def _leader_tool_result(result, failed):
    # Publish only a category. Raw MCP responses can include private inputs and receipts.
    error = None
    if isinstance(result, dict):
        for part in result.get("content") or []:
            if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                continue
            try:
                receipt = json.loads(part["text"])
            except ValueError:
                continue
            if isinstance(receipt, dict) and receipt.get("ok") is False:
                failed, error = True, receipt.get("error")
                break
    if failed:
        message = "工具调用未成功"
        if error == "invalid_task_arguments":
            message = "创建任务的参数不符合要求"
        elif error == "native_task_context_unavailable":
            message = "无法核验任务关联的消息"
        return {"ok": False, "message": message}


class ToolProgress:
    def __init__(self, matrix, event, run_id, *, defer=False, stream_answer=False, project=None, output=None):
        self.project = project
        self.matrix, self.event, self.run_id = matrix, event, run_id
        self.private_check = bool(event.get("leader_check")) or private_inspection(event)
        self.calls = {}
        self.files = FileActivity() if FileActivity else None
        self.subagents = {}
        self.child_slots = {}
        self.live_children = {}
        self.supplements = []
        self.acknowledgements = {}
        self.group_supplements = {}
        self.native_intro_closed = set()
        self.text_streams = {}
        self.stream_answer = stream_answer
        self.preview_sent = False
        # An automatic reply can end silently. Keep only the latest card per
        # item up to the point where this turn has a visible result.
        self.pending = {} if defer else None
        self.leader_intake = bool(event.get("leader_intake"))
        self.digest = ((event.get("_task_protocol_meta") or {}).get("teamharness_coordination", {})
                       .get("kind") == "assistant_digest")
        self.background = self.leader_intake or self.digest
        watch = getattr(self.files, 'watch_output', None)
        self.output_changes = watch(output) if watch and output and not self.background and not self.private_check else None

    def note_subagent(self, thread, parent):
        identity, nickname = thread.get("id"), thread.get("agentNickname")
        if thread.get("parentThreadId") != parent or not isinstance(identity, str) or not identity:
            return
        if isinstance(nickname, str) and nickname.strip():
            self.subagents.setdefault(identity, {})["name"] = progress_text(nickname.strip())[:48]

    def load_subagent_names(self, client, parent, item):
        if self.background:
            return
        for identity in (item.get("receiverThreadIds") or [])[:8]:
            if not isinstance(identity, str) or not identity or self.subagents.get(identity, {}).get("name"):
                continue
            try:
                thread = client.request("thread/read", {"threadId": identity, "includeTurns": False},
                                        timeout=0.5).get("thread", {})
            except (TimeoutError, RuntimeError, OSError):
                continue
            if thread.get("id") == identity:
                self.note_subagent(thread, parent)

    def _subagent_details(self, item):
        receivers = item.get("receiverThreadIds") or []
        states = item.get("agentsStates") or {}
        prompt = item.get("prompt")
        task = ""
        if item.get("tool") in {"spawnAgent", "sendInput"} and isinstance(prompt, str):
            task = next((line.strip() for line in progress_text(prompt).splitlines() if line.strip()), "")[:120]
        rows = []
        for identity in (receivers or list(states))[:8]:
            agent = self.subagents.get(identity, {}).copy()
            if task and item.get("status") == "completed":
                self.subagents.setdefault(identity, {})["task"] = task
            if task:
                agent["task"] = task
            state = (states.get(identity) or {}).get("status")
            if state in COLLAB_STATUSES:
                agent["status"] = state
            if agent:
                rows.append(agent)
        names = [agent["name"] for agent in rows if "name" in agent]
        title = "、".join(names)
        if len(receivers) <= 1:
            title = " · ".join(filter(None, (title, rows[0].get("task") if rows else task)))
        arguments = {"agent_count": len(receivers)} if receivers else {}
        if title:
            arguments["target"] = title
        statuses = [state["status"] for state in states.values() if state and state.get("status") in COLLAB_STATUSES]
        result = {"agent_statuses": statuses} if statuses else {}
        if any("name" in row or "task" in row for row in rows):
            result["agents"] = rows
        return arguments, result or None

    def refresh_children(self, client, parent):
        # A child can finish without the parent calling wait_agent.
        for identity, (call, child) in list(self.live_children.items())[:8]:
            try:
                thread = client.request("thread/read", {"threadId": identity, "includeTurns": True},
                                        timeout=0.5).get("thread", {})
            except (TimeoutError, RuntimeError, OSError):
                continue
            if thread.get("id") != identity or thread.get("parentThreadId") != parent:
                continue
            turns = thread.get("turns") or []
            state = turns[-1].get("status") if turns else None
            if state not in {"completed", "failed", "interrupted"}:
                continue
            self.note_subagent(thread, parent)
            child["name"] = self.subagents.get(identity, {}).get("name", child["name"])
            child["status"] = "stopped" if state == "interrupted" else state
            content = call["child_content"]
            self._publish(("tool", call["item"]["id"]), {**content, "m.new_content": content,
                "m.relates_to": {"rel_type": "m.replace", "event_id": call["event_id"]}},
                f"codex:{self.run_id}:child:{child['id']}:{state}")

    def _publish(self, key, content, transaction):
        if self.private_check:
            return None
        if self.pending is not None:
            self.pending[key] = (content, transaction)
            return None
        return self.matrix.send_content(self.event["room_id"], content, transaction)

    def _run(self, blocks, supplement):
        run = {"version": "1", "run_id": self.run_id, "blocks": blocks}
        if supplement:
            run["supplement_event_id"] = supplement
        return run

    def continue_after(self, event_id, *, received_ns=None, awaiting_confirmation=False):
        self.supplements.append((time.monotonic_ns() if received_ns is None else received_ns, event_id))
        if awaiting_confirmation:
            self.group_supplements[event_id] = (None, "")

    def confirm_supplement(self, event_id, *, accepted):
        if event_id not in self.group_supplements:
            return
        _, text = self.group_supplements[event_id]
        self.group_supplements[event_id] = (accepted, "")
        if accepted and text:
            self._publish_supplement_comment(event_id, text)

    def _publish_supplement_comment(self, event_id, text):
        if event_id not in self.acknowledgements:
            self.acknowledgements[event_id] = self._send_ack(event_id, text, agent_progress=True)

    def publish_feedback(self, event_id, text):
        if text and not self.background and event_id not in self.acknowledgements:
            self.acknowledgements[event_id] = self._send_ack(event_id, progress_text(text))

    def _supplement_at(self, observed_ns):
        return next((event_id for cutoff, event_id in reversed(self.supplements) if cutoff <= observed_ns), None)

    def _text_stream(self, kind, supplement):
        return {"kind": kind, "supplement": supplement, "parts": {}, "due_ns": None,
                "revision": 0, "event_id": None, "last_body": ""}

    def _reasoning_visible(self):
        # Unaddressed group turns may end silently. Wait for a public reply or tool.
        return self.pending is None and not self.digest and (
            not self.leader_intake or self.preview_sent or any(c.get("event_id") for c in self.calls.values()))

    def note_reasoning(self, identity, *, received_ns=None):
        if not isinstance(identity, str) or not identity or not self._reasoning_visible():
            return
        observed_ns = time.monotonic_ns() if received_ns is None else received_ns
        stream = self.text_streams.get(identity)
        if stream is None:
            stream = self.text_streams[identity] = self._text_stream("summary", self._supplement_at(observed_ns))
            stream["due_ns"] = observed_ns + FIRST_TEXT_FLUSH_NS
            stream["activity_start_ns"] = observed_ns
        if "activity_start_ns" in stream and not stream["parts"]:
            stream["activity_pending"] = True

    def add_text_delta(self, method, params, *, received_ns=None):
        if self.pending is not None:
            return
        identity, delta = params.get("itemId"), params.get("delta")
        if not isinstance(identity, str) or not isinstance(delta, str) or not delta:
            return
        observed_ns = time.monotonic_ns() if received_ns is None else received_ns
        if method == "item/reasoning/summaryTextDelta" and self._reasoning_visible():
            section = params.get("summaryIndex")
            if not isinstance(section, int) or section < 0:
                return
            stream = self.text_streams.setdefault(identity,
                self._text_stream("summary", self._supplement_at(observed_ns)))
            # The activity timer must not delay the first public summary.
            if not stream["parts"] and stream["due_ns"] is not None:
                stream["due_ns"] = min(stream["due_ns"], observed_ns + FIRST_TEXT_FLUSH_NS)
        elif method == "item/agentMessage/delta" and (stream := self.text_streams.get(identity)):
            section = 0
        else:
            return
        stream["parts"][section] = stream["parts"].get(section, "") + delta
        if stream["due_ns"] is None:
            stream["due_ns"] = observed_ns + (FIRST_ANSWER_FLUSH_NS if stream["kind"] == "answer" else FIRST_TEXT_FLUSH_NS)

    def _publish_text(self, identity, stream, body, *, final=False, activity_only=False):
        if not body.strip():
            return
        preview = stream["kind"] == "answer"
        block = {"type": "text", "text": body} if preview else {"type": "thinking", "content": body}
        if activity_only:
            block["activity_only"] = True
        content = {"msgtype": "m.notice", "body": body, "org.agentteams.progress_only": True,
                   "m.mentions": {"user_ids": []}, "org.agentteams.run": self._run([block], stream["supplement"])}
        if preview:
            content.update({"org.agentteams.answer_preview": True, "org.agentteams.streaming": True})
            # Only native segments joined by final_answer belong to the same body.
            # Early acknowledgements and optional Leader replies are replaceable.
            if stream.get("answer_segment"):
                content["org.agentteams.answer_segment"] = True
        elif not final:
            content["org.agentteams.streaming"] = True
        transaction = f"codex:{self.event['event_id']}:{self.run_id}:{stream['kind']}:{identity}"
        if stream["event_id"]:
            content = {**content, "m.new_content": content,
                       "m.relates_to": {"rel_type": "m.replace", "event_id": stream["event_id"]}}
            transaction += ":final" if final else f":{stream['revision']}"
        event_id = self._publish((stream["kind"], identity), content, transaction)
        if preview and event_id:
            self.preview_sent = True
        if not stream["event_id"]:
            stream["event_id"] = event_id
        stream["revision"] += 1
        stream["last_body"] = body

    def _stream_body(self, stream, text=None):
        body = text or "\n\n".join(value for _, value in sorted(stream["parts"].items()))
        if stream["kind"] == "answer" and (self.leader_intake or "PUBLIC_REPLY".startswith(body.strip())
                                           or body.strip().partition("\n")[0].strip() == "PUBLIC_REPLY"):
            # Native final answers can stream without a delivery marker.
            # Untyped items could still be pre-tool narration.
            from leader_room_input import leader_result
            body = ("" if "PUBLIC_REPLY".startswith(body.strip()) else
                    leader_result(body, allow_unmarked=stream["native_final"]))
        body = progress_text(body)
        if stream["kind"] == "answer" and (
            "NO_REPLY".startswith(body.strip()) or body.lstrip().startswith("NO_REPLY")
        ):
            return ""
        return body

    def flush_text(self, *, now_ns=None):
        now_ns = time.monotonic_ns() if now_ns is None else now_ns
        for identity, stream in self.text_streams.items():
            due = stream["due_ns"]
            if due is None or now_ns < due:
                continue
            first_answer = stream["kind"] == "answer" and not stream["event_id"]
            stream["due_ns"] = now_ns + (FIRST_TEXT_FLUSH_NS if first_answer else TEXT_FLUSH_NS)
            activity_only = "activity_start_ns" in stream and not stream["parts"]
            if activity_only:
                if not stream.pop("activity_pending", False):
                    continue
                elapsed = (now_ns - stream["activity_start_ns"]) // 1_000_000_000
                body = f"正在推理 · {elapsed} 秒" if stream["event_id"] else "正在推理…"
            else:
                body = self._stream_body(stream)
            if not body or body == stream["last_body"]:
                if not stream["event_id"]:
                    stream["due_ns"] = None
                continue
            self._publish_text(identity, stream, body, activity_only=activity_only)
        deadlines = [stream["due_ns"] for stream in self.text_streams.values() if stream["due_ns"] is not None]
        return min(1, max(0.01, (min(deadlines) - now_ns) / 1_000_000_000)) if deadlines else 1

    def _send_ack(self, event_id, text, previous=None, *, agent_progress=False):
        run = self._run([{"type": "text", "text": text}], event_id)
        run["supplement_ack"] = True
        if agent_progress:
            run["supplement_progress"] = True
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

    def preview(self, text):
        self._publish_text("final", self._text_stream("answer", None), progress_text(text))

    def _finish_reasoning(self, identity, stream, summary="", kind="quiet"):
        if not summary and stream["parts"]:
            summary = self._stream_body(stream)
        activity_only = not summary and kind in {"completed", "quiet"}
        if not summary and stream["event_id"]:
            summary = {"completed": "推理已结束", "quiet": "推理已结束", "cancelled": "推理已停止", "failed": "推理已中断"}[kind]
        self._publish_text(identity, stream, summary, final=True, activity_only=activity_only)

    def finish(self, kind, *, silent=False, answer=""):
        # Only verified task actions notify the room, never inspection telemetry.
        if self.private_check:
            return
        # Interrupted turns may have no item/completed notification.
        for identity, stream in list(self.text_streams.items()):
            if stream["kind"] == "summary":
                del self.text_streams[identity]
                if stream["event_id"]:
                    self._finish_reasoning(identity, stream, kind=kind)
        for identity, call in self.calls.items():
            item_type = call["item"].get("type")
            if item_type in {"contextCompaction", "collabAgentToolCall"} and not call.get("settled"):
                self.update("item/completed", {"type": item_type, "id": identity, "status": "failed"})
        if silent and not self.leader_intake:
            return
        if self.leader_intake and self.stream_answer and kind in {"completed", "quiet"} and not silent and not self.preview_sent and answer:
            # Short or untyped answers may settle before the first flush.
            # Preview the confirmed answer before the native snapshot and durable send.
            self.preview(answer)
        if self.background:
            # A durable reply closes the run. Otherwise close any visible progress here.
            if kind in {"completed", "quiet"} and not silent:
                return
            if not self.preview_sent and not any(call.get("event_id") for call in self.calls.values()):
                return
        for content, transaction in (self.pending or {}).values():
            self.matrix.send_content(self.event["room_id"], content, transaction)
        text = {"completed": "已完成", "quiet": "本轮已结束", "cancelled": "本轮已停止", "failed": "本轮执行已中断，请核查失败记录"}[kind]
        supplement = self.supplements[-1][1] if self.supplements else None
        self.matrix.send_content(self.event["room_id"], {
            "msgtype": "m.notice", "body": text, "org.agentteams.progress_only": True,
            "org.agentteams.run": self._run([{"type": "end", "kind": kind, "title": text}], supplement),
        }, f"codex:{self.event['event_id']}:{self.run_id}:end:{kind}")

    def update(self, method, item, *, received_ns=None):
        kind, identity = item.get('type'), item.get('id')
        # Use the native notification time even when the reader queued events
        # while waiting for the steer RPC or a Matrix send.
        observed_ns = time.monotonic_ns() if received_ns is None else received_ns
        supplement = self._supplement_at(observed_ns)
        if identity and kind == "agentMessage":
            if (method == "item/started" and self.stream_answer and self.pending is None
                    and (not self.background or self.leader_intake) and item.get("phase") in (None, "final_answer")):
                self.text_streams[identity] = {**self._text_stream("answer", supplement),
                                               "native_final": item.get("phase") == "final_answer",
                                               "answer_segment": not self.leader_intake}
            elif method == "item/completed":
                stream = self.text_streams.pop(identity, None)
                # Flush even before the first timer, but never preview a synthetic
                # task receipt. It has start/completion events without text deltas.
                if stream and stream["parts"] and item.get("phase") != "commentary":
                    body = self._stream_body(stream, item.get("text"))
                    if body and body != stream["last_body"]:
                        self._publish_text(identity, stream, body, final=True)
                elif self.leader_intake and self.stream_answer and self.pending is None and not self.preview_sent:
                    from leader_room_input import leader_result
                    public = leader_result(item.get("text") or "")
                    if public != "NO_REPLY":
                        self._publish_text(identity, stream or self._text_stream("answer", supplement), progress_text(public))
        if identity and kind == "reasoning" and method == "item/completed":
            stream = self.text_streams.pop(identity, None)
            if self.background and not stream:
                return
            text = "" if self.background and not stream["parts"] else progress_text("\n\n".join(item.get("summary") or []))
            self._finish_reasoning(identity, stream or self._text_stream("summary", supplement), text)
            return
        if (identity and kind == "agentMessage" and method == "item/completed"
                and item.get("phase") == "commentary" and supplement in self.group_supplements):
            accepted, queued = self.group_supplements[supplement]
            text = progress_text(item.get("text") or "")
            if text and text != "NO_REPLY" and not self.digest:
                if accepted is None and not queued:
                    self.group_supplements[supplement] = (None, text)
                elif accepted:
                    self._publish_supplement_comment(supplement, text)
            return
        if self.background and kind != "contextCompaction":
            if not (self.leader_intake and self.stream_answer and kind == "mcpToolCall" and identity):
                return
            # Only surface public operations, never arbitrary background tools or their arguments.
            if identity not in self.calls:
                create = (item.get("server") == "teamharness" and item.get("tool") == "task"
                          and (item.get("arguments") or {}).get("action") == "create")
                read = item.get("tool") == "issue_read" and (item.get("server") or "").startswith("github")
                if not (create or read):
                    return
        if identity and method == 'item/completed' and kind == 'agentMessage' and item.get('phase') == 'commentary':
            text = item.get('text', '')
            if text:
                if supplement and supplement not in self.native_intro_closed:
                    self.native_intro_closed.add(supplement)
                    self.acknowledgements[supplement] = self._send_ack(
                        supplement, progress_text(text), self.acknowledgements.get(supplement), agent_progress=True)
                    return
                content = {'msgtype': 'm.notice', 'body': progress_text(text),
                    'org.agentteams.progress_only': True, 'm.mentions': {'user_ids': []},
                    'org.agentteams.run': self._run([{'type': 'thinking', 'content': progress_text(text)}], supplement)}
                self._publish(("summary", identity), content,
                    f"codex:{self.event['event_id']}:{self.run_id}:summary:{identity}")
            return
        if kind not in {'commandExecution', 'mcpToolCall', 'fileChange', 'contextCompaction', 'collabAgentToolCall'} or not identity:
            return
        if kind == "collabAgentToolCall" and self.leader_intake:
            return
        if method not in {'item/started', 'item/completed'}:
            return
        now = int(time.time() * 1000)
        call = self.calls.setdefault(identity, {'item': {}, 'supplement': supplement})
        self.native_intro_closed.add(call['supplement'])
        if kind in {"contextCompaction", "collabAgentToolCall"}:
            if call.get("settled"):
                return
            call["settled"] = method == "item/completed"
        if kind == "contextCompaction":
            item = {"type": kind, "id": identity, "status": "failed" if item.get("error")
                    or item.get("status") == "failed" else "completed"}
        call['item'].update(item)
        item = call['item']
        if method == 'item/started':
            if 'started_at' in call:
                return
            call['started_at'] = now
            call['started_ns'] = observed_ns
        if kind == "contextCompaction":
            name, arguments, result = "context_compaction", {}, None
        elif kind == "collabAgentToolCall":
            name = COLLAB_TOOLS.get(item.get("tool"), "subagent")
            arguments, result = self._subagent_details(item)
        elif kind == 'commandExecution':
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
        if self.leader_intake and kind != "contextCompaction":
            if name == "teamharness.task":
                arguments = {"action": "create"}
            else:
                name, arguments = "读取 Issue", {}
            result = _leader_tool_result(result, failed)
            if result:
                status = "failed"
        block = {'type': 'tool_call', 'tool_name': name, 'tool_call_id': identity,
                 'arguments': bounded(arguments if isinstance(arguments, dict) else {'value': arguments}), 'status': status}
        if self.output_changes and kind in {'commandExecution', 'fileChange'}:
            if method == 'item/started':
                self.output_changes.start(identity, command=kind == 'commandExecution')
            else:
                changed = self.output_changes.finish(identity, succeeded=status == 'succeeded')
                if changed:
                    call['files'] = self.files.snapshots(changed, self.output_changes.root)
        if kind in {'commandExecution', 'fileChange'} and self.files and not self.leader_intake:
            if kind == 'fileChange' and method == 'item/started':
                changes = item.get('changes') or []
                targets = [entry.get('path') for entry in changes[:32] if isinstance(entry, dict)] if isinstance(changes, list) else []
                call['files'] = self.files.snapshots(targets, item.get('cwd') or self.project)
            files = call.get('files', [])
            if files:
                block['file_activity'] = files[0]
                if kind == 'fileChange' and call.get('event_id'):
                    block['arguments'] = {'path': files[0]['path']}
                if len(files) > 1:
                    block['additional_files'] = files[1:]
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
            if item.get('error') and not self.leader_intake and kind != "collabAgentToolCall":
                result = {'error': item['error'], 'result': result}
            if result is not None:
                block['result'] = bounded(result)
        body = f'Codex {kind}: {name} · {status}'
        content = {'msgtype': 'm.text', 'body': body, 'org.agentteams.progress_only': True,
                   'm.mentions': {'user_ids': []},
                   'm.relates_to': {'m.in_reply_to': {'event_id': self.event['event_id']}},
                   'org.agentteams.run': self._run([block], call['supplement'])}
        if kind == "collabAgentToolCall" and not self.background:
            receivers = item.get("receiverThreadIds") or list(item.get("agentsStates") or {})
            if name == "spawn_agent" and "slot" not in call:
                call["slot"] = 1 + sum("slot" in row for row in self.calls.values())
            children = []
            for receiver in (receivers or [None])[:8]:
                if receiver is None and name != "spawn_agent":
                    continue
                slot = call.get("slot") or self.child_slots.get(receiver)
                if not slot:
                    continue
                if receiver:
                    self.child_slots[receiver] = slot
                info = self.subagents.get(receiver, {})
                raw = ((item.get("agentsStates") or {}).get(receiver) or {}).get("status")
                state = {"completed": "completed", "errored": "failed", "notFound": "failed",
                         "interrupted": "stopped", "shutdown": "stopped"}.get(raw, "running")
                if status == "failed":
                    state = "failed"
                elif name == "spawn_agent" and status == "running":
                    state = "creating"
                child = {"id": f"child-{slot}", "name": info.get("name") or f"子智能体 {slot}",
                         "task": info.get("task") or arguments.get("target", ""), "status": state}
                children.append(child)
                if receiver and status == "succeeded":
                    if state == "running":
                        self.live_children[receiver] = (call, child)
                    else:
                        self.live_children.pop(receiver, None)
            if children:
                block["subagents"] = children
                call["child_content"] = content
        if call.get('event_id'):
            content = {**content, 'm.new_content': content,
                       'm.relates_to': {'rel_type': 'm.replace', 'event_id': call['event_id']}}
            if block.get('file_activity'):
                content.pop('org.agentteams.run', None)
        event_id = self._publish(("tool", identity), content,
            f"codex:{self.event['event_id']}:{self.run_id}:tool:{identity}:{method}")
        if not call.get('event_id') and event_id:
            call['event_id'] = event_id
