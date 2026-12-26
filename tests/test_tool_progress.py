import json
import os
import sys
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "src"),
                str(Path(os.environ["AT_SOURCE"]) / "shared/lib")]
from agentteams_codex.tool_progress import ToolProgress, run_id


class ToolProgressTests(unittest.TestCase):
    def setUp(self):
        self.matrix = Mock()
        self.matrix.send_content.return_value = "$tool"
        self.event = {"room_id": "!task:test", "event_id": "$assignment"}
        self.progress = ToolProgress(self.matrix, self.event, "thread:turn")

    def test_private_inspection_never_sends_progress_or_empty_end(self):
        for meta in ({"teamharness_coordination": {"kind": "task_persist"}}, {"private_inspection": True}):
            progress = ToolProgress(self.matrix, {**self.event, "_task_protocol_meta": meta}, "turn")
            item = {"type": "commandExecution", "id": "check", "command": "pwd"}
            progress.update("item/started", item)
            progress.update("item/completed", {**item, "status": "completed"})
            progress.finish("quiet")
            self.matrix.send_content.assert_not_called()

    def content(self, index=-1):
        return self.matrix.send_content.call_args_list[index].args[1]

    def test_supplement_starts_a_segment_without_moving_the_running_tool(self):
        first = {"type": "commandExecution", "id": "first", "command": "sleep 1"}
        second = {"type": "commandExecution", "id": "second", "command": "pwd"}
        self.progress.update("item/started", first, received_ns=10)
        self.progress.continue_after("$supplement", received_ns=20)
        self.assertEqual(self.matrix.send_content.call_count, 1)
        self.progress.publish_feedback("$supplement", "我会把隐藏文件也列出来。")
        self.progress.update("item/completed", {**first, "status": "completed", "exitCode": 0}, received_ns=30)
        self.progress.update("item/started", second, received_ns=40)
        ack = self.content(1)
        self.assertEqual(ack["body"], "我会把隐藏文件也列出来。")
        self.assertEqual(ack["m.relates_to"]["m.in_reply_to"]["event_id"], "$supplement")
        self.assertIs(ack["org.agentteams.run"]["supplement_ack"], True)
        self.assertNotIn("supplement_event_id", self.content(2)["m.new_content"]["org.agentteams.run"])
        self.assertEqual(self.content(3)["org.agentteams.run"]["supplement_event_id"], "$supplement")
        self.assertEqual(self.content(3)["org.agentteams.run"]["run_id"], "thread:turn")

    def test_first_public_commentary_before_the_next_tool_updates_acknowledgement(self):
        self.progress.continue_after("$supplement", received_ns=20)
        self.progress.publish_feedback("$supplement", "I'll check the update.")
        self.progress.update("item/completed", {"type": "agentMessage", "id": "progress",
            "phase": "commentary", "text": "I will use the new value."}, received_ns=30)
        edit = self.content()
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        self.assertEqual(edit["m.new_content"]["org.agentteams.run"]["blocks"],
                         [{"type": "text", "text": "I will use the new value."}])

    def test_generated_feedback_can_follow_the_next_tool_without_a_placeholder(self):
        self.progress.continue_after("$supplement", received_ns=20)
        self.progress.update("item/started", {"type": "commandExecution", "id": "next",
            "command": "ls -la"}, received_ns=30)
        self.assertEqual(self.matrix.send_content.call_count, 1)
        self.progress.publish_feedback("$supplement", "我会把隐藏文件也列出来。")
        self.assertEqual(self.content()["body"], "我会把隐藏文件也列出来。")
        self.progress.publish_feedback("$supplement", "A duplicate.")
        self.assertEqual(self.matrix.send_content.call_count, 2)

    def test_group_supplement_publishes_agent_commentary_only_after_acceptance(self):
        progress = ToolProgress(self.matrix, {**self.event, "leader_intake": {"eligible": True}},
                                "group", stream_answer=True)
        progress.continue_after("$more", received_ns=20, awaiting_confirmation=True)
        progress.update("item/completed", {"type": "agentMessage", "id": "comment",
            "phase": "commentary", "text": "我会检查视频接口是否能调用。"}, received_ns=30)
        self.matrix.send_content.assert_not_called()
        progress.confirm_supplement("$more", accepted=True)
        self.assertEqual(self.content()["body"], "我会检查视频接口是否能调用。")
        self.assertIs(self.content()["org.agentteams.run"]["supplement_progress"], True)
        self.assertEqual(self.content()["m.relates_to"]["m.in_reply_to"]["event_id"], "$more")
        progress.confirm_supplement("$more", accepted=True)
        self.assertEqual(self.matrix.send_content.call_count, 1)

    def test_rejected_group_supplement_never_publishes_agent_commentary(self):
        progress = ToolProgress(self.matrix, self.event, "group")
        progress.continue_after("$more", received_ns=20, awaiting_confirmation=True)
        item = {"type": "agentMessage", "id": "comment", "phase": "commentary", "text": "我会检查接口。"}
        progress.update("item/completed", item, received_ns=30)
        progress.confirm_supplement("$more", accepted=False)
        progress.update("item/completed", item, received_ns=50)
        self.matrix.send_content.assert_not_called()

    def test_command_start_and_finish_edit_one_card_with_actual_details(self):
        item = {"type": "commandExecution", "id": "call-1", "command": "node --test", "cwd": "/workspace"}
        with patch("agentteams_codex.tool_progress.time.time", side_effect=[100, 102.5]):
            self.progress.update("item/started", item, received_ns=100_000_000_000)
            self.progress.update("item/completed", {**item, "status": "completed", "exitCode": 0, "aggregatedOutput": "24 tests passed"},
                                 received_ns=102_500_000_000)
        start, edit = self.content(0), self.content(1)
        block = start["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["tool_name"], "execute_command")
        self.assertEqual(block["arguments"], {"command": "node --test", "cwd": "/workspace"})
        self.assertEqual(block["status"], "running")
        self.assertTrue(start["org.agentteams.progress_only"])
        self.assertEqual(start["m.mentions"], {"user_ids": []})
        self.assertEqual(start["m.relates_to"]["m.in_reply_to"]["event_id"], "$assignment")
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        end = edit["m.new_content"]["org.agentteams.run"]["blocks"][0]
        self.assertEqual(end["tool_call_id"], block["tool_call_id"])
        self.assertEqual(end["status"], "succeeded")
        self.assertEqual((end["started_at"], end["finished_at"]), (100000, 102500))
        self.assertEqual(end["result"], {"output": "24 tests passed", "exit_code": 0})

    def test_consecutive_tools_are_not_throttled_and_failed_exit_is_not_success(self):
        for i in range(2):
            item = {"type": "commandExecution", "id": str(i), "command": "false"}
            self.progress.update("item/started", item)
            self.progress.update("item/completed", {**item, "status": "completed", "exitCode": 1, "aggregatedOutput": "failed"})
        self.assertEqual(self.matrix.send_content.call_count, 4)
        self.assertEqual(self.content()["m.new_content"]["org.agentteams.run"]["blocks"][0]["status"], "failed")

    def test_subagent_tools_publish_lifecycle_without_private_thread_data(self):
        item = {"type": "collabAgentToolCall", "id": "spawn", "tool": "spawnAgent",
                "status": "inProgress", "prompt": "扫一下目录\nPRIVATE PROMPT", "senderThreadId": "PRIVATE PARENT"}
        self.progress.update("item/started", item, received_ns=10)
        self.progress.update("item/completed", {**item, "status": "completed",
            "receiverThreadIds": ["PRIVATE CHILD"],
            "agentsStates": {"PRIVATE CHILD": {"status": "running", "message": "PRIVATE OUTPUT"}}},
            received_ns=2_000_010)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        start = self.content(0)["org.agentteams.run"]["blocks"][0]
        self.assertEqual((start["tool_name"], start["status"]), ("spawn_agent", "running"))
        edit = self.content(1)
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        end = edit["m.new_content"]["org.agentteams.run"]["blocks"][0]
        self.assertEqual((end["tool_name"], end["status"]), ("spawn_agent", "succeeded"))
        self.assertEqual(end["arguments"], {"agent_count": 1, "target": "扫一下目录"})
        self.assertEqual(end["result"], {"agent_statuses": ["running"],
                                         "agents": [{"task": "扫一下目录", "status": "running"}]})
        self.assertNotIn("PRIVATE", json.dumps([self.content(0), edit]))
        for native, public in (("sendInput", "send_input"), ("resumeAgent", "resume_agent"),
                               ("wait", "wait_agent"), ("closeAgent", "close_agent")):
            self.progress.update("item/completed", {**item, "id": native, "tool": native, "status": "failed"})
            block = self.content()["org.agentteams.run"]["blocks"][0]
            self.assertEqual((block["tool_name"], block["status"]), (public, "failed"))

    def test_child_without_wait_updates_the_spawn_without_forwarding_private_output(self):
        spawn = {"type": "collabAgentToolCall", "id": "spawn", "tool": "spawnAgent",
                 "status": "completed", "receiverThreadIds": ["private"], "prompt": "扫描目录"}
        self.progress.update("item/completed", spawn)
        client = Mock()
        client.request.return_value = {"thread": {"id": "private", "parentThreadId": "parent",
            "agentNickname": "Hubble", "turns": [{"status": "completed", "items": ["private"]}]}}
        self.progress.refresh_children(client, "parent")
        edit = self.content()
        self.assertEqual(edit["m.relates_to"]["event_id"], "$tool")
        child = edit["m.new_content"]["org.agentteams.run"]["blocks"][0]["subagents"][0]
        self.assertEqual((child["name"], child["status"]), ("Hubble", "completed"))
        self.assertNotIn("private", json.dumps(edit))

    def test_interrupted_subagent_tool_closes_its_visible_step(self):
        self.progress.update("item/started", {"type": "collabAgentToolCall", "id": "wait",
            "tool": "wait", "status": "inProgress"})
        self.progress.finish("cancelled")
        edit = self.content(1)
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        end = edit["m.new_content"]["org.agentteams.run"]["blocks"][0]
        self.assertEqual((end["tool_name"], end["status"]), ("wait_agent", "failed"))

    def test_subagent_names_and_assignments_follow_the_matching_child(self):
        self.progress.note_subagent({"id": "unrelated", "parentThreadId": "elsewhere",
                                    "agentNickname": "Outside"}, "parent")
        self.progress.note_subagent({"id": "child1", "parentThreadId": "parent",
                                    "agentNickname": "Laplace"}, "parent")
        client = Mock()
        client.request.return_value = {"thread": {"id": "child2", "parentThreadId": "parent",
                                                  "agentNickname": "Meitner"}}
        for i, task in enumerate(("扫描目录", "检查测试\n仅这是内部追加说明"), start=1):
            item = {"type": "collabAgentToolCall", "id": f"spawn{i}", "tool": "spawnAgent",
                    "status": "completed", "receiverThreadIds": [f"child{i}"], "prompt": task}
            self.progress.load_subagent_names(client, "parent", item)
            self.progress.update("item/completed", item)
        client.request.assert_called_once_with("thread/read", {"threadId": "child2", "includeTurns": False}, timeout=0.5)
        messages = [call.args[1] for call in self.matrix.send_content.call_args_list]
        self.assertEqual(messages[0]["org.agentteams.run"]["blocks"][0]["arguments"]["target"], "Laplace · 扫描目录")
        self.assertEqual(messages[1]["org.agentteams.run"]["blocks"][0]["arguments"]["target"], "Meitner · 检查测试")
        self.progress.update("item/completed", {"type": "collabAgentToolCall", "id": "wait",
            "tool": "wait", "status": "completed", "receiverThreadIds": ["child1", "child2", "unrelated"],
            "agentsStates": {"child2": {"status": "running", "message": "PRIVATE OUTPUT"},
                             "child1": {"status": "completed"}}})
        block = self.content()["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["arguments"]["target"], "Laplace、Meitner")
        self.assertEqual(block["result"]["agents"], [
            {"name": "Laplace", "task": "扫描目录", "status": "completed"},
            {"name": "Meitner", "task": "检查测试", "status": "running"},
        ])
        children = block["subagents"]
        self.assertEqual([child["name"] for child in children], ["Laplace", "Meitner"])
        self.assertEqual([child["status"] for child in children], ["completed", "running"])
        for i, child in enumerate(children):
            spawned = messages[i]["org.agentteams.run"]["blocks"][0]["subagents"][0]
            self.assertEqual(child["id"], spawned["id"])
            self.assertEqual(child["task"], spawned["task"])
        serialized = json.dumps(self.content())
        for internal in ("child1", "child2", "PRIVATE OUTPUT", "Outside"):
            self.assertNotIn(internal, serialized)

    def test_real_shell_write_uses_the_completion_event_only(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            progress = ToolProgress(self.matrix, self.event, "shell", project=root, output=root)
            if not progress.output_changes:
                self.skipTest('requires task output observation')
            item = {'id': 'shell', 'type': 'commandExecution', 'command': 'printf hello > example.txt'}
            progress.update('item/started', item)
            self.assertNotIn('file_activity', json.dumps(self.content()))
            subprocess.run(['sh', '-c', item['command']], cwd=root, check=True)
            progress.update('item/completed', {**item, 'exitCode': 0, 'status': 'completed'})
            block = self.content()['m.new_content']['org.agentteams.run']['blocks'][0]
            self.assertEqual(block['file_activity']['path'], 'example.txt')
            self.assertEqual(block['arguments']['command'], item['command'])
            self.assertEqual(self.matrix.send_content.call_count, 2)

    def test_multiple_files_share_a_single_native_item(self):
        item = {"type": "fileChange", "id": "multi", "changes": [{"path": "a.py"}, {"path": "b.py"}]}
        self.progress.update("item/started", item)
        self.progress.update("item/completed", {**item, "status": "completed"})
        block = self.content()["m.new_content"]["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["file_activity"]["path"], "a.py")
        self.assertEqual(block["additional_files"], [{"path": "b.py"}])
        self.assertEqual(block["tool_call_id"], "multi")

    def test_mcp_result_error_and_file_changes_use_public_protocol(self):
        item = {"type": "mcpToolCall", "id": "mcp1", "server": "teamharness", "tool": "task", "arguments": {"action": "begin"}}
        self.progress.update("item/started", item)
        self.progress.update("item/completed", {**item, "status": "completed", "result": {"isError": True, "content": [{"type": "text", "text": "not ready"}]}})
        block = self.content()["m.new_content"]["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["tool_name"], "teamharness.task")
        self.assertEqual(block["status"], "failed")
        self.progress.update("item/completed", {"type": "fileChange", "id": "file1", "status": "completed", "changes": [{"path": "team.html", "kind": "add", "diff": "+<h1>小队</h1>"}]})
        block = self.content()["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["tool_name"], "apply_patch")
        self.assertEqual(block["arguments"]["changes"][0]["path"], "team.html")
        self.assertNotIn("started_at", block)

    def test_background_digest_and_unrelated_items_do_not_send_messages(self):
        progress = ToolProgress(self.matrix, {**self.event, "_task_protocol_meta": {"teamharness_coordination": {"kind": "assistant_digest"}}}, "digest")
        progress.update("item/started", {"type": "commandExecution", "id": "1", "command": "ls"})
        self.progress.update("item/started", {"type": "agentMessage", "id": "2"})
        self.matrix.send_content.assert_not_called()

    def test_automatic_agent_reply_publishes_no_card_for_a_silent_turn(self):
        progress = ToolProgress(self.matrix, self.event, "auto", defer=True)
        progress.update("item/completed", {"type": "reasoning", "id": "summary", "summary": ["Check."]})
        progress.finish("quiet", silent=True)
        self.matrix.send_content.assert_not_called()

    def test_automatic_agent_reply_with_an_answer_keeps_finished_tool_details(self):
        progress = ToolProgress(self.matrix, self.event, "auto", defer=True)
        item = {"type": "commandExecution", "id": "call", "command": "pwd"}
        progress.update("item/started", item, received_ns=1_000_000_000)
        progress.update("item/completed", {**item, "status": "completed", "exitCode": 0}, received_ns=1_021_000_000)
        self.matrix.send_content.assert_not_called()
        progress.finish("completed")
        self.assertEqual(self.matrix.send_content.call_count, 2)
        self.assertEqual(self.content(1)["org.agentteams.run"]["blocks"],
                         [{"type": "end", "kind": "completed", "title": "已完成"}])
        block = self.content(0)["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["status"], "succeeded")
        self.assertEqual(block["finished_at"] - block["started_at"], 21)

    def test_redacts_and_bounds_arguments_and_results(self):
        with patch.dict(os.environ, {"MODEL_API_KEY": "private-key-123"}):
            self.progress.update("item/completed", {"type": "mcpToolCall", "id": "secret", "server": "api", "tool": "query", "status": "completed", "arguments": {"api_key": "do-not-show", "command": "curl -H 'Authorization: Bearer private-key-123'"}, "result": {"output": "private-key-123" + "x" * 20000}})
        serialized = json.dumps(self.content())
        self.assertNotIn("private-key-123", serialized)
        self.assertNotIn("do-not-show", serialized)
        block = self.content()["org.agentteams.run"]["blocks"][0]
        self.assertLess(len(json.dumps(block["result"])), 5000)

    def test_missing_command_exit_code_is_not_reported_as_success(self):
        self.progress.update("item/completed", {"type": "commandExecution", "id": "async", "command": "sleep 60", "status": "inProgress", "processId": "42"})
        block = self.content()["org.agentteams.run"]["blocks"][0]
        self.assertEqual(block["status"], "running")
        self.assertNotIn("finished_at", block)

    def test_only_public_summary_and_commentary_are_projected_as_thinking(self):
        self.progress.update('item/completed', {'type': 'reasoning', 'id': 'summary',
            'summary': ['Check the page requirements.'], 'content': ['private raw reasoning']})
        self.progress.update('item/completed', {'type': 'agentMessage', 'id': 'commentary',
            'phase': 'commentary', 'text': 'I will run the focused tests.'})
        self.progress.update('item/completed', {'type': 'agentMessage', 'id': 'answer',
            'phase': 'final_answer', 'text': 'Done'})
        self.assertEqual(self.matrix.send_content.call_count, 2)
        self.assertEqual(self.content()['org.agentteams.run']['blocks'][0]['type'], 'thinking')
        self.assertNotIn('private raw reasoning', str(self.matrix.send_content.call_args_list))

    def test_reasoning_activity_edits_one_notice_until_the_public_summary(self):
        p = self.progress
        p.note_reasoning("r", received_ns=0)
        p.flush_text(now_ns=499_999_999)
        self.matrix.send_content.assert_not_called()
        p.flush_text(now_ns=500_000_000)
        first = self.content()
        self.assertTrue(first["org.agentteams.streaming"])
        self.assertTrue(first["org.agentteams.progress_only"])
        self.assertEqual(first["org.agentteams.run"]["blocks"], [{"type": "thinking", "content": "正在推理…", "activity_only": True}])
        for i in range(1, 401):
            p.note_reasoning("r", received_ns=500_000_000 + i * 4_000_000)
        p.flush_text(now_ns=2_499_999_999)
        self.assertEqual(self.matrix.send_content.call_count, 1)
        p.flush_text(now_ns=2_500_000_000)
        self.assertIn("2 秒", self.content()["m.new_content"]["body"])
        p.flush_text(now_ns=4_500_000_000)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        p.add_text_delta("item/reasoning/summaryTextDelta", {"itemId": "r", "summaryIndex": 0,
                         "delta": "核对变更"}, received_ns=5_000_000_000)
        p.note_reasoning("r", received_ns=5_100_000_000)
        p.flush_text(now_ns=6_500_000_000)
        self.assertEqual(self.content()["m.new_content"]["body"], "核对变更")
        p.update("item/completed", {"type": "reasoning", "id": "r", "summary": ["已核对变更"]})
        self.assertEqual(self.content()["m.new_content"]["body"], "已核对变更")
        self.assertNotIn("activity_only", self.content()["m.new_content"]["org.agentteams.run"]["blocks"][0])
        self.assertNotIn("org.agentteams.streaming", self.content()["m.new_content"])
        for i in range(1, 4):
            self.assertEqual(self.content(i)["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        p.flush_text(now_ns=10**20)
        self.assertEqual(self.matrix.send_content.call_count, 4)

    def test_first_public_summary_does_not_wait_for_the_next_activity_tick(self):
        p = self.progress
        p.note_reasoning("r", received_ns=0)
        p.flush_text(now_ns=500_000_000)
        p.add_text_delta("item/reasoning/summaryTextDelta",
                         {"itemId": "r", "summaryIndex": 0, "delta": "核对范围"}, received_ns=600_000_000)
        p.flush_text(now_ns=1_100_000_000)
        self.assertEqual(self.content()["m.new_content"]["body"], "核对范围")
        self.assertEqual(self.content()["m.relates_to"]["event_id"], "$tool")
        p.add_text_delta("item/reasoning/summaryTextDelta",
                         {"itemId": "r", "summaryIndex": 0, "delta": "和时间"}, received_ns=1_300_000_000)
        p.flush_text(now_ns=2_500_000_000)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        p.flush_text(now_ns=3_100_000_000)
        self.assertEqual(self.content()["m.new_content"]["body"], "核对范围和时间")

    def test_concurrent_rooms_reusing_item_id_keep_their_own_edits(self):
        other = ToolProgress(self.matrix, {**self.event, "room_id": "!dm:test"}, "dm", stream_answer=True)
        self.matrix.send_content.side_effect = ["$task", "$dm", "$task-edit", "$dm-edit"]
        for p in (self.progress, other):
            p.note_reasoning("r", received_ns=0)
            p.flush_text(now_ns=500_000_000)
        self.progress.add_text_delta("item/reasoning/summaryTextDelta",
                                     {"itemId": "r", "summaryIndex": 0, "delta": "Task summary"})
        for p in (self.progress, other):
            p.update("item/completed", {"type": "reasoning", "id": "r"})
        for i, room, target, text in ((2, "!task:test", "$task", "Task summary"),
                                       (3, "!dm:test", "$dm", "推理已结束")):
            self.assertEqual(self.matrix.send_content.call_args_list[i].args[0], room)
            self.assertEqual(self.content(i)["m.relates_to"]["event_id"], target)
            self.assertEqual(self.content(i)["m.new_content"]["body"], text)

    def test_reasoning_without_summary_closes_only_visible_activity(self):
        item = {"type": "reasoning", "id": "r", "summary": [], "content": ["private"]}
        self.progress.note_reasoning("r", received_ns=0)
        self.progress.update("item/completed", item)
        self.progress.flush_text(now_ns=500_000_000)
        self.matrix.send_content.assert_not_called()
        for state, ended in [(None, "推理已结束"), ("cancelled", "推理已停止"), ("failed", "推理已中断")]:
            with self.subTest(state=state):
                self.matrix.reset_mock()
                p = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
                p.note_reasoning("r", received_ns=0)
                p.flush_text(now_ns=500_000_000)
                if state:
                    p.finish(state)
                else:
                    p.update("item/completed", item)
                self.assertEqual(self.content(1)["m.new_content"]["body"], ended)
                self.assertNotIn("org.agentteams.streaming", self.content(1)["m.new_content"])
                block = self.content(1)["m.new_content"]["org.agentteams.run"]["blocks"][0]
                self.assertEqual(block.get("activity_only", False), state is None)
                self.assertNotIn("private", str(self.matrix.send_content.call_args_list))
                self.assertNotIn("r", p.text_streams)

    def test_reasoning_activity_is_scoped_to_visible_turns(self):
        digest = {"teamharness_coordination": {"kind": "assistant_digest"}}
        group = ToolProgress(self.matrix, {**self.event, "leader_intake": {"eligible": True}},
                             "group", stream_answer=True)
        for p in (ToolProgress(self.matrix, self.event, "auto", defer=True), group,
                  ToolProgress(self.matrix, {**self.event, "_task_protocol_meta": digest}, "digest")):
            p.note_reasoning("r", received_ns=0)
            p.flush_text(now_ns=500_000_000)
        self.matrix.send_content.assert_not_called()
        group.preview("收到。")
        group.note_reasoning("r", received_ns=0)
        group.flush_text(now_ns=500_000_000)
        self.assertEqual(self.content()["body"], "正在推理…")
        group.update("item/completed", {"type": "reasoning", "id": "r", "summary": ["private"]})
        self.assertEqual(self.content()["m.new_content"]["body"], "推理已结束")
        self.assertNotIn("private", str(self.matrix.send_content.call_args_list))

    def test_group_summary_only_streams_after_a_visible_reply(self):
        group = ToolProgress(self.matrix, {**self.event, "leader_intake": {"eligible": True}},
                             "group", stream_answer=True)
        delta = {"itemId": "r", "summaryIndex": 0, "delta": "核对任务"}
        group.add_text_delta("item/reasoning/summaryTextDelta", delta, received_ns=0)
        group.flush_text(now_ns=500_000_000)
        self.matrix.send_content.assert_not_called()
        group.preview("收到。")
        group.add_text_delta("item/reasoning/summaryTextDelta", {**delta, "itemId": "next"}, received_ns=600_000_000)
        group.flush_text(now_ns=1_100_000_000)
        self.assertEqual(self.content()["body"], "核对任务")
        group.update("item/completed", {"type": "reasoning", "id": "next", "summary": ["核对任务范围"]})
        self.assertEqual(self.content()["m.new_content"]["body"], "核对任务范围")
        self.assertEqual(self.content()["m.relates_to"]["event_id"], "$tool")
        self.assertNotIn("org.agentteams.streaming", self.content()["m.new_content"])

    def test_public_summary_deltas_edit_one_notice_on_each_two_second_flush(self):
        delta = {"itemId": "reasoning", "summaryIndex": 0, "delta": "First"}
        self.progress.add_text_delta("item/reasoning/textDelta", {**delta, "delta": "private raw reasoning"},
                                     received_ns=1_000_000_000)
        self.progress.add_text_delta("item/reasoning/summaryTextDelta", delta, received_ns=1_000_000_000)
        self.progress.flush_text(now_ns=1_499_999_999)
        self.matrix.send_content.assert_not_called()
        self.progress.flush_text(now_ns=1_500_000_000)
        start = self.content()
        self.assertEqual(start["body"], "First")
        self.progress.add_text_delta("item/reasoning/summaryTextDelta", {**delta, "delta": " section."},
                                     received_ns=1_600_000_000)
        self.progress.flush_text(now_ns=3_499_999_999)
        self.assertEqual(self.matrix.send_content.call_count, 1)
        self.progress.flush_text(now_ns=3_500_000_000)
        edit = self.content()
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        self.assertEqual(edit["m.new_content"]["body"], "First section.")
        self.progress.flush_text(now_ns=7_000_000_000)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        self.progress.update("item/completed", {"type": "reasoning", "id": "reasoning",
                                                "summary": ["Canonical summary."]})
        self.assertEqual(self.content()["m.new_content"]["body"], "Canonical summary.")
        self.assertNotIn("private raw reasoning", str(self.matrix.send_content.call_args_list))

    def test_normal_reply_hides_split_public_header(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "answer", "phase": None})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "PUBLIC_"}, received_ns=10)
        progress.flush_text(now_ns=500_000_010)
        self.matrix.send_content.assert_not_called()
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "REPLY\nDone."}, received_ns=600_000_000)
        progress.flush_text(now_ns=1_100_000_000)
        self.assertEqual(self.content()["body"], "Done.")

    def test_reply_preview_streams_normal_text_and_suppresses_silent_turns(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "answer", "phase": None})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "NO"},
                                received_ns=10)
        progress.flush_text(now_ns=500_000_010)
        self.matrix.send_content.assert_not_called()
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "rmal reply"},
                                received_ns=600_000_000)
        progress.flush_text(now_ns=1_100_000_000)
        preview = self.content()
        self.assertEqual(preview["body"], "NOrmal reply")
        self.assertIs(preview["org.agentteams.answer_preview"], True)
        self.assertIs(preview["org.agentteams.streaming"], True)
        progress.update("item/completed", {"type": "agentMessage", "id": "answer", "text": "NOrmal reply."})
        self.assertEqual(self.content()["m.new_content"]["body"], "NOrmal reply.")
        progress.flush_text(now_ns=8_000_000_000)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        deferred = ToolProgress(self.matrix, self.event, "other", defer=True, stream_answer=True)
        deferred.update("item/started", {"type": "agentMessage", "id": "answer"})
        deferred.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "quiet"})
        deferred.flush_text(now_ns=10**20)
        self.assertEqual(self.matrix.send_content.call_count, 2)

    def test_completed_preview_fills_the_tail_before_the_next_tool(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        progress.preview("我来核对。")
        self.assertNotIn("org.agentteams.answer_segment", self.content())
        item = {"type": "agentMessage", "id": "a"}
        progress.update("item/started", item)
        prefix = "先看一下我的角色技能里"
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": prefix}, received_ns=0)
        progress.flush_text(now_ns=100_000_000)
        self.assertEqual(self.content()["body"], prefix)
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "现在是怎么"}, received_ns=200_000_000)
        sentence = prefix + "现在是怎么写死五节点的。"
        progress.update("item/completed", {**item, "text": sentence}, received_ns=400_000_000)
        progress.update("item/started", {"type": "commandExecution", "id": "cmd", "command": "pwd"})
        progress.flush_text(now_ns=3_000_000_000)
        self.assertEqual(self.matrix.send_content.call_count, 4)
        edit = self.content(2)
        self.assertEqual(edit["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        self.assertEqual(edit["m.new_content"]["body"], sentence)
        self.assertEqual(edit["m.new_content"]["org.agentteams.run"]["blocks"], [{"type": "text", "text": sentence}])
        self.assertTrue(edit["m.new_content"]["org.agentteams.answer_preview"])
        self.assertTrue(edit["m.new_content"]["org.agentteams.answer_segment"])

    def test_preview_completion_uses_buffered_tail_if_text_is_missing(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        item = {"type": "agentMessage", "id": "a"}
        progress.update("item/started", item)
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "第一段"}, received_ns=0)
        progress.flush_text(now_ns=100_000_000)
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "结束。"}, received_ns=200_000_000)
        progress.update("item/completed", item)
        self.assertEqual(self.content()["m.new_content"]["body"], "第一段结束。")

    def test_short_segment_before_first_tick_and_unchanged_completion(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        for index, text in enumerate(["查一下。", "查到结果。", "NO_REPLY"]):
            item = {"type": "agentMessage", "id": str(index)}
            progress.update("item/started", item)
            progress.add_text_delta("item/agentMessage/delta", {"itemId": str(index), "delta": text}, received_ns=0)
            if index == 1:
                progress.flush_text(now_ns=100_000_000)
            progress.update("item/completed", {**item, "text": text})
        self.assertEqual([call.args[1]["body"] for call in self.matrix.send_content.call_args_list],
                         ["查一下。", "查到结果。"])

    def test_native_task_receipt_without_text_deltas_is_not_an_answer_preview(self):
        for event in (self.event, {**self.event, "leader_intake": {"eligible": True}}):
            progress = ToolProgress(self.matrix, event, "chat", stream_answer=True)
            item = {"type": "agentMessage", "id": "receipt", "phase": "final_answer"}
            progress.update("item/started", item)
            progress.update("item/completed", {**item, "text": "[Task system receipt]\ninternal fact"})
        self.matrix.send_content.assert_not_called()

    def test_leader_streams_only_public_body_and_edits_the_same_preview(self):
        event = {**self.event, "leader_intake": {"eligible": True}}
        progress = ToolProgress(self.matrix, event, "team", stream_answer=True)
        def delta(text, ns):
            progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": text},
                                    received_ns=ns)

        progress.update("item/started", {"type": "agentMessage", "id": "answer"})
        delta("PUB", 0)
        progress.flush_text(now_ns=500_000_000)
        delta("LIC_REPLY\n", 600_000_000)
        progress.flush_text(now_ns=1_100_000_000)
        delta("最新的 Issue", 1_200_000_000)
        progress.flush_text(now_ns=1_299_999_999)
        self.matrix.send_content.assert_not_called()
        progress.flush_text(now_ns=1_300_000_000)
        self.assertEqual(self.content()["body"], "最新的 Issue")
        self.assertTrue(self.content()["org.agentteams.answer_preview"])
        delta(" 是 #185", 1_400_000_000)
        progress.flush_text(now_ns=1_799_999_999)
        self.assertEqual(self.matrix.send_content.call_count, 1)
        progress.flush_text(now_ns=1_800_000_000)
        self.assertEqual(self.content()["m.relates_to"], {"rel_type": "m.replace", "event_id": "$tool"})
        self.assertEqual(self.content()["m.new_content"]["body"], "最新的 Issue 是 #185")
        progress.update("item/completed", {"type": "agentMessage", "id": "answer",
                                           "text": "PUBLIC_REPLY\n最新的 Issue 是 #185。"})
        self.assertEqual(self.content()["m.new_content"]["body"], "最新的 Issue 是 #185。")
        self.assertNotIn("PUBLIC_REPLY", str(self.matrix.send_content.call_args_list))

    def test_first_answer_is_visible_promptly_then_fills_in_before_regular_edits(self):
        progress = ToolProgress(self.matrix, self.event, "chat", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "a"})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "正"}, received_ns=0)
        progress.flush_text(now_ns=100_000_000)
        self.assertEqual(self.content()["body"], "正")
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "文"}, received_ns=200_000_000)
        progress.flush_text(now_ns=600_000_000)
        self.assertEqual(self.content()["m.new_content"]["body"], "正文")
        self.assertEqual(self.content()["m.relates_to"]["event_id"], "$tool")
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "。"}, received_ns=700_000_000)
        progress.flush_text(now_ns=2_599_999_999)
        self.assertEqual(self.matrix.send_content.call_count, 2)
        progress.flush_text(now_ns=2_600_000_000)
        self.assertEqual(self.content()["m.new_content"]["body"], "正文。")

    def test_native_final_answer_streams_without_private_marker(self):
        event = {**self.event, "leader_intake": {"eligible": True}}
        progress = ToolProgress(self.matrix, event, "team", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "a", "phase": "final_answer"})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "已开始安排"}, received_ns=0)
        progress.flush_text(now_ns=500_000_000)
        self.assertEqual(self.content()["body"], "已开始安排")
        progress.finish("quiet", answer="已开始安排 #185。")
        self.matrix.send_content.assert_called_once()

    def test_native_final_answer_waits_for_split_delivery_marker(self):
        event = {**self.event, "leader_intake": {"eligible": True}}
        progress = ToolProgress(self.matrix, event, "team", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "a", "phase": "final_answer"})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "PUB"}, received_ns=0)
        progress.flush_text(now_ns=500_000_000)
        self.matrix.send_content.assert_not_called()
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "a", "delta": "LIC_REPLY\n好的"}, received_ns=600_000_000)
        progress.flush_text(now_ns=1_100_000_000)
        self.assertEqual(self.content()["body"], "好的")

    def test_failed_leader_turn_closes_an_existing_preview(self):
        event = {**self.event, "leader_intake": {"eligible": True}}
        progress = ToolProgress(self.matrix, event, "team", stream_answer=True)
        progress.update("item/started", {"type": "agentMessage", "id": "answer"})
        progress.add_text_delta("item/agentMessage/delta", {"itemId": "answer", "delta": "PUBLIC_REPLY\n结果"})
        progress.flush_text(now_ns=10**20)
        progress.finish("failed")
        self.assertEqual(self.content()["org.agentteams.run"]["blocks"][0]["kind"], "failed")

    def test_leader_sends_short_marked_progress_before_the_first_tool(self):
        progress = ToolProgress(self.matrix, {**self.event, "leader_intake": {"eligible": True}},
                                "team", stream_answer=True)
        item = {"type": "agentMessage", "id": "note"}
        progress.update("item/started", item)
        progress.update("item/completed", {**item, "text": "PUBLIC_REPLY\n我先核对需求。"})
        self.assertEqual(self.content()["body"], "我先核对需求。")
        self.assertTrue(self.content()["org.agentteams.answer_preview"])

    def test_leader_shows_only_safe_steps_and_each_task_attempt(self):
        progress = ToolProgress(self.matrix, {**self.event, "leader_intake": {"eligible": True}},
                                "team", stream_answer=True)
        for index, error in enumerate([None, "invalid_task_arguments", "native_task_context_unavailable", None]):
            item = {"type": "mcpToolCall", "id": str(index), "server": "teamharness" if index else "github-dev",
                    "tool": "task" if index else "issue_read", "arguments": {"action": "create", "spec": "secret"}}
            progress.update("item/started", item)
            self.assertEqual(self.content()["org.agentteams.run"]["blocks"][0]["status"], "running")
            result = {"content": [{"type": "text", "text": json.dumps(
                {"ok": not error, "error": error, "message": "secret"})}]}
            progress.update("item/completed", {"type": "mcpToolCall", "id": str(index),
                                               "status": "completed", "result": result})
            block = self.content()["m.new_content"]["org.agentteams.run"]["blocks"][0]
            self.assertEqual(block["tool_call_id"], str(index))
            self.assertEqual(block["status"], "failed" if error else "succeeded")
            if error:
                self.assertIn("参数" if index == 1 else "关联", block["result"]["message"])
            if index:
                self.assertEqual(block["arguments"], {"action": "create"})
        self.assertNotIn("secret", str(self.matrix.send_content.call_args_list))
        progress.finish("quiet", silent=True)
        self.assertEqual(self.content()["org.agentteams.run"]["blocks"][0]["kind"], "quiet")

    def test_leader_keeps_undecided_and_quiet_output_private(self):
        event = {**self.event, "leader_intake": {"eligible": True}}
        progress = ToolProgress(self.matrix, event, "team", stream_answer=True)
        for text in ("我来检查一下", "NO_REPLY", "PUBLIC_REPLY\nNO_REPLY", "查完了。\nNO_REPLY"):
            item = {"type": "agentMessage", "id": "draft"}
            progress.update("item/started", item)
            progress.add_text_delta("item/agentMessage/delta", {"itemId": "draft", "delta": text})
            progress.flush_text(now_ns=10**20)
            progress.update("item/completed", {**item, "text": text})
        progress.update("item/started", {"type": "mcpToolCall", "id": "call", "tool": "list_issues"})
        progress.update("item/completed", {"type": "reasoning", "id": "summary", "summary": ["Check."]})
        progress.finish("quiet", silent=True)
        self.matrix.send_content.assert_not_called()

    def test_task_run_identity_survives_transport_recovery(self):
        event = {'recovery': {'team_id': 'squad', 'task_id': 'execution', 'generation': 2}}
        self.assertEqual(run_id(event), 'task:squad:execution:2')
        self.assertNotEqual(run_id(self.event), run_id({**self.event, 'event_id': '$other'}))

    def test_sdk_duration_is_used_when_available(self):
        item = {'type': 'mcpToolCall', 'id': 'duration', 'server': 'api', 'tool': 'get'}
        with patch('agentteams_codex.tool_progress.time.time', side_effect=[100, 105]):
            self.progress.update('item/started', item)
            self.progress.update('item/completed', {**item, 'status': 'completed', 'durationMs': 2400})
        block = self.content()['m.new_content']['org.agentteams.run']['blocks'][0]
        self.assertEqual(block['finished_at'] - block['started_at'], 2400)

    def test_zero_sdk_duration_uses_receipt_time_without_matrix_delivery_delay(self):
        item = {'type': 'commandExecution', 'id': 'fast', 'command': 'true'}
        with patch('agentteams_codex.tool_progress.time.time', side_effect=[100, 105]):
            self.progress.update('item/started', item, received_ns=1_000_000_000)
            self.progress.update('item/completed', {**item, 'status': 'completed', 'exitCode': 0, 'durationMs': 0},
                                 received_ns=1_008_200_000)
        block = self.content()['m.new_content']['org.agentteams.run']['blocks'][0]
        self.assertIsInstance(block['finished_at'], int)
        self.assertEqual(block['finished_at'] - block['started_at'], 8)
