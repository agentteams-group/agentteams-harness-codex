"""Discover controller-created assistant topics without trusting room names."""
from urllib.parse import quote


def topic_owner(events, agent, *, manager=False):
    state = {e["type"]: e for e in events if e.get("state_key") == "" and e.get("type")}
    meta = state.get("room.meta", {})
    content = meta.get("content") or {}
    if state.get("m.room.create", {}).get("sender") != agent or meta.get("sender") != agent:
        return None
    if content.get("roomKind") == "assistant_topic" and content.get("assistantId") == agent and content.get("conversationId"):
        owner = content.get("ownerId")
    elif manager and content.get("roomKind") == "direct_room" and content.get("managerName"):
        # Each additional L1 has a separate controller-provisioned Manager room.
        identity, admin = content.get("manager"), content.get("admin")
        if not isinstance(identity, dict) or identity.get("userId") != agent or not isinstance(admin, dict):
            return None
        owner = admin.get("userId")
    else:
        return None
    return owner if isinstance(owner, str) and owner.startswith("@") and owner != agent else None


def manager_context(bridge, event, direct):
    member = (getattr(bridge, "config", None) or {}).get("member") or {}
    if not direct or member.get("role") != "manager":
        return ""
    room = event["room_id"]
    if (room != member.get("personalRoomId")
            and not ((getattr(bridge, "topic_owners", None) or {}).get(room) == event["sender"])):
        return ""
    # Resumed native threads can retain pre-upgrade create commands. Keep the
    # current CLI contract in the verified per-turn context as well.
    return ("Verified private Manager conversation. This room supports secure input even when it differs "
            "from personalRoomId. For credential setup, follow gateway-management here using the Matrix "
            "sender above as recipient. The Controller verifies admin/L1 permission. Do not redirect to another DM.\n"
            "For Worker creation, use separate --runtime and --subscription flags even if earlier "
            "instructions combined them. For Codex with ChatGPT use --runtime codex --subscription chatgpt. "
            "Choose an unused Worker name. Both default and manager are reserved.\n")


def discover_topics(bridge, payload):
    owners = vars(bridge).setdefault("topic_owners", {})
    if (bridge.config.get("member") or {}).get("role") not in {"team_leader", "manager"}:
        return
    manager = bridge.config["member"]["role"] == "manager"
    rooms = payload.get("rooms", {})
    for room in rooms.get("leave", {}):
        if owners.pop(room, None):
            bridge.rooms.pop(room, None)
    for room, data in rooms.get("join", {}).items():
        events = data.get("state", {}).get("events", []) + data.get("timeline", {}).get("events", [])
        if room == (bridge.config.get("member") or {}).get("personalRoomId"):
            continue
        if room not in owners or any(e.get("type") == "room.meta" for e in events):
            owner = topic_owner(events, bridge.user_id, manager=manager)
            # A resumed sync can start after both creation events. Do not
            # enumerate room histories on startup or poll state on idle sync.
            if not owner and owners.get(room):
                bridge.rooms.pop(room, None)
                owners.pop(room, None)
            kinds = {"assistant_topic", "direct_room"} if manager else {"assistant_topic"}
            if not owner and not any(e.get("type") == "room.meta" and
                                     (e.get("content") or {}).get("roomKind") not in kinds for e in events):
                if not any(e.get("type") == "m.room.message" and e.get("sender") != bridge.user_id for e in events):
                    continue
                state = bridge.matrix.request("GET", "/_matrix/client/v3/rooms/" + quote(room, safe="") + "/state")
                owner = topic_owner(state, bridge.user_id, manager=manager)
            owners[room] = owner
        if owners.get(room):
            bridge.rooms[room] = "personal"
