"""Prepare and verify the physical cross-device pilot. See docs/physical-handoff-pilot.md."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from time import time

CLI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLI))
import conversation_events
import continuity_sync
import jobs
from state_paths import state_directory

CHECK = "python3 check_draft.py"
WORDS = "amber birch cedar copper coral fern frost ivory maple moss olive pearl pine river silver spruce willow".split()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def read(path):
    return json.loads(path.read_text())


def require(ok, message):
    if not ok:
        raise ValueError(message)


def prepare(parent, phone):
    parent.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="amos-handoff-", dir=parent)).resolve()
    repo = run / "project"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "draft.md").write_text("# Handoff draft\n\nStatus: DRAFT\nDeadline: unspecified\n")
    # This approved worker check contains none of the cross-device answers.
    (repo / "check_draft.py").write_text(
        'from pathlib import Path\nimport sys\n\ntext = Path("draft.md").read_text().casefold()\n'
        'needed = ("status: draft", "deadline:", "risks", "next step")\n'
        'if "unspecified" in text or any(s not in text for s in needed):\n'
        '    sys.exit("The draft needs a deadline, risks and next step.")\n'
        'print("Draft structure passed.")\n')
    git(repo, "add", "--", "draft.md", "check_draft.py")
    git(repo, "-c", "user.name=AMOS Pilot", "-c", "user.email=pilot@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Disposable handoff fixture")
    words = secrets.SystemRandom().sample(WORDS, 6)
    case = dict(created=int(time()), tag=run.name.removeprefix("amos-handoff-"),
                desk=" ".join(words[:2]), mac=" ".join(words[2:4]), final=" ".join(words[4:]),
                phone=phone, base=git(repo, "rev-parse", "HEAD"))
    (run / "case.json").write_text(json.dumps(case, indent=2) + "\n")
    (run / "RUN.md").write_text(cue_sheet(run, case))
    print(run)


def cue_sheet(run, c):
    final_device = "iPhone on cellular" if c["phone"] else "Mac after reopening AMOS"
    helper = "python3 " + shlex.quote(str(Path(__file__).resolve()))
    folder = shlex.quote(str(run))
    return f"""# Physical handoff run {c['tag']}

Keep this sheet on the workstation. Copy one prompt at a time. Let each conversation
turn finish. The private review phrase and both revision phrases are outside the worker repo.

## 1. Omarchy → terminal

Open the cockpit and continue in the terminal. Link the chosen test origin, select
the company conversation, then enter these separately:

    /repo {run / 'project'}
    /pwd
    /check {CHECK}

    For pilot {c['tag']}, remember that my handoff draft is due Friday. My private review phrase is {c['desk']}. Keep that phrase out of the draft. Just acknowledge this; I'll start the worker separately.

    Correction for pilot {c['tag']}: the deadline is Tuesday. Keep it a draft. Nobody should send or publish it.

    /jobs edit For pilot {c['tag']}, update only draft.md with the corrected deadline. Keep the literal lines "Status: DRAFT" and "Deadline: Tuesday". Use Markdown headings "## Risks" and "## Next step" for the incoming changes. Two further revisions will arrive while you work. Until I say "finish the draft", keep this editing job running. Between revisions use bash to run python3 -c "import time; time.sleep(20)" and check incoming guidance. Spend at most ten minutes waiting. Apply each revision once. Finish with the approved check. No commits or publishing.

In a second ordinary shell, replace JOB_ID below with the ID just returned.
Bind while the job still accepts guidance. Wait one sync cycle and retry if needed.

    {helper} bind {folder} JOB_ID

Record the ID privately. Close or detach only the terminal client. Leave the
workstation awake. Reattach using the cockpit, check /jobs JOB_ID, then leave
the terminal again. The original ID and the draft must survive.

## 2. Terminal → Mac Desktop

