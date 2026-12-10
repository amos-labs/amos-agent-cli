import asyncio
import io
import json
import unittest
from contextlib import redirect_stdout
from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from progress_watch import ProgressWatch, stall_handoff
from terminal_dock import DockedReader


class ProgressTests(unittest.TestCase):
    def test_reworded_controller_searches_do_not_extend_the_investigation(self):
        watch = ProgressWatch()
        line = "app/controllers/amendments.rb:168:    @amendment.redeliver!"
        result = "Bash exit 0.\n" + line
        def search(terms, output):
            return watch.unchanged("bash", {"command": f"grep -rn {terms} app"}, output)
        self.assertFalse(search("deliver", result))
        self.assertTrue(search("redeliver", result + "\nrc=0\n"))
        self.assertFalse(search("amendment", result + "\napp/views/show.erb:72:Approve"))
        self.assertFalse(search("Approve", "Bash exit 0.\nApproved"))

    def test_pause_shows_scoped_lookup_error_before_a_blocker_is_known(self):
        evidence = [
            'mcp_use {"handle":"fixture:user_record","arguments":{"email":"test@example.org"}}:\n'
            + json.dumps({"content": [{"type": "text", "text": '{"error":"user not found"}'}]})
        ]
        calls = ["conversation_lookup · Choose turns between 1 and 1",
                 "mcp_find · no new result", "fixture:support · repeat skipped"]
        report = stall_handoff(49, "Three consecutive tool batches added no new evidence.",
                               evidence, calls, {}, {"next_step": "Read the ticket for the account ID."})
        self.assertIn("fixture:user_record returned user not found", report)
        self.assertIn("Choose turns between 1 and 1", report)
        self.assertIn("No specific blocker was pinned.", report)
        self.assertIn("Read the ticket for the account ID.", report)
        self.assertNotIn("test@example.org", report)

    def test_searches_deduplicate_operations_across_handles_and_queries(self):
        watch = ProgressWatch()
        def discover(server, operations):
            cards = [{"tool": name, "handle": f"{server}:{index}"} for index, name in operations]
            return watch.unchanged("mcp_find", {"server": server}, json.dumps(cards))
        self.assertFalse(discover("amos", [(1, "deploy"), (2, "status")]))
        self.assertTrue(discover("amos", [(12, "status"), (13, "deploy")]))
        self.assertFalse(discover("nuvola", [(1, "status")]))
        self.assertFalse(discover("amos", [(14, "deploy"), (15, "list_users")]))

    def test_cycles_get_warning_then_stop_but_new_checks_clear_warning(self):
        watch = ProgressWatch()
        results = [watch.batch(flag, False) for flag in [True, False] * 3 + [True, True]]
        self.assertEqual(results[-2:], ["warning", "stopped"])
        for _ in range(8):
            self.assertIsNone(watch.batch(False, False))
        for _ in range(3):
            self.assertIsNone(watch.batch(True, False))
        self.assertEqual(watch.batch(True, False), "warning")

    def test_search_warning_survives_interleaved_useful_reads(self):
        watch = ProgressWatch()
        for idx in range(10):
            watch.unchanged("mcp_find", {"server": "amos"}, json.dumps([{"tool": str(idx)}]))
            decision = watch.batch(False, False)
        self.assertEqual(decision, "warning")
        self.assertIsNone(watch.batch(False, False))

    def test_only_inflight_deployments_back_off_and_remain_pollable(self):
        from unittest.mock import patch
        watch = ProgressWatch()
        key = ("amos:deploy_status", "deployment-1")
        pending = json.dumps({"content": [{"type": "text", "text": '{"status":"building"}'}]})
        with patch("progress_watch.monotonic", return_value=12), patch("progress_watch.sleep") as sleep:
            self.assertTrue(watch.observe_poll(key, pending))
            watch.wait_for_poll(key)
            sleep.assert_called_once_with(2)
            self.assertTrue(watch.observe_poll(key, pending))
            watch.wait_for_poll(key)
            sleep.assert_called_with(4)
            self.assertFalse(watch.observe_poll(key, '{"structuredContent":{"status":"succeeded"}}'))
        self.assertNotIn(key, watch.polls)

    def test_named_job_stays_pollable_until_its_handoff(self):
        watch = ProgressWatch()
        key = ("job_status", "job-id")
        self.assertTrue(watch.observe_poll(key, '[{"status":"waiting_dependencies"}]'))
        self.assertTrue(watch.observe_poll(key, '[{"status":"running"}]'))
        self.assertFalse(watch.observe_poll(key, '[{"status":"partial","patch":"changes.patch"}]'))
        self.assertNotIn(key, watch.polls)

    def test_changed_check_result_counts_as_progress(self):
        watch = ProgressWatch()
        def check(output):
            return watch.unchanged("run_check", {"index": 1}, output)
        self.assertFalse(check("failing: subtotal"))
        self.assertTrue(check("failing: subtotal"))
        self.assertFalse(check("failing: discount"))
        self.assertFalse(check("passed"))

    def test_docked_prompt_accepts_input_with_running_loop(self):
        async def read():
            with create_pipe_input() as keyboard, redirect_stdout(io.StringIO()):
                reader = DockedReader(PromptSession(input=keyboard, output=DummyOutput()))
                keyboard.send_text("yes\n")
                self.assertEqual(reader(">", "qwen", "."), "yes")
        asyncio.run(read())


