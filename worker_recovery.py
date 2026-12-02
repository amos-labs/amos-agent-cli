"""Bounded check-only recovery for an immutable job input."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
from time import time
from uuid import uuid4

import coding_checks
import jobs
from session import write_private_json
import worker_env
import worker_gems


def check_binding(job):
    data = [job["id"], job["base"], job["patch_sha256"], job["checks"]]
    return sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def blocked(job, exc, digest):
    blocker = {
        **exc.blocker,
        "patch_sha256": digest,
        "attempts": job.get("attempts", 1),
        "last_good_step": "patch_saved",
        "observed": str(exc),
        "expected": "Original approved check can execute inside the job sandbox",
    }
    status = "blocked"
    if blocker["required_authority"]:
        status = "awaiting_decision"
        blocker.update(
            action_id=uuid4().hex,
            expires_at=int(time()) + 86400,
            binding=check_binding({**job, "patch_sha256": digest}),
        )
    return {"status": status, "blocker": blocker, "detail": blocker["summary"]}


def approve(job, action):
    b = job.get("blocker") or {}
    if (
        job["status"] != "awaiting_decision"
        or not action
        or action != b.get("action_id")
        or b.get("required_authority") != "isolated_postgres"
        or b.get("expires_at", 0) <= time()
        or b.get("binding") != check_binding(job)
    ):
        raise ValueError("That decision has expired or the job, patch, or checks have changed.")


@contextmanager
def heartbeat(directory, job):
    stop = threading.Event()

    def pulse():
        write_private_json(
            directory / "heartbeat.json",
            {
                "pid": os.getpid(),
                "updated_at": time(),
                "stage": job.get("phase") or job.get("status"),
                "progress": job.get("progress", ""),
                "active_check": job.get("active_check"),
            },
        )

    def ticker():
        while not stop.wait(10):
            pulse()

    pulse()
    thread = threading.Thread(target=ticker, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def replay(directory, job, process):
    patch = directory / "changes.patch"
    if not job.get("checks") or patch.is_symlink() or not patch.is_file():
        raise ValueError("Replay requires a saved patch and at least one approved check.")
    data = patch.read_bytes()
    if not data or sha256(data).hexdigest() != job.get("patch_sha256"):
        raise ValueError("Saved patch differs from the recorded verification input.")
    binding = check_binding(job)
    allow_database = job.get("database_grant") == binding or os.environ.get("AMOS_ALLOW_TEST_POSTGRES") == "1"
    verification = []
    result = {"status": "partial", "detail": "The replayed checks failed.", "blocker": None}
    acceptance = jobs.acceptance_checks(job.get("acceptance"), job["checks"])
    with tempfile.TemporaryDirectory(prefix="amos-replay-") as temp:
        tree = Path(temp) / "worktree"
        jobs.git(temp, "init", "--quiet", str(tree))
        jobs.git(tree, "fetch", "--depth=1", "--no-tags", "--", Path(job["repo"]).resolve().as_uri(), job["base"])
        jobs.git(tree, "checkout", "--detach", job["base"])
        if jobs.git(tree, "rev-parse", "HEAD").strip() != job["base"]:
            raise ValueError("Replay base does not match the saved commit.")
        frozen = tree.parent / "input.patch"
        frozen.write_bytes(data)
        jobs.git(tree, "apply", "--index", "--binary", str(frozen))
        for index, command in enumerate(job["checks"], 1):
            if (directory / "job.json").is_file():
                jobs.save_job(
                    directory,
                    job,
                    phase="verification",
                    progress=f"Replaying check {index} of {len(job['checks'])}",
                    active_check={"index": index, "started_at": time()},
                )
            jobs.check_cancel(directory)
            row = {
                "base": job["base"],
                "patch_sha256": job["patch_sha256"],
                "command": command,
                "outcomes": [r["outcome"] for r in acceptance if r["command"] == command],
            }
            try:
                write_private_json(directory / "env-manifest.json", worker_env.manifest(tree))
                code, output = coding_checks.run_check(
                    command,
                    tree,
                    process,
                    worker=True,
                    test_database=allow_database,
                    gems=worker_gems.active(directory / "worktree", runtime=worker_env.ruby_runtime(tree)),
                )
                row.update(status="passed" if code == 0 else "failed", exit_code=code, output=output[-6000:])
                if match := re.search(r"(?m)^([0-9]+) examples?, ([0-9]+) failures?", output):
                    row.update(examples=int(match[1]), failures=int(match[2]))
                    if not row["examples"]:
                        row["status"] = "failed"
            except worker_env.EnvironmentBlocked as exc:
                row.update(status="environment_blocked", exit_code=None, output=str(exc))
                result.update(blocked(job, exc, job["patch_sha256"]))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                row.update(status="not_run", exit_code=None, output=str(exc)[:1000])
            verification.append(row)
            if result.get("blocker"):
                break
    if len(verification) == len(job["checks"]) and all(r["status"] == "passed" for r in verification):
        if job.get("workflow_models"):
            result.update(detail="Saved patch passed its checks. Independent review is pending.")
        else:
            result.update(status="completed", detail="Saved patch passed its approved checks.")
    job.pop("active_check", None)
    receipts = directory / "replays"
    receipts.mkdir(mode=0o700, exist_ok=True)
    write_private_json(
        receipts / ((job.get("replay_id") or uuid4().hex) + ".json"),
        {
            "binding": binding,
            "finished_at": time(),
            "prior_verification": job.get("verification", []),
            "verification": verification,
            **result,
        },
    )
    if job.get("stages", {}).get("coding"):
        job["stages"]["coding"].update(verification=verification, **result)
    return {
        **result,
        "verification": verification,
        "replay_checks": False,
        "last_replay": binding,
        "database_grant": None,
    }


def reconcile(directory, job):
    """Recover the completion window for a sandbox replay without re-executing the action."""
    if job["status"] != "interrupted" or not job.get("replay_checks") or not job.get("replay_id"):
        return False
    path = directory / "replays" / (job["replay_id"] + ".json")
    if not path.is_file():
        return False
    with (directory / "worker.lock").open("a") as lock:
        import fcntl

        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = jobs.read_job(directory)
        saved = json.loads(path.read_text())
        if (
            current["status"] != "interrupted"
            or current.get("replay_id") != job["replay_id"]
            or saved["binding"] != check_binding(current)
        ):
            return False
        fields = {k: saved[k] for k in ("verification", "status", "detail", "blocker")}
        if current.get("stages", {}).get("coding"):
            current["stages"]["coding"].update(fields)
        jobs.save_job(
            directory, current, **fields, replay_checks=False, last_replay=saved["binding"], database_grant=None
        )
        return True
