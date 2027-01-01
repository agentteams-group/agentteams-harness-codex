"""The subscription is a launch mode, never inferred from workspace content."""
import json
import os
import socket


def member_runtime():
    return "codex"


def uses_chatgpt():
    return os.getenv("AGENTTEAMS_CODEX_SUBSCRIPTION") == "1"


def public_failure(error):
    """Map CLI errors to safe text before logging, recovery or Matrix delivery."""
    detail = str(error).lower()
    if "model_not_found" in detail or "not supported when using codex" in detail:
        return {"message": "ChatGPT 拒绝了当前模型（model_not_found）。请检查账号的模型权限和 Codex 版本，或选择其他订阅模型。"}
    if "unauthorized" in detail or "401" in detail:
        return {"message": "ChatGPT 登录已失效，请在模型连接中重新授权。"}
    if "429" in detail or "usagelimitexceeded" in detail or "quota" in detail:
        return {"message": "ChatGPT 订阅额度或请求频率受限，请稍后重试。",
                "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 429}}}
    return {"message": "ChatGPT 订阅请求未完成，请检查登录状态与模型设置。"}


def turn_grant(generation=None):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(30)
        stream.connect("/run/at-chatgpt.sock")
        stream.sendall((json.dumps(["refresh", generation] if generation else ["grant", ""]) + "\n").encode())
        return json.loads(stream.makefile().readline(65536))
