"""Ordered questions in a task checkpoint. Pinned observations determine their status."""

import re

REVIEW_AFTER_BATCHES = 8
NOTE_LIMIT = 1600
REVIEW_SOURCE_LIMIT = 24
REVIEW_PAGE_CHARS = 2400  # Leave room in the 3200-character excerpt for the receipt header and continuation.


def revisit_dominated(rounds):
    """Detect repeated evidence even when occasional fresh reads reset the retry counter."""
    repeats = sum(count for count, _ in rounds)
    enough_repeats = repeats >= 8 or (len(rounds) >= 6 and repeats >= 4)
    return len(rounds) >= 3 and enough_repeats and repeats * 2 >= sum(total for _, total in rounds)


def review_context(sources, budget=9600):
    """Keep source handles visible and spend the remaining space on recent bodies."""
    entries = [s.partition("\n") for s in sources[-REVIEW_SOURCE_LIMIT:]]
    remaining = budget - sum(len(label) + 3 for label, _, _ in entries)
    rendered = []
    for label, _, body in reversed(entries):
        excerpt = body if len(body) <= remaining else ""
        remaining -= len(excerpt)
        rendered.append(label + ("\n" + excerpt if excerpt else ""))
    return "\n\n".join(reversed(rendered))


def field_count(quote):
    """Recognize an isolated field count, including a quoted JSON count property."""
    text = quote.strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1].strip()
    match = re.fullmatch(r'([^,:{}\r\n]+):\s*(\d+)( returned rows)?', text)
    if not match:
        return None
    field = match[1].strip().strip('"').casefold()
    if not match[3] and not re.search(r"(?:^|[._ ])(?:total|count)$", field):
        return None
    return field, match[2]


def count_is_partial(step, quote):
    count = field_count(quote)
    if not count:
        return False
    field = count[0].replace("_", " ")
    check = step["check"].strip(" .?!").casefold()
    return not re.fullmatch(rf"(?:count (?:the )?|(?:get |report )?the number of |how many ){re.escape(field)}"
                            rf"(?: (?:are there|were returned))?|{re.escape(field)} count", check)


def save_finding(checkpoint, step, source, quote, next_check):
    """Return True only for a new observation for this check."""
    findings = checkpoint.setdefault("step_findings", {}).setdefault(step["outcome"], [])
    origin = re.sub(r"^note-\d+ ", "", source)
    count = field_count(quote)
    for row in findings_for(step, checkpoint["step_findings"]):
        same_value = row["quote"] == quote or (count and field_count(row["quote"]) == count)
        if same_value and re.sub(r"^note-\d+ ", "", row["source"]) == origin:
            if next_check and next_check != row["next_check"]:
                findings.remove(row)
                findings.append({**row, "source": source, "next_check": next_check})
            return False
    previous = findings_for(step, checkpoint["step_findings"])
    test = next_check or (previous[-1]["next_check"] if previous else step["check"])
    findings.append({"source": source, "quote": quote, "next_check": test, "check": step["check"]})
    return True


def reopen_count_pins(checkpoint):
    reopened = []
    outcomes = checkpoint.get("outcomes", {})
    for step in checkpoint.get("task_plan", {}).get("steps", []):
        name = step["outcome"]
        pin = outcomes.get(name)
        if (pin and not pin.get("blocked") and pin["source"].startswith("note-")
                and pin["quote"].endswith(" returned rows") and count_is_partial(step, pin["quote"])):
            save_finding(checkpoint, step, pin["source"], pin["quote"], "")
            del outcomes[name]
            reopened.append(name)
    return reopened


# These steps are certified by the harness at the point it observes the event.
ACTION_PROOFS = {"start_job", "worker_checks", "code_review", "delivery_status"}


def proof(step):
    if step.get("proof"):
        return step["proof"]
    # Older plans sometimes spell out the launch receipt as the acceptance condition.
    if re.match(r"start_job\s+returns?\s+(?:a\s+)?job\s+id\b", step["check"], re.I):
        return "start_job"
    return "observation"


