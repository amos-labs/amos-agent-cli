"""Local question delivery across terminal, desktop, and assignment workers."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re

import jobs
from session import state_directory

ENTRY = Path(__file__).with_name("harness.py")


@contextmanager
def delivery_lock():
    directory = state_directory() / "jobs"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / "questions.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def chat_job(job):
    return (bool(job.get("orchestrator") and job.get("owner"))
            and not (job.get("private") or job.get("volatile") or job.get("coding_cli"))
            and job.get("agent") != "mail")


def chat_jobs(*, include_coding=False):
    for path in (state_directory() / "jobs").glob("*/job.json"):
        if path.is_symlink() or path.parent.is_symlink() or not re.fullmatch(r"[0-9a-f]{12}", path.parent.name):
            continue
        try:
            job = jobs.read_job(path.parent)
        except (ValueError, FileNotFoundError):
            continue
        if isinstance(job, dict) and job.get("id") == path.parent.name and (chat_job(job) or (include_coding and job.get("coding_cli") and not job.get("private"))):
            yield job


def shared_key(job, question):
    if job.get("assignment") and question.get("shared"):
        return job["owner"], job["assignment"], question["text"]
    return None


def recorded_decisions(records):
    decisions = {}
    for job in records:
        for question in job.get("questions", []):
            key = shared_key(job, question)
            if key and question.get("source") == "user" and not question.get("shared_from"):
                decisions[key] = (job["id"], question["id"], question["answer"])
    return decisions


def resolve_or_park(directory, job, question, *, check_only=False):
    """Publish the wait and check durable decisions under the same lock as submitters."""
    key = shared_key(job, question)
    if not key:
        if check_only:
            return None
        raise jobs.WaitingForAnswer()
    with delivery_lock():
        decision = recorded_decisions(chat_jobs()).get(key)
        if decision:
            source, qid, text = decision
            question.update(answer=text, source="user", shared_from=[source, qid])
            jobs.save_job(directory, job)
            return "user: " + text
        if check_only:
            return None
        # A concurrent submitter will now wait for the outgoing worker to release
        # its inherited lock. It cannot miss a peer between lookup and parking.
        jobs.save_job(directory, job, status="awaiting_answer", detail="Worker waiting for your answer.")
        raise jobs.WaitingForAnswer()


def recover_dispatch(job, entry):
    if job.get("answer_launch_pending"):
        directory = jobs.job_directory(job["id"])
        job = jobs.inspect_job(directory)
        if job["status"] in {"blocked", "interrupted"} and job.get("answer_launch_pending"):
            try:
                return jobs.launch(directory, entry, resume=True)
            except ValueError:
                current = jobs.inspect_job(directory)
                if current["status"] in jobs.ACTIVE or not current.get("answer_launch_pending"):
                    return current
                raise
    return job


def settle_peers(records, entry):
    decisions = recorded_decisions(records)
    for job in records:
        question = jobs.pending_question(job)
        if question and job["status"] == "awaiting_answer":
            decision = decisions.get(shared_key(job, question))
            if decision:
                source, qid, text = decision
                directory = jobs.job_directory(job["id"])
                try:
                    jobs.launch(directory, entry, resume=True, answer=(question["id"], text),
                                answer_from=[source, qid])
                except ValueError:
                    # Cancellation or a manual resume may race this scan.
                    current = jobs.read_job(directory)
                    if current["status"] == "awaiting_answer" and jobs.pending_question(current) == question:
                        raise


def submit(owner, identifier, qid, text, entry=ENTRY):
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("Supply an answer of 1–4000 characters.")
    text = text.strip()
    with delivery_lock():
        directory = jobs.owned_job(identifier, owner)
        job = jobs.read_job(directory)
        if not chat_job(job):
            raise ValueError("This worker does not accept conversation answers.")
        question = next((q for q in job.get("questions", []) if q["id"] == qid), None)
        if not question:
            raise ValueError("That question is no longer pending. Refresh the inbox.")
        if "answer" in question:
            if question.get("source") != "user" or question["answer"] != text:
                raise ValueError("That question already has a different answer. Refresh the inbox.")
            job = recover_dispatch(job, entry)
        else:
            origin = None
            key = shared_key(job, question)
            if key:
                decision = recorded_decisions(chat_jobs()).get(key)
                if decision:
                    source, source_qid, settled = decision
                    if settled != text:
                        raise ValueError("The assignment already has a different answer. Refresh the inbox.")
                    origin = [source, source_qid]
            job = jobs.launch(directory, entry, resume=True, answer=(qid, text), answer_from=origin)
        if shared_key(job, question):
            peers = [peer for peer in chat_jobs() if peer["owner"] == owner
                     and peer.get("assignment") == job.get("assignment")]
            settle_peers(peers, entry)
        return {"id": job["id"], "status": job["status"]}


def inbox(entry=ENTRY):
    records = list(chat_jobs())
    decisions = recorded_decisions(records)
    def outstanding(job):
        if job.get("answer_launch_pending"):
            return True
        question = jobs.pending_question(job)
        return (job["status"] == "awaiting_answer" and question
                and shared_key(job, question) in decisions)

    if any(outstanding(job) for job in records):
        with delivery_lock():
            # Finish delivering an accepted answer after a client disconnects.
            records = list(chat_jobs())
            for job in records:
                recover_dispatch(job, entry)
            settle_peers(records, entry)
            records = list(chat_jobs())
    questions, answers = [], []
    seen = set()
    for job in sorted(records, key=lambda item: item.get("updated", 0), reverse=True):
        pending = jobs.pending_question(job)
        for q in job.get("questions", []):
            key = shared_key(job, q)
            row = dict(job=job["id"], owner=job["owner"], agent=job["agent"], task=job["task"][:4000],
                       assignment=job.get("assignment") or "", question=q["id"], text=q["text"],
                       shared=bool(key))
            if q is pending and job["status"] == "awaiting_answer" and (not key or key not in seen):
                if job.get("work_summary"):
                    row["work_summary"] = job["work_summary"]
                questions.append(row)
                if key:
                    seen.add(key)
            elif q.get("source") == "user" and not q.get("shared_from"):
                answers.append((q.get("answered_at", job.get("updated", 0)), {**row, "answer": q["answer"]}))
    answers.sort(key=lambda item: item[0], reverse=True)
    result = {"questions": questions, "answers": [row for _, row in answers[:30]]}
    decisions = []
    for job in chat_jobs(include_coding=True):
        from coding_sync import read_json
        ledger=read_json(jobs.job_directory(job["id"])/"worker-decision-sync.json") or {}
        b = job.get("blocker") or {}
        if ledger and not b.get("action_id"):
            spec=ledger["spec"]
            b={"action_id":spec["action_id"].replace("-",""),"required_authority":spec["action"],"summary":"Isolated test database"}

        if b.get("action_id") and b.get("required_authority") == "isolated_postgres":
            decisions.append({"action": b["action_id"], "job": job["id"], "owner":job["owner"],
                              "company": (job.get("continuity") or {}).get("tenant_id"),
                              "status":ledger.get("status") or job["status"], "summary":job.get("detail") or b["summary"],
                              "shared":bool((job.get("continuity") or {}).get("origin"))})
    if decisions:
        result["decisions"] = decisions
    return result

def decision_review(owner, identifier, action):
    from uuid import UUID
    import coding_sync
    import continuity_sync
    import conversation_events

    directory = jobs.owned_job(identifier, owner)
    job = jobs.read_job(directory)
    scope = job.get("continuity") or {}
    if not scope.get("origin"):
        raise ValueError("This decision belongs to a local worker.")
    continuity_sync.open_scope(scope)
    record = coding_sync.read_json(directory / "worker-decision-sync.json") or {}
    spec = record.get("spec") or {}
    if (not record.get("opened") or spec.get("action_id") != str(UUID(action))
            or spec.get("job_id") != identifier or spec.get("conversation_id") != conversation_events.conversation_id(scope)):
        raise ValueError("This decision has not been confirmed for the linked job and company.")
    base = continuity_sync.platform_origin(scope["origin"])
    return {"url": base + "/worker-decisions/" + spec["action_id"]}


def decide(owner,identifier,action,choice):
    directory=jobs.owned_job(identifier,owner)
    job=jobs.read_job(directory)
    if not (chat_job(job) or job.get("coding_cli")) or (job.get("continuity") or {}).get("origin"):
        raise ValueError("Use the authenticated company decision page for a shared job.")
    if choice=="approve":
        result=jobs.launch(directory,ENTRY,resume=True,approve_action=action)
    elif choice=="decline":
        result=jobs.decline_decision(directory,action)
    else:
        raise ValueError("Choose approve or decline.")
    return {"id":identifier,"status":result["status"]}