class DiscoveryRoutingTests(unittest.TestCase):
    def test_review_narrows_existing_handle_without_changing_normal_schema_or_role_access(self):
        from unittest.mock import Mock
        from discovery import Discovery
        server = {"review_read_actions": {"support": ["show"]}}
        client = Mock()
        client.tools.return_value = [{"name": "support", "annotations": {"readOnlyHint": True}, "inputSchema": {"properties": {
            "action": {"enum": ["show", "resolve"]}}}}]
        discovery = Discovery({"fixture": server})
        discovery.clients["fixture"] = client
        discovery.find("fixture", "ticket")
        handle = "fixture:support"
        self.assertEqual(json.loads(discovery.schema(handle, read_only=True))["properties"]["action"]["enum"], ["show"])
        for args in ({}, {"action": "resolve"}):
            with self.assertRaises(ValueError):
                discovery.invoke(handle, args, read_only=True)
        client.call.assert_not_called()
        self.assertIn("resolve", discovery.schema(handle))
        discovery.invoke(handle, {"action": "resolve"})
        client.call.assert_called_once_with("support", {"action": "resolve"})
        restricted = Discovery({"fixture": server}, effects=["read"])
        restricted.clients["fixture"] = client
        self.assertFalse(restricted.find("fixture", "ticket", read_only=True).startswith("["))
        self.assertFalse(restricted.review_handles)

    def test_review_filters_manifest_effects_before_limiting_results(self):
        from unittest.mock import Mock
        from discovery import Discovery
        discovery = Discovery({"amos": {"discovery": "amos"}})
        client = Mock()
        discovery.clients["amos"] = client
        effects = ["mixed", "write", "unclassified", "write", "read"]
        client.call.return_value = json.dumps({"structuredContent": {"manifest_id": "m",
            "operations": [{"operation": f"op{i}", "effect": effect} for i, effect in enumerate(effects)]}})
        found = json.loads(discovery.find("amos", "ticket", read_only=True))
        self.assertEqual([card["handle"] for card in found], ["amos:op4"])
        self.assertEqual(discovery.review_handles, {"amos:op4"})

    def test_wrong_handle_and_missing_role_arguments_never_reach_connector(self):
        from unittest.mock import Mock
        from discovery import Discovery
        discovery = Discovery({"amos": {"discovery": "amos"}})
        client = Mock()
        discovery.clients["amos"] = client
        def search(names):
            client.call.return_value = json.dumps({"structuredContent": {"manifest_id": "m",
                "operations": [{"operation": name, "input_schema": {"type": "object",
                                "required": ["user_id", "role"]}} for name in names]}})
            return json.loads(discovery.find("amos", "tenant membership"))
        cards = search(["assign_user_role", "delete_role"])
        reordered = search(["delete_role", "assign_user_role"])
        self.assertEqual(cards[0]["handle"], reordered[1]["handle"])
        client.call.reset_mock()
        for handle in ["amos:1", "amos:assign_user_role", "amos:delete_role"]:
            with self.assertRaises(ValueError):
                discovery.invoke(handle, {"company": "Nuvola"})
        client.call.assert_not_called()

    def test_pin_exact_decoded_mcp_evidence_including_empty_search(self):
        from progress_watch import matches_quote
        envelope = json.dumps({"content": [{"type": "text", "text": '[]'}]})
        self.assertTrue(matches_quote(envelope, '[]'))
        self.assertFalse(matches_quote(envelope, ']'))
        receipt = json.dumps({"content": [{"type": "text", "text": '{"role": "admin"}'}]})
        self.assertTrue(matches_quote(receipt, '"role": "admin"'))
