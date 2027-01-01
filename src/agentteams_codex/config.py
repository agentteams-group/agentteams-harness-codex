"""Translate the Controller contract without modifying Codex itself."""

import json
import os
from pathlib import Path
import sys
import tempfile

import yaml
from task_recovery import enabled as managed_worker
from worker_runtime_config import project, sync_skill_files
from agentteams_skill_warnings import check_skill, report_warnings
from .agent_tools import shared_remote
from .subscription import uses_chatgpt, member_runtime
from .native_telemetry import configuration as native_telemetry_configuration
from runtime_control import approval_mode, mcp_approval


def native_approval_policy(config):
    # "never" rejects escalations. Keep native requests enabled so the adapter
    # can return an explicit grant for the platform's automatic mode.
    return {'ask': 'on-request', 'allow': 'on-request'}.get(
        approval_mode(config), os.getenv('CODEX_APPROVAL_POLICY', 'never'))


def read_runtime(path: Path) -> dict:
    config = yaml.safe_load(path.read_text())
    # Read existing subscription workspaces once, without using a deployment
    # profile as the Matrix or task identity.
    member = config.get("member") if isinstance(config, dict) else None
    if not isinstance(member, dict):
        raise ValueError("Missing Codex member")
    if uses_chatgpt() and member.get("runtime") == "codex-chatgpt" and "subscription" not in member:
        member.update(runtime="codex", subscription="chatgpt")
    if (member.get("subscription") or "") != ("chatgpt" if uses_chatgpt() else ""):
        raise ValueError("Codex subscription does not match the current process")
    if (
        not isinstance(config, dict)
        or config.get("member", {}).get("runtime") != member_runtime()
    ):
        raise ValueError("runtime.yaml must describe a codex member")
    subscription = uses_chatgpt()
    if subscription and config.get("desired", {}).get("model") is not None:
        raise ValueError("ChatGPT subscriptions cannot use gateway bindings")
    if managed_worker():
        if config["member"].get("role") == "manager":
            raise ValueError("Worker received a Manager runtime configuration")
        legacy = None
        compatibility = path.parent.parent / "openclaw.json"
        if not subscription and config.get("desired", {}).get("model") is None and compatibility.is_file():
            legacy = json.loads(compatibility.read_text())
        projected = project(config, member_runtime(), os.environ["AGENTTEAMS_WORKER_NAME"], legacy)
        matrix = projected["channels"]["matrix"]
        config["matrix"] = {**config.get("matrix", {}), "accessToken": matrix["accessToken"]}
        if subscription:
            return config
        model_ref = projected["agents"]["defaults"]["model"]["primary"]
        provider_id, model = model_ref.split("/", 1)
        provider = projected["models"]["providers"][provider_id]
        config.setdefault("desired", {})["model"] = {**(config.get("desired", {}).get("model") or {}),
                                                    "model": model, "gatewayKey": provider["apiKey"],
                                                    "gatewayUrl": provider["baseUrl"]}
    return config


def _role(config: dict) -> str:
    member = config["member"]
    role = member.get("role", "standalone").replace("_", "-")
    role = {
        "team-leader": "leader",
        "remote": "remote-member",
        "standalone": "worker",
    }.get(role, role)
    if role not in {"manager", "leader", "worker", "remote-member"}:
        raise ValueError(f"unsupported Codex role: {role}")
    return role


