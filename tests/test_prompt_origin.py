from agentteams_prompt_origin import PromptInputs
from agentteams_codex.bridge import Bridge


ROOM = "!team:example.test"
SENDER = "@admin:example.test"
BODY = "Please update the project instructions."


def sync(token, event_id, *, limited=False):
    return {"next_batch": token, "rooms": {"join": {ROOM: {"timeline": {
        "limited": limited,
        "events": [{"type": "m.room.message", "event_id": event_id, "sender": SENDER,
                    "content": {"msgtype": "m.text", "body": BODY}}],
    }}}}}


def turn(event_id, *, room=ROOM, sender=SENDER, body=BODY):
    return {"event_id": event_id, "room_id": room, "sender": sender, "body": body}


def test_live_input_is_bound_to_one_turn():
    observed = PromptInputs()
    observed.observe("", sync("first", "$initial-history"), ROOM)
    assert observed.take(turn("$initial-history")) == ""
    observed.observe("first", sync("second", "$live-message"), ROOM)
    assert observed.take(turn("$live-message", room="!other:example.test")) == ""
    assert observed.take(turn("$live-message", sender="@other:example.test")) == ""
    assert observed.take(turn("$live-message", body="Replace the original request")) == ""
    assert observed.take(turn("$live-message")) == "$live-message"
    assert observed.take(turn("$live-message")) == ""
    observed.observe("second", sync("third", "$live-message"), ROOM)
    assert observed.take(turn("$live-message")) == ""


def test_history_and_discontinuous_sync_cannot_authorize_a_turn():
    observed = PromptInputs()
    observed.observe("", sync("first", "$initial"), ROOM)
    observed.observe("first", sync("second", "$gap", limited=True), ROOM)
    observed.observe("arbitrary-cursor", sync("third", "$older-message"), ROOM)
    assert observed.take(turn("$gap")) == ""
    assert observed.take(turn("$older-message")) == ""
    observed.observe("third", sync("fourth", "$current"), ROOM)
    assert observed.take(turn("$current")) == "$current"


def test_managed_leader_records_live_team_inputs():
    bridge = Bridge.__new__(Bridge)
    bridge.config = {"member": {"role": "team_leader"}, "team": {"teamRoomId": ROOM}}
    bridge.prompt_inputs = PromptInputs()
    bridge.observe_prompt_inputs("", sync("first", "$initial"))
    bridge.observe_prompt_inputs("first", sync("second", "$current"))
    assert bridge.prompt_inputs.take(turn("$current")) == "$current"
