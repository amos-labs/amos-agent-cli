"""Track repeated observations across different calls within a task attempt."""
from collections import Counter, deque
from hashlib import sha256
import json
import re
from itertools import chain, islice
from time import monotonic, sleep


def receipt_texts(result):
    """Expose the textual parts of an MCP envelope to the evidence matcher."""
    yield result
    try:
        payload = json.loads(result)
    except ValueError:
        return
    if isinstance(payload, dict) and isinstance(payload.get("content"), list):
        for item in payload["content"]:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                yield item["text"]


def structured_result(result):
    try:
        data = json.loads(result)
    except ValueError:
        return None
    if isinstance(data, dict) and data.get("isError"):
        return None
    if isinstance(data, dict) and isinstance(data.get("structuredContent"), dict):
        return data["structuredContent"]
    if isinstance(data, dict) and isinstance(data.get("content"), list):
        parts = data["content"]
        if len(parts) == 1 and isinstance(parts[0], dict) and isinstance(parts[0].get("text"), str):
            try:
                return json.loads(parts[0]["text"])
            except ValueError:
                pass
        return None
    return data


def observable_fields(data):
    """List short, selectable fields for a receipt preview, including fields inside a record."""
    if not isinstance(data, dict):
        return []
    simple = [(key, value) for key, value in data.items() if "." not in key and not isinstance(value, dict)]
    records = [(key, value) for key, value in data.items() if "." not in key and isinstance(value, dict)]
    labels = ("id", "title", "name", "status")
    identifiers = ((f"{key}.{label}", record[label]) for key, record in records for label in labels if label in record)
    others = ((f"{key}.{field}", item) for key, record in records for field, item in record.items()
              if field not in labels and "." not in field)
    candidates = (path for path, value in chain(simple, identifiers, others) if len(path) <= 140 and
                  (isinstance(value, list) or
                   (not isinstance(value, dict) and len(json.dumps(value, ensure_ascii=False)) <= 450)))
    return list(islice(candidates, 14))


def field_observation(result, field):
    data = structured_result(result)
    value = data
    for key in field.split("."):
        if not isinstance(value, dict) or key not in value:
            choices = ", ".join(observable_fields(data))
            hint = " Available fields include " + choices[:350] + "." if choices else " Read the receipt to inspect its fields."
            raise ValueError("That field is absent from the saved response." + hint)
        value = value[key]
    if isinstance(value, list):
        return f"{field}: {len(value)} returned rows"
    text = json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict) or len(text) > 450:
        raise ValueError("Select a scalar or array field, or use an exact quote.")
    return f"{field}: {text}"


def pause_excerpt(value, limit=160):
    # Checkpoints may contain arbitrary terminal control characters or large payloads.
    plain = " ".join(str(value).split())
    plain = "".join(char for char in plain if char.isprintable())
    return plain if len(plain) <= limit else plain[:limit - 1].rstrip() + "…"


def evidence_source(entry):
    action, separator, body = entry.partition(":\n")
    if not separator:
        return ""
    name, _, raw = action.partition(" ")
    try:
        args = json.loads(raw)
    except ValueError:  # Long arguments can be truncated in older checkpoints.
        args = {}
    if not isinstance(args, dict):
        args = {}
    if name == "mcp_use":
        name = str(args.get("handle") or name)
        # A scoped lookup error or empty result is more informative than a handle.
        for text in receipt_texts(body):
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if data == []:
                return f"{name} returned an empty list"
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                return f"{name} returned {pause_excerpt(data['error'], 90)}"
    if name in {"read_file", "search"} and args.get("path"):
        status = " (failed)" if body.startswith("Tool error:") else ""
        return f"{name} {args['path']}{status}"
    return name


