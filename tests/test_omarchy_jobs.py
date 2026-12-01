"""Check the chat and detached worker together with an offline provider."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harness
import jobs


def worker_chat(profile, model, messages, tools, display):
    directory = Path(os.environ["XDG_STATE_HOME"])
    names = [tool["function"]["name"] for tool in tools]
    (directory / "worker-ready").write_text(json.dumps(names))
    deadline = time.monotonic() + 8
    while not (directory / "release").exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("The conversation did not return while the worker was running")
        time.sleep(.025)
    return {"content": "Worker completed the inspection."}


class OmarchyJobsTest(unittest.TestCase):
    def test_worker_runs_independently_and_returns_its_own_result(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
            root = Path(temp)
            turns = []

            def chat(profile, model, messages, tools, display):
                turns.append(messages[-1]["content"])
                if len(turns) == 1:
                    return {"tool_calls": [{"id": "assign", "function": {"name": "delegate_agent",
                            "arguments": json.dumps({"agent": "omarchy", "task": "Inspect Bluetooth"})}}]}
                self.assertIn("Second question", turns[-1])
                deadline = time.monotonic() + 5
                while not (root / "worker-ready").exists() and time.monotonic() < deadline:
                    time.sleep(.025)
                names = json.loads((root / "worker-ready").read_text())
                self.assertIn("omarchy_bluetooth_status", names)
                self.assertNotIn("bash", names)
                self.assertNotIn("apply_edit", names)
                self.assertNotIn("omarchy_window", names)
                self.assertEqual(jobs.list_jobs("default")[0]["status"], "running")
                return {"content": "Second question answered."}

            # Use the real detached launcher with a scripted model in the worker.
            launch = jobs.launch
            with (
                patch.object(jobs, "launch", lambda directory, entry: launch(directory, Path(__file__).resolve())),
                patch.object(harness, "chat", chat),
                patch.object(sys, "argv", ["agent", "--repo", temp, "--no-keep-awake"]),
                patch.object(sys, "stdin", io.StringIO("Please assign Omarchy an inspection\nSecond question\n/exit\n")),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                try:
                    self.assertEqual(harness.main(), 0)
                finally:
                    (root / "release").touch()
            job, = jobs.list_jobs("default")
            self.assertIn("Assigned Omarchy job " + job["id"], output.getvalue())
            self.assertIn("Second question answered.", output.getvalue())
            job = jobs.wait_job(jobs.job_directory(job["id"]), 5)
            self.assertEqual(job["status"], "completed", job)
            self.assertEqual(job["result"], "Worker completed the inspection.")
            self.assertEqual(len(turns), 2)


if __name__ == "__main__" and sys.argv[1:2] == ["--job-worker"]:
    harness.chat = worker_chat
    sys.exit(harness.main())
