"""Exercise the cross-assignment execution limit and combined acceptance gate."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import harness
import jobs
import teams
from session import write_private_json


class TeamAssignmentTest(unittest.TestCase):
    def test_capacity_and_legacy_workers_share_the_same_gate(self):
        scenarios = [
            # Two workers may run across assignments. A third must wait.
            (["a", "b"], "c", 2),
            # Two members of a one-worker assignment must run in sequence.
            (["a"], "a", 1),
            # Legacy jobs have exclusive access in either scheduling order.
            (["a"], None, 2),
            ([None], "a", 2),
        ]
        for holders, newcomer, slots in scenarios:
            with self.subTest(holders=holders, newcomer=newcomer, slots=slots), tempfile.TemporaryDirectory() as temp:
                base = Path(temp)
                def slot(index, team):
                    folder = base / "jobs" / str(index)
                    folder.mkdir(parents=True)
                    if team:
                        (base / "teams" / team).mkdir(parents=True, exist_ok=True)
                    return jobs.execution_slot(folder, {"assignment": team, "team_workers": slots})

                waiting = threading.Event()
                release = threading.Event()
                def wait_for_unlock(_delay):
                    waiting.set()
                    if not release.wait(3):
                        raise TimeoutError("Test holder failed to release its lock.")

                def compete():
                    with slot(99, newcomer):
                        return True

                with ThreadPoolExecutor(max_workers=1) as executor, ExitStack() as locks:
                    with patch.object(jobs, "sleep", side_effect=AssertionError("Expected free worker slot")):
                        for i, team in enumerate(holders):
                            locks.enter_context(slot(i, team))
                    with patch.object(jobs, "sleep", side_effect=wait_for_unlock):
                        future = executor.submit(compete)
                        try:
                            self.assertTrue(waiting.wait(2), "Worker did not contend for a slot.")
                            self.assertFalse(future.done())
                        finally:
                            locks.close()
                            release.set()
                        self.assertTrue(future.result(timeout=3))

    def test_review_diff_exposes_both_checkouts_to_the_reviewer(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            team = {"id": "aa" * 6, "owner": "chat", "reviewer": "ee" * 6, "workers": 2,
                    "objective": "Review the wire fields", "provider": "local", "model": "fixture",
                    "profiles": str(Path(temp) / "providers.json"), "tasks": []}
            write_private_json(Path(team["profiles"]), {"profiles": {"local": {"model": "fixture"}}})
            folder = teams.directory(team["id"])
            integration = folder / "integration"
            integration.mkdir(parents=True)
            for name, identifier in (("server", "bb" * 6), ("client", "cc" * 6)):
                part = {"id": identifier, "name": name, "base": "d" * 40, "task": "Update the wire fields"}
                team["tasks"].append(part)
                source = jobs.job_directory(identifier)
                source.mkdir(parents=True)
                jobs.save_job(source, {"id": identifier, "owner": "chat", "status": "completed",
                                       "agent": "coding", "repo": name, "task": name, "result": "Updated"})
                (source / "changes.patch").write_text(f"+{name}SwitchesToRows\n")
            write_private_json(folder / "manifest.json", team)
            with patch.object(jobs, "launch", side_effect=lambda path, entry: jobs.read_job(path)):
                reviewer = teams.member(team, {"id": team["reviewer"], "name": "review"},
                                        integration, "Review both checkouts", review=True)
            reviewer.update(resume=False, keep_awake=False)
            directory = jobs.job_directory(reviewer["id"])

            def chat(profile, model, messages, tools, display=None):
                result = next((m["content"] for m in messages if m["role"] == "tool"), None)
                if result is None:
                    return {"tool_calls": [{"id": "inspect", "function": {
                        "name": "review_diff", "arguments": "{}"}}]}
                self.assertIn("+serverSwitchesToRows", result)
                self.assertIn("+clientSwitchesToRows", result)
                return {"content": "APPROVE\nReviewed both patches."}

            with patch.object(harness, "chat", chat), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                outcome = harness.execute_job_stage(directory, reviewer, directory, reviewer)
            self.assertEqual(outcome["status"], "completed", outcome)
            self.assertIn("APPROVE", outcome["result"])

    def test_git_context_uses_only_the_integration_checkouts(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            repo = Path(temp) / "integration"
            repo.mkdir()
            projects = [repo / name for name in ("server", "client")]
            for project in projects:
                project.mkdir()
                jobs.git(project, "init", "-q")
                (project / (project.name + ".py")).touch()
            patch_file = Path(temp) / "review.patch"
            patch_file.write_text("+reviewed change")
            args = SimpleNamespace(provider="test", model="fixture", agent="reviewer", repo=repo, task="Review both.",
                                   review_patch=str(patch_file), review_projects=projects, check=[], github=None,
                                   bash=False, web=False, mcp=[], max_turns=4)
            selections = ["", "client", str(projects[0]), "../outside"]
            def chat(profile, model, messages, tools, display):
                if messages[-1]["role"] == "user":
                    calls = [{"id": str(i), "function": {"name": "git_context", "arguments": json.dumps(
                        {"view": "status", "project": project})}} for i, project in enumerate(selections)]
                    return {"tool_calls": [*calls, {"id": "patch", "function": {"name": "review_diff", "arguments": "{}"}}]}
                data = {m["tool_call_id"]: m["content"] for m in messages if m["role"] == "tool"}
                self.assertIn("server.py", data["0"])
                self.assertIn("client.py", data["0"])
                self.assertIn("client.py", data["1"])
                self.assertNotIn("server.py", data["1"])
                self.assertIn("server.py", data["2"])
                self.assertIn("Tool error", data["3"])
                return {"content": "APPROVE\nReviewed both."}
            with patch.object(harness, "chat", chat), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = harness.run_task(args, {"profiles": {"test": {}}, "mcp": {}}, [], report={})
            self.assertEqual(code, 0)

    def test_stalled_team_review_finishes_only_with_inspected_patch_and_complete_verdict(self):
        for verdict, finish, long_patch, completed in [
                ("APPROVE", "stop", False, True), ("REQUEST_CHANGES", "stop", False, True),
                ("APPROVE", "stop", True, False), ("APPROVE", "length", False, False),
                ("Insufficient evidence", "stop", False, False)]:
            with self.subTest(verdict=verdict, finish=finish, long_patch=long_patch), tempfile.TemporaryDirectory() as temp:
                repo = Path(temp)
                patch_file = repo / "review.patch"
                patch_file.write_text("+inspected line\n" * (500 if long_patch else 1))
                args = SimpleNamespace(provider="test", model="fixture", agent="reviewer", repo=repo, task="Review.",
                                       review_patch=str(patch_file), review_projects=[repo / "server"], check=[],
                                       github=None, bash=False, web=False, mcp=[], max_turns=10)
                session = harness.Session(repo / "session.json")
                session.mode = "reviewer"
                session.start(repo, args.task)
                def chat(profile, model, messages, tools, display):
                    if not tools:
                        return {"content": verdict + "\nReview findings.", "finish_reason": finish}
                    name, arguments = ("git_context", '{"view":"bad"}') if any(
                        m["role"] == "tool" for m in messages) else ("review_diff", "{}")
                    return {"tool_calls": [{"id": str(len(messages)), "function": {"name": name, "arguments": arguments}}]}
                report = {}
                with (patch.dict(os.environ, XDG_STATE_HOME=temp), patch.object(harness, "chat", chat),
                      redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                    code = harness.run_task(args, {"profiles": {"test": {}}, "mcp": {}}, session.history,
                                            session, report=report)
                self.assertEqual(session.pending is None, completed)
                self.assertEqual(code == 0, completed)
                self.assertEqual("stop_reason" not in report, completed)

    def test_supervisor_gates_completion_on_the_combined_check_and_review(self):
        for check_status, verdict, expected in [
                (1, "APPROVE", "needs_work"), (0, "REQUEST_CHANGES", "needs_work"),
                (0, "APPROVE\nBoth components match.", "completed")]:
            with self.subTest(check_status=check_status, verdict=verdict), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                write_private_json(folder / "manifest.json", {
                    "id": "aa" * 6, "objective": "Change both checkouts", "reviewer": "bb" * 6, "workers": 2,
                    "check": "integration-test", "tasks": [
                        {"name": name, "repo": str(folder / name), "task": name, "id": char * 12}
                        for name, char in (("service", "c"), ("client", "d"))]})
                write_private_json(folder / "state.json", {"status": "working", "recoveries": {}})
                checkout = folder / "integration"
                checkout.mkdir()
                def completed(team, part, repo, task, *, review=False):
                    if review:
                        self.assertEqual(repo, checkout)
                        return {"status": "completed", "result": verdict}
                    return {"status": "completed"}
                with (patch.object(teams, "member", side_effect=completed),
                      patch.object(teams, "integrate", return_value=checkout),
                      patch.object(teams, "run_check", return_value=(check_status, "result")) as checker):
                    fd = os.open(folder / "supervisor.lock", os.O_WRONLY | os.O_CREAT, 0o600)
                    teams.supervise(folder, fd)
                result = teams.read(folder / "state.json")
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["verification"]["exit"], check_status)
                self.assertEqual(checker.call_args.args[:2], ("integration-test", checkout))

    def test_failed_integration_reopens_only_implicated_worker_then_rechecks(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            left, right = "a" * 12, "b" * 12
            team = {"id": "c" * 12, "reviewer": "d" * 12, "objective": "Handle answers",
                    "workers": 2, "max_rework": 1, "check": "check-both", "tasks": [
                        {"id": left, "name": "api", "repo": "api", "task": "Send the response"},
                        {"id": right, "name": "ui", "repo": "ui", "task": "Show the response"}]}
            write_private_json(folder / "manifest.json", team)
            write_private_json(folder / "state.json", {"status": "working", "recoveries": {}})
            repaired = set()

            def current(team, part, repo, task, *, review=False):
                if review:
                    self.assertEqual(repo, folder / "revised")
                    return {"status": "completed", "result": "APPROVE\nBoth ends work."}
                return {"id": part["id"], "status": "completed", "revision": part["id"] in repaired}

            def correct(child, entry, *, revision):
                self.assertIn("bad label", revision)
                repaired.add(child.name)
                return {"status": "queued"}

            with (patch.object(teams, "member", side_effect=current),
                  patch.object(jobs, "launch", side_effect=correct),
                  patch.object(teams, "integrate", side_effect=[folder / "initial", folder / "revised"]),
                  patch.object(teams, "run_check", side_effect=[(1, "/work/ui/view.py: bad label"), (0, "OK")]),
                  patch.object(teams, "sleep")):
                fd = os.open(folder / "supervisor.lock", os.O_WRONLY | os.O_CREAT, 0o600)
                teams.supervise(folder, fd)
            state = teams.read(folder / "state.json")
            self.assertEqual(repaired, {right})
            self.assertEqual(state["status"], "completed")
            self.assertEqual(state["initial_verification"]["exit"], 1)
            self.assertEqual(state["verification"]["exit"], 0)

    def test_prose_review_requires_explicit_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / "profiles.json"
            write_private_json(profile, {"profiles": {"local": {}}})
            team = {"profiles": str(profile), "provider": "local", "model": "fixture"}
            with patch.object(teams, "chat", return_value={"content": '{"decision":"APPROVE"}'}) as model:
                self.assertEqual(teams.reviewer_decision(team, "APPROVE — checks passed."), "APPROVE")
                model.assert_called_once()
            with patch.object(teams, "chat", return_value={"content": "unclear"}):
                self.assertEqual(teams.reviewer_decision(team, "APPROVE — subject to changes."), "UNCONFIRMED")
            with patch.object(teams, "chat", side_effect=AssertionError):
                self.assertEqual(teams.reviewer_decision(team, "REQUEST_CHANGES"), "REQUEST_CHANGES")
