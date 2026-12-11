"""Persistent job state and detached worker lifecycle."""
from contextlib import ExitStack, contextmanager
import hashlib
import shlex
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from time import monotonic, sleep, time
from uuid import uuid4

import coding_checks
from turn_input import SteeringRequested
from session import state_directory, write_private_json

ACTIVE = {"queued", "waiting_dependencies", "running", "cancel_requested"}


class WaitingForAnswer(Exception):
    pass


class Cancelled(Exception):
    pass


def job_directory(identifier):
    if not re.fullmatch(r"[0-9a-f]{12}", identifier):
        raise ValueError("Use a job ID from /jobs.")
    return state_directory() / "jobs" / identifier


def read_job(directory):
    try:
        return json.loads((directory / "job.json").read_text())
    except FileNotFoundError:
        raise ValueError("Job was not found.") from None


def save_job(directory, job, **fields):
    job.update(fields, updated=time())
    write_private_json(directory / "job.json", job)


def notify_review_sync(job):
    """Scheduling sync must never make local work depend on network/auth state."""
    if not job.get("review_sync", {}).get("enabled"):
        return
    try:
        from coding_sync import maybe_start_sync
        maybe_start_sync()
    except Exception:
        pass


def inspect_job(directory):
    job = read_job(directory)
    if job["status"] in ACTIVE:
        with (directory / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                try:
                    heartbeat = json.loads((directory / "heartbeat.json").read_text())
                    if heartbeat["pid"] == job.get("worker_pid"):
                        job["heartbeat"] = heartbeat
                except (FileNotFoundError, ValueError, KeyError):
                    pass
                if (directory / "cancel").exists():
                    job["status"] = "cancel_requested"
            else:
                job = read_job(directory)
                if job["status"] in ACTIVE:
                    save_job(directory, job, status="interrupted", detail="Worker exited unexpectedly.")
                    notify_review_sync(job)
    return job


def window_scope(owner):
    if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", owner):
        return None
    try:
        scope = json.loads((state_directory() / "sessions" / (owner + ".json")).read_text()).get("continuity")
    except FileNotFoundError:
        return None
    if scope:
        from continuity_sync import open_scope
        from conversation_events import database, permitted
        open_scope(scope)
        with database(scope) as db:
            permitted(db)
    return scope


def owned_job(identifier, owner):
    directory = job_directory(identifier)
    job = read_job(directory)
    if job["owner"] != owner and not (job.get("continuity") and job["continuity"] == window_scope(owner)):
        raise ValueError("Job was not found in this session.")
    return directory


def list_jobs(owner):
    root = state_directory() / "jobs"
    scope = window_scope(owner)
    jobs = []
    for path in root.glob("*/job.json"):
        job = read_job(path.parent)
        if job["owner"] == owner or (scope and job.get("continuity") == scope):
            jobs.append(inspect_job(path.parent))
    return sorted(jobs, key=lambda job: job["updated"], reverse=True)


def launch(directory, entry_point, *, resume=False, answer=None, answer_from=None, revision=None, automatic_recovery=False, replay_checks=False, approve_action=None, repaired_environment=None):
    with (directory / "worker.lock").open("a") as lock:
        deadline = monotonic() + 2
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                previous = read_job(directory)["status"]
                handing_off = (answer is not None and previous == "awaiting_answer"
                               or revision is not None and previous == "completed")
                if not handing_off or monotonic() >= deadline:
                    raise ValueError("This job still has a live worker.") from None
                sleep(.025)
        job = read_job(directory)
        if job.get("assignment") and (directory.parent.parent / "teams" / job["assignment"] / "cancel").exists():
            raise ValueError("The assignment was cancelled.")
        if resume and job.get("coding_cli") and not (approve_action and job["status"] == "awaiting_decision"):
            raise ValueError("Coding review results are immutable. Use agent coding retry ID to create a new review.")
        if approve_action:
            import worker_recovery
            worker_recovery.approve(job, approve_action)
            job["database_grant"] = worker_recovery.check_binding(job)
            job["continue_after_recovery"]=True
            replay_checks = True
        if job["status"] == "awaiting_decision" and not approve_action:
            raise ValueError("This job requires its specific pending decision.")
        if replay_checks:
            if (job.get("coding_cli") and not approve_action) or not job.get("patch_sha256") or not job.get("checks"):
                raise ValueError("Choose an editable job with a saved patch and approved checks.")
            job["replay_checks"] = True
            job["replay_id"] = uuid4().hex
        if repaired_environment is not None:
            current=(job.get("blocker") or {}).get("error_code")
            if job["status"]!="blocked" or current!=repaired_environment or job.get("repaired_environment")==current:
                raise ValueError("This environment recovery has already run or the blocker has changed.")
            job["repaired_environment"]=current
            job.pop("blocker",None)
        if automatic_recovery:
            if not resume or job["status"] != "interrupted" or job.get("automatic_restarts", 0) >= 1:
                raise ValueError("Automatic recovery already attempted or work has resumed.")
            job["automatic_restarts"] = 1
        if revision is not None:
            if (not job.get("assignment") or job.get("coding_cli") or job.get("revision")
                    or job["status"] != "completed" or not job.get("base")):
                raise ValueError("Only a completed team edit can receive its first integration correction.")
            initial = directory / "initial.patch"
            shutil.copyfile(directory / "changes.patch", initial.with_suffix(".partial"))
            initial.with_suffix(".partial").replace(initial)
            job.update(revision=1, previous_result=job.get("result"), task=job["task"] + "\n\n" + revision)
        if answer is not None:
            question_id, text = answer
            question = pending_question(job)
            if job["status"] != "awaiting_answer" or not question or question["id"] != question_id:
                raise ValueError("That question is no longer pending. Check /jobs ID.")
            if not text.strip() or len(text) > 4000:
                raise ValueError("Supply an answer of 1–4000 characters.")
            question.update(answer=text.strip(), source="user", answered_at=time())
            if answer_from:
                question["shared_from"] = answer_from
            job["answer_launch_pending"] = question_id
        elif resume and job["status"] not in {"interrupted", "partial", "blocked", "cancelled", "awaiting_approval", "awaiting_decision"}:
            raise ValueError("This job has no stopped work to resume.")
        (directory / "cancel").unlink(missing_ok=True)
        (directory / "finishing").unlink(missing_ok=True)
        save_job(directory, job, status="queued", detail="", progress="", resume=resume)
        try:
            with (directory / "worker.log").open("ab") as output:
                subprocess.Popen(
                    [sys.executable, str(entry_point), "--job-worker", job["id"], str(lock.fileno())],
                    stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True,
                    pass_fds=(lock.fileno(),),
                )
        except OSError:
            save_job(directory, job, status="blocked", detail="Could not start the background worker.")
            raise
    return job


def pending_question(job):
    return next((q for q in reversed(job.get("questions", [])) if "answer" not in q), None)


def access_mode(job):
    if job.get("base"):
        return "edit-worktree"
    if job.get("desktop_handoff") and job.get("apply_changes"):
        return "desktop-apply"
    return "inspect"


MAX_BRIEF = 64000


def editing_shell(job):
    return bool(job.get("base") and job.get("worktree_bash", True) and coding_checks.shell_available())


def receipt(job):
    info = {"id": job["id"], "agent": job["agent"], "status": job["status"],
            "repo": job["repo"], "access_mode": access_mode(job), "base": job.get("base"),
            "depends_on": job.get("depends_on", [])}
    if job.get("base"):
        info.update(bash=editing_shell(job), checks=job.get("checks", []), deliverable="local patch",
                    publication_owner="orchestrator")
    return info


def referenced_review_job(brief, known=()):
    ids = set(re.findall(r"\b[0-9a-f]{12}\b", brief)).intersection(known)
    ids.update(re.findall(r"\bjobs?[\s:/#]+([0-9a-f]{12})\b", brief, re.I))
    if len(ids) > 1:
        raise ValueError("Choose one referenced patch using review_job.")
    return next(iter(ids), "").lower()


def review_target(identifier, owner):
    directory = owned_job(identifier, owner)
    job = inspect_job(directory)
    patch = directory / "changes.patch"
    tree = directory / "worktree"
    if (job["status"] in ACTIVE | {"created", "awaiting_answer"} or not job.get("base") or tree.is_symlink() or not tree.is_dir()
            or patch.is_symlink() or not patch.is_file() or not patch.stat().st_size):
        raise ValueError("Choose a finished editing job with a saved patch and worktree.")
    if job.get("patch_sha256") and patch_digest(patch.read_bytes()) != job["patch_sha256"]:
        raise ValueError("The saved patch has changed since verification.")
    return job, tree, patch


def create_job(entry_point, owner, snapshot, *, identifier=None, **fields):
    identifier = identifier or uuid4().hex[:12]
    directory = job_directory(identifier)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = {"id": identifier, "owner": owner, "status": "created", **fields}
    job["access_mode"] = access_mode(job)
    # Publish the session and job together. A restarted supervisor can identify
    # a fully created child even if the original process died before launch.
    with tempfile.TemporaryDirectory(dir=directory.parent.parent, prefix=".job-") as temp:
        staged = Path(temp) / "job"
        staged.mkdir(mode=0o700)
        write_private_json(staged / "session.json", snapshot)
        save_job(staged, job)
        staged.rename(directory)
    try:
        return launch(directory, entry_point)
    finally:
        notify_review_sync(job)


@contextmanager
def control_lock(directory):
    with (directory / "control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class GuidanceClosed(ValueError):
    pass


def _guidance_records(directory):
    path = directory / "guidance.json"
    return json.loads(path.read_text()) if path.exists() else []


def guidance(directory):
    return [record["text"] if isinstance(record, dict) else record for record in _guidance_records(directory)]


def accepts_remote_guidance(job):
    # Processes started on an older harness read only plain-text guidance records.
    return (job["status"] == "running" and bool(job.get("worker_pid"))
            and job.get("guidance_consumer_pid") == job["worker_pid"])


def steer_job(directory, message, *, instruction_id=None):
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 4000:
        raise ValueError("Provide a correction of 1–4000 characters.")
    with control_lock(directory):
        updates = _guidance_records(directory)
        if instruction_id is not None:
            for index, record in enumerate(updates, 1):
                if isinstance(record, dict) and record["id"] == instruction_id:
                    if record["text"] != message.strip():
                        raise ValueError("The instruction ID already has different text.")
                    return index
        job = inspect_job(directory)
        if instruction_id is not None and not accepts_remote_guidance(job):
            raise GuidanceClosed("The worker is no longer accepting remote guidance.")
        if job["status"] not in {"queued", "running"} or (directory / "finishing").exists():
            if job["status"] == "partial":
                raise GuidanceClosed("This job ended partial. Check job_status for its patch, checks and any "
                                     "follow-up worker. Continue authorized verification from the saved patch.")
            raise GuidanceClosed("This job is no longer accepting guidance.")
        updates.append(message.strip() if instruction_id is None else {"id": instruction_id, "text": message.strip()})
        write_private_json(directory / "guidance.json", updates)
        return len(updates)


class WorkerControls:
    def __init__(self, directory, session):
        self.directory = directory
        self.session = session

    def check(self, *, can_steer=True):
        check_cancel(self.directory)
        pending = self.session.pending
        if can_steer and pending is not None:
            if len(guidance(self.directory)) > pending.get("guidance_count", 0):
                raise SteeringRequested()

    def take_updates(self):
        updates = guidance(self.directory)
        pending = self.session.pending
        cursor = pending.get("guidance_count", 0)
        # steer_task saves the cursor and the revised objective together.
        pending["guidance_count"] = len(updates)
        return updates[cursor:]

    def finish(self):
        with control_lock(self.directory):
            self.check()
            (self.directory / "finishing").touch(mode=0o600)


def cancel_job(directory):
    # A waiting worker has released its lock. Serialize cancellation with answer-and-launch.
    with (directory / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            job = read_job(directory)
            if job["status"] in {"awaiting_answer", "awaiting_decision"}:
                save_job(directory, job, status="cancelled", detail="Cancelled while waiting for an answer.")
                return job
    with control_lock(directory):
        job = inspect_job(directory)
        if job["status"] in {"awaiting_answer", "awaiting_decision"}:
            # The outgoing worker can still hold its inherited lock during teardown.
            (directory / "cancel").touch(mode=0o600)
            save_job(directory, job, status="cancelled", detail="Cancelled while waiting for an answer.")
        elif job["status"] in ACTIVE:
            (directory / "cancel").touch(mode=0o600)
            job["status"] = "cancel_requested"
        return job


def wait_job(directory, seconds):
    if type(seconds) is not int or not 0 <= seconds <= 30:
        raise ValueError("Choose a wait of 0–30 seconds.")
    deadline = monotonic() + seconds
    while True:
        job = inspect_job(directory)
        remaining = deadline - monotonic()
        if job["status"] not in ACTIVE or remaining <= 0:
            return job
        sleep(min(remaining, 0.25))


def check_cancel(directory):
    if (directory / "cancel").exists():
        raise Cancelled()


def git(repo, *arguments, binary=False):
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *arguments],
        capture_output=True, timeout=120,
    )
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip()
                         or "Git could not complete the worktree operation.")
    return result.stdout if binary else result.stdout.decode(errors="surrogateescape")


