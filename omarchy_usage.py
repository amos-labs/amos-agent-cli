"""Publish AMOS prompt and session counts from the harness's retained run logs."""
import json
from pathlib import Path
import re
import sys

from session import state_directory, write_private_json

sys.path.append("/usr/share/omarchy/shell/plugins/agents")
from collectors import Stats, base_record, local_day


def usage_record(logs):
    stats = Stats()
    seen = set()
    for path in logs.glob("*.jsonl*"):
        match = re.fullmatch(r"(.+)\.jsonl(?:\.[1-3])?", path.name)
        if not match:
            continue
        session = match[1]
        try:
            source = path.open("rb")
        except FileNotFoundError:
            continue  # The logger can rotate a file during collection.
        with source:
            for line in source:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(event, dict) or event.get("event") != "task_started" or event.get("job"):
                    continue
                run = event.get("run")
                day = local_day(event["time"]) if event.get("time") else None
                if not day or not isinstance(run, str) or run in seen:
                    continue
                seen.add(run)
                session_id = run if session.endswith("-oneshot") else session
                stats.add_prompts(day, session_id, count=int(not event.get("resumed")))

    summary = stats.snapshot()
    note = (f"Prompts · {summary['todayPrompts']} today / {summary['totalPrompts']} in retained history\n"
            f"Sessions · {summary['todaySessions']} today / {summary['totalSessions']} in retained history")
    return base_record("amos", "AMOS", ready=True, tierLabel="Orchestrator", hasLocalStats=True,
                       usageStatusText=note, **summary)


if __name__ == "__main__":
    state = state_directory()
    directory = state.parent / "omarchy/agents/usage"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private_json(directory / "amos.json", usage_record(state / "logs"), newline=True)
