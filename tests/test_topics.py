from types import SimpleNamespace
from unittest.mock import Mock

from agentteams_codex.topics import discover_topics
from agentteams_codex.managed_matrix import turn_slot


def test_topic_scope_and_thread_isolation():
    bot, user = "@leader:test", "@alice:test"
    bridge = SimpleNamespace(user_id=bot, rooms={}, matrix=Mock(), config={"member":{"role":"team_leader"}})
    def state(sender):
        return {"state":{"events":[{"type":"m.room.create","state_key":"","sender":sender},
            {"type":"room.meta","state_key":"","sender":sender,"content":{"roomKind":"assistant_topic",
            "ownerId":user,"assistantId":bot,"conversationId":"abc"}}]}}
    discover_topics(bridge, {"rooms":{"join":{"!a":state(bot),"!b":state(bot),"!spoof":state(user)}}})
    assert bridge.rooms == {"!a":"personal","!b":"personal"}
    assert turn_slot({"room_id":"!a"}) != turn_slot({"room_id":"!b"})
    assert bridge.topic_owners["!a"] == user
    discover_topics(bridge, {"rooms":{"leave":{"!a":{}}}})
    assert "!a" not in bridge.rooms
    bridge.matrix.request.assert_not_called()


def test_restart_resolves_metadata_once():
    bot = "@manager:test"
    bridge = SimpleNamespace(user_id=bot, rooms={}, matrix=Mock(), config={"member":{"role":"manager"}})
    bridge.matrix.request.return_value = [{"type":"m.room.create","state_key":"","sender":bot},
        {"type":"room.meta","state_key":"","sender":bot,"content":{"roomKind":"assistant_topic",
         "ownerId":"@alice:test","assistantId":bot,"conversationId":"abc"}}]
    payload={"rooms":{"join":{"!topic":{"timeline":{"events":[{"type":"m.room.message","sender":"@alice:test"}]}}}}}
    discover_topics(bridge,payload)
    discover_topics(bridge,payload)
    assert bridge.rooms["!topic"] == "personal"
    bridge.matrix.request.assert_called_once()
