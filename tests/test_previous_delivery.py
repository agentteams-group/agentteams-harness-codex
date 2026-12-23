from agentteams_codex.task_protocol import filter_prior_outputs, prior_delivery_versions


def test_new_attachment_cannot_implicitly_resend_old_task_bytes():
    digest = "a" * 64
    receipt = dict(status="completed", sourceEventId="$old", reportMessageId="$report",
                   taskId="old", roomId="!room", artifacts=[dict(messageId="$file", version=digest)])
    page = {"deliveries": [receipt]}
    versions = prior_delivery_versions(page, "!room", "$new")
    assert versions == {digest: "old"}
    assert not prior_delivery_versions(page, "!room", "$old")
    assert not prior_delivery_versions(page, "!other", "$new")
    assert not prior_delivery_versions({"deliveries": [dict(receipt, status="pending")]}, "!room", "$new")
    record = {"previously_delivered": versions}
    tx = {"renamed.mp4": "a", "new.pdf": "b"}
    hashes = {"renamed.mp4": digest, "new.pdf": "b" * 64}
    assert filter_prior_outputs(record, {"body": "这个版本怎么样"}, tx, hashes) == {"new.pdf": "b"}
    assert filter_prior_outputs(record, {"body": "再发一下上次的视频"}, tx, hashes) == tx


def test_file_turn_collects_receipt_hash_without_injecting_unrelated_report(monkeypatch):
    from agentteams_codex import task_protocol
    digest = "b" * 64
    old = dict(status="completed", roomId="!room", sourceEventId="$earlier", taskId="task-old",
               reportMessageId="$receipt", artifacts=[dict(messageId="$file", version=digest)])

    class Native:
        @staticmethod
        def controller_json(route):
            return {"deliveries": [old], "nextCursor": "more"}

        @staticmethod
        def invoke(payload, get_json):
            assert get_json("test") == {"deliveries": [], "nextCursor": "more"}
            return {"facts": [], "acknowledgements": {}}

    monkeypatch.setenv("AGENTTEAMS_CONTROLLER_URL", "http://example.invalid")
    monkeypatch.setattr(task_protocol, "common", lambda *_: Native)
    record = {}
    event = dict(filename="new.pdf", body="Review this", event_id="$new")
    assert task_protocol.delivery_context(None, "manager", "!room", {}, event=event, record=record) == ("", {})
    assert record["previously_delivered"] == {digest: "task-old"}