def sync_assigned_skills(config: dict, home: Path, plugin: Path, builtin_ids=None) -> list[str]:
    names = set(config.get("desired", {}).get("skills", []))
    if not names:
        builtin_ids = set()
    elif builtin_ids is None:
        manifest = yaml.safe_load((plugin / "plugin.yaml").read_text())
        role = _role(config)
        builtin_ids = {entry["id"] for section in ("manager", "agent", "team")
                       for entry in manifest.get("skills", {}).get(section, []) if role in entry.get("roles", [])}
    root = home.parent / "skills"
    target = home.parent / ".agents" / "skills"
    target.mkdir(parents=True, exist_ok=True)
    warnings = []
    for name in sorted(names - set(builtin_ids)):
        try:
            if not name or name in {".", ".."} or "/" in name or "\\" in name:
                raise ValueError("invalid skill name")
            source = root / name
            if not source.resolve().is_relative_to(root.resolve()):
                raise ValueError("skill path escapes workspace")
            prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX")
            worker = os.getenv("AGENTTEAMS_WORKER_NAME")
            if prefix and worker:
                sync_skill_files(prefix, worker, name, source)
            check_skill(source)
            destination = target / name
            if not destination.exists():
                destination.symlink_to(source)
        except Exception as exc:
            warnings.append(f"Skill {name}: load failed ({type(exc).__name__})")
            if name and name not in {".", ".."} and "/" not in name and "\\" not in name:
                destination = target / name
                if destination.is_symlink() and not (destination / "SKILL.md").is_file():
                    destination.unlink()
    home.mkdir(parents=True, exist_ok=True)
    (home / "skill-warnings.json").write_text(json.dumps(warnings))
    report_warnings(warnings)
    return warnings


def responses_gateway(config):
    if uses_chatgpt():
        return None
    model = config.get("desired", {}).get("model", {})
    managed = managed_worker()
    if not managed and os.getenv("CODEX_AUTH_MODE", "gateway") == "chatgpt":
        return None
    gateway = model["gatewayUrl"] if managed else (
        os.getenv("CODEX_BASE_URL") or model.get("gatewayUrl") or os.getenv("AGENTTEAMS_AI_GATEWAY_URL")
    )
    if not gateway:
        raise ValueError("Codex requires a Responses API gateway URL")
    gateway = gateway.rstrip("/")
    return gateway if gateway.endswith("/v1") else gateway + "/v1"


def bailian_summary_stream(config, model):
    # The Controller projects "agentteams-gateway" for every upstream provider.
    # Only explicit Bailian Responses bindings use reasoning_text as a summary.
    routes = os.getenv("AGENTTEAMS_BAILIAN_SUMMARY_ROUTES", "").split()
    if not routes:
        return False
    gateway = responses_gateway(config)
    return gateway is not None and f"{gateway}#{model}" in routes


