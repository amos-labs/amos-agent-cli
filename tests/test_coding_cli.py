"""Offline machine-CLI and real workflow regressions; no model/service calls."""
import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import coding_checks
import coding_cli
import harness
import jobs


def call(name, arguments):
    return {"tool_calls": [{"id": "call", "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}]}


class CodingCliTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root / "state"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }))
        self.git("init", "-q")
        (self.repo / "example.py").write_text("VALUE = 1\n")
        self.git("add", "example.py")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture")
        self.config = self.root / "harness"
        self.config.mkdir()
        profiles = {name: {"model": "test-qwen", "url": "http://127.0.0.1:1/v1"}
                    for name in coding_cli.PROVIDERS}
        profiles["amos-local"]["models"] = [{"id": "test-qwen", "supports_thinking_toggle": True,
                                             "thinking_budgets": {"low": 32, "medium": 64, "high": 96}}]
        (self.config / "providers.json").write_text(json.dumps({"profiles": profiles}))
        self.enterContext(patch.object(coding_cli, "HERE", self.config))
        self.sync_calls = []
        self.sync = types.SimpleNamespace(
            review_metadata=lambda share: {"enabled": True, "share_patch": share},
            retry_metadata=lambda _, job: dict(job["review_sync"]),
            maybe_start_sync=lambda: self.sync_calls.append("scheduled"),
            review_state=lambda directory, job: "pending",
            sync_command=lambda argv: 0,
        )
        self.enterContext(patch.dict(sys.modules, {"coding_sync": self.sync}))

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True)

    def create(self, *, provider="amos-local", checks=(), share=False, effort=None, verification=None, max_turns=180, plan=False, planner_model=None, reviewer_model=None, model=None, task="Change VALUE to 2."):
        def detached(directory, entry_point, *, resume=False):
            job = jobs.read_job(directory)
            self.assertIn("review_sync", job)
            jobs.save_job(directory, job, status="queued", resume=resume)
            return job
        args = argparse.Namespace(repo=str(self.repo), provider=provider, task=task,
                                  share_patch=share, check=list(checks), plan=plan, effort=effort, verification=verification,
                                  max_turns=max_turns, planner_model=planner_model, reviewer_model=reviewer_model, model=model)
        with patch.object(jobs, "launch", side_effect=detached):
            result = coding_cli.start(args)
        directory = jobs.job_directory(result["id"])
        return directory, jobs.read_job(directory)

    def test_start_is_durable_without_model_or_auth_and_pins_all_roles(self):
        with patch.object(harness, "chat", side_effect=AssertionError("No inference during submit")):
            directory, job = self.create(provider="amos-qwen", share=True)
        self.assertRegex(job["id"], r"^[0-9a-f]{12}$")
        self.assertEqual(job["provider"], "amos-qwen")
        self.assertEqual(set(job["workflow_models"]), {"coding", "reviewer"})
        self.assertTrue(all(value == ["amos-qwen", "test-qwen"] for value in job["workflow_models"].values()))
        self.assertEqual((job["web"], job["github"], job["mcp"], job["checks"]), (False, None, [], []))
        self.assertTrue(job["review_sync"]["share_patch"])
        self.assertTrue((directory / "session.json").is_file())
        self.assertEqual(self.sync_calls, ["scheduled"])

    def test_explicit_planner_and_reviewer_run_on_their_own_models(self):
        self.workflow(checks=["python3 -m unittest"], mixed=True)

    def test_named_google_worker_pins_selected_model_across_all_default_stages(self):
        _, job = self.create(provider="gemini", model="gemini-4-carbon", plan=True)
        self.assertEqual(job["model"], "gemini-4-carbon")
        self.assertEqual(job["workflow_models"], dict.fromkeys(("planner", "coding", "reviewer"), ["gemini", "gemini-4-carbon"]))

    def test_unknown_review_provider_is_rejected_before_queueing(self):
        with self.assertRaisesRegex(ValueError, "configured provider"):
            self.create(reviewer_model=("missing-provider", "review-model"))

    def test_unlimited_budget_is_saved_for_the_detached_workflow(self):
        _, job = self.create(max_turns=0)
        self.assertEqual(job["max_turns"], 0)

    def test_approved_checks_are_limited_by_utf8_bytes(self):
        args = argparse.Namespace(repo=str(self.repo), provider="amos-local", task="Test",
                                  share_patch=False, check=["é" * 513])
        with self.assertRaisesRegex(ValueError, "1024 UTF-8 bytes"):
            coding_cli.start(args)

    def test_missing_ripgrep_stops_submission_before_creating_a_job(self):
        with (patch.object(coding_cli.shutil, "which", return_value=None),
              patch.object(jobs, "create_job") as create):
            with self.assertRaisesRegex(ValueError, "brew install ripgrep"):
                self.create()
        create.assert_not_called()

    def test_missing_ripgrep_does_not_prevent_local_review(self):
        directory, job = self.create()
        jobs.save_job(directory, job, status="partial")
        with patch.object(coding_cli.shutil, "which", return_value=None):
            self.assertEqual(coding_cli.local_review(directory)["id"], job["id"])

    def test_help_lists_sync_without_loading_credentials_or_starting_work(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as result:
                coding_cli.main(["--help"])
        self.assertEqual(result.exception.code, 0)
        self.assertIn("sync", output.getvalue())
        self.assertIn("Connect and deliver saved reviews", output.getvalue())
        self.assertEqual(self.sync_calls, [])

    def test_show_keeps_patch_local_without_share_opt_in(self):
        directory, job = self.create()
        jobs.save_job(directory, job, status="partial", result="Changed VALUE; checks not approved.",
                      verification=[])
        (directory / "changes.patch").write_text("example patch\n")
        result = coding_cli.local_review(directory)
        self.assertEqual(result["patch"], "example patch\n")
        self.assertEqual(result["checks"], [])
        self.assertFalse(job["review_sync"]["share_patch"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(coding_cli.main(["show", job["id"]]), 0)
        self.assertEqual(json.loads(output.getvalue())["review_state"], "pending")

    def test_help_documents_every_subcommand(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as result:
                coding_cli.main(["--help"])
        self.assertEqual(result.exception.code, 0)
        listed = output.getvalue()
        for name, description in (
            ("inbox", "List outstanding worker questions"),
            ("decide", "Decide a local worker environment request"),
            ("review-decision", "Resolve a shared decision"),
            ("answer", "Read the worker question answer"),
            ("start", "Create a detached coding job"),
            ("show", "Show a coding job's bounded local review"),
            ("retry", "Retry a finished coding job"),
            ("cancel", "Cancel an active coding job"),
            ("steer", "Deliver guidance"),
            ("list", "List this account's coding jobs"),
            ("wait", "Wait for a coding job"),
            ("apply", "Apply a reviewed coding patch"),
        ):
            self.assertIn(name, listed)
            self.assertIn(description, listed)

    def test_list_filters_by_status_and_clamps_limit(self):
        first, first_job = self.create(task="First task.")
        second, second_job = self.create(task="Second task.")
        jobs.save_job(first, first_job, status="partial", verdict="APPROVE", patch_sha256="a" * 64)
        # A running job would be re-inspected (and reaped as interrupted) by
        # list_jobs' inspect_job, so park it in a terminal status for a
        # deterministic filter.
        jobs.save_job(second, second_job, status="running")
        with patch.object(jobs, "inspect_job", side_effect=lambda directory: jobs.read_job(directory)):
            listed = coding_cli.list_jobs(argparse.Namespace(status="running", limit=20))["jobs"]
            limited = coding_cli.list_jobs(argparse.Namespace(status=None, limit=0))
            listing = coding_cli.list_jobs(argparse.Namespace(status="partial", limit=20))
        self.assertEqual([item["id"] for item in listed], [second_job["id"]])
        self.assertEqual(len(limited["jobs"]), 1, "Limit clamps to at least one job.")
        self.assertEqual([item["id"] for item in listing["jobs"]], [first_job["id"]])
        item = listing["jobs"][0]
        self.assertEqual(item["verdict"], "APPROVE")
        self.assertEqual(item["patch_sha256"], "a" * 64)
        self.assertEqual((item["repo"], item["provider"], item["model"], item["title"]),
                         (str(self.repo), "amos-local", "test-qwen", "First task."))
        self.assertIn("updated", item)
        with patch.object(jobs, "inspect_job", side_effect=lambda directory: jobs.read_job(directory)):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(coding_cli.main(["list", "--status", "running", "--limit", "1"]), 0)
            listed = json.loads(output.getvalue())["jobs"]
        self.assertEqual([item["id"] for item in listed], [second_job["id"]])
        self.assertNotIn("verdict", listed[0])

    def test_wait_waits_then_returns_the_bounded_review(self):
        directory, job = self.create()
        jobs.save_job(directory, job, status="partial")
        with patch.object(jobs, "wait_job", return_value=jobs.inspect_job(directory)) as wait:
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(coding_cli.main(["wait", job["id"], "--seconds", "3"]), 0)
        wait.assert_called_once_with(str(directory), 3)
        view = json.loads(output.getvalue())
        self.assertEqual(view["id"], job["id"])
        self.assertEqual(view["status"], "partial")
        self.assertEqual(view["review_state"], "pending")
        with self.assertRaisesRegex(ValueError, "0"):
            jobs.wait_job(str(directory), 31)
        # argparse choices reject out-of-range waits before any code runs; no
        # wait_job call is possible, so just confirm the CLI exits non-zero.
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                coding_cli.main(["wait", job["id"], "--seconds", "31"])

    def test_apply_rejects_unapproved_patches_by_default(self):
        directory, job = self.create()
        (self.repo / "example.py").write_text("VALUE = 2\n")
        patch = self.git("diff", "HEAD")
        self.git("checkout", "HEAD", "--", "example.py")
        (directory / "changes.patch").write_text(patch)
        jobs.save_job(directory, job, status="completed", patch_sha256=jobs.patch_digest(patch.encode()))
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(coding_cli.main(["apply", job["id"]]), 1)
        self.assertIn("not approved", json.loads(errors.getvalue())["error"])
        self.assertEqual(self.git("show", "HEAD:example.py").strip(), "VALUE = 1")

    def test_apply_check_only_validates_without_touching_files(self):
        directory, job = self.create()
        (self.repo / "example.py").write_text("VALUE = 2\n")
        patch = self.git("diff", "HEAD")
        # git apply validates against the checked-out tree, so stage the patch
        # and restore the fixture file before exercising --check-only.
        self.git("add", "example.py")
        self.git("checkout", "HEAD", "--", "example.py")
        (directory / "changes.patch").write_text(patch)
        jobs.save_job(directory, job, status="completed", verdict="APPROVE",
                      patch_sha256=jobs.patch_digest(patch.encode()))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(coding_cli.main(["apply", job["id"], "--check-only"]), 0)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt, {"id": job["id"], "repo": str(self.repo), "applied": False,
                                   "check_only": True, "patch_sha256": job["patch_sha256"]})
        self.assertEqual(self.git("show", "HEAD:example.py").strip(), "VALUE = 1")
        (directory / "changes.patch").write_text("diff --git a/example.py b/example.py\n")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(coding_cli.main(["apply", job["id"], "--check-only", "--allow-unapproved"]), 1)
        self.assertIn("patch_sha256", json.loads(errors.getvalue())["error"])

    def test_apply_applies_approved_patch_cleanly(self):
        directory, job = self.create()
        (self.repo / "example.py").write_text("VALUE = 2\n")
        patch = self.git("diff", "HEAD")
        self.git("checkout", "HEAD", "--", "example.py")
        (directory / "changes.patch").write_text(patch)
        jobs.save_job(directory, job, status="completed", verdict="APPROVE",
                      patch_sha256=jobs.patch_digest(patch.encode()))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(coding_cli.main(["apply", job["id"]]), 0)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt, {"id": job["id"], "repo": str(self.repo), "applied": True,
                                   "check_only": False, "patch_sha256": job["patch_sha256"]})
        self.assertEqual((self.repo / "example.py").read_text(), "VALUE = 2\n")

    def test_sync_failure_cannot_prevent_local_job_creation(self):
        self.sync.maybe_start_sync = lambda: (_ for _ in ()).throw(ConnectionError("offline"))
        directory, _ = self.create()
        self.assertTrue((directory / "job.json").is_file())

    def test_terminal_same_id_resume_is_rejected_and_retry_gets_new_id(self):
        directory, job = self.create(effort="high", verification="medium")
        jobs.save_job(directory, job, status="partial", result="Existing immutable result")
        original = (directory / "job.json").read_bytes()
        with self.assertRaisesRegex(ValueError, "immutable"):
            jobs.launch(directory, harness.HERE / "harness.py", resume=True)
        def detached(path, entry_point, **kwargs):
            result = jobs.read_job(path)
            jobs.save_job(path, result, status="queued", resume=False)
            return result
        with patch.object(jobs, "launch", side_effect=detached):
            result = coding_cli.retry(directory)
        self.assertNotEqual(result["id"], job["id"])
        self.assertEqual(jobs.read_job(jobs.job_directory(result["id"]))["effort"], "high")
        self.assertEqual(result["retry_of"], job["id"])
        self.assertEqual(original, (directory / "job.json").read_bytes())
        retried = jobs.read_job(jobs.job_directory(result["id"]))
        self.assertEqual(retried["verification_level"], "medium")
        self.assertEqual(retried["base"], job["base"])
        self.assertEqual(retried["workflow_models"], job["workflow_models"])

    def workflow(self, *, checks, mixed=False):
        options = {"plan": True}
        if mixed:
            options = {"planner_model": ("amos-qwen", "planner-fixture"), "reviewer_model": ("amos-qwen", "reviewer-fixture")}
        directory, job = self.create(checks=checks, effort="low", **options)
        replies = iter([
            call("read_file", {"path": "example.py", "start_line": 1, "line_count": 10}),
            {"content": "## Scope\nChange example.py VALUE.\n## Steps\nReplace 1 with 2.\n## Checks\nRun approved checks."},
            call("apply_edit", {"path": "example.py", "old": "VALUE = 1", "new": "VALUE = 2"}),
            {"content": "Changed VALUE to 2 in example.py."},
            call("review_diff", {}),
            {"content": "APPROVE\nThe patch changes VALUE as requested."},
        ])
        available = []
        def chat(profile, model, messages, tools, display):
            if mixed:
                self.assertEqual(model, ["planner-fixture", "test-qwen", "reviewer-fixture"][len(available) // 2])
            if model == "test-qwen":
                self.assertEqual(profile["options"]["reasoning_budget_tokens"], 32)
            names = {item["function"]["name"] for item in tools}
            self.assertFalse(names & {"mcp_find", "mcp_use", "delegate_agent", "web_search"})
            self.assertEqual("bash" in names, "apply_edit" in names and coding_checks.shell_available())
            self.assertEqual("install_gem" in names, "bash" in names)
            self.assertEqual("run_check" in names, "apply_edit" in names and bool(checks))
            available.append(names)
            return next(replies)
        with (patch.object(harness, "chat", side_effect=chat),
              patch.object(harness, "keep_awake", side_effect=lambda enabled: contextlib.nullcontext()),
              patch.object(coding_checks, "run_check", return_value=(0, "approved check passed")) as check,
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            result = harness.execute_workflow(directory, job)
        self.assertNotIn("apply_edit", available[0])
        self.assertIn("apply_edit", available[2])
        self.assertNotIn("apply_edit", available[4])
        self.assertEqual((self.repo / "example.py").read_text(), "VALUE = 1\n")
        self.assertEqual((directory / "worktree/example.py").read_text(), "VALUE = 2\n")
        self.assertIn("+VALUE = 2", (directory / "changes.patch").read_text())
        self.assertEqual(check.call_count, len(checks))
        return directory, job, result

    @unittest.skipUnless(sys.platform.startswith("linux") and os.environ.get("AMOS_TEST_LINUX_SANDBOX") == "1",
                         "Explicit opt-in for native Linux sandbox integration")
    def test_edit_worker_implements_and_hands_off_publication(self):
        check = 'python3 -c "from example import VALUE; assert VALUE == 2"'
        directory, job = self.create(checks=[check], verification="off")
        job.update(workflow_models=None, task="Change VALUE to 2, test, push and open a PR.")
        replies = iter([
            call("bash", {"command": "git status --short --branch && git rev-parse HEAD"}),
            call("bash", {"command": "sed -i 's/VALUE = 1/VALUE = 2/' example.py && git diff -- example.py"}),
            call("run_check", {"index": 1}),
            {"content": "Changed VALUE to 2. Check 1 passed. The patch is ready for the orchestrator."},
        ])
        observations = []
        def chat(profile, model, messages, tools, display):
            self.assertIn("Branch creation, commit, push, PR and deployment", messages[0]["content"])
            observations.extend(m["content"] for m in messages if m["role"] == "tool")
            return next(replies)
        with patch.object(harness, "chat", side_effect=chat), patch.object(harness, "keep_awake",
                side_effect=lambda enabled: contextlib.nullcontext()), contextlib.redirect_stderr(io.StringIO()):
            result = harness.execute_background_job(directory, job)
        self.assertEqual(result["status"], "completed", result)
        self.assertIn(job["base"], str(observations))
        self.assertIn("+VALUE = 2", str(observations))
        self.assertIn("Check 1 exited 0", str(observations))
        self.assertIn("+VALUE = 2", Path(result["patch"]).read_text())
        self.assertEqual(result["verification"][0]["status"], "passed")
        runs = jobs.read_job(directory)["recent_shell_runs"]
        self.assertEqual([r["exit_code"] for r in runs], [0, 0])
        self.assertIn("git diff", runs[-1]["command"])
        self.assertEqual((self.repo / "example.py").read_text(), "VALUE = 1\n")
        self.assertEqual(jobs.git(self.repo, "status", "--porcelain"), "")
        # The integrating checkout can consume the exact returned patch.
        self.git("apply", "--check", result["patch"])
        self.git("apply", result["patch"])
        self.assertEqual((self.repo / "example.py").read_text(), "VALUE = 2\n")

    @unittest.skipUnless(sys.platform.startswith("linux") and os.environ.get("AMOS_TEST_LINUX_SANDBOX") == "1",
                         "Explicit opt-in for native Linux sandbox integration")
    def test_coding_shell_has_worktree_access_and_private_git_context(self):
        directory, job = self.create()
        tree = jobs.edit_worktree(directory, job)
        sentinel = self.root / "outside-worktree"
        sentinel.write_text("original")
        head = (tree / ".git").read_bytes()
        command = shlex.join(["python3", "-c", (
            "import os, pathlib, subprocess\n"
            f"assert not pathlib.Path({str(sentinel)!r}).exists()\n"
            "assert 'GH_TOKEN' not in os.environ\n"
            "assert not os.access('.git', os.W_OK)\n"
            "pathlib.Path('new_file').write_text('created in isolated tree')\n"
            "print(subprocess.check_output(['git', 'status', '--short'], text=True))"
        )])
        with patch.dict(os.environ, {"GH_TOKEN": "test-only"}):
            code, output = coding_checks.run_worktree_shell(command, tree, harness.process, timeout=10)
        self.assertEqual(code, 0, output)
        self.assertIn("?? new_file", output)
        self.assertEqual(sentinel.read_text(), "original")
        self.assertEqual((tree / ".git").read_bytes(), head)
        self.assertFalse((self.repo / "new_file").exists())

    def test_real_three_role_workflow_without_checks_is_reviewed_but_partial(self):
        _, job, result = self.workflow(checks=[])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(job["stages"]["reviewer"]["status"], "completed")
        self.assertIn("No checks were approved", result["detail"])

    def test_real_three_role_workflow_with_approved_check_completes(self):
        _, job, result = self.workflow(checks=["python3 -m unittest"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(job["verification"][0]["status"], "passed")

    def test_review_correction_rechecks_exact_patch_and_reuses_coder_check(self):
        directory, job = self.create(checks=["python3 -m unittest"], verification="off")
        edit = lambda old, new: call("apply_edit", {"path": "example.py", "old": old, "new": new})
        replies = iter([
            edit("VALUE = 1", "VALUE = 3"), call("run_check", {"index": 1}), {"content": "Edited example.py."},
            call("review_diff", {}), {"content": "REQUEST_CHANGES\nexample.py:1 should set VALUE to 2."},
            edit("VALUE = 3", "VALUE = 2"), call("run_check", {"index": 1}), {"content": "Corrected example.py."},
            call("review_diff", {}), {"content": "APPROVE\nThe value is 2."},
        ])
        with (patch.object(harness, "chat", side_effect=lambda *args: next(replies)),
              patch.object(harness, "keep_awake", side_effect=lambda _: contextlib.nullcontext()),
              patch.object(coding_checks, "run_check", return_value=(0, "ok")) as check,
              contextlib.redirect_stderr(io.StringIO())):
            result = harness.execute_workflow(directory, job)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(check.call_count, 2)
        self.assertEqual(job["verdict"], "APPROVE")
        self.assertEqual(job["patch_sha256"], jobs.patch_digest((directory / "changes.patch").read_bytes()))
        self.assertNotEqual(job["correction_rounds"][0]["patch_sha256"], job["patch_sha256"])
        self.assertEqual(job["verification"][0]["patch_sha256"], job["patch_sha256"])
        self.assertEqual(job["stages"]["reviewer"]["patch_sha256"], job["patch_sha256"])

    def test_failing_checks_go_directly_back_to_coding_before_review(self):
        directory, job = self.create(checks=["python3 -m unittest"], verification="off")
        replies = iter([
            call("apply_edit", {"path": "example.py", "old": "VALUE = 1", "new": "VALUE = 3"}),
            {"content": "Changed example.py."},
            call("apply_edit", {"path": "example.py", "old": "VALUE = 3", "new": "VALUE = 2"}),
            {"content": "Corrected example.py."},
        ])
        with (patch.object(harness, "chat", side_effect=lambda *args: next(replies)),
              patch.object(harness, "keep_awake", side_effect=lambda _: contextlib.nullcontext()),
              patch.object(coding_checks, "run_check", return_value=(1, "assertion failed")) as check,
              contextlib.redirect_stderr(io.StringIO())):
            result = harness.execute_workflow(directory, job)
        self.assertEqual(result["status"], "partial")
        self.assertIn("assertion failed", result["result"])
        self.assertEqual(check.call_count, 2)
        self.assertNotIn("reviewer", job["stages"])
        self.assertEqual(len(job["correction_rounds"]), 1)

    def test_verified_requirements_and_publication_are_tied_to_the_returned_patch(self):
        directory, job, result = self.workflow(checks=["python3 -m unittest"])
        job.update(result)
        job["mapped_outcomes"] = ["value"]
        job["verification"][0]["outcomes"] = ["value"]
        plan = {"steps": [{"outcome": name, "check": name, "proof": proof} for name, proof in
                          [("all-checks", "worker_checks"), ("review", "code_review"), ("delivery", "delivery_status")]]}
        pending = {"task_plan": plan, "wait_jobs": {job["id"]: ["value", "all-checks", "review", "delivery"]}}
        harness.job_handoff.collect(pending, job["owner"], {job["id"]: job})
        self.assertEqual(set(pending["outcomes"]), {"value", "all-checks", "review"})
        self.assertEqual(pending["outcomes"]["review"]["worker_job"], job["id"])
        artifact = pending["worker_results"][job["id"]]
        self.git("checkout", "-qb", "feature/value")
        self.git("remote", "add", "origin", "git@github.com:example/acme.git")
        with patch.object(harness.coding_delivery, "github", side_effect=AssertionError("Patch not integrated")):
            self.assertFalse(harness.coding_delivery.inspect(artifact)["includes_patch"])
        self.git("apply", artifact["patch"])
        self.git("add", "example.py")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "value")
        head = self.git("rev-parse", "HEAD").strip()
        ref = {"object": {"sha": head}}
        pr = {"head": {"sha": head, "ref": "feature/value", "repo": {"full_name": "example/acme"}},
              "state": "open", "base": {"ref": "master"}, "html_url": "https://github.com/example/acme/pull/3"}
        with patch.object(harness.coding_delivery, "github", return_value={"object": {"sha": job["base"]}}):
            stale = harness.coding_delivery.inspect(artifact)
        self.assertTrue(stale["includes_patch"])
        self.assertFalse(stale["pushed"])
        self.assertIsNone(stale["pr"])
        for sha, expected in ((job["base"], ""), (head, pr["html_url"])):
            pr["head"]["sha"] = sha
            with patch.object(harness.coding_delivery, "github", side_effect=[
                    ref, [pr], {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]},
                    {"total_count": 0, "statuses": []}]):
                receipt = harness.coding_delivery.inspect(artifact, "feature/value", "master")
            self.assertTrue(receipt["pushed"])
            self.assertEqual(receipt["pr"], expected)
            self.assertEqual(receipt["ci"], "passed")
            harness.job_handoff.record_delivery(pending, artifact, receipt)
            self.assertEqual("delivery" in pending["outcomes"], bool(expected))
        self.assertIn(head, pending["outcomes"]["delivery"]["quote"])
        harness.job_handoff.record_delivery(pending, artifact, stale)
        self.assertNotIn("delivery", pending["outcomes"])
        (directory / "changes.patch").write_text("changed after review")
        pending = {"wait_jobs": {job["id"]: ["value"]}}
        harness.job_handoff.collect(pending, job["owner"], {job["id"]: job})
        self.assertFalse(pending.get("outcomes"))
        self.assertFalse(harness.coding_delivery.inspect(artifact)["includes_patch"])

    def test_offline_model_preserves_checkpoint_and_durable_job(self):
        directory, job = self.create(plan=True)
        with (patch.object(harness, "chat", side_effect=TimeoutError("offline")),
              patch.object(harness, "keep_awake", side_effect=lambda enabled: contextlib.nullcontext()),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            result = harness.execute_workflow(directory, job)
        self.assertEqual(result["status"], "blocked")
        snapshot = json.loads((directory / "planner/session.json").read_text())
        self.assertIsNotNone(snapshot["pending"])
        self.assertTrue((directory / "job.json").is_file())

    def test_machine_workspace_cannot_read_another_checkout(self):
        workspace = harness.Workspace(self.repo, [], None, None, isolated=True)
        with self.assertRaises(ValueError):
            workspace.read_file(str(harness.HERE / "README.md"), 1, 10)


class CodingChecksTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux") and os.environ.get("AMOS_TEST_LINUX_SANDBOX") == "1",
                         "native Linux Bubblewrap check")
    def test_linux_alias_exposes_only_the_read_only_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "project with spaces"
            repo.mkdir()
            (repo / "accounts.csv").write_text("account\nA01\n")
            (root / "outside").write_text("private")
            script = (
                "from pathlib import Path\n"
                f"checkout = Path({str(repo)!r})\n"
                "assert (checkout / 'accounts.csv').samefile(Path('accounts.csv'))\n"
                "assert not (checkout.parent / 'outside').exists()\n"
                "try: (checkout / 'accounts.csv').write_text('changed')\n"
                "except OSError: pass\n"
                "else: raise AssertionError('checkout is writable')\n"
            )
            argv, env = coding_checks.check_command(shlex.join(["python3", "-c", script]), repo, root)
            proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((repo / "accounts.csv").read_text(), "account\nA01\n")

    @unittest.skipUnless(sys.platform.startswith("linux") and os.environ.get("AMOS_TEST_LINUX_SANDBOX") == "1",
                         "native Linux Bubblewrap check")
    def test_worker_check_shell_semantics_during_edit_and_final_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "value").write_text("literal && text")
            commands = ["test -f value && grep -Fq 'literal && text' value", "false | true"]
            ws = harness.Workspace(repo, [shlex.split(c) for c in commands], None, None, worktree_shell=True)
            for index, (command, expected) in enumerate(zip(commands, (0, 1)), 1):
                self.assertIn(f"exited {expected}.", ws.run_check(index, sandbox=True, commands=commands))
                code, output = coding_checks.run_check(command, repo, harness.process, worker=True)
                self.assertEqual(code, expected, output)

    def test_mac_command_uses_sandbox_not_shell_or_linux_binary(self):
        with patch.object(Path, "is_file", return_value=True):
            argv, env = coding_checks.check_command("python3 -m unittest", "/tmp/repo", "/tmp/check", platform="darwin")
        self.assertEqual(argv[:2], ["/usr/bin/sandbox-exec", "-p"])
        self.assertIn("(deny network*)", argv[2])
        self.assertIn('(allow file-read-data (literal "/"))', argv[2])
        self.assertNotIn('(subpath "/")', argv[2])
        self.assertNotIn("(allow process*)", argv[2])
        self.assertEqual(argv[-3:], ["python3", "-m", "unittest"])
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(env["HOME"], str(Path("/tmp/check").resolve()))

    def test_missing_sandbox_never_falls_back_to_host_execution(self):
        with patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(ValueError, "not run"):
                coding_checks.check_command("python3 -m unittest", "/tmp/repo", "/tmp/check", platform="darwin")
        with patch.object(coding_checks.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "not run"):
                coding_checks.check_command("python3 -m unittest", "/tmp/repo", "/tmp/check", platform="linux")

    @unittest.skipUnless(sys.platform == "darwin" and os.environ.get("AMOS_TEST_MAC_SANDBOX") == "1",
                         "Explicit opt-in for native macOS sandbox integration")
    def test_native_mac_sandbox_allows_check_but_denies_escape(self):
        python = next((path for path in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")
                       if Path(path).is_file()), None)
        if python is None:
            self.skipTest("A system-location Python is required for this integration fixture")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, scratch = root / "repo", root / "scratch"
            repo.mkdir()
            scratch.mkdir()
            outside = root / "outside.txt"
            outside.write_text("outside fixture")
            (repo / "sample.txt").write_text("value 2\n")
            (repo / "test_sample.py").write_text(
                'import pathlib, unittest\nclass Check(unittest.TestCase):\n'
                ' def test_value(self): self.assertEqual(pathlib.Path("sample.txt").read_text(), "value 2\\n")\n')

            def run(command):
                argv, environment = coding_checks.check_command(command, repo, scratch)
                return subprocess.run(argv, cwd=repo, env=environment, capture_output=True, text=True, timeout=10)

            for command in ("/usr/bin/grep value sample.txt", python + " -m unittest -v"):
                result = run(command)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            denied = [
                "/bin/cat " + shlex.quote(str(outside)),
                "/usr/bin/touch newfile",
                "/usr/bin/touch " + shlex.quote(str(root / "forbidden")),
                python + " -c " + shlex.quote('import socket; socket.socket().connect(("127.0.0.1", 1))'),
            ]
            for command in denied:
                result = run(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Operation not permitted", result.stderr)
            self.assertFalse((repo / "newfile").exists())
            self.assertFalse((root / "forbidden").exists())


class CodingLauncherTest(unittest.TestCase):
    def fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project, executables = root / "project", root / "bin"
        project.mkdir()
        executables.mkdir()
        agent = project / "agent"
        agent.write_bytes((Path(coding_cli.__file__).parent / "agent").read_bytes())
        agent.chmod(0o700)
        uv = executables / "uv"
        uv.write_text('#!/bin/sh\necho UV_BOOTSTRAP_CALLED\nexit 9\n')
        uv.chmod(0o700)
        return project, agent, {**os.environ, "PATH": str(executables) + ":/usr/bin:/bin"}

    def test_missing_venv_fails_coding_offline_but_preserves_legacy_bootstrap(self):
        _, agent, environment = self.fixture()
        result = subprocess.run([str(agent), "coding", "start"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Install coding dependencies once", result.stderr)
        self.assertNotIn("UV_BOOTSTRAP_CALLED", result.stdout)
        legacy = subprocess.run([str(agent), "--help"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(legacy.returncode, 9)
        self.assertIn("UV_BOOTSTRAP_CALLED", legacy.stdout)

    def test_unique_symlink_uses_project_venv_without_dependency_resolution(self):
        project, agent, environment = self.fixture()
        interpreter = project / ".venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        interpreter.chmod(0o700)
        link = project.parent / "amos-coding-agent"
        link.symlink_to(agent)
        result = subprocess.run([str(link), "coding", "show", "123456789abc"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.splitlines(), [str(project.resolve() / "coding_cli.py"), "show", "123456789abc"])
        self.assertNotIn("UV_BOOTSTRAP_CALLED", result.stdout)

    @unittest.skipUnless(sys.platform == "darwin", "macOS Finder launcher behavior")
    def test_finder_coding_path_discovers_tools_without_changing_precedence_or_legacy(self):
        project, agent, environment = self.fixture()
        interpreter = project / ".venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$PATH"\ncommand -v fixture-tool\n')
        interpreter.chmod(0o700)
        tool = interpreter.parent / "fixture-tool"
        tool.write_text('#!/bin/sh\nexit 0\n')
        tool.chmod(0o700)
        minimal = "/usr/bin:/bin:/usr/sbin:/sbin"
        environment["PATH"] = minimal
        result = subprocess.run([str(agent), "coding", "show", "123456789abc"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = result.stdout.splitlines()[0].split(":")
        self.assertEqual(entries[:4], minimal.split(":"))
        expected = [path for path in ("/opt/homebrew/bin", "/usr/local/bin", str(interpreter.parent.resolve()))
                    if Path(path).is_dir()]
        self.assertEqual(entries[4:], expected)
        self.assertEqual(Path(result.stdout.splitlines()[1]), tool.resolve())

        # An explicit caller tool stays ahead of all appended locations.
        preferred = project.parent / "bin/fixture-tool"
        preferred.write_text('#!/bin/sh\nexit 0\n')
        preferred.chmod(0o700)
        environment["PATH"] = str(preferred.parent) + ":" + minimal
        result = subprocess.run([str(agent), "coding", "show", "123456789abc"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(Path(result.stdout.splitlines()[1]), preferred)
        legacy = subprocess.run([str(agent), "--help"], env=environment,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(legacy.stdout.splitlines()[0], environment["PATH"])


if __name__ == "__main__":
    unittest.main()
