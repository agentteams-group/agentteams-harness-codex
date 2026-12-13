"""Share only the GitHub handshake and tool catalogue, never tool results."""
import json
import threading
import time
from uuid import uuid4

import urllib3


class GitHubSession:
    def __init__(self, url, key):
        self.url, self.key = url, key
        self.http = urllib3.PoolManager(maxsize=8, retries=False)
        self.lock = threading.Lock()
        self.session = None
        self.closed = False

    def post(self, method, params, headers):
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            body["id"] = uuid4().hex
        response = self.http.request("POST", self.url, json=body, headers=headers, retries=False,
                                     redirect=False, timeout=urllib3.Timeout(connect=5, read=60))
        if response.status >= 300:
            raise RuntimeError(f"GitHub MCP returned HTTP {response.status}")
        if "id" not in body:
            return
        if response.headers.get("Content-Type", "").startswith("text/event-stream"):
            events = response.data.replace(b"\r\n", b"\n").split(b"\n\n")
            data = (b"\n".join(line[5:] for line in event.splitlines() if line.startswith(b"data:"))
                    for event in events)
            messages = (json.loads(value) for value in data if value.strip())
        else:
            messages = [response.json()]
        for message in messages:
            if message.get("id") == body["id"]:
                if "error" in message:
                    raise ValueError(message["error"]["message"])
                return message["result"], response.headers.get("Mcp-Session-Id")
        raise RuntimeError("Unmatched GitHub MCP response")

    def invoke(self, request):
        method, params = request["method"], request.get("params", {})
        with self.lock:
            if self.closed:
                raise RuntimeError("GitHub MCP configuration has changed")
            if method == "ping":
                return {}
            if method == "initialize":
                if self.session and self.version == params["protocolVersion"]:
                    return self.info
                headers = {"Authorization": "Bearer " + self.key, "Accept": "application/json, text/event-stream"}
                hello = {"clientInfo": params["clientInfo"], "protocolVersion": params["protocolVersion"],
                         "capabilities": {}}
                info, sid = self.post(method, hello, headers)
                if info["serverInfo"]["name"] != "github-mcp-server":
                    raise RuntimeError("Unexpected GitHub MCP server identity")
                headers["MCP-Protocol-Version"] = info["protocolVersion"]
                if sid:
                    headers["Mcp-Session-Id"] = sid
                self.post("notifications/initialized", {}, headers)
                self.version = params["protocolVersion"]
                self.session, self.info, self.tools = headers, dict(info, capabilities={"tools": {}}), None
                return self.info
            headers = self.session
            if not headers:
                raise RuntimeError("GitHub MCP session has ended")
            if method == "tools/list":
                if self.tools and time.monotonic() < self.expires and not params.get("cursor"):
                    return self.tools
                try:
                    result, _ = self.post(method, params, headers)
                except Exception:
                    self.session = None
                    raise
                if not params.get("cursor") and not result.get("nextCursor"):
                    self.tools, self.expires = result, time.monotonic() + 300
                return result
        if method != "tools/call":
            raise ValueError("Unsupported GitHub MCP method")
        try:
            return self.post(method, params, headers)[0]
        except ValueError:
            raise
        except Exception:
            # Never replay a possibly committed tool call.
            with self.lock:
                if self.session is headers:
                    self.session = None
            raise

    def close(self):
        with self.lock:
            self.session = None
            self.closed = True
            self.http.clear()
