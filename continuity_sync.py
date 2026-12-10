"""Opt-in synchronization of one explicit account and company per installation."""

from pathlib import Path
import json
import hashlib
import os
import secrets
from time import time
from urllib.parse import urlsplit
from uuid import UUID

import coding_sync
import conversation_events as events
import jobs
import oauth
from services import HTTPStatusError, request
from session import state_directory, write_private_json

STREAMS = ("company", "personal", "coding")
STREAM_IDENTITY_KEYS = {
    "company": "company_conversation_id",
    "personal": "personal_conversation_id",
    "coding": "coding_conversation_id",
}


def resolve_identity_streams(identity, scope):
    """Resolve supported stream kinds to conversation UUIDs from /api/v1/continuity/identity.

    Always includes 'company' and 'personal'. Includes 'coding' only when the server
    returns a non-empty 'coding_conversation_id' (older servers omit that key).
    """
    if not isinstance(identity, dict):
        raise ValueError("Invalid continuity identity payload.")
    same_owner = all(
        identity.get(field) is None or str(UUID(identity[field])) == scope[field]
        for field in ("tenant_id", "user_id")
        if field in scope
    )
    if not same_owner:
        return {
            kind: events.conversation_id({**scope, "kind": kind})
            for kind in ("company", "personal")
        }
    streams = {}
    for kind in ("company", "personal"):
        raw = identity.get(STREAM_IDENTITY_KEYS[kind])
        streams[kind] = str(UUID(raw)) if raw else events.conversation_id({**scope, "kind": kind})
    raw_coding = identity.get(STREAM_IDENTITY_KEYS["coding"])
    if raw_coding:
        streams["coding"] = str(UUID(raw_coding))
    return streams


def _mark_unavailable(scope, reason):
    folder = state_directory() / "continuity"
    for kind in STREAMS:
        view = {**scope, "kind": kind}
        if kind == "coding" and not (folder / (events.conversation_id(view) + ".sqlite3")).exists():
            continue
        with events.database(view) as db:
            events.set_meta(db, "unavailable", reason)


def platform_origin(value):
    # A deployment can explicitly pin one additional HTTPS staging service.
    if value and value == os.environ.get("AMOS_CONTINUITY_STAGING_ORIGIN"):
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                and parsed.password is None and not parsed.path and not parsed.query and not parsed.fragment
                and value == "https://" + parsed.netloc and not any(c.isspace() or c == chr(92) for c in value)):
            return value
    return coding_sync.origin(value)


def configured():
    return coding_sync.read_json(state_directory() / "continuity-link.json")


def linked():
    saved = coding_sync.read_json(state_directory() / "continuity-memberships.json")
    if saved is not None:
        return saved
    current = configured()
    return [current] if current else []


def profile_name(scope):
    return "amos-continuity-" + events.conversation_id({**scope, "kind": "company"})


def disconnect(scope=None):
    with coding_sync.sync_lock():
        current = {**scope, "kind": "company"} if scope and scope.get("origin") else configured()
        if not current:
            return
        others = [s for s in linked() if s != current]
        write_private_json(state_directory() / "continuity-memberships.json", others)
        if configured() == current:
            write_private_json(state_directory() / "continuity-link.json", others[0] if others else None)
        oauth.token_file(profile_name(current)).unlink(missing_ok=True)


def token(origin, login=False, scope=None):
    if not coding_sync.is_platform_origin(origin):
        platform_origin(origin)
        if origin.startswith("https://"):
            return os.environ["AMOS_CONTINUITY_STAGING_TOKEN"]
        return os.environ["AMOS_CONTINUITY_DEV_TOKEN"]
    profile = {
        "issuer": origin,
        "url": origin + "/mcp",
        "authorization_origin": coding_sync.APP_PLATFORM,
        "scopes": ["continuity:sync"],
        "token_env": "AMOS_CONTINUITY_TOKEN",
    }
    if login and not os.environ.get("AMOS_CONTINUITY_TOKEN"):
        oauth.login("amos-continuity", profile)
    return oauth.load_token(
        profile_name(scope) if scope and oauth.token_file(profile_name(scope)).exists() else "amos-continuity",
        profile,
    )


