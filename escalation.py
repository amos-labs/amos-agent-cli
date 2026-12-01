"""Stuck-loop diagnostic bundling and hybrid (frontier / fresh-context Qwen) escalation."""
import model_router
from services import thinking_profile

MAX_BUNDLE_CHARS = 6000


def build_diagnostic_bundle(task, *, current_step=None, recent_evidence=(), stall_reason="", extra_context=""):
    parts = [f"Task: {(task or '').strip()[:800]}"]
    if current_step:
        parts.append(
            f"Current step: {current_step.get('outcome', '')} — {current_step.get('check', '')}"
        )
    if stall_reason:
        parts.append(f"Stall signal: {stall_reason[:400]}")
    if extra_context:
        parts.append(f"Context:\n{extra_context[:1200]}")
    if recent_evidence:
        snippets = []
        budget = 3000
        for item in list(recent_evidence)[-4:]:
            snippet = str(item).strip()[:900]
            if len(snippet) > budget:
                snippet = snippet[:budget]
            if snippet:
                snippets.append(snippet)
                budget -= len(snippet)
            if budget <= 0:
                break
        if snippets:
            parts.append("Recent observations:\n" + "\n---\n".join(snippets))
    return "\n\n".join(parts)[:MAX_BUNDLE_CHARS]


def _attach_profile_auth(profile, config):
    built = dict(profile)
    if identity := built.get("mcp_auth"):
        mcp_cfg = (config.get("mcp") or {}).get(identity)
        if not mcp_cfg:
            return None
        built["oauth"] = (identity, mcp_cfg)
    return built


def select_escalation_target(config, session, current_provider, current_model, *, private=False):
    """Choose a frontier analyst when online & healthy, else fresh high-thinking self-hosted Qwen."""
    if private:
        return None
    routing = model_router.effective_routing(config)
    profiles = config.get("profiles") or {}

    # 1. Try analyst / planner candidates that differ from the stuck worker (prefers frontier when online).
    for role in ("analyst", "planner"):
        for provider, model in model_router.resolve_candidates(config, session, role, private=False):
            if (provider, model) == (current_provider, current_model):
                continue
            profile = profiles.get(provider)
            if not profile:
                continue
            if model_router.is_circuit_open(provider, model):
                continue
            authed = _attach_profile_auth(profile, config)
            if authed is None:
                continue
            return {
                "provider": provider,
                "model": model,
                "profile": thinking_profile(authed, model, "high"),
                "strategy": "frontier_analyst" if model_router.is_frontier_profile(provider, profile) else "fresh_qwen_high",
            }

    # 2. Offline / Qwen-only fallback: fresh-context high-thinking pass on best self-hosted model.
    if not routing["offline_mode"] and current_provider not in profiles:
        return None
    for provider in ("amos-local", "amos-qwen", "local"):
        profile = profiles.get(provider)
        if not profile:
            continue
        if routing["offline_mode"] and not model_router.is_self_hosted_profile(profile):
            continue
        model = model_router.resolved_model_id(profile)
        if not model or model_router.is_circuit_open(provider, model):
            continue
        authed = _attach_profile_auth(profile, config)
        if authed is None:
            continue
        return {
            "provider": provider,
            "model": model,
            "profile": thinking_profile(authed, model, "high"),
            "strategy": "fresh_qwen_high",
        }
    return None


def escalation_messages(bundle):
    return [
        {
            "role": "system",
            "content": (
                "You are an independent diagnostic advisor unblocking a worker agent stuck in a loop. "
                "Respond in <= 120 words with: (1) why the worker is repeating itself, "
                "(2) the single highest-value next tool call or strategy shift, and (3) what to stop doing."
            ),
        },
        {"role": "user", "content": bundle},
    ]
