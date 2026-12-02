"""Workstation half of the platform's continuity_workstation_handoff loopback test."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import continuity_sync as sync
import conversation_events as events
import jobs

REVISION = "Add a short risks section to that draft."
DRAFT = "Draft for Tuesday.\n\nRisks: The customer may need another review."


def run(root):
    state = root / "state"
    repo = root / "work"
    repo.mkdir()
    os.environ.update(AMOS_STATE_DIR=str(state), XDG_CONFIG_HOME=str(root),
                      XDG_STATE_HOME=str(root), AMOS_CONTINUITY_DEV_TOKEN=os.environ["HANDOFF_TEST_TOKEN"])
    scope = sync.connect(os.environ["HANDOFF_TEST_ORIGIN"])
    with events.database(scope) as db:
        first = events.event_for(db, scope, "desk", "user", "Prepare a handoff draft for Friday.")
        events.put(db, first, pending=True)
        corrected = events.event_for(db, scope, "desk", "user", "Change Friday to Tuesday. Keep it a draft.")
        events.put(db, corrected | {"supersedes": first["event_id"]}, pending=True)
    (repo / "draft.md").write_text("Draft for Tuesday.\n")
    for args in (["init", "-q"], ["add", "draft.md"], ["-c", "user.name=Handoff test",
                 "-c", "user.email=test@example.test", "commit", "-qm", "Tuesday draft"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    release = threading.Event()
    saw_revision = threading.Event()

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = body["messages"]
            if not saw_revision.is_set() and REVISION not in str(messages) and not release.wait(45):
                return
            reply = {"content": "The Tuesday draft has the requested risks section."}
            if REVISION in str(messages) and not saw_revision.is_set():
                saw_revision.set()
                reply = {"content": "", "tool_calls": [{"id": "edit", "type": "function",
                         "function": {"name": "apply_edit", "arguments": json.dumps(
                             {"path": "draft.md", "old": "Draft for Tuesday.", "new": DRAFT})}}]}
            response = json.dumps({"choices": [{"message": reply,
                                  "finish_reason": "tool_calls" if "tool_calls" in reply else "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            try:
                self.wfile.write(response)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config = root / "providers.json"
        config.write_text(json.dumps({"base_model": {"provider": "amos-local"}, "mcp": {},
             "profiles": {"amos-local": {"url": f"http://127.0.0.1:{server.server_port}/v1", "model": "scripted"}}}))
        with subprocess.Popen([sys.executable, str(ROOT / "harness.py"), "--profiles", str(config),
               "--repo", str(repo), "--session", "handoff", "--no-keep-awake"],
               cwd=root, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True) as cli:
            directory = None
            try:
                cli.stdin.write("/continuity company\n/jobs edit Keep the Tuesday handoff as a draft in draft.md.\n")
                cli.stdin.flush()
                deadline = time.monotonic() + 50
                while time.monotonic() < deadline:
                    sync.cycle_scope(scope)
                    paths = list((state / "jobs").glob("*/job.json"))
                    if paths:
                        assert len(paths) == 1
                        directory = paths[0].parent
                        assert jobs.read_job(directory)["repo"] == str(repo)
                        draft = directory / "worktree" / "draft.md"
                        with events.database(scope) as db:
                            count = db.execute("SELECT count(*) FROM events WHERE json_extract(event,'$.text')=?",
                                               (REVISION,)).fetchone()[0]
                            replies = db.execute("SELECT count(*) FROM events WHERE json_extract(event,'$.text')=?",
                                                 ("Queued your revision for the workstation.",)).fetchone()[0]
                        if draft.exists() and draft.read_text().strip() == DRAFT and count == replies == 1:
                            assert jobs.guidance(directory) == [REVISION] and saw_revision.is_set()
                            return
                    time.sleep(.1)
                raise AssertionError(f"Handoff did not finish: {jobs.read_job(directory) if directory else 'no worker'}")
            finally:
                release.set()
                if directory:
                    jobs.cancel_job(directory)
                cli.terminate()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))
