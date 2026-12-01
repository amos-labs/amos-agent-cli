"""Short, human-readable labels for the CLI tool stream."""

import re

from progress_watch import pause_excerpt, structured_result


EXPLORATION = {"read_file", "list_files", "search", "project_map", "read_tool_result",
               "search_notebook", "skill_read", "skill_search", "conversation_lookup"}


def tool_activity(name, arguments, *, current_outcome=""):
    def field(key, default="?", limit=110):
        value = arguments.get(key)
        return pause_excerpt(value, limit) if type(value) in (str, int) and value != "" else default

    if name == "delegate_agent":
        label = ("Resume " if arguments.get("resume") is True else "Delegate to ") + field("agent", "agent")
        target = field("review_job", field("project", ""))
        return label + (f" · {target}" if target else "")
    if name == "git_context":
        return f"Git {field('view', 'status')} · {field('project', 'current checkout')}"
    if name == "review_diff":
        return f"Review diff · {field('project', 'current review')} · line {field('start_line', '1')}"
    if name == "branch_pr_status":
        return f"Check open GitHub PRs · {field('project', '.')} · {field('branch', 'current branch')}"
    if name == "install_gem":
        return f"Install Ruby gem {field('name')} " + field("version", "(compatible version)")
    if name == "read_tool_result":
        return f"Read saved result {field('handle')} at offset {field('offset', '0')}"
    if name == "read_file":
        return f"Read {field('path', limit=220)} from line/page {field('start_line')}"
    if name in {"apply_edit", "diff"}:
        verb = "Edit" if name == "apply_edit" else "Inspect changes in"
        return f"{verb} {field('path', limit=220)}"
    if name == "bash":
        return "$ " + field("command", limit=220)
    if name == "list_files":
        return f"List {field('directory', '.', 220)} matching {field('glob', '*')}"
    if name == "search":
        scope = field("path", "workspace", 180)
        verb = "Search by regex" if arguments.get("regex") is True else "Search"
        return f'{verb} “{field("query")}” in {scope}'
    if name == "mcp_find":
        return f'Find tools on {field("server")} for “{field("query")}”'
    if name == "mcp_schema":
        return f"Inspect arguments for {field('handle')}"
    if name == "mcp_amos_identity":
        return "Check active AMOS account and role"
    if name == "mcp_use" or "__" in name:
        remote = field("handle") if name == "mcp_use" else name.replace("__", ":", 1)
        params = arguments.get("arguments") if name == "mcp_use" else arguments
        details = []
        if isinstance(params, dict):
            action = params.get("action")
            if isinstance(action, str) and re.fullmatch(r"[\w.-]{1,64}", action):
                details.append(action)
            status = params.get("status")
            if status in ("open", "closed", "resolved", "pending", "active", "all"):
                details.append(f"status {status}")
            for key, value in params.items():
                if (key == "id" or re.fullmatch(r"[a-z]{1,24}(?:_[a-z]{1,24})?_id", key)) and (
                    type(value) in (int, str) and re.fullmatch(r"[0-9]{1,20}", str(value))
                ):
                    details.append(f"{key.removesuffix('_id').replace('_', ' ')} #{value}")
                    if len(details) >= 3:
                        break
        return "Call " + " · ".join([remote, *details])
    if name == "set_task_plan":
        steps = arguments.get("steps")
        if arguments.get("mode") == "edit" or arguments.get("before") or arguments.get("remove"):
            names = []
            if isinstance(steps, list):
                names = [pause_excerpt(step["outcome"], 60) for step in steps
                         if isinstance(step, dict) and isinstance(step.get("outcome"), str)]
            label = "Edit open plan steps" + (" · " + ", ".join(names[:3]) if names else "")
            if arguments.get("before"):
                label += " before " + field("before")
            if isinstance(arguments.get("remove"), list) and arguments["remove"]:
                label += " · remove " + ", ".join(pause_excerpt(str(n), 60) for n in arguments["remove"][:3])
            return label
        verb = "Revise plan" if arguments.get("reason") else "Set plan"
        if not isinstance(steps, list) or not steps:
            return verb
        first = steps[0].get("outcome") if isinstance(steps[0], dict) else None
        label = f"{verb} · {len(steps)} step{'s' if len(steps) != 1 else ''}"
        return label + (f" · first: {pause_excerpt(first, 100)}" if isinstance(first, str) and first else "")
    if name == "record_outcome":
        verb = "Record blocker" if arguments.get("blocked") is True else (
            "Record partial finding" if arguments.get("next_check") else "Record finding")
        label = f"{verb} · {field('outcome', current_outcome or 'current plan step')}"
        return label + (" · " + field("receipt") if arguments.get("receipt") else "")
    if name == "project_map":
        return f'Map project files and symbols for “{field("query")}”'
    if name in {"search_notebook", "skill_search", "web_search"}:
        scope = {"search_notebook": "task notes", "skill_search": "skills", "web_search": "the web"}[name]
        return f'Search {scope} for “{field("query")}”'
    if name == "skill_read":
        return f"Read skill {field('name')} · {field('resource', 'SKILL.md')}"
    if name == "conversation_lookup":
        return f"Look up conversation · {field('view')}"
    if name == "run_check":
        return f"Run project check #{field('index')}"
    if name == "checkpoint_mission":
        return f"Save mission progress · next: {field('next_step')}"
    return name


def result_preview(name, result):
    """Preview a few known result shapes. Keep private payloads and command output out of the UI."""
    if not isinstance(result, str):
        return ""
    if name == "delegate_agent":
        data = structured_result(result)
        if isinstance(data, dict) and data.get("kind") == "inline_delegation":
            return f"{pause_excerpt(str(data.get('agent', 'agent')), 60)} · {pause_excerpt(str(data.get('status', 'returned')), 60)}"
    if name in {"bash", "run_check"}:
        status = result.partition("\n")[0]
        return status if re.fullmatch(r"(?:Bash exit|Check \d+ exited) -?\d+\.", status) else ""
    if name == "search":
        if result.startswith("No matches."):
            return "No matches"
        match = re.search(r"^([^\n]+?):(\d+):", result, re.MULTILINE)
        return "First match · " + pause_excerpt(match[1], 160) + ":" + match[2] if match else ""
    if name == "mcp_use" or "__" in name:
        if len(result) > 64000:
            return ""
        try:
            data = structured_result(result)
        except RecursionError:
            return ""
        if isinstance(data, list):
            return f"{len(data)} item{'s' if len(data) != 1 else ''} returned"
        if isinstance(data, dict):
            for key in ("tickets", "records", "results", "items", "rows"):
                if isinstance(data.get(key), list):
                    count = len(data[key])
                    return f"{count} {key[:-1] if count == 1 else key} returned"
    if name == "mcp_find":
        if result.startswith("No supported tools matched"):
            return "No matching tools"
        cards = structured_result(result)
        if isinstance(cards, list):
            handles = [card["handle"] for card in cards if isinstance(card, dict) and isinstance(card.get("handle"), str)]
            if handles:
                preview = ", ".join(pause_excerpt(handle, 72) for handle in handles[:2])
                return preview + (f" (+{len(handles) - 2} more)" if len(handles) > 2 else "")
    return ""
