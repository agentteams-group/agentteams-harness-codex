"""Bind Codex Matrix admission to the Worker ledger and the current room membership."""
import hashlib
from .topics import discover_topics
import json
import os
from .subscription import member_runtime
from pathlib import Path
import shutil
import tempfile
import time
from urllib.error import HTTPError

from agentteams_receipts import Receipts
from leader_room_input import leader_room_input
from matrix_channel import matrix_transaction_id, outbox_transaction_key
from matrix_bridge import (changed_outbox_files, reply_mention_user_ids, snapshot_outbox,
                           source_agent_reply_user_id, workspace_output_path)
from task_coordination import NotificationUnavailable, requires_room_history
from task_operation import admitted_calls, result_bytes
from task_recovery import Recovery, RecoveryConflict, RecoveryUnavailable
from worker_matrix_delivery import confirm_bound
from worker_matrix_history import history_blocking
from worker_matrix_raw import RawWorkerSync, publish_raw_saved, raw_room_history, require_unencrypted_room
from .tool_progress import private_inspection, continuation_reply, run_id
from worker_sessions import WorkerSessions
from worker_matrix_state import WorkerMatrix, dispatch_input, matrix_event_key

from .admission import NativeAdmissionBlocked
from .chat_context import compatible_provider, compatible_room_thread
from .native_input import commit_source, rollout_digest, rollout_metadata
from .task_protocol import InactiveTaskPhase, common


ADMISSION_FAILURE = "处理失败：此前的任务操作尚需核验，本轮已停止。后续消息可以继续处理。"


def recoverable_operation(execution):
    operation = (execution.get("checkpoint") or {}).get("operation") or {}
    calls = admitted_calls(operation)
    # A control needs its native consume/retire decision as well as a tool return.
    if (operation.get("state") == "started" and calls
            and all(call.get("name") and call["name"] != "codex.control" for call in calls)):
        return operation.get("id")
    return None


def turn_slot(event):
    # Recovered tasks and their notifications resume the same room conversation.
    if ManagedMatrix.room_conversation(event):
        return event["room_id"]
    return event.get("coordination_session") or event["event_id"]


def session_workspace(root, event):
    return root / ".rooms" / hashlib.sha256(turn_slot(event).encode()).hexdigest()


