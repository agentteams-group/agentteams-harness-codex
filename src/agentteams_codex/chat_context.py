"""On-demand Codex context controls. The room scheduler owns native writers."""
import hmac
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from .subscription import member_runtime
from .config import _role, responses_gateway
from .native_input import rollout_digest, rollout_metadata, rollout_path
from .tool_progress import run_id


def compatible_room_thread(home, thread_id, config):
    # The gateway and ChatGPT share a journal, but not a native provider or
    # necessarily a home directory. Never resume the other provider's thread.
    match = rollout_metadata(home, thread_id)
    if match and not compatible_provider(match[1], config):
        return None
    return thread_id


def compatible_provider(metadata, config):
    provider = metadata.get("model_provider")
    if provider not in ("agentteams", "openai"):
        return True  # Legacy rollouts have no provider marker.
    return provider == ("agentteams" if responses_gateway(config) else "openai")


def usage(path):
    """Read the last native model occupancy, never the cumulative session bill."""
    if not path:
        return {}
    # Scan backwards in chunks so old image payloads aren't decoded or retained.
    with path.open("rb") as f:
        end = f.seek(0, os.SEEK_END)
        tail = b""
        first_chunk = True
        while end:
            start = max(0, end - 32768)
            f.seek(start)
            rows = (f.read(end - start) + tail).split(b"\n")
            if first_chunk:
                rows.pop()  # Ignore an unfinished final line from the native writer.
                first_chunk = False
            if start:
                tail = rows.pop(0)[:32768]
            for line in reversed(rows):
                # Replacement history may exceed the chunk size.
                if re.match(rb'^\{(?:\s*"timestamp"\s*:\s*"[^"]*",)?\s*"type"\s*:\s*"compacted"', line):
                    return {}
                if b'"token_count"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("type") == "compacted":
                    return {}
                event = row.get("payload", {})
                if row.get("type") != "event_msg" or event.get("type") != "token_count":
                    continue
                info = event.get("info") or {}
                used = (info.get("last_token_usage") or {}).get("total_tokens")
                window = info.get("model_context_window")
                if type(used) is int and used >= 0 and type(window) is int and window > 0:
                    return {"used_tokens": used, "window_tokens": window}
            end = start
    return {}


def compact_thread(client, thread, stop):
    # Never start a normal turn, replay a message, or fall back to a fresh session.
    result = client.request("thread/resume", {"threadId": thread})
    if result["thread"]["id"] != thread:
        raise RuntimeError("native session mismatch")
    client.request("thread/compact/start", {"threadId": thread})
    deadline = time.monotonic() + 300
    turn = None
    confirmed = False
    while not stop.is_set() and time.monotonic() < deadline:
        try:
            message = client.next_event(timeout=1)
        except TimeoutError:
            continue
        method, params = message.get("method"), message.get("params", {})
        if method and "id" in message:
            client.send({"id": message["id"], "error": {"code": -32601, "message": "Unsupported request"}})
            continue
        if params.get("threadId") != thread:
            continue
        if method == "turn/started":
            turn = params["turn"]["id"]
        elif turn and params.get("turnId") == turn and (
            method == "thread/compacted" or method == "item/completed"
            and params.get("item", {}).get("type") == "contextCompaction"
        ):
            confirmed = True
        elif method == "turn/completed" and turn and params["turn"]["id"] == turn:
            if confirmed and params["turn"]["status"] == "completed":
                return
            raise RuntimeError("native compaction did not complete")
    raise TimeoutError("native compaction timed out")


