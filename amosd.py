#!/usr/bin/env python3
"""Always-on headless AMOS supervisor daemon (amosd): advances DAGs, watches background jobs, runs scheduled routines, and serves a local loopback control API."""
import argparse
import fcntl
import http.server
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
from time import sleep, time

import company_brain
import dag_runner
import jobs
import model_router

HERE = Path(__file__).resolve().parent


def daemon_lock_path():
    return company_brain.state_directory() / "amosd.lock"


def daemon_status_path():
    return company_brain.state_directory() / "amosd_status.json"


def daemon_token_path():
    return company_brain.state_directory() / "amosd.token"


def routines_path():
    return company_brain.state_directory() / "amosd_routines.json"


DEFAULT_WATCHDOG_MAX_AGE_SECONDS = 24 * 3600

DEFAULT_ROUTINES = [
    {"name": "executive_brief", "handler": "executive_brief", "interval_seconds": 14400, "enabled": True},
    {"name": "sync_offline_reviews", "handler": "sync_offline_reviews", "interval_seconds": 300, "enabled": True},
]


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
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return [dict(item) for item in DEFAULT_ROUTINES]


def save_routines(items):
    path = routines_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    model_router.write_private_json(path, items, newline=True)


def notify_desktop(title, body, *, urgent=False):
    """Best-effort desktop notification via notify-send on Omarchy/Linux."""
    if not shutil.which("notify-send") or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return False
    urgency = "critical" if urgent else "normal"
    try:
        subprocess.run(
            ["notify-send", "-u", urgency, "-a", "AMOS", title[:120], body[:300]],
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
    config_path = HERE / "providers.json"
    config = model_router.load_providers_config(config_path)
    agent = node.get("agent") or "coding"
    provider, model = model_router.select_primary(config, None, agent)
    profile = config.get("profiles", {}).get(provider) or {}
    model = model or model_router.resolved_model_id(profile) or "qwen3.8-27b-128k"
    orch_provider, orch_model = model_router.select_primary(config, None, "orchestrator")
    orch_profile = config.get("profiles", {}).get(orch_provider) or {}
    orch_model = orch_model or model_router.resolved_model_id(orch_profile) or model
    repo_path = Path(node.get("repo") or os.getcwd()).expanduser().resolve()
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
        agent=agent,
        task=node.get("task") or dag["objective"],
        repo=str(repo_path),
        provider=provider,
        model=model,
        profiles=str(config_path),
        orchestrator=[orch_provider, orch_model],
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
        self.ticks = 0
        self.last_tick = 0.0

    def _poll_job(self, job_id):
        try:
            directory = jobs.job_directory(job_id)
            return jobs.inspect_job(directory)
        except Exception:
            return None

    def _run_due_routines(self, current):
        routines = load_routines()
        executed = []
        changed = False
        for routine in routines:
            if not routine.get("enabled", True):
                continue
            interval = max(10, int(routine.get("interval_seconds", 3600)))
            last_run = float(routine.get("last_run", 0.0))
            if current - last_run < interval:
                continue
            handler = routine.get("handler")
            if handler == "executive_brief":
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

    def _watch_jobs(self, *, now=None):
        current = time() if now is None else float(now)
        notified = []
        active_dag_jobs = self._active_dag_job_ids()
        existing_open = self.brain.list_inbox(status="open", limit=200)
        watchdog_open_by_ref = {}
        for item in existing_open:
            if item["source"] == "amosd:job_watchdog" and item.get("ref_id"):
                watchdog_open_by_ref.setdefault(item["ref_id"], []).append(item)
        for job in scan_all_jobs():
            jid = job.get("id")
            status = job.get("status")
            if not jid or not status:
                continue
            if status in {"completed", "cancelled", "failed"}:
                for open_item in watchdog_open_by_ref.get(jid, ()):
                    try:
                        self.brain.resolve_decision(open_item["id"], f"auto-resolved: job {jid} is now {status}")
                    except ValueError:
                        pass
                continue
            if status in {"awaiting_answer", "awaiting_approval", "blocked", "interrupted"}:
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
                        notify_desktop(title, detail, urgent=True)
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
                    watched = self._watch_jobs(now=current)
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
                        "job_alerts": len(watched),
                    }
                    status_path = daemon_status_path()
                    status_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    model_router.write_private_json(status_path, status, newline=True)
                    return status
                finally:
                    fcntl.flock(guard, fcntl.LOCK_UN)


class _ThreadedLoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start_control_server(supervisor, *, port=0, token=None):
    """Start a loopback-only authenticated HTTP status/control API for CLI, Omarchy bar, and AMOS Desktop."""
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

        def do_GET(self):
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            if self.path == "/status":
                self._send_json(200, {
                    "ticks": supervisor.ticks,
                    "last_tick": supervisor.last_tick,
                    "open_inbox": len(supervisor.brain.list_inbox(status="open")),
                    "active_dags": len(supervisor.dags.list_dags(active_only=True)),
                    "routing": model_router.load_routing_overrides(),
                })
            elif self.path == "/inbox":
                self._send_json(200, {"items": supervisor.brain.list_inbox(status="open")})
            elif self.path == "/dags":
                self._send_json(200, {"dags": supervisor.dags.list_dags(active_only=False)})
            elif self.path == "/brief":
                self._send_json(200, supervisor.brain.cross_company_brief())
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self):
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            if self.path == "/tick":
                self._send_json(200, supervisor.tick())
            else:
                self._send_json(404, {"error": "not_found"})

        def log_message(self, *args):
            pass

    server = _ThreadedLoopbackServer(("127.0.0.1", int(port)), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, expected_token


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
    args = parser.parse_args(argv)

    if args.command == "status":
        print(json.dumps(read_daemon_status(), indent=2))
        return 0
    if args.command == "tick":
        sup = Supervisor()
        print(json.dumps(sup.tick(), indent=2))
        return 0
    if args.command == "install-systemd":
        target = install_systemd_unit()
        print(f"Installed {target}\nEnable with: systemctl --user daemon-reload && systemctl --user enable --now amosd.service")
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