class ManagedMatrix:
    def __init__(self, bridge, decode):
        self.bridge = bridge
        self.decode = decode
        self.matrix = WorkerMatrix(member_runtime(), device_delivery=True)
        self.receipts = Receipts(bridge.home.parent)
        self.joined = set()
        self.available = set()
        self.receipt_checks = {}
        self.scan_confirmed = False
        self.degraded_history_rooms = set()
        self.raw = RawWorkerSync(self.matrix, bridge.matrix, bridge.user_id, self.classify, self.observe,
                                 event_types=("m.room.message", "org.agentteams.coordination"),
                                 observe_live=getattr(bridge, "observe_prompt_inputs", None))

    def refresh_membership(self):
        bridge = self.bridge
        joined = set(bridge.matrix.request("GET", "/_matrix/client/v3/joined_rooms")["joined_rooms"])
        for room in joined:
            bridge.rooms.setdefault(room, "team")
        self.joined = joined
        return joined

    def observe(self, payload):
        bridge = self.bridge
        dm = ((bridge.config.get("matrix") or {}).get("transport") or {}).get("dm") or {}
        direct_senders = set(dm.get("allowFrom") or []) if dm.get("policy") != "disabled" else set()
        admin = (bridge.config.get("team") or {}).get("admin") or {}
        bridge.join_invites(payload, bridge.agent_ids | direct_senders | {admin.get("matrixUserId", "")})
        joined = self.refresh_membership()
        discover_topics(bridge, {"rooms": {"join": {r:d for r,d in payload.get("rooms", {}).get("join", {}).items() if r in joined},
                                           "leave": payload.get("rooms", {}).get("leave", {})}})
        for room, data in payload.get("rooms", {}).get("join", {}).items():
            if room not in joined:
                continue
            for event in data.get("timeline", {}).get("events", []):
                if event.get("type") == "m.room.message" and event.get("sender") != bridge.user_id:
                    self.receipts.enqueue(room, event.get("event_id", ""), "received")
        return joined

    def event(self, room, raw):
        if room not in self.joined:
            return None
        bridge = self.bridge
        policy = (bridge.config.get("desired") or {}).get("channelPolicy") or {}
        # Runtime refresh only reloads configured rooms. A verified joined Task
        # room remains a group even when absent from that refreshed projection.
        owner = vars(bridge).get("topic_owners", {}).get(room)
        if owner and owner != raw.get("sender"):
            return None
        personal = bridge.rooms.setdefault(room, "team") == "personal"
        deny_key = "dmDenyExtra" if personal else "groupDenyExtra"
        domain = os.environ["AGENTTEAMS_MATRIX_DOMAIN"]
        denied = {value if value == "*" or (value.startswith("@") and ":" in value)
                  else f"@{value.lstrip('@')}:{domain}" for value in policy.get(deny_key) or []}
        if "*" in denied or raw.get("sender") in denied:
            return None
        content = raw.get("content") or {}
        if "org.agentteams.coordination" in content:
            # Pinned transport decoders may not compare the native ID. A retry
            # must not re-admit a previous delivery of the same logical event.
            from task_coordination import notification
            if (raw.get("unsigned") or {}).get("redacted_because"):
                return None
            try:
                packet = notification(content, room, raw["sender"], bridge.user_id, event_id=raw["event_id"])
            except ValueError:
                return None
            return {"room_id": room, "sender": raw["sender"], "event_id": raw["event_id"],
                    "body": packet["text"], "kind": "text", "coordination_session": packet["session_id"],
                    "_task_protocol_meta": {**packet.get("meta", {}), "otel_carrier": content.get("com.agentteams.trace", {})}}
        if raw.get("type") == "org.agentteams.coordination":
            return None
        transport = (bridge.config.get("matrix") or {}).get("transport") or {}
        dm = transport.get("dm") or {}
        sender_policy = dm.get("policy") if personal else transport.get("groupPolicy")
        allow = (dm.get("allowFrom") if personal else transport.get("groupAllowFrom")) or []
        allowed = None
        if sender_policy == "disabled":
            allowed = set()
        elif sender_policy and sender_policy != "open" and "*" not in allow:
            allowed = set(allow)
        payload = {"rooms": {"join": {room: {"timeline": {"events": [raw]}}}}}
        events = self.decode(payload, bridge.rooms, bridge.user_id, bridge.agent_ids, allowed)
        if events:
            return events[0]
        if (personal or bridge.config.get("member", {}).get("role") != "team_leader"
                or (allowed is not None and raw.get("sender") not in allowed)):
            return None
        intake = leader_room_input(room, raw, bridge.user_id, bridge.agent_ids, bridge.matrix.request)
        if not intake:
            return None
        # Reuse the text decoder after the Controller authorized the alternative
        # group ingress. The retained Matrix event and room type stay unchanged.
        events = self.decode(payload, {room: "personal"}, bridge.user_id, bridge.agent_ids, allowed)
        return {**events[0], "leader_intake": intake} if events else None

    def classify(self, room, raw):
        event = self.event(room, raw)
        if event:
            session = event.get("coordination_session", "")
            if session.startswith("coordination-task:"):
                return "task_notification", session.split(":", 2)[1]
            if event.get("leader_intake"):
                return "message", None, True
            return "message", None
        return None

    def control(self, event):
        if self.bridge.task_supplement(event):
            event = {**event, "body": "/steer " + event["body"]}
        control = event.get("execution_control")
        verb = event["body"].partition(" ")[0]
        if control is None and "answer" not in event and verb not in {"/cancel", "/steer", "/approve", "/reject", "/answer"}:
            return False
        active = self.bridge.room_turns.get(event["room_id"], {})
        if (isinstance(control, dict) and control.get("action") == "steer"
                and control.get("run_id") != active.get("event", {}).get("event_id")):
            return False  # A late supplement remains ordinary work.
        key = event["shared_key"]
        claim = self.matrix.message_claim(key)
        if claim["recovery"] != "resume":
            return True
        identity = claim["identity"]
        call = {"id": event["event_id"], "name": "codex.control", "arguments": {
            "room": event["room_id"], "control": control, "verb": verb}}
        op = "tools:" + Recovery.digest([key, [call]])
        if op in ((claim["execution"].get("checkpoint") or {}).get("completed_steps") or []):
            return False
        op = self.matrix.message_begin_tools(identity, [call])
        event["control_execution"] = (identity, op)
        consumed = self.bridge.handle_control(event)
        if not event.pop("awaiting_native_control", False):
            self.confirm_control(event, "no native action", retire=consumed)
        return consumed

    def confirm_control(self, event, result, *, retire):
        identity, operation = event["control_execution"]
        self.matrix.message_finish_tools(identity, operation, [{"id": event["event_id"], "content": result}])
        if retire:
            self.matrix.message_cancel(identity)

    def poll(self):
        self.raw.client = self.bridge.matrix
        snapshot, failures = self.raw.poll()
        # The raw poll verified the bound Worker's account and device. Flush
        # through that same transport, including after credential rotation.
        self.receipts.flush(self.raw.client.request)
        events = []
        state = snapshot["state"]
        failures = dict(failures)
        self.degraded_history_rooms = {room for room, coverage in state["rooms"].items()
                                       if coverage.get("gaps") and not history_blocking(snapshot, room)}
        for stale in self.receipt_checks.keys() - set(state["pending"]):
            self.receipt_checks.pop(stale, None)
        cached = self.matrix.read_batch(state["pending"]) if snapshot.get("input_batch") is True else {}
        for key in state["pending"]:
            item = None
            try:
                item = cached[key] if key in cached else self.matrix.input(key)
                if not item:
                    raise RecoveryConflict("Missing retained Matrix input")
                event = self.pending_event(snapshot, key, item)
                if event:
                    events.append(event)
            except (RecoveryConflict, RecoveryUnavailable, NotificationUnavailable, HTTPError) as error:
                # Keep the item durable and pending. A room policy/authority
                # failure must not discard healthy events already in this batch.
                if item and item.get("intent") == "message":
                    self.matrix.message_recovery_failed(key)
                failures.setdefault(item.get("room_id", key) if item else key, error)
        self.available = {event["event_id"] for event in events}
        if not failures and not any(history_blocking(snapshot, room) for room in state["rooms"]):
            self.scan_confirmed = True
        return events, failures

    def pending_event(self, snapshot, key, item):
        room = item["room_id"]
        if room not in self.joined or (history_blocking(snapshot, room, item)
                                       and requires_room_history(item, self.bridge.user_id)):
            return None
        self.raw.require_room(room)
        raw = {**dispatch_input(item)["input"], "room_id": room, "event_id": item["event_id"]}
        event = self.event(room, raw)
        if not event or (item["intent"] == "task_notification" and item.get("native_commit")):
            return None
        if item["intent"] not in {"message", "task_notification"}:
            return None
        event = {**event, "shared_key": key}
        if item["intent"] == "message":
            execution = item.get("execution") or {}
            cp = execution.get("checkpoint") or {}
            if (execution.get("state") == "cancelled" or cp.get("delivery") == "delivered"
                    or (cp.get("operation") or {}).get("state") == "unknown"):
                return None
            if (cp.get("operation") or {}).get("state") == "started":
                # Check storage on the room thread, never during shared sync.
                if not recoverable_operation(execution) or time.monotonic() < self.receipt_checks.get(key, 0):
                    return None
                return event
            self.receipt_checks.pop(key, None)
            # The current request's exact saved result is authoritative.
            # Retrying its delivery never replays a slash command or tool.
            if not item.get("promoted_for") and cp.get("delivery") != "pending" and self.control(event):
                return None
        return event

    def schedule(self, events):
        journal = self.bridge.journal
        with journal.lock:
            changed = False
            for event in events:
                if hashlib.sha256(event["room_id"].encode()).hexdigest() in journal.data.get("purged_topics", {}):
                    continue
                key = event["event_id"]
                old = journal.data["events"].get(key)
                if old and old["event"].get("shared_key"):
                    continue
                record = {"event": event, "status": "queued"}
                if old and old["status"] != "queued":
                    # The retained legacy entry is evidence of a possible native
                    # effect. Never use its local completion as shared authority.
                    record["legacy_status"] = old["status"]
                journal.data["events"][key] = record
                changed = True
            if changed:
                journal.save()

    def commit_for_turn(self, client, thread_id, event, *, active_turn_id=None):
        matrix = self.matrix
        room = event["room_id"]
        # Controller recovery can discover newly assigned work while Matrix
        # sync is still processing earlier rooms.
        if room not in self.joined and room not in self.refresh_membership():
            raise RecoveryConflict("Worker left the Matrix room")
        work = event.get("recovery")
        if work:
            snapshot = matrix.load()
            keys = snapshot["state"]["pending"]
        else:
            keys = [event["shared_key"]]
        for key in keys:
            view = matrix.native_input(key)
            item = view["input"]
            if item["room_id"] != room:
                continue
            if work:
                wanted = {"kind": "task", "team_id": work["team_id"], "task_id": work["task_id"]}
                if item.get("intent") != "task_notification" or item.get("work") != wanted or item.get("native_commit"):
                    continue
                source = {**item["input"], "room_id": room, "event_id": item["event_id"]}
                if self.classify(room, source) != ("task_notification", work["task_id"]):
                    continue
            elif key != matrix_event_key(room, event["event_id"]):
                raise RecoveryConflict("Retained Matrix input does not match Codex turn")
            commit_source(client, self.bridge.home, thread_id, matrix, key, view, self.bridge.persist_codex,
                          active_turn_id=active_turn_id)
            self.receipts.enqueue(room, item["event_id"], "received")
            self.receipts.committed([item["event_id"]])

    def remember_message(self, event, thread_id):
        identity = event["message_execution"]
        work = {"kind": "message", "event_key": identity["event_key"]}
        sessions = WorkerSessions(member_runtime(), recovery=self.matrix.recovery)
        view = sessions.load(work)
        if (view["checkpoint_digest"] == event["checkpoint_digest"]
                and view["config_generation"] == event["config_generation"]):
            digest = rollout_digest(self.bridge.home, thread_id)
            if digest:
                sessions.remember(work, view, identity, thread_id, digest, int(time.time()) + 86400)

    def save_outputs(self, identity, event, answer, outputs, *, workspace=None):
        """Save immutable bytes before the first upload. Ambiguous sends stay fenced."""
        bridge = self.bridge
        if not outputs:
            return self.matrix.message_save_reply(identity, answer)
        room, event_id = event["room_id"], event["event_id"]
        source = source_agent_reply_user_id(event, bridge.agent_ids, bridge.user_id)
        client = bridge.matrix
        account = client.request("GET", "/_matrix/client/v3/account/whoami")
        if account.get("user_id") != bridge.user_id or not account.get("device_id"):
            raise RecoveryConflict("Matrix attachment credential belongs to a different Worker")
        require_unencrypted_room(client, room)
        with tempfile.TemporaryDirectory() as directory:
            files, calls = [], []
            for relative in outputs:
                original = workspace_output_path(workspace or bridge.workspace, relative)
                path = Path(directory) / str(len(files)) / original.name
                path.parent.mkdir()
                shutil.copyfile(original, path)
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                files.append(path)
                calls.append({"id": relative, "name": "matrix.send_file", "arguments": {"room": room, "sha256": digest}})
            operation = self.matrix.message_begin_tools(identity, calls, reply=answer,
                                                        output_bytes=(p.read_bytes() for p in files))
            def check_room():
                self.matrix.message_pending_tools(identity, operation)
                require_unencrypted_room(client, room)
            results = []
            for call, path in zip(calls, files):
                check_room()
                key = outbox_transaction_key(room, event_id, call["id"], call["arguments"]["sha256"])
                sent = client.send_file(room, path, event_id, key,
                                        [source] if source else [], bool(source), before_send=check_room)
                if not isinstance(sent, str) or not sent.startswith("$") or len(sent) == 1:
                    raise RecoveryConflict("Matrix media delivery requires verification")
                results.append({"id": call["id"], "content": {**call["arguments"], "event_id": sent}})
            return self.matrix.message_finish_tools(identity, operation, results, deliver_result=True)

    @staticmethod
    def room_conversation(event):
        # Verified task phases share the room conversation. Background runs
        # (including assistant digests) keep their own protocol session.
        meta = (event.get("_task_protocol_meta") or {}).get("teamharness_coordination") or {}
        return (bool(event.get("recovery")) or
                not (event.get("coordination_session") or event.get("_task_protocol_meta")) or
                meta.get("kind") in {"handoff", "task_assigned", "task_submitted", "main_task_ready"})

    def room_thread(self, event):
        if not self.room_conversation(event):
            return None
        data = self.bridge.journal.data
        binding = data.get("room_threads", {}).get(event["room_id"])
        if not binding or binding["owner"] != self.bridge.user_id:
            return None
        previous = data["events"].get(binding["event_id"])
        if not previous or previous["status"] != "completed" or previous["event"]["room_id"] != event["room_id"]:
            return None
        # A task-specific steer must not become the next node's instructions.
        task, prior = event.get("recovery"), previous["event"].get("recovery")
        if task and prior and previous.get("supplement_event_id"):
            if any(prior.get(key) != task[key] for key in ("team_id", "task_id")):
                return None
        thread = previous.get("thread_id")
        if binding["digest"] and rollout_digest(self.bridge.home, thread) == binding["digest"]:
            return compatible_room_thread(self.bridge.home, thread, self.bridge.config)

    def remember_room_thread(self, record):
        event = record["event"]
        if not self.room_conversation(event) or record.get("stopped"):
            return
        digest = rollout_digest(self.bridge.home, record.get("thread_id"))
        if digest:
            self.bridge.journal.data.setdefault("room_threads", {})[event["room_id"]] = {
                "owner": self.bridge.user_id,
                "event_id": event["event_id"], "digest": digest}

    def task_room_session(self, room):
        # Only locally claimed Task assignments bind a room to a Worker thread.
        # Historical journals already contain these records.
        for record in reversed(list(self.bridge.journal.data["events"].values())):
            event = record["event"]
            work = event.get("recovery")
            if not work or event["room_id"] != room or event["sender"] != self.bridge.user_id:
                continue
            thread = record.get("thread_id")
            match = rollout_metadata(self.bridge.home, thread)
            if not match or not compatible_provider(match[1], self.bridge.config):
                return None
            cwd = Path(match[1]["cwd"])
            if cwd.is_dir() and any(p.name == work["task_id"] and p.parent.name == "tasks"
                                    for p in (cwd, *cwd.parents)):
                return thread, cwd
            return None

    def message_turn(self, record):
        matrix = self.matrix
        event = record["event"]
        key = event["shared_key"]
        entry = matrix.message(key)
        if entry["recovery"] == "backfill":
            return
        operation = None
        if entry["recovery"] == "verify":
            from native_tool_returns import load
            execution = entry["execution"]
            operation = recoverable_operation(execution)
            if not operation or time.monotonic() < self.receipt_checks.get(key, 0):
                return
            self.receipt_checks[key] = time.monotonic() + 60
            stored = load({"event_key": key, "generation": execution["generation"]}, operation)
            if not stored:
                return
            result_bytes(execution["checkpoint"], operation, stored["results"])
            # The SDK rechecks ownership and commits the staged return on claim.
        claim = matrix.message_claim(key)
        if operation and claim["recovery"] == "resume":
            checkpoint = claim["execution"].get("checkpoint") or {}
            if operation not in (checkpoint.get("completed_steps") or []):
                raise RecoveryConflict("Staged tool return was not committed")
        identity = claim["identity"]
        if claim["recovery"] == "resume" and record.get("native_admission_failed"):
            # Admission failed before the previous process could persist its failure reply.
            claim = matrix.message_save_reply(identity, ADMISSION_FAILURE)
        elif claim["recovery"] == "resume":
            if record.get("legacy_status") and not claim["execution"].get("checkpoint"):
                matrix.message_checkpoint(identity, {"version": 1, "operation": {"state": "unknown",
                    "id": "legacy-codex:" + key, "evidence": "Previous Codex admission: " + record["legacy_status"]}})
                return
            work = {"kind": "message", "event_key": key}
            sessions = WorkerSessions(member_runtime(), recovery=matrix.recovery)
            view = sessions.load(work)
            if view["generation"] != identity["generation"] or view["checkpoint_digest"] != claim["checkpoint_digest"]:
                raise RecoveryConflict("Matrix work changed before native session selection")
            ref = (view.get("cache") or {}).get("native_ref")
            if not sessions.usable(view, ref, rollout_digest(self.bridge.home, ref)):
                ref = None
            current = {**event, "message_execution": identity, "thread_id": ref,
                       "checkpoint_digest": claim["checkpoint_digest"], "config_generation": view["config_generation"]}
            # Execution recovery takes precedence. A new message can continue
            # the last settled conversation without reusing its execution.
            fresh = not view.get("cache") and not claim["execution"].get("checkpoint")
            if fresh:
                current["thread_id"] = self.room_thread(event)
                current["room_continuation"] = bool(current["thread_id"])
            if not event.get("coordination_session") and not event.get("_task_protocol_meta"):
                session = self.task_room_session(event["room_id"])
                if session:
                    task_ref, current["room_workdir"] = session
                    if fresh and event["room_id"] not in self.bridge.journal.data.get("room_threads", {}):
                        current["thread_id"] = task_ref
            if (current["thread_id"] is None and current["room_id"] not in getattr(self, "degraded_history_rooms", ())
                    and requires_room_history(claim["input"], self.bridge.user_id)):
                history = raw_room_history(self.bridge.matrix, matrix, self.bridge.user_id, event["room_id"],
                                           event["event_id"], self.event)
                if history:
                    current["room_history"] = history
            if claim["execution"].get("checkpoint"):
                current["body"] += "\n" + claim["resume_text"]
            matrix.message_current(identity)
            root = self.bridge.workspace
            if "outbox_before" not in record:
                record["room_workspace"] = True
            workspace = root
            if record.get("room_workspace"):
                workspace = current.get("room_workdir") or session_workspace(root, event)
                workspace.mkdir(parents=True, exist_ok=True)
                current["message_workspace"] = workspace
            if "outbox_before" not in record:
                record["outbox_before"] = snapshot_outbox(workspace)
                self.bridge.journal.save()
            try:
                answer = self.bridge.run_turn(current, record)
            except NativeAdmissionBlocked:
                record.pop("task_presentation", None)
                record["native_admission_failed"] = True
                self.bridge.journal.save()
                claim = matrix.message_save_reply(identity, ADMISSION_FAILURE)
            except InactiveTaskPhase:
                # The Controller's phase receipt is terminal. Retire this
                # admitted input instead of retrying it ahead of new work.
                matrix.message_cancel(identity)
                record["status"] = "superseded"
                self.bridge.journal.save()
                return
            else:
                self.bridge.persist_codex(workspace=workspace if workspace.is_relative_to(root) else None)
                if record.get("stopped"):
                    matrix.message_cancel(identity)
                    record["status"] = "completed"
                    self.bridge.journal.save()
                    if record.get("direct"):
                        self.bridge.execution_status(event, "stopped")
                    return
                if (event.get("_task_protocol_meta") or {}).get("teamharness_coordination", {}).get("kind") == "assistant_digest":
                    matrix.message_cancel(identity)
                    record["status"] = "completed"
                    self.bridge.journal.save()
                    return
                self.remember_room_thread(record)
                if answer.strip() in {"", "NO_REPLY"}:
                    claim = matrix.message_save_reply(identity, "NO_REPLY")
                else:
                    outputs = changed_outbox_files(workspace, record["outbox_before"])
                    claim = self.save_outputs(identity, event, answer, outputs, workspace=workspace)
        if claim["recovery"] != "deliver":
            return
        notification = (event.get("_task_protocol_meta") or {}).get("teamharness_coordination") or {}
        if notification.get("kind") == "assistant_digest":
            matrix.message_cancel(identity)
            record["status"] = "completed"
            self.bridge.journal.save()
            return
        # A model can describe a plan without calling the planning tool.
        # Only the Controller can confirm the plan or retry this delivery.
        missing_receipt = notification.get("id") and record.get("task_presentation") is None
        unconfirmed_handoff = (missing_receipt and notification.get("kind") == "handoff"
                               and not record.get("native_admission_failed"))
        if unconfirmed_handoff or record.get("task_presentation") == "" or claim["saved_result"].strip() == "NO_REPLY":
            if unconfirmed_handoff or (missing_receipt and notification.get("kind") == "main_task_ready"):
                result = common(self.bridge.plugin, "task_native").invoke({
                    "operation": "admit_event", "action": "retry",
                    "eventId": notification["id"], "nativeEventId": event["event_id"]})
                if not any(result.get(k) is True for k in ("settled", "retry_queued", "reused", "replaced", "failed")):
                    raise RecoveryUnavailable("Task phase has no confirmed disposition")
            # The canonical receipt stays in durable execution/native history.
            # A silent control phase produces no Matrix chat event at all.
            matrix.message_complete(identity)
            record["status"] = "completed"
            self.bridge.journal.save()
            return
        cp = claim["execution"]["checkpoint"]
        def bind(next_cp):
            saved = matrix.message_checkpoint(identity, next_cp)
            confirm_bound(saved["execution"], identity, member_runtime(), next_cp)
        room = event["room_id"]
        text = claim["saved_result"]
        content = {"m.relates_to": {"m.in_reply_to": {"event_id": event["event_id"]}},
                   "org.agentteams.run_id": run_id(event), **continuation_reply(event, record)}
        if isinstance(record.get("task_presentation"), str):
            # Business replies use their durable business body; control-only
            # phases have completed without a Matrix message.
            content["org.agentteams.progress_only"] = True
            content["org.agentteams.run"] = {"version": "1", "run_id": run_id(event),
                **content.get("org.agentteams.run", {}),
                "blocks": [{"type": "text", "text": record["task_presentation"]}]}
        source = source_agent_reply_user_id(event, self.bridge.agent_ids, self.bridge.user_id)
        mentions = reply_mention_user_ids(event, text, self.bridge.agent_ids, self.bridge.user_id)
        # The registered Manager is an allowed private sender, but is not a
        # member of the execution Team roster. Direct replies still address it.
        sender = event.get("sender")
        allowed = self.bridge.config.get("matrix", {}).get("transport", {}).get("dm", {}).get("allowFrom", [])
        if (not source and self.bridge.rooms.get(room) == "personal" and sender != self.bridge.user_id
                and sender in allowed and event.get("auto_source_mention") is not True):
            source = sender
            mentions = sorted(set(mentions) | {sender})
        if source:
            content["com.agentteams.auto_source_mention"] = True
        if private_inspection(event) and not record.get("supplement_event_id"):
            content.pop("m.relates_to", None)
        if event.get("coordination_session") and not record.get("native_admission_failed"):
            content["org.agentteams.progress_only"] = True
        elif mentions:
            content["m.mentions"] = {"user_ids": mentions}
        message_id = publish_raw_saved(self.bridge.matrix, room, text, cp, self.bridge.user_id, bind,
                                       content=content, legacy_transaction_id=matrix_transaction_id)
        matrix.message_delivered(identity, message_id)
        if record.get("direct"):
            self.bridge.execution_status(event, "stopped" if record.get("stopped") else "completed", message_id)
        record["status"] = "completed"
        self.bridge.journal.save()
