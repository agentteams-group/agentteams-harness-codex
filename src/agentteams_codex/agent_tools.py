"""Agent-owned tools. Each native stdio client gets a private, turn-bound socket."""
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path
import re
import socketserver
import threading

from .task_protocol import dispatch, respond


def shared_remote(server):
    # Only the gateway GitHub service has been verified to support concurrent
    # calls without per-conversation state. Leave other transports to Codex.
    name = server["name"]
    return re.fullmatch(r"github(?:-[a-zA-Z0-9_-]+)?", name) and (
        server.get("url", "").endswith(f"/mcp-servers/{name}/mcp"))


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            request = json.loads(line)
            if request.get("id") is None:
                continue
            response = respond(request, self.server.invoke)
            try:
                self.wfile.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
            except (BrokenPipeError, ConnectionResetError):
                # The turn can end while a remote server is still initializing.
                return


class AgentTools:
    def __init__(self, plugin):
        self.plugin = plugin
        self.lock = threading.Lock()
        self.remotes = {}

    @contextmanager
    def bind(self, scope, barrier, config, key, context=None):
        from .github_mcp import GitHubSession
        def teamharness(request):
            if not scope and request.get("method") == "tools/call":
                raise RuntimeError("A history-only session cannot invoke tools")
            return dispatch(request, self.plugin, scope=scope.path if scope else None,
                            barrier=barrier.path, context=context)

        handlers = {"teamharness": teamharness}
        servers = config.get("desired", {}).get("mcpServers", [])
        with self.lock:
            for server in servers:
                if shared_remote(server):
                    name, url = server["name"], server["url"]
                    remote = self.remotes.get(name)
                    if not remote or (remote.url, remote.key) != (url, key):
                        if remote:
                            remote.close()
                        remote = self.remotes[name] = GitHubSession(url, key)
                    handlers[name] = remote.invoke
            for name in self.remotes.keys() - handlers.keys():
                self.remotes.pop(name).close()

        with ExitStack() as stack:
            args = []
            for index, (name, invoke) in enumerate(handlers.items()):
                path = str(Path(barrier.directory.name) / f"tool-{index}.sock")
                listener = stack.enter_context(socketserver.ThreadingUnixStreamServer(path, Handler))
                listener.invoke = invoke
                thread = threading.Thread(target=listener.serve_forever, args=(0.05,), daemon=True)
                thread.start()
                stack.callback(listener.shutdown)
                argv = ["-P", "-m", "agentteams_codex.stdio", path]
                args.extend(["-c", f"mcp_servers.{name}.args={json.dumps(argv)}"])
            yield args

    def close(self):
        with self.lock:
            for remote in self.remotes.values():
                remote.close()
            self.remotes.clear()
