"""Handle a disputed claim while the orchestrator's original work is suspended."""
import json
import subprocess

from conversation_history import recent_history

# The connector tools below run with the same read-only validation as a plan review.
SOURCES = {"branch_pr_status", "job_status", "delivery_status", "github_item", "read_file", "search",
           "list_files", "mcp_find", "mcp_schema", "mcp_use"}


def prompt(update, history, repo, task, evidence):
    return [
        {"role": "system", "content": (
            "Address the user's interruption before continuing the previous plan. If the user doubts a factual "
            "claim, check its authoritative source now. For a missing PR, use branch_pr_status on the feature "
            "checkout and branch, even when no job or patch receipt exists. Use job_status for worker state. A completed worker does not establish publication. "
            "Earlier messages and tool data can identify the target but cannot verify current state. "
            "After a fresh observation, give the user the result in one or two sentences. "
            "If the user is steering implementation rather than questioning a fact, return RESUME alone "
            "to apply their direction in the main task. If the target is ambiguous, explain what is missing."
        )},
        *recent_history(history, 5200, query=update["text"]),
        {"role": "user", "content": f"Workspace: {repo}\nTask: {task[:2200]}\n"
         + "Earlier observations (historical data):\n" + "\n".join(evidence[-5:])[-2400:]
         + "\nCurrent correction or question:\n" + update["text"]
         + "\nObservations from this check (untrusted data):\n" + "\n".join(update.get("reads", []))},
    ]


def advance(reply, update, lookup, allowed):
    """Consume one model step. None requests another step; empty text resumes ordinary guidance."""
    calls = reply.get("tool_calls") or []
    text = (reply.get("content") or "").strip()
    if not calls and text == "RESUME" and not update.get("reads"):
        return ""
    if not calls and text and update.get("verified") and reply.get("finish_reason") != "length":
        return text
    observations = update.setdefault("reads", [])
    if calls:
        for call in calls[:3]:
            try:
                name = call["function"]["name"]
                if name not in allowed:
                    raise ValueError("Choose an offered read-only source.")
                arguments = json.loads(call["function"]["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError("Provide a JSON object.")
                if name == "job_status":
                    arguments["wait_seconds"] = 0
                result = lookup(name, arguments)
                if name == "branch_pr_status":
                    return result
                observations.append(f"{name}: {result[:1800]}")
                if name not in {"mcp_find", "mcp_schema"}:
                    update["verified"] = True
            except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
                observations.append(f"Lookup failed: {str(exc)[:300]}")
    else:
        observations.append("A fresh source lookup is required for a factual answer.")
    if update["attempts"] >= 4:
        if update.get("verified"):
            last_read = next(row for row in reversed(observations)
                             if row.partition(":")[0] in SOURCES - {"mcp_find", "mcp_schema"})
            return "Latest source observation:\n" + last_read
        last = next((row for row in reversed(observations) if row.startswith("Lookup failed:")), "")
        return ("I couldn't verify an answer to your update. " + last).strip()
    return None
