from datetime import datetime, timezone
from unittest.mock import Mock
import pytest

from agentteams_codex.bridge import Bridge, Journal
from agentteams_codex.login_receipts import check_login_cards, watch_card


@pytest.fixture
def manager(tmp_path):
    bridge = Bridge.__new__(Bridge)
    bridge.user_id = "@teami:test"
    bridge.rooms = {"!private": "personal"}
    bridge.agent_ids = {bridge.user_id}
    bridge.matrix = Mock()
    bridge.matrix.request.return_value = {"joined": {bridge.user_id: {}, "@admin:test": {}}}
    bridge.journal = Journal(tmp_path / "turns.json")
    row = {"event": {"room_id": "!private", "sender": "@admin:test", "event_id": "$original"},
           "answer": "[secure_input:" + "a"*32 + "]", "status": "completed"}
    watch_card(row, "$card")
    bridge.journal.data["events"]["$original"] = row
    bridge.journal.data["cursor"] = "preserve"
    bridge.journal.save()
    return bridge


def saved(**changes):
    return dict({"id": "a"*32, "recipient": "@admin:test", "provider": "chatgpt-worker",
                 "name": "music-team-leader", "status": "saved",
                 "confirmedAt": datetime.now(timezone.utc).isoformat(), "deviceCode": "private-code"}, **changes)


def test_backend_continues_once_across_restart_without_client(manager):
    fetch = Mock(side_effect=[saved(status="pending"), OSError(), saved(), {"authenticated": False},
                              saved(), {"authenticated": True}])
    for _ in range(3):
        check_login_cards(manager, fetch)
        assert "$card" not in manager.journal.data["events"]
    manager.journal = Journal(manager.journal.path)
    check_login_cards(manager, fetch)
    manager.journal = Journal(manager.journal.path)
    check_login_cards(manager, fetch)
    assert fetch.call_count == 6
    assert fetch.call_args.args == ("native-status/chatgpt-worker/music-team-leader",)
    assert manager.journal.data["cursor"] == "preserve"
    queued = manager.journal.data["events"]["$card"]
    assert queued["status"] == "queued"
    assert queued["event"]["sender"] == manager.user_id
    assert queued["event"]["room_id"] == "!private"
    assert "music-team-leader" in queued["event"]["body"]
    assert "private-code" not in manager.journal.path.read_text()


@pytest.mark.parametrize("changes", [{"recipient": "@other:test"}, {"provider": "api-key"},
    {"id": "b"*32}, {"status": "cancelled"}, {"confirmedAt": "2020-01-01T00:00:00Z"}, {"name": "../other"}])
def test_unrelated_or_stale_receipt_cannot_resume(manager, changes):
    check_login_cards(manager, lambda path: saved(**changes))
    assert "$card" not in manager.journal.data["events"]
    assert "login_watch" not in manager.journal.data["events"]["$original"]


def test_private_membership_rechecked(manager):
    manager.matrix.request.return_value["joined"]["@third:test"] = {}
    check_login_cards(manager, lambda path: saved())
    assert "$card" not in manager.journal.data["events"]


def test_card_delivery_to_followup_uses_same_room_and_never_sends_fake_input(manager, tmp_path):
    manager.name = "teami"
    manager.workspace = tmp_path
    manager.manager_receipts = Mock()
    manager.manager_receipts.was_completed.return_value = False
    manager.persist_codex = Mock()
    manager.matrix.send_content.side_effect = ["$sent-card", "$answer"]
    manager.run_turn = Mock(side_effect=["[secure_input:" + "a"*32 + "]", "已确认运行状态"])
    source = manager.journal.data["events"]["$original"]["event"]
    manager.journal.data["events"].clear()
    manager.journal.ingest([dict(source, body="切换订阅")], "next")
    manager.process("$original", manager.journal.data["events"]["$original"])
    manager.journal = Journal(manager.journal.path)
    check_login_cards(manager, Mock(side_effect=[saved(), {"authenticated":True}]))
    manager.process("$sent-card", manager.journal.data["events"]["$sent-card"])
    assert manager.run_turn.call_count == 2
    assert manager.matrix.send_content.call_count == 2
    room, content, _ = manager.matrix.send_content.call_args.args
    assert room == "!private"
    assert content["body"] == "已确认运行状态"
    assert content["m.relates_to"]["m.in_reply_to"]["event_id"] == "$sent-card"
