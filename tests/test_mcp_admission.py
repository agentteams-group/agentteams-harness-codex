"""Drive the actual admission entry point between managed pre/post hooks."""
import io
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from task_recovery import RecoveryConflict
from agentteams_codex import admission, tool_hook


class McpAdmissionTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "scope.json"
        self.enterContext(patch.dict(os.environ, {admission.ENV: str(self.path), "CODEX_HOME": directory,
                                                 admission.COMMAND_ENV: "fixture"}))
        admission.write(self.path, {"context": {"role": "worker"}, "registrations": {}, "observed": {},
                                    "recovery": {"kind": "task", "identity": {"task_id": "one"}}})
        self.calls = []
        self.active = None
        self.enterContext(patch("task_recovery_rpc.execute", side_effect=self.rpc))

    def rpc(self, request):
        action = request["action"]
        self.calls.append(action)
        if action == "tool_policy":
            return {"mode": "delegate" if request["registration"] else "journal"}
        if action == "admit_tools":
            if self.active:
                raise RecoveryConflict("verification required")
            return {}
        if action == "begin_tools":
            self.active = {"state": "started", "id": "op", "evidence": json.dumps(request["calls"])}
            return "op"
        if action == "current":
            return {"task": {"execution": {"checkpoint": {"operation": self.active}}}}
        self.assertEqual(action, "finish_tools")
        self.active = None

    def hook(self, response=None, name="mcp__arbitrary_service__record", call_id="call"):
        event = {"hook_event_name": "PreToolUse" if response is None else "PostToolUse",
                 "tool_name": name, "tool_use_id": call_id, "tool_input": {"x": 1}, "tool_response": response}
        tool_hook.scoped_tool(admission.load(), event, self.path)

    def invoke(self, mode, value=1, call_id="call"):
        request = dict(mode=mode, threadId="thread", turnId="turn", callId=call_id, arguments={"x": value})
        with patch.object(sys, "stdin", io.StringIO(json.dumps(request))), patch.object(sys, "stdout", io.StringIO()) as out:
            admission.main()
            self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_parallel_approved_calls_wait_for_first_post_hook(self):
        self.hook()
        self.hook(call_id="second")
        self.invoke("mcp_dispatch")
        with patch.object(tool_hook.time, "sleep", side_effect=lambda _: self.hook({"content": []})):
            self.invoke("mcp_dispatch", call_id="second")
        self.assertEqual(json.loads(self.active["evidence"])[0]["id"], "second")
        self.hook({"content": []}, call_id="second")
        self.assertEqual(self.calls.count("begin_tools"), 2)
        self.assertEqual(self.calls.count("finish_tools"), 2)

    def test_parallel_wait_cannot_replace_an_unconfirmed_operation(self):
        self.hook()
        self.hook(call_id="second")
        self.invoke("mcp_dispatch")
        elapsed = []
        with patch.object(tool_hook.time, "sleep", side_effect=elapsed.append), \
                patch.object(tool_hook.time, "monotonic", side_effect=lambda: sum(elapsed)):
            with self.assertRaises(RecoveryConflict):
                self.invoke("mcp_dispatch", call_id="second")
        self.assertEqual(sum(elapsed), 20)
        self.assertEqual(self.calls.count("begin_tools"), 1)
        self.assertNotIn("finish_tools", self.calls)

    def test_guardian_can_review_before_dispatch_and_cannot_repeat_it(self):
        self.hook()
        self.invoke("prepare")
        self.invoke("guard")
        self.assertIsNone(self.active)
        self.invoke("mcp_dispatch")
        call, = json.loads(self.active["evidence"])
        self.assertEqual(call["id"], "call")
        self.assertEqual(call["pre_effect_error_codes"], ["MCP_NOT_DISPATCHED"])
        with self.assertRaises(RecoveryConflict):
            self.invoke("mcp_dispatch")
        self.hook({"content": []})
        self.invoke("guard")
        self.assertEqual(self.calls.count("begin_tools"), 1)
        self.assertEqual(self.calls.count("finish_tools"), 1)

    def test_decline_before_dispatch_never_claims_an_effect(self):
        self.hook()
        self.hook({"isError": True, "content": []})
        self.invoke("guard")
        with self.assertRaises(RecoveryConflict):
            self.invoke("mcp_dispatch")
        self.assertNotIn("begin_tools", self.calls)

    def test_unknown_outcome_keeps_the_fence(self):
        self.hook()
        self.invoke("mcp_dispatch")
        self.hook({"isError": True, "_meta": {"agentteams.mcpOutcome": "unconfirmed"}})
        with patch('time.sleep', side_effect=AssertionError('already returned')), self.assertRaises(RecoveryConflict):
            self.invoke("guard")
        self.assertNotIn("finish_tools", self.calls)

    def test_review_is_bound_to_one_call_and_arguments(self):
        self.hook()
        for value, call_id in ((1, "other"), (2, "call")):
            with self.assertRaises(RecoveryConflict):
                self.invoke("mcp_dispatch", value, call_id)
        self.assertIsNone(self.active)

    def test_registered_task_tool_keeps_its_own_authority(self):
        frame = admission.load()
        frame["registrations"]["mcp__teamharness__task"] = admission.REGISTRATION
        admission.write(self.path, frame)
        self.hook(name="mcp__teamharness__task")
        self.invoke("mcp_dispatch")
        self.hook({"content": []}, name="mcp__teamharness__task")
        self.assertNotIn("begin_tools", self.calls)
