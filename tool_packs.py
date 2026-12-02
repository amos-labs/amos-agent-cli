"""Domain toolpacks for reducing per-turn schema overhead on 27B local models."""
import os
import re

PACK_TOOLS = {
    "core": frozenset({
        "enable_toolpack",
        "delegate_agent",
        "start_job",
        "job_status",
        "update_job",
        "start_team",
        "team_status",
        "set_task_plan",
        "record_outcome",
        "checkpoint_mission",
        "remember",
        "record_lesson",
        "conversation_lookup",
        "search_conversations",
        "read_conversation_turn",
        "search_notebook",
        "read_tool_result",
        "skill_search",
        "skill_read",
        "harness_help",
        "company_context",
        "inbox_status",
        "create_initiative",
    }),
    "coding": frozenset({
        "project_map",
        "search",
        "list_files",
        "read_file",
        "apply_edit",
        "diff",
        "bash",
        "git_context",
        "review_diff",
        "run_check",
        "branch_pr_status",
        "delivery_status",
        "install_gem",
    }),
    "browser": frozenset({
        "browser_open",
        "browser_read",
        "browser_save_pdf",
        "browser_action",
        "browser_screen",
        "browser_click_at",
    }),
    "desktop": frozenset({
        "desktop_workspaces",
        "desktop_window",
        "desktop_apps",
        "desktop_open",
        "desktop_inspect",
        "desktop_activate",
        "desktop_screen",
        "desktop_pointer",
        "desktop_type",
        "desktop_key",
    }),
    "omarchy": frozenset({
        "omarchy_guide",
        "omarchy_bluetooth_status",
    }),
    "mcp": frozenset({
        "mcp_find",
        "mcp_schema",
        "mcp_use",
        "mcp_amos_identity",
        "preview_mission_replacement",
    }),
    "mail": frozenset({
        "mail_list",
        "mail_read",
        "mail_search",
        "mail_send",
        "mail_draft",
    }),
}

PACK_DESCRIPTIONS = {
    "coding": "Local codebase search, file reads/edits, diffs, git, tests, and PR status.",
    "browser": "Isolated Chromium browser for web research and interactive web pages.",
    "desktop": "Private Wayland app display for native graphical applications.",
    "omarchy": "Omarchy desktop guides and Bluetooth/system diagnostics.",
    "mcp": "Connected external services (AMOS company platform, Nuvola, mission replacement).",
    "mail": "Local Thunderbird email inspection and drafting.",
}

_INTENT_PATTERNS = {
    "coding": re.compile(
        r"\b(repo|git|branch|commit|pr|pull request|code|file|bug|fix|test|unittest|pytest|cargo|npm|refactor|function|class|harness|python|rust|typescript|diff|patch|build)\b",
        re.IGNORECASE,
    ),
    "browser": re.compile(
        r"(https?://|\b(web|website|browser|url|google|search online|price|stock|page|scrape|docs online)\b)",
        re.IGNORECASE,
    ),
    "desktop": re.compile(
        r"\b(desktop|window|gui|app launcher|screenshot|wayland|sway|click|native app|qt|qml)\b",
        re.IGNORECASE,
    ),
    "omarchy": re.compile(
        r"\b(omarchy|hyprland|bluetooth|waybar|walker|theme|dotfiles|systemctl|systemd)\b",
        re.IGNORECASE,
    ),
    "mcp": re.compile(
        r"\b(amos|nuvola|company|tenant|mission|ticket|crm|invoice|prospect|campaign|academy|mcp|receipt)\b",
        re.IGNORECASE,
    ),
    "mail": re.compile(
        r"\b(email|mail|inbox|thunderbird|reply to|message from)\b",
        re.IGNORECASE,
    ),
}


def should_use_lazy_toolpacks(session=None, config=None, profile=None):
    """Resolve whether lazy toolpacks should be active for this turn.

    Supports modes 'on', 'off', and 'auto' (enabled automatically for self_hosted models).
    Precedence: AMOS_LAZY_TOOLPACKS env > session setting > config['tool_packs'] > off.
    """
    env_val = os.environ.get("AMOS_LAZY_TOOLPACKS", "").strip().lower()
    if env_val in {"1", "true", "on"}:
        return True
    if env_val in {"0", "false", "off"}:
        return False
    if env_val == "auto":
        return bool((profile or {}).get("self_hosted"))

    setting = (session.agent_settings.get("__toolpacks__") if session else None) or {}
    if "mode" in setting:
        mode = str(setting["mode"]).strip().lower()
        if mode == "on":
            return True
        if mode == "off":
            return False
        if mode == "auto":
            return bool((profile or {}).get("self_hosted"))
    if "enabled" in setting:
        return bool(setting["enabled"])

    cfg = (config or {}).get("tool_packs") or {}
    if "mode" in cfg:
        mode = str(cfg["mode"]).strip().lower()
        if mode == "on":
            return True
        if mode == "off":
            return False
        if mode == "auto":
            return bool((profile or {}).get("self_hosted"))
    if "enabled" in cfg:
        return bool(cfg["enabled"])
    return False


def current_toolpacks_mode(session=None, config=None):
    """Return the configured toolpacks mode ('on', 'off', or 'auto')."""
    setting = (session.agent_settings.get("__toolpacks__") if session else None) or {}
    if "mode" in setting:
        return str(setting["mode"]).strip().lower()
    if "enabled" in setting:
        return "on" if setting["enabled"] else "off"
    cfg = (config or {}).get("tool_packs") or {}
    if "mode" in cfg:
        return str(cfg["mode"]).strip().lower()
    if "enabled" in cfg:
        return "on" if cfg["enabled"] else "off"
    return "off"


def available_packs(registered):
    present = set(registered)
    packs = {}
    for name, tools in PACK_TOOLS.items():
        if name == "core":
            continue
        matched = sorted(present & tools)
        if matched:
            packs[name] = matched
    return packs


def detect_initial_packs(task_text, mode):
    active = {"core"}
    if mode in {"coding", "planner", "reviewer"}:
        active.add("coding")
    elif mode == "omarchy":
        active.update({"omarchy", "desktop", "coding"})
    elif mode in {"amos", "nuvola"}:
        active.add("mcp")
    elif mode == "mail":
        active.add("mail")

    text = task_text or ""
    for pack, pattern in _INTENT_PATTERNS.items():
        if pattern.search(text):
            active.add(pack)
    return active


def filter_tool_schemas(registered, enabled_packs, *, lazy=False):
    if not lazy:
        return [entry[1] for entry in registered.values()]
    allowed = set()
    known_packed = set()
    for pack, tools in PACK_TOOLS.items():
        known_packed.update(tools)
        if pack in enabled_packs:
            allowed.update(tools)
    # Keep unknown/custom tools visible so extensions never disappear silently.
    return [
        entry[1]
        for name, entry in registered.items()
        if name in allowed or name not in known_packed
    ]


def pack_catalog_summary(registered, enabled_packs):
    avail = available_packs(registered)
    inactive = []
    for name, tools in sorted(avail.items()):
        if name not in enabled_packs:
            desc = PACK_DESCRIPTIONS.get(name, "")
            inactive.append(f"- {name} ({len(tools)} tools): {desc}")
    if not inactive:
        return ""
    return (
        "Lazy toolpacks active. Call enable_toolpack(pack=...) to load additional domain tools on demand:\n"
        + "\n".join(inactive)
    )
