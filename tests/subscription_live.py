"""Opt-in single inference, with no credential or model output in logs."""
from pathlib import Path
import os
import time
from agentteams_codex.client import Client

home = Path(os.environ["CODEX_HOME"])
stage = "waiting"
try:
    for _ in range(720):
        if Path("/run/at-infer").is_file():
            break
        time.sleep(1)
    else:
        raise TimeoutError()
    stage = "app-server-auth"
    with Client(home.parent, timeout=45, config_args=["-c", 'sandbox_mode="read-only"',
                "-c", 'approval_policy="never"', "-c", 'web_search="disabled"']) as cli:
        stage = "account"
        assert cli.request("account/read", {"refreshToken": False})["account"]["type"] == "chatgpt"
        stage = "thread"
        thread = cli.open_thread(None, home.parent, os.environ.get("AT_TEST_MODEL"), "Do not use tools. Return only the requested text.")
        stage = "turn"
        turn = cli.start(thread["id"], "Reply with only the word OK.")
        matched = False
        for _ in range(500):
            event = cli.next_event(timeout=60)
            params = event.get("params", {})
            item = params.get("item", {})
            if event.get("method") == "item/completed" and item.get("type") == "agentMessage":
                matched = item["text"].strip() == "OK"
            if event.get("method") == "turn/completed" and params.get("turn", {}).get("id") == turn["id"]:
                status = params["turn"]["status"]
                if status != "completed":
                    error = params["turn"].get("error") or {}
                    info = error.get("codexErrorInfo")
                    if isinstance(info, dict):
                        info = next(iter(info), "")
                    if "model_not_found" in str(error) or "not supported when using Codex" in str(error):
                        stage = "model_not_found"
                    if info in ("usageLimitExceeded", "unauthorized", "httpConnectionFailed", "contextWindowExceeded"):
                        stage = info
                    raise RuntimeError()
                break
        else:
            raise TimeoutError()
        assert matched
    stage = "isolation"
    assert not (home / "auth.json").exists()
    assert not os.access("/var/lib/codex-chatgpt", os.R_OK)
    result = "PASS authenticated ChatGPT turn, exact response, no member auth file"
except Exception as exc:
    result = "FAIL " + stage + " " + type(exc).__name__
(home.parent / "result").write_text(result)
time.sleep(600)