def connect(origin):
    base = platform_origin(origin)
    headers = {"Authorization": "Bearer " + token(base, login=True)}
    identity, _ = request(base + "/api/v1/continuity/identity", headers=headers, timeout=10)
    scope = {"kind": "company", "origin": base, **{k: str(UUID(identity[k])) for k in ("tenant_id", "user_id")}}
    resolve_identity_streams(identity, scope)
    with coding_sync.sync_lock():
        members = linked()
        if scope not in members:
            members.append(scope)
        if coding_sync.is_platform_origin(base) and not os.environ.get("AMOS_CONTINUITY_TOKEN"):
            oauth.token_file("amos-continuity").replace(oauth.token_file(profile_name(scope)))
        write_private_json(state_directory() / "continuity-memberships.json", members)
        write_private_json(state_directory() / "continuity-link.json", scope)
    return scope


def open_scope(scope):
    if scope.get("origin") and {**scope, "kind": "company"} not in linked():
        raise ValueError("Reconnect the company that owns this conversation before opening it.")


def sync_events(scope, api, *, conversation_id=None):
    conv = str(UUID(conversation_id)) if conversation_id else events.conversation_id(scope)
    with events.database(scope) as db:
        cursor = int(events.metadata(db, "cursor", 0))
        outbox = [
            json.loads(r[0])
            for r in db.execute("SELECT event FROM events WHERE pending=1 ORDER BY rowid LIMIT 100")
        ]
    # Apply deletions first, even when many pages accumulated while disconnected.
    more = True
    while more:
        batch = api(f"/continuity/events?after={cursor}&conversation_id={conv}")
        more = batch["more"]
        with events.database(scope) as db:
            for row in batch["events"]:
                if row["seq"] <= cursor:
                    raise ValueError("Invalid conversation cursor.")
                cursor = row["seq"]
                if row["event"]["conversation_id"] == conv:
                    events.put(db, row["event"], seq=cursor)
            events.set_meta(db, "cursor", cursor)
            events.set_meta(db, "unavailable", "reconciling" if more else "")
    for event in outbox:
        with events.database(scope) as db:
            if not db.execute("SELECT 1 FROM events WHERE id=? AND pending=1", (event["event_id"],)).fetchone():
                continue
        payload = event if event.get("conversation_id") == conv else {**event, "conversation_id": conv}
        ack = api("/continuity/events", payload)
        if ack["event_id"] != event["event_id"]:
            raise ValueError("Conversation acknowledgment mismatch.")
        with events.database(scope) as db:
            db.execute("UPDATE events SET seq=?,pending=0 WHERE id=?", (ack["seq"], event["event_id"]))
    return batch.get("worker_guidance_version") == 1


def proofs(job):
    keys = ("command", "exit_code", "status", "base", "patch_sha256", "examples")
    return [
        {k: r.get(k) for k in keys} for r in job.get("verification", []) if r.get("base") and r.get("patch_sha256")
    ]


def send_job_report(directory, job, device, api, *, guidance_enabled, conversation_id=None):
    path = directory / "worker-report-sync.json"
    saved = coding_sync.read_json(path) or {"key": secrets.token_hex(32), "revision": 0}
    conv = str(UUID(conversation_id)) if conversation_id else events.conversation_id(job["continuity"])
    report = {
        "device_id": device,
        "job_id": job["id"],
        "conversation_id": conv,
        "status": job["status"],
        "stage": job.get("phase") or "",
        "patch_sha256": job.get("patch_sha256"),
        "summary": (job.get("detail") or job.get("progress") or "")[:480],
        "checks": proofs(job),
    }
    if guidance_enabled:
        report["title"] = " ".join((job.get("task") or "").split())[:160]
        report["accepts_guidance"] = jobs.accepts_remote_guidance(job)
    digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
    if saved.get("digest") != digest:
        saved.update(digest=digest, revision=saved["revision"] + 1, sent=False)
        write_private_json(path, saved)
    if not saved.get("sent") or report.get("accepts_guidance"):
        ack = api("/continuity/jobs", {**report, "revision": saved["revision"]}, saved["key"])
        if ack.get("revision") != saved["revision"]:
            raise ValueError("Worker report acknowledgment mismatch.")
        for item in ack.get("guidance", []):
            identifier = str(UUID(item["instruction_id"]))
            try:
                jobs.steer_job(directory, item["text"], instruction_id=identifier)
                state = "received"
            except jobs.GuidanceClosed:
                state = "closed"
            receipt = {field: report[field] for field in ("conversation_id", "device_id", "job_id")}
            api(f"/continuity/job-guidance/{identifier}/receipt", {**receipt, "state": state}, saved["key"])
        saved["sent"] = len(ack.get("guidance", [])) < 32
        write_private_json(path, saved)


