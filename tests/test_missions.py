import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import harness
import coach
from mission_preview import replacement_preview

ROOT = Path(__file__).resolve().parents[1]


class MissionTests(unittest.TestCase):
    def test_preview_reads_platform_state_and_requires_complete_inventory(self):
        def row(identifier, project, status):
            return dict(mission_id=identifier, project_id=project, objective="Renew", status=status)
        rows = [row("a", "p", "running"), row("b", "p", "completed"), row("c", "q", "running"),
                row("d", None, "running"), row("e", "p", "running")]

        def preview(rows):
            client = Mock()
            inventory = {"missions": rows, "count": len(rows)}
            client.call.return_value = json.dumps({"content": [{"type": "text", "text": json.dumps(inventory)}]})
            result = replacement_preview(client, "p", "Renew", ["running"], ["e"])
            client.call.assert_called_once_with("list_missions", {})
            return json.loads(result)

        self.assertEqual(preview(rows), {"stop": ["a"], "retain": ["b", "c", "e"], "unresolved_ids": ["d"]})
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            preview(rows * 20)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            preview(rows * 2)

    def test_coach_refuses_incomplete_brief(self):
        with self.assertRaisesRegex(ValueError, "four"):
            coach.consult("sol", {"goal": "look into this"})

    def test_long_worker_keeps_milestone_after_history_is_trimmed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            session = harness.Session(root / "session.json")
            session.mode = "coding"
            session.start(root, "Read the color samples and summarize.")
            args = argparse.Namespace(agent="coding", repo=root, provider="test", model="qwen", background=True,
                                      long_mission=True, task=session.pending["task"], max_turns=30,
                                      thinking=False, check=[], github=None, bash=False, mcp=[], web=False)
            config = {"mcp": {}, "profiles": {"test": {"history_chars": 7500}}}
            count = 0

            def chat(profile, model, messages, tools, display):
                nonlocal count
                count += 1
                if count == 1:
                    name, fields = "checkpoint_mission", {"progress": "Verified the inventory.", "next_step": "Read colors."}
                elif count <= 25:
                    path = root / f"sample-{count}"
                    path.write_text(f"color sample {count} " * 70)
                    name, fields = "read_file", {"path": path.name, "start_line": 1, "line_count": 1}
                else:
                    self.assertNotIn("color sample 2 ", str(messages))
                    self.assertIn("color sample 25 ", str(messages))
                    self.assertIn("Verified the inventory.", str(messages))
                    return {"content": "Finished reading all samples."}
                return {"tool_calls": [{"id": str(count), "function": {"name": name, "arguments": json.dumps(fields)}}]}

            report = {}
            with patch.object(harness, "chat", chat), contextlib.redirect_stderr(io.StringIO()):
                code = harness.run_task(args, config, session.history, session, report=report)
            self.assertEqual((code, count, session.pending), (0, 26, None))
            self.assertEqual(report["answer"], "Finished reading all samples.")

    def test_foreground_task_edits_and_checks_two_checkouts(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            primary, client = base / "api", base / "client"
            for repo in (primary, client):
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                (repo / "version").write_text("v1\n")
                subprocess.run(["git", "add", "version"], cwd=repo, check=True)
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org",
                                "commit", "-qm", "initial"], cwd=repo, check=True)
            session = harness.Session(base / "session.json")
            harness.attach_project(session, primary, client)
            session.start(primary, "Upgrade both projects and check their versions.")
            args = argparse.Namespace(agent="coding", repo=primary, provider="test", model="qwen",
                                      task=session.pending["task"], max_turns=180, thinking=False, verification="off",
                                      check=["cmp version ../client/version"], github=None, bash=False,
                                      mcp=[], web=False)
            steps = iter([
                ("apply_edit", dict(path="version", old="v1", new="v2")),
                ("checkpoint_mission", dict(progress="API upgraded", next_step="Update client")),
                ("apply_edit", dict(path=str(client / "version"), old="v1", new="v2")),
                ("diff", dict(path=str(client / "version"))),
                ("run_check", dict(index=1)),
            ])

            def chat(profile, model, messages, tools, display):
                self.assertIn(str(client), messages[0]["content"])
                step = next(steps, None)
                if not step:
                    self.assertIn("+v2", str(messages))
                    self.assertIn("Check 1 exited 0", messages[-1]["content"])
                    self.assertIn("API upgraded", str(messages))
                    return {"content": "Both projects now use v2."}
                name, fields = step
                return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(fields)}}]}

            with patch.object(harness, "chat", chat), contextlib.redirect_stderr(io.StringIO()):
                result = harness.run_task(args, {"profiles": {"test": {}}}, [], session, report={})
            self.assertEqual(result, 0)
            self.assertEqual([(p / "version").read_text() for p in (primary, client)], ["v2\n"] * 2)
            self.assertIsNone(session.pending)

    def test_steer_blocked_inference_stop_resume_in_same_job(self):
        # The CLI runs normally on pipes. Its detached worker opens a real HTTP
        # connection, allowing the test to hold a generation open until steered.
        requests = queue.Queue()
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.put(body)
                if not release.wait(12):
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"choices":[{"message":{"content":"Blue confirmed."},"finish_reason":"stop"}]}')
                except (ConnectionResetError, BrokenPipeError):
                    pass

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                path = Path(temp)
                config = path / "providers.json"
                url = f"http://127.0.0.1:{server.server_port}/v1"
                config.write_text(json.dumps({"base_model": {"provider": "amos-local"}, "mcp": {},
                                              "profiles": {"amos-local": {"url": url, "model": "test-qwen"}}}))
                env = dict(os.environ, XDG_STATE_HOME=temp, XDG_CONFIG_HOME=temp)
                command = [sys.executable, str(ROOT / "harness.py"), "--profiles", str(config),
                           "--repo", temp, "--session", "example", "--no-keep-awake"]
                with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, text=True) as cli:
                    def send(line):
                        cli.stdin.write(line + "\n")
                        cli.stdin.flush()

                    def wait_state(state):
                        limit = time.monotonic() + 6
                        while time.monotonic() < limit:
                            job = json.loads(jobfile.read_text())
                            if job["status"] == state:
                                return job
                            time.sleep(.03)
                        self.fail(f"Job stayed {job['status']}: {job.get('detail')}")

                    try:
                        send("/jobs mission local coding Summarize the colors.")
                        requests.get(timeout=8)
                        jobfile, = path.glob("coding-harness/jobs/*/job.json")
                        identifier = jobfile.parent.name
                        send("/steer Use blue only.")
                        revised = requests.get(timeout=5)
                        self.assertIn("Use blue only.", revised["messages"][-1]["content"])
                        send("/stop")
                        wait_state("cancelled")
                        checkpoint = json.loads((jobfile.parent / "session.json").read_text())["pending"]
                        self.assertEqual(checkpoint["guidance_count"], 1)
                        self.assertEqual(checkpoint["task"].count("Use blue only."), 1)
                        release.set()
                        send(f"/jobs resume {identifier}")
                        resumed = requests.get(timeout=5)
                        self.assertIn("Use blue only.", resumed["messages"][-1]["content"])
                        finished = wait_state("completed")
                        self.assertEqual((finished["provider"], finished["max_turns"]), ("amos-local", 180))
                        self.assertIn("Blue confirmed.", finished["result"])
                    finally:
                        if cli.poll() is None:
                            send("/quit")
                            cli.wait(timeout=4)
            finally:
                release.set()
                server.shutdown()


if __name__ == "__main__":
    unittest.main()
