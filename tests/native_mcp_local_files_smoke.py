"""Run a real packaged Codex App Server with local model and MCP fixtures."""
from base64 import b64encode
from contextlib import ExitStack
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import threading

from agentteams_codex.client import Client

file = b"x" * 453315
encoded = b64encode(file).decode()

class Fixture(BaseHTTPRequestHandler):
    def body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def log_message(self, *_):
        pass

class MCP(Fixture):
    calls = 0

    def do_GET(self):
        self.send_response(405)
        self.end_headers()

    def do_POST(self):
        request = self.body()
        method = request["method"]
        if method == "initialize":
            result = {"protocolVersion":request["params"]["protocolVersion"],"capabilities":{"tools":{}},"serverInfo":{"name":"fixture","version":"1"}}
        elif method == "tools/list":
            result = {"tools":[{"name":"screenshot","description":"Read a local screenshot fixture","inputSchema":{"type":"object"},"annotations":{"readOnlyHint":True}}]}
        elif method == "tools/call":
            type(self).calls += 1
            result = {"content":[{"type":"image","mimeType":"image/png","data":encoded}]}
        else:
            self.send_response(202)
            self.end_headers()
            return
        data = json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

class Model(Fixture):
    requests = []

    def do_POST(self):
        request = self.body()
        self.requests.append(request)
        index=len(self.requests)
        if index == 1:
            item={"id":"fc_1","type":"function_call","call_id":"call_1","namespace":"mcp__fixture","name":"screenshot","arguments":"{}"}
        else:
            item={"id":"done","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"LOCAL_FILE_OK","annotations":[]}]}
        response={"id":f"resp_{index}","object":"response","output":[item]}
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.end_headers()
        for kind,fields in [
            ("response.created",{"response":{**response,"status":"in_progress"}}),
            ("response.output_item.added",{"output_index":0,"item":item}),
            ("response.output_item.done",{"output_index":0,"item":item}),
            ("response.completed",{"response":{**response,"status":"completed","usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}),
        ]:
            self.wfile.write(("event: "+kind+"\ndata: "+json.dumps({"type":kind,**fields})+"\n\n").encode())
            self.wfile.flush()

with TemporaryDirectory() as tmp, ExitStack() as stack:
    root=Path(tmp)
    home,work=root/".codex",root/"workspace"
    home.mkdir()
    work.mkdir()
    scratch=work/".scratch"
    scratch.mkdir()
    model,mcp=[stack.enter_context(ThreadingHTTPServer(("127.0.0.1",0),h)) for h in (Model,MCP)]
    for server in (model,mcp):
        threading.Thread(target=server.serve_forever,daemon=True).start()
        stack.callback(server.shutdown)
    (home/"config.toml").write_text(f'''model = "fixture"
model_provider = "local"
approval_policy = "never"
sandbox_mode = "danger-full-access"
[model_providers.local]
name = "local"
base_url = "http://127.0.0.1:{model.server_port}"
wire_api = "responses"
[mcp_servers.fixture]
url = "http://127.0.0.1:{mcp.server_port}"
default_tools_approval_mode = "approve"
''')
    env={**os.environ,"HOME":str(root),"CODEX_HOME":str(home),"AGENTTEAMS_MCP_SCRATCH_DIRECTORY":str(scratch)}
    with Client(work,env=env) as client:
        thread=client.open_thread(None,work,"fixture","Run the test screenshot fixture once")["id"]
        client.start(thread,"Get the screenshot fixture")
        while True:
            event=client.next_event(30)
            if event.get("method")=="turn/completed":
                assert event["params"]["turn"]["status"]=="completed"
                break
    files=list(scratch.glob("mcp-*/result.png"))
    assert len(files)==1 and files[0].read_bytes()==file
    assert MCP.calls==1 and len(Model.requests)==2
    output=json.dumps(Model.requests[-1]["input"])
    assert "localFile" in output and sha256(file).hexdigest() in output and str(files[0]) in output
    assert encoded not in output and "artifactId" not in output
print("PASS: packaged Codex App Server delivered only a local file reference")
