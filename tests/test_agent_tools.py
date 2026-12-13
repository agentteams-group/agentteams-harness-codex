import json
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agentteams_codex.admission import Scope
from agentteams_codex.agent_tools import AgentTools
from agentteams_codex.input_barrier import InputBarrier


def test_concurrent_turns_keep_routes_and_phase_private(tmp_path):
    plugin = Path(os.environ.get("AGENTTEAMS_PLUGIN_DIR", Path(os.environ["AT_SOURCE"]) / "plugins/teamharness"))
    tools = AgentTools(plugin)
    from agentteams_codex.task_protocol import common
    common(plugin, "task_cli")
    def turn(i):
        ctx = dict(role="leader", sourceRoom=f"!{i}", sourceEvent=f"${i}", leaderRoomInput=True,
                   artifactOutbox=str(tmp_path / str(i)))
        if i % 2:
            ctx["planning"] = ["main"]
        scope = Scope(tmp_path, plugin, ctx)
        with InputBarrier() as barrier, tools.bind(scope, barrier, {}, "") as args:
            path = json.loads(args[1].split("=", 1)[1])[-1]
            with socket.socket(socket.AF_UNIX) as sock:
                sock.connect(path)
                stream = sock.makefile("rb")
                def call(name):
                    request = dict(id=1, method="tools/call", params={"name": name, "arguments": {},
                                                                     "sourceRoom": "!wrong"})
                    sock.sendall(json.dumps(request).encode() + b"\n")
                    return json.loads(stream.readline())
                if i % 2:
                    assert "error" in call("message")
                else:
                    assert call("artifact")["result"] == [[f"!{i}", f"${i}"], str(tmp_path / str(i))]
                    scope.update(dict(ctx, taskCreationPending=True))
                    assert "error" in call("message")
                stream.close()
        assert not Path(path).exists()
    with patch("mcp.server.call_tool", side_effect=lambda name, args, **kw: [kw["room_reply"], str(kw["outbox"])]):
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(turn, range(12)))
    tools.close()


def test_shared_session_routes_duplicate_local_ids_and_never_replays_writes():
    from threading import Barrier
    from unittest.mock import Mock
    import pytest
    from agentteams_codex.github_mcp import GitHubSession

    rendezvous = Barrier(3, timeout=3)
    remote = GitHubSession("https://test", "test")
    requests = []

    def send(method, url, *, json, headers, retries, **kwargs):
        assert retries is False
        requests.append(json)
        if json["method"] == "initialize":
            result = {"serverInfo": {"name": "github-mcp-server"}, "protocolVersion": "2025-06-18"}
        elif json["method"] == "notifications/initialized":
            return Mock(status=202)
        elif json["method"] == "tools/list":
            result = {"tools": [{"name": "issue_read"}]}
        else:
            assert headers["Mcp-Session-Id"] == "shared"
            if json["params"]["name"] == "create":
                raise TimeoutError()
            rendezvous.wait()
            result = json["params"]["arguments"]
        response = Mock(status=200, headers={"Mcp-Session-Id": "shared"})
        response.json.return_value = {"id": json["id"], "result": result}
        return response

    def turn(i):
        remote.invoke(dict(id=1, method="initialize", params={"protocolVersion": "2025-06-18", "clientInfo": {}}))
        remote.invoke(dict(id=2, method="tools/list"))
        return remote.invoke(dict(id=3, method="tools/call", params={"name": "issue_read", "arguments": i}))

    with patch.object(remote.http, "request", send):
        with ThreadPoolExecutor(3) as pool:
            assert list(pool.map(turn, range(3))) == [0, 1, 2]
        assert len(requests) == 6
        assert len({r["id"] for r in requests if "id" in r}) == 5
        with pytest.raises(TimeoutError):
            remote.invoke(dict(id=4, method="tools/call", params={"name": "create"}))
        assert len(requests) == 7
    remote.close()