def stall_handoff(step, cause, evidence, calls, outcomes, milestone):
    lines = [f"Paused at step {step}. {cause} The log contains {len(evidence)} tool observations."]
    if calls:
        reasons = [f"{note} (×{count})" if count > 1 else note for note, count in Counter(calls).items()]
        lines.append("Recent calls · " + " | ".join(reasons))
    if evidence:
        recent_sources = dict.fromkeys(filter(None, (evidence_source(entry) for entry in reversed(evidence[-10:]))))
        if recent_sources:
            lines.append("Recent evidence · " + " | ".join(pause_excerpt(s) for s in list(recent_sources)[:3]))
    for name, record in sorted(outcomes.items(), key=lambda item: not item[1].get("blocked"))[:4]:
        label = "Blocked" if record.get("blocked") else "Pinned"
        lines.append(f"{label} · {pause_excerpt(name)} — {pause_excerpt(record.get('quote', ''))}")
    if not any(record.get("blocked") for record in outcomes.values()):
        lines.append("No specific blocker was pinned.")
    if milestone and milestone.get("progress"):
        lines.append("Recorded progress · " + pause_excerpt(milestone["progress"]))
    if milestone and milestone.get("next_step"):
        lines.append("Recorded next step · " + pause_excerpt(milestone["next_step"]))
    return "\n".join(lines)


def matches_quote(result, quote):
    return any(quote == part.strip() or (len(quote) >= 8 and quote in part)
               for part in receipt_texts(result))


class ProgressWatch:
    def __init__(self):
        self.operations = set()
        self.observations = {}
        self.source_searches = deque(maxlen=12)
        self.recent = deque(maxlen=8)
        self.recent_calls = deque(maxlen=6)
        self.discovery_batches = 0
        self.searches_since_receipt = 0
        self.warned = False
        self.polls = {}

    def wait_for_poll(self, identity):
        deadline, _ = self.polls[identity]
        sleep(max(0, deadline - monotonic()))

    def observe_poll(self, identity, result):
        for text in receipt_texts(result):
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if identity[0] == "job_status" and isinstance(payload, list) and len(payload) == 1:
                payload = payload[0]
            if not isinstance(payload, dict) or payload.get("isError"):
                continue
            payload = payload.get("structuredContent") or payload
            if isinstance(payload, dict) and payload.get("status") in (
                "queued", "pending", "deploying", "building", "rolling", "running", "in_progress", "waiting_dependencies", "cancel_requested"
            ):
                _, previous = self.polls.get(identity, (0, 1))
                delay = min(30, 2 * previous)
                self.polls[identity] = monotonic() + delay, delay
                return True
        self.polls.pop(identity, None)
        return False

    def unchanged(self, name, arguments, result):
        if name == "mcp_find":
            self.searches_since_receipt += 1
            if result.startswith("No supported tools matched"):
                return True
            cards = json.loads(result)
            # AMOS issues fresh handles and manifests even for the same operation.
            if not isinstance(cards, list):
                return True
            available = {(arguments["server"], card["tool"]) for card in cards}
            new = available - self.operations
            self.operations.update(available)
            return not new
        if name not in {"read_tool_result", "search_notebook", "bash", "run_check", "mcp_use", "mcp_amos_identity", "browser_read", "browser_open"}:
            return False
        key = (name, json.dumps(arguments, sort_keys=True))
        digest = sha256(result.encode()).digest()
        unchanged = self.observations.get(key) == digest
        self.observations[key] = digest
        if name == "bash" and re.search(r"\b(?:grep|rg)\s", arguments.get("command", "")):
            # Different filters can rediscover the same path, line number and text.
            # Compare actual output only after execution. An empty successful
            # command, or a fresh diagnostic alongside the matches, still matters.
            lines = result.splitlines()
            hits = [line for line in lines[1:] if line.strip() and line != "rc=0"]
            if (lines[:1] == ["Bash exit 0."] and hits
                    and all(re.match(r"[^:\n]+:\d+:", line) for line in hits)):
                found = {sha256(line.encode()).digest() for line in hits}
                unchanged |= found.issubset(set().union(*self.source_searches))
                self.source_searches.append(found)
        return unchanged

    def batch(self, repeated, discovery_only):
        self.recent.append(repeated)
        self.discovery_batches = self.discovery_batches + 1 if discovery_only else 0
        # A broad mixed batch can contain a real read and several reworded
        # catalog searches. Ask for evidence even when that read resets stalls.
        if self.searches_since_receipt >= 10:
            self.searches_since_receipt = 0
            return "warning"
        if sum(self.recent) < 4 and self.discovery_batches < 6:
            if not any(self.recent) and not self.discovery_batches:
                self.warned = False
            return None
        if self.warned:
            # Allow a different action, including useful work on independent goals.
            if repeated or self.discovery_batches >= 9:
                return "stopped"
            return None
        self.warned = True
        return "warning"
