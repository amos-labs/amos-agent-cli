import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import escalation
import harness
import model_router
from session import Session
import task_notebook
import task_plan
import tool_packs


def _tool_call(name, arguments, identifier="call"):
    return {"tool_calls": [{"id": identifier, "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}]}


class Phase2ErgonomicsTest(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self._env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def test_toolpack_intent_detection_and_schema_filtering(self):
        packs_chat = tool_packs.detect_initial_packs("Say hello and help me plan my day", "orchestrator")
        self.assertEqual(packs_chat, {"core"})

        packs_web = tool_packs.detect_initial_packs("Check https://example.com pricing and fix bug in git", "orchestrator")
        self.assertIn("browser", packs_web)
        self.assertIn("coding", packs_web)

        registered = {
            name: (lambda: None, {"type": "function", "function": {"name": name}})
            for name in ("delegate_agent", "read_file", "bash", "browser_open", "desktop_open", "omarchy_guide", "custom_ext")
        }
        compact = tool_packs.filter_tool_schemas(registered, {"core"}, lazy=True)
        names = {t["function"]["name"] for t in compact}
        self.assertEqual(names, {"delegate_agent", "custom_ext"})

        expanded = tool_packs.filter_tool_schemas(registered, {"core", "coding"}, lazy=True)
        self.assertIn("read_file", {t["function"]["name"] for t in expanded})
        self.assertNotIn("browser_open", {t["function"]["name"] for t in expanded})

    def test_lazy_toolpacks_enable_toolpack_live_expansion(self):
        seen_tool_names = []
        replies = [
            _tool_call("enable_toolpack", {"pack": "coding"}, "c1"),
            {"content": "Coding pack enabled.", "finish_reason": "stop"},
        ]

        def fake_chat(profile, model, messages, tools, display):
            seen_tool_names.append({t["function"]["name"] for t in (tools or [])})
            return replies[len(seen_tool_names) - 1]

        with (
            patch.dict(os.environ, {"AMOS_LAZY_TOOLPACKS": "1"}),
            patch.object(sys, "argv", ["harness.py", "--agent", "orchestrator", "--repo", str(self.root), "--no-keep-awake"]),
            patch.object(sys, "stdin", io.StringIO("Good morning, let's organize my thoughts\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(harness.main(), 0)

        self.assertEqual(len(seen_tool_names), 2)
        self.assertIn("enable_toolpack", seen_tool_names[0])
        self.assertNotIn("read_file", seen_tool_names[0])
        self.assertIn("read_file", seen_tool_names[1])

    def test_fuzzy_quote_snapping_and_advisory_line_clamping(self):
        body = "10: def compute_total(items):\n11:     return sum(i.price   for i in items)\n12: # end\n"
        # Qwen copies line-number prefixes and collapses whitespace:
        snapped = task_plan.snap_quote(body, "return sum(i.price for i in items)")
        self.assertEqual(snapped, "11:     return sum(i.price   for i in items)")

        # Non-existent text is NEVER fabricated:
        self.assertIsNone(task_plan.snap_quote(body, "def nonexistent_function(): pass"))

        # Advisory line clamping clamps overshooting end_line without crashing, while strict mode still rejects.
        row = {"id": 1, "source": "bash ls", "body": "Bash exit 0.\nalpha.py\nbeta.py"}
        with self.assertRaises(ValueError):
            task_notebook.source_lines(row, 1, 5, clamp=False)
        clamped = task_notebook.source_lines(row, 1, 5, clamp=True)
        self.assertEqual(clamped, "Bash exit 0.\nalpha.py\nbeta.py")

    def test_advisory_plan_preserved_and_action_proofs_still_strict(self):
        plan = task_plan.make_plan(
            [{"outcome": "explore", "check": "inspect layout"}],
            "", None, {}, advisory=True,
        )
        self.assertTrue(plan.get("advisory"))
        self.assertIn("(advisory)", task_plan.describe(plan, {}))
        edited = task_plan.make_plan(
            [{"outcome": "extra", "check": "check second file"}],
            "add follow-up", plan, {}, mode="edit",
        )
        self.assertTrue(edited.get("advisory"))

    def test_escalation_target_selection_online_and_offline(self):
        config = {
            "routing": {
                "offline_mode": False,
                "roles": {
                    "planner": [
                        {"provider": "gemini", "model": "gemini-4-neon"},
                        {"provider": "amos-local", "model": "qwen3.8-27b-128k"},
                    ],
                },
            },
            "profiles": {
                "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-4-neon"},
                "amos-local": {
                    "url": "https://amos.example.ts.net/v1",
                    "self_hosted": True,
                    "model": "qwen3.8-27b-128k",
                    "models": [{"id": "qwen3.8-27b-128k", "supports_thinking_toggle": True,
                                "thinking_budgets": {"low": 1024, "medium": 4096, "high": 12288}}],
                },
            },
        }
        session = Session(self.root / "session.json", load=False)

        # Online: escalates from stuck Qwen to frontier Gemini analyst.
        online_target = escalation.select_escalation_target(config, session, "amos-local", "qwen3.8-27b-128k")
        self.assertIsNotNone(online_target)
        self.assertEqual(online_target["provider"], "gemini")
        self.assertEqual(online_target["strategy"], "frontier_analyst")

        # Offline: escalates to fresh-context high-thinking self-hosted Qwen 128K.
        model_router.set_offline_mode(True)
        offline_target = escalation.select_escalation_target(config, session, "amos-local", "qwen3.8-27b-128k")
        self.assertIsNotNone(offline_target)
        self.assertEqual(offline_target["provider"], "amos-local")
        self.assertEqual(offline_target["strategy"], "fresh_qwen_high")
        self.assertEqual(offline_target["profile"]["options"]["reasoning_budget_tokens"], 12288)

        # Private: never escalates off-box.
        self.assertIsNone(escalation.select_escalation_target(config, session, "local", "m", private=True))

    def test_escalation_attaches_oauth_for_mcp_auth_profiles(self):
        config = {
            "mcp": {"amos": {"url": "https://platform.custom.amoslabs.com/mcp"}},
            "routing": {
                "offline_mode": False,
                "roles": {"planner": [{"provider": "amos-qwen", "model": "auto"}]},
            },
            "profiles": {
                "amos-qwen": {
                    "url": "https://platform.custom.amoslabs.com/v1",
                    "model": "auto",
                    "mcp_auth": "amos",
                },
            },
        }
        session = Session(self.root / "session.json", load=False)
        target = escalation.select_escalation_target(config, session, "amos-local", "qwen3.8-27b-128k")
        self.assertIsNotNone(target)
        self.assertEqual(target["provider"], "amos-qwen")
        self.assertEqual(target["profile"]["oauth"][0], "amos")

    def test_stuck_loop_triggers_unblock_diagnosis_in_live_loop(self):
        (self.root / "sample.py").write_text("x = 1\n", encoding="utf-8")
        calls = []
        replies = [
            _tool_call("read_file", {"path": "sample.py", "start_line": 1, "line_count": 5}, "r1"),
            _tool_call("read_file", {"path": "sample.py", "start_line": 1, "line_count": 5}, "r2"),
            _tool_call("read_file", {"path": "sample.py", "start_line": 1, "line_count": 5}, "r3"),
            # Escalation advisor 1-shot reply:
            {"content": "Stop re-reading sample.py; answer with x = 1 directly.", "finish_reason": "stop"},
            # Worker now unblocked:
            {"content": "The value of x is 1.", "finish_reason": "stop"},
        ]

        def fake_chat(profile, model, messages, tools, display):
            calls.append(messages)
            return replies[len(calls) - 1]

        with (
            patch.dict(os.environ, {"AMOS_AUTO_ESCALATE": "1"}),
            patch.object(sys, "argv", ["harness.py", "--agent", "coding", "--repo", str(self.root), "--no-keep-awake"]),
            patch.object(sys, "stdin", io.StringIO("What is x in sample.py?\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(harness.main(), 0)

        self.assertIn("The value of x is 1.", stdout.getvalue())
        self.assertIn("Unblock diagnosis", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