def sync_job(scope, directory, job, api, device, *, conversation_id=None):
    ledger = directory / "worker-decision-sync.json"
    record = coding_sync.read_json(ledger)
    b = job.get("blocker") or {}
    if job["status"] == "awaiting_decision" and b.get("required_authority") == "isolated_postgres":
        action = str(UUID(b["action_id"]))
        if not record or record["spec"]["action_id"] != action:
            conv = str(UUID(conversation_id)) if conversation_id else events.conversation_id(job["continuity"])
            record = {
                "spec": {
                    "action_id": action,
                    "job_id": job["id"],
                    "device_id": device,
                    "action": "isolated_postgres",
                    "binding": b["binding"],
                    "conversation_id": conv,
                    "base": job["base"],
                    "patch_sha256": job["patch_sha256"],
                    "checks": job["checks"],
                    "version": 1,
                    "expires_at": b["expires_at"],
                },
                "key": secrets.token_hex(32),
                "opened": False,
            }
            write_private_json(ledger, record)
    if not record or record.get("finished"):
        return
    spec = record["spec"]
    action = spec["action_id"]
    if not record["opened"]:
        if spec["expires_at"] <= time():
            return
        ack = api("/worker-decisions", spec, record["key"])
        if ack["action_id"] != action:
            raise ValueError("Worker decision acknowledgment mismatch.")
        record["opened"] = True
        write_private_json(ledger, record)
    remote = api("/worker-decisions/" + action)
    if remote["spec"] != spec:
        raise ValueError("Worker decision differs from its local authorization request.")
    status = remote["status"]
    if record.get("status") != status:
        record["status"] = status
        write_private_json(ledger, record)
    if status in {"expired", "declined"}:
        if job["status"] == "awaiting_decision" and b.get("action_id") == UUID(action).hex:
            if status == "declined":
                jobs.decline_decision(directory, b["action_id"])
            else:
                jobs.expire_decision(directory, b["action_id"])
        record["finished"] = True
        write_private_json(ledger, record)
        return
    if status == "pending":
        return

    def receipt(state):
        ack = api(
            "/worker-decisions/" + action + "/receipts",
            {
                "state": state,
                "binding": spec["binding"],
                "checks": proofs(job) if state in {"result_verified", "check_failed"} else [],
            },
            record["key"],
        )
        if ack["state"] != state:
            raise ValueError("Worker receipt acknowledgment mismatch.")
        record["status"] = state
        write_private_json(ledger, record)

    if status == "approved":
        write_private_json(directory / "approved-action.json", spec)
        receipt("worker_received")
        status = "worker_received"
    if status == "worker_received":
        if job["status"] == "awaiting_decision" and b.get("action_id") == UUID(action).hex:
            jobs.launch(
                directory, Path(__file__).with_name("harness.py"), resume=True, approve_action=b["action_id"]
            )
            return
        if job.get("replay_checks") and job["status"] == "interrupted":
            import worker_recovery

            if not worker_recovery.reconcile(directory, job) and not record.get("retried"):
                record["retried"] = True
                write_private_json(ledger, record)
                jobs.launch(directory, Path(__file__).with_name("harness.py"), resume=True, replay_checks=True)
            return
        if job.get("last_replay") != spec["binding"]:
            return
        # The isolated service was actually started and schema setup succeeded only
        # once an original acceptance command returned an exit status.
        if not job.get("replay_checks") and not any(
            r.get("exit_code") is not None for r in job.get("verification", [])
        ):
            receipt("environment_blocked")
            record["finished"] = True
            write_private_json(ledger, record)
            return
        if not any(r.get("exit_code") is not None for r in job.get("verification", [])) or job.get(
            "replay_checks"
        ):
            return
        receipt("action_applied")
        status = "action_applied"
    if status == "action_applied":
        checked = job.get("verification", [])
        passed = bool(
            checked
            and [r["command"] for r in checked] == job["checks"]
            and all(r["status"] == "passed" and r["patch_sha256"] == job["patch_sha256"] for r in checked)
        )
        receipt("result_verified" if passed else "check_failed")
    record["finished"] = True
    write_private_json(ledger, record)