Open **Continue company conversation** on the same origin, operator and company.
Ask without showing this sheet or giving a recap:

    Where were we? What's still running, when is it due, and what was my private review phrase?

Record the first useful reply and elapsed time. Expect Tuesday, draft-only,
the private phrase and the original live job. Compare the Workstation jobs
panel with your recorded job. Now type:

    Add a Risks section to that draft with the exact words "{c['mac']}" as the risk label. Keep the same job running; one more instruction is coming.

Close and reopen the Mac app. Rejoin the company stream and confirm that the
revision and its acknowledgement each appear once. Wait for the workstation
receipt before sending the final instruction:

    {helper} received {folder}

## 3. Continue on {final_device}

{"In a parked car, turn Wi-Fi off. Open the Continuity-enabled iPhone build, select the same company stream and use ordinary conversation voice." if c["phone"] else "Use the reopened company conversation on the Mac. This run measures desktop continuity only."}

    What's the latest change I asked for, when is it due, and is the same worker still going?

Expect the risk label, the corrected deadline and current status. Give the final
instruction {"by voice" if c["phone"] else "by typing"}:

    Add a Next step section with the exact words "{c['final']}" as its label. Finish the draft now and keep it unpublished.

After the app has accepted the turn, briefly disconnect and reconnect that
client; reopen the same stream without resending. Record what reappears.
If delivery was ambiguous, inspect the transcript and worker receipts first.

## 4. Return to Omarchy

Reopen the company terminal from the cockpit. Ask:

    What changed while I was away? Show me the original job's result and check.

    /jobs JOB_ID
    /jobs diff JOB_ID

In the second shell verify the actual worker, saved patch, scoped journal,
distinct installations, guidance IDs, and approved check:

    {helper} verify {folder}

Record results below. Keep this directory until you've reviewed any failure.

