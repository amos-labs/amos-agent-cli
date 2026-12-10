"""Private, durable handoff of finished coding reviews to the AMOS platform."""
import argparse
from contextlib import contextmanager, nullcontext, redirect_stdout
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

import oauth
from jobs import ACTIVE, inspect_job, job_directory, read_job
from services import HTTPStatusError, request
from session import state_directory, write_private_json

APP_PLATFORM = "https://app.amoslabs.com"
LEGACY_PLATFORM = "https://platform.custom.amoslabs.com"
PLATFORM_ORIGINS = frozenset({APP_PLATFORM, LEGACY_PLATFORM})
PLATFORM = APP_PLATFORM
ROUTE = "/api/v1/coding-jobs"
TERMINAL = {"completed", "partial", "blocked", "cancelled", "interrupted", "awaiting_approval"}
DESTINATION = "review-destination.json"
OUTBOX = "review-outbox.json"
RECEIPT = "review-receipt.json"
CONFLICT = "review-conflict.json"
REJECTED = "review-rejected.json"


def is_platform_origin(value):
    if value in PLATFORM_ORIGINS:
        return True
    env_base = os.environ.get("AMOS_BASE_URL", "").strip().rstrip("/")
    if env_base and value == env_base:
        parsed = urlsplit(value)
        return (parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username
                and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
                and value == "https://" + parsed.netloc)
    return False


def default_platform():
    env_base = os.environ.get("AMOS_BASE_URL", "").strip().rstrip("/")
    return origin(env_base) if env_base else PLATFORM


def origin(value):
    if is_platform_origin(value):
        return value
    parsed = urlsplit(value)
    if (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            and parsed.port and not parsed.username and not parsed.password
            and not parsed.path and not parsed.query and not parsed.fragment):
        return value
    raise ValueError("Choose the AMOS platform or a loopback HTTP development server.")


