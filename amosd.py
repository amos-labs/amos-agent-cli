#!/usr/bin/env python3
"""Always-on headless AMOS supervisor daemon (amosd): advances DAGs, watches background jobs, runs scheduled routines, and serves a local loopback control API."""
import argparse
from datetime import datetime
import fcntl
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
from time import monotonic, sleep, time
import urllib.error
import urllib.parse
import urllib.request

import company_brain
import dag_runner
import jobs
import model_router
import morning_triage

HERE = Path(__file__).resolve().parent


def daemon_lock_path():
    return company_brain.state_directory() / "amosd.lock"


def daemon_status_path():
    return company_brain.state_directory() / "amosd_status.json"


def cockpit_status_path():
    override = os.environ.get("AMOS_STATE_DIR")
    if override:
        return Path(override).expanduser() / "cockpit_status.json"
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return root / "amos" / "cockpit_status.json"


_SAFE_SESSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SAFE_AGENT = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


def cockpit_snapshot(records, scope, *, now, synced, failed, max_age):
    active = blocked = pending = 0
    items = []
    for job in records:
        if job.get("private") or job.get("continuity") != scope:
            continue
        state = job.get("status")
        if state == "awaiting_decision":
            pending += 1
        elif state in jobs.ACTIVE:
            active += 1
        elif state in {"blocked", "stalled", "awaiting_answer", "interrupted", "awaiting_approval"}:
            if max_age and now - (job.get("updated") or 0) > max_age:
                continue
            blocked += 1
        else:
            continue
        owner = str(job.get("owner") or "")
        agent = str(job.get("agent") or "")
        items.append({
            "job_id": str(job.get("id", ""))[:12],
            "stage": state,
            "label": str(job.get("title") or job.get("task") or "Worker")[:100],
            "session": owner if _SAFE_SESSION.fullmatch(owner) else "",
            "agent": agent if _SAFE_AGENT.fullmatch(agent) else "",
        })
    items.sort(key=lambda i: (i["stage"] != "awaiting_decision", i["job_id"]))
    return {"schema_version": 1, "updated_at": now, "daemon_pid": os.getpid(),
            "active_scope": scope.get("kind", "company") if scope else "local",
            "tenant_id": scope.get("tenant_id") if scope else None,
            "continuity": "local" if not scope else "offline" if failed else "linked" if synced else "connecting",
            "running_jobs": active, "blocked_jobs": blocked, "pending_decisions": pending,
            "items": items[:12]}


def daemon_token_path():
    return company_brain.state_directory() / "amosd.token"


def routines_path():
    return company_brain.state_directory() / "amosd_routines.json"


def organism_traces_cursor_path():
    return company_brain.state_directory() / "organism_traces_cursor.json"


DEFAULT_WATCHDOG_MAX_AGE_SECONDS = 24 * 3600

DEFAULT_ROUTINES = [
    {"name": "morning_triage", "handler": "morning_triage", "at_time": "07:30", "dispatch_synthesis": True, "enabled": True},
    {"name": "executive_brief", "handler": "executive_brief", "interval_seconds": 14400, "enabled": True},
    {"name": "sync_offline_reviews", "handler": "sync_offline_reviews", "interval_seconds": 300, "enabled": True},
    {"name": "sync_organism_traces", "handler": "sync_organism_traces", "interval_seconds": 300, "enabled": True},
]


def _routine_is_due(routine, current):
    """Return True when an enabled routine is due by daily local wall-clock at_time ('HH:MM') or interval_seconds."""
    last_run = float(routine.get("last_run", 0.0) or 0.0)
    at_time = routine.get("at_time")
    if isinstance(at_time, str) and ":" in at_time:
        parts = at_time.strip().split(":", 1)
        try:
            hour = int(parts[0])
            minute = int(parts[1])
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                now_dt = datetime.fromtimestamp(current)
                scheduled_today = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()
                return current >= scheduled_today and last_run < scheduled_today
        except (ValueError, OSError, OverflowError):
            pass
    interval = max(10, int(routine.get("interval_seconds", 3600)))
    return (current - last_run) >= interval


def load_or_create_token():
    path = daemon_token_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return token


def load_routines():
    path = routines_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            existing = {item.get("name") for item in data if isinstance(item, dict)}
            merged = list(data)
            for default_item in DEFAULT_ROUTINES:
                if default_item["name"] not in existing:
                    merged.append(dict(default_item))
            return merged
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return [dict(item) for item in DEFAULT_ROUTINES]


def save_routines(items):
    path = routines_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    model_router.write_private_json(path, items, newline=True)


