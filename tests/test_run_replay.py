"""Offline replay cases using the real agent loop and scripted provider replies."""
import contextlib
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import harness
import services


def tool(name, arguments, identifier="call"):
    return {"tool_calls": [{"id": identifier, "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}]}


class RunReplayTest(unittest.TestCase):
    def test_conversation_uses_worker_facts_and_preserves_a_paused_parent(self):
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Finish the preview")
            session.pending.update(worker_results={"abc123def456": {}}, stop_reason="verification_incomplete")
            original = deepcopy(session.pending)
            session.save()
        facts = [{"id": "abc123def456", "status": "partial", "saved_patch": True,
                  "checks": [{"output_excerpt": "Ruby 3.4.12 differs from requested 3.4.4"}]}]
        schemas = []
        with patch.object(harness.job_handoff, "conversation_context", return_value=facts):
            output, _, calls = self.run_session("Give me the version I can tell Liz.",
                tool("reply_to_user", {"message": "The patch is saved. Bundler stopped before RSpec could run."}),
                extra_args=("--agent", "orchestrator"), schemas=schemas)
        self.assertEqual(set(schemas[0]), {"use_workspace", "reply_to_user", "select_thread"})
        self.assertIn("3.4.12", str(calls[0]))
        self.assertIn("Bundler stopped", output)
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending, original)

    def test_conversation_explains_workspace_handoff_before_investigation(self):
        note = "The patch is saved. I’ll check which jobs are still active."
        schemas = []
        with patch.object(harness.job_handoff, "conversation_context", return_value=[{"status": "partial"}]):
            output, activity, _ = self.run_session("Check every job in this chat for me.",
                tool("use_workspace", {"update": note}), tool("job_status", {}),
                {"content": "There are no active jobs."},
                extra_args=("--agent", "orchestrator", "--verification", "off"), schemas=schemas)
        self.assertLess(activity.index(note), activity.index("• job_status"))
        self.assertNotIn("job_status", schemas[0])
        self.assertIn("job_status", schemas[1])
        self.assertIn("no active jobs", output)

    def test_live_conversation_parks_the_exact_foreground_checkpoint(self):
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Prepare the preview report")
            session.pending.update(evidence=["The report draft is saved"], inflight="publish attempt")
            identifier = session.pending["turn_id"]
            session.save()
        with patch.object(harness.turn_input, "take_updates", return_value=["How many tests ran?"]):
            output, _, prompts = self.run_session("/continue", harness.turn_input.ConversationInput(),
                tool("reply_to_user", {"message": "The report draft is saved. I have no test count."}),
                extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("How many tests ran?", str(prompts[1]))
        self.assertIn("publish attempt", str(prompts[1]))
        self.assertIn("no test count", output)
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending["turn_id"], identifier)
            self.assertEqual(session.pending["task"], "Prepare the preview report")
            self.assertEqual(session.pending["inflight"], "publish attempt")
            self.assertEqual(session.waiting_turns, [])
            self.assertIn("How many tests ran?", session.history[-2]["content"])

    def test_model_revises_a_specific_parked_thread_after_restart(self):
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Write the report")
            selected = session.pending["turn_id"]
            session.pending["evidence"] = ["Primary source read for report"]
            session.start(self.root, "Review the iPhone build", conversation=True)
            other = deepcopy(session.pending)
        _, activity, prompts = self.run_session("Make the report a single paragraph.",
            tool("select_thread", {"turn_id": selected, "action": "revise", "update": "Shortening the report."}),
            {"content": "Here is the one-paragraph report."},
            extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("Shortening the report", activity)
        self.assertIn("Primary source read for report", str(prompts[1]))
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending, other)
            self.assertEqual(session.waiting_turns, [])
            self.assertEqual(session.history[-1]["turn_id"], selected)
            self.assertIn("Make the report a single paragraph.", session.history[-2]["content"])

    def test_resuming_a_pause_carries_go_into_the_saved_task_and_normal_tools(self):
        latest = "ok...go"
        handoff = "Check the saved verification job."
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Just testing this model, all for now.")
            selected = session.pending["turn_id"]
            step = {"outcome": "Verify the patch", "check": "Observe the worker result"}
            session.pending.update(task_plan={"steps": [step]}, step_watch={"step": step, "batches": 9},
                                   evidence=["The worker has a saved patch."])
            session.start(self.root, latest, conversation=True)
            with self.assertRaises(harness.conversation_focus.ResumeThread):
                harness.conversation_focus.activate(session, session.history, session.waiting_turns[0], "resume", handoff)
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending["turn_id"], selected)
            self.assertEqual(session.pending["task"].split("\n\nUser update\n")[-1], latest)
            self.assertEqual(session.pending["evidence"], ["The worker has a saved patch."])
            self.assertEqual(session.pending["step_watch"]["batches"], 0)
        schemas = []
        output, _, prompts = self.run_session("/continue", KeyboardInterrupt(),
            extra_args=("--agent", "orchestrator", "--verification", "off"), schemas=schemas)
        self.assertIn("Continuing with saved tool evidence: " + latest, output)
        self.assertIn("start_job", schemas[0])
        current = next(m["content"] for m in reversed(prompts[0]) if m["content"].startswith("Working directory:"))
        self.assertIn("User update\n" + latest, current)
        self.assertIn(handoff, current)

    def test_verifying_ticket_fix_does_not_silently_resume_local_setup(self):
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Start Nuvola Rails and Postgres locally")
            older = session.pending["turn_id"]
            session.history.extend([
                {"role": "user", "content": "The PID change should be live now."},
                {"role": "assistant", "content": "Shall we verify the production ticket workflow?", "turn_id": "tickets"},
            ])
            session.save()
        output, activity, _ = self.run_session("yes...elts verify it works",
            tool("select_thread", {"turn_id": older, "action": "resume", "update": "Checking Postgres."}),
            tool("select_thread", {"turn_id": older, "action": "resume", "update": "Checking Postgres."}),
            extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("Did you mean to return to the saved task", output)
        self.assertNotIn("Checking Postgres.", activity)

    def test_invalid_thread_cannot_change_a_job_or_workspace(self):
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Keep the original assignment")
            original = deepcopy(session.pending)
        with patch.object(harness.jobs, "steer_job") as steer:
            _, _, prompts = self.run_session("What did I ask you to do?",
                tool("select_thread", {"turn_id": "not-in-this-session", "action": "revise", "update": "Changed."}),
                tool("reply_to_user", {"message": "You asked me to keep the original assignment."}),
                extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("Select a listed checkpoint", str(prompts[-1]))
        steer.assert_not_called()
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending, original)

    def test_steering_lookup_limit_reports_observed_evidence(self):
        update = {"attempts": 4}
        calls = tool("job_status", {"wait_seconds": 30})
        def lookup(name, arguments):
            self.assertEqual(arguments["wait_seconds"], 0)
            return "job is running"
        result = harness.steering_check.advance(calls, update, lookup, {"job_status"})
        self.assertIn("job is running", result)

    def test_reopened_conversation_relays_update_and_restores_original_checkpoint(self):
        identifier = "abcdef123456"
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.repo = str(self.root)
            session.start(self.root, "Finish the worker's verified patch")
            session.pending.update(wait_jobs={identifier: ["verification"]}, evidence=["Keep this receipt"])
            original = deepcopy(session.pending)
            session.start(self.root, "Tell the worker to include the empty case")
        with harness.Session.open("default") as reopened:
            self.assertEqual(reopened.waiting_turns, [original])
            self.assertNotIn("waiting_turns", reopened.snapshot())
        with (patch.object(harness.jobs, "owned_job", return_value=self.root) as owned,
              patch.object(harness.jobs, "steer_job", return_value=1) as steer):
            _, _, calls = self.run_session("/continue\n/quit",
                tool("update_job", {"identifier": identifier, "message": "Include the empty case"}),
                {"content": "I queued the empty-case request."},
                extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn(identifier, str(calls[0]))
        self.assertIn("Queued guidance 1", str(calls[1]))
        owned.assert_called_once_with(identifier, "default")
        steer.assert_called_once_with(self.root, "Include the empty case")
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending, original)
            self.assertEqual(session.waiting_turns, [])
            self.assertIn("empty-case request", session.history[-1]["content"])

    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        (self.root / "src").mkdir()
        (self.root / "src" / "agentLoop.js").write_text(
            "class AgentLoop {\n"
            "  async run() {\n"
            "    if (guardReason) return await this.summarizeGuardedStop(guardReason);\n"
            "  }\n"
            "}\n"
        )
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": temporary, "XDG_CONFIG_HOME": temporary}))
        self.profiles_path = self.root / ".fixture-providers.json"
        self.profiles_path.write_text(json.dumps({
            "agents": {"orchestrator": {"skills": ["quote-pdf"]}},
            "base_model": {"provider": "amos-local"},
            "tool_packs": {"mode": "auto"},
            "profiles": {
                "amos-local": {
                    "url": "https://amos.example.ts.net/v1",
                    "self_hosted": True,
                    "model": "qwen3.8-27b-128k",
                    "models": [
                        {
                            "id": "qwen3.8-27b-128k",
                            "supports_thinking_toggle": True,
                            "max_slots": 1,
                            "thinking_budgets": {"low": 1024, "medium": 4096, "high": 12288},
                            "history_chars": 260000,
                            "long_reply_tokens": 16384,
                            "thinking_timeout_seconds": 300,
                        },
                        {"id": "inkling-2-mini", "vision": True},
                    ],
                    "vision": True,
                    "history_chars": 65000,
                    "options": {"max_tokens": 4096},
                    "key_env": "AMOS_LOCAL_AI_API_KEY",
                },
                "local": {
                    "url": "http://127.0.0.1:8080/v1",
                    "self_hosted": True,
                    "model": "qwen3.8-35b-a3b-distill",
                    "options": {"chat_template_kwargs": {"enable_thinking": False}, "reasoning_budget_tokens": 384},
                    "history_chars": 15000,
                    "local_thinking": True,
                    "default_effort": "medium",
                    "thinking_budgets": {"low": 384, "medium": 4096, "high": 12288},
                },
            },
            "mcp": {},
        }))

    def run_session(self, commands, *replies, repo=None, profiles=None, schemas=None, extra_args=(), timeout_retries=0):
        calls = []
        profile_args = () if "--profiles" in extra_args else ("--profiles", str(self.profiles_path))

        def chat(profile, model, messages, tools, display):
            if profiles is not None:
                profiles.append(profile)
            if schemas is not None:
                schemas.append({t["function"]["name"]: deepcopy(t["function"]["parameters"]) for t in tools or []})
            calls.append(deepcopy(messages))
            reply = replies[len(calls) - 1]
            if isinstance(reply, (Exception, KeyboardInterrupt)):
                raise reply
            return reply

        with (
            patch.object(sys, "argv", ["harness.py", "--agent", "coding", "--repo",
                                      str(repo or self.root), "--no-keep-awake", *profile_args, *extra_args]),
            patch.object(sys, "stdin", io.StringIO(commands + "\n")),
            # Existing one-shot timeout fixtures exercise the saved-checkpoint path.
            patch.object(harness, "MODEL_TIMEOUT_RETRIES", timeout_retries),
            patch.object(harness, "chat", chat),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(harness.main(), 0)
        self.assertEqual(len(calls), len(replies))
        return stdout.getvalue(), stderr.getvalue(), calls

    def test_exploration_groups_show_targets_and_compact_results(self):
        calls = [tool("search", {"query": "guardReason", "path": "src"}, "a"),
                 tool("read_file", {"path": "src/agentLoop.js", "start_line": 1, "line_count": 2}, "b"),
                 tool("bash", {"command": "true"}, "c")]
        _, activity, _ = self.run_session("Inspect the guard.", {"tool_calls": [c["tool_calls"][0] for c in calls]},
                                          {"content": "The guard calls summarizeGuardedStop."})
        self.assertEqual(activity.count("• Explored"), 1)
        self.assertIn("└ Search “guardReason” in src", activity)
        self.assertIn("First match ·", activity)
        self.assertIn("└ Read src/agentLoop.js from line/page 1", activity)
        self.assertIn("• $ true", activity)
        self.assertIn("└ Bash exit 0.", activity)

    def test_browser_screenshot_reaches_model_after_all_tool_replies(self):
        def browser_screen(self):
            return harness.computer_use.ScreenImage("1152x800 browser viewport", b"image-bytes")

        with patch.object(harness.BrowserPage, "browser_screen", browser_screen):
            _, _, calls = self.run_session(
                "Describe the image", tool("browser_screen", {}),
                {"content": "A blue triangle is visible."},
            )
        image = calls[1][-1]
        self.assertEqual(calls[1][-2]["role"], "tool")
        self.assertEqual(image["role"], "user")
        self.assertEqual(image["content"][1]["image_url"]["url"], "data:image/jpeg;base64,aW1hZ2UtYnl0ZXM=")
        for file in self.root.rglob("*.json"):
            self.assertNotIn("aW1hZ2UtYnl0ZXM=", file.read_text())

    def test_repeated_failed_check_prompts_a_trace_only_after_an_edit(self):
        (self.root / "value.py").write_text("amount = 1\n")
        check = tool("run_check", {"index": 1})

        def change(old, new):
            return tool("apply_edit", {"path": "value.py", "old": f"amount = {old}", "new": f"amount = {new}"})

        _, _, calls = self.run_session(
            "Investigate the total.", check, check, change(1, 2), check, change(2, 3), check,
            change(3, 4), check, {"content": "The last check failed."},
            extra_args=("--verification", "off", "--check", 'python3 -B -c "from value import amount; assert amount == 3"'),
        )
        self.assertIn("trace it upstream", calls[0][0]["content"])
        results = [m["content"] for m in calls[-1] if m["role"] == "tool" and m["content"].startswith("Check ")]
        self.assertEqual(["also failed before the edit" in result for result in results],
                         [False, False, True, False, False])

    def test_fast_draft_with_thorough_verification_repairs_and_rechecks(self):
        (self.root / "count.py").write_text("count = 0\n")
        profiles = []
        checks = [(False, "Example exited 1."), (True, "Example exited 0.")]
        with patch.object(harness.coding_verification, "probe", side_effect=checks) as probe:
            output, _, calls = self.run_session(
                "/thinking off\n/verification high\nFix count.",
                tool("apply_edit", {"path": "count.py", "old": "count = 0", "new": "count = 1"}),
                {"content": "The count was updated."},
                {"content": json.dumps({"example": "The count should be two.", "python": "assert False"})},
                tool("apply_edit", {"path": "count.py", "old": "count = 1", "new": "count = 2"}),
                {"content": "The count is now two."}, profiles=profiles,
                extra_args=("--bash", "--check", 'python3 -B -c "from count import count; assert count == 2"'),
            )
        self.assertEqual(probe.call_count, 2)
        self.assertIn("Example exited 0", output)
        self.assertIn("Check 1 exited 0", output)
        self.assertEqual(profiles[0]["options"]["reasoning_budget_tokens"], 0)
        self.assertEqual(profiles[3]["options"]["reasoning_budget_tokens"], 4096)
        self.assertEqual(len(calls[2]), 2)
        self.assertIn("count = 1", calls[2][1]["content"])
        self.assertIn("Example exited 1", calls[3][-1]["content"])
        self.assertIn(f"Checkout {self.root}", calls[3][-1]["content"])

    def test_default_medium_selects_boundary_and_honors_disabled_bash(self):
        with patch.object(harness.coding_verification, "probe") as probe:
            output, _, _ = self.run_session(
                "Fix the fallback.", tool("apply_edit", {"path": "value.py", "old": "", "new": "amount = 1"}),
                {"content": "Updated fallback."}, {"content": '{"example":"Use an absent value","python":"assert False"}'},
                {"content": "The example still needs an execution check."}, extra_args=("--no-bash",),
            )
        probe.assert_not_called()
        self.assertIn("proposed an example", output)

    def test_resume_failed_verification_allows_repair_before_read_only_plan_review(self):
        current = {"outcome": "Check count", "check": "Verify count through the public reader."}
        (self.root / "count.py").write_text("count = 0\n")
        def change(old, new):
            return tool("apply_edit", {"path": "count.py", "old": f"count = {old}", "new": f"count = {new}"})
        self.run_session("/planned Fix the count.", tool("set_task_plan", {"steps": [current]}),
                         change(0, 1), TimeoutError(), extra_args=("--bash",))
        with harness.Session.open("default") as session:
            session.pending.update(step_watch={"step": current, "batches": 10},
                                   failed_verification_probe={"example": "Public count is two.", "script": "assert count == 2"})
            session.save()
        with patch.object(harness.coding_verification, "probe",
                          side_effect=[(False, "Observed one."), (True, "Observed two.")]) as probe:
            _, _, calls = self.run_session("/continue", change(1, 2), TimeoutError(), extra_args=("--bash",))
        self.assertEqual(probe.call_count, 2)
        self.assertIn("Observed one.", str(calls[0]))
        self.assertEqual((self.root / "count.py").read_text(), "count = 2\n")
        with harness.Session.open("default") as session:
            self.assertNotIn("failed_verification_probe", session.pending)

    def test_workspace_diff_uses_the_same_nested_checkout_as_verification(self):
        import subprocess
        site = self.root / "projects" / "site"
        site.mkdir(parents=True)
        git = ["git", "-C", str(site)]
        subprocess.run([*git, "init", "-q"], check=True)
        tracked = site / "source.txt"
        tracked.write_text("original\n")
        subprocess.run([*git, "add", "--", "source.txt"], check=True)
        subprocess.run([*git, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "baseline"], check=True)
        ws = harness.Workspace(self.root, [], None, None)
        self.assertEqual(ws.diff(str(tracked)), "No diff.")
        tracked.write_text("updated\n")
        self.assertIn("+updated", ws.diff(str(tracked)))
        self.assertIn("-original", ws.diff("projects/site/source.txt"))
        (site / "new.txt").write_text("untracked\n")
        self.assertIn("+untracked", ws.diff("projects/site/new.txt"))
        tracked.unlink()
        self.assertIn("-original", ws.diff(str(tracked)))

    def test_nested_checkout_probe_has_project_relative_paths(self):
        project = self.root / "projects" / "site"
        project.mkdir(parents=True)
        (project / ".git").mkdir()
        (self.root / "unrelated.txt").write_text("outside the project")
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")) as probe:
            _, _, prompts = self.run_session(
                "/verification high\nFix the fallback.",
                tool("apply_edit", {"path": "projects/site/source.txt", "old": "", "new": "updated"}),
                {"content": "Updated the source."},
                {"content": json.dumps({"example": "Check the source.", "python": "assert True"})},
                {"content": "Verified the source."}, extra_args=("--bash",),
            )
        self.assertEqual(probe.call_args.args[1], project)
        plan, _ = json.JSONDecoder().raw_decode(prompts[2][1]["content"])
        self.assertEqual(plan["checkout"], str(project))
        self.assertEqual(list(plan["edits"]), ["source.txt"])

    def test_resume_replans_legacy_probe_from_parent_workspace(self):
        project = self.root / "site"
        project.mkdir()
        (project / ".git").write_text("gitdir: /unused-worktree-metadata")
        path = project / "source.txt"
        path.write_text("updated")
        with harness.Session.open("default") as session:
            session.start(self.root, "Verify the site source")
            session.pending.update(verification_edits={str(path): [{"new": "updated"}]},
                                   failed_verification_probe={"example": "Search workspace", "script": "assert False"})
            session.save()
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")) as probe:
            self.run_session("/continue",
                {"content": json.dumps({"example": "Read the site source.", "python": "assert True"})},
                {"content": "The scoped check passed."}, extra_args=("--bash",))
        self.assertEqual(probe.call_args.args[:2], ("assert True", project))
        self.assertEqual(probe.call_count, 1)

    def test_multiple_nested_checkouts_never_probe_their_common_parent(self):
        edits = []
        for project in ("api", "site"):
            path = self.root / project
            path.mkdir()
            (path / ".git").mkdir()
            edits.append(tool("apply_edit", {"path": project + "/file.txt", "old": "", "new": "updated"}, project))
        with patch.object(harness.coding_verification, "probe") as probe:
            self.run_session("/verification high\nUpdate both files.",
                {"tool_calls": [edit["tool_calls"][0] for edit in edits]},
                {"content": "Updated both files."},
                {"content": json.dumps({"example": "Check both edits.", "python": "assert True"})},
                {"content": "The files need separate verification."}, extra_args=("--bash",))
        probe.assert_not_called()

    def test_verifier_repairs_invalid_python_without_sending_it_to_the_coder(self):
        invalid = {"content": json.dumps({"example": "Read the edited source.", "python": "assert ("})}
        valid = {"content": json.dumps({"example": "Read the edited source.", "python": "assert True"})}
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")) as probe:
            output, _, calls = self.run_session(
                "/verification high\nFix the fallback.",
                tool("apply_edit", {"path": "value.py", "old": "", "new": "amount = 1"}),
                {"content": "Updated fallback."}, invalid, valid, {"content": "The check passed."},
                extra_args=("--bash",),
            )
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[0], "assert True")
        self.assertIn("did not compile", calls[3][-1]["content"])
        self.assertIn("Example exited 0", output)

    def test_repeat_invalid_program_pauses_the_checker_and_retries_on_resume(self):
        invalid = {"content": json.dumps({"example": "Read the source.", "python": "assert for"})}
        valid = {"content": json.dumps({"example": "Read the source.", "python": "assert True"})}
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")) as probe:
            self.run_session("/verification high\nFix the fallback.",
                tool("apply_edit", {"path": "value.py", "old": "", "new": "amount = 1"}),
                {"content": "Updated fallback."}, invalid, invalid, {"content": "Verification unavailable."},
                extra_args=("--bash",))
            probe.assert_not_called()
            with harness.Session.open("default") as session:
                self.assertIn("Python line", session.pending["verifier_error"])
                self.assertNotIn("failed_verification_probe", session.pending)
            self.run_session("/continue", valid, {"content": "Verified."}, extra_args=("--bash",))
        self.assertEqual(probe.call_count, 1)
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_resume_replaces_invalid_saved_program_in_the_correct_checkout(self):
        target = self.root / "site"
        target.mkdir()
        (target / ".git").mkdir()
        path = target / "source.txt"
        path.write_text("updated")
        with harness.Session.open("default") as session:
            session.start(self.root, "Verify the site source")
            session.pending.update(verification_edits={str(path): [{"new": "updated"}]},
                                   failed_verification_probe={"example": "Check the source.", "script": "assert (",
                                                              "checkout": str(target)})
            session.save()
        valid = {"content": json.dumps({"example": "Read the source.", "python": "assert True"})}
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")) as probe:
            self.run_session("/continue", valid, {"content": "Verified."}, extra_args=("--bash",))
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(probe.call_args.args[:2], ("assert True", target))
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_verification_sees_bash_edits_in_a_git_checkout(self):
        import subprocess
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        base = ["git", "-C", str(self.root)]
        subprocess.run([*base, "add", "."], check=True)
        subprocess.run([*base, "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                        "commit", "-qm", "fixture"], check=True)
        with patch.object(harness.coding_verification, "probe", return_value=(True, "Example exited 0.")):
            output, _, calls = self.run_session(
                "Fix the fallback.", tool("bash", {"command": "echo value > changed.txt"}),
                {"content": "Added the value."},
                {"content": '{"example":"Read the value","python":"assert True"}'},
                {"content":"The example passed."}, extra_args=("--bash",),
            )
        self.assertIn("changed.txt", calls[2][1]["content"])
        self.assertIn("Example exited 0", output)

    def test_saved_verification_override_follows_session_and_auto_resets_it(self):
        output, _, _ = self.run_session("/thinking off\n/verification high")
        self.assertIn("Coding verification: high (high)", output)
        output, _, _ = self.run_session("/verification\n/verification auto")
        self.assertIn("high (high)", output)
        self.assertIn("auto (off)", output)

    def test_audit_checker_repairs_a_bad_citation_and_replays_metadata(self):
        output, _, calls = self.run_session(
            "Audit AgentLoop.run in src/agentLoop.js\n/replay",
            {"content": "The guard calls synthesis at src/agentLoop.js:999."},
            {"content": "At src/agentLoop.js:3, the guard calls synthesis and returns its result."},
        )
        self.assertIn("line numbers do not exist", calls[-1][-1]["content"])
        self.assertIn("returns its result", output)
        timeline = output.split("Run ", 1)[1]
        self.assertIn("answer_rejected", timeline)
        self.assertIn("source_audit", timeline)
        self.assertNotIn("src/agentLoop.js", timeline)

    def test_malformed_tool_envelope_and_duplicate_reads(self):
        read = {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}
        output, _, calls = self.run_session(
            "Inspect the example.\n/replay",
            {"tool_calls": [{"function": {"name": "read_file"}}]},
            tool("read_file", read),
            tool("read_file", read, "second"),
            {"content": "The guard returns the synthesis result."},
        )
        self.assertNotIn("tool", [entry["role"] for entry in calls[1]])
        self.assertIn("already read", str(calls[-1]))
        self.assertIn("reason=invalid_tool_batch", output)
        self.assertIn("outcome=repeated", output)

    def test_timeout_after_a_tool_retries_only_the_unfinished_request(self):
        read = {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}
        with patch.object(harness, "sleep") as wait:
            output, errors, prompts = self.run_session(
                "Inspect the example.", tool("read_file", read), harness.URLError(TimeoutError()),
                services.HTTPStatusError("fixture", 504), {"content": "The guard returns the synthesis result."},
                timeout_retries=harness.MODEL_TIMEOUT_RETRIES)
        self.assertIn("returns the synthesis result", output)
        self.assertEqual(prompts[1], prompts[2])
        self.assertEqual(prompts[2], prompts[3])
        self.assertIn("summarizeGuardedStop", str(prompts[3]))
        self.assertEqual(errors.count("Read src/agentLoop.js"), 1)
        self.assertIn("(1/5)", errors)
        self.assertIn("(2/5)", errors)
        self.assertNotIn("Work summary", errors)
        self.assertEqual([args.args[0] for args in wait.call_args_list], [1, 2])

    def test_oversized_bash_command_is_rejected_before_checkpointing_execution(self):
        invalid = "touch unexpected-file #" + "x" * harness.BASH_COMMAND_LIMIT
        _, activity, _ = self.run_session(
            "Check the example.", tool("bash", {"command": invalid}), TimeoutError(),
            extra_args=("--bash", "--verification", "off"))
        self.assertIn("Split it into shorter commands", activity)
        self.assertFalse((self.root / "unexpected-file").exists())
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending["inflight"])

    def test_context_rejection_retries_with_recent_tools_without_reexecuting(self):
        first = tool("bash", {"command": "echo first >> calls; echo evidence"})
        second = tool("bash", {"command": "echo second >> calls; echo newer"}, "second")
        _, activity, requests = self.run_session(
            "Inspect the example.", first, second,
            services.HTTPStatusError("fixture", 400, reason="context length exceeded"),
            {"content": "Finished."}, extra_args=("--bash", "--verification", "off"))
        self.assertIn("Retrying with a shorter tool history", activity)
        self.assertEqual((self.root / "calls").read_text(), "first\nsecond\n")
        self.assertLess(len(json.dumps(requests[-1])), len(json.dumps(requests[-2])))
        self.assertIn("newer", str(requests[-1]))
        self.assertIn("note-", str(requests[-1]))

    def test_stop_during_timeout_backoff_keeps_the_tool_receipt(self):
        read = {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}
        with patch.object(harness, "sleep", side_effect=harness.turn_input.TurnStopped):
            self.run_session("Inspect the example.", tool("read_file", read), TimeoutError(),
                             timeout_retries=harness.MODEL_TIMEOUT_RETRIES)
        _, _, prompts = self.run_session("/continue", {"content": "The guard returns the synthesis result."})
        self.assertIn("summarizeGuardedStop", str(prompts[0]))

    def test_gemini_partial_tool_stream_and_gateway_timeout_recover_on_same_turn(self):
        from email.message import Message
        from urllib.error import HTTPError

        class WireResponse(io.BytesIO):
            status = 200

            def __init__(self, body, mime):
                super().__init__(body)
                self.headers = Message()
                self.headers["Content-Type"] = mime

        class TimedOutStream(WireResponse):
            def readline(self, size=-1):
                line = super().readline(size)
                if not line:
                    raise TimeoutError()
                return line

        def complete(reply, reason):
            return WireResponse(json.dumps({"choices": [{"message": reply, "finish_reason": reason}]}).encode(),
                                "application/json")

        read = tool("read_file", {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5})
        partial = tool("apply_edit", {"path": "stale", "old": "", "new": "stale"})
        chunk = json.dumps({"choices": [{"delta": partial}]}).encode()
        responses = [complete(read, "tool_calls"), TimedOutStream(b"data: " + chunk + b"\n", "text/event-stream"),
                     HTTPError("https://fixture.invalid", 504, "timeout", {}, None),
                     complete({"content": "The guard returns the synthesis result."}, "stop")]
        with (patch.dict(os.environ, GEMINI_API_KEY="offline-test"),
              patch.object(services.urllib.request, "build_opener") as transport,
              patch.object(harness, "sleep") as wait,
              patch.object(sys, "argv", ["harness.py", "--agent", "coding", "--provider", "gemini",
                                         "--model", "gemini-4-carbon", "--repo", str(self.root), "--no-keep-awake"]),
              patch.object(sys, "stdin", io.StringIO("Inspect the example.\n")),
              contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr):
            wire = transport.return_value.open
            wire.side_effect = responses
            self.assertEqual(harness.main(), 0)
        self.assertEqual(wire.call_count, 4)
        payloads = [json.loads(call.args[0].data) for call in wire.call_args_list]
        self.assertEqual(payloads[1], payloads[2])
        self.assertEqual(payloads[2], payloads[3])
        self.assertIn("summarizeGuardedStop", str(payloads[3]["messages"]))
        self.assertEqual(wait.call_count, 2)
        self.assertIn("Retrying the current model request", stderr.getvalue())
        self.assertIn("The guard returns the synthesis result.", stdout.getvalue())
        self.assertFalse((self.root / "stale").exists())
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_timeout_keeps_checkpoint_for_restart(self):
        read = {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}
        with patch.object(harness, "sleep") as wait:
            output, errors, prompts = self.run_session(
                "Inspect the example.\n/replay", tool("read_file", read), *[TimeoutError("private-details")] * 6,
                timeout_retries=harness.MODEL_TIMEOUT_RETRIES)
        self.assertEqual(wait.call_count, 5)
        self.assertIn("(5/5)", errors)
        self.assertTrue(all(prompt == prompts[1] for prompt in prompts[2:]))
        self.assertIn("provider_timeout", output)
        self.assertNotIn("private-details", output + errors)
        self.assertEqual(errors.count("Work summary"), 1)
        self.assertIn("/continue to resume", errors)
        output, _, calls = self.run_session(
            "/continue", {"content": "The guard returns the synthesis result."},
        )
        self.assertIn("summarizeGuardedStop", calls[0][-1]["content"])
        self.assertIn("returns the synthesis result", output)

    def test_yes_after_truncation_resumes_and_writes_in_same_turn(self):
        profiles = []
        output, errors, prompts = self.run_session(
            "Write the design in design.md\nyes\n/checkpoint\n/history 1",
            {"content": "", "finish_reason": "length"},
            tool("apply_edit", {"path": "design.md", "old": "", "new": "# Design\n"}),
            {"content": "Created design.md."}, profiles=profiles,
        )
        self.assertTrue(profiles[0]["options"]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(profiles[0]["options"]["max_tokens"], 8192)
        self.assertEqual(profiles[1]["options"]["max_tokens"], 4096)
        self.assertFalse(profiles[1]["options"]["chat_template_kwargs"]["enable_thinking"])
        self.assertIn("one short edit", prompts[1][-1]["content"])
        self.assertIn("output limit. Continue with a fresh budget? [yes / longer (4×) / no]", output)
        self.assertIn("2 attempts", output)
        self.assertEqual((self.root / "design.md").read_text(), "# Design\n")
        self.assertIn("No unfinished task.", output)

    def test_effort_is_saved_independently_of_preview(self):
        profiles = []
        output, _, _ = self.run_session("/thinking high\n/thinking-preview off\nRead the task.",
                                        {"content": "Done."}, profiles=profiles)
        self.assertIn("12,288 reasoning / 16,384 total", output)
        output, _, _ = self.run_session("/thinking\n/thinking-preview\nRead again.\n/thinking off\nRead once more.",
                                        {"content": "Done."}, {"content": "Done."}, profiles=profiles)
        self.assertIn("Thinking preview: off", output)
        self.assertEqual(profiles[0]["options"], profiles[1]["options"])
        self.assertEqual(profiles[1]["options"]["reasoning_budget_tokens"], 12288)
        self.assertEqual(profiles[2]["options"]["reasoning_budget_tokens"], 0)
        self.assertFalse(profiles[2]["options"]["chat_template_kwargs"]["enable_thinking"])
        profile = json.loads((harness.HERE / "providers.json").read_text())["profiles"]["amos-local"]
        self.assertIs(harness.thinking_profile(profile, "inkling-2-mini", "high"), profile)

    def test_no_after_truncation_saves_checkpoint_for_later(self):
        cut = {"content": "The example uses an early return", "finish_reason": "length"}
        output, _, _ = self.run_session(
            "Inspect the example.\nno\n/checkpoint\n/replay",
            tool("read_file", {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}),
            cut,
        )
        self.assertIn("output limit", output)
        self.assertIn("Saved tool results: 1", output)
        self.assertNotIn("synthesis_started", output)
        self.assertIn("Paused. Use /continue", output)
        self.assertNotIn("Evidence collected before the stop", output)
        profiles = []
        _, _, prompts = self.run_session("/continue", {"content": "Findings from the saved code."},
                                         profiles=profiles)
        self.assertFalse(profiles[0]["options"]["chat_template_kwargs"]["enable_thinking"])
        self.assertIn("summarizeGuardedStop", prompts[0][-1]["content"])
        self.assertIn(cut["content"], prompts[0][-1]["content"])

    def test_turn_limit_can_be_renewed_twice_after_reopening(self):
        args = ("--max-turns", "1")
        self.run_session("Write two sections.",
                         tool("apply_edit", {"path": "design.md", "old": "", "new": "One\n"}),
                         extra_args=args)
        output, _, _ = self.run_session(
            "y\nyes\n/checkpoint\n/history 1",
            tool("apply_edit", {"path": "design.md", "old": "One\n", "new": "One\nTwo\n"}),
            {"content": "Both sections are in design.md."}, extra_args=args,
        )
        self.assertEqual(output.count("Continue with a fresh budget?"), 2)
        self.assertIn("3 attempts", output)
        self.assertIn("No unfinished task.", output)
        self.assertEqual((self.root / "design.md").read_text(), "One\nTwo\n")

    def test_work_summary_survives_restart_and_guides_unlimited_continuation(self):
        edits = [tool("apply_edit", {"path": f"section-{n}.md", "old": "", "new": "Draft"}) for n in range(3)]
        report = {"work": "Drafted the three sections.", "finding": "Each section contains a placeholder.",
                  "next": "Replace the placeholder in section-2.md with the conclusion."}
        profiles = []
        _, errors, _ = self.run_session(
            "Draft three sections and add the conclusion.", *edits,
            {"content": "```json\n" + json.dumps(report) + "\n```"}, profiles=profiles,
            extra_args=("--max-turns", "3", "--verification", "off"))
        self.assertIn(report["next"], errors)
        self.assertEqual(profiles[-1]["options"]["max_tokens"], 480)
        output, errors, calls = self.run_session(
            "/checkpoint\n/continue unlimited\n/checkpoint",
            tool("apply_edit", {"path": "section-2.md", "old": "Draft", "new": "Conclusion"}),
            {"content": "The conclusion is in section-2.md."}, extra_args=("--max-turns", "1", "--verification", "off"))
        for detail in ("section-1.md", *report.values()):
            self.assertIn(detail, output)
        self.assertIn(report["next"], str(calls[0]))
        self.assertIn("Unlimited model steps", errors)
        self.assertIn("No unfinished task.", output)

    def test_failed_summary_still_renders_saved_edits_on_reopen(self):
        edits = [tool("apply_edit", {"path": f"part-{n}", "old": "", "new": "draft"}) for n in range(3)]
        self.run_session("Draft four parts.", *edits, TimeoutError("private-details"),
                         extra_args=("--max-turns", "3", "--verification", "off"))
        output, _, _ = self.run_session("/checkpoint")
        for detail in ("limit of 3 model steps", "part-0", "part-2", "Next", "/continue"):
            self.assertIn(detail, output)
        self.assertNotIn("private-details", output)

    def test_unlimited_task_executes_large_batch_and_keeps_next_task_bounded(self):
        batch = {"tool_calls": [tool("apply_edit", {"path": f"part-{n}", "old": "", "new": "draft"},
                                    str(n))["tool_calls"][0] for n in range(49)]}
        output, _, _ = self.run_session(
            "/unlimited Write the parts.\nRead the last part.", batch, {"content": "Wrote all 49 parts."},
            tool("read_file", {"path": "part-48", "start_line": 1, "line_count": 1}),
            extra_args=("--max-turns", "1", "--verification", "off"))
        self.assertEqual(len(list(self.root.glob("part-*"))), 49)
        self.assertEqual(output.count("Continue with a fresh budget?"), 1)
        self.assertIn("limit of 1 model steps", output)

    def test_global_unlimited_runs_past_the_default_step_limit(self):
        reads = []
        for n in range(181):
            name = f"sample-{n}.txt"
            (self.root / name).write_text(f"Observation {n}")
            reads.append(tool("read_file", {"path": name, "start_line": 1, "line_count": 1}))
        output, _, _ = self.run_session("Inspect the samples.", *reads, {"content": "Inspected the samples."},
                                         extra_args=("--no-max-turns", "--verification", "off"))
        self.assertIn("Inspected the samples.", output)
        self.assertNotIn("Continue with a fresh budget?", output)

    def test_tool_budget_offers_continuation_before_running_oversized_batch(self):
        batch = {"tool_calls": [
            tool("apply_edit", {"path": f"skip-{i}", "old": "", "new": "skipped"}, str(i))["tool_calls"][0]
            for i in range(49)
        ]}
        output, _, _ = self.run_session(
            "Inspect the example.\ny\n/checkpoint", batch, {"content": "The inspection is complete."},
            extra_args=("--max-turns", "1"),
        )
        self.assertIn("remaining budget of 48 tool calls. Continue", output)
        self.assertFalse(list(self.root.glob("skip-*")))
        self.assertIn("No unfinished task.", output)

    def test_longer_after_output_cutoff_extends_reply_and_only_this_turn(self):
        profiles = []
        output, errors, _ = self.run_session(
            "Write design.md\nyes, and make it longer\nStart another task.",
            {"content": "Partial", "finish_reason": "length"},
            tool("apply_edit", {"path": "design.md", "old": "", "new": "Working\n"}),
            {"content": "The design was saved."},
            tool("read_file", {"path": "design.md", "start_line": 1, "line_count": 1}),
            extra_args=("--max-turns", "1"), profiles=profiles,
        )
        self.assertEqual([p["options"]["max_tokens"] for p in profiles], [8192, 16384, 16384, 8192])
        self.assertFalse(profiles[1]["options"]["chat_template_kwargs"]["enable_thinking"])
        self.assertIn("4 model steps · 192 tool calls", errors)
        self.assertIn("limit of 1 model steps", output)
        self.assertEqual((self.root / "design.md").read_text(), "Working\n")

    def test_continue_longer_after_pausing_extends_tool_and_step_budgets(self):
        args = ("--max-turns", "1", "--verification", "off")
        batch = {"tool_calls": [
            tool("apply_edit", {"path": f"note-{i}", "old": "", "new": "written"}, str(i))["tool_calls"][0]
            for i in range(49)
        ]}
        self.run_session("Write notes.\nno", batch, extra_args=args)
        self.assertFalse(list(self.root.glob("note-*")))
        output, _, _ = self.run_session("/continue longer", batch, {"content": "The notes were saved."},
                                        extra_args=args)
        self.assertEqual(len(list(self.root.glob("note-*"))), 49)
        self.assertIn("The notes were saved.", output)

    def test_streamed_signed_tool_calls_keep_google_metadata_for_the_next_request(self):
        signature = {"google": {"thought_signature": "synthetic-signature"}}
        calls = [{"id": "first", "type": "function", "extra_content": signature,
                  "function": {"name": "read_file", "arguments": '{"path":"example.py"}'}},
                 {"id": "second", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]
        def transport(url, payload, headers, **options):
            if "events" in options:
                for call in calls:
                    options["events"]({"choices": [{"delta": {"tool_calls": [call]}}]})
                options["events"]({"choices": [{"finish_reason": "stop", "delta": {}}]})
                return None, {}
            self.assertEqual(payload["messages"][0]["tool_calls"], calls)
            return {"choices": [{"message": {"content": "Done"}, "finish_reason": "stop"}]}, {}

        profile = {"url": "https://example.invalid"}
        with patch.object(services, "request", side_effect=transport):
            reply = services.chat(profile, "gemini-fixture", [], [], lambda *args: None)
            messages = [{"role": "assistant", "content": reply["content"], "tool_calls": reply["tool_calls"]}]
            for call in calls:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": "ok"})
            self.assertEqual(services.chat(profile, "gemini-fixture", messages, [])["content"], "Done")

    def test_json_provider_response_drops_truncated_tool_call(self):
        result = {"choices": [{"message": tool("bash", {"command": "true"}), "finish_reason": "length"}]}
        with patch.object(services, "request", return_value=(result, {})):
            for on_delta in (None, lambda *_: None):
                reply = services.chat({"url": "http://example.invalid"}, "fixture", [], [], on_delta)
                self.assertEqual(reply["finish_reason"], "length")
                self.assertNotIn("tool_calls", reply)

    def test_resume_and_synthesis_retain_correction_in_one_turn(self):
        read = {"path": "src/agentLoop.js", "start_line": 1, "line_count": 5}
        self.run_session("Correction: the sample is cobalt.", {"content": "Recorded the correction."})
        self.run_session("Inspect the example.", tool("read_file", read), TimeoutError())
        # Three invalid batches force a final synthesis after resuming.
        bad = {"tool_calls": [{}]}
        output, errors, prompts = self.run_session("/continue\n/history 2", bad, bad, bad,
                                                  {"content": "Partial findings on the sample."})
        for prompt in (prompts[0], prompts[-1]):
            self.assertTrue(any("Correction: the sample is cobalt." in m["content"]
                                for m in prompt if m["role"] == "user"))
        self.assertIn("Turn 2 · 2 attempts · unfinished · /continue", output)
        self.assertEqual(errors.count("Paused · "), 1)
        self.assertNotIn("Partial result saved", errors)
        self.assertNotIn("Work summary", errors)
        output, _, _ = self.run_session("/continue\n/history 2", {"content": "Finished with cobalt."})
        self.assertIn("Turns 2–2 of 2", output)
        self.assertIn("Turn 2 · 3 attempts", output)
        self.assertNotIn("3 attempts · unfinished", output)
        self.assertIn("Partial findings on the sample.", output)

    def test_pause_and_history_show_current_work_instead_of_the_followup_prompt(self):
        step = {"outcome": "admin-views", "check": "Verify the approvals page."}
        with harness.Session.open("default") as session:
            session.start(self.root, "ok....how about now")
            session.pending["task_plan"] = {"steps": [step]}
            session.save()
        output, _, _ = self.run_session("/checkpoint")
        self.assertIn("Open step: admin-views", output)
        self.assertIn("Work summary · admin-views", output)
        self.assertNotIn("Work summary · ok", output)
        card = "\n\nWork summary · ok....how about now\nPaused · Review stopped\nNext · Verify\nInput needed · Continue."
        old_answer = "The controller is committed." + card + "\n\nPlan step still open: admin-views" + card
        self.assertEqual(harness.answer_prose(old_answer), "The controller is committed.")
        self.assertEqual(harness.answer_prose(card.strip()), card.strip())

    def test_full_exchange_keeps_corrections_in_long_messages(self):
        padding = "Fixture check completed. " * 145
        history = [{"role": "user", "content": padding + "Final receipt RCPT-7J3Q. " + padding},
                   {"role": "assistant", "content": padding + "Final build BUILD-4N8V. " + padding}]
        with harness.Session.open("default") as session:
            session.history = history
            session.save()
        _, _, prompts = self.run_session("Which identifiers go in the handoff?", {"content": "Found both."})
        self.assertEqual(prompts[0][1:-1], history)

    def test_oversized_exchange_shares_budget_and_marks_lookup_turn(self):
        for long_role in ("user", "assistant"):
            with self.subTest(long_role=long_role):
                history = [{"role": role, "content": "A" * 10000 if role == long_role else "OK"}
                           for role in ("user", "assistant")]
                context = harness.recent_history(history, 5000, lookup=True)
                by_role = {msg["role"]: msg["content"] for msg in context}
                self.assertEqual(sum(map(len, by_role.values())), 5000)
                self.assertIn("Read turn 1 with conversation_lookup", by_role[long_role])
                self.assertIn("OK", by_role.values())

    def test_lookup_reaches_early_turns_after_restart(self):
        with harness.Session.open("default") as session:
            for number in range(1, 351):
                note = "The alloy is zirconium." if number == 7 else f"Sample number {number}."
                session.history.extend([{"role": "user", "content": note},
                                        {"role": "assistant", "content": "Saved. " * 60}])
            session.save()
        output, _, prompts = self.run_session(
            "/history 6-8\n/history search zirconium\nFind the alloy from our earlier conversation.",
            tool("conversation_lookup", {"view": "search zirconium"}),
            tool("conversation_lookup", {"view": "7"}),
            {"content": "Your earlier correction was zirconium."})
        self.assertIn("Turns 6–8 of 350", output)
        self.assertIn("Turn 7 · The alloy is zirconium.", output)
        self.assertIn("Turn 7", prompts[1][-1]["content"])
        self.assertIn("The alloy is zirconium.", prompts[2][-1]["content"])
        context = prompts[0][1:-1]
        self.assertLessEqual(sum(len(m["content"]) for m in context), 24000)
        self.assertTrue(all(set(m) == {"role", "content"} for m in context))

    def test_mcp_result_complete_inline_and_retrievable_after_resume(self):
        params = self.root / "profiles.json"
        params.write_text(json.dumps({
            "profiles": {"fixture": {"model": "fixture", "history_chars": 30000}},
            "mcp": {"nuvola": {"token_env": "FIXTURE_MCP_TOKEN", "allow": ["ticket"]}},
        }))
        options = ("--profiles", str(params), "--provider", "fixture", "--mcp", "nuvola")
        moderate = "x" * 7200 + "RECEIPT-42"
        large = "行" * 10000 + "FINAL-RECEIPT"
        with patch.object(harness, "load_token", return_value="fixture"), patch.object(harness, "MCP") as mcp:
            client = mcp.return_value
            client.tools.return_value = [{"name": "ticket", "description": "Read fixture data.",
                                          "inputSchema": {"type": "object", "properties": {}}}]
            client.call.side_effect = [moderate, large]
            _, _, prompts = self.run_session("Read the first ticket.", tool("nuvola__ticket", {}),
                                             {"content": "Receipt verified."}, extra_args=options)
            self.assertEqual(prompts[-1][-1]["content"], moderate)
            self.assertIn(harness.RETENTION_RULE, prompts[0][0]["content"])
            _, _, prompts = self.run_session("Read the other ticket.", tool("nuvola__ticket", {}),
                                             TimeoutError(), extra_args=options)
            first_page = prompts[-1][-1]["content"]
            handle = first_page[1:first_page.index(":")]
            self.assertEqual(first_page.split("\n", 1)[1], large[:10000])
            _, _, prompts = self.run_session("/continue", tool("read_tool_result", {"handle": handle, "offset": 10000}),
                                             {"content": "Final receipt verified."}, extra_args=options)
            self.assertIn(handle, prompts[0][-1]["content"])
            self.assertEqual(prompts[-1][-1]["content"].split("\n", 1)[1], large[10000:])
            self.assertEqual(client.call.call_count, 2)
            with harness.Session.open("default") as session:
                self.assertIsNone(session.pending)

    def test_new_chat_can_find_and_open_a_previous_exchange(self):
        self.run_session("Choose a release color.", {"content": "Ship with cobalt blue."})
        _, _, prompts = self.run_session("/new recall\nWhat color did we decide in the other chat?",
            tool("search_conversations", {"query": "release color"}),
            tool("read_conversation_turn", {"conversation": "default", "turn": 1}),
            {"content": "Cobalt blue (default, turn 1)."})
        self.assertIn("default · turn 1", prompts[1][-1]["content"])
        self.assertIn("Ship with cobalt blue.", prompts[2][-1]["content"])
        self.assertNotIn("Ship with cobalt blue.", str(prompts[0]))

    def test_compaction_recalls_unpinned_fact_and_resume_checks_file_version(self):
        profiles = self.root / "profiles.json"
        profiles.write_text(json.dumps({"profiles": {"tiny": {"model": "fixture", "history_chars": 10500}}}))
        options = ("--profiles", str(profiles), "--provider", "tiny")
        receipt = self.root / "lookup.txt"
        receipt.write_text("The licensing receipt is CERULEAN-481.")
        def read(path):
            return tool("read_file", {"path": path, "start_line": 1, "line_count": 1})
        noise = []
        for i in range(14):
            path = self.root / f"catalog-{i}.txt"
            path.write_text(f"Section {i} " + "unrelated details " * 120)
            noise.append(read(path.name))

        _, _, calls = self.run_session("Find the licensing receipt and finish reviewing the catalog.",
                                       read(receipt.name), *noise, TimeoutError(), extra_args=options)
        last = calls[-1]
        self.assertFalse(any(m["role"] == "tool" and "CERULEAN-481" in m["content"] for m in last))
        self.assertIn("CERULEAN-481", next(m["content"] for m in last if m["role"] == "user"))
        with harness.Session.open("default") as session:
            self.assertNotIn("CERULEAN-481", str(session.pending["evidence"]))
            notebook = session.path.parent / "notebooks" / (session.pending["turn_id"] + ".sqlite3")
            self.assertEqual(notebook.stat().st_mode & 0o777, 0o600)

        def read_file(self, path, start_line, line_count):
            raise AssertionError("unnecessary file read")
        with patch.object(harness.Workspace, "read_file", read_file):
            _, _, resumed = self.run_session("/continue", read(receipt.name), TimeoutError(), extra_args=options)
        self.assertIn("CERULEAN-481", resumed[0][-1]["content"])
        self.assertIn("CERULEAN-481", resumed[-1][-1]["content"])

        receipt.write_text("The licensing receipt is COPPER-962.")
        _, _, fresh = self.run_session("/continue", read(receipt.name),
            tool("search_notebook", {"query": "CERULEAN"}), {"content": "The receipt changed."}, extra_args=options)
        self.assertRegex(fresh[1][-1]["content"], r"\A1: The licensing receipt is COPPER-962\.\n\[Source: note-[1-9]\d*\]\Z")
        self.assertIn("CERULEAN-481", fresh[-1][-1]["content"])
        _, _, separate = self.run_session("Look in this new task.", tool("search_notebook", {"query": "CERULEAN"}),
                                          {"content": "No observations."}, extra_args=options)
        self.assertEqual([m["content"] for m in separate[-1] if m["role"] == "tool"], ["No matching observations."])

    def test_one_oversized_batch_keeps_call_pairs_and_retrievable_pages(self):
        profiles = self.root / "profiles.json"
        profiles.write_text(json.dumps({"profiles": {"tiny": {"model": "fixture", "history_chars": 10500}}}))
        options = ("--profiles", str(profiles), "--provider", "tiny")
        batch = []
        for index in range(6):
            name = f"batch-{index}.txt"
            (self.root / name).write_text("catalog item " * 240 + f"shelf marker {index}")
            batch.extend(tool("read_file", {"path": name, "start_line": 1, "line_count": 1},
                              identifier=f"c{index}")["tool_calls"])
        _, _, prompts = self.run_session("Read the catalog and keep the shelf markers.",
                                         {"tool_calls": batch}, tool("read_tool_result", {"handle": "note-1", "offset": 0}),
                                         {"content": "Checked the catalog."}, extra_args=options)
        pages = [msg for msg in prompts[1] if msg["role"] == "tool"]
        self.assertEqual([page["tool_call_id"] for page in pages], [f"c{i}" for i in range(6)])
        self.assertTrue(any("Full result: read_tool_result" in page["content"] for page in pages))
        self.assertIn("shelf marker 0", prompts[-1][-1]["content"])

    def test_live_read_refreshes_while_saved_observation_keeps_its_time(self):
        profiles = self.root / "profiles.json"
        profiles.write_text(json.dumps({
            "profiles": {"fixture": {"model": "fixture"}},
            "mcp": {"nuvola": {"token_env": "FIXTURE_MCP_TOKEN", "allow": ["ticket"], "read_tools": ["ticket"]}},
        }))
        options = ("--profiles", str(profiles), "--provider", "fixture", "--mcp", "nuvola")
        with patch.object(harness, "load_token", return_value="fixture"), patch.object(harness, "MCP") as mcp:
            client = mcp.return_value
            client.tools.return_value = [{"name": "ticket"}]
            client.call.side_effect = ["CASE-21 open", "CASE-21 resolved"]
            _, _, calls = self.run_session("Check the case, then refresh its status.",
                tool("nuvola__ticket", {}), tool("nuvola__ticket", {}),
                tool("read_tool_result", {"handle": "note-1", "offset": 0}), {"content": "Resolved."},
                extra_args=options)
            self.assertEqual(client.call.call_count, 2)
            self.assertEqual(calls[2][-1]["content"], "CASE-21 resolved")
            self.assertIn("observed", calls[3][-1]["content"])
            self.assertTrue(calls[3][-1]["content"].endswith("CASE-21 open"))

    def test_prompt_queue_selection_and_checkpoint_survive_restart(self):
        output, _, _ = self.run_session("/queue A later task\n/queue remove unused imports\n/queue add /reset\n/queue remove 2")
        self.assertIn("Removed queued prompt #2", output)
        output, _, calls = self.run_session("/queue\n/queue run 3", TimeoutError())
        self.assertIn("#1  A later task", output)
        self.assertIn("#3  /reset", output)
        self.assertNotIn("A later task", str(calls))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["task"], "/reset")
            self.assertEqual(session.queued_prompts, {"1": "A later task"})
            self.assertNotIn("queued_prompts", session.snapshot())
            self.assertFalse(session.in_memory().queued_prompts)
        _, errors, _ = self.run_session("/queue next")
        self.assertIn("unfinished task", errors)
        self.run_session("/continue\n/queue next", {"content": "Handled the literal prompt."},
                         {"content": "Handled the older prompt."})
        output, _, _ = self.run_session("/queue\n/queue Another follow-up")
        self.assertIn("Prompt queue is empty", output)
        self.assertIn("Queued prompt #4", output)
        output, _, _ = self.run_session("/new separate\n/queue")
        self.assertIn("Prompt queue is empty", output)

    def test_explicit_planned_run_requires_a_plan_before_work_executes(self):
        with patch.object(harness.Workspace, "apply_edit", autospec=True) as mutate:
            self.run_session("/planned Investigate an account.",
                tool("apply_edit", {"path": "fixture", "old": "a", "new": "b"}),
                {"content": "Complete."})
            mutate.assert_not_called()
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_required")
            self.assertTrue(session.pending["plan_required"])
        steps = [{"outcome": "Identity", "check": "Read the ticket ID."}]
        self.run_session("/continue", tool("set_task_plan", {"steps": steps}), TimeoutError())
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["task_plan"]["steps"], steps)

    def test_short_command_receipt_can_pin_the_whole_observation(self):
        step = {"outcome": "Check public API", "check": "Verify the public API response."}
        _, _, prompts = self.run_session("/planned Verify the API.", tool("set_task_plan", {"steps": [step]}),
            tool("bash", {"command": "echo 'returned 17'"}), tool("record_outcome", {"receipt": "note-1"}),
            {"content": "The API returned 17."})
        self.assertIn('record_outcome {"receipt": "note-1"}', str(prompts[2]))
        self.assertTrue(any("Bash exit 0.\nreturned 17" in m.get("content", "") and "[verified]" in m["content"]
                            for m in prompts[-1]))

    def test_planned_command_receipt_pins_output_lines_and_preserves_failed_exit(self):
        step = {"outcome": "Compare", "check": "Reproduce the incorrect returned value."}
        command = "python3 -c 'print(\"control group\"); print(\"expected 7, returned 5\"); raise SystemExit(3)'"
        pin = {"receipt": "note-1", "start_line": 2, "quote": "user-supplied paraphrase"}
        _, _, prompts = self.run_session("Reproduce the discrepancy.", tool("set_task_plan", {"steps": [step]}),
            tool("bash", {"command": command}), tool("record_outcome", {**pin, "end_line": 3}),
            tool("record_outcome", pin), {"content": "The observed comparison failed with exit 3."})
        self.assertIn("Source: note-1. 2 output lines", str(prompts[2]))
        self.assertIn("Output lines for note-1 run from 1 to 2", str(prompts[3]))
        plan = next(m["content"] for m in prompts[-1] if "[verified] Compare" in m.get("content", ""))
        self.assertIn("Bash exit 3.\nexpected 7, returned 5", plan)

    def test_edit_reopens_only_its_blocker_and_repeated_search_sees_new_code(self):
        steps = [{"outcome": name, "check": f"Find the {name} implementation."} for name in ("first", "second")]
        for name in ("first", "second"):
            (self.root / name).write_text("pending")
        search = tool("search", {"path": "first", "query": "implemented"})
        def block(name, receipt):
            return tool("record_outcome", {"outcome": name, "receipt": receipt,
                                           "quote": "No matches.", "blocked": True})
        _, _, calls = self.run_session("Implement the first method.", tool("set_task_plan", {"steps": steps}),
            search, block("first", "note-1"), tool("search", {"path": "second", "query": "implemented"}),
            block("second", "note-2"), tool("apply_edit", {"path": "first", "old": "pending", "new": "implemented"}),
            tool("record_outcome", {"receipt": "note-1", "quote": "No matches.", "blocked": True}),
            search, tool("record_outcome", {"quote": "./first:1:implemented"}), {"content": "Second still pending."},
            extra_args=("--verification", "off"))
        self.assertIn("[CURRENT] first", str(calls[6]))
        self.assertIn("[blocked] second", str(calls[6]))
        self.assertIn("Recheck the current file", str(calls[6]))
        self.assertTrue(any(m["role"] == "tool" and "cite fresh evidence" in m["content"] for m in calls[7]))
        self.assertIn("./first:1:implemented", calls[8][-1]["content"])
        self.assertIn("[verified] first", str(calls[-1]))

    def test_parent_requires_real_dispatch_and_offers_only_existing_outcomes(self):
        job = dict(id="aaaabbbbcccc", agent="coding", status="queued", repo=str(self.root), base="abc")
        steps = [{"outcome": name, "check": check, "proof": kind} for name, check, kind in (
            ("dispatch", "Start the coding job", "start_job"),
            ("verified", "Pass the assigned checks", "worker_checks"),
            ("publish", "Verify the PR head", "delivery_status"))]
        launch = {"agent": "coding", "task": "Implement the change.", "edit": True, "project": "."}
        schemas = []
        with patch.object(harness, "queue_job", return_value=job) as queue:
            _, _, calls = self.run_session("/planned Implement and publish.", tool("set_task_plan", {"steps": steps}),
                tool("bash", {"command": "echo committed"}),
                tool("record_outcome", {"outcome": "dispatch", "quote": "committed"}),
                tool("start_job", {**launch, "outcomes": ["typo"]}),
                tool("start_job", {**launch, "outcomes": ["verified", "publish"]}),
                schemas=schemas, extra_args=("--agent", "orchestrator", "--verification", "off"))
        queue.assert_called_once()
        self.assertIn("requires start_job", str(calls[3]))
        self.assertIn("Choose outcomes from the current plan", str(calls[4]))
        self.assertEqual(set(schemas[2]["start_job"]["properties"]["outcomes"]["items"]["enum"]),
                         {"dispatch", "verified", "publish"})
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending["outcomes"]["dispatch"]["job_id"], job["id"])
            self.assertEqual(session.pending["wait_jobs"][job["id"]], ["dispatch", "verified", "publish"])

    def test_inline_committed_review_uses_exact_patch_with_older_reviewer_checkpoint(self):
        def git(*args):
            return harness.jobs.git(self.root, *args).strip()
        git("init", "-q")
        git("add", "src")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base")
        base = git("rev-parse", "HEAD")
        (self.root / "value").write_text("first patch\n")
        git("add", "value")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "change")
        with harness.Session.open("default") as session:
            session.mode = "reviewer"
            session.start(self.root, "Previously interrupted independent task")
            previous = deepcopy(session.pending)
            session.mode = "orchestrator"
            session.start(self.root, "Review the inline change")
            session.pending["task_plan"] = {"steps": [
                {"outcome": "review", "proof": "worker_checks", "check": "Independent reviewer confirms requirements."},
                {"outcome": "ci", "proof": "observation", "check": "See CI pass"}]}
            session.save()
        options = ("--agent", "orchestrator", "--verification", "off")
        delegate = tool("delegate_agent", {"agent": "reviewer", "project": ".", "task": "Review the inline commit.",
                                          "review_base": base})
        _, _, calls = self.run_session("/continue", delegate, tool("review_diff", {}),
            {"content": "APPROVE\nChanges meet the requirement."}, TimeoutError(), extra_args=options)
        self.assertIn("+first patch", str(calls[2]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.checkpoints["reviewer"], previous)
            session.mode = "orchestrator"
            receipt = session.pending["outcomes"]["review"]
            self.assertEqual(receipt["proof"], "code_review")
            self.assertEqual(receipt["patch_sha256"], harness.jobs.patch_digest(harness.job_handoff.inline_patch(self.root, base)))
            self.assertIsNone(session.pending["inflight"])
        (self.root / "value").write_text("modified after approval\n")
        self.run_session("/continue", delegate, tool("review_diff", {}),
            {"content": "REQUEST_CHANGES\nThe updated value needs a correction."}, TimeoutError(), extra_args=options)
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertNotIn("review", session.pending["outcomes"])
            self.assertEqual(session.checkpoints["reviewer"], previous)

    def test_detached_edit_assigns_the_following_independent_review_to_the_worker(self):
        job = dict(id="9999bbbbcccc", agent="coding", status="queued", repo=str(self.root), base="abc")
        steps = [{"outcome": "edit", "proof": "observation", "check": "Implement the requested fix"},
                 {"outcome": "review", "proof": "code_review", "check": "Get an independent review"}]
        with patch.object(harness, "queue_job", return_value=job) as launch:
            self.run_session("/planned Implement and review the change.", tool("set_task_plan", {"steps": steps}),
                tool("start_job", {"agent": "coding", "task": "Implement the fix.", "edit": True, "project": "."}),
                extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertEqual(launch.call_args.kwargs["follow_outcomes"], ["edit", "review"])
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending["wait_jobs"][job["id"]], ["edit", "review"])
            self.assertNotIn("review", session.pending["outcomes"])

    def test_rejected_delegation_never_marks_a_launch_in_flight(self):
        with harness.Session.open("default") as session:
            session.mode = "reviewer"
            session.start(self.root, "Existing review")
            session.mode = "orchestrator"
            session.start(self.root, "Get another review")
            session.save()
        _, _, calls = self.run_session("/continue",
            tool("delegate_agent", {"agent": "reviewer", "task": "Review independently."}),
            TimeoutError(), extra_args=("--agent", "orchestrator"))
        self.assertIn("Reviewer has unfinished work", str(calls[1]))
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertIsNone(session.pending["inflight"])
            self.assertNotIn("Unconfirmed", harness.pause_handoff(session.pending))

    def test_inline_reviewer_reads_saved_patch_and_worktree_from_noncheckout_parent(self):
        import subprocess
        identifier = "111122223333"
        directory = harness.jobs.job_directory(identifier)
        tree = directory / "worktree"
        directory.mkdir(parents=True)
        source_repo = self.root / "project"
        source_repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(source_repo), *args], text=True).strip()
        git("init", "-q", "-b", "feature/review")
        (source_repo / "value").write_text("base value\n")
        git("add", "value")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base")
        head = git("rev-parse", "HEAD")
        git("worktree", "add", "--quiet", "--detach", str(tree), head)
        (source_repo / "value").write_text("live branch value\n")
        (tree / "value").write_text("correct worktree value\n")
        diff = "@@ -1 +1 @@\n-old checkout value\n+saved patch value\n"
        (directory / "changes.patch").write_text(diff)
        job = dict(id=identifier, owner="default", status="partial", base="abc", repo=str(source_repo),
                   agent="coding", task="Fix value", patch_sha256=harness.jobs.patch_digest(diff.encode()))
        harness.jobs.save_job(directory, job)
        with self.assertRaisesRegex(ValueError, "this session"):
            harness.jobs.review_target(identifier, "other")
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Review the coding job")
            session.save()
        _, activity, calls = self.run_session("/continue",
            tool("delegate_agent", {"agent": "reviewer", "task": f"Review job {identifier}"}),
            tool("git_context", {"view": "status", "project": source_repo.name}),
            tool("review_diff", {}), tool("read_file", {"path": str(directory / "changes.patch"), "start_line": 2, "line_count": 2}),
            tool("read_file", {"path": str(source_repo / "value"), "start_line": 1, "line_count": 1}),
            tool("read_file", {"path": "value", "start_line": 1, "line_count": 1}),
            tool("review_diff", {"project": "source"}),
            tool("git_context", {"view": "head", "project": "source"}),
            tool("list_files", {"directory": str(source_repo), "glob": ".git/HEAD"}),
            tool("list_files", {"directory": str(source_repo / ".git"), "glob": "*"}),
            tool("read_file", {"path": str(source_repo / ".git/HEAD"), "start_line": 1, "line_count": 1}),
            tool("read_file", {"path": ".git/HEAD", "start_line": 1, "line_count": 1}),
            {"content": "APPROVE\nReviewed the saved patch."}, {"content": "Review completed."},
            extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("reviewer · completed", activity)
        self.assertIn(f"job {identifier} · project", activity)
        results = [m["content"] for m in calls[-2] if m["role"] == "tool"]
        for observation in ("## feature/review", "+saved patch value", "3: +saved patch value",
                            "1: live branch value", "1: correct worktree value", "+live branch value",
                            "# branch.head feature/review", ".git/HEAD", "HEAD",
                            "1: ref: refs/heads/feature/review", "1: " + head):
            self.assertTrue(any(observation in r for r in results), observation)
        self.assertIn("inline_delegation", str(calls[-1]))
        self.assertNotIn("Tool error", str(calls))

    def test_delegate_reviewer_to_named_checkout_inside_parent_workspace(self):
        project = self.root / "local-project"
        project.mkdir()
        harness.jobs.git(project, "init", "-q", "-b", "local-review")
        harness.jobs.git(project, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                         "commit", "--allow-empty", "-qm", "base")
        (project / "file").write_text("staged review content")
        harness.jobs.git(project, "add", "file")
        _, activity, calls = self.run_session("Review the local project.",
            tool("delegate_agent", {"agent": "reviewer", "project": str(project), "task": "Review staged changes."}),
            tool("review_diff", {}), {"content": "Reviewed the staged file."}, {"content": "Review complete."},
            extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertIn("+staged review content", str(calls[2]))
        self.assertIn("reviewer · completed", activity)

    def test_resume_old_reviewer_checkpoint_opens_the_owned_patch_from_its_brief(self):
        identifier = "012345abcdef"
        directory = harness.jobs.job_directory(identifier)
        tree = directory / "worktree"
        tree.mkdir(parents=True)
        diff = "+persisted patch from original job"
        (directory / "changes.patch").write_text(diff)
        harness.jobs.save_job(directory, dict(id=identifier, owner="default", status="partial", base="abc",
                             repo=str(self.root), agent="coding", task="Edit", patch_sha256=harness.jobs.patch_digest(diff.encode())))
        with harness.Session.open("default") as session:
            session.mode = "reviewer"
            session.start(self.root, f"Review the patch from job {identifier}.")
            session.save()
        _, activity, calls = self.run_session("/continue", tool("review_diff", {}),
            {"content": "Reviewed the persisted change."}, extra_args=("--agent", "reviewer"))
        self.assertIn(str(tree), activity)
        self.assertIn(diff, str(calls[1]))
        self.assertNotIn("Tool error", str(calls[1]))

    def test_delegated_check_waits_without_model_calls_and_reopens_from_returned_patch(self):
        identifier = "abcd12345678"
        job = dict(id=identifier, agent="coding", status="running", repo=str(self.root),
                   base="abc", owner="default", task="Implement the method.")
        options = ("--agent", "orchestrator", "--verification", "off")
        steps = [{"outcome": name, "check": "Inspect " + name} for name in ("model", "mailer", "access")]
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Integrate the mailer.")
            session.pending["task_plan"] = {"steps": steps}
            session.pending["outcomes"] = {
                name: {"source": "previous receipt", "quote": "prior state", "blocked": name != "model"}
                for name in ("model", "mailer", "access")}
            session.save()
        with patch.object(harness, "queue_job", return_value=job), patch.object(harness.jobs, "list_jobs", return_value=[job]):
            output, _, _ = self.run_session("/continue", tool("bash", {"command": "echo 'mailer unavailable'"}),
                tool("record_outcome", {"outcome": "mailer", "blocked": True, "receipt": "note-1"}),
                tool("start_job", {"agent": "coding", "project": ".",
                "task": job["task"], "edit": True, "outcomes": ["mailer"]}), extra_args=options)
            self.assertIn("Waiting for coding job " + identifier, output)
            self.assertNotIn("Input needed", output[output.rindex("Waiting for coding job"):])
            with patch.object(harness.job_handoff, "states", return_value={identifier: job}):
                self.run_session("/continue", extra_args=options)
        directory = harness.jobs.job_directory(identifier)
        directory.mkdir(parents=True)
        patch_path = directory / "changes.patch"
        patch_path.write_text("+def approval_request()\n")
        harness.jobs.save_job(directory, job, status="partial", patch=str(patch_path), verification=[])
        _, _, calls = self.run_session("/continue",
            tool("record_outcome", {"outcome": "mailer", "blocked": True, "receipt": "note-1"}),
            tool("prerequisite_patch", {"identifier": identifier}),
            tool("record_outcome", {"outcome": "mailer", "quote": "+def approval_request()"}),
            {"content": "Mailer implemented. Access is still blocked."}, extra_args=options)
        self.assertIn("[CURRENT] mailer", str(calls[0]))
        self.assertIn("predates the worker's returned patch", str(calls[1]))
        self.assertIn("[verified] model", str(calls[0]))
        self.assertIn("[blocked] access", str(calls[0]))
        self.assertIn(str(patch_path), str(calls[0]))
        self.assertIn("[verified] mailer", str(calls[-1]))

    def test_disputed_pr_checks_github_before_resuming_saved_review(self):
        step = {"outcome": "admin-views", "check": "Verify the receipt file."}
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Finish the amendment change.")
            session.pending.update(task_plan={"steps": [step]}, step_watch={"step": step, "batches": 9})
            session.save()
        (self.root / ".git").mkdir()
        (self.root / "receipt").write_text("verified admin view")
        with (patch.object(harness.coding_delivery, "github_origin", return_value="example/academy"),
              patch.object(harness.coding_delivery, "read", return_value=""),
              patch.object(harness.coding_delivery, "github", return_value=[]) as github):
            _, activity, prompts = self.run_session("/steer I do not see a PR",
                tool("branch_pr_status", {"branch": "feature/amendments"}),
                tool("read_file", {"path": "receipt", "start_line": 1, "line_count": 1}),
                tool("record_outcome", {"quote": "verified admin view"}),
                {"content": "Admin view verified. GitHub shows no open PR."},
                extra_args=("--agent", "orchestrator"))
        github.assert_called_once_with(self.root, "repos/example/academy/pulls?state=open&head=example%3Afeature%2Famendments")
        self.assertLess(activity.index("GitHub shows no open PR"), activity.index("Reviewing the open plan step"))
        self.assertIn("I do not see a PR", str(prompts[0]))
        self.assertIn("GitHub shows no open PR", str(prompts[1]))
        self.assertIn("[CURRENT] admin-views", str(prompts[1]))
        self.assertIn("[verified] admin-views", str(prompts[-1]))

    def test_correction_checks_file_state_and_preserves_only_read_permissions(self):
        step = {"outcome": "finish", "check": "Inspect the remaining change."}
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Finish the branch.")
            session.pending.update(task_plan={"steps": [step]}, step_watch={"step": step, "batches": 9})
            session.save()
        (self.root / "version").write_text("v2")
        _, activity, prompts = self.run_session("/steer You said the version is v1. Is that still true?",
            tool("apply_edit", {"path": "version", "old": "v2", "new": "v1"}),
            tool("read_file", {"path": "version", "start_line": 1, "line_count": 1}),
            {"content": "The version file currently contains v2."},
            TimeoutError(), extra_args=("--agent", "orchestrator"))
        self.assertEqual((self.root / "version").read_text(), "v2")
        self.assertIn("Choose an offered read-only source", str(prompts[1]))
        self.assertIn("1: v2", str(prompts[2]))
        self.assertIn("The version file currently contains v2.", activity)
        self.assertIn("[CURRENT] finish", str(prompts[-1]))

    def test_live_steer_replaces_the_inflight_review_tool_selection(self):
        step = {"outcome": "finish", "check": "Inspect the remaining change."}
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Finish the branch.")
            session.pending.update(task_plan={"steps": [step]}, step_watch={"step": step, "batches": 9})
            session.save()
        (self.root / ".git").mkdir()
        with (patch.object(harness.turn_input, "take_updates", return_value=["Where is the PR?"]),
              patch.object(harness.coding_delivery, "branch_pull_requests",
                           return_value="GitHub lookup failed. Open PR status is unverified.") as lookup):
            _, activity, prompts = self.run_session("/continue",
                harness.turn_input.SteeringRequested(),
                tool("branch_pr_status", {"branch": "topic"}),
                TimeoutError(), extra_args=("--agent", "orchestrator"))
        lookup.assert_called_once_with(self.root, "topic")
        self.assertIn("CURRENT check", str(prompts[0]))
        self.assertIn("Where is the PR?", str(prompts[1]))
        self.assertIn("Open PR status is unverified", activity)
        self.assertIn("[CURRENT] finish", str(prompts[-1]))
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertNotIn("steering_check", session.pending)
            self.assertEqual(session.pending["task_plan"]["steps"], [step])

    def test_followed_publication_cannot_finish_from_a_model_claim(self):
        identifier = "abcd12345678"
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            session.start(self.root, "Publish the reviewed patch.")
            session.pending["worker_results"] = {identifier: {
                "id": identifier, "repo": str(self.root), "publication": "pr", "branch": "feature/test",
                "status": "completed", "verification": [], "base": "abc", "verdict": "APPROVE"}}
            session.save()
        output, _, _ = self.run_session("/continue", {"content": "Opened PR #951 and CI passed."},
                                        extra_args=("--agent", "orchestrator", "--verification", "off"))
        self.assertNotIn("#951", output)
        self.assertIn("Open PR · unverified", output)
        with harness.Session.open("default") as session:
            session.mode = "orchestrator"
            self.assertEqual(session.pending["stop_reason"], "publication_unverified")
            self.assertNotIn("#951", session.history[-1]["content"])

    def test_continue_reopens_legacy_file_search_after_external_edit(self):
        path = self.root / "model"
        path.write_text("pending")
        step = {"outcome": "method", "check": "Find the new method."}
        self.run_session("Inspect the method.", tool("set_task_plan", {"steps": [step]}),
            tool("search", {"path": "model", "query": "implemented"}),
            tool("record_outcome", {"quote": "No matches.", "blocked": True}), {"content": "Method missing."})
        with harness.Session.open("default") as session:
            with sqlite3.connect(harness.notebook_path(session)) as db:
                db.execute("UPDATE observations SET version='', observed='2020-01-01T00:00:00+00:00'")
        path.write_text("implemented")
        _, _, calls = self.run_session("/continue",
            tool("read_file", {"path": "model", "start_line": 1, "line_count": 1}),
            tool("record_outcome", {"quote": "1: implemented"}), {"content": "Method verified."})
        self.assertIn("[CURRENT] method", str(calls[0]))
        self.assertIn("Recheck the current file", str(calls[0]))
        self.assertIn("[verified] method", str(calls[-1]))

    def test_missing_file_blocker_expires_when_file_appears(self):
        step = {"outcome": "manifest", "check": "Read the manifest."}
        read = tool("read_file", {"path": "manifest", "start_line": 1, "line_count": 1})
        self.run_session("Read the manifest.", tool("set_task_plan", {"steps": [step]}), read,
            tool("record_outcome", {"receipt": "note-1", "quote": "No such file:", "blocked": True}),
            {"content": "Waiting for the manifest."})
        _, _, calls = self.run_session("/continue", {"content": "Still waiting."})
        self.assertIn("[blocked] manifest", str(calls[0]))
        (self.root / "manifest").write_text("version 2")
        _, _, calls = self.run_session("/continue", read, tool("record_outcome", {"quote": "1: version 2"}),
                                       {"content": "Manifest verified."})
        self.assertIn("[CURRENT] manifest", str(calls[0]))
        self.assertIn("[verified] manifest", str(calls[-1]))

    def test_planned_resume_uses_an_existing_pinned_outcome(self):
        with harness.Session.open("default") as session:
            session.start(self.root, "Read the support record.")
            session.pending["outcomes"] = {"Account": {"source": "ticket", "quote": "Learner ID F-9", "blocked": False}}
            session.save()
        steps = [{"outcome": "Account", "check": "Identify the learner."},
                 {"outcome": "Records", "check": "Fetch training records by learner ID."}]
        _, _, prompts = self.run_session("/planned", tool("set_task_plan", {"steps": steps}), TimeoutError())
        self.assertIn("Learner ID F-9", prompts[0][-1]["content"])
        self.assertIn("[CURRENT] Records", str(prompts[-1]))

    def test_plan_resumes_at_record_lookup_after_identity_and_compaction(self):
        steps = [{"outcome": "Identity", "check": "Read the learner ID from the ticket."},
                 {"outcome": "Record", "check": "Look up certificate and transcript counts by that ID."}]
        def read(name):
            return tool("read_file", {"path": name, "start_line": 1, "line_count": 1})
        def pin(name, quote):
            return tool("record_outcome", {"outcome": name, "quote": quote})
        (self.root / "ticket").write_text("Learner ID F-4037")
        (self.root / "F-4037").write_text("Certificates 3, transcripts 2")
        noise = []
        for i in range(12):
            name = f"other-{i}"
            (self.root / name).write_text("Other evidence " * 160)
            noise.append(read(name))
        # Rotate the ten-entry checkpoint with six batches, below the step-review threshold.
        batches = []
        for i in range(0, len(noise), 2):
            pair = [noise[i]["tool_calls"][0], noise[i + 1]["tool_calls"][0]]
            pair[1]["id"] = "second"
            batches.append({"tool_calls": pair})
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps({"profiles": {"fixture": {"model": "fixture", "history_chars": 9500}}}))
        options = ("--profiles", str(cfg), "--provider", "fixture")
        _, _, prompts = self.run_session("Identify the learner, then verify the record.",
            tool("set_task_plan", {"steps": steps}), read("ticket"), pin("Identity", "Learner ID F-4037"),
            *batches, TimeoutError(), extra_args=options)
        self.assertIn("[CURRENT] Record", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertNotIn("F-4037", str(session.pending["evidence"]))
        output, _, prompts = self.run_session("/checkpoint\n/continue", read("F-4037"),
            pin("Record", "Certificates 3, transcripts 2"), {"content": "Three certificates and two transcripts."},
            extra_args=options)
        self.assertIn("[CURRENT] Record", output)
        self.assertIn("[verified] Identity", prompts[0][-1]["content"])
        self.assertIn("Learner ID F-4037", prompts[0][-1]["content"])
        self.assertIn("[verified] Record", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_stuck_plan_reviews_saved_evidence_before_running_more_workspace_tools(self):
        options = self.root / "providers.json"
        options.write_text(json.dumps({"profiles": {"test": {"model": "fixture"}},
            "mcp": {"fixture": {"token_env": "FAKE", "allow": ["records"]}}}))
        args = ("--profiles", str(options), "--provider", "test", "--mcp", "fixture")
        steps = [{"outcome": "Explain discrepancy", "check": "Identify the cause of the missing entries."}]
        reads = []
        for i in range(7):
            (self.root / f"module{i}").write_text(f"Unrelated controller {i}")
            reads.append(tool("read_file", {"path": f"module{i}", "start_line": 1, "line_count": 1}))
        result = {"padding": "x" * 7200, "entries": list(range(20)), "observation": "Surface A returns zero"}
        with patch.object(harness, "load_token", return_value="fake"), patch.object(harness, "MCP") as client:
            client.return_value.tools.return_value = [{"name": "records"}]
            client.return_value.call.return_value = json.dumps({"content": [{"type": "text", "text": json.dumps(result)}]})
            _, _, calls = self.run_session("Explain why the entries are missing.",
                tool("set_task_plan", {"steps": steps}), tool("fixture__records", {}), *reads,
                tool("apply_edit", {"path": "module0", "old": "Unrelated", "new": "Altered"}),
                tool("record_outcome", {"receipt": "note-1", "field": "entries", "quote": "guess of 500 entries",
                                         "next_check": "Compare the scoped response from surface A with the record."}),
                TimeoutError(), extra_args=args)
            self.assertIn("Plan review.", str(calls[-3]))
            self.assertIn("That batch was not run", str(calls[-2]))
            self.assertEqual((self.root / "module0").read_text(), "Unrelated controller 0")
            with harness.Session.open("default") as session:
                self.assertEqual(session.pending["outcomes"], {})
                self.assertEqual(session.pending["step_findings"]["Explain discrepancy"][0]["quote"],
                                 "entries: 20 returned rows")
            _, _, calls = self.run_session("/continue", tool("record_outcome", {"quote": "Surface A returns zero",
                "blocked": True}), {"content": "The failing surface reported zero. Its cause is unverified."}, extra_args=args)
            self.assertIn("Compare the scoped response", calls[0][-1]["content"])
            with harness.Session.open("default") as session:
                self.assertTrue(session.pending["outcomes"]["Explain discrepancy"]["source"].startswith("note-1 "))
            self.assertEqual(client.return_value.call.call_count, 1)

    def test_exhausted_legacy_plan_runs_mixed_reads_and_resumes_only_the_deferred_update(self):
        with harness.Session.open("default") as session:
            session.start(self.root, "Investigate the display discrepancy.")
            session.pending.update(task_plan={"steps": [{"outcome": "Cause", "check": "Identify root cause."}]},
                                   stop_reason="turn_limit", stop_detail="The previous budget was exhausted.")
            session.save()
        bad = tool("read_file", {"path": "no-file", "start_line": 1, "line_count": 1})
        reason = "Two different pages could have produced the report. " + "Compare scoped traces. " * 17
        narrow = tool("set_task_plan", {"steps": [{"outcome": "Surface", "check": "Identify the showing page."}],
                                        "reason": reason})
        (self.root / "trace").write_text("The alternate view returned zero.")
        read = tool("read_file", {"path": "trace", "start_line": 1, "line_count": 1}, "third")
        mixed = {"tool_calls": [narrow["tool_calls"][0], {**bad["tool_calls"][0], "id": "second"}, read["tool_calls"][0]]}
        _, _, prompts = self.run_session("/continue", mixed, TimeoutError())
        self.assertIn("Plan review.", str(prompts[0]))
        self.assertIn("Retry only the deferred plan update set_task_plan", prompts[1][-1]["content"])
        self.assertIn("No such file", str(prompts[1]))
        self.assertIn("The alternate view returned zero.", str(prompts[1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["task_plan"]["steps"][0]["outcome"], "Cause")
        _, _, prompts = self.run_session("/continue", narrow, TimeoutError())
        self.assertIn("Retry only the deferred plan update set_task_plan", str(prompts[0]))
        self.assertIn("[CURRENT] Surface", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["task_plan"]["reason"], reason.strip())

    def test_cited_partial_handoff_is_saved_on_the_first_review_reply(self):
        current = {"outcome": "Trace", "check": "Explain the affected request."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the empty result.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        (self.root / "trace").write_text("The list filters by region.")
        partial = "The list filters by region (note-1). Which region was active on the affected request?"
        _, _, prompts = self.run_session("/continue",
            tool("read_file", {"path": "trace", "start_line": 1, "line_count": 1}), {"content": partial})
        self.assertNotIn("Repeated reads are covering", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["review_handoff"], {"step": current, "text": partial})
            self.assertEqual(session.pending["outcomes"], {})
            self.assertEqual(session.pending["stop_reason"], "plan_step_open")
        # A fresh read mixed with a premature pin can also end in prose.
        # Continuing that handoff must reopen the read tools.
        pin = tool("record_outcome", {"receipt": "note-1", "start_line": 1}, "pin")
        read = tool("read_file", {"path": "trace", "start_line": 1, "line_count": 1}, "read")
        _, _, prompts = self.run_session("/continue", {"tool_calls": pin["tool_calls"] + read["tool_calls"]},
                                         {"content": partial})
        self.assertIn("Retry only the deferred plan update record_outcome", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["outcomes"], {})
            self.assertNotIn("deferred_updates", session.pending["review_sources"])

    def test_distinct_review_reads_prompt_a_decision_before_another_inspection(self):
        current = {"outcome": "Trace", "check": "Identify the failing scope."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Trace the missing result.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        reads = []
        for n in range(3):
            path = self.root / f"trace{n}"
            path.write_text(f"Comparison on surface {n}.")
            reads.append(tool("read_file", {"path": path.name, "start_line": 1, "line_count": 1}))
        _, _, prompts = self.run_session("/continue", *reads,
            tool("record_outcome", {"receipt": "note-3", "start_line": 1}),
            {"content": "Verified the third surface comparison."})
        self.assertIn("Several batches have gathered source evidence", str(prompts[-2]))
        self.assertIn("[verified] Trace", str(prompts[-1]))

    def test_rejected_decision_with_saved_findings_goes_directly_to_prose(self):
        current = {"outcome": "Trace", "check": "Explain the missing record."}
        (self.root / "selector").write_text("The list uses the active region.")
        read = tool("read_file", {"path": "selector", "start_line": 1, "line_count": 1})
        self.run_session("Trace the missing record.", tool("set_task_plan", {"steps": [current]}), read, TimeoutError())
        with harness.Session.open("default") as session:
            session.pending["step_watch"] = {"step": current, "batches": 8}
            session.save()
        bad = tool("record_outcome", {"receipt": "note-1", "start_line": 9}, "pin")
        (self.root / "request").write_text("The browser request omitted the region.")
        read_request = tool("read_file", {"path": "request", "start_line": 1, "line_count": 1})
        mixed = {"tool_calls": bad["tool_calls"] + read_request["tool_calls"]}
        good = tool("record_outcome", {"receipt": "note-2", "start_line": 1,
                                      "next_check": "Get the region from the request log."}, "finding")
        first = tool("record_outcome", {"receipt": "note-1", "start_line": 1,
                                        "next_check": "Check the active region."}, "selector")
        partial = "The list uses the active region (note-1). Which region was selected for the affected record?"
        _, _, prompts = self.run_session("/continue", mixed, {"tool_calls": first["tool_calls"] + good["tool_calls"] + bad["tool_calls"]},
                                         {"content": "<tool_call>record_outcome</tool_call>"}, {"content": partial})
        self.assertIn("Retry only the deferred plan update", str(prompts[1]))
        self.assertIn("Give a partial report", str(prompts[2]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["outcomes"], {})
            self.assertEqual(len(session.pending["step_findings"]["Trace"]), 2)
            self.assertIn("outside this saved file page", session.pending["stop_detail"])
            self.assertEqual(session.pending["review_handoff"]["text"], partial)
            session.pending["step_watch"] = {"step": current, "batches": 8}
            session.save()
        _, _, prompts = self.run_session("/continue", mixed, bad, {"content": ""}, bad)
        self.assertIn("Write a brief partial answer", str(prompts[-1]))
        with harness.Session.open("default") as session:
            handoff = session.pending["review_handoff"]["text"]
            self.assertIn("note-1 · 1: The list uses the active region.", handoff)
            self.assertIn("note-2 · 1: The browser request omitted the region.", handoff)
            self.assertIn("Get the region from the request log.", handoff)
            self.assertEqual(session.pending["outcomes"], {})

    def test_resume_reopens_a_count_only_diagnosis_then_uses_one_targeted_read(self):
        current = {"outcome": "Diagnose discrepancy", "check": "Identify why the invoice is missing."}
        count = {"outcome": "Inventory", "check": "Count invoices."}
        source = "note-7 accounting__lookup {}"
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the missing invoice.")
            session.pending.update(task_plan={"steps": [count, current]}, outcomes={
                "Inventory": {"source": source, "quote": "invoices: 5 returned rows", "blocked": False},
                "Diagnose discrepancy": {"source": source, "quote": "comments: 2 returned rows", "blocked": False}},
                step_watch={"step": current, "batches": 8})
            session.save()
        (self.root / "trace").write_text("The invoice view excluded this account because its region was blank.")
        read = tool("read_file", {"path": "trace", "start_line": 1, "line_count": 3})
        _, _, prompts = self.run_session("/continue", read, read,
            tool("record_outcome", {"outcome": "diagnose  discrepancy", "receipt": "note-1",
                                    "quote": "excluded this account because its region was blank"}),
            {"content": "The invoice view excluded the account because its region was blank."})
        self.assertIn("[verified] Inventory", str(prompts[0]))
        self.assertIn("[CURRENT] Diagnose discrepancy", str(prompts[0]))
        self.assertIn("comments: 2 returned rows", str(prompts[0]))
        self.assertIn("because its region was blank", str(prompts[1]))
        self.assertIn("because its region was blank", str(prompts[2]))
        self.assertNotIn("Tool error:", str(prompts[2]))
        self.assertIn("[verified] Diagnose discrepancy", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_count_cannot_verify_a_cause_and_duplicate_findings_do_not_renew_budget(self):
        current = {"outcome": "Find cause", "check": "Find the source of the mismatch."}
        (self.root / "another").write_text("Another observation")
        config = self.root / "providers.json"
        config.write_text(json.dumps({"profiles": {"test": {"model": "fixture"}},
            "mcp": {"fixture": {"token_env": "FAKE", "allow": ["lookup"]}}}))
        args = ("--profiles", str(config), "--provider", "test", "--mcp", "fixture")
        next_check = "Compare these fields on the affected record. " * 9
        count = tool("record_outcome", {"receipt": "note-1", "field": "items"})
        partial = tool("record_outcome", {"receipt": "note-1", "field": "total", "next_check": next_check})
        followup = tool("record_outcome", {"receipt": "note-1", "field": "items", "next_check": next_check})
        with patch.object(harness, "load_token", return_value="fake"), patch.object(harness, "MCP") as client:
            client.return_value.tools.return_value = [{"name": "lookup"}]
            client.return_value.call.return_value = json.dumps({"structuredContent": {"items": [1, 2], "total": 2}})
            _, _, prompts = self.run_session("Investigate the mismatch.",
                tool("set_task_plan", {"steps": [current]}), tool("fixture__lookup", {}),
                count, partial, tool("read_file", {"path": "another", "start_line": 1, "line_count": 1}),
                partial, followup, tool("record_outcome", {"receipt": "note-1", "quote": '"total": 2'}),
                TimeoutError(), extra_args=args)
        self.assertIn("count alone", str(prompts[3]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["outcomes"], {})
            findings = session.pending["step_findings"]["Find cause"]
            self.assertEqual([r["quote"] for r in findings], ["total: 2", "items: 2 returned rows"])
            self.assertTrue(all(r["next_check"] == next_check.strip() for r in findings))
            self.assertEqual(session.pending["step_watch"]["batches"], 4)

    def test_resume_a_spent_review_retains_file_source_through_failed_pins_and_reads_case(self):
        current = {"outcome": "Trace", "check": "Explain the missing invoice using the scope and row."}
        (self.root / "selector").write_text("invoice scope\n" + "# setup\n" * 20 + "return row.region == active.region\n")
        (self.root / "case").write_text("fixture case\nactive=ALDER\nrow=BIRCH")
        def read(path):
            return tool("read_file", {"path": path, "start_line": 1, "line_count": 60})
        self.run_session("Trace the fixture.", tool("set_task_plan", {"steps": [current]}),
                         read("selector"), TimeoutError())
        with harness.Session.open("default") as session:
            session.pending.update(step_watch={"step": current, "batches": 13}, review_probe=current,
                                   stop_reason="plan_review_unresolved")
            session.pending["evidence"] = ['read_file {"path":"selector"}:\nThat page was already read. [note-1: observed earlier]']
            session.save()
        bad = tool("record_outcome", {"receipt": "note-1", "quote": "row.department equals active.department"})
        _, _, prompts = self.run_session("/continue", bad, read("selector"), read("case"),
            tool("record_outcome", {"receipt": "note-2", "start_line": 99}), TimeoutError())
        self.assertIn("Reads from this review", str(prompts[0]))
        self.assertIn("22: return row.region == active.region", str(prompts[1]))
        self.assertIn("No matching source observation", str(prompts[1]))
        self.assertIn("outside this saved file page", str(prompts[-1]))
        self.assertIn("3: row=BIRCH", str(prompts[-1]))
        self.assertIn("22: return row.region == active.region", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["outcomes"], {})
            self.assertEqual(session.pending["review_sources"]["receipts"], ["note-1", "note-2"])
        pin = tool("record_outcome", {"receipt": "note-2", "start_line": 2, "end_line": 3, "quote": "unverified interpretation"})
        extra = tool("record_outcome", {"receipt": "note-1", "start_line": 22}, "second")
        batch = {"tool_calls": pin["tool_calls"] + extra["tool_calls"]}
        _, errors, prompts = self.run_session("/continue",
            tool("record_outcome", {"receipt": "note-1", "start_line": 22,
                                    "next_check": "Compare the two values in the case."}),
            batch,
            {"content": "The invoice is hidden because BIRCH differs from ALDER."})
        self.assertNotIn("Tool error:", errors)
        self.assertIn("Reads from this review", str(prompts[0]))
        self.assertIn("22: return row.region == active.region", str(prompts[0]))
        self.assertTrue(any("2: active=ALDER\n3: row=BIRCH" in (msg.get("content") or "") for msg in prompts[-1]))
        self.assertIn("[verified] Trace", str(prompts[-1]))

    def test_review_argument_errors_report_the_review_failure(self):
        current = {"outcome": "Trace", "check": "Identify the first failing lookup."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Trace the missing result.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        invalid = tool("record_outcome", {"outcome": "Wrong check", "quote": "Unrelated text"})
        self.run_session("/continue", *[invalid] * 4)
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_review_unresolved")
            self.assertIn("Omit outcome", session.pending["stop_detail"])

    def test_resumed_investigation_batches_reads_and_accepts_full_saved_ranges(self):
        current = {"outcome": "Diagnose the filter", "check": "Compare the filter code to the recorded case."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain why the fixture is hidden.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 18},
                                   stop_reason="plan_review_unresolved")
            session.save()
        names = ["selector", "account", "row", "view", "comparison"]
        for name in names:
            (self.root / name).write_text("\n".join([name + " detail " + "x" * 95] * 11 + [name + " observed result"]))
        def batch(*paths):
            return {"tool_calls": [tool("read_file", {"path": path, "start_line": 1, "line_count": 16},
                                        path)["tool_calls"][0] for path in paths]}
        bad = tool("record_outcome", {"quote": "This is an unsupported claim."})
        narrative = "This sentence describes a possible explanation rather than the name of a step. " * 3
        partial = tool("record_outcome", {"outcome": narrative, "receipt": "note-1", "start_line": 1, "end_line": 12})
        _, _, prompts = self.run_session("/continue", bad, bad, batch(*names[:2]), bad, bad,
                                         batch(*names[2:4]), partial, batch(names[-1]), TimeoutError())
        self.assertIn("Reads from this review", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["outcomes"], {})
            observation = session.pending["step_findings"][current["outcome"]][0]
            self.assertEqual(len(observation["quote"].splitlines()), 12)
            self.assertGreater(len(observation["quote"]), 1200)
            self.assertNotIn(narrative.strip(), observation["quote"])
            self.assertEqual(session.pending["review_sources"]["receipts"], [f"note-{n}" for n in range(1, 6)])
        _, _, prompts = self.run_session("/continue",
            tool("record_outcome", {"receipt": "note-5", "start_line": "1", "end_line": "12"}),
            {"content": "The saved comparison verified the filter."})
        self.assertIn("[verified] Diagnose the filter", str(prompts[-1]))
        self.assertIn("12: comparison observed result", str(prompts[-1]))

    def test_parallel_review_pins_stay_bound_to_the_reviewed_step(self):
        diagnosis = {"outcome": "Diagnose", "check": "Read the trace."}
        repair = {"outcome": "Repair", "check": "Inspect the applied change."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Diagnose and repair the fixture.")
            session.pending.update(task_plan={"steps": [diagnosis, repair]}, step_watch={"step": diagnosis, "batches": 8})
            session.save()
        (self.root / "trace").write_text("region mismatch")
        read = tool("read_file", {"path": "trace", "start_line": 1, "line_count": 1})
        wrong = tool("record_outcome", {"outcome": "Repair", "receipt": "note-1", "start_line": 1})
        pins = [tool("record_outcome", {"receipt": "note-1", "start_line": 1}, name)["tool_calls"][0]
                for name in ("first", "second")]
        _, _, prompts = self.run_session("/continue", read, wrong, {"tool_calls": pins}, TimeoutError())
        self.assertIn("This review is for Diagnose", str(prompts[2]))
        self.assertIn("[CURRENT] Repair", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(set(session.pending["outcomes"]), {"Diagnose"})

    def test_reworded_searches_returning_same_evidence_do_not_extend_review(self):
        step = {"outcome": "Trace", "check": "Identify the scoped result."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the fixture result.")
            session.pending.update(task_plan={"steps": [step]}, step_watch={"step": step, "batches": 8})
            session.save()
        searches = [tool("search", {"query": f"query {i}", "path": ""}) for i in range(5)]
        def search(self, query, path="", regex=False):
            return "same_file:12: same observation"
        with patch.object(harness.Workspace, "search", search):
            self.run_session("/continue", *searches, {"content": "The same observation was returned. The affected request is still needed."})
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_review_unresolved")

    def test_review_restores_an_evicted_receipt_page_and_keeps_batch_siblings(self):
        current = {"outcome": "Trace", "check": "Locate the recorded mismatch."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the fixture mismatch.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        config = self.root / "providers.json"
        config.write_text(json.dumps({"profiles": {"test": {"model": "fixture"}},
            "mcp": {"fixture": {"token_env": "FAKE", "allow": ["lookup"], "read_tools": ["lookup"]}}}))
        options = ("--profiles", str(config), "--provider", "test", "--mcp", "fixture")
        marker = "TRACE: invoice and view regions differ."
        length = harness.task_plan.REVIEW_PAGE_CHARS
        def page(offset, call_id):
            return tool("read_tool_result", {"handle": "note-1", "offset": offset}, call_id)
        lookup = tool("fixture__lookup", {})
        (self.root / "sibling").write_text("The region comparison was enabled.")
        sibling = tool("read_file", {"path": "sibling", "start_line": 1, "line_count": 1}, "sibling")
        batch = {"tool_calls": page(length, "p1")["tool_calls"] + page(length, "p2")["tool_calls"] + sibling["tool_calls"]}
        with patch.object(harness, "load_token", return_value="fake"), patch.object(harness, "MCP") as client:
            client.return_value.tools.return_value = [{"name": "lookup"}]
            client.return_value.call.return_value = "a" * (length + 400) + marker + "b" * (length * 7)
            _, errors, prompts = self.run_session("/continue", lookup, page(length, "middle"),
                *(page(length*i, "page") for i in range(2, 7)), batch, lookup,
                tool("record_outcome", {"receipt": "note-1", "quote": marker}),
                {"content": "The saved comparison shows the invoice and view regions differ."}, extra_args=options)
            client.return_value.call.assert_called_once()
        self.assertNotIn("Tool error:", errors)
        def source_panel(prompt):
            return next(m["content"] for m in prompt if m["content"].startswith("Reads from this review"))
        self.assertNotIn(marker, source_panel(prompts[-4]))
        restored = source_panel(prompts[-3])
        self.assertIn(marker, restored)
        self.assertIn(f"Continue at offset {length * 2}", restored)
        self.assertIn("The region comparison was enabled.", restored)
        self.assertIn("[verified] Trace", str(prompts[-1]))

    def test_repeated_saved_pages_do_not_renew_the_review_budget(self):
        current = {"outcome": "Trace", "check": "Compare the two sources."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the difference.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        (self.root / "trace").write_text("An earlier observation")
        read = tool("read_file", {"path": "trace", "start_line": 1, "line_count": 1})
        page = tool("read_tool_result", {"handle": "note-1", "offset": 0})
        _, errors, _ = self.run_session("/continue", read, *[page] * 4,
            {"content": "The earlier observation is documented. The affected request is still needed."})
        self.assertNotIn("Tool error:", errors)
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_review_unresolved")

    def test_archive_search_and_reread_cycle_does_not_renew_the_review(self):
        current = {"outcome": "Diagnose", "check": "Identify the failed comparison."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Trace the failed comparison.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        (self.root / "fixture").write_text("invoice view compares regions")
        read = tool("read_file", {"path": "fixture", "start_line": 1, "line_count": 1})
        page = tool("read_tool_result", {"handle": "note-1", "offset": 0})
        _, errors, prompts = self.run_session("/continue", read, tool("search_notebook", {"query": "invoice"}),
            page, tool("search_notebook", {"query": "regions"}), page,
            {"content": "The invoice view compares regions. The affected request is still needed."})
        self.assertNotIn("Tool error:", errors)
        self.assertIn("invoice view compares regions", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_review_unresolved")

    def test_repeat_heavy_review_with_fresh_reads_saves_and_restores_handoff(self):
        current = {"outcome": "Diagnose", "check": "Identify the failed comparison."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Trace the failed comparison.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        def read(i):
            (self.root / f"trace{i}").write_text(f"The observed region was {i}.")
            return tool("read_file", {"path": f"trace{i}", "start_line": 1, "line_count": 1}, "file")
        batches = []
        for i in (1, 1, 2):
            calls = [tool("read_tool_result", {"handle": "note-1", "offset": 0}, str(j))["tool_calls"][0]
                     for j in range(3)]
            batches.append({"tool_calls": calls + read(i)["tool_calls"]})
        partial = "The trace contains region values. " * 120 + "The affected request ID is still needed."
        _, _, prompts = self.run_session("/continue", read(0), *batches, {"content": partial})
        self.assertIn("Repeated reads are covering the same evidence", str(prompts[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["review_handoff"], {"step": current, "text": partial})
            # A checkpoint from the previous release can recover the rest of its own saved reply.
            session.pending["review_handoff"]["text"] = partial[:3000]
            session.save()
        _, _, resumed = self.run_session("/continue", TimeoutError())
        self.assertIn(partial, str(resumed[0]))

    def test_review_discovers_and_checks_individual_read_actions(self):
        current = {"outcome": "Trace", "check": "Find why the view failed."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Explain the fixture failure.")
            session.pending.update(task_plan={"steps": [current]}, step_watch={"step": current, "batches": 8})
            session.save()
        config = self.root / "providers.json"
        config.write_text(json.dumps({"profiles": {"test": {"model": "fixture"}},
            "mcp": {"fixture": {"token_env": "FAKE", "allow": [], "review_read_actions": {"support": ["list", "show"]}}}}))
        args = ("--profiles", str(config), "--provider", "test", "--mcp", "fixture")
        action = lambda verb: tool("mcp_use", {"handle": "fixture:support", "arguments": {"action": verb}})
        with patch.object(harness.Discovery, "client") as client:
            client.return_value.tools.return_value = [
                {"name": "update", "description": "support"},
                {"name": "support", "annotations": {"readOnlyHint": True}, "description": "show or resolve",
                 "inputSchema": {"type": "object", "properties": {"action": {"enum": ["list", "show", "resolve"]}}}}]
            client.return_value.call.return_value = '{"reason":"Region was blank"}'
            _, activity, prompts = self.run_session("/continue", tool("mcp_find", {"server": "fixture", "query": "support"}),
                tool("mcp_schema", {"handle": "fixture:support"}), action("resolve"), action("show"),
                tool("record_outcome", {"quote": "Region was blank"}),
                {"content": "The saved support trace shows the region was blank."}, extra_args=args)
            self.assertIn("Find tools on fixture for “support”", activity)
            self.assertIn("Inspect arguments for fixture:support", activity)
            self.assertIn("Call fixture:support · show", activity)
            self.assertIn("Record finding · Trace", activity)
            client.return_value.call.assert_called_once_with("support", {"action": "show"})
            self.assertNotIn("fixture:update", str(prompts[1]))
            self.assertNotIn("resolve", str(prompts[2]))
            self.assertIn("permits these actions", str(prompts[3]))
            self.assertIn("[verified] Trace", str(prompts[-1]))

    def test_discovered_review_probe_only_executes_a_read_handle(self):
        current = {"outcome": "Trace", "check": "Find why the view failed."}
        config = self.root / "providers.json"
        config.write_text(json.dumps({"profiles": {"test": {"model": "fixture"}},
            "mcp": {"fixture": {"token_env": "FAKE", "allow": [], "read_tools": ["trace"]}}}))
        args = ("--profiles", str(config), "--provider", "test", "--mcp", "fixture")
        reads = []
        for i in range(7):
            (self.root / f"page{i}").write_text(f"Page {i}")
            reads.append(tool("read_file", {"path": f"page{i}", "start_line": 1, "line_count": 1}))
        with patch.object(harness.Discovery, "client") as client:
            client.return_value.tools.return_value = [{"name": "trace"}, {"name": "update"}]
            client.return_value.call.return_value = '{"reason":"Region was blank"}'
            _, _, prompts = self.run_session("Trace the view failure.",
                tool("set_task_plan", {"steps": [current]}),
                tool("mcp_find", {"server": "fixture", "query": "Trace the view failure"}), *reads,
                tool("mcp_use", {"handle": "fixture:update", "arguments": {}}),
                tool("mcp_use", {"handle": "fixture:trace", "arguments": {}}),
                tool("record_outcome", {"quote": "Region was blank"}),
                {"content": "The trace shows the region was blank."}, extra_args=args)
            client.return_value.call.assert_called_once_with("trace", {})
            self.assertIn("Choose a read-only connector handle", str(prompts[-3]))
            self.assertIn("[verified] Trace", str(prompts[-1]))

    def test_missing_project_relative_read_explains_the_workspace(self):
        _, _, prompts = self.run_session("Read the project file.",
            tool("read_file", {"path": "models/invoice.rb", "start_line": 1, "line_count": 1}),
            TimeoutError())
        self.assertIn(f"Relative reads start in {self.root}", str(prompts[-1]))
        self.assertIn("checkout-qualified path", str(prompts[-1]))

    def test_review_cannot_renew_workspace_access_by_repeatedly_renaming_the_check(self):
        current = {"outcome": "Filter", "check": "Measure the active filter."}
        with harness.Session.open("default") as session:
            session.start(self.root, "Trace the filtered response.")
            session.pending.update(task_plan={"steps": [current]}, revision_needs_evidence=True,
                                   step_watch={"step": current, "batches": 8})
            session.save()
        rename = tool("set_task_plan", {"steps": [{"outcome": "Filter2", "check": "Read more controllers."}],
                                         "reason": "Look again."})
        edit = tool("apply_edit", {"path": "example", "old": "a", "new": "b"})
        self.run_session("/continue", rename, edit, rename, edit)
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_review_unresolved")
            self.assertEqual(session.pending["task_plan"]["steps"], [current])
        self.assertFalse((self.root / "example").exists())

    def test_insert_route_fix_and_resume_last_blocked_ci_step(self):
        previous = [{"outcome": name, "check": "Verify " + name, "proof": "observation"}
                    for name in ("state", "fixtures", "backfill", "preview", "demo", "push", "ci")]
        pins = {s["outcome"]: {"source": "saved source", "quote": "observed " + s["outcome"], "blocked": False}
                for s in previous[:-1]}
        with harness.Session.open("default") as session:
            session.start(self.root, "Fix the routes and verify CI")
            session.pending.update(task_plan={"steps": previous}, outcomes=deepcopy(pins))
            session.save()
        fix = {"outcome": "route-rename", "check": "Confirm public route rename", "proof": "bash"}
        next_check = "Inspect the RSpec result for the pushed commit."
        schemas = []
        _, _, calls = self.run_session("/continue",
            tool("set_task_plan", {"steps": [dict(previous[0], check="Updated HEAD"), *previous[1:]],
                                   "reason": "Route failure"}),
            tool("set_task_plan", {"steps": [fix], "mode": "edit", "before": "ci", "reason": "CI found a duplicate route"}),
            tool("bash", {"command": "echo public-route-renamed"}),
            tool("record_outcome", {"outcome": "route-rename", "quote": "public-route-renamed"}),
            tool("bash", {"command": "echo rspec-in-progress"}),
            tool("record_outcome", {"blocked": True, "quote": "rspec-in-progress", "next_check": next_check}),
            {"content": "CI is in progress."}, schemas=schemas)
        self.assertIn("Step 'state' already has a receipt", str(calls[1]))
        self.assertEqual(schemas[1]["set_task_plan"]["properties"]["before"]["enum"], ["ci"])
        with harness.Session.open("default") as session:
            pending = session.pending
            self.assertEqual(pending["task_plan"]["steps"], [*previous[:-1], fix, previous[-1]])
            self.assertEqual(pending["task_plan"]["retired"], [])
            self.assertEqual({k: pending["outcomes"][k] for k in pins}, pins)
            self.assertTrue(pending["outcomes"]["ci"]["blocked"])
            self.assertEqual(pending["outcomes"]["ci"]["next_check"], next_check)
            self.assertNotIn("step_findings", pending)
            self.assertIn("Next · " + next_check, harness.pause_handoff(pending))
            self.assertNotIn("Input needed", harness.pause_handoff(pending))
        schemas.clear()
        _, _, calls = self.run_session("/continue", tool("bash", {"command": "echo rspec-passed"}),
            tool("record_outcome", {"quote": "rspec-passed"}), {"content": "CI passed."}, schemas=schemas)
        self.assertIn(next_check, str(calls[0]))
        self.assertEqual(schemas[0]["record_outcome"]["properties"]["outcome"]["enum"], ["ci"])
        self.assertIn("[verified] ci", str(calls[-1]))
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_open_plan_edits_are_atomic_and_keep_other_steps(self):
        steps = [{"outcome": name, "check": name} for name in ("done", "old", "ci", "report")]
        plan = {"steps": steps}
        pins = {"done": {"blocked": False}}
        revised = {"outcome": "ci", "check": "CI on the new SHA"}
        make = harness.task_plan.make_plan
        update = make([revised], "Change the open checks", plan, pins, mode="edit", remove=["old"])
        self.assertEqual(update["steps"], [steps[0], revised, steps[-1]])
        self.assertEqual(make([], "Remove obsolete step", update, pins, remove=["report"])["steps"], [steps[0], revised])
        for arguments, name in [({"remove": ["done"]}, "done"), ({"before": "missing"}, "missing"),
                                ({"before": "ci"}, "ci"), ({"remove": ["ci"]}, "ci")]:
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, name):
                make([revised], "Change the open checks", plan, pins, mode="edit", **arguments)
            self.assertEqual(plan["steps"], steps)
        extra = [{"outcome": str(n), "check": "check"} for n in range(9)]
        with self.assertRaisesRegex(ValueError, "13 steps"):
            make(extra, "add steps", plan, pins, mode="edit")
        self.assertNotIn("reason", plan)

    def test_unsettled_plan_survives_an_early_final_and_can_be_revised(self):
        steps = [{"outcome": "Record", "check": "Query the scoped record."}]
        _, _, prompts = self.run_session("Investigate the training record.",
            tool("set_task_plan", {"steps": steps}), {"content": "Finished."}, {"content": "Access is needed."})
        self.assertIn("planned check remains open", prompts[-1][-1]["content"])
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "plan_step_open")
        (self.root / "receipt").write_text("Connector cannot access this tenant")
        output, _, calls = self.run_session("/steer Investigate tenant access first.",
            tool("set_task_plan", {"steps": [{"outcome": "Access", "check": "Read tenant status."}]}),
            tool("set_task_plan", {"steps": [{"outcome": "Access", "check": "Read tenant status."}],
                                   "reason": "The user redirected the investigation to tenant access."}),
            tool("read_file", {"path": "receipt", "start_line": 1, "line_count": 1}),
            tool("record_outcome", {"outcome": "Access", "quote": "Connector cannot access this tenant", "blocked": True}),
            {"content": "Tenant access is required."})
        self.assertIn("Explain what changed", str(calls[1]))
        self.assertIn("[blocked] Access", str(calls[-1]))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "outcome_blocked")
            self.assertIn("redirected", session.pending["task_plan"]["reason"])

    def test_confirmed_outcome_survives_evidence_rotation_and_resume(self):
        (self.root / "receipt.txt").write_text("merge receipt 894 committed")
        def read(path):
            return tool("read_file", {"path": path, "start_line": 1, "line_count": 1})
        calls = [read("receipt.txt"), tool("record_outcome", {"outcome": "merge", "quote": "receipt 894 committed"})]
        for number in range(11):
            name = f"file-{number}.txt"
            (self.root / name).write_text(f"distinct evidence from {number}")
            calls.append(read(name))
        self.run_session("Check the release and its consumers.", *calls, {"content": "{}"},
                         extra_args=("--max-turns", str(len(calls))))
        with harness.Session.open("default") as session:
            self.assertNotIn("receipt.txt", str(session.pending["evidence"]))
            self.assertEqual(session.pending["outcomes"]["merge"]["quote"], "receipt 894 committed")
        _, _, prompts = self.run_session("/continue", {"content": "Finished reviewing the consumers."})
        self.assertIn("receipt 894 committed", prompts[0][-1]["content"])

    def test_answer_preserves_blocked_outcome_until_new_evidence_resolves_it(self):
        path = self.root / "state.txt"
        path.write_text("no membership in this tenant")
        read = tool("read_file", {"path": "state.txt", "start_line": 1, "line_count": 1})
        def pin(quote, blocked):
            return tool("record_outcome", {"outcome": "membership", "quote": quote, "blocked": blocked})
        self.run_session("Verify membership.", read, pin("no membership in this tenant", True),
                         {"content": "Waiting for an invitation."})
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "outcome_blocked")
        path.write_text("verified tenant membership")
        self.run_session("/continue", read, pin("verified tenant membership", False),
                         {"content": "Membership verified."})
        with harness.Session.open("default") as session:
            self.assertIsNone(session.pending)

    def test_reworded_discovery_stops_and_keeps_checkpoint(self):
        options = {"profiles": {"local": {"url": "http://localhost", "model": "fixture"}},
                   "base_model": {"provider": "local"},
                   "mcp": {"nuvola": {"token_env": "FIXTURE_MCP_TOKEN"}}}
        profiles = self.root / "profiles.json"
        profiles.write_text(json.dumps(options))
        queries = ["find members", "tenant membership", "list tenant users", "who belongs"]
        with patch.object(harness.Discovery, "find", side_effect=[
                json.dumps([{"tool": "list_members", "handle": f"nuvola:{i}"}]) for i in range(4)]):
            output, _, _ = self.run_session("Check membership.",
                *(tool("mcp_find", {"server": "nuvola", "query": q}) for q in queries),
                {"content": "Membership is unverified."}, extra_args=("--profiles", str(profiles), "--provider", "local", "--mcp", "nuvola"))
        with harness.Session.open("default") as session:
            self.assertEqual(session.pending["stop_reason"], "no_new_tool_evidence")
        self.assertIn("Membership is unverified", output)

    def test_stalled_turn_keeps_actionable_handoff_when_summary_is_unusable(self):
        (self.root / "account.txt").write_text("Account identifier is missing")
        read = tool("read_file", {"path": "account.txt", "start_line": 1, "line_count": 1})
        pin = tool("record_outcome", {"outcome": "Account lookup", "quote": "Account identifier is missing",
                                      "blocked": True})
        _, errors, _ = self.run_session("Investigate this account.", read, pin,
                                        read, read, read, {"content": "<tool_call>unfinished"})
        with harness.Session.open("default") as session:
            detail = session.pending["stop_detail"]
            self.assertEqual(session.pending["stop_reason"], "no_new_tool_evidence")
            self.assertIn(detail, session.history[-1]["content"])
        self.assertIn(detail.splitlines()[0], errors)
        self.assertIn("Three consecutive tool batches", detail)
        self.assertIn("read_file · repeat skipped (×3)", detail)
        self.assertIn("Recent evidence · read_file account.txt", detail)
        self.assertIn("Blocked · Account lookup — Account identifier is missing", detail)
        self.assertIn("/steer TEXT", errors)
        self.assertNotIn("<tool_call>", errors)

    def test_fast_path_uses_one_model_call(self):
        output, _, _ = self.run_session("Hello", {"content": "Hello!"})
        self.assertIn("Hello!", output)

    def test_amos_agent_audit_walks_from_loop_to_desktop_recovery(self):
        repo = harness.HERE.parent / "amos-agent"
        loop = repo / "src" / "agentLoop.js"
        desktop = repo / "src" / "desktop" / "controller.js"
        if not loop.is_file() or not desktop.is_file():
            self.skipTest("Requires the sibling amos-agent checkout.")
        guard_line = next(i for i, line in enumerate(loop.read_text().splitlines(), 1)
                          if "this.recordOutcome(guardedAgentOutcome(reason)" in line)
        recovery_line = next(i for i, line in enumerate(desktop.read_text().splitlines(), 1)
                             if '"AMOS_MODEL_TIMEOUT_AFTER_PROGRESS",' in line)
        output, _, calls = self.run_session(
            "Audit AgentLoop.run in src/agentLoop.js and explain desktop recovery.",
            tool("read_file", {"path": "src/desktop/controller.js", "start_line": recovery_line,
                               "line_count": 30}),
            {"content": f"The most common failure is a guard stop at src/agentLoop.js:{guard_line}."},
            {"content": (
                f"The guard records a structured outcome at src/agentLoop.js:{guard_line}. "
                f"The desktop handles timeouts after progress at src/desktop/controller.js:{recovery_line} "
                "and can recover partial text. Frequency requires runtime evidence."
            )},
            repo=repo,
        )
        self.assertIn("recoveredPartial", str(calls[1]))
        self.assertIn("cannot establish which failure is most frequent", calls[-1][-1]["content"])
        self.assertIn("can recover partial text", output)
        self.assertNotIn("most common failure", output)


if __name__ == "__main__":
    unittest.main()