def head_reference(repo):
    # Git resolves linked worktrees and packed refs without exposing files from its private directory.
    try:
        ref = git(repo, "symbolic-ref", "--quiet", "HEAD").strip()
    except ValueError:
        return git(repo, "rev-parse", "--verify", "HEAD").strip()
    return "ref: " + ref


def edit_worktree(directory, job):
    repo = directory / "worktree"
    if not repo.exists():
        git(job["repo"], "worktree", "add", "--detach", str(repo), job["base"])
    if git(repo, "rev-parse", "HEAD").strip() != job["base"]:
        raise ValueError("The job worktree's HEAD no longer matches the saved base.")
    return repo


def worktree_patch(repo):
    names = git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    if new_files := [name for name in names if name]:
        git(repo, "--literal-pathspecs", "add", "-N", "--", *new_files)
    return git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", binary=True)


def patch_digest(patch):
    return hashlib.sha256(patch).hexdigest()


def acceptance_checks(criteria, checks):
    if criteria is None:
        criteria = []
    if not isinstance(criteria, list) or len(criteria) > 16:
        raise ValueError("Provide up to sixteen acceptance checks.")
    result = []
    for entry in criteria:
        if not isinstance(entry, dict) or set(entry) != {"outcome", "command"}:
            raise ValueError("Each acceptance check needs an outcome and command.")
        name, command = entry["outcome"], entry["command"]
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 160
                or not isinstance(command, str) or len(command) > 2000 or not shlex.split(command)):
            raise ValueError("Use a short outcome name and a nonempty verification command.")
        result.append({"outcome": name.strip(), "command": command})
    covered = {entry["command"] for entry in result}
    for command in dict.fromkeys(checks):
        if command not in covered:
            result.append({"outcome": f"Check {len(result) + 1}", "command": command})
    return result