def edit_open_steps(existing, changes, outcomes, before, remove):
    if not isinstance(before, str) or not isinstance(remove, list) or any(not isinstance(n, str) for n in remove):
        raise ValueError("Use an outcome name for before and a list of outcome names for remove.")
    updates = {step["outcome"]: step for step in changes}
    drop = set(remove)
    references = remove + [before] if before else remove
    for name in references:
        if name not in existing:
            raise ValueError(f"Unknown plan step {name!r}. Choose a saved open outcome.")
    for name in (*updates, *references):
        if name in outcomes:
            raise ValueError(f"Step {name!r} already has a receipt. Omit it from the edit. Use a new name for a new check.")
    if overlap := updates.keys() & drop:
        raise ValueError(f"Step {sorted(overlap)[0]!r} is in both steps and remove. Choose one operation.")
    if before and (before in updates or before in drop):
        raise ValueError(f"Keep the anchor {before!r} separate from the steps being moved or removed.")
    merged = []
    for name, old in existing.items():
        if name in drop:
            continue
        if name == before:
            merged.extend(changes)
        if before and name in updates:
            continue
        merged.append(updates.get(name, old))
    if not before:
        merged.extend(step for step in changes if step["outcome"] not in existing)
    if not 1 <= len(merged) <= 12:
        raise ValueError(f"The edit would leave {len(merged)} steps. Keep 1–12 total. Remove obsolete open steps in the same edit.")
    return merged


def snap_quote(body, quote):
    """Locate the real verbatim substring in body when quote differs only in whitespace or line-number prefixes."""
    if not body or not quote or not quote.strip():
        return None
    if quote in body:
        return quote

    def strip_line_prefix(text):
        return "\n".join(re.sub(r"^\s*\d+:\s?", "", line) for line in text.splitlines())

    def normalize(text):
        return re.sub(r"\s+", " ", strip_line_prefix(text)).strip()

    target = normalize(quote)
    if len(target) < 4:
        return None
    lines = body.splitlines()
    # Sliding window over lines in body to recover the exact verbatim slice.
    max_window = min(len(lines), max(len(quote.splitlines()) + 2, 12))
    for start in range(len(lines)):
        acc = []
        for end in range(start, min(len(lines), start + max_window)):
            acc.append(lines[end])
            joined = "\n".join(acc)
            norm = normalize(joined)
            if target in norm:
                # Shrink from the front if earlier lines weren't needed.
                while len(acc) > 1 and target in normalize("\n".join(acc[1:])):
                    acc.pop(0)
                verbatim = "\n".join(acc).strip()
                if verbatim and len(verbatim) <= 600:
                    return verbatim
                if verbatim:
                    return verbatim[:600]
                break
    return None


