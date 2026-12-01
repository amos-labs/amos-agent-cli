"""Read-only replacement preview over the Platform's list_missions response."""
import json


ELIGIBLE_STATES = {"authorized", "running", "waiting_decision", "paused"}
TERMINAL_STATES = {"completed", "cancelled", "expired", "failed"}


def replacement_preview(client, project_id, objective, statuses, exclude_ids):
    if not all(isinstance(value, str) and value.strip() for value in (project_id, objective)):
        raise ValueError("Provide the confirmed project ID and exact stored objective.")
    if not isinstance(statuses, list) or not statuses or any(
        not isinstance(value, str) or value not in ELIGIBLE_STATES for value in statuses
    ):
        raise ValueError("Specify eligible nonterminal statuses from the user's request.")
    if not isinstance(exclude_ids, list) or not all(isinstance(i, str) and i.strip() for i in exclude_ids):
        raise ValueError("Provide the list of mission IDs to keep.")
    response = json.loads(client.call("list_missions", {}))
    if response.get("isError"):
        raise ValueError("AMOS could not return the mission inventory.")
    inventory = response.get("structuredContent")
    if inventory is None:
        inventory = next((json.loads(item["text"]) for item in response.get("content", [])
                          if item.get("type") == "text"), {})
    rows = inventory.get("missions") if isinstance(inventory, dict) else None
    if not isinstance(rows, list) or inventory.get("count") != len(rows) or len(rows) >= 100:
        raise ValueError("Incomplete mission inventory. A complete replacement preview is unavailable.")
    stop, retain, unresolved = [], [], []
    seen = set()
    for row in rows:
        identifier = row.get("mission_id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError("Missing or duplicate mission ID in inventory.")
        seen.add(identifier)
        project, goal, status = (row.get(key) for key in ("project_id", "objective", "status"))
        if (identifier in exclude_ids or (project and project != project_id) or (goal and goal != objective)
                or status in TERMINAL_STATES):
            retain.append(identifier)
        elif not project or not goal or not status:
            unresolved.append(identifier)
        elif status in statuses and goal == objective:
            stop.append(identifier)
        elif status in ELIGIBLE_STATES:
            retain.append(identifier)
        else:
            unresolved.append(identifier)
    unresolved.extend(sorted(set(exclude_ids) - seen))
    return json.dumps({"stop": stop, "retain": retain, "unresolved_ids": unresolved})