def cycle():
    errors = []
    configured_scope = configured()
    synced_streams = []
    for scope in linked():
        try:
            streams = cycle_scope(scope)
            if scope == configured_scope or not synced_streams:
                synced_streams = list(streams or ())
        except (KeyError, ValueError, OSError) as error:
            errors.append(error)
    if errors:
        raise errors[0]
    return synced_streams


def cycle_scope(scope):
    with coding_sync.sync_lock():
        if scope not in linked():
            return []
        base = platform_origin(scope["origin"])
        try:
            try:
                signed_in = token(base, scope=scope)
            except (ValueError, OSError, KeyError):
                _mark_unavailable(scope, "sign-in")
                raise
            headers = {
                "Authorization": "Bearer " + signed_in,
                "X-AMOS-User": scope["user_id"],
                "X-AMOS-Tenant": scope["tenant_id"],
            }

            def api(path, data=None, key=None):
                extras = {"X-AMOS-Worker-Key": key} if key else {}
                return request(base + "/api/v1" + path, data, headers | extras, timeout=8)[0]

            identity = api("/continuity/identity")
            streams = resolve_identity_streams(identity, scope)
            guidance_enabled = sync_events(scope, api, conversation_id=streams["company"])
            for kind in ("personal", "coding"):
                if kind in streams:
                    sync_events({**scope, "kind": kind}, api, conversation_id=streams[kind])
            if "coding" not in streams:
                coding_view = {**scope, "kind": "coding"}
                coding_db = state_directory() / "continuity" / (events.conversation_id(coding_view) + ".sqlite3")
                if coding_db.exists():
                    with events.database(coding_view) as db:
                        if events.metadata(db, "unavailable") == "sign-in" and int(events.metadata(db, "cursor", 0)) == 0:
                            events.set_meta(db, "unavailable", "")
            with events.database(scope) as db:
                device = events.metadata(db, "device")
            active_scopes = [{**scope, "kind": kind} for kind in streams]
            job_errors = []
            for path in (state_directory() / "jobs").glob("*/job.json"):
                try:
                    job = jobs.read_job(path.parent)
                    if job.get("continuity") in active_scopes:
                        job_kind = job["continuity"]["kind"]
                        send_job_report(
                            path.parent,
                            job,
                            device,
                            api,
                            guidance_enabled=guidance_enabled,
                            conversation_id=streams[job_kind],
                        )
                        sync_job(scope, path.parent, job, api, device, conversation_id=streams[job_kind])
                except HTTPStatusError as exc:
                    if exc.status in (401, 403):
                        raise
                    job_errors.append(exc)
                except (KeyError, ValueError, OSError) as exc:
                    job_errors.append(exc)
            decisions = api("/worker-decisions")["decisions"]
            for kind in ("personal", "coding", "company"):
                if kind not in streams:
                    continue
                view = {**scope, "kind": kind}
                conv = streams[kind]
                jobs_feed = api("/continuity/jobs?conversation_id=" + conv)["jobs"]
                same = [d for d in decisions if d["spec"].get("conversation_id") == conv]
                with events.database(view) as db:
                    events.set_meta(
                        db,
                        "work",
                        json.dumps({"as_of": int(time()), "decisions": same, "worker_reports": jobs_feed}),
                    )
            if job_errors:
                raise job_errors[0]
            return list(streams)
        except HTTPStatusError as exc:
            if exc.status in (401, 403):
                _mark_unavailable(scope, "membership")
            raise
