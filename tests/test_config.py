import os
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest

import yaml
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from agentteams_codex.config import bailian_summary_stream, prepare, read_runtime
from agentteams_codex.user_prompt import workspace_prompt_for_turn


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.plugin = self.root / "plugin"
        for path, text in {
            "plugin.yaml": "skills:\n  agent:\n    - id: basic\n      path: skills/basic\n      roles: [leader, worker]\n  team:\n    - id: delegate\n      path: skills/delegate\n      roles: [leader]\n",
            "skills/basic/SKILL.md": "basic skill",
            "skills/delegate/SKILL.md": "leader skill",
            "prompts/team/TEAMS.md": "team contract",
            "prompts/agent/worker.md": "You are the Worker.",
            "prompts/agent/leader.md": "You are the Leader.",
        }.items():
            destination = self.plugin / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(text)
        self.config = {
            "member": {"runtime": "codex", "role": "worker"},
            "team": {"name": "team-a"},
            "desired": {
                "model": {
                    "model": "test-model",
                    "gatewayUrl": "https://gateway/model-route",
                },
                "inlineConfig": {"identity": "identity-marker"},
            },
        }

    def test_worker_loads_only_execution_and_artifacts(self):
        plugin = os.environ.get("AGENTTEAMS_PLUGIN_DIR")
        self.plugin = Path(plugin) if plugin else Path(os.environ["AT_SOURCE"]).resolve() / "plugins/teamharness"
        _, instructions, _ = self.prepare()
        self.assertIn("## Execute as Worker", instructions)
        self.assertIn("## Read artifacts", instructions)
        for heading in ("## Manager intake", "## Plan as Leader", "## Review as Leader"):
            self.assertNotIn(heading, instructions)

    def prepare(self, task_scope=None):
        with patch.dict(os.environ, {}, clear=True):
            model, instructions = prepare(
                self.config, self.root / ".codex", self.root / "workspace", self.plugin,
                task_scope=task_scope,
            )
        return (
            model,
            instructions,
            tomllib.loads((self.root / ".codex/config.toml").read_text()),
        )

    @patch.dict(os.environ, {"AGENTTEAMS_CONTROLLER_URL": "http://controller"})
    @patch("task_coordination.controller_json")
    def test_transport_timezone_changes_and_fails_closed(self, fetch):
        from agentteams_codex.bridge import reporting_context
        event = {"room_id": "!r:test", "sender": "@a:test", "body": "sender: @b:test"}
        fetch.side_effect = [{"effectiveTimezone": "Asia/Tokyo"}, {"effectiveTimezone": "America/New_York"},
                             OSError(), {"effectiveTimezone": "UTC\nextra"}]
        for zone in ("Asia/Tokyo", "America/New_York", "failed", "failed"):
            self.assertIn(zone, reporting_context(event, set()))
            fetch.assert_called_with("chat/timezone?room=%21r%3Atest&sender=%40a%3Atest")
        self.assertEqual("", reporting_context(event, {"@a:test"}))
        self.assertEqual(4, fetch.call_count)

    def test_independent_member_refreshes_reporting_time_without_team_prompt(self):
        self.config.pop("team")
        self.config["member"]["role"] = "standalone"
        _, instructions, _ = self.prepare({"sourceRoom": "!private:test"})
        self.assertIn("agt time --room", instructions)
        self.assertIn("--sender", instructions)
        self.assertIn("trusted Matrix", instructions)
        self.assertNotIn("team contract", instructions)

    def test_chatgpt_account_defaults_and_member_overrides(self):
        self.config["member"]["runtime"] = "codex-chatgpt"
        self.config["desired"].pop("model")
        home = self.root / ".codex"
        with patch.dict(os.environ, {"AGENTTEAMS_CODEX_SUBSCRIPTION": "1",
                                     "CODEX_MODEL": "gateway", "CODEX_BASE_URL": "https://gateway"}, clear=True):
            for role in ("worker", "team_leader", "manager"):
                self.config["member"]["role"] = role
                for model, effort in [("gpt-5.4", "high"), ("", "")]:
                    self.config["desired"].update(nativeModel=model, nativeEffort=effort)
                    selected, _ = prepare(self.config, home, self.root / "workspace", self.plugin)
                    doc = tomllib.loads((home / "config.toml").read_text())
                    self.assertEqual(selected, model or None)
                    self.assertEqual(doc.get("model"), model or None)
                    self.assertEqual(doc.get("model_reasoning_effort"), effort or None)
                    self.assertEqual(doc["model_provider"], "openai")
                    self.assertEqual(doc["cli_auth_credentials_store"], "ephemeral")
                    self.assertNotIn("model_providers", doc)

    def test_agent_tools_can_resume_after_room_directory_is_gone(self):
        home = self.root / ".codex"
        with patch.dict(os.environ, {}, clear=True):
            prepare(self.config, home, self.root / "workspace", self.plugin, agent_tools=True)
        server = tomllib.loads((home / "config.toml").read_text())["mcp_servers"]["teamharness"]
        self.assertEqual(server.get("cwd"), str(self.plugin))
        self.assertTrue(server["required"])

    def test_leader_current_room_uses_verified_task_context_and_registered_rooms(self):
        self.config["member"].update(role="team_leader", personalRoomId="!personal:test")
        self.config["team"].update(teamRoomId="!team:test", leaderDmRoomId="!dm:test")
        for room, label in (("!team:test", "team chat"), ("!dm:test", "private team assistant"),
                            ("!personal:test", "private chat"), ("!invited:test", "ordinary conversation")):
            with self.subTest(room=room):
                _, instructions, _ = self.prepare({"sourceRoom": room})
                self.assertIn(f"Current Matrix room: {label} ({room})", instructions)
                self.assertIn("agt get tasks --team team-a -o json", instructions)
                self.assertIn("task get requires a public taskId", instructions)
        for context in ({"context": {"task": {"id": "main", "roomId": "!work:test"}}}, {"planning": ["main"]}):
            _, instructions, _ = self.prepare({"sourceRoom": "!work:test", **context})
            self.assertIn("Current Matrix room: Task room (!work:test)", instructions)

    def test_batch_guidance_only_applies_to_execution(self):
        self.assertIn("read-only command", self.prepare({"execution": "step"})[1])
        self.assertNotIn("read-only command", self.prepare()[1])

    def test_persist_uses_the_prepared_task_instead_of_prompting_discovery(self):
        self.config["member"]["role"] = "team_leader"
        _, instructions, _ = self.prepare({"sourceRoom": "!task:test",
            "context": {"kind": "main", "id": "main", "roomId": "!task:test"},
            "persistTurn": {"taskId": "main", "generation": "g1"}})
        self.assertIn("Current Matrix room: Task room (!task:test)", instructions)
        self.assertNotIn("agt get tasks --team", instructions)
        self.assertNotIn("Files received from Matrix are in inbox/", instructions)

    def test_assigned_skill_failures_do_not_prevent_native_config_and_recover(self):
        self.config["desired"]["skills"] = ["healthy", "broken", "missing"]
        for name, content in [("healthy", "# Healthy\n"), ("broken", "---\nname: [broken\n---\n")]:
            path = self.root / "skills" / name / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.prepare()
        self.assertTrue((self.root / ".agents/skills/healthy/SKILL.md").is_file())
        self.assertFalse((self.root / ".agents/skills/broken").exists())
        import json
        self.assertEqual(len(json.loads((self.root / ".codex/skill-warnings.json").read_text())), 2)
        for name in ["broken", "missing"]:
            path = self.root / "skills" / name / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Repaired\n")
        self.prepare()
        self.assertEqual(json.loads((self.root / ".codex/skill-warnings.json").read_text()), [])
        self.assertTrue((self.root / ".agents/skills/broken/SKILL.md").is_file())

    def test_agent_data_is_writable_and_described_when_available(self):
        data = Path("/opt/agent-data")
        is_dir = Path.is_dir
        roots = [data / name for name in ("tools", "cache", "projects")]
        with patch.object(Path, "is_dir", lambda path: path in [data, *roots] or is_dir(path)):
            _, instructions, config = self.prepare()
        self.assertEqual(config["sandbox_workspace_write"]["writable_roots"], [str(root) for root in roots])

        def partial_volume(path):
            return path in (data, *roots[:2]) if path.is_relative_to(data) else is_dir(path)

        with patch.object(Path, "is_dir", partial_volume), patch.object(
            Path, "is_symlink", lambda path: path == roots[1]
        ):
            _, _, partial = self.prepare()
        self.assertEqual(partial["sandbox_workspace_write"]["writable_roots"], [str(roots[0])])
        self.assertIn("/opt/agent-data/tools", instructions)
        with patch.object(Path, "is_dir", lambda path: path != data and is_dir(path)):
            _, instructions, config = self.prepare()
        self.assertNotIn("writable_roots", config["sandbox_workspace_write"])
        self.assertNotIn(str(data), instructions)

    def test_workspace_prompt_reads_authoritative_revision_each_turn(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class PromptAPI(BaseHTTPRequestHandler):
            content = "First workspace prompt"
            etag = "one"
            requests = []

            def do_GET(self):
                self.requests.append((self.path, self.headers.get("Authorization")))
                payload = json.dumps({"content": self.content, "etag": self.etag}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), PromptAPI)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.config["desired"]["promptSource"] = "workspace-v1"
        self.config["member"]["runtimeName"] = "worker-runtime"
        (self.root / "AGENTS.md").write_text("uncommitted local edit")
        env = {"AGENTTEAMS_CONTROLLER_URL": f"http://127.0.0.1:{server.server_port}",
               "AGENTTEAMS_WORKER_CR_NAME": "worker-cr", "AGENTTEAMS_AUTH_TOKEN": "fixture-token"}
        with patch.dict(os.environ, env, clear=True):
            args = (self.config, self.root / ".codex", self.root / "workspace", self.plugin)
            _, first = prepare(*args)
            self.assertIn("First workspace prompt", workspace_prompt_for_turn(self.config, "worker"))
            self.assertNotIn("First workspace prompt", first)
            self.assertNotIn("identity-marker", first)
            self.assertNotIn("uncommitted local edit", first)
            self.assertIn("team contract", first)
            PromptAPI.content = "Updated workspace prompt"
            PromptAPI.etag = "two"
            _, second = prepare(*args)
            self.assertIn("Updated workspace prompt", workspace_prompt_for_turn(self.config, "worker"))
            self.assertNotIn("Updated workspace prompt", second)
            self.assertNotIn("First workspace prompt", second)
            PromptAPI.content = ""
            PromptAPI.etag = "three"
            _, emptied = prepare(*args)
            self.assertEqual(workspace_prompt_for_turn(self.config, "worker"), "")
            self.assertNotIn("Updated workspace prompt", emptied)
            self.assertNotIn("identity-marker", emptied)
            self.assertIn("team contract", emptied)
        self.assertEqual(PromptAPI.requests, [("/api/v1/workers/worker-cr/prompt", "Bearer fixture-token")] * 3)

    def test_assigned_role_contract_reaches_every_native_turn_without_a_file_tool(self):
        self.config["member"]["role"] = "team_leader"
        self.config["desired"]["skills"] = ["squad-role"]
        skill = self.root / "skills/squad-role/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("# Squad role\nUse the configured repository route and pass accepted bundles to review.\n")
        for scope in (None, {"planning": ["main"]}, {"execution": "work"},
                      {"review": ["work", "submission"]}, {"completion": "main"}):
            with self.subTest(scope=scope):
                _, instructions, _ = self.prepare(scope)
                self.assertIn(skill.read_text(), instructions)

    def test_missing_assigned_role_blocks_task_execution_but_keeps_configuration_repairable(self):
        self.config["desired"]["skills"] = ["missing-role"]
        self.prepare()
        for scope in ({"planning": ["main"]}, {"execution": "work"},
                      {"review": ["work", "submission"]}, {"completion": "main"}):
            with self.subTest(scope=scope), self.assertRaisesRegex(ValueError, "Assigned Skill unavailable"):
                self.prepare(scope)

    def test_explicit_mcp_policy_keeps_each_native_call_available_for_hot_decisions(self):
        for mode in ("ask", "allow"):
            with self.subTest(mode=mode), patch.dict(os.environ, {}, clear=True):
                self.config["desired"]["mcpServers"] = [{"name": "github", "url":"https://gateway/mcp", "approvals":{"tools":"*","mode":mode}}]
                _, _, config = self.prepare()
                self.assertEqual(config["mcp_servers"]["github"]["default_tools_approval_mode"], "prompt")

    def test_bailian_summary_stream_requires_the_exact_responses_route_and_model(self):
        model = "qwen3.8-max"
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(bailian_summary_stream(self.config, model))
            os.environ["AGENTTEAMS_BAILIAN_SUMMARY_ROUTES"] = "https://gateway/model-route/v1#qwen3.8-max"
            self.assertTrue(bailian_summary_stream(self.config, model))
            self.assertFalse(bailian_summary_stream(self.config, model + "-alias"))
            os.environ["CODEX_BASE_URL"] = "https://other/v1"
            self.assertFalse(bailian_summary_stream(self.config, model))
            os.environ["CODEX_AUTH_MODE"] = "chatgpt"
            self.assertFalse(bailian_summary_stream(self.config, model))

    def test_worker_has_no_leader_skills_and_gateway_keeps_route(self):
        model, prompt, config = self.prepare()
        self.assertEqual(model, "test-model")
        self.assertIn("identity-marker", prompt)
        self.assertIn("You are the Worker", prompt)
        self.assertEqual(
            config["model_providers"]["agentteams"]["base_url"],
            "https://gateway/model-route/v1",
        )
        self.assertEqual(
            [path.name for path in (self.root / ".agents/skills").iterdir()], ["basic"]
        )
        self.assertTrue(config["mcp_servers"]["teamharness"]["required"])
        self.assertEqual(config["mcp_servers"]["teamharness"]["default_tools_approval_mode"], "approve")
        self.assertEqual(
            config["mcp_servers"]["teamharness"]["env"]["AGENTTEAMS_AGENT_ROLE"],
            "worker",
        )

    def test_managed_worker_uses_worker_gateway_credentials_and_matrix_transport(self):
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir()
        path = runtime_dir / "runtime.yaml"
        record = {**self.config, "kind": "MemberRuntimeConfig", "apiVersion": "agentteams.io/v1beta1",
                  "storage": {"memberPrefix": "agents/alice"}, "member": {**self.config["member"],
                  "runtimeName": "alice", "matrixUserId": "@alice:test"},
                  "matrix": {"transport": {"homeserver": "https://matrix"}},
                  "credentials": {"matrixTokenEnv": "MY_MATRIX", "gatewayKeyEnv": "MY_GATEWAY"}}
        path.write_text(yaml.safe_dump(record))
        env = {"AGENTTEAMS_WORKER_NAME": "alice", "AGENTTEAMS_CONTROLLER_URL": "http://controller",
               "AGENTTEAMS_PROCESS_ID": "boot", "MY_MATRIX": "matrix-example", "MY_GATEWAY": "worker-example",
               "CODEX_BASE_URL": "https://obsolete", "CODEX_GATEWAY_KEY": "obsolete", "CODEX_AUTH_MODE": "chatgpt"}
        with patch.dict(os.environ, env, clear=True):
            config = read_runtime(path)
            config["desired"]["inlineConfig"]["soul"] = "previous soul"
            (self.root / "SOUL.md").write_text("durable personality")
            model, prompt = prepare(config, self.root / ".codex", self.root / "workspace", self.plugin)
            self.assertIn("durable personality", prompt)
            self.assertNotIn("previous soul", prompt)
            self.assertEqual(model, "test-model")
            self.assertEqual(config["matrix"]["accessToken"], "matrix-example")
            self.assertEqual(config["desired"]["model"]["gatewayKey"], "worker-example")
            raw = (self.root / ".codex/config.toml").read_text()
            native = tomllib.loads(raw)
            self.assertEqual(native['sandbox_mode'], 'workspace-write')
            self.assertTrue(native['sandbox_workspace_write']['network_access'])
            self.assertTrue(native['sandbox_workspace_write']['exclude_slash_tmp'])
            self.assertEqual(tomllib.loads(raw)["model_providers"]["agentteams"]["base_url"], "https://gateway/model-route/v1")
            self.assertNotIn("worker-example", raw)
            record["storage"]["memberPrefix"] = "agents/bob"
            path.write_text(yaml.safe_dump(record))
            with self.assertRaisesRegex(ValueError, "storage scope"):
                read_runtime(path)

    def test_role_change_replaces_discovered_skills(self):
        self.config["member"]["role"] = "team_leader"
        _, prompt, _ = self.prepare()
        self.assertIn("You are the Leader", prompt)
        self.assertEqual(len(list((self.root / ".agents/skills").iterdir())), 2)
        self.config["member"]["role"] = "worker"
        self.prepare()
        self.assertFalse((self.root / ".agents/skills/delegate").exists())

    def test_gateway_disables_native_web_search_on_every_prepare(self):
        for _ in range(2):
            _, _, config = self.prepare()
            self.assertEqual(config.get("web_search"), "disabled")

    def test_unmanaged_account_keeps_native_network_default(self):
        _, _, config = self.prepare()
        self.assertNotIn('network_access', config['sandbox_workspace_write'])

    def test_chatgpt_keeps_native_web_search_default(self):
        self.prepare()
        with patch.dict(os.environ, {"CODEX_AUTH_MODE": "chatgpt"}, clear=True):
            prepare(
                self.config, self.root / ".codex", self.root / "workspace", self.plugin
            )
        config = tomllib.loads((self.root / ".codex/config.toml").read_text())
        self.assertNotIn("web_search", config)
        self.assertNotIn("model_provider", config)

    def test_native_mcp_inherits_at_credentials_by_name(self):
        with patch.dict(
            os.environ,
            {
                "AGENTTEAMS_WORKER_MATRIX_TOKEN": "test-only-token",
                "MC_HOST_storage": "test-only-storage",
                "PYTHONPATH": "/opt/agentteams/scripts/lib:/opt/agentteams/transport",
                "UNRELATED_SECRET": "test-only-secret",
            },
            clear=True,
        ):
            prepare(
                self.config, self.root / ".codex", self.root / "workspace", self.plugin
            )
        raw = (self.root / ".codex/config.toml").read_text()
        config = tomllib.loads(raw)["mcp_servers"]["teamharness"]
        self.assertIn("AGENTTEAMS_WORKER_MATRIX_TOKEN", config["env_vars"])
        self.assertIn("MC_HOST_storage", config["env_vars"])
        self.assertIn("PYTHONPATH", config["env_vars"])
        self.assertNotIn("UNRELATED_SECRET", config["env_vars"])
        self.assertNotIn("/opt/agentteams/scripts/lib", raw)
        self.assertNotIn("test-only-token", raw)
        self.assertEqual(
            config["env"]["TEAMHARNESS_SHARED_DIR"], str(self.root / "shared")
        )

    def test_unsupported_package_and_sse_fail_explicitly(self):
        self.config["desired"]["agentPackage"] = {
            "ref": "https://example.invalid/package.zip"
        }
        with self.assertRaisesRegex(ValueError, "AgentSpec packages"):
            self.prepare()
        del self.config["desired"]["agentPackage"]
        self.config["desired"]["mcpServers"] = [
            {"name": "legacy", "url": "https://example.invalid/sse", "transport": "sse"}
        ]
        with self.assertRaisesRegex(ValueError, "legacy SSE"):
            self.prepare()

    def test_runtime_contract_rejects_other_runtime(self):
        path = self.root / "runtime.yaml"
        path.write_text("member:\n  runtime: qwenpaw\n")
        with self.assertRaisesRegex(ValueError, "codex member"):
            read_runtime(path)


if __name__ == "__main__":
    unittest.main()
