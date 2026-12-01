import unittest

from tool_activity import result_preview, tool_activity


class ToolActivityTest(unittest.TestCase):
    def test_calls_show_action_and_target_and_omit_private_payloads(self):
        params = {"action": "show", "ticket_id": 123, "email": "private", "body": "private", "access_token": "secret"}
        self.assertEqual(tool_activity("mcp_use", {"handle": "fixture:support", "arguments": params}),
                         "Call fixture:support · show · ticket #123")
        self.assertEqual(tool_activity("fixture__support", params), "Call fixture:support · show · ticket #123")
        self.assertEqual(result_preview("mcp_use", '{"tickets":[{"body":"private"}]}'), "1 ticket returned")
        self.assertEqual(result_preview("bash", "Bash exit 0.\nsecret"), "Bash exit 0.")

    def test_plan_labels_work_with_partial_or_invalid_arguments(self):
        self.assertEqual(tool_activity("set_task_plan", {"steps": [{"outcome": "Identify the cause"}]}),
                         "Set plan · 1 step · first: Identify the cause")
        self.assertEqual(tool_activity("set_task_plan", {"steps": [None]}), "Set plan · 1 step")
        self.assertEqual(tool_activity("mcp_use", {"handle": "fixture:support", "arguments": None}),
                         "Call fixture:support")
        self.assertEqual(tool_activity("record_outcome", {"blocked": True}, current_outcome="Verify"),
                         "Record blocker · Verify")

    def test_query_is_one_bounded_line(self):
        label = tool_activity("search", {"query": "needle\n\x1b" + "query " * 90})
        self.assertNotIn("\n", label)
        self.assertNotIn("\x1b", label)
        self.assertLess(len(label), 140)
