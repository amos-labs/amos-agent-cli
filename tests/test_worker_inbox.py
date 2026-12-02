"""Real worker dispatch and the desktop/terminal question contract."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coding_cli
import harness
import jobs
import worker_questions


class InboxTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=tmp))
        self.number = 0

    def worker(self, *, owner="room", assignment="team", shared=True, **fields):
        self.number += 1
        identifier = f"{self.number:012x}"
        directory = jobs.job_directory(identifier)
        directory.mkdir(parents=True)
        jobs.save_job(directory, {"id": identifier, "owner": owner, "assignment": assignment, "agent": "coding",
                                  "task": "Update the contract", "repo": str(directory), "orchestrator": ["test", "test"],
                                  "status": "awaiting_answer", "questions": [
                                     {"id": "q1", "text": "Which wire field name?", "shared": shared}], **fields})
        return identifier

    def test_shared_decision_opens_only_original_linked_staging_job(self):
        from uuid import uuid4
        import continuity_sync as sync
        import conversation_events as events
        from session import state_directory, write_private_json

        base = "https://staging.example"
        self.enterContext(patch.dict(os.environ, AMOS_CONTINUITY_STAGING_ORIGIN=base))
        scope = {"kind": "company", "origin": base, "tenant_id": str(uuid4()), "user_id": str(uuid4())}
        job = self.worker(continuity=scope)
        action = uuid4()
        ledger = jobs.job_directory(job) / "worker-decision-sync.json"
        memberships = state_directory() / "continuity-memberships.json"
        write_private_json(memberships, [scope])
        spec = {"job_id": job, "action_id": str(action), "conversation_id": events.conversation_id(scope)}
        write_private_json(ledger, {"spec": spec, "opened": True})
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(coding_cli.main(["review-decision", "--owner", "room", "--job", job, "--action", action.hex]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"url": base + "/worker-decisions/" + str(action)})
        with self.assertRaises(ValueError):
            worker_questions.decision_review("room", job, uuid4().hex)
        write_private_json(memberships, [])
        with self.assertRaises(ValueError):
            worker_questions.decision_review("room", job, action.hex)
        with self.assertRaises(ValueError):
            sync.platform_origin("https://other.example")

    def test_one_answer_fans_out_after_reopen_and_preserves_scope(self):
        first, second = self.worker(), self.worker()
        other, elsewhere, local = self.worker(owner="other"), self.worker(assignment="other"), self.worker(shared=False)
        self.worker(coding_cli=True)
        self.worker(private=True)
        inbox = worker_questions.inbox()
        self.assertEqual(len(inbox["questions"]), 4)
        def answer(_):
            return worker_questions.submit("room", first, "q1", "rows", Path(__file__))
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(answer, (1, 2)))
        self.assertTrue(all(reply["id"] == first for reply in replies))
        for identifier in (first, second):
            directory = jobs.job_directory(identifier)
            final = jobs.wait_job(directory, 8)
            self.assertEqual(final["status"], "completed", final)
            self.assertEqual((directory / "resumes").read_text(), "1\n")
        inbox = worker_questions.inbox()
        self.assertEqual({q["job"] for q in inbox["questions"]}, {other, elsewhere, local})
        self.assertEqual([(q["job"], q["answer"]) for q in inbox["answers"]], [(first, "rows")])
        identifier = self.worker(questions=[])
        directory = jobs.job_directory(identifier)
        with patch.object(harness, "chat", side_effect=AssertionError("Already decided")):
            answer = harness.route_worker_question(directory, jobs.read_job(directory), {}, "Which wire field name?",
                                                   needs_user=True, shared=True)
        self.assertEqual(answer, "user: rows")
        with self.assertRaisesRegex(ValueError, "different answer"):
            worker_questions.submit("room", second, "q1", "different", Path(__file__))

    def test_retry_after_delivery_process_failed_to_spawn(self):
        identifier = self.worker(shared=False)
        directory = jobs.job_directory(identifier)
        with patch.object(jobs.subprocess, "Popen", side_effect=OSError("spawn failed")):
            with self.assertRaisesRegex(OSError, "spawn failed"):
                worker_questions.submit("room", identifier, "q1", "rows", Path(__file__))
        self.assertEqual(jobs.read_job(directory)["questions"][0]["answer"], "rows")
        worker_questions.inbox(Path(__file__))
        self.assertEqual(jobs.wait_job(directory, 8)["status"], "completed")
        self.assertEqual((directory / "resumes").read_text(), "1\n")

    def test_cancellation_while_outgoing_worker_releases_lock(self):
        identifier = self.worker()
        directory = jobs.job_directory(identifier)
        with (directory / "worker.lock").open("a") as old_worker:
            fcntl.flock(old_worker, fcntl.LOCK_EX)
            result = jobs.cancel_job(directory)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(worker_questions.inbox()["questions"], [])
        with self.assertRaisesRegex(ValueError, "no longer pending"):
            worker_questions.submit("room", identifier, "q1", "rows", Path(__file__))

    def test_reopen_repairs_delivery_to_peer_after_sender_disappears(self):
        first, peer = self.worker(), self.worker()
        with patch.object(worker_questions, "settle_peers", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                worker_questions.submit("room", first, "q1", "rows", Path(__file__))
        self.assertEqual(jobs.read_job(jobs.job_directory(peer))["status"], "awaiting_answer")
        inbox = worker_questions.inbox(Path(__file__))
        self.assertEqual(inbox["questions"], [])
        self.assertEqual(len(inbox["answers"]), 1)
        for identifier in (first, peer):
            directory = jobs.job_directory(identifier)
            self.assertEqual(jobs.wait_job(directory, 8)["status"], "completed")
            self.assertEqual((directory / "resumes").read_text(), "1\n")

    def test_stdin_limits_and_private_jobs(self):
        private = self.worker(private=True)
        args = ["answer", "--owner", "room", "--job", private, "--question", "q1"]
        with patch.object(sys, "stdin", io.StringIO("x" * 5000)), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(coding_cli.main(args), 1)
            self.assertIn("4000", errors.getvalue())
        self.assertEqual(jobs.read_job(jobs.job_directory(private))["status"], "awaiting_answer")
        with patch.object(sys, "stdin", io.StringIO("secret")), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(coding_cli.main(args), 1)
            self.assertNotIn("secret", errors.getvalue())
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(coding_cli.main(["inbox"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"questions": [], "answers": []})


if __name__ == "__main__" and sys.argv[1:2] == ["--job-worker"]:
    def finish(directory, job):
        with (directory / "resumes").open("a") as out:
            out.write("1\n")
        return {"status": "completed", "result": "done"}
    jobs.run_worker(jobs.job_directory(sys.argv[2]), int(sys.argv[3]), finish)