def edit_patch(directory, repo):
    patch = worktree_patch(repo)
    destination = directory / "changes.patch"
    temporary = directory / "changes.patch.tmp"
    temporary.write_bytes(patch)
    temporary.replace(destination)
    return patch


def dependency_ids(owner, after):
    if not isinstance(after, str):
        raise ValueError("Use a comma-separated list of prerequisite job IDs.")
    if not after:
        return []
    ids = list(dict.fromkeys(part.strip() for part in after.split(",")))
    if len(ids) > 16:
        raise ValueError("Use at most 16 direct prerequisites per job.")
    for identifier in ids:
        owned_job(identifier, owner)
    return ids


def wait_for_dependencies(directory, job):
    outstanding = list(job.get("depends_on", []))
    while outstanding:
        check_cancel(directory)
        pending = []
        for identifier in outstanding:
            prior = inspect_job(owned_job(identifier, job["owner"]))
            if prior["status"] == "completed":
                continue
            if prior["status"] not in ACTIVE | {"awaiting_answer", "awaiting_approval", "awaiting_decision"}:
                raise ValueError(f"Prerequisite {identifier} is {prior['status']}. Resolve it before resuming.")
            pending.append(identifier)
        if pending:
            progress = "Waiting for " + ", ".join(pending)
            if progress != job.get("progress"):
                save_job(directory, job, status="waiting_dependencies", progress=progress)
            sleep(.5)
        outstanding = pending


