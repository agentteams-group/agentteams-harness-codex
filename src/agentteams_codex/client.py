"""Small synchronous client for the pinned Codex App Server JSON-RPC API."""

from collections import deque
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import queue
from .subscription import member_runtime, public_failure, turn_grant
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
    private = False

    def __init__(self, workspace: Path, *, command=None, env=None, timeout=60, trace_context=None, config_args=(),
                 workspace_prompt=None, bailian_summaries=False, private=False, native_effort=None):
        subscription = not private and member_runtime() == "codex-chatgpt"
        self.private = private or subscription
        self.subscription = subscription
        self._lease_closed = threading.Event()
        self._generation = self._account_id = None
        self.native_effort = native_effort
        self.turn_options = {}
        if subscription:
            if command:
                raise CodexError("ChatGPT requires the trusted Codex App Server")
            command = ["/usr/local/bin/codex-app-server"]
            config_args = (*config_args, "-c", 'model_provider="openai"', "-c", 'cli_auth_credentials_store="ephemeral"',
                           "-c", 'chatgpt_base_url="https://chatgpt.com/backend-api/"')
            env = {k: v for k, v in (os.environ if env is None else env).items()
                   if k not in {"OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_GATEWAY_KEY"}}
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
                    **({"capabilities": {"experimentalApi": True}} if self.private else {}),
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
            if subscription:
                try:
                    grant = turn_grant()
                    self._generation = grant.pop("generation")
                    self._token_digest = hashlib.sha256(grant["accessToken"].encode()).hexdigest()
                    self._account_id = grant["chatgptAccountId"]
                    if not self._lease_current():
                        raise ValueError()
                    threading.Thread(target=self._watch_lease, daemon=True).start()
                    result = self.request("account/login/start", grant)
                    if result.get("type") != "chatgptAuthTokens":
                        raise ValueError()
                except Exception:
                    raise CodexError("ChatGPT authorization required") from None
        except Exception:
            self.close()
            raise

    def _lease_current(self):
        try:
            return (not self._lease_closed.is_set() and bool(self._generation)
                    and Path("/run/at-chatgpt.generation").read_text() == self._generation)
        except OSError:
            return False

    def _watch_lease(self):
        while not self._lease_closed.wait(0.25):
            if not self._lease_current():
                if self.proc.poll() is None:
                    try:
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                return

    def _refresh_subscription(self, message):
        # Never block the event reader (including interrupt and approval).
        response = {"id": message["id"]}
        try:
            previous = (message.get("params") or {}).get("previousAccountId")
            if (not self.subscription or not self._lease_current() or not self._account_id
                    or previous not in (None, self._account_id)):
                raise ValueError()
            grant = turn_grant(self._generation + ":" + self._token_digest)
            if (not self._lease_current() or grant.get("generation") != self._generation
                    or grant.get("chatgptAccountId") != self._account_id
                    or not isinstance(grant.get("accessToken"), str) or not grant["accessToken"]):
                raise ValueError()
            self._token_digest = hashlib.sha256(grant["accessToken"].encode()).hexdigest()
            response["result"] = {"accessToken": grant["accessToken"],
                                  "chatgptAccountId": self._account_id, "chatgptPlanType": None}
        except Exception:
            response["error"] = {"code": -32000, "message": "reauthorize"}
        if not self._lease_closed.is_set():
            try:
                self.send(response)
            except (OSError, ValueError):
                pass

    def _read_stderr(self):
        for line in self.proc.stderr:
            if self.private:
                continue
            trace_event("runtime.stderr", component="codex.app-server", detail=line.rstrip()[:4096])

    def _read(self, bailian_summaries=False):
        summary_sources = {}
        try:
            for line in self.proc.stdout:
                received_ns = time.monotonic_ns()
                message = json.loads(line)
                method = message.get("method")
                if self.private and method in {"turn/completed", "error"}:
                    params = message.get("params") or {}
                    source = params.get("turn") or params
                    if source.get("error"):
                        source["error"] = public_failure(source["error"])
                if self.private and method == "account/chatgptAuthTokens/refresh":
                    threading.Thread(target=self._refresh_subscription, args=(message,), daemon=True).start()
                    continue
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
                    if self.private:
                        raise RequestRejected("Codex request rejected")
                    raise RequestRejected(
                        f"{method}: {message['error'].get('message', 'RPC error')}"
                    )
                return message.get("result", {})
            self.pending.append(message)

    def next_event(self, timeout=1):
        return self.pending.popleft() if self.pending else self._receive(timeout)

    def subscription_options(self, model):
        # A resumed thread can remember prior overrides. Resolve resets against
        # this authenticated App Server rather than the previous session.
        cursor = None
        for _ in range(8):
            page = self.request("model/list", {"cursor": cursor, "includeHidden": False})
            for item in page["data"]:
                if item.get("hidden") or not (item["model"] == model if model else item.get("isDefault")):
                    continue
                if self.native_effort and not any(e["reasoningEffort"] == self.native_effort
                                                  for e in item["supportedReasoningEfforts"]):
                    raise CodexError("Thinking level unavailable for the selected ChatGPT model")
                effort = self.native_effort or item.get("defaultReasoningEffort")
                return {"model": item["model"], **({"effort": effort} if effort else {})}
            cursor = page.get("nextCursor")
            if not cursor:
                break
        if model:
            raise CodexError("Model unavailable for this ChatGPT account")
        return {"effort": self.native_effort} if self.native_effort else {}

    def open_thread(self, thread_id, workspace, model, instructions):
        if getattr(self, "subscription", False) and (thread_id or model or self.native_effort):
            self.turn_options = self.subscription_options(model)
            model = self.turn_options.get("model")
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
        return self.request("turn/start", {"threadId": thread_id, "input": inputs, **getattr(self, "turn_options", {})})[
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
        self._lease_closed.set()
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


def collect_answer(answers, item):
    kind = item.get("type")
    if kind == "agentMessage" and item.get("phase") != "commentary":
        answers.append(item.get("text", ""))
    elif kind in {"commandExecution", "mcpToolCall", "fileChange"}:
        # Providers can omit the commentary phase. A subsequent tool call
        # separates that narration from the final answer segments.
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
                collect_answer(answers, item)
            return final_answer(answers, allow_empty=allow_empty)
        if terminal_only:
            return None
        return f"Codex turn {turn.get('id', '')} was {status}; execution was not replayed. Send a new message to continue."
    return None
