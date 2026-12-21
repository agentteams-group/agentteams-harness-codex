"""Discover controller-created assistant topics without trusting room names."""
from urllib.parse import quote


def topic_owner(events, agent):
    state = {e["type"]: e for e in events if e.get("state_key") == "" and e.get("type")}
    meta = state.get("room.meta", {})
    content = meta.get("content") or {}
    if (state.get("m.room.create", {}).get("sender") == agent and meta.get("sender") == agent
            and content.get("assistantId") == agent and content.get("roomKind") == "assistant_topic"
            and content.get("conversationId") and isinstance(content.get("ownerId"), str)
            and content["ownerId"].startswith("@") and content["ownerId"] != agent):
        return content["ownerId"]
    return None


def discover_topics(bridge, payload):
    owners = vars(bridge).setdefault("topic_owners", {})
    if (bridge.config.get("member") or {}).get("role") not in {"team_leader", "manager"}:
        return
    rooms = payload.get("rooms", {})
    for room in rooms.get("leave", {}):
        if owners.pop(room, None):
            bridge.rooms.pop(room, None)
    for room, data in rooms.get("join", {}).items():
        events = data.get("state", {}).get("events", []) + data.get("timeline", {}).get("events", [])
        if room == (bridge.config.get("member") or {}).get("personalRoomId"):
            continue
        if room not in owners or any(e.get("type") == "room.meta" for e in events):
            owner = topic_owner(events, bridge.user_id)
            # A resumed sync can start after both creation events. Do not
            # enumerate room histories on startup or poll state on idle sync.
            if not owner and not any(e.get("type") == "room.meta" and (e.get("content") or {}).get("roomKind") != "assistant_topic" for e in events):
                if not any(e.get("type") == "m.room.message"
                                                                  and e.get("sender") != bridge.user_id for e in events):
                    continue
                state = bridge.matrix.request("GET", "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/state")
                owner = topic_owner(state, bridge.user_id)
            owners[room] = owner
        if owners.get(room):
            bridge.rooms[room] = "personal"