@contextmanager
def execution_slot(directory, job):
    # The shared/exclusive gate also coordinates with older, single-worker harnesses.
    with ExitStack() as locks:
        if job.get("assignment") and job.get("team_workers") == 1:
            local = locks.enter_context((directory.parent.parent / "teams" / job["assignment"] / "capacity.lock").open("a"))
            while True:
                check_cancel(directory)
                try:
                    fcntl.flock(local, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    sleep(.2)
        gate = locks.enter_context((directory.parent / "queue.lock").open("a"))
        parallel_cli = bool(job.get("coding_cli") and job.get("provider") not in (None, "", "amos-local", "local"))
        if not job.get("assignment") and not parallel_cli:
            while True:
                check_cancel(directory)
                try:
                    fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    sleep(.2)
            yield
            return
        while True:
            check_cancel(directory)
            try:
                fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                sleep(.2)
        max_parallel = 4 if parallel_cli else 2
        while True:
            check_cancel(directory)
            for index in range(max_parallel):
                with (directory.parent / f"worker-{index}.lock").open("a") as slot:
                    try:
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    yield
                    return
            sleep(.2)


def run_worker(directory, lock_fd, execute):
    with os.fdopen(lock_fd, "a"):
        job = read_job(directory)
        if job.pop("answer_launch_pending", None):
            save_job(directory, job)
        try:
            wait_for_dependencies(directory, job)
            with execution_slot(directory, job):
                check_cancel(directory)
                pid = os.getpid()
                save_job(directory, job, status="running", worker_pid=pid,
                         guidance_consumer_pid=pid, attempts=job.get("attempts", 0) + 1)
                from worker_recovery import heartbeat
                with heartbeat(directory, job):
                    result = execute(directory, job)
                with control_lock(directory):
                    check_cancel(directory)
                    save_job(directory, job, **result)
                    maybe_export_verified_coding_trace(directory, job)
        except WaitingForAnswer:
            with control_lock(directory):
                if (directory / "cancel").exists():
                    save_job(directory, job, status="cancelled", detail="Cancelled while asking a question.")
                else:
                    save_job(directory, job, status="awaiting_answer", detail="Worker waiting for your answer.")
        except Cancelled:
            save_job(directory, job, status="cancelled", detail="Stopped at a safe boundary.")
        except Exception as error:
            save_job(directory, job, status="blocked", detail=str(error)[:500])
            raise
        finally:
            notify_review_sync(job)


def decline_decision(directory, action):
    import worker_recovery
    with (directory / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        job = read_job(directory)
        worker_recovery.approve(job, action)
        save_job(directory, job, status="cancelled", detail="Isolated database declined. Patch retained.")
        return job


def expire_decision(directory, action):
    with (directory / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        job = read_job(directory)
        b = job.get("blocker") or {}
        if job["status"] == "awaiting_decision" and b.get("action_id") == action and b["expires_at"] <= time():
            save_job(directory, job, status="blocked", detail="Database decision expired. Replay to request a new decision.")
        return job


def maybe_export_verified_coding_trace(directory, job, *, trace_path=None):
    """Export a Speed-3 organism trace with training_payload when a 3-stage coding job passes reviewer + sandboxed checks."""
    if not isinstance(job, dict) or job.get("organism_trace_exported"):
        return None
    if not job.get("workflow_models") or job.get("status") != "completed" or job.get("verdict") != "APPROVE":
        return None
    verification = job.get("verification") or []
    if not verification or not all(isinstance(r, dict) and r.get("status") == "passed" for r in verification):
        return None
    task_text = str(job.get("task") or "").strip()
    assistant_text = str(job.get("result") or job.get("detail") or "").strip()
    if not task_text or not assistant_text:
        return None
    import company_brain
    tenant_id = (
        str((job.get("continuity") or {}).get("tenant_id") or "").strip()
        or str(((job.get("review_sync") or {}).get("destination") or {}).get("tenant_id") or "").strip()
        or company_brain.resolve_active_tenant_id()
    )
    coding_pair = (job.get("workflow_models") or {}).get("coding") or [job.get("provider", ""), job.get("model", "")]
    provider = str(coding_pair[0] if coding_pair else job.get("provider", ""))
    model = str(coding_pair[1] if len(coding_pair) > 1 else job.get("model", ""))
    checks = [{"node": str(r.get("command") or "check"), "status": "passed"} for r in verification]
    checks.append({"node": "reviewer", "status": "passed"})
    artifacts = [f"sha256:{job['patch_sha256']}"] if job.get("patch_sha256") else []
    rounds = job.get("correction_rounds") or []
    last_round = rounds[-1] if rounds and isinstance(rounds[-1], dict) else {}
    raw_findings = str(last_round.get("findings") or "").strip()
    raw_rejected = "\n\n".join(
        part for part in (
            str(last_round.get("rejected_result") or "").strip(),
            str(last_round.get("rejected_patch") or "").strip(),
        ) if part
    ).strip()
    clean_task = company_brain.scrub_training_text(task_text)
    clean_assistant = company_brain.scrub_training_text(assistant_text)
    has_repair = bool(raw_findings)
    payload = {
        "task_family": "amosd-coding-checker-repair" if (has_repair and raw_rejected) else "amosd-coding-verified",
        "user": clean_task[:8000],
        "assistant": clean_assistant[:12000],
        "target_kind": "recovery-transition" if has_repair else "verified-synthesis",
        "deidentified": True,
    }
    if job.get("patch_sha256"):
        payload["patch_sha256"] = str(job["patch_sha256"])[:200]
    if has_repair:
        clean_findings = company_brain.scrub_training_text(raw_findings)
        payload["rejection_reason"] = clean_findings[:2000]
        payload["checker_critique"] = (
            "Correct the existing worktree using these findings:\n" + clean_findings
        )[:6000]
        reviewer_pair = (job.get("workflow_models") or {}).get("reviewer")
        if reviewer_pair:
            payload["checker_model"] = ":".join(str(x) for x in reviewer_pair if x)[:160]
        if raw_rejected:
            payload["rejected_attempt"] = company_brain.scrub_training_text(raw_rejected)[:12000]
    try:
        record = company_brain.export_organism_trace(
            episode_id=str(job.get("id") or ""),
            tenant_id=tenant_id,
            role="coding",
            provider=provider,
            model=model,
            task=task_text,
            energy_spent=max(10, len(job.get("stages") or {}) * 10),
            verifier_outcome="passed",
            checks=checks,
            artifacts=artifacts,
            training_payload=payload,
            path=trace_path,
        )
        save_job(directory, job, organism_trace_exported=True)
        return record
    except Exception:
        return None
