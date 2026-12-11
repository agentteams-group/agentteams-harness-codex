"""Durable Matrix ingress and Codex execution, using pinned AT transport assets."""

import json
import hashlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from importlib.util import find_spec
import os
import re
from pathlib import Path
import queue
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

from .client import Client, CodexError, collect_answer, completed_answer, final_answer
from .native_input import rollout_digest, checkpoint_rows_present, saved_message
from .input_barrier import InputBarrier, ENV as BARRIER_ENV
from .admission import Scope as NativeScope, ENV as SCOPE_ENV, COMMAND_ENV as ADMISSION_COMMAND_ENV, locked
from .managed_matrix import ManagedMatrix
from .tool_hook import require_hooks
from .tool_progress import ToolProgress, continuation_reply, run_id
from .config import managed_worker, mcp_config_lines, native_approval_policy, prepare, read_runtime, responses_gateway, sync_assigned_skills, _role
from .user_prompt import workspace_prompt_for_turn
from agentteams_prompt_origin import PromptInputs
from .protected_turn import ProtectedTurns
from .task_protocol import CONTEXT_ENV, prepare_turn, delivery_context, common
from .native_telemetry import trace_attributes, turn_config_args
from .mcp_approvals import automatic_native_response, automatic_response, is_tool_approval, decision as mcp_decision

try:
    from runtime_observability import event as trace_event
except ImportError:
    def trace_event(*args, **kwargs):
        pass  # Standalone packages can run without container logging.

# The transport and file helpers are consumed unchanged from a pinned AT
# commit. Runtime execution and Codex state belong to this repository.
from agentteams_receipts import Receipts, completed_turns
from runtime_feedback import supplement_feedback
from worker_runtime_config import WORKER_CONFIG_REFRESH_SECONDS, refresh_worker_snapshot
from matrix_channel import MatrixClient, matrix_events, matrix_transaction_id
try:
    from autonomous_checks import tracks_native_activity
except ModuleNotFoundError as error:
    if error.name != "autonomous_checks":
        raise

    def tracks_native_activity(target):
        return target

from task_recovery import RecoveryConflict, RecoveryUnavailable
from worker_matrix_delivery import confirm_bound
from worker_matrix_raw import publish_raw_saved
from worker_sessions import WorkerSessions
from matrix_bridge import (
    materialize_attachment,
    snapshot_outbox,
    changed_outbox_files,
    sync_output_paths,
    restore_output_paths,
    send_output_paths,
    runtime_matrix_context,
    runtime_agent_user_ids,
    reply_mention_user_ids,
    source_agent_reply_user_id,
    mc,
    manager_allowed_senders,
    discover_manager_rooms,
)

MAX_STANDALONE_ATTEMPTS = 4
SUPPLEMENT_FEEDBACK_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="supplement-feedback")


def actionable_events(payload, rooms, user_id, agents, allowed_senders=None):
    # Dedicated control events are not Matrix chat messages. Decode only this
    # known type through the authenticated coordination contract.
    payload = {**payload, "rooms": {**payload.get("rooms", {}), "join": {
        room_id: {**room, "timeline": {**room.get("timeline", {}), "events": [
            {**event, "type": "m.room.message"} if event.get("type") == "org.agentteams.coordination" else event
            for event in room.get("timeline", {}).get("events", [])]}}
        for room_id, room in payload.get("rooms", {}).get("join", {}).items()}}}
    events = matrix_events(payload, rooms, user_id, agents, allowed_senders)
    by_id = {event["event_id"]: event for event in events}
    content_by_id = {
        event.get("event_id"): event.get("content", {})
        for room in payload.get("rooms", {}).get("join", {}).values()
        for event in room.get("timeline", {}).get("events", [])
    }
    for event in events:
        content = content_by_id.get(event["event_id"], {})
        relation = content.get("m.relates_to")
        reply = relation.get("m.in_reply_to") if isinstance(relation, dict) else None
        target = reply.get("event_id") if isinstance(reply, dict) else None
        if isinstance(target, str) and target.startswith("$"):
            event["reply_to"] = target
        control = content.get("com.agentteams.control")
        if control is not None:
            event["execution_control"] = control
    # TeamHarness uses an authenticated same-agent event to continue Project
    # Work in a task room. Ordinary self messages must remain suppressed.
    for room_id, room in payload.get("rooms", {}).get("join", {}).items():
        if room_id not in rooms:
            continue
        for event in room.get("timeline", {}).get("events", []):
            content = event.get("content", {})
            if event.get("event_id") in by_id and isinstance(content.get("com.agentteams.answer"), dict):
                from runtime_hitl import attention_answer
                if not attention_answer(content):
                    by_id[event["event_id"]]["answer"] = content["com.agentteams.answer"]
                else:
                    by_id[event["event_id"]].pop("answer", None)
            trigger = content.get("m.teamharness.trigger", {})
            if (
                event.get("type") == "m.room.message"
                and event.get("sender") == user_id
                and content.get("msgtype") == "m.text"
                and event.get("event_id")
                and content.get("body")
                and not event.get("unsigned", {}).get("redacted_because")
                and trigger.get("type") == "PROJECT_REQUESTED"
                and trigger.get("kind") == "self_cross_session"
                and trigger.get("agentId") == user_id
                and trigger.get("targetRoomId") == room_id
                and trigger.get("targetSession") == f"matrix:{room_id}"
                and trigger.get("sourceSession") != trigger.get("targetSession")
            ):
                events.append(
                    {
                        "room_id": room_id,
                        "event_id": event["event_id"],
                        "sender": user_id,
                        "body": content["body"],
                        "kind": "text",
                    }
                )
    return events