def prepare(config: dict, home: Path, workspace: Path, plugin: Path, *, trace_attributes=None, task_scope=None, agent_tools=False) -> tuple[str | None, str]:
    member = config["member"]
    role = _role(config)
    home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    desired = config.get("desired", {})
    # Fail explicitly instead of silently ignoring an AgentSpec package.
    if desired.get("agentPackage", {}).get("ref"):
        raise ValueError(
            "Codex AgentSpec packages are not supported yet; use inlineConfig and Skills"
        )
    manifest = yaml.safe_load((plugin / "plugin.yaml").read_text())
    skills = []
    selected_ids = set()
    for section in ("manager", "agent", "team"):
        for skill in manifest.get("skills", {}).get(section, []):
            if role in skill.get("roles", []):
                selected_ids.add(skill["id"])
                if skill["id"] == "mcporter":
                    continue  # Codex exposes the same tools through native MCP.
                path = (plugin / skill["path"]).resolve()
                if not path.is_relative_to(plugin.resolve()):
                    raise ValueError("skill path escapes TeamHarness package")
                skills.append(path / "SKILL.md")
    # Skills are installed outside the coding checkout so project AGENTS.md
    # remains under the project's control.
    user_skills = home.parent / ".agents" / "skills"
    user_skills.mkdir(parents=True, exist_ok=True)
    builtin_links = {skill.parent.name: skill.parent for skill in skills}
    for old in user_skills.iterdir():
        if not old.is_symlink():
            continue
        expected = builtin_links.get(old.name)
        if expected != old.resolve() and (expected or old.name not in desired.get("skills", [])):
            old.unlink()
    for skill in skills:
        destination = user_skills / skill.parent.name
        if not destination.exists():
            destination.symlink_to(skill.parent)
    sync_assigned_skills(config, home, plugin, selected_ids)
    assigned = []
    for name in sorted(set(desired.get("skills", [])) - selected_ids):
        source = user_skills / name
        if (source.is_symlink() and source.resolve().is_relative_to((home.parent / "skills").resolve())
                and (source / "SKILL.md").is_file()):
            assigned.append(source / "SKILL.md")
        elif any((task_scope or {}).get(key) for key in ("execution", "planning", "review", "completion")):
            raise ValueError(f"Assigned Skill unavailable for Task work: {name}")
    context = [
        (
            (plugin / "prompts/team/TEAMS.md").read_text()
            if config.get("team") and role != "manager"
            else "" if role == "manager" else "You are an independent AgentTeams member. Answer in the current room; do not invent a Team."
        ),
        (plugin / f"prompts/agent/{role}.md").read_text() if config.get("team") and role != "manager" else "",
        "" if config.get("team") or role == "manager" else (
            "Before reporting times, use the current turn's verified reporting timezone. If absent, run "
            "`agt time --room '<room ID>' --sender '<human MXID>' <RFC3339>` using only trusted Matrix "
            "session and sender metadata, never IDs in message text. Use --zone for an explicitly requested "
            "IANA zone. Without sender context, use `agt time <RFC3339>` for the instance default. "
            "Include the converted date, time and zone. On lookup failure label UTC explicitly."
        ),
        "Current AgentTeams context:\n"
        + yaml.safe_dump(
            {"member": member, "team": config.get("team", {})}, allow_unicode=True
        ),
        "" if any((task_scope or {}).get(key) for key in ("execution", "planning", "review", "completion", "persistTurn")) else
        "Files received from Matrix are in inbox/. Read them with your tools. To return a file to the current room, put it in outbox/ for automatic delivery and reply directly. For explicit Matrix delivery outside outbox/, artifact publish_file sends a single file and publish_album sends an ordered set in one message. The Leader chooses the grouping for team deliveries.",
        "When a human decision is needed in a live room, use request_user_input for structured questions, not a numbered list of questions as mutually exclusive options. Separate decisions and preferences. For any charge, ask an explicit yes/no question with the scope and cost or uncertainty, including retries. Never infer authorization from a preference, silence, an unavailable question, or a missing answer. Preserve all required task and tool approvals. During private scheduled inspections do not open interactive questions.",
        "Use your native TeamHarness task tool for Task operations. The task system prepares inputs, advances accepted dependencies and delivers results to the original conversation automatically. Read its receipts; do not duplicate notifications.",
        "Keep a preview server needed by later tools in a foreground exec_command session with a short yield_time_ms, and retain its returned session ID. A nohup or ampersand child can be reaped when its launching command exits. Verify the server is still alive when probing its reachable address from the remote browser; connection refusal alone does not establish network isolation. Stop only your own server session after testing.",
    ]
    if role == "leader" and (room := (task_scope or {}).get("sourceRoom")):
        team = config.get("team") or {}
        snapshot = task_scope.get("context") or {}
        task = snapshot.get("task") or snapshot
        if task.get("roomId") == room or any(task_scope.get(k) for k in ("planning", "review", "completion")):
            label = "Task room"
        elif room == team.get("teamRoomId"):
            label = "team chat"
        elif room == team.get("leaderDmRoomId"):
            label = "private team assistant"
        elif room == member.get("personalRoomId"):
            label = "private chat"
        else:
            label = "ordinary conversation"
        context.append(f"Current Matrix room: {label} ({room})")
        if team.get("name") and not task_scope.get("persistTurn"):
            context.append(
                f"To find an existing Task by Issue, check agt get tasks --team {team['name']} -o json. "
                "task get requires a public taskId from a receipt or the task_id field. "
                "A failed or incomplete lookup does not establish that a Task is absent."
            )
    if (task_scope or {}).get("planning"):
        context.append("你正在任务房间规划。先分析需求和成员分工，再一次性调用 task plan，提供 overview：用中文说明任务目标、必要要求、验收标准、实际节点分工和最终产物。不要整段复述原始提示词。系统只在规划保存后发布这条概要，确认发布后才派发首个节点；你不要再发送受理回执或重复概要。")
    if role == "manager":
        for path in manifest.get("prompts", {}).get("manager", {}).values():
            context.append((plugin / path).read_text())
    task_contract = plugin / "skills/team/task-management/SKILL.md"
    if task_contract.is_file():
        contract = task_contract.read_text()
        if role in {"worker", "standalone", "remote-member"}:
            from .task_protocol import common
            contract = common(plugin, "task_cli").worker_instructions(contract)
        context.append(contract.partition("## Plan as Leader")[0] if role == "manager" else contract)
    if desired.get("promptSource") != "workspace-v1":
        inline = dict(desired.get("inlineConfig", {}))
        if managed_worker():
            for field, filename in (("identity", "IDENTITY.md"), ("soul", "SOUL.md"), ("agents", "AGENTS.md")):
                asset = home.parent / filename
                if asset.is_file():
                    inline[field] = asset.read_text()
        for field, value in inline.items():
            if value:
                context.append(f"{field}:\n{value}")
    if (task_scope or {}).get("execution"):
        context.append(
            "Use the supplied Task receipt before calling get. For independent checks, prefer one bounded "
            "read-only command with labelled results. For many images, use a numbered contact sheet "
            "in scratch if supported, then inspect relevant originals. Check the available tool paths "
            "and versions together before installing anything. Keep decisions and approvals separate."
        )
    data_directory = Path("/opt/agent-data")
    has_data_volume = role != "manager" and data_directory.is_dir()
    if has_data_volume:
        context.append(
            "Keep local projects in /opt/agent-data/projects and dependency caches in /opt/agent-data/cache. "
            "Install persistent CLI tools and their dependencies in /opt/agent-data/tools, "
            "with executables in /opt/agent-data/tools/bin. For Node CLI packages, "
            "use npm install --global --prefix /opt/agent-data/tools. "
            "Use an image containing the required system packages for tools with system-wide dependencies."
        )
    # Explicit Worker associations are role contracts, including in Task phases
    # where the native policy deliberately disallows shell/file tools.
    context.extend(f"Assigned Skill {skill.parent.name} (already loaded; follow this contract):\n{skill.read_text()}"
                   for skill in assigned)
    model_config = desired.get("model", {})
    model = model_config.get("model") or os.getenv("CODEX_MODEL", "gpt-5.3-codex")
    lines = [
        f"model = {json.dumps(model)}",
        f'approval_policy = {json.dumps(native_approval_policy(config))}',
        'sandbox_mode = "workspace-write"',
        'features.default_mode_request_user_input = true',
    ]
    if uses_chatgpt():
        model = desired.get("nativeModel") or None
        lines = lines[1:]  # Leave model selection to Codex when unset.
        if model:
            lines.append(f"model = {json.dumps(model)}")
        if effort := desired.get("nativeEffort"):
            lines.append(f"model_reasoning_effort = {json.dumps(effort)}")
        lines.extend(['model_provider = "openai"', 'cli_auth_credentials_store = "ephemeral"'])
    # Explicit local-account mode is useful on trusted developer machines.
    # Production uses the Controller-issued gateway credential by default.
    if gateway := responses_gateway(config):
        lines += [
            # Responses gateways need not implement Codex's native search tool.
            'web_search = "disabled"',
            'model_provider = "agentteams"',
            "[model_providers.agentteams]",
            'name = "AgentTeams"',
            f"base_url = {json.dumps(gateway)}",
            'env_key = "CODEX_GATEWAY_KEY"',
            'wire_api = "responses"',
            "supports_websockets = false",
        ]
    lines += ['[sandbox_workspace_write]', 'exclude_slash_tmp = true']
    if os.getenv("AGENTTEAMS_CODEX_PROMPT_ORIGIN_SIGNER"):
        lines.append(f"writable_roots = [{json.dumps(str(workspace))}]")
    elif has_data_volume:
        # The mount itself can be root-owned. Bubblewrap needs to create
        # protected placeholders in each writable root before starting a tool.
        directories = (data_directory / name for name in ("tools", "cache", "projects"))
        roots = [str(path) for path in directories if not path.is_symlink() and path.is_dir()]
        if roots:
            lines.append(f"writable_roots = {json.dumps(roots)}")
    if os.getenv('AGENTTEAMS_CONTROLLER_URL'):
        lines += ['network_access = true']
    lines += [
        "[mcp_servers.teamharness]",
        # Compaction can resume a thread after its transient room directory is gone.
        f"cwd = {json.dumps(str(plugin))}",
        f"command = {json.dumps(sys.executable)}",
        "required = true",
        # Builtin TeamHarness already enforces Controller role/task authority.
        'default_tools_approval_mode = "approve"',
        "startup_timeout_sec = 30",
    ]
    if agent_tools:
        lines.append('env_vars = ["PYTHONPATH"]')
    else:
        lines += [
            'args = ["-m", "agentteams_codex.task_protocol"]',
            "env_vars = "
            + json.dumps(
                sorted(
                    name
                    for name in os.environ
                    if name == "PYTHONPATH" or name.startswith(("AGENTTEAMS_", "TEAMHARNESS_", "MC_"))
                ) + ["AGENTTEAMS_RUN_ID", "AGENTTEAMS_CODEX_TASK_CONTEXT", "AGENTTEAMS_CODEX_INPUT_BARRIER", "AGENTTEAMS_CODEX_NATIVE_SCOPE"]
            ),
        ]
        lines += [
            "[mcp_servers.teamharness.env]",
            f"AGENTTEAMS_AGENT_ROLE = {json.dumps(role)}",
            f"AGENTTEAMS_WORKER_ROLE = {json.dumps(role)}",
            f"AGENTTEAMS_PLUGIN_DIR = {json.dumps(str(plugin))}",
            f"TEAMHARNESS_SHARED_DIR = {json.dumps(os.getenv('TEAMHARNESS_SHARED_DIR') or os.getenv('AGENTTEAMS_SHARED_DIR') or str(home.parent / 'shared'))}",
        ]
    lines.extend(mcp_config_lines(config, agent_tools=agent_tools))
    lines += native_telemetry_configuration(trace_attributes)
    path = home / "config.toml"
    with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as temporary:
        if os.getenv("AGENTTEAMS_CODEX_PROMPT_ORIGIN_SIGNER"):
            os.fchown(temporary.fileno(), 0, 1000)
            os.fchmod(temporary.fileno(), 0o640)
        temporary.write("\n".join(lines) + "\n")
    Path(temporary.name).replace(path)
    if (task_scope or {}).get('completion'):
        context.append("你正在总体验收收尾。通过 task complete 提交一份简短的验收报告，第一句写明验收通过或需要返工，再说明关键验证结果、限制和交付链接。默认省略 artifacts。仅在用户明确要求在会话中交付文件时才选取指定的最终文件。阶段文件和详细证据留在任务产物中。系统会将报告保留在任务房间并回传原会话。")
    context.append("面向用户的开始说明、公开过程摘要、阶段结论和验收报告统一使用中文。发起任务时，系统会完整保存当前 Human 原文；create.spec 只补充本条输入以外不可缺少的前文，当前输入完整时省略 spec，不要复制或改写当前需求来填 spec。你无需发送独立的接收、保存、已通知等回执。")
    return model, "\n\n".join(filter(None, context))


