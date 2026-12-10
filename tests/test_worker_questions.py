"""Exercise an actual worker process, its durable decisions, and a fresh resume."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harness
import jobs
from session import Session


def worker_model(profile, model, messages, tools, display=None):
    if any("Completed prerequisite" in m.get("content", "") for m in messages if m["role"] == "user"):
        assert any("Completed the brief for Friday" in m["content"] for m in messages if m["role"] == "user")
        return {"content": "Reviewed the completed brief."}
    if not tools:
        assert model == "coordinator"
        return {"content": json.dumps({"quote": "Use blue for the badge."})}
    answers = [m["content"] for m in messages if m["role"] == "tool"]
    if any("user: Friday" in m["content"] for m in messages if m["role"] == "user"):
        return {"content": "Completed the brief for Friday."}
    if answers:
        assert "Use blue for the badge." in answers[-1]
        question, human = "Which release day do you want?", True
    else:
        question, human = "Which badge color was specified?", False
    return {"tool_calls": [{"id": "ask" + str(len(answers)), "function": {
        "name": "ask_orchestrator", "arguments": json.dumps({"question": question, "needs_user": human})}}]}


class WorkerQuestionsTest(unittest.TestCase):
    def test_sandbox_database_blocker_parks_the_patch_for_a_decision(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, AMOS_STATE_DIR=temp):
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            jobs.git(repo, "init", "-q")
            jobs.git(repo, "-c", "user.email=test@example.org", "-c", "user.name=Test",
                     "commit", "--allow-empty", "-qm", "fixture")
            config = root / "profiles.json"
            config.write_text(json.dumps({"profiles": {"test": {"model": "worker", "url": "http://localhost"}}}))
            with patch.object(jobs, "launch", side_effect=lambda directory, entry: jobs.read_job(directory)):
                job = jobs.create_job(Path(__file__), "default", Session(root/"chat.json", load=False).snapshot(),
                                      agent="coding", task="Verify the patch", repo=str(repo), provider="test",
                                      model="worker", profiles=str(config), base=jobs.git(repo, "rev-parse", "HEAD").strip(),
                                      github=None, web=False, mcp=[], max_turns=8, keep_awake=False,
                                      resume=False, checks=["bundle exec rspec"])
            directory = jobs.job_directory(job["id"])
            tree = jobs.edit_worktree(directory, job)
            (tree / "change").write_text("fixture patch")
            call = {"tool_calls": [{"id": "check", "function": {"name": "run_check", "arguments": '{"index":1}'}}]}
            blocked = harness.worker_env.EnvironmentBlocked("database_permission", "Needs test DB", authority="isolated_postgres")
            with patch.object(harness, "chat", side_effect=[call]), patch.object(
                    harness.coding_checks, "run_check", side_effect=blocked):
                result = harness.execute_job_stage(directory, job, directory, job)
            self.assertEqual(result["status"], "awaiting_decision")
            self.assertEqual(result["verification"][0]["status"], "environment_blocked")
            self.assertEqual(result["blocker"]["patch_sha256"], jobs.patch_digest((directory/"changes.patch").read_bytes()))
            self.assertFalse(job.get("questions"))

    def test_worker_routes_question_pauses_and_resumes_after_human_reply(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            root = Path(temp)
            config = root / "profiles.json"
            config.write_text(json.dumps({"profiles": {"test": {"model": "worker", "url": "http://localhost"}}}))
            session = Session(root / "source.json", load=False)
            job = jobs.create_job(Path(__file__), "conversation", session.snapshot(), agent="coding",
                                  task="Inspect the release brief.", repo=temp, provider="test", model="worker",
                                  profiles=str(config), orchestrator=["test", "coordinator"],
                                  parent_instructions=["Use blue for the badge."], base=None, github=None,
                                  web=False, mcp=[], max_turns=18, keep_awake=False, checks=[])
            directory = jobs.job_directory(job["id"])
            job = jobs.wait_job(directory, 8)
            self.assertEqual(job["status"], "awaiting_answer", job)
            self.assertEqual(job["questions"][0]["source"], "orchestrator")
            self.assertEqual(job["questions"][0]["answer"], "Use blue for the badge.")
            self.assertIn("release day", job["questions"][1]["text"])
            self.assertIsNotNone(Session(directory / "session.json").pending)
            dependent = jobs.create_job(Path(__file__), "conversation", session.snapshot(), agent="coding",
                                        task="Review the earlier brief.", depends_on=[job["id"]], repo=temp,
                                        provider="test", model="worker", profiles=str(config),
                                        base=None, github=None, web=False, mcp=[], max_turns=18,
                                        keep_awake=False, checks=[])
            child_dir = jobs.job_directory(dependent["id"])
            deadline = time.monotonic() + 5
            while jobs.inspect_job(child_dir)["status"] == "queued" and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(jobs.inspect_job(child_dir)["status"], "waiting_dependencies")
            with self.assertRaisesRegex(ValueError, "not found in this session"):
                jobs.dependency_ids("another-conversation", job["id"])
            with self.assertRaisesRegex(ValueError, "no longer pending"):
                jobs.launch(directory, Path(__file__), resume=True, answer=("q1", "Friday"))
            jobs.launch(directory, Path(__file__), resume=True, answer=("q2", "Friday"))
            job = jobs.wait_job(directory, 8)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["questions"][1]["source"], "user")
            self.assertIn("Friday", job["result"])
            dependent = jobs.wait_job(child_dir, 8)
            self.assertEqual(dependent["status"], "completed", dependent)
            self.assertIn("Reviewed", dependent["result"])

    def test_build_handoff_pins_the_requested_checkout(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            root = Path(temp)
            parent, target = root / "existing-client", root / "new-client"
            parent.mkdir()
            target.mkdir()
            subprocess.run(["git", "init", "-q", str(target)], check=True)
            subprocess.run(["git", "-C", str(target), "-c", "user.name=Test", "-c",
                            "user.email=test@example.org", "commit", "-qm", "Initial", "--allow-empty"], check=True)
            config_path = harness.HERE / "providers.json"
            config = json.loads(config_path.read_text())
            session = Session(root / "parent.json", load=False)
            session.projects[str(parent)] = [str(target)]
            session.workspaces["coding"] = str(parent)
            args = SimpleNamespace(repo=parent, session="parent", profiles=config_path,
                                   max_turns=20, keep_awake=False, web=False, mcp=[], check=[], github=None)
            task = f"Build the new client. Checkout: {target} (initial commit exists)."
            with patch.object(jobs, "launch", side_effect=lambda directory, script: jobs.read_job(directory)):
                with self.assertRaisesRegex(ValueError, "differs from selected project"):
                    harness.queue_job(args, config, session, "coding", task, project=".", edit=False)
                task += "\n" + "Detailed acceptance criteria. " * 180
                job = harness.queue_job(args, config, session, "coding", task, project=str(target), edit=True)
                self.assertEqual(job["workflow_models"]["reviewer"], job["workflow_models"]["coding"])
                session.agent_models["planner"] = {"provider": "openai", "model": "planner-fixture"}
                session.agent_models["reviewer"] = {"provider": "gemini", "model": "reviewer-fixture"}
                mixed = harness.queue_job(args, config, session, "coding", task, project=str(target), edit=True, workflow=True)
                self.assertEqual(mixed["workflow_models"], {
                    "coding": job["workflow_models"]["coding"], "planner": ["openai", "planner-fixture"],
                    "reviewer": ["gemini", "reviewer-fixture"],
                })
                reused = harness.queue_job(args, config, session, "coding", "Implement this and return the patch.",
                                           edit=True, brief_job=job["id"])
                self.assertEqual(reused["repo"], str(target))
                self.assertIn(task.strip(), reused["task"])
                self.assertTrue(job["worktree_bash"])
                args.bash = False
                restricted = harness.queue_job(args, config, session, "coding", task, project=str(target), edit=True)
                self.assertFalse(jobs.receipt(restricted)["bash"])
                session.agent_settings["coding"] = {"tools": ["read_file"]}
                with self.assertRaisesRegex(ValueError, "no enabled editing tool"):
                    harness.queue_job(args, config, session, "coding", task, project=str(target), edit=True)
            receipt = jobs.receipt(job)
            self.assertEqual(receipt["repo"], str(target))
            self.assertEqual(receipt["access_mode"], "edit-worktree")
            self.assertEqual(receipt["base"], jobs.git(target, "rev-parse", "HEAD").strip())
            saved = json.loads((jobs.job_directory(job["id"]) / "session.json").read_text())
            self.assertEqual(saved["workspaces"]["coding"], str(target))
            self.assertEqual(session.workspaces["coding"], str(parent))

    def test_failed_prerequisite_blocks_before_execution(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            prior = jobs.job_directory("a" * 12)
            prior.mkdir(parents=True)
            jobs.save_job(prior, {"id": prior.name, "owner": "chat", "status": "partial"})
            child = jobs.job_directory("b" * 12)
            child.mkdir()
            with self.assertRaisesRegex(ValueError, "is partial"):
                jobs.wait_for_dependencies(child, {"owner": "chat", "depends_on": [prior.name]})

    def test_ungrounded_orchestrator_reply_escalates(self):
        with tempfile.TemporaryDirectory() as d:
            job = dict(repo=d, agent="coding", task="Review the project.", orchestrator=["test", "model"])
            with patch.object(harness, "chat", return_value={"content": '{"quote":"Definitely Friday"}'}):
                with self.assertRaises(jobs.WaitingForAnswer):
                    harness.route_worker_question(Path(d), job, {"profiles": {"test": {}}}, "When is launch?")
            self.assertIsNotNone(jobs.pending_question(jobs.read_job(Path(d))))


if __name__ == "__main__" and sys.argv[1:2] == ["--job-worker"]:
    harness.chat = worker_model
    sys.exit(harness.main())