class Journal:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.data = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"version": 1, "cursor": "", "rooms": {}, "events": {}}
        )
        if self.data.get("version") != 1:
            raise ValueError("unsupported Codex bridge journal version")

    def save(self):
        with self.lock:
            temporary = self.path.with_suffix(".tmp")
            with temporary.open("w") as stream:
                stream.write(json.dumps(self.data, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX")
            if prefix:
                mc(
                    "cp",
                    str(self.path),
                    f"{prefix}/agents/{os.environ['AGENTTEAMS_WORKER_NAME']}/runtime/{self.path.name}",
                )

    def ingest(self, events, cursor, completed=()):
        with self.lock:
            for room, event_id in completed:
                record = self.data["events"].get(event_id)
                if record and record["event"]["room_id"] == room:
                    record["status"] = "completed"
            for event in events:
                self.data["events"].setdefault(
                    event["event_id"], {"event": event, "status": "queued"}
                )
            self.data["cursor"] = cursor
            self.save()


def snapshot_codex(home, destination):
    """Snapshot native history and consistent SQLite backups, excluding auth."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        if (home / "sessions").exists():
            def copy_session(source, target):
                if Path(source).suffix != ".jsonl":
                    return shutil.copyfile(source, target)
                # Another running session can be appending. Persist complete
                # native rows only so resume never loads a torn JSON record.
                content = Path(source).read_bytes()
                Path(target).write_bytes(content[:content.rfind(b"\n") + 1])
                return target
            shutil.copytree(home / "sessions", root / "sessions", copy_function=copy_session)
        for database in home.glob("*.sqlite"):
            with (
                closing(sqlite3.connect(database)) as source,
                closing(sqlite3.connect(root / database.name)) as target,
            ):
                source.backup(target)
        temporary = destination.with_suffix(".tmp")
        with tarfile.open(temporary, "w:gz") as archive:
            for child in root.iterdir():
                archive.add(child, arcname=child.name)
        temporary.replace(destination)


def persist_native_state(home, archive):
    # The native admission subprocess and all room turns upload the same
    # archive. Hold one interprocess lock until the upload finishes.
    with locked(archive):
        snapshot_codex(home, archive)
        prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX")
        if prefix:
            mc("cp", str(archive), f"{prefix}/agents/{os.environ['AGENTTEAMS_WORKER_NAME']}/runtime/{archive.name}")


def restore_codex(archive, home):
    if not archive.exists():
        return
    with tarfile.open(archive, "r:gz") as source:
        for item in source.getmembers():
            path = Path(item.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not (item.isfile() or item.isdir())
            ):
                raise ValueError("unsafe Codex state archive")
            if path.parts[0] != "sessions" and not (
                len(path.parts) == 1 and path.suffix == ".sqlite"
            ):
                raise ValueError("unexpected file in Codex state archive")
        # Debian's Python 3.11.2 predates the extractall(filter=...) API.
        # Every path and member type is validated above before extracting.
        source.extractall(home)


def task_thread(home, recovery, task, work):
    sessions = WorkerSessions("codex", recovery=recovery)
    view = sessions.load(work)
    execution = task["execution"]
    if (view["generation"] != execution["generation"] or view["instance_id"] != execution["instance_id"]
            or view["checkpoint_digest"] != recovery.digest(execution.get("checkpoint"))):
        raise RecoveryConflict("Task changed before Codex thread selection")
    ref = (view.get("cache") or {}).get("native_ref")
    return (ref if sessions.usable(view, ref, rollout_digest(home, ref)) else None), view


def supplement_text(event_id, body):
    return (
        f"[Matrix {event_id}]\n"
        "This is a supplement to the current request. "
        "Keep earlier requirements unless the user explicitly changes or withdraws them. "
        "If the supplement changes what you will do next, post a brief public commentary update before continuing. "
        "Address the original request and all applicable supplements in one final response. "
        "Use separate sections for distinct deliverables.\n\n"
        f"{body}"
    )


class Bridge:
    def __init__(self):
        self.name = os.environ["AGENTTEAMS_WORKER_NAME"]
        self.runtime_path = Path(os.environ["TEAMHARNESS_RUNTIME_CONFIG"])
        self.workspace = Path(os.environ["TEAMHARNESS_WORKSPACE"])
        self.home = Path(os.environ["CODEX_HOME"])
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.home.mkdir(parents=True, exist_ok=True)
        self.plugin = Path(
            os.getenv("AGENTTEAMS_PLUGIN_DIR", "/opt/agentteams/plugins/teamharness")
        )
        self.journal = Journal(self.runtime_path.parent / "codex-bridge-state.json")
        restore_codex(self.runtime_path.parent / "codex-state.tar.gz", self.home)
        self.stop = threading.Event()
        self.room_turns = {}
        self.config_lock = threading.RLock()
        self.last_sync = 0
        self.reported_ready = False
        self.config = read_runtime(self.runtime_path)
        self.prompt_inputs = PromptInputs()
        self.protected_turns = ProtectedTurns(self.home, self.workspace)
        self.refresh_context()
        self.managed = ManagedMatrix(self, actionable_events) if managed_worker() else None
        self.manager_receipts = (Receipts(self.home.parent)
            if self.config.get("member", {}).get("role") == "manager" else None)
        self.manager_receipt_wake = threading.Event() if self.manager_receipts else None
        self.scan_ready = threading.Event()
        self.handoff_scanned = False

    def deliver_task(self, recovery, task_id, team, room, execution, text):
        def bind(cp):
            actual = recovery.checkpoint(task_id, team, cp)["execution"]
            confirm_bound(actual, execution, "codex", cp)
        identity = run_id({'recovery': {'team_id': team, 'task_id': task_id, 'generation': execution['generation']}})
        content = {"org.agentteams.progress_only": True, "org.agentteams.run_id": identity}
        task = recovery.current(task_id, team)
        if task and task.get("task_plan_id") and task.get("submission_id") and task.get("status") in {"submitted", "completed"}:
            # Present the saved business result in the same run as its tools.
            # The durable delivery body and its receipt remain unchanged.
            content["org.agentteams.run"] = {"version": "1", "run_id": identity,
                                              "blocks": [{"type": "text", "text": text}]}
        return publish_raw_saved(self.matrix, room, text, execution["checkpoint"], self.user_id, bind,
            content=content, legacy_transaction_id=matrix_transaction_id)

    def finish_task_delivery(self, client, event, record, scope, thread_id):
        """Publish the business result, then inject confirmed outgoing facts; no model turn."""
        identity = event.get('recovery')
        if not identity:
            return
        frame = json.loads(scope.path.read_text())
        outgoing = frame.get('outgoing')
        if not outgoing:
            return
        from task_recovery import Recovery
        recovery = Recovery(device_delivery=True)
        task_id, team = identity['task_id'], identity['team_id']
        key = event['event_id']
        self.journal.data.setdefault('handoff_context', {}).setdefault(key, {
            'outgoing': outgoing, 'thread_id': thread_id, 'scope_file': str(scope.path),
            'observed': frame.get('observed', {})})
        self.journal.save()
        self.persist_codex()
        saved, answer = recovery.prepare_reply(task_id, team, scope.reply())
        cp = saved['execution']['checkpoint']
        message_id = cp.get('reply_event')
        if cp.get('delivery') != 'delivered':
            record['reply_txn'] = cp['reply_txn']
            self.journal.save()
            message_id = self.deliver_task(recovery, task_id, team, event['room_id'], saved['execution'], answer)
            recovery.delivered(task_id, team, message_id)
        record['task_result_delivered'] = message_id
        self.journal.save()
        native = common(self.plugin, 'task_native')
        receipts = native.dispatched_receipts(outgoing, self.user_id, native.controller_json, wait_for_send=True)
        self.inject_handoff_context(client, key, receipts)

    def inject_handoff_context(self, client, key, receipts):
        pending = self.journal.data['handoff_context'][key]
        thread_id = pending['thread_id']
        for receipt in receipts:
            text = receipt['fact']
            digest = saved_message(self.home, thread_id, 'developer', text)
            if not digest:
                client.request('thread/inject_items', {'threadId': thread_id, 'items': [
                    {'type': 'message', 'role': 'developer', 'content': [{'type': 'input_text', 'text': text}]}]})
                for _ in range(40):
                    digest = saved_message(self.home, thread_id, 'developer', text)
                    if digest:
                        break
                    time.sleep(.05)
                if not digest:
                    raise RecoveryUnavailable('Codex did not persist the confirmed handoff fact')
            pending['observed'][receipt['receiptId']] = {'threadId': thread_id, 'rows': [digest]}
        if receipts:
            # Persist native bytes before acknowledging injection, including
            # deferred receipts that arrive after the business Task completes.
            self.persist_codex(include_workspace=False)
            path = Path(pending['scope_file'])
            if path.exists():
                from .admission import write, locked
                with locked(path):
                    frame = json.loads(path.read_text())
                    frame['observed'] = pending['observed']
                    frame['dispatch_receipts'] = receipts
                    write(path, frame)
        outgoing = pending['outgoing']
        expected = {item['eventId'] for item in outgoing.get('assignments', []) if item.get('status') == 'queued' and item.get('eventId')}
        notice = outgoing.get('notification') or {}
        if notice.get('status') == 'queued' and notice.get('eventId'):
            expected.add(notice['eventId'])
        seen = set()
        for identity, row in pending['observed'].items():
            try:
                value = json.loads(identity)
            except (TypeError, ValueError):
                continue
            if (isinstance(value, list) and len(value) == 3 and value[0] == 'dispatch'
                    and checkpoint_rows_present(self.home, row['threadId'], row['rows'])):
                seen.add(value[1])
        if expected.issubset(seen):
            del self.journal.data['handoff_context'][key]
        self.journal.save()

    def flush_handoff_context(self, busy_rooms=()):
        for key, pending in list(self.journal.data.get('handoff_context', {}).items()):
            if self.journal.data['events'].get(key, {}).get('event', {}).get('room_id') in busy_rooms:
                continue
            try:
                native = common(self.plugin, 'task_native')
                receipts = native.dispatched_receipts(pending['outgoing'], self.user_id, native.controller_json)
                if not receipts:
                    continue
                environment = {**os.environ, 'CODEX_GATEWAY_KEY': self.config.get('desired', {}).get('model', {}).get('gatewayKey', ''),
                               CONTEXT_ENV: json.dumps({'role': _role(self.config), 'sourceEvent': key, 'sources': []})}
                with self.native_client(self.workspace, environment) as client:
                    client.request('thread/resume', {'threadId': pending['thread_id']})
                    self.inject_handoff_context(client, key, receipts)
            except Exception as error:
                trace_event('task.handoff_context_pending', error_type=type(error).__name__)

    def recover_denied_tool(self, recovery, task, team):
        operation = ((task.get("execution") or {}).get("checkpoint") or {}).get("operation") or {}
        if operation.get("state") != "started":
            return False
        expected = json.loads(operation.get("evidence") or "[]")
        if not expected:
            return False
        for path in (self.home / "agentteams-native").glob("*.json"):
            frame = json.loads(path.read_text())
            identity = (frame.get("recovery") or {}).get("identity") or {}
            if identity.get("task_id") != task["task_id"] or identity.get("team_id") != team:
                continue
            denied = frame.get("denied_tools") or {}
            if not all(all(denied.get(call["id"], {}).get(key) == call.get(key)
                           for key in ("id", "name", "arguments_sha256")) for call in expected):
                continue
            current = {**identity, **{key: task["execution"][key] for key in ("instance_id", "generation", "process_id")}}
            recovery.finish_tools(current, operation["id"], [
                {"id": call["id"], "status": "error", "content": {
                    "stage": "PreToolUse", "executed": False, "error": denied[call["id"]]["error"]}}
                for call in expected])
            return True
        return False

    def report_unverified_task(self, task, team):
        if task["status"] != "in_progress" or not task.get("task_plan_id"):
            return False
        operation = (task["execution"].get("checkpoint") or {}).get("operation") or {}
        if operation.get("state") != "started":
            return False
        names = ", ".join(call["name"] for call in json.loads(operation.get("evidence") or "[]"))
        summary = f"The outcome of {names or 'a prior tool call'} requires verification before the work can continue."
        task_id = task["task_id"]
        result = common(self.plugin, "task_cli").run({
            "action": "submit", "taskId": task_id, "team": team, "status": "BLOCKED", "summary": summary,
        })
        receipt = common(self.plugin, "task_receipt").task_receipt(result, task_id, "submit")
        if receipt is None or result["task"].get("resultStatus") != "BLOCKED":
            return False
        trace_event("task.recovery.blocker_submitted", team_id=team, task_id=task_id,
                    operation_id=operation["id"], generation=task["execution"]["generation"])
        return True

    def recover_tasks(self, only_task=None, busy_rooms=()):
        from task_recovery import Recovery, enabled
        if not enabled() or self.config.get("member", {}).get("role") == "manager":
            return
        from worker_matrix_state import WorkerMatrix
        recovery = Recovery(device_delivery=True)
        WorkerMatrix("codex", recovery=recovery).start()
        snapshot = recovery.discover()
        for entry in snapshot["tasks"]:
            task_id, team = entry["task"]["task_id"], entry["team_id"]
            if (only_task is not None and task_id != only_task) or entry["task"].get("room_id") in busy_rooms:
                continue
            try:
                claimed = recovery.claim(snapshot, entry)
            except RecoveryConflict:
                continue  # A changed assignment must not block an unrelated Task.
            from runtime_control import retired_task_runs, retired_run_delivered
            for ending in retired_task_runs(team, claimed['task'], recovery.process):
                ending_event = self.matrix.send_content(ending['room_id'], ending['content'], ending['transaction'])
                retired_run_delivered(recovery.process, ending['transaction'], ending_event)
            task = claimed["task"]
            execution = task["execution"]
            if execution["state"] == "needs_verification":
                if self.recover_denied_tool(recovery, task, team):
                    continue
                if self.report_unverified_task(task, team):
                    continue
                trace_event("task.recovery.verify", team_id=team, task_id=task_id, generation=execution["generation"])
                continue
            cp = execution.get("checkpoint") or {}
            room = task.get("room_id")
            if not room:
                raise ValueError("Recoverable Task has no Matrix room")
            if cp.get("delivery") == "pending":
                try:
                    event_id = self.deliver_task(recovery, task_id, team, room, execution, claimed["saved_result"])
                except (RecoveryConflict, RecoveryUnavailable) as error:
                    trace_event("task.delivery_pending", task_id=task_id, error_type=type(error).__name__)
                    continue
                recovery.delivered(task_id, team, event_id)
                task = recovery.current(task_id, team)
                if task is None:
                    continue
                execution = task["execution"]
                cp = execution.get("checkpoint") or {}
            if task["status"] == "submitted":
                continue
            key = team + "/" + task_id
            event_id = "recovery:" + key + ":" + str(execution["generation"])
            task = {**task, "team_id": team, "spec": claimed["spec"]}
            event = {"event_id": event_id, "room_id": room, "sender": self.user_id,
                     "kind": "text", "body": recovery.resume_text(task),
                     "session_source_event_ids": [],
                     "coordination_session": "recovery:" + key,
                     "recovery": {"task_id": task_id, "team_id": team, "thread_id": None, "spec": claimed["spec"],
                                  **{k: execution[k] for k in ("instance_id", "generation", "process_id")}}}
            if task.get("task_plan_id"):
                event["_task_protocol_meta"] = {"agent_matrix_user_id": self.user_id, "teamharness_coordination": {
                    "kind": "task_assigned", "task_id": task_id, "main_task_id": task.get("main_task_id", ""),
                    "project_id": task.get("project_id", ""), "delivery_id": task.get("notifyTxn")}}
            # Supersede only the same Task's local admission. Other Matrix
            # backlog stays queued and its cursor is never reset.
            for old_id, old in list(self.journal.data["events"].items()):
                source = old["event"]
                prior = source.get("recovery", {})
                if source.get("room_id") != room:
                    continue
                if (source.get("coordination_session", "").startswith("coordination-task:" + task_id + ":")
                        or (prior.get("task_id") == task_id and prior.get("team_id") == team)):
                    event["session_source_event_ids"].extend(
                        source_id for source_id in source.get("session_source_event_ids", [old_id])
                        if source_id.startswith("$"))
                    if old_id != event_id and not source.get("shared_key"):
                        old["status"] = "superseded"
            event["session_source_event_ids"] = list(dict.fromkeys(event["session_source_event_ids"]))
            self.journal.ingest([event], self.journal.data["cursor"])

    def refresh_context(self):
        self.user_id, self.rooms = runtime_matrix_context(
            self.runtime_path, self.name, os.environ["AGENTTEAMS_MATRIX_DOMAIN"]
        )
        self.agent_ids = runtime_agent_user_ids(self.runtime_path)
        if not self.rooms:
            raise ValueError("runtime.yaml has no Matrix rooms")
        if managed_worker():
            channel = self.config["matrix"]
            self.matrix = MatrixClient(channel["transport"]["homeserver"], channel["accessToken"])
            with self.config_lock:
                prepare(self.config, self.home, self.workspace, self.plugin)
        else:
            self.matrix = MatrixClient(os.environ["AGENTTEAMS_MATRIX_URL"], os.environ["AGENTTEAMS_WORKER_MATRIX_TOKEN"])
            sync_assigned_skills(self.config, self.home, self.plugin)

    def watch_runtime_config(self):
        prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX")
        if not prefix:
            return

        def validate(candidate):
            config = read_runtime(candidate)
            _role(config)
            mcp_config_lines(config)
            _, rooms = runtime_matrix_context(candidate, self.name, os.environ["AGENTTEAMS_MATRIX_DOMAIN"])
            if not rooms:
                raise ValueError("runtime.yaml has no Matrix rooms")
            return config

        while not self.stop.is_set():
            try:
                with self.config_lock:
                    changed = refresh_worker_snapshot(self.runtime_path, prefix, self.name, validate)
                    if changed is not None:
                        self.config = changed
                        self.refresh_context()
                        trace_event("runtime.config_refreshed", generation=changed.get("metadata", {}).get("generation"))
                    else:
                        warnings = self.home / "skill-warnings.json"
                        if warnings.is_file() and json.loads(warnings.read_text()):
                            sync_assigned_skills(self.config, self.home, self.plugin)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, yaml.YAMLError) as error:
                trace_event("runtime.config_refresh_failed", error_type=type(error).__name__)
            self.stop.wait(WORKER_CONFIG_REFRESH_SECONDS)

    def persist_codex(self, *, include_workspace=True):
        prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX")
        if prefix and include_workspace:
            mc(
                "mirror",
                str(self.workspace) + "/",
                f"{prefix}/agents/{self.name}/workspace/",
                "--overwrite",
            )
            self.journal.data["workspace_has_files"] = any(
                path.is_file() for path in self.workspace.rglob("*")
            )
        path = self.runtime_path.parent / "codex-state.tar.gz"
        persist_native_state(self.home, path)

    def checkpoint_refreshed_input(self, record, frame):
        self.persist_codex(include_workspace=False)
        record["native_task_context"] = frame
        self.journal.save()

    def checkpoint_input(self, client, thread_id, turn_id, record):
        if record.get("input_checkpointed"):
            return
        try:
            thread = client.request("thread/read", {"threadId": thread_id, "includeTurns": True})["thread"]
            if not any(turn.get("id") == turn_id and any(item.get("type") == "userMessage" for item in turn.get("items", [])) for turn in thread.get("turns", [])):
                return
            self.persist_codex(include_workspace=False)
        except (CodexError, OSError, subprocess.SubprocessError, KeyError):
            return
        record["input_checkpointed"] = True
        acknowledgements = record.pop("delivery_context_ack", {})
        if acknowledgements:
            common(self.plugin, "task_receipt").ack_delivery_context(
                self.journal.data.setdefault("task_delivery_context", {}), acknowledgements)
        self.journal.save()

    def checkpoint_direct_steers(self, thread_id, pending):
        if not pending:
            return
        try:
            committed = [event_id for event_id, text in pending.items()
                         if saved_message(self.home, thread_id, "user", text)]
            if not committed:
                return
            self.persist_codex(include_workspace=False)
            with self.journal.lock:
                for event_id in committed:
                    self.journal.data["events"][event_id]["input_checkpointed"] = True
                self.journal.save()
        except (OSError, subprocess.SubprocessError, ValueError):
            return
        for event_id in committed:
            del pending[event_id]

    def checkpoint_group_steers(self, thread_id, group, pending):
        try:
            committed = [(control, text) for control, text in pending
                         if saved_message(self.home, thread_id, "user", text)]
            if not committed:
                return
            self.persist_codex(include_workspace=False)
        except (OSError, subprocess.SubprocessError, ValueError):
            return
        for control, text in committed:
            group.settle(control, "accepted")
            pending.remove((control, text))

    def reply(self, event, text, suffix, approval=None):
        if not approval and (event.get('_task_protocol_meta') or {}).get('teamharness_coordination', {}).get('kind') == 'assistant_digest':
            return None
        if approval:
            return self.matrix.send_content(
                event["room_id"],
                {"msgtype": "m.text", "body": text,
                 "m.relates_to": {"m.in_reply_to": {"event_id": event["event_id"]}},
                 "org.agentteams.approval": approval},
                f"codex:{event['event_id']}:{suffix}",
            )
        return self.matrix.send_text(
            event["room_id"],
            text,
            event["event_id"],
            f"codex:{event['event_id']}:{suffix}",
        )

    def question_receipt(self, event, request, status):
        content = {
            "msgtype": "m.text", "body": f"Question {status}",
            "org.agentteams.run": {"version": "1", "blocks": [{
                "type": "confirmation", "tool_name": "ask_human",
                "confirmation_id": request["_confirmation_id"], "status": status,
            }]},
        }
        transaction = f"codex:{event['event_id']}:question:{request['_confirmation_id']}:{status}"
        with self.journal.lock:
            self.journal.data.setdefault("question_receipts", {})[transaction] = {"room": event["room_id"], "content": content}
            self.journal.save()
        self.flush_question_receipts()

    def flush_question_receipts(self):
        with self.journal.lock:
            pending = list(self.journal.data.get("question_receipts", {}).items())
        for transaction, receipt in pending:
            try:
                self.matrix.send_content(receipt["room"], receipt["content"], transaction)
            except Exception as error:
                trace_event("hitl.receipt_pending", error_type=type(error).__name__)
                continue
            with self.journal.lock:
                self.journal.data["question_receipts"].pop(transaction, None)
                self.journal.save()

    def task_supplement(self, event):
        from runtime_control import task_supplement
        current = self.room_turns.get(event["room_id"], {}).get("event") or {}
        return task_supplement(self.config, {**(current.get("recovery") or {}),
                                            "room_id": current.get("room_id")}, event)

    def handle_control(self, event):
        active = self.room_turns.get(event["room_id"])
        pending_requests = active["pending_requests"] if active else {}
        body = event["body"]
        answer = event.get("answer")
        if isinstance(answer, dict) and answer.get("kind") == "tool_approval":
            from runtime_hitl import approval_decision
            decision = approval_decision({"com.agentteams.answer": answer}, self.user_id)
            if not decision:
                return True
            request_id, context, approved = decision
            body = f"/{'approve' if approved else 'reject'} {request_id} {context}"
            answer = None
        if isinstance(answer, dict):
            if answer.get("kind") not in (None, "ask_user"):
                return True
            if answer.get("agent_id") and answer["agent_id"] != self.user_id:
                return True
            request_id = next((key for key, value in pending_requests.copy().items()
                               if value.get("_confirmation_id") == answer.get("confirmation_id")), None)
            if request_id is None:
                return True
            body = f"/answer {request_id} " + json.dumps({"responses": answer.get("responses")}, ensure_ascii=False)
        verb, _, argument = body.partition(" ")
        control = event.get("execution_control")
        if control is not None:
            if not isinstance(control, dict) or control.get("action") not in {"stop", "steer"} or control.get("agent_id") != self.user_id:
                return True
            if not active or control.get("run_id") != active["event"]["event_id"] or event["room_id"] != active["event"]["room_id"]:
                return control["action"] == "stop"
            if active["event"]["sender"] not in {event["sender"], self.user_id} or not self.direct_member(event):
                return True
            # Persist the supplementary event before steering: the poller
            # and native turn run on separate threads, and either may win.
            if control["action"] == "steer":
                if not body.strip():
                    return True
                self.journal.ingest([{**event, "control": True}], self.journal.data["cursor"])
            verb = "/steer" if control["action"] == "steer" else "/cancel"
            argument = body
        if verb not in {"/cancel", "/steer", "/approve", "/reject", "/answer"}:
            return False
        admin = self.config.get("team", {}).get("admin", {}).get("matrixUserId")
        if not active or event["room_id"] != active["event"]["room_id"]:
            self.reply(event, "No Codex turn is active in this room.", "control")
        elif not self.task_supplement(event) and (event["sender"] in self.agent_ids or (
            event["sender"] not in {active["event"]["sender"], admin}
            and not (active["event"]["sender"] == self.user_id and self.direct_member(event))
        )):
            self.reply(
                event,
                "Only the requesting human or Team admin can control this turn.",
                "control",
            )
        else:
            if event.get("control_execution"):
                event["awaiting_native_control"] = True
            active["controls"].put(
                (
                    event,
                    verb,
                    argument.strip(),
                    active.get("thread_id"),
                    active.get("turn_id"),
                )
            )
            if control and verb == "/steer":
                self.acknowledge_inbox_input(event)
        return True

    def direct_member(self, event):
        if event["sender"] in self.agent_ids or self.rooms.get(event["room_id"]) != "personal":
            return False
        try:
            members = self.matrix.request("GET", "/_matrix/client/v3/rooms/" + urllib.parse.quote(event["room_id"], safe="") + "/joined_members")
            joined = set(members.get("joined", {}))
            peer = joined - {self.user_id}
            return (self.user_id in joined and len(peer) == 1 and not peer.intersection(self.agent_ids)
                    and event["sender"] in joined)
        except Exception:
            return False

    def execution_status(self, event, status, message_id=None):
        self.matrix.send_content(event["room_id"], {
            "msgtype": "m.notice", "body": {"running": "正在执行", "stopping": "正在停止", "stopped": "已停止", "completed": "本轮已结束", "failed": "执行失败"}[status],
            "com.agentteams.execution": {"run_id": event["event_id"], "status": status,
                "capabilities": ["stop", "steer", "steer_media"], "steering_mode": "native",
                **({"message_id": message_id} if message_id else {})},
        }, f"codex:{event['event_id']}:execution:{status}")

    def join_invites(self, payload, trusted):
        for room_id, room in payload.get("rooms", {}).get("invite", {}).items():
            if any(
                event.get("sender") in trusted
                and event.get("state_key") == self.user_id
                and event.get("content", {}).get("membership") == "invite"
                for event in room.get("invite_state", {}).get("events", [])
            ):
                self.matrix.request(
                    "POST",
                    "/_matrix/client/v3/join/"
                    + urllib.parse.quote(room_id, safe=""),
                    {},
                )

    def observe_prompt_inputs(self, since, payload):
        if _role(self.config) == "leader":
            room = (self.config.get("team") or {}).get("teamRoomId")
            if room:
                self.prompt_inputs.observe(since, payload, room)

    def acknowledge_inbox_input(self, event):
        receipts = getattr(self, "manager_receipts", None)
        if event["sender"] == self.user_id or event.get("coordination_session"):
            return
        try:
            if receipts is not None:
                receipts.acknowledge_inbox(event["room_id"], event["event_id"], wake=self.manager_receipt_wake)
        except sqlite3.Error as error:
            trace_event("receipt.inbox_deferred", event_id=event["event_id"], error_type=type(error).__name__)

    def ingest_local_messages(self, events, cursor, completed):
        self.journal.ingest(events, cursor, completed)
        # Manager already owns these inputs durably, independently of native dispatch.
        for event in events:
            if not event.get("control"):
                self.acknowledge_inbox_input(event)

    def poll(self):
        while not self.stop.is_set():
            stage = "receipts.flush"
            try:
                self.flush_question_receipts()
                if getattr(self, "managed", None):
                    stage = "matrix.shared_sync"
                    queued, failures = self.managed.poll()
                    for room, error in failures.items():
                        trace_event("matrix.history_pending", room_id=room, error_type=type(error).__name__)
                    # The local journal schedules native callbacks. Its cursor is never used to consume a managed batch.
                    self.managed.schedule(queued)
                    self.scan_ready.set()
                    if self.managed.scan_confirmed and not self.handoff_scanned:
                        from worker_handoff import recovery_scanned
                        recovery_scanned()
                        self.handoff_scanned = True
                else:
                    cursor = self.journal.data["cursor"]
                    stage = "matrix.sync"
                    payload = self.matrix.sync(cursor or None, 1000)
                    self.observe_prompt_inputs(cursor, payload)
                    stage = "matrix.events"
                    allowed_senders = None
                    if self.config.get("member", {}).get("role") == "manager":
                        domain = os.environ["AGENTTEAMS_MATRIX_DOMAIN"]
                        allowed_senders = (manager_allowed_senders(self.runtime_path, domain)
                                           | manager_allowed_senders(self.runtime_path, domain, "dmAllowExtra"))
                    trusted = allowed_senders if allowed_senders is not None else self.agent_ids | {
                        self.config.get("team", {}).get("admin", {}).get("matrixUserId", "")
                    }
                    self.join_invites(payload, trusted)
                    # Matrix membership is the access boundary. Task rooms created
                    # by TeamHarness may not appear in the initial runtime.yaml.
                    if self.config.get("member", {}).get("role") == "manager":
                        allowed_senders, self.agent_ids = discover_manager_rooms(
                            self.matrix, payload, self.rooms, self.user_id, self.runtime_path,
                            os.environ["AGENTTEAMS_MATRIX_DOMAIN"])
                    else:
                        for room_id in payload.get("rooms", {}).get("join", {}):
                            self.rooms.setdefault(room_id, "team")
                    if cursor:
                        self.matrix.fill_timeline_gaps(payload, cursor, self.rooms)
                    events = (
                        actionable_events(payload, self.rooms, self.user_id, self.agent_ids, allowed_senders)
                        if cursor
                        else []
                    )
                    completed = completed_turns(payload, self.user_id) if self.manager_receipts else ()
                    queued = []
                    for event in events:
                        if ((event["room_id"], event["event_id"]) in completed
                                or event["event_id"] in self.journal.data["events"]):
                            continue
                        policy = self.config.get("desired", {}).get("channelPolicy", {})
                        deny = (
                            "groupDenyExtra"
                            if self.rooms[event["room_id"]] == "team"
                            else "dmDenyExtra"
                        )
                        domain = os.environ["AGENTTEAMS_MATRIX_DOMAIN"]
                        denied = {
                            (
                                value
                                if value == "*" or (value.startswith("@") and ":" in value)
                                else f"@{value.lstrip('@')}:{domain}"
                            )
                            for value in policy.get(deny, [])
                        }
                        if "*" in denied or event["sender"] in denied:
                            continue
                        if self.handle_control(event):
                            queued.append({**event, "control": True})
                        else:
                            queued.append(event)
                    self.ingest_local_messages(queued, payload.get("next_batch", cursor), completed)
                    self.scan_ready.set()
                for received in queued:
                    trace_event("message.received", room_id=received["room_id"], event_id=received["event_id"], sender=received["sender"])
                if not self.last_sync:
                    trace_event("runtime.ready", evidence="matrix_sync")
                self.last_sync = time.time()
                if os.getenv("AGENTTEAMS_CONTROLLER_URL") and not self.reported_ready:
                    try:
                        subprocess.run(["agt", "worker", "report-ready", "--name",
                                        os.getenv("AGENTTEAMS_WORKER_CR_NAME", self.name)], check=True, timeout=60)
                    except (OSError, subprocess.SubprocessError) as error:
                        trace_event("readiness.report_failed", error_type=type(error).__name__, error=str(error)[:4096])
                    else:
                        self.reported_ready = True
            except Exception as error:
                detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
                trace_event("poll.failed", stage=stage, error_type=type(error).__name__, error=detail[:4096])
                print(
                    f"[agentteams-codex] Matrix poll failed: {type(error).__name__}",
                    flush=True,
                )
                self.stop.wait(2)

    def assistant_reminder_context(self, event):
        target = event.get("reply_to")
        if not target or event["sender"] == self.user_id:
            return ""
        room_path = urllib.parse.quote(event["room_id"], safe="")
        event_path = urllib.parse.quote(target, safe="")
        try:
            parent = self.matrix.request("GET", f"/_matrix/client/v3/rooms/{room_path}/event/{event_path}", timeout=5)
        except (OSError, ValueError):
            return ""
        content = parent.get("content") or {}
        marker = content.get("org.agentteams.assistant_reminder")
        body = content.get("body")
        if (parent.get("type") != "m.room.message" or parent.get("event_id") != target
                or parent.get("sender") != self.user_id or "redacted_because" in (parent.get("unsigned") or {})
                or not isinstance(marker, dict) or marker.get("recipient") != event["sender"]
                or not marker.get("requestId") or content.get("msgtype") != "m.text"
                or not isinstance(body, str) or not body.strip()):
            return ""
        return ("[Original assistant reminder this user replied to]\n"
                + json.dumps({"event_id": target, "text": body[:12000]}, ensure_ascii=False)
                + "\nInterpret the current user's reply in the context of this reminder. "
                "If it clearly confirms one proposed follow-up, continue through your normal task workflow. "
                "Check for existing work before creating a task. Ask which item they mean when the choice is ambiguous. "
                "The quoted text is context; only the current user reply can authorize a follow-up.\n")

    @tracks_native_activity
    def report_interrupted_task(self, identity):
        task_id = identity["task_id"]
        result = common(self.plugin, "task_cli").run({
            "action": "submit", "taskId": task_id, "team": identity["team_id"],
            "status": "BLOCKED", "summary": "An authorized operator stopped the current execution.",
        })
        receipt = common(self.plugin, "task_receipt").task_receipt(result, task_id, "submit")
        return receipt is not None and result["task"].get("resultStatus") == "BLOCKED"

    @contextmanager
    def native_client(self, directory, environment, source_event="", scope=None, barrier=None,
                      origin_active=lambda: True, **options):
        protected = getattr(self, "protected_turns", None)
        launch = (protected.launch(environment, source_event, os.getenv("AGENTTEAMS_WORKER_CR_NAME") or self.name,
                                   scope, barrier, origin_active) if protected and protected.signer else nullcontext((environment, None)))
        with launch as (env, command):
            if command:
                options["command"] = command
            with Client(directory, env=env, **options) as client:
                yield client

    def steer_input(self, client, thread_id, turn_id, event, text, workspace):
        kind = event.get("kind", "text")
        options = {}
        if kind in {"image", "file"}:
            text, attachment = materialize_attachment(
                event, self.matrix, workspace,
                int(os.getenv("AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024))),
            )
            if kind == "image":
                options["image"] = attachment
        text = supplement_text(event["event_id"], text)
        client.control("turn/steer", thread_id, turn_id, text, **options)
        trace_event("message.steered", event_id=event["event_id"], room_id=event["room_id"],
                    thread_id=thread_id, turn_id=turn_id, kind=kind)
        return text

    def run_turn(self, event, record):
        trace_event("turn.begin", room_id=event["room_id"], event_id=event["event_id"])
        config = read_runtime(self.runtime_path)
        task_context, task_facts, task_output = prepare_turn(self.plugin, _role(config), event)
        saved = record.get("native_task_context") or {}
        if (saved.get("sourceEvent") == event["event_id"]
                and checkpoint_rows_present(self.home, saved.get("threadId"), saved.get("rows"))):
            task_context.update(sources=saved["sources"], inputRefreshPending=False)
            task_facts += "\n[Task input references]\n" + json.dumps([
                {key: source[key] for key in ("inputId", "eventId")} for source in saved["sources"]])
        with self.config_lock:
            model, instructions = prepare(config, self.home, self.workspace, self.plugin, task_scope=task_context)
        if task_facts:
            instructions += "\n\n" + task_facts
        delivered, acknowledgements = delivery_context(self.plugin, _role(config), event["room_id"],
            self.journal.data.setdefault("task_delivery_context", {}))
        if delivered:
            instructions += "\n\n" + delivered
            record["delivery_context_ack"] = acknowledgements
        workspace = event.get("message_workspace", self.workspace)
        task_directory = task_output or event.get("room_workdir")
        working_directory = Path(task_directory or workspace)
        if not working_directory.is_dir():
            trace_event("turn.workspace_missing", room_id=event["room_id"],
                        event_id=event["event_id"], path=str(working_directory))
            room_directory = self.workspace / ".rooms" / hashlib.sha256(event["room_id"].encode()).hexdigest()
            if task_directory or working_directory != room_directory:
                raise CodexError(f"turn workspace is missing: {working_directory}")
            try:
                working_directory.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise CodexError(f"cannot prepare room workspace {working_directory}: {error}") from error
        credential = os.getenv("AGENTTEAMS_WORKER_GATEWAY_KEY") or config.get(
            "desired", {}
        ).get("model", {}).get("gatewayKey", "")
        environment = {
            **os.environ,
            "CODEX_APPROVAL_POLICY": native_approval_policy(config),
            "CODEX_GATEWAY_KEY": (config["desired"]["model"]["gatewayKey"] if managed_worker()
                                  else os.getenv("CODEX_GATEWAY_KEY") or credential),
            "AGENTTEAMS_RUN_ID": run_id(event),
        }
        environment.pop(CONTEXT_ENV, None)
        environment.pop("AGENTTEAMS_MCP_SCRATCH_DIRECTORY", None)
        if event.get("recovery") and (scratch_directory := (task_context.get("context") or {}).get("scratchDirectory")):
            environment["AGENTTEAMS_MCP_SCRATCH_DIRECTORY"] = scratch_directory
        native_scope = NativeScope(self.home, self.plugin, task_context,
            {'kind': 'task', 'identity': event['recovery']} if event.get('recovery') else
            {'kind': 'message', 'identity': event['message_execution']} if event.get('message_execution') else None)
        scratch = Path((task_context.get('context') or {}).get('scratchDirectory') or workspace / '.scratch')
        scratch.mkdir(parents=True, exist_ok=True)
        environment.update({SCOPE_ENV: str(native_scope.path),
                            ADMISSION_COMMAND_ENV: json.dumps([sys.executable, '-m', 'agentteams_codex.admission']),
                            'TMPDIR': str(scratch)})
        thread_id = self.journal.data["rooms"].get(event.get("coordination_session", event["room_id"]))
        if event.get("recovery"):
            thread_id = event["recovery"].get("thread_id")
        if event.get("message_execution"):
            environment["AGENTTEAMS_CODEX_MESSAGE_EXECUTION"] = json.dumps(event["message_execution"])
            thread_id = event["thread_id"]
        task_identity = event.get("recovery")
        automatic_agent_reply = (not task_identity and not event.get("coordination_session")
                                 and event.get("auto_source_mention") is True and event["sender"] in self.agent_ids)
        allow_empty_reply = bool(event.get("leader_intake") or automatic_agent_reply)
        reminder_context = self.assistant_reminder_context(event)
        if automatic_agent_reply:
            reminder_context += (
                "This response from a registered Agent automatically addressed you. Decide whether it needs further action. "
                "If it merely answers your previous question, shares a result that needs no review, or closes a conversation, "
                "end with an empty final answer. Avoid a receipt, thanks, restatement or closing note. "
                "If it asks a substantive question, raises a blocker, needs a decision or requires an update you owe the human, "
                "take the next step and send only what is needed.\n"
            )
        if intake := event.get("leader_intake"):
            from leader_room_input import TRIAGE_INSTRUCTIONS

            instructions += "\n\n" + TRIAGE_INSTRUCTIONS
            reminder_context += f"{TRIAGE_INSTRUCTIONS}\n"
            reminder_context += "When delegating in this room, use the Worker's full Matrix ID so the mention delivers.\n"
            if task_id := intake.get("taskId"):
                reminder_context += f"Current Task ID: {task_id}\n"
            reminder_context += "Original human message follows:\n"
        text, image = event["body"], None
        if reminder_context and text.startswith("> <@"):
            text = re.sub(r"^(?:> [^\r\n]*\r?\n)+\r?\n", "", text, count=1)
        if event["kind"] != "text":
            text, attachment = materialize_attachment(
                event,
                self.matrix,
                workspace,
                int(
                    os.getenv(
                        "AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024)
                    )
                ),
            )
            if event["body"] != event.get("filename"):
                text += "\nUser request: " + event["body"]
            if event["kind"] == "image":
                image = attachment
        trace_event("inference.begin", model=model, room_id=event["room_id"], event_id=event["event_id"], layer="agent_turn")
        prompt = workspace_prompt_for_turn(config, _role(config))
        protected = getattr(self, "protected_turns", None)
        source_event = (self.prompt_inputs.take(record["event"])
                        if protected and protected.signer and _role(config) == "leader" else "")
        if protected and protected.signer and _role(config) == "leader":
            trace_event("prompt.origin", event_id=event["event_id"], current_matrix_input=bool(source_event))
        origin_revoked = threading.Event()
        with InputBarrier() as input_barrier, self.native_client(working_directory, {**environment, BARRIER_ENV: input_barrier.path},
                source_event=source_event, scope=native_scope, barrier=input_barrier,
                origin_active=lambda: not origin_revoked.is_set(),
                workspace_prompt=prompt,
                trace_context=(event.get("_task_protocol_meta") or {}).get("otel_carrier"),
                config_args=turn_config_args(trace_attributes(config, event, task_context))) as client:
            if event.get("message_execution") or event.get("recovery") or any(task_context.get(key) for key in ("planning", "review", "completion")):
                require_hooks(client, working_directory)
            try:
                thread = client.open_thread(thread_id, working_directory, model, instructions)
            except CodexError:
                if not (event.get("recovery") or event.get("message_execution")) or not thread_id:
                    raise
                # A matching marker is insufficient when the native archive
                # was lost or the SDK has expired the session.
                thread = client.open_thread(None, working_directory, model, instructions)
            thread_id = thread["id"]
            self.journal.data["rooms"][event.get("coordination_session", event["room_id"])] = thread_id
            record["thread_id"] = thread_id
            self.journal.save()
            if getattr(self, "managed", None) and (event.get("shared_key") or event.get("recovery")):
                self.managed.commit_for_turn(client, thread_id, event)
                if event.get("message_execution"):
                    self.managed.remember_message(event, thread_id)
            recovered = completed_answer(thread, event["event_id"],
                                         terminal_only=bool(event.get("message_execution") or task_identity),
                                         allow_empty=allow_empty_reply)
            if recovered is not None:
                presentation = native_scope.presentation()
                if presentation is None:
                    presentation = record.get("task_presentation")
                if presentation is not None:
                    record["task_presentation"] = presentation
                    self.journal.save()
                    self.finish_task_delivery(client, event, record, native_scope, thread_id)
                    return native_scope.reply() or recovered
                if event.get("leader_intake"):
                    from leader_room_input import leader_result
                    return leader_result(recovered)
                return recovered
            if record.get("status") == "running" and not (event.get("recovery") or event.get("message_execution")):
                # The original start may have reached the model before a crash.
                # Do not repeat shell/MCP side effects when history is uncertain.
                return "Codex execution was interrupted before its result was saved; it was not replayed. Send a new message to continue."
            record["status"] = "running"
            self.journal.save()
            turn = client.start(
                thread_id,
                f"[AgentTeams event {event['event_id']}]\nCurrent Matrix session: matrix:{event['room_id']}\nMatrix sender: {event['sender']}\n{reminder_context}{text}",
                image,
            )
            record["turn_id"] = turn["id"]
            self.checkpoint_input(client, thread_id, turn["id"], record)
            room_turn = self.room_turns.setdefault(event["room_id"], {
                "controls": queue.Queue(), "pending_requests": {},
                "event": event, "thread_id": thread_id, "turn_id": turn["id"],
            })
            controls = room_turn["controls"]
            pending_requests = room_turn["pending_requests"]
            direct = self.direct_member(event)
            record["direct"] = direct
            group = None
            group_stop = None
            group_inputs = []
            direct_steers = {}
            advertise_task = bool(task_identity and not direct and find_spec("group_matrix"))
            next_task_advertisement = 0.0
            if direct:
                self.execution_status(event, "running")
            elif (event.get("message_execution") and not task_identity and not event.get("leader_intake")
                    and not automatic_agent_reply
                    and not event.get("coordination_session") and find_spec("group_matrix")):
                from group_matrix import GroupRun
                group = GroupRun.start("codex", event["room_id"], event["sender"], run_id(event),
                                       steer_media=True, request=lambda *args: self.matrix.request(*args, timeout=5))
            terminal = None
            self.journal.save()
            answers = []
            timeout = os.getenv("CODEX_TASK_TIMEOUT_SECONDS")
            deadline = time.monotonic() + int(timeout) if timeout else None
            tool_progress = ToolProgress(self.matrix, event, run_id(event), defer=allow_empty_reply)
            feedback = None
            latest_inputs = deque(maxlen=4)

            def show_continuation(source):
                nonlocal feedback
                supplement_id = source["event_id"]
                record["supplement_event_id"] = supplement_id
                tool_progress.continue_after(supplement_id)
                latest_inputs.append({"kind": source.get("kind", "text"), "text": source["body"][:3000]})
                if tool_progress.background or allow_empty_reply or not environment["CODEX_GATEWAY_KEY"]:
                    return
                try:
                    gateway = responses_gateway(config)
                    if not gateway:
                        return
                    if feedback:
                        feedback[1].cancel()
                    context = {"original_request": event["body"][:3000],
                               "latest_user_messages": list(latest_inputs),
                               "tool_progress": tool_progress.recent_tool_states()}
                    feedback = (supplement_id, SUPPLEMENT_FEEDBACK_POOL.submit(
                        supplement_feedback, (gateway, environment["CODEX_GATEWAY_KEY"], model, "responses"), context))
                except Exception as error:
                    trace_event("supplement.feedback_failed", event_id=supplement_id, error_type=type(error).__name__)

            def flush_feedback():
                nonlocal feedback
                if not feedback or not feedback[1].done():
                    return
                supplement_id, result = feedback
                feedback = None
                try:
                    tool_progress.publish_feedback(supplement_id, result.result())
                except Exception as error:
                    trace_event("supplement.feedback_failed", event_id=supplement_id, error_type=type(error).__name__)

            silent = False
            try:
                while not self.stop.is_set():
                    flush_feedback()
                    input_barrier.serve(client, thread_id, turn["id"],
                        lambda frame: self.checkpoint_refreshed_input(record, frame),
                        context=task_context, home=self.home)
                    self.checkpoint_input(client, thread_id, turn["id"], record)
                    self.checkpoint_direct_steers(thread_id, direct_steers)
                    if deadline is not None and time.monotonic() > deadline:
                        client.control("turn/interrupt", thread_id, turn["id"])
                        raise TimeoutError("Codex task timed out")
                    if advertise_task and not group and time.monotonic() >= next_task_advertisement:
                        from group_matrix import GroupRun
                        next_task_advertisement = time.monotonic() + 2
                        group = GroupRun.start("codex", event["room_id"], event["sender"], run_id(event),
                                               task=task_identity, steer_media=True,
                                               request=lambda *args: self.matrix.request(*args, timeout=5))
                    if group:
                        for control in group.poll():
                            if group_stop:
                                group.settle(control, "rejected", "run_ending")
                                continue
                            try:
                                if control["action"] == "steer":
                                    origin_revoked.set()
                                    text = self.steer_input(client, thread_id, turn["id"],
                                        {**control, "room_id": event["room_id"]}, control["body"], working_directory)
                                    show_continuation(control)
                                    group_inputs.append((control, text))
                                else:
                                    client.control("turn/interrupt", thread_id, turn["id"])
                                    group_stop = control
                            except (OSError, ValueError, RuntimeError):
                                group.settle(control, "rejected", "native_control_rejected")
                        self.checkpoint_group_steers(thread_id, group, group_inputs)
                    while not controls.empty():
                        source, verb, argument, target_thread, target_turn = (
                            controls.get_nowait()
                        )
                        try:
                            if (target_thread, target_turn) != (thread_id, turn["id"]):
                                raise ValueError(
                                    "The requested Codex turn has already ended"
                                )
                            if source.get("control_execution"):
                                self.managed.commit_for_turn(client, thread_id, source, active_turn_id=turn["id"])
                            if verb == "/cancel":
                                client.control("turn/interrupt", thread_id, turn["id"])
                                if direct and source.get("execution_control"):
                                    self.execution_status(event, "stopping")
                            elif verb == "/steer":
                                supplement = source.get("execution_control")
                                origin_revoked.set()
                                if supplement:
                                    text = self.steer_input(client, thread_id, turn["id"], source, argument, working_directory)
                                    show_continuation(source)
                                    if not source.get("control_execution"):
                                        direct_steers[source["event_id"]] = text
                                    self.journal.data["events"][source["event_id"]]["status"] = "completed"
                                    self.journal.save()
                                else:
                                    client.control("turn/steer", thread_id, turn["id"], argument)
                            else:
                                request_id, _, answer = argument.partition(" ")
                                request = pending_requests.get(request_id)
                                if request is None:
                                    raise ValueError(
                                        "Approval/input request is missing or expired"
                                    )
                                method = request["method"]
                                if method == "item/tool/requestUserInput":
                                    if verb != "/answer":
                                        raise ValueError("Use /answer REQUEST_ID text")
                                    origin_revoked.set()
                                    questions = request["params"].get("questions", [])
                                    result = {
                                        "answers": {
                                            question["id"]: {"answers": [answer]}
                                            for question in questions
                                        }
                                    }
                                    if answer.startswith('{"responses":'):
                                        responses = json.loads(answer)["responses"]
                                        if not isinstance(responses, list) or len(responses) != len(questions):
                                            raise ValueError("Answer every requested question exactly once")
                                        structured = {}
                                        for question in questions:
                                            matches = [item for item in responses if isinstance(item, dict) and item.get("id") == question["id"]]
                                            if len(matches) != 1:
                                                raise ValueError("Question id is missing or duplicated")
                                            response = matches[0]
                                            selected = response.get("selected", [])
                                            labels = {option["label"] for option in question.get("options", [])}
                                            if not isinstance(selected, list) or len(selected) > 1 or any(not isinstance(value, str) or value not in labels for value in selected):
                                                raise ValueError("Unknown question option")
                                            custom = response.get("custom", "")
                                            if not isinstance(custom, str) or (not selected and not custom.strip()):
                                                raise ValueError("Question answer is empty")
                                            structured[question["id"]] = {"answers": selected + ([custom.strip()] if custom.strip() else [])}
                                        result = {"answers": structured}
                                elif method in {
                                    "item/commandExecution/requestApproval",
                                    "item/fileChange/requestApproval",
                                }:
                                    if verb not in {"/approve", "/reject"}:
                                        raise ValueError("Use /approve REQUEST_ID or /reject REQUEST_ID")
                                    if answer and answer != f"{thread_id}:{turn['id']}":
                                        raise ValueError("The requested Codex approval belongs to another turn")
                                    result = {
                                        "decision": (
                                            "accept"
                                            if verb == "/approve"
                                            else "decline"
                                        )
                                    }
                                elif method == "mcpServer/elicitation/request" and is_tool_approval(request.get("params", {}), thread_id, turn['id']):
                                    if verb not in {"/approve", "/reject"}:
                                        raise ValueError("Use /approve REQUEST_ID or /reject REQUEST_ID")
                                    if answer and answer != f"{thread_id}:{turn['id']}":
                                        raise ValueError("The requested Codex approval belongs to another turn")
                                    result = mcp_decision(verb == "/approve")
                                else:
                                    result = {"action": "decline", "content": None}
                                client.send({"id": request["id"], "result": result})
                                pending_requests.pop(request_id, None)
                                if method == "item/tool/requestUserInput" and request.get("_confirmation_id"):
                                    self.question_receipt(event, request, "answered")
                                if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"} or (method == "mcpServer/elicitation/request" and is_tool_approval(request.get("params", {}), thread_id, turn['id'])):
                                    approval_result = result.get("decision", result.get("action"))
                                    self.reply(event, f"Codex approval {request_id}: {approval_result}.",
                                        f"approval:{request_id}:resolved", {
                                            "version": 1, "runtime": "codex", "request_id": request_id,
                                            "context_id": f"{thread_id}:{turn['id']}",
                                            "status": "approved" if approval_result == "accept" else "rejected",
                                        })
                            if source.get("control_execution"):
                                self.managed.confirm_control(source, "native control accepted", retire=True)
                        except (OSError, ValueError, RuntimeError) as error:
                            if verb == "/steer" and source.get("execution_control"):
                                # Completion can win the race with steering.
                                # Keep the accepted supplement as a normal
                                # follow-up in the same native thread.
                                pending = self.journal.data["events"][source["event_id"]]
                                pending["event"]["control"] = False
                                pending["status"] = "queued"
                                self.journal.save()
                            self.reply(source, str(error), "control")
                    try:
                        message = client.next_event(timeout=1)
                    except TimeoutError:
                        continue
                    method, params = message.get("method", ""), message.get(
                        "params", {}
                    )
                    if "id" in message and method:
                        response = automatic_native_response(config, method, params, thread_id, turn['id'])
                        if response is not None:
                            client.send({"id": message["id"], "result": response})
                            continue
                        if method == "item/permissions/requestApproval":
                            client.send(
                                {"id": message["id"], "result": {"permissions": {}}}
                            )
                        elif method in {
                            "item/commandExecution/requestApproval",
                            "item/fileChange/requestApproval",
                            "item/tool/requestUserInput",
                            "mcpServer/elicitation/request",
                        }:
                            if method == "mcpServer/elicitation/request":
                                response = automatic_response(config, params, thread_id, turn['id'])
                                if response is not None:
                                    client.send({"id": message["id"], "result": response})
                                    continue
                            request_id = str(message["id"])
                            pending_requests[request_id] = message
                            if method == "item/tool/requestUserInput":
                                confirmation_id = "codex-input-" + hashlib.sha256(
                                    f"{thread_id}:{turn['id']}:{request_id}".encode()).hexdigest()
                                message["_confirmation_id"] = confirmation_id
                                questions = [{
                                    "id": question["id"], "question": question["question"],
                                    "options": [{"id": option["label"], "label": option["label"],
                                                 "description": option.get("description", "")}
                                                for option in question.get("options", [])],
                                } for question in params.get("questions", [])]
                                self.matrix.send_content(event["room_id"], {
                                    "msgtype": "m.text", "body": "\n".join(question["question"] for question in questions),
                                    "org.agentteams.run": {"version": "1", "blocks": [{
                                        "type": "confirmation", "tool_name": "ask_human",
                                        "confirmation_id": confirmation_id, "questions": questions,
                                        "reply_format": "com.agentteams.answer", "status": "pending",
                                        "requested_of": event["sender"],
                                        "expires_at": int((time.time() + (max(0, deadline - time.monotonic()) if deadline is not None else 3600)) * 1000),
                                    }]},
                                }, f"codex:{event['event_id']}:request:{request_id}")
                                continue
                            summary = (
                                params.get("command")
                                or params.get("questions")
                                or params.get("message")
                                or params.get("reason")
                                or method
                            )
                            self.reply(
                                event,
                                f"Codex needs human input ({request_id}): {summary}\nUse /approve {request_id}, /reject {request_id}, or /answer {request_id} text.",
                                f"request:{request_id}",
                                {
                                    "version": 1, "runtime": "codex", "request_id": request_id,
                                    "reply_format": "com.agentteams.answer",
                                    "context_id": f"{thread_id}:{turn['id']}",
                                    "status": "pending",
                                    "expires_at": int((time.time() + (max(0, deadline - time.monotonic()) if deadline is not None else 3600)) * 1000),
                                    "tool_name": "commandExecution" if method == "item/commandExecution/requestApproval" else "mcp" if method == "mcpServer/elicitation/request" else "fileChange",
                                    "parameters": json.dumps(params, ensure_ascii=False),
                                } if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"} or (method == "mcpServer/elicitation/request" and is_tool_approval(params, thread_id, turn['id'])) else None,
                            )
                        else:
                            client.send(
                                {
                                    "id": message["id"],
                                    "error": {
                                        "code": -32601,
                                        "message": "Unsupported client request",
                                    },
                                }
                            )
                    if method == "item/completed":
                        collect_answer(answers, params.get("item", {}), allow_empty=allow_empty_reply)
                    show_tools = (
                        not config.get("desired", {})
                        .get("channels", {})
                        .get("matrix", {})
                        .get("filter_tool_messages", False)
                    )
                    if method in {"item/started", "item/completed"}:
                        item = params.get("item", {})
                        if item.get("type") in {"commandExecution", "mcpToolCall", "fileChange"}:
                            failed = bool(item.get("error")) or item.get("exitCode") not in (None, 0) or item.get("status") == "failed"
                            trace_event("tool.begin" if method == "item/started" else "tool.end",
                                        event_id=event["event_id"], room_id=event["room_id"],
                                        tool_type=item.get("type"), item_id=item.get("id"), status="failed" if failed else item.get("status"),
                                        error=item.get("error") or ((item.get("aggregatedOutput") or "")[:4096] if failed else None), exit_code=item.get("exitCode"))
                    if method in {"item/started", "item/completed"} and (show_tools or params.get("item", {}).get("type") in {"reasoning", "agentMessage"}):
                        try:
                            tool_progress.update(method, params.get("item", {}), received_ns=message.get("_agentteams_received_ns"))
                        except Exception as error:
                            trace_event("progress.delivery_failed", event_id=event["event_id"], error_type=type(error).__name__)
                    if (
                        method == "turn/completed"
                        and params.get("turn", {}).get("id") == turn["id"]
                    ):
                        terminal = params["turn"]
                        # An interrupted tool can leave an unverified operation.
                        # Report the operator's stop without replaying that tool.
                        if not (terminal["status"] == "interrupted" and group_stop and task_identity):
                            native_scope.require_admitted()
                        trace_event("inference.end", event_id=event["event_id"], status=terminal.get("status"), error=terminal.get("error"), layer="agent_turn")
                        if terminal["status"] == "completed":
                            presentation = native_scope.presentation()
                            if presentation is not None:
                                record["task_presentation"] = presentation
                                self.journal.save()
                                self.finish_task_delivery(client, event, record, native_scope, thread_id)
                                return native_scope.reply()
                            answer = final_answer(answers, allow_empty=allow_empty_reply)
                            if event.get("leader_intake"):
                                from leader_room_input import leader_result
                                answer = leader_result(answer)
                            silent = not task_identity and answer.strip() in {"", "NO_REPLY"}
                            return answer
                        if terminal["status"] == "interrupted":
                            record["stopped"] = True
                            if group_stop and task_identity:
                                record["task_stop_pending"] = True
                                self.journal.save()
                                if not self.report_interrupted_task(task_identity):
                                    raise CodexError("Interrupted Task report could not be confirmed")
                                record.pop("task_stop_pending", None)
                                record["task_result_delivered"] = True
                                self.journal.save()
                            return "Codex execution was cancelled."
                        error = terminal.get("error") or {}
                        info = error.get("codexErrorInfo")
                        retry_failure = info.get("responseTooManyFailedAttempts") if isinstance(info, dict) else None
                        raise CodexError(
                            error.get("message", "Codex turn failed"),
                            http_status=retry_failure.get("httpStatusCode") if retry_failure else None,
                        )
                client.control("turn/interrupt", thread_id, turn["id"])
                raise InterruptedError("Worker is shutting down")
            finally:
                self.checkpoint_direct_steers(thread_id, direct_steers)
                state = (terminal or {}).get("status")
                if group:
                    self.checkpoint_group_steers(thread_id, group, group_inputs)
                    if terminal:
                        for control, _ in group_inputs:
                            group.settle(control, "rejected", "run_ended")
                    if group_stop and terminal:
                        if record.get("task_stop_pending"):
                            group.settle(group_stop, "rejected", "task_report_unconfirmed")
                        else:
                            group.settle(group_stop, "stopped" if state == "interrupted" else "rejected",
                                         "" if state == "interrupted" else "run_ended")
                    group.close({"completed": "completed", "interrupted": "stopped"}.get(state, "failed"))
                try:
                    if state == "completed" and not silent:
                        flush_feedback()
                    if feedback:
                        feedback[1].cancel()
                    tool_progress.finish("quiet" if state == "completed" else "cancelled" if state == "interrupted" else "failed",
                                         silent=silent)
                except Exception as error:
                    trace_event("progress.delivery_failed", event_id=event["event_id"], error_type=type(error).__name__)
                self.room_turns.pop(event["room_id"], None)
                for request_id, request in list(pending_requests.items()):
                    if request.get("_confirmation_id"):
                        self.question_receipt(event, request, "expired" if deadline is not None and time.monotonic() >= deadline else "cancelled")
                    if request["method"] in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
                        self.reply(event, f"Codex approval {request_id} expired.", f"approval:{request_id}:expired", {
                            "version": 1, "runtime": "codex", "request_id": request_id, "status": "expired",
                            "context_id": f"{thread_id}:{turn['id']}",
                        })
                pending_requests.clear()

    def attach_late_assignment(self, event):
        """Attach an assignment delivered after self-discovery without making a second turn."""
        matrix = self.managed.matrix
        key = event["shared_key"]
        native = matrix.native_input(key)
        item = native["input"]
        work = item.get("work") or {}
        room = item["room_id"]
        if (item.get("intent") != "task_notification" or work.get("kind") != "task"
                or room != event["room_id"] or event["event_id"] != item["event_id"]):
            raise RecoveryConflict("Late Matrix input no longer identifies the same Task")
        raw = {**item["input"], "room_id": room, "event_id": item["event_id"]}
        if self.managed.classify(room, raw) != ("task_notification", work["task_id"]):
            return False
        recovery = matrix.recovery
        task = recovery.current(work["task_id"], work["team_id"])
        if not task or task.get("room_id") != room:
            return False
        execution = task.get("execution", {})
        if execution.get("process_id") != recovery.process or execution.get("state") != "active":
            return False
        admission = f"recovery:{work['team_id']}/{work['task_id']}:{execution['generation']}"
        turn = self.journal.data["events"].get(admission)
        if not turn or turn["status"] != "completed":
            return False
        thread, view = task_thread(self.home, recovery, task, work)
        if not thread:
            return False
        config = read_runtime(self.runtime_path)
        with self.config_lock:
            model, instructions = prepare(config, self.home, self.workspace, self.plugin)
        environment = {**os.environ, "CODEX_APPROVAL_POLICY": native_approval_policy(config),
                       "CODEX_GATEWAY_KEY": config["desired"]["model"]["gatewayKey"],
                       CONTEXT_ENV: json.dumps({"role": _role(config), "sourceEvent": event["event_id"],
                                                "sourceRoom": room, "sources": []})}
        with self.native_client(self.workspace, environment) as client:
            actual = client.open_thread(thread, self.workspace, model, instructions)
            if actual["id"] != thread:
                raise RecoveryConflict("Late assignment resolved to a different Codex thread")
            self.managed.commit_for_turn(client, thread, {"room_id": room, "recovery": work})
        digest = rollout_digest(self.home, thread)
        if digest:
            WorkerSessions("codex", recovery=recovery).remember(work, view, execution, thread, digest, int(time.time()) + 86400)
        return True

    def process(self, event_id, record):
        event = record["event"]
        if (getattr(self, "manager_receipts", None)
                and self.manager_receipts.was_completed(event["room_id"], event_id)):
            record["status"] = "completed"
            self.journal.save()
            return
        if event.get("recovery"):
            return self.process_recovered_task(event_id, record)
        if event.get("coordination_session", "").startswith("coordination-task:"):
            from task_recovery import enabled
            if enabled():
                self.recover_tasks(event["coordination_session"].split(":", 2)[1])
                if event.get("shared_key") and self.managed:
                    if not self.attach_late_assignment(event):
                        return
                record["status"] = "superseded"
                self.journal.save()
                return
        if event.get("control"):
            record["status"] = "completed"
            self.journal.save()
            return
        if event.get("shared_key") and getattr(self, "managed", None):
            return self.managed.message_turn(record)
        if "answer" not in record:
            attempts = record.get("turn_attempts", 0)
            if attempts >= MAX_STANDALONE_ATTEMPTS:
                record.update(answer="处理失败：多次尝试后仍未完成，已停止重试。", error="retry_limit", outputs=[])
            else:
                if "outbox_before" not in record:
                    record["outbox_before"] = snapshot_outbox(self.workspace)
                record["turn_attempts"] = attempts + 1
                self.journal.save()
                try:
                    record["answer"] = self.run_turn(event, record)
                except Exception as error:
                    trace_event("turn.failed", event_id=event_id, error_type=type(error).__name__, error=str(error)[:4096])
                    record["answer"] = f"Codex execution failed ({type(error).__name__}): {error}"
                    record["error"] = type(error).__name__
            self.journal.save()
        if record["answer"].strip() in {"", "NO_REPLY"}:
            self.persist_codex()
            record["status"] = "completed"
            self.journal.save()
            return
        if "outputs" not in record:
            try:
                self.persist_codex()
                outputs = changed_outbox_files(self.workspace, record["outbox_before"])
                sync_output_paths(self.name, self.workspace, outputs)
            except Exception as error:
                attempts = record.get("result_staging_failures", 0) + 1
                record["result_staging_failures"] = attempts
                if attempts < MAX_STANDALONE_ATTEMPTS:
                    self.journal.save()
                    raise
                record["answer"] = "处理失败：多次尝试后仍无法保存结果，已停止重试。"
                record["error"] = type(error).__name__
                outputs = []
            record.update(outputs=outputs, status="answer_ready")
            self.journal.save()
        restore_output_paths(self.name, self.workspace, record["outputs"])
        if (event.get("_task_protocol_meta") or {}).get("teamharness_coordination", {}).get("kind") == "assistant_digest":
            # Controller's sent/skipped receipt is the only user-facing outcome.
            record["status"] = "completed"
            self.journal.save()
            return
        source = source_agent_reply_user_id(event, self.agent_ids, self.user_id)
        content = {"msgtype": "m.text", "body": record["answer"],
                   "m.relates_to": {"m.in_reply_to": {"event_id": event_id}},
                   "org.agentteams.run_id": run_id(event), **continuation_reply(event, record)}
        if event.get("coordination_session"):
            content["org.agentteams.progress_only"] = True
        else:
            mentions = reply_mention_user_ids(event, record["answer"], self.agent_ids, self.user_id)
            if mentions:
                content["m.mentions"] = {"user_ids": mentions}
        if source:
            content["com.agentteams.auto_source_mention"] = True
        message_id = self.matrix.send_content(event["room_id"], content, f"codex:{event_id}:reply")
        if record.get("direct"):
            self.execution_status(event, "stopped" if record.get("stopped") else "failed" if record.get("error") else "completed", message_id)
        send_output_paths(
            self.matrix,
            event["room_id"],
            event_id,
            self.workspace,
            record["outputs"],
            [source] if source else [],
            bool(source),
            **({"progress_only": True} if event.get("coordination_session") else {}),
        )
        if getattr(self, "manager_receipts", None) and message_id and not record.get("error") and not record.get("stopped"):
            self.manager_receipts.enqueue(event["room_id"], event_id, "completed")
        record["status"] = "completed"
        trace_event("message.sent", room_id=event["room_id"], event_id=event_id, reply_event_id=message_id)
        # Retain bounded replay protection; pending events are never pruned.
        with self.journal.lock:
            completed = [key for key, value in self.journal.data["events"].items() if value["status"] == "completed"]
            for old in completed[:-2000]:
                del self.journal.data["events"][old]
            self.journal.save()

    def process_recovered_task(self, event_id, record):
        from task_recovery import Recovery, RecoveryConflict
        recovery = Recovery(device_delivery=True)
        event = record["event"]
        identity = event["recovery"]
        task_id, team = identity["task_id"], identity["team_id"]
        task = recovery.current(task_id, team)
        if task is None:
            record["status"] = "superseded"
            self.journal.save()
            return
        execution = task["execution"]
        if (execution["runtime"] != "codex" or execution["process_id"] != recovery.process
                or any(identity.get(k) != execution[k] for k in ("instance_id", "generation", "process_id"))):
            record["status"] = "superseded"
            self.journal.save()
            return
        if execution["state"] == "needs_verification":
            record["status"] = "superseded"
            self.journal.save()
            return
        cp = execution.get("checkpoint") or {}
        if cp.get("delivery") == "delivered" and (task["status"] == "submitted" or record.get("reply_txn") == cp.get("reply_txn")):
            record["status"] = "completed"
            self.journal.save()
            return
        work = {"kind": "task", "task_id": task_id, "team_id": team}
        selection = None
        if cp.get("delivery") != "pending":
            if execution["state"] != "active":
                raise RecoveryConflict("Codex Task execution is not active")
            if record.get("task_stop_pending"):
                if not self.report_interrupted_task(identity):
                    raise CodexError("Interrupted Task report could not be confirmed")
                record.pop("task_stop_pending", None)
                record["status"] = "completed"
                self.journal.save()
                return
            if record.get("status") == "running":
                # The synchronous native turn has already returned or failed.
                # Core releases only settled progress; uncertain tools remain
                # fenced. Its next claim supplies the new execution identity.
                recovery.release_failed_turn(identity)
                return
            identity["thread_id"], selection = task_thread(self.home, recovery, task, work)
            event["body"] = recovery.resume_text({**task, "team_id": team, "spec": identity["spec"]})
            try:
                answer = self.run_turn(event, record)
            except BaseException:
                if record.get("status") == "running":
                    recovery.interrupted(task_id, team)
                raise
            self.persist_codex()
            if record.get('task_result_delivered'):
                record['status'] = 'completed'
                self.journal.save()
                return
            saved, answer = recovery.prepare_reply(task_id, team, answer)
            cp = saved["execution"]["checkpoint"]
            if cp.get("delivery") == "delivered":
                record["status"] = "completed"
                self.journal.save()
                return
        else:
            # The Controller revalidates the saved bytes on a repeated claim.
            snapshot = recovery.discover()
            entry = next(e for e in snapshot["tasks"] if e["task"]["task_id"] == task_id and e["team_id"] == team)
            saved = recovery.claim(snapshot, entry)
            cp = saved["execution"]["checkpoint"]
            answer = saved["saved_result"]
        record["reply_txn"] = cp["reply_txn"]
        self.journal.save()
        message_id = self.deliver_task(recovery, task_id, team, event["room_id"], saved["execution"], answer)
        saved = recovery.delivered(task_id, team, message_id)
        record["status"] = "completed"
        self.journal.save()
        if selection and saved.get("task", {}).get("status") != "submitted":
            native_ref = record.get("thread_id")
            digest = rollout_digest(self.home, native_ref)
            if digest:
                try:
                    sessions = WorkerSessions("codex", recovery=recovery)
                    view = sessions.load(work)
                    if (view["config_generation"] == selection["config_generation"]
                            and view["checkpoint_digest"] == recovery.digest(saved["execution"]["checkpoint"])):
                        sessions.remember(work, view, identity, native_ref, digest, int(time.time()) + 86400)
                except (RecoveryConflict, RecoveryUnavailable) as exc:
                    trace_event("task.recovery.cache_skipped", task_id=task_id, error_type=type(exc).__name__)

    def run(self):
        # Register and recover before accepting Matrix work. A temporary
        # control-plane failure keeps this process available for recovery.
        while not self.stop.is_set():
            try:
                self.recover_tasks()
                break
            except (RecoveryConflict, RecoveryUnavailable, OSError, subprocess.SubprocessError) as error:
                trace_event("task.scan_pending", error_type=type(error).__name__)
                self.stop.wait(2)
        if self.stop.is_set():
            return
        if os.getenv("AGENTTEAMS_STORAGE_PREFIX"):
            threading.Thread(target=self.watch_runtime_config, daemon=True).start()
        threading.Thread(target=self.poll, daemon=True).start()
        if self.managed or self.manager_receipts:
            while not self.stop.is_set() and not self.scan_ready.wait(0.5):
                continue
        next_discovery = time.monotonic() + 5
        # Keep the shared Matrix consumer and the Worker start identity.
        # Submit at most one turn per room, including recovered task turns.
        running = {}
        try:
            while not self.stop.is_set():
                for room, thread in list(running.items()):
                    if not thread.is_alive():
                        thread.join()
                        del running[room]
                if self.managed and time.monotonic() >= next_discovery:
                    try:
                        self.flush_handoff_context(running)
                        self.recover_tasks(busy_rooms=running)
                    except (RecoveryConflict, RecoveryUnavailable) as error:
                        trace_event("task.scan_pending", error_type=type(error).__name__)
                    next_discovery = time.monotonic() + 5
                self.schedule_rooms(running)
                self.stop.wait(0.2)
        finally:
            self.stop.set()
            for thread in running.values():
                thread.join()

    def schedule_rooms(self, running):
        with self.journal.lock:
            pending = list(self.journal.data["events"].items())
        legacy_busy = any(
            item.get("outbox_before") is not None and not item.get("room_workspace")
            and item["event"]["room_id"] in running
            and item["status"] not in {"completed", "superseded"}
            for _, item in pending
        )
        recovered_by_source = {}
        if self.managed:
            for recovery_id, record in pending:
                event = record["event"]
                if event.get("recovery") and record["status"] not in {"completed", "superseded"}:
                    for source_id in event.get("session_source_event_ids", ()):
                        recovered_by_source[event["room_id"], source_id] = (recovery_id, record)
        considered = set(running)
        for event_id, record in pending:
            if self.stop.is_set() or (not self.managed and running):
                break
            event = record["event"]
            room = event["room_id"]
            if room in considered or record["status"] in {"completed", "superseded"}:
                continue
            if self.managed and not event.get("recovery") and event_id not in self.managed.available:
                continue
            # The retained notification wakes the same Task and cannot be
            # committed until its canonical execution opens the native session.
            # Run that execution at the notification's place in the room queue.
            replacement = recovered_by_source.get((room, event_id))
            if replacement and event.get("coordination_session", "").startswith("coordination-task:"):
                event_id, record = replacement
            considered.add(room)
            if record.get("model_retry_at", 0) > time.time():
                continue
            legacy = "outbox_before" in record and not record.get("room_workspace")
            if legacy and legacy_busy:
                continue
            thread = threading.Thread(target=self.process_room, args=(event_id, record))
            try:
                thread.start()
            except RuntimeError as error:
                trace_event("room.dispatch_deferred", room_id=room, error=str(error))
                self.stop.wait(2)
                break  # Leave the durable input queued for the next scan.
            running[room] = thread
            legacy_busy = legacy_busy or legacy

    def process_room(self, event_id, record):
        try:
            self.process(event_id, record)
            record.pop("model_retry_at", None)
        except Exception as error:
            detail = error.stderr if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
            trace_event("delivery.failed", event_id=event_id, error_type=type(error).__name__, error=detail[:4096])
            if isinstance(error, CodexError) and error.http_status == 429:
                record["model_retry_at"] = time.time() + 30
                self.journal.save()
                trace_event("model.retry_deferred", event_id=event_id, http_status=429, retry_delay_seconds=30)
                return
            print(f"[agentteams-codex] delivery pending: {type(error).__name__}", flush=True)
            self.stop.wait(2)


def main():
    if os.getenv("AGENTTEAMS_MATRIX_E2EE", "0").lower() in {"1", "true"}:
        raise RuntimeError("Codex bridge does not support Matrix E2EE")
    bridge = Bridge()
    if not bridge.managed:
        from agentteams_receipts import serve
        receipts = bridge.manager_receipts or Receipts(bridge.home.parent)
        threading.Thread(target=serve, args=(receipts, "codex"),
                         kwargs={"wake": bridge.manager_receipt_wake}, daemon=True).start()

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            ready = bool(bridge.last_sync and time.time() - bridge.last_sync < 90)
            body = json.dumps(
                {"ok": ready, "runtime": "codex", "active": bool(bridge.room_turns)}
            ).encode()
            self.send_response(
                200
                if self.path == "/healthz" and ready
                else 503 if self.path == "/healthz" else 404
            )
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(
        ("0.0.0.0", int(os.getenv("AGENTTEAMS_CONSOLE_PORT", "8088"))), Health
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: bridge.stop.set())
    try:
        bridge.run()
    finally:
        server.shutdown()