def notify_desktop(title, body, *, urgent=False):
    """Deliver a short notification through the desktop session."""
    omarchy = shutil.which("omarchy-notification-send")
    program = omarchy or shutil.which("notify-send")
    if not program or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False
    urgency = "critical" if urgent else "normal"
    try:
        subprocess.run(
            [program, "-u", urgency, "--app-name", "AMOS", title[:120], body[:300]],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def scan_all_jobs():
    """Inspect all persisted background jobs across all owners without requiring an open terminal."""
    root = company_brain.state_directory() / "jobs"
    if not root.is_dir():
        return []
    found = []
    for path in root.glob("*/job.json"):
        try:
            found.append(jobs.inspect_job(path.parent))
        except Exception:
            continue
    return found


def daemon_tick_lock_path():
    return company_brain.state_directory() / "amosd_tick.lock"


def default_job_dispatcher(dag, node):
    """Launch a real detached background worker job matching jobs.create_job & execute_job_stage contracts."""
    pre_id = (node.get("job_id") or "").strip() or None
    if pre_id:
        existing_dir = jobs.job_directory(pre_id)
        if (existing_dir / "job.json").exists():
            existing = jobs.inspect_job(existing_dir)
            if existing.get("status") == "created":
                existing = jobs.launch(existing_dir, HERE / "harness.py")
            st = existing.get("status")
            if st == "completed":
                return {"status": "completed", "job_id": pre_id, "summary": existing.get("result") or "Completed"}
            if st in {"failed", "blocked", "cancelled", "interrupted"}:
                return {"status": "failed", "job_id": pre_id, "summary": existing.get("detail") or st}
            return {"status": "running", "job_id": pre_id}

    config_path = HERE / "providers.json"
    config = model_router.load_providers_config(config_path)
    agent = node.get("agent") or "coding"
    node_provider = (node.get("provider") or "").strip()
    node_model = (node.get("model") or "").strip()
    if node_provider:
        provider = node_provider
        profile = config.get("profiles", {}).get(provider) or {}
        model = node_model or model_router.resolved_model_id(profile) or "qwen4-35b-a3b-q6-128k"
    else:
        provider, model = model_router.select_primary(config, None, agent)
        profile = config.get("profiles", {}).get(provider) or {}
        model = node_model or model or model_router.resolved_model_id(profile) or "qwen4-35b-a3b-q6-128k"
    orch_provider, orch_model = model_router.select_primary(config, None, "orchestrator")
    orch_profile = config.get("profiles", {}).get(orch_provider) or {}
    orch_model = orch_model or model_router.resolved_model_id(orch_profile) or model
    repo_path = Path(node.get("repo") or os.getcwd()).expanduser().resolve()
    task_text = (node.get("task") or dag["objective"]).strip()
    upstream = node.get("upstream_summaries") or {}
    if upstream:
        lines = [f"- {dep}: {str(text).strip()}" for dep, text in upstream.items() if str(text).strip()]
        if lines:
            task_text = task_text + "\n\nUpstream outputs from completed dependencies:\n" + "\n".join(lines)
    snapshot = {
        "version": 1,
        "mode": agent,
        "repo": str(repo_path),
        "pending": None,
        "history": [],
        "projects": {},
        "workspaces": {agent: str(repo_path)},
        "checkpoints": {},
        "agent_models": {},
        "custom_agents": {},
        "agent_settings": {},
        "agent_memories": {},
        "agent_proposals": {},
        "mcp_enabled": [],
        "mcp_disabled": [],
        "mcp_allow": {},
    }
    job = jobs.create_job(
        HERE / "harness.py",
        f"dag:{dag['id']}",
        snapshot,
        identifier=pre_id,
        agent=agent,
        task=task_text,
        repo=str(repo_path),
        provider=provider,
        model=model,
        profiles=str(config_path),
        orchestrator=[orch_provider, orch_model],
        **({"effort": node["effort"]} if node.get("effort") else {}),
        base=None,
        github=None,
        web=False,
        mcp=[],
        max_turns=30,
        keep_awake=False,
        checks=[],
        edit=False,
        resume=False,
    )
    return {"status": "running", "job_id": job["id"]}


class Supervisor:
    def __init__(self, *, brain=None, dags=None, dispatcher=None, enable_desktop_notify=False,
                 watchdog_max_age_seconds=None):
        self.brain = brain if brain is not None else company_brain.CompanyBrain()
        self.dags = dags if dags is not None else dag_runner.DAGStore(brain=self.brain)
        self.dispatcher = dispatcher if dispatcher is not None else default_job_dispatcher
        self.enable_desktop_notify = enable_desktop_notify
        if watchdog_max_age_seconds is None:
            env_age = os.environ.get("AMOSD_WATCHDOG_MAX_AGE_SECONDS", "").strip()
            try:
                watchdog_max_age_seconds = float(env_age) if env_age else DEFAULT_WATCHDOG_MAX_AGE_SECONDS
            except ValueError:
                watchdog_max_age_seconds = DEFAULT_WATCHDOG_MAX_AGE_SECONDS
        self.watchdog_max_age_seconds = max(0.0, float(watchdog_max_age_seconds))
        self._tick_lock = threading.Lock()
        self.sync_thread = None
        self.sync_error = None
        self.last_synced_scope = None
        self.last_synced_streams = []
        self.cockpit = {}
        self.ticks = 0
        self.last_tick = 0.0

    def _sync_continuity(self):
        import continuity_sync
        try:
            scope = continuity_sync.configured()
            synced = continuity_sync.cycle()
            self.last_synced_scope = scope
            self.last_synced_streams = list(synced) if synced else []
            self.sync_error = None
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            self.sync_error = type(error).__name__

    def _poll_job(self, job_id):
        try:
            directory = jobs.job_directory(job_id)
            return jobs.inspect_job(directory)
        except Exception:
            return None

    def run_morning_triage(self, *, dispatch_synthesis=True, auto_tick=True, now=None):
        return morning_triage.run_morning_triage(
            self.brain,
            supervisor=self,
            dags=self.dags,
            dispatch_synthesis=bool(dispatch_synthesis),
            auto_tick=bool(auto_tick),
            enable_desktop_notify=self.enable_desktop_notify,
            notify_fn=notify_desktop,
            now=now,
        )

    def sync_organism_traces(self, *, config=None, trace_path=None, cursor_path=None, platform_origin=None):
        """POST unsynced verified organism_traces.jsonl entries with training_payload to /api/v1/apps/episodes."""
        import coding_sync
        import oauth
        import services

        t_path = Path(trace_path) if trace_path is not None else company_brain.organism_trace_path()
        if not t_path.is_file():
            return {"synced": 0, "cursor": 0}
        c_path = Path(cursor_path) if cursor_path is not None else organism_traces_cursor_path()
        cursor = 0
        if c_path.is_file():
            try:
                saved = json.loads(c_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    cursor = max(0, int(saved.get("line_index", 0) or 0))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                cursor = 0

        lines = t_path.read_text(encoding="utf-8").splitlines()
        if cursor > len(lines):
            cursor = 0
        if cursor == len(lines):
            return {"synced": 0, "cursor": cursor}

        cfg = config if config is not None else model_router.load_providers_config(HERE / "providers.json")
        amos_profile = ((cfg or {}).get("mcp") or {}).get("amos") or {}
        raw_origin = (
            (platform_origin or "").strip()
            or os.environ.get("AMOS_BASE_URL", "").strip()
            or str(amos_profile.get("issuer") or "").strip()
            or coding_sync.default_platform()
        ).rstrip("/")
        try:
            base = coding_sync.origin(raw_origin)
        except ValueError:
            return {"synced": 0, "cursor": cursor, "deferred": True, "error": "invalid_platform_origin"}

        token = None
        synced = 0
        new_cursor = cursor
        deferred_error = ""

        for idx in range(cursor, len(lines)):
            raw_line = lines[idx].strip()
            if not raw_line:
                new_cursor = idx + 1
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                new_cursor = idx + 1
                continue
            if not isinstance(entry, dict) or entry.get("verifier_outcome") != "passed":
                new_cursor = idx + 1
                continue
            checks = entry.get("checks")
            if not isinstance(checks, list) or not checks or not all(
                isinstance(c, dict) and c.get("status") in {"completed", "passed"} for c in checks
            ):
                new_cursor = idx + 1
                continue
            payload = entry.get("training_payload")
            if (
                not isinstance(payload, dict)
                or payload.get("holdout") is True
                or not isinstance(payload.get("user"), str)
                or not payload["user"].strip()
                or not isinstance(payload.get("assistant"), str)
                or not payload["assistant"].strip()
            ):
                new_cursor = idx + 1
                continue

            if token is None:
                try:
                    profile_for_token = {
                        "issuer": amos_profile.get("issuer") or base,
                        "url": amos_profile.get("url") or (base + "/mcp"),
                        "authorization_origin": amos_profile.get("authorization_origin") or coding_sync.APP_PLATFORM,
                        "token_env": amos_profile.get("token_env") or "AMOS_ACCESS_TOKEN",
                    }
                    token = oauth.load_token("amos", profile_for_token)
                except Exception as exc:
                    deferred_error = str(exc)
                    break

            episode_id = str(entry.get("episode_id") or f"trace-{idx}")
            task_family = str(payload.get("task_family") or f"amosd-{entry.get('role') or 'ops'}")
            body = {
                "app_slug": "amosd-cli",
                "episode_key": episode_id,
                "task_family": task_family,
                "objective": payload["user"],
                "final_output": {"assistant": payload["assistant"]},
                "verified_outcome": "pass",
            }
            rejected_attempt = str(payload.get("rejected_attempt") or "").strip()
            critique = str(payload.get("checker_critique") or payload.get("rejection_reason") or "").strip()
            if rejected_attempt:
                body["initial_draft"] = {"assistant": rejected_attempt}
                body["was_edited"] = True
                body["decision"] = "repaired_after_checker_critique"
                if critique:
                    body["rationale"] = critique[:15000]
            elif critique:
                body["rationale"] = critique[:15000]
            if payload.get("patch_sha256"):
                body["receipt_hash"] = str(payload["patch_sha256"])[:200]
            try:
                services.request(
                    base + "/api/v1/apps/episodes",
                    body,
                    {"Authorization": f"Bearer {token}"},
                    timeout=10,
                    retries=0,
                )
                synced += 1
                new_cursor = idx + 1
            except services.HTTPStatusError as exc:
                if exc.status == 409:
                    # Idempotent duplicate episode_key already ingested on platform.
                    new_cursor = idx + 1
                    continue
                deferred_error = str(exc)
                break
            except Exception as exc:
                deferred_error = str(exc)
                break

        if new_cursor != cursor:
            c_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            model_router.write_private_json(c_path, {"line_index": new_cursor, "updated_at": time()}, newline=True)
        result = {"synced": synced, "cursor": new_cursor}
        if deferred_error:
            result["deferred"] = True
            result["error"] = deferred_error
        return result

    def _run_due_routines(self, current):
        routines = load_routines()
        executed = []
        changed = False
        for routine in routines:
            if not routine.get("enabled", True):
                continue
            if not _routine_is_due(routine, current):
                continue
            interval = max(10, int(routine.get("interval_seconds", 3600)))
            handler = routine.get("handler")
            if handler == "morning_triage":
                try:
                    self.run_morning_triage(
                        dispatch_synthesis=bool(routine.get("dispatch_synthesis", True)),
                        auto_tick=False,
                        now=current,
                    )
                except Exception:
                    pass
            elif handler == "executive_brief":
                brief = self.brain.format_brief(now=current)
                self.brain.enqueue_decision(
                    source="amosd", kind="executive_brief", priority="digest",
                    title="Scheduled AMOS Cross-Company Executive Brief",
                    detail=brief[:1800],
                    ref_id=f"brief:{int(current // interval)}",
                )
            elif handler == "sync_offline_reviews":
                try:
                    from coding_sync import maybe_start_sync
                    maybe_start_sync()
                except Exception:
                    pass
            elif handler == "sync_organism_traces":
                try:
                    self.sync_organism_traces()
                except Exception:
                    pass
            routine["last_run"] = current
            executed.append(routine["name"])
            changed = True
        if changed:
            save_routines(routines)
        return executed

    def _active_dag_job_ids(self):
        active_ids = set()
        try:
            for dag in self.dags.list_dags(active_only=True):
                for node in dag.get("nodes") or []:
                    if node.get("job_id"):
                        active_ids.add(node["job_id"])
        except Exception:
            pass
        return active_ids

    def _watch_jobs(self, *, now=None, records=None):
        current = time() if now is None else float(now)
        notified = []
        active_dag_jobs = self._active_dag_job_ids()
        existing_open = self.brain.list_inbox(status="open", limit=200)
        watchdog_open_by_ref = {}
        for item in existing_open:
            if item["source"] == "amosd:job_watchdog" and item.get("ref_id"):
                watchdog_open_by_ref.setdefault(item["ref_id"], []).append(item)
        for index, job in enumerate(scan_all_jobs() if records is None else records):
            jid = job.get("id")
            status = job.get("status")
            if not jid or not status:
                continue
            cause=(job.get("blocker") or {}).get("error_code")
            if status=="blocked" and cause=="ruby_missing" and job.get("repaired_environment")!=cause and not job.get("coding_cli"):
                import worker_env
                directory=jobs.job_directory(jid)
                try:
                    if worker_env.ruby_runtime(directory/"worktree"):
                        job=jobs.launch(directory,HERE/"harness.py",resume=True,
                                        replay_checks=bool(job.get("patch_sha256")),repaired_environment=cause)
                        status=job["status"]
                except (ValueError,OSError):
                    pass
            if status=="interrupted" and job.get("replay_checks") and not (job.get("continuity") or {}).get("origin"):
                import worker_recovery
                directory=jobs.job_directory(jid)
                try:
                    if worker_recovery.reconcile(directory,job):
                        job=jobs.read_job(directory)
                    elif not job.get("automatic_restarts") and not job.get("coding_cli"):
                        job=jobs.launch(directory,HERE/"harness.py",resume=True,replay_checks=True,automatic_recovery=True)
                    status=job["status"]
                except (OSError,ValueError):
                    pass
            if status == "awaiting_decision" and (job.get("blocker") or {}).get("expires_at", current+1) <= current:
                job = jobs.expire_decision(jobs.job_directory(jid),job["blocker"]["action_id"])
                status = job["status"]
            if (status == "running" and job.get("heartbeat")
                    and current - job["heartbeat"]["updated_at"] > 90):
                status = job["status"] = "stalled"
                job["detail"] = "Worker still owns its lock but has stopped sending heartbeats. Last progress: " + job["heartbeat"].get("progress","")
            if records is not None:
                records[index] = job
            if status in {"completed", "cancelled", "failed"}:
                for open_item in watchdog_open_by_ref.get(jid, ()):
                    try:
                        self.brain.resolve_decision(open_item["id"], f"auto-resolved: job {jid} is now {status}")
                    except ValueError:
                        pass
                continue
            if status in {"awaiting_answer", "awaiting_decision", "awaiting_approval", "blocked", "interrupted", "stalled"}:
                updated = job.get("updated")
                if (
                    jid not in active_dag_jobs
                    and self.watchdog_max_age_seconds > 0
                    and isinstance(updated, (int, float))
                    and (current - float(updated)) > self.watchdog_max_age_seconds
                ):
                    continue
                title = f"Worker {jid} ({job.get('agent', 'worker')}) is {status}"
                detail = job.get("detail") or job.get("task") or ""
                # Deduplicated by (source, kind, ref_id) in SQLite so restarts/manual ticks never spam.
                already_open = any(i["kind"] == status for i in watchdog_open_by_ref.get(jid, ()))
                self.brain.enqueue_decision(
                    source="amosd:job_watchdog", kind=status, priority="urgent",
                    title=title, detail=detail[:1500], ref_id=jid, deduplicate=True,
                )
                if not already_open:
                    if self.enable_desktop_notify:
                        notify_desktop("AMOS needs your attention", "Open the worker inbox to review.", urgent=True)
                    notified.append((jid, status))
        return notified

    def tick(self, *, now=None, trace_path=None):
        lock_path = daemon_tick_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._tick_lock:
            with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                try:
                    current = time() if now is None else now
                    import continuity_sync
                    if continuity_sync.configured() and (not self.sync_thread or not self.sync_thread.is_alive()):
                        self.sync_thread = threading.Thread(target=self._sync_continuity, daemon=True)
                        self.sync_thread.start()
                    records = scan_all_jobs()
                    watched = self._watch_jobs(now=current, records=records)
                    dags = self.dags.tick_all(
                        dispatcher=self.dispatcher, poll_job=self._poll_job, now=current, trace_path=trace_path
                    )
                    routines = self._run_due_routines(current)
                    self.ticks += 1
                    self.last_tick = current
                    status = {
                        "pid": os.getpid(),
                        "alive": True,
                        "ticks": self.ticks,
                        "last_tick": current,
                        "active_dags": len([d for d in dags if d and d["status"] not in dag_runner.TERMINAL_DAG_STATES]),
                        "open_inbox": len(self.brain.list_inbox(status="open")),
                        "offline_mode": model_router.effective_routing({}).get("offline_mode", False),
                        "routines_ran": routines,
                        "job_alerts": len(watched), "continuity_error": self.sync_error,
                        "continuity_streams": list(self.last_synced_streams),
                    }
                    scope = continuity_sync.configured()
                    snapshot = cockpit_snapshot(records, scope, now=current, synced=self.last_synced_scope == scope,
                                                failed=self.sync_error,
                                                max_age=self.watchdog_max_age_seconds)
                    cockpit_file = cockpit_status_path()
                    cockpit_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    model_router.write_private_json(cockpit_file, snapshot, newline=True)
                    self.cockpit = {k: snapshot[k] for k in ("running_jobs", "blocked_jobs", "pending_decisions", "continuity")}
                    status.update(self.cockpit)
                    status_path = daemon_status_path()
                    status_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    model_router.write_private_json(status_path, status, newline=True)
                    return status
                finally:
                    fcntl.flock(guard, fcntl.LOCK_UN)

    def submit_ask(self, prompt, *, title="", agent="orchestrator", repo="", tenant_id="",
                   provider="", model="", energy_budget=100, wall_clock_budget_s=1800.0, auto_tick=True):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Provide a non-empty prompt.")
        prompt = prompt.strip()
        if len(prompt) > 4000:
            raise ValueError("Prompt must be 4000 characters or fewer.")
        title_str = dag_runner._require_str(title, "title", default="").strip()
        agent_name = dag_runner._require_str(agent, "agent", default="orchestrator").strip() or "orchestrator"
        repo_str = dag_runner._require_str(repo, "repo", default="").strip()
        tenant_str = dag_runner._require_str(tenant_id, "tenant_id", default="").strip()
        provider_str = dag_runner._require_str(provider, "provider", default="").strip()
        model_str = dag_runner._require_str(model, "model", default="").strip()
        energy_budget = dag_runner._require_int(energy_budget, "energy_budget", minimum=1)
        wall_clock_budget_s = dag_runner._require_positive_finite_float(wall_clock_budget_s, "wall_clock_budget_s")
        clean_title = title_str or prompt.splitlines()[0][:120]
        dag_id = self.dags.create_dag(
            clean_title,
            prompt[:2000],
            [{
                "name": "respond",
                "kind": "agent",
                "agent": agent_name,
                "task": prompt,
                "repo": repo_str,
                "provider": provider_str,
                "model": model_str,
                "energy_cost": 10,
            }],
            tenant_id=tenant_str,
            energy_budget=energy_budget,
            wall_clock_budget_s=wall_clock_budget_s,
        )
        if auto_tick:
            self.tick()
        dag = self.dags.get_dag(dag_id)
        job_id = ""
        if dag and dag.get("nodes"):
            job_id = dag["nodes"][0].get("job_id") or ""
        return {
            "dag_id": dag_id,
            "job_id": job_id,
            "status": dag["status"] if dag else "pending",
            "dag": dag,
        }

    def submit_dag(self, *, title, objective="", nodes=None, tenant_id="", energy_budget=100,
                   wall_clock_budget_s=3600.0, auto_tick=True):
        title = dag_runner._require_str(title, "title", default="")
        objective = dag_runner._require_str(objective, "objective", default="")
        tenant_str = dag_runner._require_str(tenant_id, "tenant_id", default="").strip()
        energy_budget = dag_runner._require_int(energy_budget, "energy_budget", minimum=1)
        wall_clock_budget_s = dag_runner._require_positive_finite_float(wall_clock_budget_s, "wall_clock_budget_s")
        if not isinstance(nodes, list) or not nodes:
            raise ValueError("Provide a non-empty list of DAG nodes.")
        dag_id = self.dags.create_dag(
            title,
            objective or title,
            nodes,
            tenant_id=tenant_str,
            energy_budget=energy_budget,
            wall_clock_budget_s=wall_clock_budget_s,
        )
        if auto_tick:
            self.tick()
        return {"dag_id": dag_id, "dag": self.dags.get_dag(dag_id)}

    def inspect_job_public(self, job_id):
        directory = jobs.job_directory(job_id)
        if not (directory / "job.json").exists():
            raise LookupError(f"Job not found: {job_id}")
        job = jobs.inspect_job(directory)
        return {
            "id": job["id"],
            "owner": job.get("owner", ""),
            "agent": job.get("agent", ""),
            "status": job.get("status", ""),
            "provider": job.get("provider", ""),
            "model": job.get("model", ""),
            "repo": job.get("repo", ""),
            "task": job.get("task", ""),
            "progress": job.get("progress", ""),
            "detail": job.get("detail", ""),
            "result": job.get("result", ""),
            "updated": job.get("updated"),
            "pending_question": jobs.pending_question(job),
        }

    def answer_job(self, job_id, *, answer, question_id=None):
        directory = jobs.job_directory(job_id)
        if not (directory / "job.json").exists():
            raise LookupError(f"Job not found: {job_id}")
        job = jobs.inspect_job(directory)
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Provide a non-empty answer.")
        if question_id is not None and not isinstance(question_id, str):
            raise ValueError("question_id must be a string.")
        qid = (question_id or "").strip()
        if not qid:
            pending = jobs.pending_question(job)
            if not pending:
                raise ValueError("This job has no pending question.")
            qid = pending["id"]
        jobs.launch(directory, HERE / "harness.py", answer=(qid, answer.strip()))
        for item in self.brain.list_inbox(status="open", limit=200):
            if item["source"] == "amosd:job_watchdog" and item.get("ref_id") == job_id and item.get("kind") == "awaiting_answer":
                try:
                    self.brain.resolve_decision(item["id"], f"answered via amosd comms API (question {qid})")
                except ValueError:
                    pass
        return self.inspect_job_public(job_id)

    def steer_job(self, job_id, message):
        directory = jobs.job_directory(job_id)
        if not (directory / "job.json").exists():
            raise LookupError(f"Job not found: {job_id}")
        if not isinstance(message, str):
            raise ValueError("Provide a correction of 1–4000 characters.")
        count = jobs.steer_job(directory, message)
        return {"job_id": job_id, "queued_guidance": count}


class _ThreadedLoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


MAX_REQUEST_BODY_BYTES = 262144


def start_control_server(supervisor, *, port=0, token=None):
    """Start a loopback-only authenticated HTTP status/control/comms API for CLI, Omarchy bar, and AMOS Desktop."""
    expected_token = token or load_or_create_token()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _authorized(self):
            auth = self.headers.get("Authorization", "")
            return secrets.compare_digest(auth, f"Bearer {expected_token}")

        def _send_json(self, code, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self):
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                length = int(raw_len)
            except ValueError:
                raise ValueError("Invalid Content-Length header.") from None
            if length < 0:
                raise ValueError("Invalid Content-Length header.")
            if length > MAX_REQUEST_BODY_BYTES:
                if length <= MAX_REQUEST_BODY_BYTES * 4:
                    self.rfile.read(length)
                else:
                    self.close_connection = True
                raise OverflowError(f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("Request body must be valid UTF-8 JSON.") from None
            if not isinstance(data, dict):
                raise ValueError("Request body must be a JSON object.")
            return data

        def do_GET(self):
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = urllib.parse.parse_qs(parsed.query)
            segments = [urllib.parse.unquote(seg) for seg in path.strip("/").split("/") if seg]
            try:
                if path == "/status":
                    self._send_json(200, {
                        **supervisor.cockpit,
                        "ticks": supervisor.ticks,
                        "last_tick": supervisor.last_tick,
                        "open_inbox": len(supervisor.brain.list_inbox(status="open")),
                        "active_dags": len(supervisor.dags.list_dags(active_only=True)),
                        "routing": model_router.load_routing_overrides(),
                        "continuity_streams": list(supervisor.last_synced_streams),
                    })
                elif path == "/inbox":
                    raw_status = (query.get("status", ["open"])[0] or "open").strip().lower()
                    if raw_status == "all":
                        status_filter = None
                    elif raw_status in {"open", "resolved"}:
                        status_filter = raw_status
                    else:
                        raise ValueError("status query parameter must be open, resolved, or all.")
                    self._send_json(200, {"items": supervisor.brain.list_inbox(status=status_filter)})
                elif path == "/dags":
                    active_only = (query.get("active", ["0"])[0] or "0").strip().lower() in {"1", "true", "yes"}
                    self._send_json(200, {"dags": supervisor.dags.list_dags(active_only=active_only)})
                elif len(segments) == 2 and segments[0] == "dags":
                    dag = supervisor.dags.get_dag(segments[1])
                    if dag is None:
                        raise LookupError(f"DAG not found: {segments[1]}")
                    self._send_json(200, {"dag": dag})
                elif len(segments) == 2 and segments[0] == "jobs":
                    self._send_json(200, {"job": supervisor.inspect_job_public(segments[1])})
                elif path == "/brief":
                    self._send_json(200, supervisor.brain.cross_company_brief())
                else:
                    self._send_json(404, {"error": "not_found"})
            except LookupError as exc:
                self._send_json(404, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception:
                self._send_json(500, {"error": "internal_error"})

        def do_POST(self):
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            segments = [urllib.parse.unquote(seg) for seg in path.strip("/").split("/") if seg]
            try:
                body = self._read_json_body()
                if path == "/tick":
                    self._send_json(200, supervisor.tick())
                elif path == "/triage":
                    dispatch_synthesis = body.get("dispatch_synthesis", True)
                    if not isinstance(dispatch_synthesis, bool):
                        raise ValueError("dispatch_synthesis must be a boolean.")
                    auto_tick = body.get("auto_tick", True)
                    if not isinstance(auto_tick, bool):
                        raise ValueError("auto_tick must be a boolean.")
                    result = supervisor.run_morning_triage(
                        dispatch_synthesis=dispatch_synthesis,
                        auto_tick=auto_tick,
                    )
                    self._send_json(200, result)
                elif path == "/ask":
                    auto_tick = body.get("auto_tick", True)
                    if not isinstance(auto_tick, bool):
                        raise ValueError("auto_tick must be a boolean.")
                    result = supervisor.submit_ask(
                        body.get("prompt"),
                        title=body.get("title", ""),
                        agent=body.get("agent", "orchestrator"),
                        repo=body.get("repo", ""),
                        tenant_id=body.get("tenant_id", ""),
                        provider=body.get("provider", ""),
                        model=body.get("model", ""),
                        energy_budget=body.get("energy_budget", 100),
                        wall_clock_budget_s=body.get("wall_clock_budget_s", 1800.0),
                        auto_tick=auto_tick,
                    )
                    self._send_json(202, result)
                elif path == "/dags":
                    auto_tick = body.get("auto_tick", True)
                    if not isinstance(auto_tick, bool):
                        raise ValueError("auto_tick must be a boolean.")
                    result = supervisor.submit_dag(
                        title=body.get("title", ""),
                        objective=body.get("objective", ""),
                        nodes=body.get("nodes"),
                        tenant_id=body.get("tenant_id", ""),
                        energy_budget=body.get("energy_budget", 100),
                        wall_clock_budget_s=body.get("wall_clock_budget_s", 3600.0),
                        auto_tick=auto_tick,
                    )
                    self._send_json(201, result)
                elif len(segments) == 4 and segments[0] == "dags" and segments[2] == "gates":
                    dag_id, gate_name = segments[1], segments[3]
                    approved = body.get("approved", True)
                    if not isinstance(approved, bool):
                        raise ValueError("approved must be a boolean.")
                    auto_tick = body.get("auto_tick", True)
                    if not isinstance(auto_tick, bool):
                        raise ValueError("auto_tick must be a boolean.")
                    note = body.get("note", "")
                    if not isinstance(note, str):
                        raise ValueError("note must be a string.")
                    if supervisor.dags.get_dag(dag_id) is None:
                        raise LookupError(f"DAG not found: {dag_id}")
                    supervisor.dags.approve_gate(dag_id, gate_name, approved=approved, note=note)
                    if auto_tick:
                        supervisor.tick()
                    self._send_json(200, {"dag": supervisor.dags.get_dag(dag_id)})
                elif len(segments) == 3 and segments[0] == "inbox" and segments[2] == "resolve":
                    item_id = segments[1]
                    resolution = body.get("resolution", "")
                    if not isinstance(resolution, str) or not resolution.strip():
                        raise ValueError("Provide a non-empty resolution.")
                    try:
                        supervisor.brain.resolve_decision(item_id, resolution)
                    except ValueError as exc:
                        if "not found" in str(exc).lower():
                            raise LookupError(str(exc)) from None
                        raise
                    self._send_json(200, {"resolved": True, "item_id": item_id})
                elif len(segments) == 3 and segments[0] == "jobs" and segments[2] == "answer":
                    job_id = segments[1]
                    result = supervisor.answer_job(
                        job_id,
                        answer=body.get("answer"),
                        question_id=body.get("question_id"),
                    )
                    self._send_json(200, {"job": result})
                elif len(segments) == 3 and segments[0] == "jobs" and segments[2] == "steer":
                    job_id = segments[1]
                    result = supervisor.steer_job(job_id, body.get("message"))
                    self._send_json(200, result)
                else:
                    self._send_json(404, {"error": "not_found"})
            except OverflowError as exc:
                self._send_json(413, {"error": str(exc)})
            except LookupError as exc:
                self._send_json(404, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception:
                self._send_json(500, {"error": "internal_error"})

        def log_message(self, *args):
            pass

    server = _ThreadedLoopbackServer(("127.0.0.1", int(port)), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, expected_token


def daemon_api_request(method, path, payload=None, *, port=7741, token=None, timeout=15.0):
    """Send an authenticated JSON request to the local amosd loopback control API (bypassing any HTTP proxy)."""
    auth_token = token or load_or_create_token()
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else (b"" if method == "POST" else None)
    headers = {"Authorization": f"Bearer {auth_token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{path}",
        data=data,
        method=method,
        headers=headers,
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.reason
        try:
            err_body = json.loads(exc.read().decode("utf-8"))
            detail = err_body.get("error") or detail
        except Exception:
            pass
        finally:
            exc.close()
        raise RuntimeError(f"amosd HTTP {exc.code}: {detail}") from None


def ask_daemon(prompt, *, title="", agent="orchestrator", repo="", tenant_id="", provider="", model="",
               port=7741, token=None, fallback_local=True):
    """Send a prompt to the running amosd supervisor (falling back to local Supervisor when offline)."""
    payload = {
        "prompt": prompt,
        "title": title,
        "agent": agent,
        "repo": repo,
        "tenant_id": tenant_id,
        "provider": provider,
        "model": model,
        "auto_tick": True,
    }
    try:
        return daemon_api_request("POST", "/ask", payload, port=port, token=token)
    except urllib.error.URLError:
        if not fallback_local:
            raise
        return Supervisor().submit_ask(
            prompt,
            title=title,
            agent=agent,
            repo=repo,
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            auto_tick=True,
        )


def read_daemon_status():
    path = daemon_status_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"alive": False, "detail": "amosd has not recorded a heartbeat yet."}
    lock = daemon_lock_path()
    running = False
    if lock.exists():
        try:
            with lock.open("a") as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(guard, fcntl.LOCK_UN)
                except BlockingIOError:
                    running = True
        except OSError:
            pass
    data["running"] = running
    return data


def install_systemd_unit():
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    source = HERE / "systemd" / "amosd.service"
    content = source.read_text(encoding="utf-8").replace("__AMOSD_SCRIPT__", str(HERE / "amosd.py"))
    target = unit_dir / "amosd.service"
    target.write_text(content, encoding="utf-8")
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description="AMOS always-on headless supervisor daemon (amosd).")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Run the continuous supervisor loop.")
    run_p.add_argument("--interval", type=float, default=5.0, help="Heartbeat interval in seconds.")
    run_p.add_argument("--port", type=int, default=7741, help="Loopback control API port (0 to disable).")
    run_p.add_argument("--desktop-notify", action="store_true", help="Send desktop notifications for urgent inbox items.")
    sub.add_parser("tick", help="Run one supervisor heartbeat tick and exit.")
    sub.add_parser("status", help="Show current amosd heartbeat and inbox/DAG status.")
    sub.add_parser("install-systemd", help="Install ~/.config/systemd/user/amosd.service.")
    ask_p = sub.add_parser("ask", help="Send a prompt/task to the always-on AMOS supervisor.")
    ask_p.add_argument("prompt", help="Prompt or task for the always-on supervisor.")
    ask_p.add_argument("--title", default="", help="Optional short title for the tracked DAG.")
    ask_p.add_argument("--agent", default="orchestrator", help="Target agent role (default: orchestrator).")
    ask_p.add_argument("--repo", default="", help="Optional workspace path.")
    ask_p.add_argument("--tenant-id", default="", help="Optional company tenant ID.")
    ask_p.add_argument("--provider", default="", help="Optional explicit provider override.")
    ask_p.add_argument("--model", default="", help="Optional explicit model override.")
    ask_p.add_argument("--port", type=int, default=7741, help="Loopback control API port.")
    ask_p.add_argument("--wait", action="store_true", help="Wait for completion and print the result.")
    ask_p.add_argument("--timeout", type=float, default=180.0, help="Wait timeout in seconds.")

    dags_p = sub.add_parser("dags", help="List tracked DAGs or inspect one DAG by ID.")
    dags_p.add_argument("dag_id", nargs="?", default="", help="Optional DAG ID to inspect.")
    dags_p.add_argument("--active", action="store_true", help="Show active DAGs only.")
    dags_p.add_argument("--port", type=int, default=7741, help="Loopback control API port.")

    inbox_p = sub.add_parser("inbox", help="List or resolve Decision Inbox items via amosd.")
    inbox_p.add_argument("--status", default="open", choices=("open", "resolved", "all"))
    inbox_p.add_argument("--resolve", nargs=2, metavar=("ITEM_ID", "NOTE"), help="Resolve an open inbox item.")
    inbox_p.add_argument("--port", type=int, default=7741, help="Loopback control API port.")

    triage_p = sub.add_parser("triage", help="Run Morning Triage now (live AMOS + Nuvola sync, brief, optional Qwen synthesis).")
    triage_p.add_argument("--no-synthesis", action="store_true", help="Skip dispatching the background synthesis DAG.")
    triage_p.add_argument("--port", type=int, default=7741, help="Loopback control API port.")
    args = parser.parse_args(argv)

    if args.command == "status":
        print(json.dumps(read_daemon_status(), indent=2))
        return 0
    if args.command == "triage":
        payload = {"dispatch_synthesis": not args.no_synthesis, "auto_tick": True}
        try:
            data = daemon_api_request("POST", "/triage", payload, port=args.port, timeout=45.0)
        except urllib.error.URLError:
            sup = Supervisor()
            data = sup.run_morning_triage(dispatch_synthesis=not args.no_synthesis, auto_tick=True)
        print(json.dumps(data, indent=2))
        return 0
    if args.command == "tick":
        sup = Supervisor()
        print(json.dumps(sup.tick(), indent=2))
        return 0
    if args.command == "install-systemd":
        target = install_systemd_unit()
        print(f"Installed {target}\nEnable with: systemctl --user daemon-reload && systemctl --user enable --now amosd.service")
        return 0
    if args.command == "ask":
        result = ask_daemon(
            args.prompt,
            title=args.title,
            agent=args.agent,
            repo=args.repo or os.getcwd(),
            tenant_id=args.tenant_id,
            provider=args.provider,
            model=args.model,
            port=args.port,
            fallback_local=True,
        )
        if not args.wait:
            print(json.dumps(result, indent=2))
            return 0
        dag_id = result["dag_id"]
        deadline = monotonic() + max(1.0, float(args.timeout))
        while monotonic() < deadline:
            try:
                dag = daemon_api_request("GET", f"/dags/{urllib.parse.quote(dag_id, safe='')}", port=args.port).get("dag")
            except urllib.error.URLError:
                sup = Supervisor()
                sup.tick()
                dag = sup.dags.get_dag(dag_id)
            if dag and dag["status"] in dag_runner.TERMINAL_DAG_STATES | {"awaiting_approval"}:
                print(json.dumps(dag, indent=2))
                return 0 if dag["status"] == "completed" else 1
            sleep(1.0)
        print(json.dumps({"timeout": True, "dag_id": dag_id}, indent=2))
        return 2
    if args.command == "dags":
        if args.dag_id:
            try:
                data = daemon_api_request("GET", f"/dags/{urllib.parse.quote(args.dag_id, safe='')}", port=args.port)
            except urllib.error.URLError:
                dag = dag_runner.DAGStore().get_dag(args.dag_id)
                if dag is None:
                    print(f"DAG not found: {args.dag_id}", file=sys.stderr)
                    return 1
                data = {"dag": dag}
        else:
            query = "?active=1" if args.active else ""
            try:
                data = daemon_api_request("GET", f"/dags{query}", port=args.port)
            except urllib.error.URLError:
                data = {"dags": dag_runner.DAGStore().list_dags(active_only=args.active)}
        print(json.dumps(data, indent=2))
        return 0
    if args.command == "inbox":
        if args.resolve:
            item_id, note = args.resolve
            try:
                data = daemon_api_request(
                    "POST",
                    f"/inbox/{urllib.parse.quote(item_id, safe='')}/resolve",
                    {"resolution": note},
                    port=args.port,
                )
            except urllib.error.URLError:
                company_brain.CompanyBrain().resolve_decision(item_id, note)
                data = {"resolved": True, "item_id": item_id}
        else:
            try:
                data = daemon_api_request("GET", f"/inbox?status={args.status}", port=args.port)
            except urllib.error.URLError:
                status_filter = None if args.status == "all" else args.status
                data = {"items": company_brain.CompanyBrain().list_inbox(status=status_filter)}
        print(json.dumps(data, indent=2))
        return 0

    lock_path = daemon_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("amosd is already running.", file=sys.stderr)
            return 1
        stop_event = threading.Event()

        def handle_stop(signum, frame):
            stop_event.set()

        signal.signal(signal.SIGTERM, handle_stop)
        signal.signal(signal.SIGINT, handle_stop)

        sup = Supervisor(enable_desktop_notify=args.desktop_notify)
        server = None
        if args.port > 0:
            server, _ = start_control_server(sup, port=args.port)
        try:
            while not stop_event.is_set():
                sup.tick()
                stop_event.wait(max(1.0, args.interval))
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
