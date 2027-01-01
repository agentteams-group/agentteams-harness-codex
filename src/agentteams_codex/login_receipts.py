"""Resume the original Teami conversation from a Controller-confirmed login."""
from datetime import datetime
import re
import time

from task_coordination import controller_json


def watch_card(record, reply_id):
    if record["event"].get("login_receipt"):
        return
    match = re.fullmatch(r"\[secure_input:([a-f0-9]{32})\]", record["answer"].strip())
    if match:
        record["login_watch"] = {"id": match[1], "reply": reply_id, "since": time.time()}


def check_login_cards(bridge, fetch=controller_json):
    journal = bridge.journal
    with journal.lock:
        watches = [(key, row, row["login_watch"]) for key, row in journal.data["events"].items()
                   if row["status"] == "completed" and "login_watch" in row]
    for key, row, watch in watches:
        source = row["event"]
        room = source["room_id"]
        now = time.time()
        if room not in bridge.rooms and now < watch["since"] + 900:
            continue
        notice = None
        try:
            if now < watch["since"] + 900 and bridge.rooms.get(room) == "personal":
                card = watch["id"]
                receipt = fetch("secure-inputs/" + card)
                provider, name = receipt.get("provider"), receipt.get("name", "")
                if (receipt.get("id") == card and receipt.get("recipient") == source["sender"]
                        and provider in {"chatgpt-worker", "chatgpt-manager"}
                        and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", name) and name not in {".", ".."}):
                    if receipt.get("status") == "pending":
                        continue
                    if receipt.get("status") == "saved":
                        confirmed = datetime.fromisoformat(receipt["confirmedAt"].replace("Z", "+00:00")).timestamp()
                        if watch["since"] - 5 <= confirmed <= time.time() + 5:
                            if not bridge.direct_member(source):
                                continue
                            if fetch(f"native-status/{provider}/{name}").get("authenticated") is not True:
                                continue
                            # This is a self-trigger, never an impersonated human or a new grant.
                            notice = {"room_id": room, "event_id": watch["reply"], "sender": bridge.user_id,
                                      "kind": "text", "login_receipt": True,
                                      "body": f"系统通知：{name} 的 ChatGPT 登录已确认。请核对该成员的运行和订阅状态，"
                                              "仅继续此前等待本次登录的请求，汇报结果或阻塞原因。"
                                              "不要重复授权、重做已完成的操作或执行已取消的请求。"}
        except (OSError, ValueError, KeyError, TypeError):
            continue
        with journal.lock:
            events = journal.data["events"]
            if events.get(key) is not row or row.get("login_watch") != watch:
                continue
            # Mark consumed and enqueue in one durable write. Preserve the Matrix cursor.
            del row["login_watch"]
            if notice:
                # A retried delivery of the same card cannot schedule another turn.
                for duplicate in events.values():
                    if duplicate.get("login_watch", {}).get("id") == watch["id"]:
                        del duplicate["login_watch"]
                events.setdefault(watch["reply"], {"event": notice, "status": "queued"})
            journal.save()


def monitor_logins(bridge):
    while not bridge.stop.wait(5):
        try:
            check_login_cards(bridge)
        except Exception as error:
            from runtime_observability import event
            event("login.monitor_failed", error_type=type(error).__name__)