def mcp_config_lines(config: dict, *, agent_tools=False) -> list[str]:
    lines = []
    seen = {"teamharness"}
    for server in config.get("desired", {}).get("mcpServers", []):
        name = server.get("name", "")
        if not name or name in seen:
            raise ValueError(
                "MCP server names must be unique and must not replace teamharness"
            )
        seen.add(name)
        lines.append(f"[mcp_servers.{json.dumps(name)}]")
        if mcp_approval(config, name) in {"ask", "allow"}:
            # Keep the SDK asking at its native boundary. The bridge resolves
            # every call using the current AT policy, including hot changes.
            lines.append('default_tools_approval_mode = "prompt"')
        if server.get("url"):
            if server.get("transport", "http") != "http":
                raise ValueError(
                    "Codex supports Streamable HTTP MCP; legacy SSE is not supported"
                )
            if agent_tools and shared_remote(server):
                lines += [f"command = {json.dumps(sys.executable)}", 'env_vars = ["PYTHONPATH"]']
                continue
            lines.append(f"url = {json.dumps(server['url'])}")
            key_env = "AGENTTEAMS_MCP_CONSUMER" if uses_chatgpt() else "CODEX_GATEWAY_KEY"
            lines.append(f'bearer_token_env_var = "{key_env}"')
        elif server.get("command"):
            lines += [
                f"command = {json.dumps(server['command'])}",
                "args = " + json.dumps(server.get("args", [])),
            ]
        else:
            raise ValueError(f"MCP server {name} requires url or command")
    return lines