class ChatContext:
    def __init__(self, bridge):
        self.bridge = bridge
        self.lock = threading.Lock()
        self.queued = {}
        self.compacting = {}
        self.failed = {}
        self.completed = {}

    def _thread(self, room):
        bridge = self.bridge
        if room not in (bridge.managed.joined if bridge.managed else bridge.rooms):
            return None
        if active := bridge.room_turns.get(room):
            return active["thread_id"]
        data = bridge.journal.data
        if not bridge.managed:
            return compatible_room_thread(bridge.home, data["rooms"].get(room), bridge.config)
        binding = data.get("room_threads", {}).get(room)
        if not binding or binding["owner"] != bridge.user_id:
            return None
        previous = data["events"].get(binding["event_id"])
        if previous and previous["status"] == "completed" and previous["event"]["room_id"] == room:
            return compatible_room_thread(bridge.home, previous.get("thread_id"), bridge.config)

    def request(self, room, action):
        with self.lock:
            thread = self._thread(room)
            if not thread:
                bridge = self.bridge
                joined = bridge.managed.joined if bridge.managed else bridge.rooms
                if action == "get" and room in joined and room not in bridge.journal.data.get("room_threads", {}):
                    model = (bridge.config.get("desired") or {}).get("model") or {}
                    window = model.get("contextWindow")
                    # Pinned Codex uses a 272k window with 95% usable space for this gateway model.
                    if window is None and model.get("model") == "qwen3.6-plus":
                        window = 258400
                    if type(window) is int and window > 0:
                        return {"status": "unavailable", "used_tokens": 0, "window_tokens": window}
                return {"status": "unavailable"}
            active = self.bridge.room_turns.get(room)
            job = (self.bridge.running or {}).get(room)
            busy = bool(job and job.is_alive())
            if action == "compact" and not busy and room in self.completed:
                path = rollout_path(self.bridge.home, thread)
                if path and self.completed[room] == (thread, path.stat().st_mtime_ns):
                    action = "get"  # A retry after completion must not compact the same rollout twice.
            if action == "cancel":
                self.queued.pop(room, None)
            if active:
                self.failed.pop(room, None)
            if room in self.compacting or active and active.get("compacting"):
                status = "compacting"
            elif action == "compact" or room in self.queued:
                self.failed.pop(room, None)
                self.queued.setdefault(room, thread)
                status = "queued" if busy else "compacting"
            elif self.failed.get(room) == thread:
                status = "failed"
            else:
                status = "busy" if busy else "ready"
            response = {"status": status}
            if active:
                response["run_id"] = run_id(active["event"])
        stats = usage(rollout_path(self.bridge.home, thread))
        if not stats and status == "ready":
            response["status"] = "unavailable"
        return {**response, **stats}

    def schedule(self, running):
        # Called by the single scheduler under lock, before admitting new work.
        for room, thread in list(self.queued.items()):
            if room in running:
                continue
            job = threading.Thread(target=self._compact, args=(room, thread))
            self.compacting[room] = self.queued.pop(room)
            running[room] = job
            try:
                job.start()
            except RuntimeError:
                # Do not stop Matrix processing on thread exhaustion.
                del running[room], self.compacting[room]
                self.failed[room] = thread

    def _compact(self, room, thread):
        bridge = self.bridge
        try:
            if self._thread(room) != thread or bridge.stop.is_set():
                raise RuntimeError("room session changed")
            binding = bridge.journal.data.get("room_threads", {}).get(room) if bridge.managed else None
            if not rollout_path(bridge.home, thread) or binding and (
                not binding["digest"] or binding["digest"] != rollout_digest(bridge.home, thread)
            ):
                raise RuntimeError("session unavailable")
            config = bridge.config
            key = config.get("desired", {}).get("model", {}).get("gatewayKey", "")
            if not bridge.managed:
                key = os.getenv("CODEX_GATEWAY_KEY") or os.getenv("AGENTTEAMS_WORKER_GATEWAY_KEY") or key
            context = {"role": _role(config), "sourceRoom": room, "sources": []}
            try:
                with bridge.native_client(bridge.workspace, {**os.environ, "CODEX_GATEWAY_KEY": key},
                                          tool_context=context, tool_config=config) as client:
                    compact_thread(client, thread, bridge.stop)
            finally:
                # Even a failed resume can append native rows. Keep the settled
                # binding in sync so the next room message can reuse the thread.
                bridge.persist_codex(include_workspace=False)
                if binding and self._thread(room) == thread:
                    binding["digest"] = rollout_digest(bridge.home, thread)
                    bridge.journal.save()
            path = rollout_path(bridge.home, thread)
            with self.lock:
                self.completed[room] = (thread, path.stat().st_mtime_ns)
        except Exception as exc:
            print(f"[agentteams-codex] context optimization failed: {type(exc).__name__}", flush=True)
            with self.lock:
                self.failed[room] = thread
        finally:
            with self.lock:
                self.compacting.pop(room, None)


def context_handler(bridge):
    class Health(BaseHTTPRequestHandler):
        def reply(self, code, result):
            body = json.dumps(result).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                ready = bool(bridge.last_sync and time.time() - bridge.last_sync < 90)
                return self.reply(200 if ready else 503,
                                  {"ok": ready, "runtime": member_runtime(), "active": bool(bridge.running)})
            self.control()

        def do_POST(self):
            self.control()

        def control(self):
            try:
                url = urlsplit(self.path)
            except ValueError:
                return self.reply(400, {})
            path = "/api/v1/chat/context"
            action = {("GET", path): "get", ("POST", path+"/compact"): "compact",
                      ("POST", path+"/cancel"): "cancel"}.get((self.command, url.path))
            if self.command == "POST" and url.path == path + "/purge":
                return self.purge_topic()
            if not action:
                return self.reply(404, {})
            token = bridge.matrix.token
            auth = self.headers.get("Authorization", "")
            if not token or not hmac.compare_digest(auth.encode(), b"Bearer " + hmac.digest(
                    token.encode(), b"agentteams:chat-context:v1", "sha256").hex().encode()):
                return self.reply(401, {})
            try:
                if action == "get":
                    room, = parse_qs(url.query)["room_id"]
                else:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 4096:
                        return self.reply(400, {})
                    self.connection.settimeout(5)
                    room = json.loads(self.rfile.read(size))["room_id"]
                if not isinstance(room, str) or not room.startswith("!") or len(room) > 512:
                    return self.reply(400, {})
            except (KeyError, TypeError, ValueError, OSError, RecursionError):
                return self.reply(400, {})
            try:
                result = bridge.context.request(room, action)
            except OSError:
                return self.reply(503, {"status": "unavailable"})
            self.reply(200, result)

        def purge_topic(self):
            from .topic_purge import purge
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    return self.reply(400, {})
                self.connection.settimeout(5)
                room = json.loads(self.rfile.read(size))["room_id"]
                if not isinstance(room, str) or not room.startswith("!") or len(room) > 512:
                    return self.reply(400, {})
                token = bridge.matrix.token
                auth = self.headers.get("Authorization", "")
                if not token or not hmac.compare_digest(auth.encode(), b"Bearer " + hmac.digest(
                        token.encode(), ("agentteams:topic-purge:v1:" + room).encode(), "sha256").hex().encode()):
                    return self.reply(401, {})
                if room == (bridge.config.get("member") or {}).get("personalRoomId"):
                    return self.reply(403, {})
                if not purge(bridge, room):
                    return self.reply(409, {"purged": False})
            except Exception:
                return self.reply(503, {"purged": False})
            return self.reply(200, {"purged": True})

        def log_message(self, *_):
            pass

    return Health
