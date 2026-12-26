import importlib.util
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
spec = importlib.util.spec_from_file_location("private_account", Path(__file__).resolve().parents[1] / "scripts/account.py")
account = importlib.util.module_from_spec(spec)
spec.loader.exec_module(account)


def test_device_ticket_and_cancel():
    cli = Mock()
    cli.next_event.side_effect = TimeoutError
    cli.request.side_effect = [{"account": None}, {"type": "chatgptDeviceCode", "loginId": "one",
        "verificationUrl": account.PAGE, "userCode": "ABCD-12345"}, {}]
    a = account.Account(cli)
    assert a.action("start", "a") == {"deviceCode": "ABCD-12345", "url": account.PAGE}
    assert a.action("status", "a") == {"reason": "pending"}
    with pytest.raises(ValueError):
        a.action("start", "b")
    a.action("cancel", "b")
    assert a.pending
    a.action("cancel", "a")
    assert not a.pending
    cli.request.assert_called_with("account/login/cancel", {"loginId": "one"})


def test_private_cli_grant_catalog_and_logout(tmp_path, monkeypatch):
    monkeypatch.setattr(account, "ROOT", tmp_path)
    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"access_token": "synthetic",
        "refresh_token": "never-forward", "account_id": "fake"}}))
    cli = Mock()
    signed = {"account": {"type": "chatgpt", "email": "private"}}
    cli.request.side_effect = [signed, signed, {"data": [{"model": "gpt-6.3-astra",
        "supportedReasoningEfforts": [{"reasoningEffort": level} for level in
            ("high", "xhigh", "max", "ultra", "persistent", "invalid")], "description": "private"},
        {"hidden": True, "model": "hidden"}]}, {}, {"account": None}, {"account": {"type": "apiKey"}}]
    a = account.Account(cli)
    assert a.action("grant", "") == {"type": "chatgptAuthTokens", "chatgptAccountId": "fake", "accessToken": "synthetic"}
    assert a.action("models", "a") == {"models": [{"id": "gpt-6.3-astra", "name": "gpt-6.3-astra",
        "efforts": ["high", "xhigh", "max", "ultra", "persistent"]}]}
    assert a.action("logout", "a") == {"authenticated": False}
    with pytest.raises(ValueError):
        a.action("grant", "")


def test_subscription_rejects_shared_gateway_bindings(tmp_path, monkeypatch):
    from agentteams_codex.config import read_runtime, responses_gateway, mcp_config_lines
    monkeypatch.setenv("AGENTTEAMS_CODEX_SUBSCRIPTION", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    monkeypatch.setenv("AGENTTEAMS_AI_GATEWAY_URL", "https://gateway")
    path = tmp_path / "runtime.yaml"
    path.write_text("member: {runtime: codex-chatgpt}\ndesired: {model: {gatewayKey: forbidden}}")
    with pytest.raises(ValueError):
        read_runtime(path)
    assert responses_gateway({}) is None
    config = {"desired": {"mcpServers": [{"name": "server", "url": "https://gateway/mcp"}]}}
    assert 'bearer_token_env_var = "AGENTTEAMS_MCP_CONSUMER"' in mcp_config_lines(config)


@pytest.mark.parametrize("role", ["manager", "leader", "worker"])
def test_astra_settings_and_reset_do_not_reuse_gateway(role, tmp_path, monkeypatch):
    import tomllib
    from agentteams_codex.config import prepare
    source = Path(os.environ["AT_SOURCE"])
    plugin = source / "plugins/teamharness"
    if not plugin.is_dir():
        plugin = source.parent / "plugins/teamharness"
    monkeypatch.setenv("AGENTTEAMS_CODEX_SUBSCRIPTION", "1")
    monkeypatch.setenv("CODEX_MODEL", "stale-gateway-alias")
    monkeypatch.setenv("AGENTTEAMS_AI_GATEWAY_URL", "https://gateway.invalid")
    home = tmp_path / ".codex"
    for desired in ({"nativeModel": "gpt-6.3-astra", "nativeEffort": "persistent"}, {}):
        model, _ = prepare({"member": {"name": "same", "role": role, "runtime": "codex-chatgpt"},
                            "desired": desired}, home, tmp_path / "workspace", plugin)
        config = tomllib.loads((home / "config.toml").read_text())
        assert model == config.get("model") == desired.get("nativeModel")
        assert config.get("model_reasoning_effort") == desired.get("nativeEffort")
        assert config["model_provider"] == "openai"
        assert config["cli_auth_credentials_store"] == "ephemeral"
        assert "model_providers" not in config


def test_resumed_thread_resets_against_authenticated_catalog():
    from agentteams_codex.client import Client, CodexError
    cli = object.__new__(Client)
    cli.request = Mock(return_value={"data": [{"model": "default-model", "isDefault": True,
        "supportedReasoningEfforts": [{"reasoningEffort": "high"}], "defaultReasoningEffort": "high"}]})
    cli.native_effort = ""
    assert cli.subscription_options(None) == {"model": "default-model", "effort": "high"}
    with pytest.raises(CodexError):
        cli.subscription_options("unavailable")
    cli.native_effort = "low"
    with pytest.raises(CodexError):
        cli.subscription_options("default-model")


def test_model_rejection_is_safe_for_matrix_and_logs():
    from agentteams_codex.subscription import public_failure
    failure = public_failure({"message": "model_not_found", "additionalDetails": "synthetic-private-value"})
    assert "model_not_found" in failure["message"]
    assert "synthetic-private-value" not in str(failure)


def test_wrong_process_cannot_obtain_grant():
    import struct
    handler = object.__new__(account.Handler)
    handler.connection = Mock()
    handler.connection.getsockopt.return_value = struct.pack("3i", 100, account.MEMBER, account.MEMBER)
    handler.rfile = Mock()
    handler.rfile.readline.return_value = b'["grant", ""]'
    handler.server = Mock()
    handler.server.member.pid = 101
    handler.handle()
    handler.server.account.action.assert_not_called()
