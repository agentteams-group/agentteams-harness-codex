"""Small synchronous client for the pinned Codex App Server JSON-RPC API."""

from collections import deque
from contextlib import nullcontext
import json
import os
from pathlib import Path
import queue
import signal
import shutil
import subprocess
import threading
import time
try:
    from runtime_observability import event as trace_event
except ImportError:
    def trace_event(*args, **kwargs):
        pass


class CodexError(RuntimeError):
    def __init__(self, message, *, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class RequestRejected(CodexError):
    """The request failed before dispatch or was explicitly rejected by the server."""


class Client:
    def __init__(self, workspace: Path, *, command=None, env=None, timeout=60, trace_context=None, config_args=(),
                 workspace_prompt=None, bailian_summaries=False):
        self.approval_policy = (os.environ if env is None else env).get('CODEX_APPROVAL_POLICY', 'never')
        self.trace_context = {key: value for key, value in (trace_context or {}).items()
                              if key in {"traceparent", "tracestate"} and isinstance(value, str)}
        if workspace_prompt is not None and not hasattr(os, "memfd_create"):
            raise CodexError("Agent workspace prompts require the Linux AgentTeams App Server")
        if workspace_prompt is not None:
            config_args = (*config_args, "-c", "otel.log_user_prompt=false")
        prompt_source = nullcontext() if workspace_prompt is None else os.fdopen(os.memfd_create("agentteams-prompt"), "w+b")
        with prompt_source as prompt:
            fds = ()
            if prompt is not None:
                prompt.write(workspace_prompt.encode("utf-8"))
                prompt.flush()
                prompt.seek(0)
                fd = prompt.fileno()
                fds = (fd,)
                env = {**(os.environ if env is None else env), "AGENTTEAMS_CODEX_WORKSPACE_PROMPT": f"/proc/self/fd/{fd}"}
            self.proc = subprocess.Popen(
                [*(command or (["codex-app-server"] if shutil.which("codex-app-server") else ["codex", "app-server"])), *config_args],
                cwd=workspace,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                pass_fds=fds,
            )
        self.messages = queue.Queue()
        self.pending = deque()
        self.sequence = 0
        self.timeout = timeout
        self.write_lock = threading.Lock()
        threading.Thread(target=self._read, args=(bailian_summaries,), daemon=True).start()
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stderr_reader.start()
        try:
            initialized = self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "agentteams_codex",
                        "title": "AgentTeams Codex Harness",
                        "version": "0.1.0",
                    }
                },
            )
            if workspace_prompt is not None and not initialized.get("userAgent", "").endswith(" AgentTeamsWorkspacePrompt/1"):
                raise CodexError("App Server does not support Agent workspace prompts")
            self.send({"method": "initialized", "params": {}})
        except Exception:
            self.close()
            raise

    def _read_stderr(self):
        for line in self.proc.stderr:
            trace_event("runtime.stderr", component="codex.app-server", detail=line.rstrip()[:4096])

    def _read(self, bailian_summaries=False):
        summary_sources = {}
        try:
            for line in self.proc.stdout:
                received_ns = time.monotonic_ns()
                message = json.loads(line)
                method = message.get("method")
                if method == "item/reasoning/textDelta" or (bailian_summaries and method == "item/reasoning/summaryTextDelta"):
                    params = message.get("params") or {}
                    if not isinstance(params.get("delta"), str) or not params["delta"]:
                        continue
                    if bailian_summaries:
                        # Some gateways mirror the same summary on both channels.
                        key = (params.get("threadId"), params.get("turnId"), params.get("itemId"))
                        index = params.get("contentIndex" if method == "item/reasoning/textDelta" else "summaryIndex")
                        if not isinstance(index, int) or index < 0 or summary_sources.setdefault(key, method) != method:
                            continue
                        if method == "item/reasoning/textDelta":
                            message["method"] = "item/reasoning/summaryTextDelta"
                            params["summaryIndex"] = params.pop("contentIndex")
                    else:
                        # For other providers only timing and routing may leave the reader.
                        message["params"] = {key: params.get(key) for key in ("threadId", "turnId", "itemId")}
                if method in {"item/started", "item/completed", "item/reasoning/textDelta",
                              "item/reasoning/summaryTextDelta", "item/agentMessage/delta"}:
                    message["_agentteams_received_ns"] = received_ns
                self.messages.put(message)
        except (ValueError, OSError) as error:
            self.messages.put(CodexError(f"invalid App Server stream: {error}"))
        finally:
            self.messages.put(CodexError("Codex App Server disconnected"))

    def send(self, message):
        with self.write_lock:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()

    def _receive(self, timeout):
        try:
            message = self.messages.get(timeout=max(0.01, timeout))
        except queue.Empty:
            raise TimeoutError("Codex App Server response timed out") from None
        if isinstance(message, Exception):
            raise message
        return message

    def request(self, method, params, *, timeout=None):
        self.sequence += 1
        request_id = self.sequence
        message = {"id": request_id, "method": method, "params": params}
        if self.trace_context:
            message["trace"] = self.trace_context
        self.send(message)
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Codex App Server {method} timed out")
            message = self._receive(deadline - time.monotonic())
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RequestRejected(
                        f"{method}: {message['error'].get('message', 'RPC error')}"
                    )
                return message.get("result", {})
            self.pending.append(message)

    def next_event(self, timeout=1):
        return self.pending.popleft() if self.pending else self._receive(timeout)

    def open_thread(self, thread_id, workspace, model, instructions):
        params = {
            "cwd": str(workspace),
            "model": model,
            "developerInstructions": instructions,
            "approvalPolicy": self.approval_policy,
            "sandbox": os.getenv("CODEX_SANDBOX_MODE", "workspace-write"),
        }
        if thread_id:
            params["threadId"] = thread_id
        method = "thread/resume" if thread_id else "thread/start"
        for attempt in range(2):
            try:
                return self.request(method, params)["thread"]
            except CodexError as error:
                # A cold required-MCP handshake can time out before any model
                # turn starts. Retrying this boundary cannot replay tool work.
                if attempt or "required MCP servers failed to initialize" not in str(
                    error
                ):
                    raise
                time.sleep(1)

    def start(self, thread_id, text, image=None):
        inputs = [{"type": "text", "text": text}]
        if image:
            inputs.append({"type": "localImage", "path": str(image)})
        return self.request("turn/start", {"threadId": thread_id, "input": inputs})[
            "turn"
        ]

    def control(self, method, thread_id, turn_id, text="", *, image=None):
        params = {"threadId": thread_id}
        if method == "turn/steer":
            inputs = [{"type": "text", "text": text}]
            if image is not None:
                inputs.append({"type": "localImage", "path": str(image)})
            params.update(expectedTurnId=turn_id, input=inputs)
        else:
            params["turnId"] = turn_id
        return self.request(method, params)

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Kill the process group, including tools/MCP children.
                os.killpg(self.proc.pid, signal.SIGTERM)
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait()
        # App Server can exit while a background plugin fetch is still alive.
        # Reap the entire owned process group even after a clean parent exit.
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.stdout.close()
        self.stderr_reader.join(timeout=2)
        self.proc.stderr.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def collect_answer(answers, item, *, allow_empty=False):
    kind = item.get("type")
    if kind == "agentMessage" and item.get("phase") != "commentary":
        answers.append(item.get("text", ""))
    elif allow_empty and kind in {"commandExecution", "mcpToolCall", "fileChange"}:
        # A reply-optional turn does not publish unlabelled narration that
        # preceded a tool call. A later final answer can still be public.
        answers.clear()


def final_answer(answers, *, allow_empty=False):
    if answers and answers[-1].strip() == "NO_REPLY":
        return "NO_REPLY"
    # A marked final item supersedes any pre-tool narration.
    if answers and answers[-1].strip().partition("\n")[0].strip() == "PUBLIC_REPLY":
        from leader_room_input import leader_result
        return leader_result(answers[-1])
    answer = "\n".join(filter(None, answers))
    return answer if allow_empty or answer.strip() else "Codex completed the task."


def completed_answer(thread, event_id, *, terminal_only=False, allow_empty=False):
    """Recover only terminal turns belonging to this Matrix event."""
    marker = f"[AgentTeams event {event_id}]"
    for turn in reversed(thread.get("turns", [])):
        if not any(
            marker in json.dumps(item, ensure_ascii=False)
            for item in turn.get("items", [])
            if item.get("type") == "userMessage"
        ):
            continue
        status = turn.get("status")
        if status == "completed":
            answers = []
            for item in turn.get("items", []):
                collect_answer(answers, item, allow_empty=allow_empty)
            return final_answer(answers, allow_empty=allow_empty)
        if terminal_only:
            return None
        return f"Codex turn {turn.get('id', '')} was {status}; execution was not replayed. Send a new message to continue."
    return None
