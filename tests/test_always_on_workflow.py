"""Drive the local UI protocol while real workers edit and verify two checkouts."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import jobs
import persistent_terminal
from evals.coding import CASES, make_fixture

ROOT = Path(__file__).resolve().parents[1]


def wait_for(read):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if value := read():
            return value
        time.sleep(.05)
    raise AssertionError("Timed out waiting for the workflow transition")


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request["messages"]
        task = next(msg["content"] for msg in messages if msg["role"] == "user")
        if any(t["function"]["name"] == "review_diff" for t in request.get("tools", [])):
            response = ({"content": "APPROVE\nReviewed contract."} if any(m["role"] == "tool" for m in messages)
                        else self.call("review_diff"))
        elif any(m["role"] == "tool" and "Edited " in str(m["content"]) for m in messages):
            response = {"content": "The requested contract change is ready for verification."}
        elif "Completed prerequisite" in task:
            response = self.call("apply_edit", path="view.py", old="['items']", new="['rows']")
        elif "user: rows" in task:
            response = self.call("apply_edit", path="contract.py", old="'items':", new="'rows':")
        else:
            self.server.in_progress.set()
            self.server.client_closed.wait(timeout=6)
            response = self.call("ask_orchestrator", question="Which field name should the client use?", needs_user=True)
        body = json.dumps({"choices": [{"message": response}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def call(self, name, **args):
        return {"tool_calls": [{"id": name, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]}


@unittest.skipUnless(shutil.which("tmux") and (shutil.which("bwrap") or sys.platform == "darwin"),
                     "requires tmux and the platform check sandbox")
class AlwaysOnWorkflowTest(unittest.TestCase):
    def test_parent_wakes_after_edit_and_integrates_verified_patch(self):
        release = threading.Event()
        integrated = threading.Event()

        class FollowModel(Model):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                messages = request["messages"]
                tools = [t["function"]["name"] for t in request.get("tools", ())]
                if "use_workspace" in tools or "start_job" in tools:
                    latest = next(m["content"] for m in reversed(messages) if m["role"] == "user")
                    if "where is the coding job" in latest and any('"assignment"' in str(m.get("content")) for m in messages):
                        reply = {"content": "The worker is still editing."}
                    elif "What should we call the demo?" in latest:
                        reply = {"content": "Call it Springboard."}
                    elif "Remind me of that name" in latest and any(
                        m["role"] == "assistant" and "Springboard" in str(m["content"]) for m in messages
                    ):
                        reply = {"content": "We chose Springboard."}
                    elif "Returned coding work" not in str(messages):
                        reply = self.call("start_job", agent="coding", project=".", edit=True,
                                          task="Change items to rows in contract.py.",
                                          verification_commands=["grep -q rows contract.py"])
                    elif not any(m["role"] == "tool" and "Bash exit 0" in str(m["content"]) for m in messages):
                        job, = jobs.list_jobs("follow")
                        reply = self.call("bash", command="git apply " + shlex.quote(job["patch"])
                                          + " && grep -q rows contract.py")
                    else:
                        integrated.set()
                        reply = {"content": "Integrated the verified worker patch."}
                elif "review_diff" in tools:
                    reply = ({"content": "APPROVE\nReviewed contract."} if any(m["role"] == "tool" for m in messages)
                             else self.call("review_diff"))
                elif any(m["role"] == "tool" and "Edited " in str(m["content"]) for m in messages):
                    reply = {"content": "Changed contract.py."}
                else:
                    release.wait(30)
                    reply = self.call("apply_edit", path="contract.py", old="'items':", new="'rows':")
                data = json.dumps({"choices": [{"message": reply}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            root = Path(temp)
            make_fixture(root, CASES["two-checkouts"])
            with ThreadingHTTPServer(("127.0.0.1", 0), FollowModel) as model:
                threading.Thread(target=model.serve_forever, daemon=True).start()
                config = root / "profiles.json"
                config.write_text(json.dumps({"profiles": {"local": {
                    "model": "fixture", "url": f"http://127.0.0.1:{model.server_port}/v1"}}}))
                server = persistent_terminal.server()
                control = subprocess.Popen([sys.executable, str(ROOT / "harness.py"), "--session-control",
                                            "--session", "follow", "--agent", "orchestrator", "--repo", str(root / "api"),
                                            "--profiles", str(config), "--no-keep-awake", "--verification", "off"],
                                           stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                def screen():
                    return subprocess.run([*server, "capture-pane", "-p"], capture_output=True).stdout
                def send(*keys):
                    subprocess.run([*server, "send-keys", *keys], check=True)
                try:
                    wait_for(lambda: b"fixture" in screen())
                    send("-l", "Delegate and integrate the contract edit.")
                    send("Enter")
                    wait_for(lambda: b"Waiting for coding job" in screen())
                    send("-l", "ok....where is the coding job at at this point?")
                    send("Enter")
                    try:
                        wait_for(lambda: b"The worker is still editing." in screen())
                    except AssertionError as error:
                        self.fail(f"{error}\n{screen().decode(errors='replace')}")
                    send("-l", "What should we call the demo?")
                    send("Enter")
                    wait_for(lambda: b"Call it Springboard." in screen())
                    send("-l", "Remind me of that name")
                    send("Enter")
                    wait_for(lambda: b"We chose Springboard." in screen())
                    send("-l", "draft")
                    wait_for(lambda: b"draft" in screen())
                    release.set()
                    job, = jobs.list_jobs("follow")
                    final = jobs.wait_job(jobs.job_directory(job["id"]), 10)
                    self.assertEqual(final["status"], "completed", final)
                    self.assertEqual(final["verification"][0]["exit_code"], 0)
                    self.assertFalse(integrated.wait(2.3))
                    self.assertIn(b"draft", screen())
                    send("C-u")
                    self.assertTrue(integrated.wait(10), screen())
                    self.assertIn("'rows':", (root / "api/contract.py").read_text())
                    self.assertEqual(len(jobs.list_jobs("follow")), 1)
                finally:
                    release.set()
                    subprocess.run([*server, "kill-server"], capture_output=True)
                    control.stdin.close()
                    control.wait(timeout=5)
                    model.shutdown()

    def test_reconnect_answer_and_verify_dependent_patches(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, XDG_STATE_HOME=temp):
            root = Path(temp)
            make_fixture(root, CASES["two-checkouts"])
            api, client = root / "api", root / "client"
            model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
            model.in_progress = threading.Event()
            model.client_closed = threading.Event()
            thread = threading.Thread(target=model.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(model.server_close)
            self.addCleanup(model.shutdown)
            config = root / "models.json"
            config.write_text(json.dumps({"profiles": {"local": {
                "model": "fixture", "url": f"http://127.0.0.1:{model.server_port}/v1"}}}))
            server = persistent_terminal.server()
            def connect():
                return subprocess.Popen([sys.executable, str(ROOT / "harness.py"), "--session-control",
                                         "--session", "workflow", "--profiles", str(config), "--repo", str(api),
                                         "--add-repo", str(client), "--no-keep-awake",
                                         "--check", "grep -q rows contract.py"],
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            def screen():
                return subprocess.run([*server, "capture-pane", "-p"], capture_output=True).stdout
            def send(line):
                subprocess.run([*server, "send-keys", "-l", line], check=True)
                subprocess.run([*server, "send-keys", "Enter"], check=True)
            def find_job(task):
                return next((j for j in jobs.list_jobs("workflow") if task in j["task"]), None)

            control = connect()
            try:
                wait_for(lambda: b"fixture" in screen())
                send("/cd " + str(client))
                wait_for(lambda: ("fixture · " + str(client)).encode() in screen())
                send("/check grep -q rows view.py")
                wait_for(lambda: b"Approved check" in screen())
                send("/cd " + str(api))
                send("/jobs edit Upgrade the API contract")
                api_job = wait_for(lambda: find_job("Upgrade the API"))
                self.assertTrue(model.in_progress.wait(5))
                send(f"/jobs edit --after {api_job['id']} --project {client} Update the client consumer")
                ui_job = wait_for(lambda: find_job("Update the client"))
                control.stdin.close()
                control.wait(timeout=5)
                model.client_closed.set()
                pending = jobs.wait_job(jobs.job_directory(api_job["id"]), 10)
                self.assertEqual(pending["status"], "awaiting_answer", pending)
                control = connect()
                wait_for(lambda: b"/jobs answer" in screen())
                send(f"/jobs answer {api_job['id']} q1 rows")
                wait_for(lambda: jobs.read_job(jobs.job_directory(api_job["id"]))["status"] != "awaiting_answer")
                for identifier in (api_job["id"], ui_job["id"]):
                    directory = jobs.job_directory(identifier)
                    final = jobs.wait_job(directory, 10)
                    self.assertEqual(final["status"], "completed", final)
                    self.assertEqual(final["verification"][0]["status"], "passed")
                    self.assertIn("rows", (directory / "changes.patch").read_text())
                self.assertEqual(len(jobs.read_job(jobs.job_directory(api_job["id"]))["questions"]), 1)
            finally:
                model.client_closed.set()
                subprocess.run([*server, "kill-server"], capture_output=True)
                if not control.stdin.closed:
                    control.stdin.close()
                control.wait(timeout=5)
