"""Bounded, private JSON logs for troubleshooting harness runs."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import signal
import traceback

from session import state_directory


class PrivateLog(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")


class Diagnostics:
    def __init__(self, session):
        self.exit_reason = "returned"
        directory = state_directory() / "logs"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / (session + ".jsonl")
        self.logger = logging.Logger("coding-harness")
        self.logger.addHandler(PrivateLog(self.path, maxBytes=1024 * 1024, backupCount=3))

    def event(self, name, **fields):
        self.logger.info(json.dumps({
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "pid": os.getpid(), "event": name, **fields,
        }, ensure_ascii=False))

    def start_session(self, **fields):
        # The conversation lock has been acquired. An unmatched tracked start
        # in this conversation's retained logs belongs to a previous process.
        for suffix in ("", ".1", ".2", ".3"):
            path = self.path.with_name(self.path.name + suffix)
            if not path.is_file():
                continue
            for line in reversed(path.read_bytes().splitlines()):
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if record.get("event") in {"session_exit", "session_restart_requested", "session_started"}:
                    if record["event"] == "session_started" and record.get("tracks_exit"):
                        self.event("previous_exit_unrecorded", previous_pid=record.get("pid"))
                    self.event("session_started", tracks_exit=True, **fields)
                    return
        self.event("session_started", tracks_exit=True, **fields)

    @contextmanager
    def lifecycle(self):
        reason = "returned"
        previous = {}

        def terminated(signum, frame):
            nonlocal reason
            reason = signal.Signals(signum).name
            raise SystemExit(128 + signum)

        try:
            for sig in (signal.SIGHUP, signal.SIGTERM):
                previous[sig] = signal.signal(sig, terminated)
            yield
        except SystemExit as error:
            self.event("session_exit", reason=reason, exit_status=error.code)
            raise
        except BaseException as error:
            frames = traceback.extract_tb(error.__traceback__)[-8:]
            self.event("session_exit", reason="exception", error=type(error).__name__,
                       frames=[f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in frames])
            raise
        else:
            self.event("session_exit", reason=self.exit_reason)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            for handler in self.logger.handlers[:]:
                self.logger.removeHandler(handler)
                handler.close()

    def tail(self, count):
        print(self.path)
        if self.path.is_file():
            for line in self.path.read_text(encoding="utf-8").splitlines()[-count:]:
                print(line)

    def replay(self, identifier=""):
        if identifier and not re.fullmatch(r"[a-f0-9]{12}", identifier):
            raise ValueError("Use a 12-character run ID from /logs or /replay.")
        events = []
        for path in [*(self.path.with_name(f"{self.path.name}.{i}") for i in (3, 2, 1)), self.path]:
            try:
                with path.open(encoding="utf-8") as source:
                    for line in source:
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if event.get("run"):
                            events.append(event)
            except FileNotFoundError:
                continue
        if not identifier and events:
            identifier = events[-1]["run"]
        timeline = [event for event in events if event["run"] == identifier]
        if not timeline:
            print("No matching run in the retained session logs.")
            return
        print(f"Run {identifier} · {len(timeline)} events")
        for event in timeline:
            fields = ("step", "agent", "provider", "model", "finish", "tool_calls", "tool",
                      "outcome", "exit_status", "reason", "accepted", "status", "checkpoint",
                      "error", "elapsed_ms", "delegation", "job")
            detail = " ".join(f"{key}={event[key]}" for key in fields if event.get(key) is not None)
            print(f"{event['time']}  {event['event']} {detail}".rstrip())
