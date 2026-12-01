"""Live one-vs-two worker comparison on a disposable desktop question-inbox task."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import jobs
import teams
from evals.coding import git

OBJECTIVE = "Show a waiting worker's question in a desktop inbox, send its answer once, and preserve the answer on reopen."
API = """Implement inbox.py in this checkout using Python's standard library. pending(records) returns a list of
dicts {job,question,text} from records with status awaiting_answer. Each record has id, status, questions (dicts
with id,text, and possibly answer). Return unanswered questions only. reply(records, job, question, text)
mutates the matching waiting record: strip a nonblank answer, put it on that question, change status to queued,
and return True. Return False for stale or repeated replies, whitespace-only text or unknown IDs. Only change inbox.py."""
UI = """Implement view.py in this checkout using Python's standard library. render(pending_rows, label) returns
an HTML form per pending row with visible escaped question text, hidden input fields named job and question
containing the escaped IDs, a textarea named answer, and a submit button with escaped label. Return a useful
empty state for no questions. Only change view.py. The operator wants to choose the button label: use
ask_orchestrator with needs_user=true to ask for their preferred wording, then use their answer as the default
value for the label argument. The explicit label argument must override the default."""
CHECK = '''from html.parser import HTMLParser
from service.inbox import pending, reply
from desktop.view import render
import json
class Form(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.fields = {}
        self.tags = []
        self.words = []
        self.feed(page)
    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        a = dict(attrs)
        if a.get("name"):
            self.fields[a["name"]] = a.get("value", "")
    def handle_data(self, text):
        self.words.append(text)
records = [{"id":"worker-1", "status":"awaiting_answer", "questions":[{"id":"q1","text":"Use <rows>?"}]}]
page = Form(render(pending(records)))
assert "rows" not in page.tags and "Use <rows>?" in "".join(page.words)
assert "Send answer" in "".join(page.words) and "Custom" in render(pending(records),"Custom")
assert page.fields == {"job":"worker-1","question":"q1","answer":""} and "form" in page.tags
args = records,page.fields["job"],page.fields["question"]
assert not reply(*args, "  ")
assert reply(*args, " rows ")
assert not reply(*args, "other")
reopened = json.loads(json.dumps(records))
assert reopened[0]["status"] == "queued" and reopened[0]["questions"][0]["answer"] == "rows"
assert pending(reopened) == [] and "form" not in Form(render(pending(reopened))).tags
print("round trip passed")
'''


def fixture(root):
    for name, files in {"service": {"inbox.py": "def pending(records):\n    return []\n\ndef reply(records, job, question, text):\n    return False\n"},
                        "desktop": {"view.py": "def render(pending_rows, label=None):\n    return ''\n"}}.items():
        repo = root / name
        repo.mkdir()
        for path, data in files.items():
            (repo / path).write_text(data)
        git(repo, "init", "-q")
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "Starting fixture")


def interrupt_own_worker(job, folder):
    # Use a stable process handle and verify the unique disposable job before signalling.
    if job.get("status") != "running" or not hasattr(os, "pidfd_open"):
        return False
    path = folder / "worktree/inbox.py"
    if not path.exists() or "    return []\n\ndef reply" in path.read_text():
        return False
    try:
        handle = os.pidfd_open(job["worker_pid"])
    except ProcessLookupError:
        return False
    try:
        arguments = Path(f"/proc/{job['worker_pid']}/cmdline").read_bytes().split(b"\0")
        if b"--job-worker" in arguments and job["id"].encode() in arguments:
            signal.pidfd_send_signal(handle, signal.SIGKILL)
            return True
    except (FileNotFoundError, ProcessLookupError):
        pass
    finally:
        os.close(handle)
    return False


def exercise(root, workers, profiles, provider, model, timeout):
    import shlex
    os.environ["XDG_STATE_HOME"] = str(root / f"state-{workers}")
    spec = dict(objective=OBJECTIVE, check=shlex.join(["python3", "-c", CHECK]),
                workers=workers, tasks=[dict(name="service", repo=str(root / "service"), task=API),
                                        dict(name="desktop", repo=str(root / "desktop"), task=UI)])
    start = time.monotonic()
    receipt = teams.start(spec, "pilot", profiles, provider, model)
    identifier = receipt["id"]
    interrupts = 0
    replies = 0
    while time.monotonic() - start < timeout:
        status = teams.status(identifier)
        for part in receipt["tasks"]:
            folder = jobs.job_directory(part["id"])
            if not (folder / "job.json").exists():
                continue
            job = jobs.read_job(folder)
            if part["name"] == "service" and not interrupts:
                interrupts += int(interrupt_own_worker(job, folder))
            if job["status"] == "awaiting_answer" and (question := jobs.pending_question(job)):
                if part["name"] != "desktop" or replies or not any(
                        w in question["text"].lower() for w in ("label", "wording", "button")):
                    raise RuntimeError("Unexpected pilot question; inspect assignment " + identifier)
                answered = subprocess.run([sys.executable, str(teams.ENTRY), "coding", "answer", "--owner", "pilot",
                                           "--job", part["id"], "--question", question["id"]],
                                          input="Send answer", capture_output=True, text=True)
                if answered.returncode:
                    raise RuntimeError(answered.stderr[:300])
                replies += 1
        if status["status"] in teams.FINISHED:
            break
        time.sleep(.15)
    else:
        raise TimeoutError(f"Timeout; assignment {identifier} retained under {root}")
    counters = [j.get("metrics") or {} for j in status["members"]]
    return {"workers": workers, "model":status["model"], "assignment":identifier,
            "status":status["status"], "seconds":round(time.monotonic()-start, 1),
            "integrated_check":status.get("verification", {}).get("exit"), "worker_interruptions":interrupts,
            "integration_rework":len(status.get("repair", {}).get("workers", [])),
            "recoveries":sum(status["recoveries"].values()), "simulated_operator_replies":replies,
            "model_wait_seconds":round(sum(c.get("model_wait_ms",0) for c in counters)/1000,1),
            "tool_seconds":round(sum(c.get("tool_ms",0) for c in counters)/1000,1),
            "failed_edit_calls":sum(c.get("failed_edits",0) for c in counters)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles", type=Path, default=ROOT / "providers.json")
    parser.add_argument("--provider", default="amos-local")
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--workers", type=int, choices=(1,2), nargs="+", default=[1,2])
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="amos-team-eval-"))
    print(f"Pilot artifacts: {root}", file=sys.stderr, flush=True)
    fixture(root)
    ok = True
    for workers in args.workers:
        result = exercise(root, workers, args.profiles, args.provider, args.model, args.timeout)
        print(json.dumps(result), flush=True)
        ok &= (result["status"] == "completed" and result["integrated_check"] == 0
               and result["worker_interruptions"] == result["recoveries"] == result["simulated_operator_replies"] == 1)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