def test_worker_stop_and_credential_rotation_drop_connections(tmp_path):
    from agentteams_codex.agent_tools import shared_remote
    github = {"name": "github-team", "url": "http://gateway/mcp-servers/github-team/mcp"}
    browser = {"name": "browser", "url": "http://gateway/mcp-servers/browser/mcp"}
    assert not shared_remote(browser)
    config = {"desired": {"mcpServers": [github, browser]}}
    tools = AgentTools(tmp_path)
    with InputBarrier() as barrier, tools.bind(None, barrier, config, "first"):
        first = tools.remotes["github-team"]
        assert len(tools.remotes) == 1
    with InputBarrier() as barrier, tools.bind(None, barrier, config, "changed"):
        second = tools.remotes["github-team"]
        assert first.closed and first is not second
    tools.close()
    assert second.closed and not tools.remotes


def test_agent_owns_connections_across_rooms_and_roles(tmp_path):
    from agentteams_codex.bridge import Bridge
    from agentteams_codex.config import _role, prepare
    import tomllib

    plugin = Path(os.environ.get("AGENTTEAMS_PLUGIN_DIR", Path(os.environ["AT_SOURCE"]) / "plugins/teamharness"))
    github = {"name": "github-team", "url": "http://gateway/mcp-servers/github-team/mcp"}
    sessions = []
    for role in ("manager", "team_leader", "worker", "remote"):
        root = tmp_path / role
        runtime = root / "runtime.yaml"
        root.mkdir()
        runtime.write_text(json.dumps({
            "member": {"role": role, "runtime": "codex", "personalRoomId": "!dm"},
            "team": {"teamRoomId": "!team"}, "desired": {"mcpServers": [github]},
        }))
        env = dict(AGENTTEAMS_WORKER_NAME=role, TEAMHARNESS_RUNTIME_CONFIG=str(runtime),
                   TEAMHARNESS_WORKSPACE=str(root / "work"), CODEX_HOME=str(root / ".codex"),
                   AGENTTEAMS_PLUGIN_DIR=str(plugin), CODEX_BASE_URL="http://gateway/v1")
        with patch.dict(os.environ, env, clear=True), patch.object(Bridge, "refresh_context"):
            bridge = Bridge()
            for room in ("!dm", "!team", "!invited", "!task"):
                ctx = dict(role=_role(bridge.config), sourceRoom=room, sourceEvent="$" + room)
                if room == "!task":
                    ctx["context"] = {"task": {"roomId": room}}
                prepare(bridge.config, bridge.home, bridge.workspace, plugin,
                        task_scope=ctx, agent_tools=bool(bridge.agent_tools))
                servers = tomllib.loads((bridge.home / "config.toml").read_text())["mcp_servers"]
                assert all(servers[name]["env_vars"] == ["PYTHONPATH"] for name in ("teamharness", "github-team"))
                scope = Scope(bridge.home, plugin, ctx)
                with patch("agentteams_codex.bridge.Client") as factory, bridge.native_client(
                        bridge.workspace, {"CODEX_GATEWAY_KEY": "test"}, scope=scope):
                    args = factory.call_args.kwargs["config_args"]
                    assert all(Path(json.loads(arg.split("=", 1)[1])[-1]).is_socket() for arg in args[1::2])
                    remote = bridge.agent_tools.remotes["github-team"]
                    if room == "!dm":
                        assert remote not in sessions
                        sessions.append(remote)
                    assert remote is sessions[-1]
            bridge.agent_tools.close()


def test_client_can_leave_before_mcp_initializes():
    from unittest.mock import Mock
    from agentteams_codex.agent_tools import Handler

    server = Mock()
    server.invoke.return_value = {}
    client, peer = socket.socketpair()
    with client, peer:
        client.sendall(b'{"id":1,"method":"initialize"}\n')
        client.close()
        Handler(peer, None, server)
    server.invoke.assert_called_once_with({"id": 1, "method": "initialize"})