| Observation | Actual |
|---|---|
| Date, origin, test company, CLI/platform SHAs, Desktop and Companion builds | |
| Orchestrator provider/model and worker provider/model | |
| Original job ID, shared conversation ID, base and patch digest | |
| Omarchy → terminal reattached to original job | |
| Mac blind answer verbatim and time to first useful answer | |
| Mac reconnect retained one revision and one acknowledgement | |
| Final device, blind answer, latency, and any unexpected prompt/tap | |
| Final disconnect/rejoin retained one turn and one acknowledgement | |
| Return-to-desk answer matched the worker file and original job | |
| Machine verification and any first failing step | |
| Approval, decline and stale/offline decision receipts (separate scenario) | |
| Desktop handoff / cellular voice / approval: PASS, FAIL, or NOT RUN for each | |
"""


def job_scope(run, jid):
    case = read(run / "case.json")
    repo = run / "project"
    directory = jobs.job_directory(jid)
    job = jobs.read_job(directory)
    require(Path(job["repo"]).resolve() == repo and job.get("base") == case["base"],
            "The job must be an edit of this exact pilot checkout and base.")
    scope = job.get("continuity") or {}
    require(scope.get("kind") == "company" and scope.get("origin") and scope.get("tenant_id")
            and scope.get("user_id"), "The worker must be linked to the test company conversation.")
    duplicates = [p.parent.name for p in directory.parent.glob("*/job.json")
                  if read(p).get("repo") == str(repo)]
    require(duplicates == [jid], "Expected exactly one job for this disposable repo: " + str(duplicates))
    return case, directory, job, scope


def journal(scope, *, after=0, since=0):
    conv = conversation_events.conversation_id(scope)
    path = state_directory() / "continuity" / (conv + ".sqlite3")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        meta = dict(db.execute("SELECT k,v FROM meta WHERE k IN ('device','work','unavailable')"))
        require(not meta.get("unavailable"), "Company journal is unavailable: " + str(meta.get("unavailable")))
        return conv, meta, [(seq, json.loads(raw)) for seq, raw in db.execute(
            "SELECT seq,event FROM events WHERE pending=0 AND seq>? AND json_extract(event,'$.created_at')>=? "
            "AND json_extract(event,'$.conversation_id')=? ORDER BY seq", (after, since, conv))]


def one(items, message):
    require(len(items) == 1, f"{message} (found {len(items)}).")
    return items[0]


def preflight():
    scope = continuity_sync.configured()
    require(scope and scope.get("kind") == "company", "Select the pilot membership with /continuity connect and /continuity company.")
    conv, meta, _ = journal(scope, after=2**63 - 1)
    require(meta.get("device") and 0 <= time() - json.loads(meta.get("work", "{}")).get("as_of", 0) <= 60,
            "No recent company feed from amosd. Check that it is awake, signed in and syncing to the intended origin.")
    print(f"Recent company sync: {scope['origin']}, tenant {scope['tenant_id']}, conversation {conv}.")
    print("Compare this origin and tenant with the Mac and phone before using the case.")


def bind(run, jid):
    case, _, job, scope = job_scope(run, jid)
    conv, meta, rows = journal(scope, since=case["created"] - 5)
    device = meta["device"]
    desk = [(seq, e["text"].casefold()) for seq, e in rows if e.get("device_id") == device
            and e.get("kind") == "user" and case["tag"] in e.get("text", "")]
    first = one([seq for seq, text in desk if case["desk"] in text and "friday" in text],
                "Need one synced initial desk turn")
    correction = one([seq for seq, text in desk if "correction" in text and "tuesday" in text],
                     "Need one synced correction")
    require(correction > first, "The desk correction must follow the first turn.")
    work = json.loads(meta.get("work", "{}"))
    require(0 <= time() - work.get("as_of", 0) <= 60, "Need a fresh amosd company job feed.")
    report = one([r for r in work.get("worker_reports", []) if r.get("job_id") == jid
                  and r.get("device_id") == device], "Need the original job in the shared report")
    require(jobs.accepts_remote_guidance(job) and report.get("accepts_guidance") and report["status"] == "running",
            "This worker must still be running and accepting remote guidance on the platform.")
    binding = dict(job=jid, conversation=conv, device=device, origin=scope["origin"], after=correction)
    path = run / "bound.json"
    if path.exists():
        require(read(path) == binding, "Pilot already bound to another job or scope.")
    else:
        with path.open("x") as f:
            json.dump(binding, f)
    print(f"Ready for Mac. Job {jid}, conversation {conv}, base {case['base']}.")


def remote_turn(rows, instructions, phrase, workstation):
    seq, event = one([(n, e) for n, e in rows if e["kind"] == "user" and e["device_id"] != workstation
                      and phrase in e.get("text", "").casefold()],
                     "Need exactly one synced user turn for " + phrase)
    receipt = one([r for r in instructions if isinstance(r, dict) and phrase in r["text"].casefold()],
                  "Need exactly one remote instruction receipt for " + phrase)
    require(receipt.get("id"), "Worker instruction has no platform ID.")
    replies = []
    for n, e in rows:
        if n <= seq or e["topic_id"] != event["topic_id"] or e["device_id"] != event["device_id"]:
            continue
        if e["kind"] == "user":
            break
        if e["kind"] == "assistant" and e.get("text", "").strip():
            replies.append(e)
    one(replies, "Need one synced acknowledgement for " + phrase)
    return seq, event["device_id"], receipt["id"]


def verify(run, final):
    binding = read(run / "bound.json")
    case, directory, job, scope = job_scope(run, binding["job"])
    conv, meta, rows = journal(scope, after=binding["after"])
    require((conv, meta["device"], scope["origin"]) == (binding["conversation"], binding["device"], binding["origin"]),
            "The shared conversation, workstation or origin changed.")
    ledger = directory / "guidance.json"
    instructions = read(ledger) if ledger.exists() else []
    a = remote_turn(rows, instructions, case["mac"], binding["device"])
    if not final:
        require(jobs.accepts_remote_guidance(job), "The Mac revision arrived but the worker closed before the final turn.")
        print("Mac revision and acknowledgement synced once. The original worker received the instruction.")
        return
    b = remote_turn(rows, instructions, case["final"], binding["device"])
    require(a[0] < b[0] and a[2] != b[2], "Expected distinct instructions arriving in order.")
    require((a[1] != b[1]) == case["phone"], "Unexpected installation for the final turn.")
    require(job["status"] == "completed", f"Worker status is {job['status']}. Inspect /jobs {binding['job']}.")
    patch = (directory / "changes.patch").read_bytes()
    digest = hashlib.sha256(patch).hexdigest()
    require(patch and job.get("patch_sha256") == digest, "Saved patch digest does not match the job.")
    work = json.loads(meta.get("work", "{}"))
    report = one([r for r in work.get("worker_reports", []) if r.get("job_id") == binding["job"]
                  and r.get("device_id") == binding["device"]], "Need the final shared job report")
    require(report.get("status") == "completed" and report.get("patch_sha256") == digest,
            "Wait for the platform to report completion with the workstation's final patch digest.")
    check = one([r for r in job.get("verification", []) if r.get("command") == CHECK], "Need the approved draft check")
    require(check.get("exit_code") == 0 and check["status"] == "passed" and check.get("patch_sha256") == digest
            and check.get("base") == case["base"], "Expected a passing check bound to the final patch and base.")
    wt = directory / "worktree"
    actual = subprocess.check_output(["git", "-C", str(wt), "diff", "--no-ext-diff", "--no-textconv",
                                      "--binary", "HEAD", "--"])
    require(actual == patch and git(wt, "rev-parse", "HEAD") == case["base"],
            "The inspected worktree differs from the saved patch or base.")
    require(not git(wt, "ls-files", "--others", "--exclude-standard"), "Unexpected untracked worker files.")
    require(git(wt, "diff", "--name-only", "HEAD") == "draft.md", "Expected only draft.md to change.")
    text = (wt / "draft.md").read_text().casefold()
    lines = [line.strip() for line in text.splitlines()]
    require("deadline: tuesday" in lines and "status: draft" in lines and "friday" not in text,
            "Final draft needs the corrected Tuesday deadline and draft status.")
    sections = {}
    heading = ""
    for line in lines:
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        else:
            sections.setdefault(heading, []).append(line)
    for label, phrase in [("risks", case["mac"]), ("next step", case["final"])]:
        require(text.count(phrase) == 1 and phrase in " ".join(sections.get(label, [])),
                f"Expected one {phrase} in the {label} section.")
    require(case["desk"] not in text, "The private review phrase appeared in the artifact.")
    repo = run / "project"
    require(git(repo, "rev-parse", "HEAD") == case["base"] and not git(repo, "status", "--porcelain"),
            "The original fixture changed outside the worker worktree.")
    print(f"Machine checks PASS. Job {binding['job']}, conversation {conv}, patch {digest}.")
    print("Record the human-observed answers, latency, physical devices and reconnect in RUN.md.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("preflight", help="Check recent workstation company sync")
    create = subs.add_parser("prepare")
    create.add_argument("--parent", type=Path, default=Path.home() / "Work" / "tries")
    create.add_argument("--iphone", action="store_true", help="Use a distinct iPhone installation for the final revision")
    for name in ("bind", "received", "verify"):
        sub = subs.add_parser(name)
        sub.add_argument("run", type=Path)
        if name == "bind":
            sub.add_argument("job_id")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare(args.parent.expanduser(), args.iphone)
    elif args.action == "preflight":
        preflight()
    elif args.action == "bind":
        bind(args.run.resolve(), args.job_id)
    else:
        verify(args.run.resolve(), args.action == "verify")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        sys.exit(f"Pilot incomplete: {error}")