def make_plan(steps, reason, previous, outcomes, *, unassigned=(), mode=None, before="", remove=None, advisory=None):
    if mode is None:
        mode = "edit" if before or remove else "replace"
    if mode not in ("edit", "replace") or (mode == "replace" and (before or remove)):
        raise ValueError("Use mode='edit' with before or remove. Use mode='replace' for a full plan.")
    if mode == "edit" and not previous:
        raise ValueError("Create the initial ordered plan before using mode='edit'.")
    if not isinstance(steps, list) or len(steps) > 12 or not (steps or mode == "edit" and remove):
        raise ValueError("Supply 1–12 ordered steps with an outcome name and an evidence check.")
    if not isinstance(reason, str) or len(reason.strip()) > NOTE_LIMIT:
        raise ValueError(f"Use up to {NOTE_LIMIT} characters for the revision reason.")
    if advisory is not None and type(advisory) is not bool:
        raise ValueError("advisory must be true or false.")
    is_advisory = bool(previous.get("advisory", False)) if advisory is None and previous else bool(advisory)
    existing = {s["outcome"]: s for s in previous["steps"]} if previous else {}
    normalized = []
    names = set()
    for step in steps:
        if not isinstance(step, dict) or not {"outcome", "check"} <= step.keys() <= {"outcome", "check", "proof"}:
            raise ValueError("Each step needs outcome and check, with optional proof.")
        name, check = step["outcome"], step["check"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 160:
            raise ValueError("Use a short, stable outcome name for each step.")
        if not isinstance(check, str) or not 1 <= len(check.strip()) <= 300:
            raise ValueError("Describe the observation that settles each step in up to 300 characters.")
        name = name.strip()
        if name in names:
            raise ValueError(f"Step {name!r} appears twice. Use a distinct outcome name for each step.")
        names.add(name)
        item = {"outcome": name, "check": check.strip()}
        if "proof" in step:
            if not isinstance(step["proof"], str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", step["proof"]):
                raise ValueError("Select a proof source from the offered tools.")
            item["proof"] = step["proof"]
        old = existing.get(name)
        if old:
            if "proof" not in item and "proof" in old:
                item["proof"] = old["proof"]
            adapt_review = (name in unassigned and name not in outcomes and item["check"] == old["check"]
                            and proof(old) == "worker_checks" and proof(item) == "code_review")
            if proof(old) in ACTION_PROOFS and proof(item) != proof(old) and not adapt_review:
                raise ValueError(f"Step {name!r} uses {proof(old)!r}. Keep its saved proof or use a new outcome name for {proof(item)!r}.")
        normalized.append(item)
    if mode == "edit":
        normalized = edit_open_steps(existing, normalized, outcomes, before, [] if remove is None else remove)
        names = {step["outcome"] for step in normalized}
    if previous and previous["steps"] == normalized and bool(previous.get("advisory", False)) == is_advisory:
        return previous
    if previous and not reason.strip():
        raise ValueError("Explain what changed before revising the saved plan.")
    retired = set(previous.get("retired", [])) if previous else set()
    old_checks = {s["outcome"]: (s["check"], proof(s)) for s in previous["steps"]} if previous else {}
    for step in normalized:
        name = step["outcome"]
        if name in outcomes and (name in retired or name in old_checks and (step["check"], proof(step)) != old_checks[name]):
            raise ValueError(f"Step {name!r} already has a receipt. Omit it using mode='edit' and send only open or new steps. "
                             "Give the changed check a new outcome name.")
    retired.update(name for name in old_checks if name in outcomes)
    result = {"steps": normalized, "reason": reason.strip(), "retired": sorted(retired - names)}
    if is_advisory:
        result["advisory"] = True
    return result


def current_step(plan, outcomes):
    return next((step for step in plan.get("steps", []) if step["outcome"] not in outcomes), None)


def blocked_steps(plan, outcomes):
    return [s["outcome"] for s in plan.get("steps", []) if outcomes.get(s["outcome"], {}).get("blocked")]


def findings_for(step, findings):
    return [r for r in findings.get(step["outcome"], []) if r["check"] == step["check"]]


def quote_preview(quote):
    if len(quote) <= 1200:
        return quote
    return quote[:850] + "\n[… see full source receipt …]\n" + quote[-300:]


def partial_handoff(step, findings):
    """Render already validated observations without claiming that the open step is settled."""
    rows = findings_for(step, findings)
    if not rows:
        return ""
    lines = [f"Partial findings for {step['outcome']}", "", "Verified observations", ""]
    for row in rows[-4:]:
        receipt = row["source"].split(" ", 1)[0]
        lines.append(f"- {receipt} · " + quote_preview(row["quote"]))
    lines.extend(["", "Still to verify", "", step["check"], "", "Next recorded check", "", rows[-1]["next_check"]])
    return "\n".join(lines)


def describe(plan, outcomes, findings=None):
    current = current_step(plan, outcomes)
    lines = ["Saved task plan (advisory)" if plan.get("advisory") else "Saved task plan"]
    if plan.get("reason"):
        lines.append("Revision reason · " + plan["reason"])
    for step in plan["steps"]:
        name = step["outcome"]
        record = outcomes.get(name)
        if record:
            status = "blocked" if record.get("blocked") else "verified"
        else:
            status = "CURRENT" if step == current else "queued"
        lines.append(f"[{status}] {name} — {step['check']}")
        if proof(step) != "observation":
            lines.append(f"  Proof · {proof(step)}")
        if step == current and findings:
            relevant = findings_for(step, findings)
            for finding in relevant[-3:]:
                lines.append(f"  Partial finding from {finding['source']} · {quote_preview(finding['quote'])}")
            if relevant:
                lines.append("  Next check · " + relevant[-1]["next_check"])
        if record:
            lines.append(f"  Observation from {record['source']} · {quote_preview(record['quote'])}")
            if record.get("blocked") and record.get("next_check"):
                lines.append("  Next action · " + record["next_check"])
    return "\n".join(lines)
