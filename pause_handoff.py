"""Render a paused task from its last durable tool boundary, without another model call."""

import re

from progress_watch import evidence_source, pause_excerpt
import task_plan


def pause_status(pending):
    """One terminal status line when the assistant already supplied the report."""
    if pending.get("wait_jobs"):
        return "Waiting for coding job " + ", ".join(pending["wait_jobs"]) + " · /jobs for status"
    current = task_plan.current_step(pending.get("task_plan", {}), pending.get("outcomes", {}))
    if pending.get("stop_reason") == "outcome_blocked":
        label = pending.get("stop_detail", "Waiting for input")
        for name in task_plan.blocked_steps(pending.get("task_plan", {}), pending.get("outcomes", {})):
            if action := pending["outcomes"][name].get("next_check"):
                label += " · Next: " + action
                break
    elif current:
        label = "Open step: " + current["outcome"]
    else:
        label = (pending.get("stop_detail") or "").split("\n")[0]
    return " · ".join(filter(None, ("Paused", pause_excerpt(label, 95), "/continue to resume", "/checkpoint for details")))


def pause_handoff(pending, reason="", question=""):
    plan = pending.get("task_plan", {})
    outcomes = pending.get("outcomes", {})
    current = task_plan.current_step(plan, outcomes)
    findings = task_plan.findings_for(current, pending.get("step_findings", {})) if current else []
    milestone = pending.get("milestone", {})
    evidence = pending.get("evidence", [])
    files = list(dict.fromkeys([*pending.get("verification_edits", {}), *pending.get("edited_files", [])]))
    lines = ["Work summary" + (" · " + pause_excerpt(current["outcome"], 120) if current else "")]
    if pending.get("wait_jobs"):
        lines.append("Waiting for coding job " + ", ".join(pending["wait_jobs"]))
        for identifier, names in pending["wait_jobs"].items():
            if names:
                lines.append(f"Assigned to {identifier} · " + ", ".join(names))
        lines.append("Next · AMOS will inspect the returned patch and test results, run outstanding checks, "
                     "and handle any requested PR. Worker questions appear in the job status.")
        lines.append("You can keep chatting here, ask for progress, or send the worker new instructions.")
        if pending.get("stop_detail", "").startswith("/jobs answer "):
            lines.append("Input needed · " + pending["stop_detail"])
        return "\n".join(lines)
    why = reason or pending.get("stop_detail") or "The task was interrupted before a final response."
    lines.append("Paused · " + pause_excerpt(why.splitlines()[0], 280))
    report = pending.get("pause_report", {})
    if files:
        lines.append("Edited · " + ", ".join(pause_excerpt(path, 140) for path in files[-6:]))
    progress = report.get("work") or milestone.get("progress")
    if progress:
        lines.append("Progress · " + pause_excerpt(progress, 450))
    elif not (files or evidence or outcomes or findings or pending.get("checks_run") or pending.get("probe_observation")):
        lines.append("Progress · No completed work was recorded before this pause.")
    if report.get("finding"):
        lines.append("Findings · " + pause_excerpt(report["finding"], 450))
    sources = list(dict.fromkeys(filter(None, (evidence_source(item) for item in evidence))))
    if sources and not progress:
        lines.append("Recent work · " + ", ".join(pause_excerpt(item, 140) for item in sources[-4:]))
    notes = []
    for name, row in outcomes.items():
        if name not in plan.get("retired", []):
            notes.append(("Blocked" if row.get("blocked") else "Finding", name, row))
    if current:
        notes.extend(("Partial finding", current["outcome"], row) for row in findings[-2:])
    for label, name, row in notes[-4:]:
        lines.append(f"{label} · {pause_excerpt(name, 100)} — {pause_excerpt(row.get('quote', ''), 240)}")
    checks = pending.get("checks_run", {})
    for note in list(checks.values())[-3:]:
        lines.append("Check · " + pause_excerpt(note, 260))
    probe = pending.get("probe_observation")
    if probe:
        lines.append("Verification · " + pause_excerpt(probe, 320))
    if not (report.get("finding") or notes or checks or probe or milestone.get("progress")):
        # Older checkpoints and short unplanned runs may only have tool replies.
        for entry in reversed(evidence):
            action, sep, body = entry.partition(":\n")
            if sep and action.startswith(("bash ", "run_check ")):
                status = body.partition("\n")[0].strip()
                if re.fullmatch(r"(?:Bash exit|Check \d+ exited) -?\d+\.", status):
                    lines.append("Last command result · " + status)
                    break
        else:
            lines.append("Findings · No conclusion has been recorded yet.")
    inflight = pending.get("inflight")
    if inflight:
        operation = inflight.partition(" ")[0]
        lines.append("Unconfirmed · " + pause_excerpt(operation) + " was in flight. Its effect needs checking before a retry.")
    failed = pending.get("failed_verification_probe")
    blocked = [name for label, name, _ in notes if label == "Blocked"]
    blocker_actions = [outcomes[name]["next_check"] for name in blocked if outcomes[name].get("next_check")]
    if inflight:
        next_step = "Check the outcome of the interrupted operation before repeating it."
    elif failed:
        next_step = "Reproduce and repair the failing check: " + failed["example"]
    elif blocker_actions and (not current or pending.get("stop_reason") == "outcome_blocked"):
        next_step = blocker_actions[0]
    elif report.get("next"):
        next_step = report["next"]
    elif findings and findings[-1].get("next_check"):
        next_step = findings[-1]["next_check"]
    elif milestone.get("next_step"):
        next_step = milestone["next_step"]
    elif current:
        next_step = current["check"]
    elif blocked:
        next_step = "Resolve the recorded blocker for " + ", ".join(blocked) + "."
    elif pending.get("stop_reason") == "no_new_tool_evidence" and sources:
        next_step = ("Review the saved result for " + pause_excerpt(sources[-1], 100)
                     + " and choose a different check that can distinguish the remaining explanations.")
    elif files:
        next_step = "Review the changes to " + pause_excerpt(files[-1], 130) + " against the request and verify the result."
    else:
        next_step = "Recover the saved task and identify its first unfinished check."
    lines.append("Next · " + pause_excerpt(next_step, 360))
    for name in blocked:
        action = outcomes[name].get("next_check")
        if action and action != next_step:
            lines.append(f"Next for {pause_excerpt(name, 100)} · {pause_excerpt(action, 360)}")
    if not question:
        unresolved = next((name for name in blocked if not outcomes[name].get("next_check")), None)
        if unresolved:
            question = "Supply the missing detail or steer around the blocker: " + outcomes[unresolved].get("quote", unresolved)
    if question:
        lines.append("Input needed · " + pause_excerpt(question, 450))
    lines.append("/continue to resume · /steer TEXT to change direction")
    return "\n".join(lines)
