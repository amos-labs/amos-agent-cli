"""Resilient role-based model routing, circuit breakers, offline mode, and GPU slot spillover."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
from time import sleep, time
from urllib.parse import urlsplit

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
DEFAULT_FAILURE_THRESHOLD = 2
DEFAULT_COOLDOWN_SECONDS = 90.0
HARD_OFFLINE_COOLDOWN_SECONDS = 30.0


def state_directory():
    explicit = os.environ.get("AMOS_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    branded = state / "amos-agent-cli"
    if branded.exists():
        return branded
    return state / "coding-harness"


def local_providers_override_path():
    explicit = os.environ.get("AMOS_PROVIDERS_OVERRIDE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "amos-agent-cli" / "providers.local.json"


def deep_merge_dicts(base, override):
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dicts(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_providers_config(path, *, override_path=None):
    """Load providers.json and deep-merge personal local overrides when present."""
    source = Path(path)
    config = json.loads(source.read_text(encoding="utf-8"))
    explicit_override = False
    if override_path is not None:
        candidate = Path(override_path).expanduser()
        explicit_override = True
    elif os.environ.get("AMOS_PROVIDERS_OVERRIDE", "").strip():
        candidate = local_providers_override_path()
        explicit_override = True
    else:
        default_source = (Path(__file__).resolve().parent / "providers.json").resolve()
        candidate = local_providers_override_path() if source.resolve() == default_source else None
    if candidate is not None:
        if not candidate.is_file():
            if explicit_override:
                raise FileNotFoundError(f"Explicit local providers override not found: {candidate}")
            return config
        override = json.loads(candidate.read_text(encoding="utf-8"))
        if not isinstance(override, dict):
            raise ValueError(f"Local providers override must be a JSON object: {candidate}")
        config = deep_merge_dicts(config, override)
    return config


def write_private_json(path, data, *, newline=False):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, ensure_ascii=False)
            if newline:
                file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def routing_path():
    return state_directory() / "routing.json"


def health_path():
    return state_directory() / "routing_health.json"


def slots_directory():
    return state_directory() / "slots"


def is_loopback_profile(profile):
    if not isinstance(profile, dict):
        return False
    host = urlsplit(profile.get("url", "")).hostname or ""
    return host in LOOPBACK_HOSTS and not profile.get("mcp_auth")


def is_self_hosted_profile(profile):
    if not isinstance(profile, dict):
        return False
    if profile.get("self_hosted"):
        return True
    return is_loopback_profile(profile)


def is_frontier_profile(provider, profile):
    if not isinstance(profile, dict):
        return False
    if is_self_hosted_profile(profile) or profile.get("mcp_auth"):
        return False
    return provider in {"openai", "anthropic", "gemini"} or not is_self_hosted_profile(profile)


def model_entry(profile, model_id):
    if not isinstance(profile, dict):
        return {}
    for item in profile.get("models") or []:
        if isinstance(item, dict) and item.get("id") == model_id:
            return item
    return {}


def resolved_model_id(profile, model_id=None):
    if model_id:
        return model_id
    if not isinstance(profile, dict):
        return None
    if profile.get("model"):
        return profile["model"]
    models = profile.get("models") or []
    if models and isinstance(models[0], dict):
        return models[0].get("id")
    return None


def max_slots_for(profile, model_id=None):
    target = resolved_model_id(profile, model_id)
    entry = model_entry(profile, target)
    slots = entry.get("max_slots", profile.get("max_slots") if isinstance(profile, dict) else None)
    if isinstance(slots, int) and slots > 0:
        return slots
    return None


def load_routing_overrides():
    path = routing_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_routing_overrides(data):
    path = routing_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private_json(path, data, newline=True)


def effective_routing(config):
    base = config.get("routing") if isinstance(config.get("routing"), dict) else {}
    overrides = load_routing_overrides()
    roles = {}
    for role, chain in (base.get("roles") or {}).items():
        if isinstance(chain, list):
            roles[role] = [dict(item) for item in chain if isinstance(item, dict) and item.get("provider")]
    for role, chain in (overrides.get("roles") or {}).items():
        if isinstance(chain, list):
            roles[role] = [dict(item) for item in chain if isinstance(item, dict) and item.get("provider")]
    offline = bool(overrides.get("offline_mode", base.get("offline_mode", False)))
    env_offline = os.environ.get("AMOS_OFFLINE_MODE", "").strip().lower()
    if env_offline in {"1", "true", "yes", "on"}:
        offline = True
    elif env_offline in {"0", "false", "no", "off"}:
        offline = False
    return {"offline_mode": offline, "roles": roles}


@contextmanager
def _routing_lock():
    path = routing_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.with_suffix(".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield path


def set_offline_mode(enabled):
    with _routing_lock():
        overrides = load_routing_overrides()
        overrides["offline_mode"] = bool(enabled)
        save_routing_overrides(overrides)
        return overrides


def set_role_chain(role, chain):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", role):
        raise ValueError("Use a valid role name (letters, digits, _ or -).")
    cleaned = []
    for item in chain:
        provider = (item.get("provider") or "").strip()
        model = (item.get("model") or "").strip() or None
        if not provider:
            raise ValueError("Each route target needs a provider.")
        entry = {"provider": provider}
        if model:
            entry["model"] = model
        cleaned.append(entry)
    with _routing_lock():
        overrides = load_routing_overrides()
        roles = dict(overrides.get("roles") or {})
        roles[role] = cleaned
        overrides["roles"] = roles
        save_routing_overrides(overrides)
        return overrides


def reset_role_chain(role=None):
    with _routing_lock():
        overrides = load_routing_overrides()
        if role is None:
            overrides.pop("roles", None)
        else:
            roles = dict(overrides.get("roles") or {})
            roles.pop(role, None)
            overrides["roles"] = roles
        save_routing_overrides(overrides)
        return overrides


def _health_key(provider, model_id=None):
    return f"{provider}/{model_id or 'default'}"


@contextmanager
def _health_lock():
    path = health_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = path.with_suffix(".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield path


def load_health():
    path = health_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def reset_health():
    with _health_lock() as path:
        write_private_json(path, {}, newline=True)


def is_circuit_open(provider, model_id=None, *, now=None):
    current = time() if now is None else now
    state = load_health().get(_health_key(provider, model_id))
    if not isinstance(state, dict):
        return False
    return float(state.get("opened_until", 0.0)) > current


def record_success(provider, model_id=None):
    key = _health_key(provider, model_id)
    with _health_lock() as path:
        data = load_health()
        if key in data:
            data.pop(key, None)
            write_private_json(path, data, newline=True)


def record_failure(provider, model_id=None, error="", *, hard_offline=False,
                   threshold=DEFAULT_FAILURE_THRESHOLD, cooldown=DEFAULT_COOLDOWN_SECONDS, now=None):
    key = _health_key(provider, model_id)
    current = time() if now is None else now
    with _health_lock() as path:
        data = load_health()
        entry = dict(data.get(key) or {})
        failures = int(entry.get("failures", 0)) + 1
        entry["failures"] = failures
        entry["last_error"] = str(error)[:240]
        entry["last_failed_at"] = current
        if hard_offline:
            entry["opened_until"] = current + HARD_OFFLINE_COOLDOWN_SECONDS
        elif failures >= threshold:
            entry["opened_until"] = current + cooldown
        data[key] = entry
        write_private_json(path, data, newline=True)
        return entry


def parse_route_spec(spec, config):
    """Parse 'gemini gemini-4-neon -> amos-local qwen3.8-27b-128k -> local' into targets."""
    parts = [part.strip() for part in spec.split("->") if part.strip()]
    if not parts:
        raise ValueError("Provide at least one target: PROVIDER [MODEL] [-> PROVIDER2 [MODEL2] ...]")
    profiles = config.get("profiles") or {}
    targets = []
    for part in parts:
        tokens = part.split(None, 1)
        provider = tokens[0]
        model = tokens[1].strip() if len(tokens) > 1 else None
        profile = profiles.get(provider)
        if profile is None:
            raise ValueError(f"Unknown profile: {provider}")
        if not model and not profile.get("model"):
            raise ValueError(f"Specify a model ID for profile {provider}.")
        targets.append({"provider": provider, **({"model": model} if model else {})})
    return targets


def _entry_pair(entry):
    if isinstance(entry, dict):
        return entry.get("provider"), entry.get("model")
    if isinstance(entry, (list, tuple)) and entry:
        return entry[0], entry[1] if len(entry) > 1 else None
    return None, None


def select_primary(config, session, mode, *, private=False):
    """Return the primary (provider, model) for an agent role without orchestrator hijacking workers."""
    profiles = config.get("profiles") or {}
    routing = effective_routing(config)
    overrides = load_routing_overrides()
    override_roles = overrides.get("roles") if isinstance(overrides.get("roles"), dict) else {}
    offline = routing["offline_mode"]
    defaults = (config.get("agents") or {}).get(mode, {})
    session_base = session.base_model if session else None
    config_base = config.get("base_model", {})

    ordered = []
    if session:
        if mode in session.agent_models and session.agent_models[mode]:
            ordered.append(session.agent_models[mode])
        if mode == "planner" and session.planner:
            ordered.append(session.planner)
    for item in override_roles.get(mode, []) or []:
        if _entry_pair(item)[0]:
            ordered.append(item)
    if _entry_pair(session_base)[0]:
        ordered.append(session_base)
    for item in routing["roles"].get(mode, []):
        ordered.append(item)
    if _entry_pair(defaults)[0]:
        ordered.append(defaults)
    if _entry_pair(config_base)[0]:
        ordered.append(config_base)
    ordered.append({"provider": "local", "model": None})

    for choice in ordered:
        provider, model = _entry_pair(choice)
        profile = profiles.get(provider)
        if profile is None:
            continue
        if private and not is_loopback_profile(profile):
            continue
        if offline and not is_self_hosted_profile(profile):
            continue
        return provider, model
    return "local", None


def resolve_candidates(config, session, mode, *, private=False, primary_override=None, now=None):
    """Build ordered, deduplicated (provider, model) candidates with circuit-breaker ordering."""
    profiles = config.get("profiles") or {}
    routing = effective_routing(config)
    offline = routing["offline_mode"]
    raw = []

    if primary_override:
        raw.append(_entry_pair(primary_override))
    if session:
        if mode in session.agent_models and session.agent_models[mode]:
            raw.append(_entry_pair(session.agent_models[mode]))
        if mode == "planner" and session.planner:
            raw.append(_entry_pair(session.planner))
    for entry in routing["roles"].get(mode, []):
        raw.append(_entry_pair(entry))
    defaults = (config.get("agents") or {}).get(mode, {})
    if _entry_pair(defaults)[0]:
        raw.append(_entry_pair(defaults))
    base = (session.base_model if session else None) or config.get("base_model", {})
    if _entry_pair(base)[0]:
        raw.append(_entry_pair(base))
    # Always append safe self-hosted fallbacks when present in config.
    for fallback_provider in ("amos-local", "amos-qwen", "local"):
        if fallback_provider in profiles:
            raw.append((fallback_provider, None))

    healthy = []
    cooling = []
    seen = set()
    for provider, model in raw:
        if not provider:
            continue
        profile = profiles.get(provider)
        if profile is None:
            continue
        if private and not is_loopback_profile(profile):
            continue
        if offline and not is_self_hosted_profile(profile):
            continue
        resolved = resolved_model_id(profile, model)
        if not resolved:
            continue
        key = (provider, resolved)
        if key in seen:
            continue
        seen.add(key)
        if is_circuit_open(provider, resolved, now=now):
            cooling.append(key)
        else:
            healthy.append(key)
    return healthy + cooling


def _slot_slug(provider, model_id):
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", f"{provider}-{model_id or 'default'}")


@contextmanager
def acquire_slot(provider, model_id, max_slots, *, blocking=False):
    """Acquire one GPU concurrency slot via fcntl lockfile. Yields True if acquired, False if all busy."""
    if not max_slots or max_slots <= 0:
        yield True
        return
    directory = slots_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    slug = _slot_slug(provider, model_id)
    for index in range(max_slots):
        lock_path = directory / f"{slug}.slot{index}.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        file_obj = os.fdopen(fd, "r+")
        try:
            fcntl.flock(file_obj, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file_obj.close()
            continue
        try:
            yield True
        finally:
            try:
                fcntl.flock(file_obj, fcntl.LOCK_UN)
            finally:
                file_obj.close()
        return
    if not blocking:
        yield False
        return
    # Blocking fallback: poll across all slots so multi-slot GPUs never starve on slot 0.
    if max_slots == 1:
        lock_path = directory / f"{slug}.slot0.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as file_obj:
            fcntl.flock(file_obj, fcntl.LOCK_EX)
            try:
                yield True
            finally:
                fcntl.flock(file_obj, fcntl.LOCK_UN)
        return
    while True:
        for index in range(max_slots):
            lock_path = directory / f"{slug}.slot{index}.lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            file_obj = os.fdopen(fd, "r+")
            try:
                fcntl.flock(file_obj, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                file_obj.close()
                continue
            try:
                yield True
            finally:
                try:
                    fcntl.flock(file_obj, fcntl.LOCK_UN)
                finally:
                    file_obj.close()
            return
        sleep(0.05)


def format_routing_status(config, session=None):
    routing = effective_routing(config)
    health = load_health()
    now = time()
    lines = [f"Offline mode: {'ON (self-hosted/local only)' if routing['offline_mode'] else 'OFF (frontier + Qwen hybrid)'}"]
    roles = sorted(set(routing["roles"]) | {"orchestrator", "planner", "coding", "reviewer"})
    lines.append("Role chains:")
    for role in roles:
        candidates = resolve_candidates(config, session, role, now=now)
        chain_text = " -> ".join(f"{p}/{m}" for p, m in candidates) or "(none)"
        lines.append(f"  {role:<16} {chain_text}")
    active_issues = []
    for key, info in sorted(health.items()):
        remaining = max(0, int(float(info.get("opened_until", 0.0)) - now))
        status = f"OPEN ({remaining}s left)" if remaining > 0 else "half-open"
        active_issues.append(f"  {key:<34} {status} · failures={info.get('failures', 0)} · {info.get('last_error', '')}")
    if active_issues:
        lines.append("Circuit breakers:")
        lines.extend(active_issues)
    else:
        lines.append("Circuit breakers: all healthy")
    return "\n".join(lines)