def read_json(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def binding():
    return read_json(state_directory() / DESTINATION)


def review_metadata(share_patch):
    try:
        destination = binding()
    except (OSError, ValueError):
        destination = None
    return {"enabled": True, "share_patch": share_patch, "destination": destination}


def token_for(base, interactive=False):
    verified = origin(base)
    if not is_platform_origin(verified):
        token = os.environ.get("AMOS_CODING_REVIEW_DEV_TOKEN")
        if not token:
            raise ValueError("Set AMOS_CODING_REVIEW_DEV_TOKEN for the loopback development server.")
        return token
    name = "amos-coding-review"
    profile = {"issuer": verified, "url": verified + "/mcp",
               "authorization_origin": APP_PLATFORM,
               "scopes": ["coding_jobs:read", "coding_jobs:write"],
               "token_env": "AMOS_CODING_REVIEW_TOKEN"}
    if interactive and not os.environ.get(profile["token_env"]):
        with redirect_stdout(sys.stderr):
            oauth.login(name, profile)
    return oauth.load_token(name, profile)


def identity(base, token):
    result, _ = request(base + ROUTE + "/identity", headers={"Authorization": "Bearer " + token}, timeout=12)
    if not isinstance(result, dict) or not all(isinstance(result.get(k), str) and result[k].strip()
                                              for k in ("tenant_id", "user_id")):
        raise ValueError("AMOS did not return a signed-in review identity.")
    return {key: result[key] for key in ("user_id", "tenant_id")} | {"origin": base}


@contextmanager
def sync_lock():
    root = state_directory()
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root / "review-sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def coding_job(directory):
    job = read_job(directory)
    if not job.get("coding_cli") or not job.get("review_sync", {}).get("enabled"):
        raise ValueError("This job was not created by the coding workflow.")
    return job


def target(directory, job):
    return job["review_sync"].get("destination") or read_json(directory / DESTINATION)


def retry_metadata(directory, job):
    # Repeating a task carries its original sharing decision, even after an account switch.
    return {**job["review_sync"], "destination": target(directory, job)}


def review_state(directory, job=None):
    job = job or coding_job(directory)
    if (directory / RECEIPT).is_file():
        return "synced"
    if (directory / CONFLICT).is_file():
        return "conflict"
    if (directory / REJECTED).is_file():
        return "rejected"
    destination = target(directory, job)
    if not destination:
        return "needs_link"
    if destination != binding():
        return "other_account"
    return "pending" if job["status"] in TERMINAL else "running"


def snapshot(directory, job):
    from coding_cli import local_review
    frozen = read_json(directory / OUTBOX)
    if frozen is not None:
        return frozen
    result = local_review(directory)
    payload = {key: result[key] for key in ("id", "title", "provider", "status", "checks")}
    # Model reports may quote repository text. Share only structured facts by default.
    payload["patch"] = None
    summary = f"Coding job {result['status'].replace('_', ' ')}. {len(result['checks'])} checks recorded."
    stages = job.get("stages", {})
    for name in ("planner", "coding", "reviewer"):
        status = stages.get(name, {}).get("status")
        if status in TERMINAL:
            summary += f" {name.capitalize()} {status.replace('_', ' ')}."
    if job["review_sync"].get("share_patch"):
        patch = result.get("patch")
        patch_path = directory / "changes.patch"
        if patch_path.is_file() and (patch_path.stat().st_size > 262144 or
                                     (patch is not None and len(patch.encode()) > 262144)):
            summary += " The patch exceeds the phone review limit. The full patch is available on the worker."
        else:
            payload["patch"] = patch
            reviewer = stages.get("reviewer", {}).get("result")
            if reviewer:
                summary += "\n\n" + reviewer
    payload["title"] = payload["title"].encode()[:512].decode(errors="ignore")
    payload["summary"] = summary.encode()[:32768].decode(errors="ignore")
    write_private_json(directory / OUTBOX, payload)
    return payload


def job_dirs():
    return sorted(path.parent for path in (state_directory() / "jobs").glob("*/job.json")
                  if re.fullmatch(r"[0-9a-f]{12}", path.parent.name))


def cycle(send=True):
    """One serialized drain. Freeze locally before touching the network."""
    with (sync_lock() if send else nullcontext()):
        rows = []
        ready = []
        for directory in job_dirs():
            try:
                job = read_job(directory)
                if not job.get("coding_cli") or not job.get("review_sync", {}).get("enabled"):
                    continue
                if send and job["status"] in ACTIVE:
                    job = inspect_job(directory)
                state = review_state(directory, job)
                row = {"id": directory.name, "state": state}
                if send and state == "pending":
                    snapshot(directory, job)
                    ready.append((directory, row))
                rows.append(row)
            except (OSError, KeyError, TypeError, ValueError) as error:
                rows.append({"id": directory.name, "state": "error", "detail": str(error)})
        destination = binding()
        report = {"linked": destination, "jobs": rows}
        if not ready:
            return report
        try:
            base = origin(destination["origin"])
            token = token_for(base)
            if identity(base, token) != destination:
                raise ValueError("The signed-in account differs from the linked account. Sign in to the original account.")
            headers = {"Authorization": "Bearer " + token, "X-AMOS-Review-User": destination["user_id"],
                       "X-AMOS-Review-Tenant": destination["tenant_id"]}
            for directory, row in ready:
                payload = read_json(directory / OUTBOX)
                try:
                    result, _ = request(base + ROUTE + "/" + directory.name, payload, headers, method="PUT", timeout=20)
                except HTTPStatusError as error:
                    if error.status == 409:
                        write_private_json(directory / CONFLICT, {"destination": destination})
                        row["state"] = "conflict"
                        continue
                    if error.status in (400, 413, 422):
                        write_private_json(directory / REJECTED, {"http_status": error.status})
                        row["state"] = "rejected"
                        continue
                    raise
                # Only acknowledge a persisted review, never a generic asynchronous HTTP 202.
                if result != payload:
                    raise ValueError("AMOS did not acknowledge the submitted review. The job remains queued.")
                write_private_json(directory / RECEIPT, {"id": directory.name, "destination": destination,
                                                       "synced_at": time.time()})
                row["state"] = "synced"
        except (OSError, ValueError) as error:
            report["error"] = str(error)
        return report


def connect(base):
    # Browser sign-in may take minutes. Serialize the token change with revision uploads.
    with sync_lock():
        destination = identity(base, token_for(base, interactive=True))
        write_private_json(state_directory() / DESTINATION, destination)


def adopt(identifier):
    with sync_lock():
        directory = job_directory(identifier)
        job = coding_job(directory)
        destination = binding()
        if not destination:
            raise ValueError("Link your AMOS account with 'agent coding sync --connect' first.")
        if target(directory, job) not in (None, destination):
            raise ValueError("This review belongs to a different account.")
        write_private_json(directory / DESTINATION, destination)


def maybe_start_sync():
    """A detached worker retries after terminal windows close. Jobs survive a worker exit."""
    try:
        if not binding():
            return
        with (state_directory() / "review-worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(lock.fileno())],
                             pass_fds=(lock.fileno(),), start_new_session=True, cwd=Path.home(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        pass  # A launch or a credential problem must never interrupt a local coding job.


def watch():
    delay = 15
    while True:
        try:
            report = cycle()
            if not report["linked"]:
                return
            delay = min(delay * 2, 300) if report.get("error") else 15
        except (OSError, ValueError):
            delay = min(delay * 2, 300)
        time.sleep(delay)


def sync_command(argv):
    parser = argparse.ArgumentParser(prog="agent coding sync")
    link = parser.add_mutually_exclusive_group()
    link.add_argument("--connect", action="store_true", help="link future jobs to your signed-in account")
    link.add_argument("--disconnect", action="store_true", help="pause delivery and leave future jobs local")
    parser.add_argument("--platform", help="development loopback origin for --connect")
    parser.add_argument("--adopt", metavar="ID", help="share an unlinked job with the linked account")
    parser.add_argument("--status", action="store_true", help="show local delivery state without network access")
    parser.add_argument("--watch", action="store_true", help="poll continuously, e.g. from a login service")
    args = parser.parse_args(argv)
    if ((args.platform and not args.connect) or (args.disconnect and (args.adopt or args.watch)) or
            (args.status and (args.connect or args.disconnect or args.adopt or args.watch))):
        parser.error("--platform requires --connect; --status is read-only")
    try:
        if args.connect:
            connect(origin(args.platform or default_platform()))
        if args.disconnect:
            with sync_lock():
                (state_directory() / DESTINATION).unlink(missing_ok=True)
        if args.adopt:
            adopt(args.adopt)
        if args.watch:
            watch()
            return 0
        report = cycle(send=not args.status)
        print(json.dumps(report))
        if not args.status:
            maybe_start_sync()
        return int("error" in report or any(row["state"] in {"error", "conflict", "rejected"} for row in report["jobs"]))
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    # The parent acquired the singleton lock before spawning. Keep it through the polling loop.
    with os.fdopen(int(sys.argv[1]), "a"):
        watch()
