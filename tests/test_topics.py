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


def test_manager_credential_context_requires_verified_room_and_sender():
    from agentteams_codex.topics import manager_context
    bot, user = "@manager:test", "@alice:test"
    member = {"role": "manager", "personalRoomId": "!primary"}
    bridge = SimpleNamespace(user_id=bot, rooms={}, matrix=Mock(), config={"member":member})
    direct = {"roomKind":"direct_room", "managerName":"default",
              "manager":{"userId":bot}, "admin":{"userId":user}}
    topic = {"roomKind":"assistant_topic","assistantId":bot,"ownerId":user,"conversationId":"qa"}
    def state(meta, sender=bot):
        return {"state":{"events":[{"type":"m.room.create","state_key":"","sender":bot},
                   {"type":"room.meta","state_key":"","sender":sender,"content":meta}]}}
    discover_topics(bridge, {"rooms":{"join":{"!l1":state(direct),"!topic":state(topic),"!fake":state(direct,user)}}})
    for room in ["!primary","!l1","!topic"]:
        event = {"room_id":room,"sender":user}
        context = manager_context(bridge, event, True)
        assert "secure input" in context
        assert "--runtime codex --subscription chatgpt" in context
        assert "default and manager are reserved" in context
        assert not manager_context(bridge,event,False)
    assert not manager_context(bridge,{"room_id":"!fake","sender":user},True)
    assert not manager_context(bridge,{"room_id":"!topic","sender":"@other:test"},True)
    discover_topics(bridge, {"rooms":{"join":{"!topic":state(topic,user)}}})
    assert "!topic" not in bridge.rooms
    member["role"] = "team_leader"
    assert not manager_context(bridge,{"room_id":"!primary","sender":user},True)
