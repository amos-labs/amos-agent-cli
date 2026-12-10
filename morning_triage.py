"""Daily morning triage and read-only AMOS + connected MCP live sync into local CompanyBrain."""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
from time import time

import company_brain
import dag_runner
import model_router
import oauth
import services

HERE = Path(__file__).resolve().parent
DEFAULT_WORKSPACE_ROOT = Path.home() / "Work" / "code-projects"


def _load_default_config():
    return model_router.load_providers_config(HERE / "providers.json")


def _parse_mcp_payload(raw):
    """Unwrap an MCP tools/call JSON string into a Python dict/list."""
    if isinstance(raw, (dict, list)):
        data = raw
    else:
        data = json.loads(raw)
    if isinstance(data, dict):
        if isinstance(data.get("structuredContent"), (dict, list)):
            return data["structuredContent"]
        content = data.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text = part["text"].strip()
                    if text:
                        try:
                            return json.loads(text)
                        except json.JSONDecodeError:
                            return {"text": text}
    return data


def _safe_mcp_call(client, tool_name, arguments, errors):
    try:
        return _parse_mcp_payload(client.call(tool_name, arguments))
    except Exception as exc:
        errors.append(f"{tool_name}: {exc}")
        return None


def _connect_mcp(name, config):
    profile = (config or {}).get("mcp", {}).get(name)
    if not profile:
        raise ValueError(f"MCP profile '{name}' is not configured.")
    token = oauth.load_token(name, profile)
    if not token:
        raise ValueError(f"No saved OAuth token for MCP '{name}'.")
    return services.MCP(profile, token)


def fetch_live_amos_state(config=None, *, client=None):
    """Read-only sync from AMOS Managed Platform MCP, including opt-in learned procedures."""
    errors = []
    if client is None:
        try:
            client = _connect_mcp("amos", config if config is not None else _load_default_config())
        except Exception as exc:
            return {"ok": False, "errors": [f"connect: {exc}"]}

    identity = _safe_mcp_call(client, "whoami", {}, errors)
    if not isinstance(identity, dict) or not identity.get("tenant_id"):
        return {"ok": False, "errors": errors or ["whoami did not return tenant_id"]}

    pending_ops = _safe_mcp_call(client, "list_pending_operations", {"include_decided": False}, errors)
    mission_decisions = _safe_mcp_call(client, "list_mission_decisions", {"include_resolved": False}, errors)
    briefings = _safe_mcp_call(client, "list_briefings", {"include_archived": False}, errors)
    deals = _safe_mcp_call(client, "list_records", {"collection": "deals", "limit": 25}, errors)
    context = _safe_mcp_call(
        client,
        "search_company_context",
        {"query": "company overview priorities pipeline pending approvals", "limit": 4},
        errors,
    )
    resume = _safe_mcp_call(client, "resume_company", {"include_procedures": True}, errors)
    procedures, procedure_snapshot_sha256 = company_brain.extract_qualified_procedures(resume)

    return {
        "ok": True,
        "identity": identity,
        "pending_operations": (pending_ops or {}).get("pending_operations", []) if isinstance(pending_ops, dict) else [],
        "pending_ops_ok": isinstance(pending_ops, dict),
        "mission_decisions": (mission_decisions or {}).get("decisions", []) if isinstance(mission_decisions, dict) else [],
        "mission_decisions_ok": isinstance(mission_decisions, dict),
        "briefings": (briefings or {}).get("briefings", []) if isinstance(briefings, dict) else [],
        "deals": (deals or {}).get("records", []) if isinstance(deals, dict) else [],
        "briefing_summary": ((context or {}).get("briefing") or {}).get("result", {}) if isinstance(context, dict) else {},
        "procedures": procedures,
        "procedure_snapshot_sha256": procedure_snapshot_sha256,
        "errors": errors,
    }


def fetch_live_nuvola_state(config=None, *, client=None):
    """Optional read-only sync from a secondary business MCP when configured in providers.local.json."""
    errors = []
    cfg = config if config is not None else _load_default_config()
    if client is None:
        if not ((cfg or {}).get("mcp") or {}).get("nuvola"):
            return {"ok": False, "skipped": True, "errors": []}
        try:
            client = _connect_mcp("nuvola", cfg)
        except Exception as exc:
            return {"ok": False, "errors": [f"connect: {exc}"]}

    snapshot = _safe_mcp_call(client, "business_snapshot", {"include_metrics": False, "refresh": False}, errors)
    recs = _safe_mcp_call(client, "business_recommendations", {"action": "list", "status": "open"}, errors)
    if not isinstance(snapshot, dict) and not isinstance(recs, dict):
        return {"ok": False, "errors": errors or ["secondary MCP returned no data"]}

    return {
        "ok": True,
        "snapshot": snapshot if isinstance(snapshot, dict) else {},
        "recommendations": (recs or {}).get("recommendations", []) if isinstance(recs, dict) else [],
        "errors": errors,
    }


def scan_workspace_repos(workspace_root=None, repo_names=None, *, config=None):
    """Read-only git status summary across local workspace repositories."""
    root = Path(workspace_root) if workspace_root is not None else DEFAULT_WORKSPACE_ROOT
    if not root.is_dir():
        return []
    if repo_names is None:
        configured = ((config or {}).get("triage") or {}).get("repos")
        if isinstance(configured, (list, tuple)) and configured:
            candidates = [root / str(name) for name in configured]
        else:
            try:
                candidates = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))[:25]
            except OSError:
                return []
    else:
        candidates = [root / str(name) for name in repo_names]
    results = []
    for repo in candidates:
        if not (repo / ".git").exists():
            continue
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "status", "-sb"],
                capture_output=True, text=True, timeout=3, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0:
            continue
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            continue
        header = lines[0].removeprefix("## ").strip()
        dirty = len(lines) - 1
        ahead = "ahead " in header
        behind = "behind " in header
        if dirty > 0 or ahead or behind:
            results.append({"repo": repo.name, "branch": header, "dirty_files": dirty})
    return results


def _resolve_stale_platform_inbox(brain, *, source, kind, active_refs):
    resolved = 0
    for item in brain.list_inbox(status="open", limit=200):
        if item.get("source") == source and item.get("kind") == kind:
            ref = item.get("ref_id") or ""
            if ref and ref not in active_refs:
                try:
                    brain.resolve_decision(item["id"], "Cleared on live AMOS platform during morning sync.")
                    resolved += 1
                except ValueError:
                    pass
    return resolved


def _resolve_secondary_company_identity(cfg, amos_state, snap):
    triage_cfg = (cfg or {}).get("triage") or {}
    slug = str(triage_cfg.get("secondary_tenant_slug") or snap.get("slug") or "").strip()
    name = str(triage_cfg.get("secondary_company_name") or snap.get("company_name") or "").strip()
    role = "admin"
    if amos_state.get("ok"):
        companies = amos_state["identity"].get("companies") or []
        matched = None
        if slug:
            matched = next((c for c in companies if c.get("slug") == slug), None)
        if matched is None:
            matched = next((c for c in companies if not c.get("current")), None)
        if isinstance(matched, dict):
            slug = slug or str(matched.get("slug") or "").strip()
            name = name or str(matched.get("company") or "").strip()
            role = str(matched.get("role") or role).strip()
    slug = slug or "secondary-business"
    name = name or "Secondary Business"
    return slug, name, role


def _resolve_operator_name(cfg, amos_identity=None):
    env_name = os.environ.get("AMOS_OPERATOR_NAME", "").strip()
    if env_name:
        return env_name
    cfg_name = str(((cfg or {}).get("triage") or {}).get("operator_name") or "").strip()
    if cfg_name:
        return cfg_name
    if isinstance(amos_identity, dict):
        user_obj = amos_identity.get("user") if isinstance(amos_identity.get("user"), dict) else {}
        for candidate in (
            amos_identity.get("name"),
            user_obj.get("name"),
            amos_identity.get("email"),
            user_obj.get("email"),
        ):
            text = str(candidate or "").strip()
            if text:
                return text.split("@", 1)[0]
    return "the operator"


def sync_company_brain(brain=None, *, config=None, amos_client=None, nuvola_client=None,
                       workspace_root=None, now=None):
    """Sync live read-only AMOS + optional secondary MCP snapshots and alerts into CompanyBrain."""
    brain = brain if brain is not None else company_brain.CompanyBrain()
    current = float(time() if now is None else now)
    expires = current + company_brain.MAX_CACHE_TTL_SECONDS
    cfg = config if config is not None else _load_default_config()

    amos = fetch_live_amos_state(cfg, client=amos_client)
    nuvola = fetch_live_nuvola_state(cfg, client=nuvola_client)
    repos = scan_workspace_repos(workspace_root=workspace_root, config=cfg)

    cached_companies = []
    enqueued_alerts = 0
    resolved_alerts = 0
    user_id = "local-operator"

    if amos.get("ok"):
        ident = amos["identity"]
        tenant_id = str(ident.get("tenant_id", "")).strip()
        user_id = str(ident.get("sub") or (ident.get("user") or {}).get("id") or user_id).strip()
        role = str(ident.get("role") or "member").strip()
        scopes = list(ident.get("scopes") or [])
        companies = ident.get("companies") or []
        company_name = (
            next((c.get("company") for c in companies if c.get("current")), None)
            or ident.get("tenant_name")
            or ident.get("tenant_slug")
            or tenant_id
        )

        deals_compact = []
        for rec in amos.get("deals") or []:
            d = rec.get("data") if isinstance(rec, dict) else None
            if isinstance(d, dict):
                deals_compact.append({
                    "title": d.get("title", ""),
                    "stage": d.get("stage", ""),
                    "amount": d.get("amount"),
                    "mrr": d.get("mrr"),
                })

        pending_ops = amos.get("pending_operations") or []
        mission_decisions = amos.get("mission_decisions") or []
        briefings = amos.get("briefings") or []
        brief_res = amos.get("briefing_summary") or {}
        knowledge = brief_res.get("knowledge") or {}
        procedures = amos.get("procedures") or []

        amos_snapshot = {
            "source": "live_mcp_sync",
            "synced_at": datetime.fromtimestamp(current).isoformat(timespec="seconds"),
            "slug": ident.get("tenant_slug", ""),
            "operator_name": _resolve_operator_name(cfg, ident),
            "companies": [{"company": c.get("company"), "slug": c.get("slug"), "role": c.get("role")} for c in companies],
            "records_count": (knowledge.get("company_records") or {}).get("records"),
            "documents_count": (knowledge.get("documents") or {}).get("documents"),
            "connections": (knowledge.get("connections") or {}).get("providers", []),
            "pending_approvals_count": len(pending_ops),
            "pending_approvals": [
                {
                    "id": op.get("id"),
                    "verb": op.get("verb"),
                    "review_summary": op.get("review_summary"),
                    "expires_at": op.get("expires_at"),
                    "approval_url": op.get("approval_url"),
                }
                for op in pending_ops[:10]
            ],
            "open_mission_decisions_count": len(mission_decisions),
            "open_mission_decisions": [
                {
                    "id": dec.get("decision_id") or dec.get("id"),
                    "mission_name": dec.get("mission_name"),
                    "reason": dec.get("plain_english_reason"),
                    "decision_url": dec.get("decision_url"),
                }
                for dec in mission_decisions[:10]
            ],
            "active_briefings": [{"id": b.get("id"), "title": b.get("title")} for b in briefings[:10]],
            "deals": deals_compact,
            "procedures": procedures,
            "procedure_snapshot_sha256": amos.get("procedure_snapshot_sha256", ""),
        }
        brain.store_company_cache(
            tenant_id=tenant_id,
            company_name=str(company_name).strip(),
            user_id=user_id,
            role=role,
            scopes=scopes,
            snapshot=amos_snapshot,
            issued_at=current,
            expires_at=expires,
            cache_id=f"amos-sync-{int(current)}",
            verified_signature=False,
            now=current,
        )
        brain.set_active_company(tenant_id)
        cached_companies.append(str(company_name).strip())

        if amos.get("pending_ops_ok"):
            active_op_refs = set()
            for op in pending_ops:
                op_id = str(op.get("id") or "").strip()
                if not op_id:
                    continue
                ref = f"approval:{op_id}"
                active_op_refs.add(ref)
                verb = op.get("verb") or "operation"
                summary = op.get("review_summary") or verb
                url = op.get("approval_url") or ""
                exp = op.get("expires_at") or ""
                brain.enqueue_decision(
                    source="amos:approvals",
                    kind="approval",
                    priority="urgent",
                    tenant_id=tenant_id,
                    ref_id=ref,
                    title=f"AMOS Platform Approval Pending: {summary} ({verb})",
                    detail=f"Expires: {exp}. Review: {url}".strip(),
                )
                enqueued_alerts += 1
            resolved_alerts += _resolve_stale_platform_inbox(
                brain, source="amos:approvals", kind="approval", active_refs=active_op_refs
            )

        if amos.get("mission_decisions_ok"):
            active_dec_refs = set()
            for dec in mission_decisions:
                dec_id = str(dec.get("decision_id") or dec.get("id") or "").strip()
                if not dec_id:
                    continue
                ref = f"decision:{dec_id}"
                active_dec_refs.add(ref)
                mname = dec.get("mission_name") or "Mission"
                reason = dec.get("plain_english_reason") or dec.get("question") or ""
                url = dec.get("decision_url") or ""
                brain.enqueue_decision(
                    source="amos:missions",
                    kind="mission_decision",
                    priority="normal",
                    tenant_id=tenant_id,
                    ref_id=ref,
                    title=f"AMOS Mission Decision: {mname}",
                    detail=f"{reason} {url}".strip(),
                )
                enqueued_alerts += 1
            resolved_alerts += _resolve_stale_platform_inbox(
                brain, source="amos:missions", kind="mission_decision", active_refs=active_dec_refs
            )

    if nuvola.get("ok"):
        snap = nuvola.get("snapshot") or {}
        headline = snap.get("headline") or {}
        recs = nuvola.get("recommendations") or []
        latest_week = recs[0].get("report_week") if recs else None
        latest_recs = [r for r in recs if r.get("report_week") == latest_week] if latest_week else recs[:5]

        sec_slug, sec_name, sec_role = _resolve_secondary_company_identity(cfg, amos, snap)

        secondary_snapshot = {
            "source": "live_mcp_sync",
            "synced_at": datetime.fromtimestamp(current).isoformat(timespec="seconds"),
            "generated_at": snap.get("generated_at", ""),
            "slug": sec_slug,
            "headline": {
                "mrr_usd": round(float(headline.get("mrr_cents", 0)) / 100.0, 2),
                "prior_mrr_usd": round(float(headline.get("prior_mrr_cents", 0)) / 100.0, 2),
                "cash_mtd_usd": round(float(headline.get("cash_this_month_cents", 0)) / 100.0, 2),
                "cash_last_month_usd": round(float(headline.get("cash_last_month_cents", 0)) / 100.0, 2),
                "new_members_7d": headline.get("new_members_7d", 0),
                "ended_members_7d": headline.get("ended_members_7d", 0),
                "involuntary_7d": headline.get("involuntary_7d", 0),
                "past_due": headline.get("past_due", 0),
                "overdue_count": headline.get("overdue_count", 0),
            },
            "revenue_tracks": [
                {
                    "track": t.get("track"),
                    "mrr_usd": round(float(t.get("mrr_cents", 0)) / 100.0, 2),
                    "detail": t.get("detail", ""),
                }
                for t in (snap.get("revenue_tracks") or [])
            ],
            "open_recommendations_count": len(recs),
            "open_recommendations_latest": [
                {"id": r.get("id"), "title": r.get("title"), "category": r.get("category")}
                for r in latest_recs[:6]
            ],
        }
        brain.store_company_cache(
            tenant_id=sec_slug,
            company_name=sec_name,
            user_id=user_id,
            role=sec_role,
            scopes=["business_snapshot:read", "business_recommendations:read"],
            snapshot=secondary_snapshot,
            issued_at=current,
            expires_at=expires,
            cache_id=f"secondary-sync-{int(current)}",
            verified_signature=False,
            now=current,
        )
        cached_companies.append(sec_name)

    return {
        "synced_at": current,
        "date": datetime.fromtimestamp(current).strftime("%Y-%m-%d"),
        "amos_ok": bool(amos.get("ok")),
        "nuvola_ok": bool(nuvola.get("ok")),
        "cached_companies": cached_companies,
        "enqueued_alerts": enqueued_alerts,
        "resolved_alerts": resolved_alerts,
        "repos": repos,
        "errors": {
            "amos": amos.get("errors", []),
            "nuvola": nuvola.get("errors", []),
        },
    }


def format_morning_triage_brief(brain, sync_result, *, now=None):
    """Build a concise, scannable Morning Triage executive brief from CompanyBrain + sync telemetry."""
    current = float(time() if now is None else now)
    date_str = datetime.fromtimestamp(current).strftime("%Y-%m-%d")
    lines = [f"=== AMOS Morning Triage ({date_str}) ==="]

    open_inbox = brain.list_inbox(status="open", limit=30)
    actionable = [i for i in open_inbox if i["priority"] in {"urgent", "normal"} and i["kind"] != "morning_triage"]
    lines.append(f"Decisions & Alerts ({len(actionable)} actionable):")
    if actionable:
        for item in actionable[:6]:
            lines.append(f"  - [{item['priority'].upper()} {item['id']}] {item['title']}")
    else:
        lines.append("  - None open.")

    active_tid = brain.active_company()
    for comp in brain.list_companies(include_expired=False, now=current):
        tid = comp.get("tenant_id")
        if not tid or tid == active_tid:
            continue
        sec_cache = brain.get_company_cache(tid, now=current)
        snap = (sec_cache or {}).get("snapshot") or {}
        h = snap.get("headline")
        if isinstance(h, dict):
            label = comp.get("company_name") or tid
            lines.append(
                f"{label} Pulse: MRR ${h.get('mrr_usd', 0):,.2f} | Cash MTD ${h.get('cash_mtd_usd', 0):,.2f} | "
                f"7d members +{h.get('new_members_7d', 0)}/-{h.get('ended_members_7d', 0)} "
                f"(involuntary {h.get('involuntary_7d', 0)}) | Past due: {h.get('past_due', 0)} | Overdue inv: {h.get('overdue_count', 0)}"
            )
            latest_recs = snap.get("open_recommendations_latest") or []
            if latest_recs:
                rec_summary = "; ".join(f"{r.get('id')}: {r.get('title')}" for r in latest_recs[:3])
                lines.append(f"  Top open recs: {rec_summary}")

    amos_cache = brain.get_company_cache(active_tid, now=current) if active_tid else None
    if amos_cache:
        snap = amos_cache.get("snapshot") or {}
        if "pending_approvals_count" in snap:
            label = amos_cache.get("company_name") or active_tid
            deals = [d for d in (snap.get("deals") or []) if d.get("stage") in {"proposal", "qualified"}]
            lines.append(
                f"{label} Pulse: {snap.get('pending_approvals_count', 0)} pending approvals, "
                f"{snap.get('open_mission_decisions_count', 0)} mission decisions, "
                f"{len(deals)} open pipeline deals"
            )

    initiatives = brain.list_initiatives(status="active", limit=6)
    lines.append(f"Active Initiatives ({len(initiatives)}):")
    for init in initiatives[:5]:
        comp = f" [{init['company_name']}]" if init.get("company_name") else ""
        lines.append(f"  - [{init['priority'].upper()}]{comp} {init['title']}")

    repos = sync_result.get("repos") or []
    if repos:
        repo_bits = ", ".join(f"{r['repo']} ({r['branch']}, {r['dirty_files']} dirty)" for r in repos[:5])
        lines.append(f"Local Repos Needing Attention: {repo_bits}")

    errs = []
    for src in ("amos", "nuvola"):
        if sync_result.get("errors", {}).get(src):
            errs.append(f"{src}: {sync_result['errors'][src][0]}")
    if errs:
        lines.append("Sync notes: " + " | ".join(errs))

    return "\n".join(lines)


def _today_triage_dag_exists(dags, title):
    for dag in dags.list_dags(limit=25):
        if dag.get("title") == title and dag.get("status") not in {"failed", "cancelled"}:
            return dag["id"]
    return None


def run_morning_triage(brain=None, *, supervisor=None, dags=None, config=None,
                       amos_client=None, nuvola_client=None, workspace_root=None,
                       dispatch_synthesis=True, auto_tick=True, enable_desktop_notify=False,
                       notify_fn=None, now=None):
    """Execute the daily Morning Triage routine: live sync -> inbox brief -> optional Qwen synthesis DAG."""
    brain = brain if brain is not None else (supervisor.brain if supervisor is not None else company_brain.CompanyBrain())
    dags = dags if dags is not None else (supervisor.dags if supervisor is not None else dag_runner.DAGStore(brain=brain))
    cfg = config if config is not None else _load_default_config()
    current = float(time() if now is None else now)
    date_str = datetime.fromtimestamp(current).strftime("%Y-%m-%d")

    sync_result = sync_company_brain(
        brain,
        config=cfg,
        amos_client=amos_client,
        nuvola_client=nuvola_client,
        workspace_root=workspace_root,
        now=current,
    )
    brief_text = format_morning_triage_brief(brain, sync_result, now=current)
    active_tid = brain.active_company()
    inbox_id = brain.enqueue_decision(
        source="amosd:morning_triage",
        kind="morning_triage",
        priority="normal",
        tenant_id=active_tid,
        ref_id=f"triage:{date_str}",
        title=f"AMOS Morning Triage ({date_str})",
        detail=brief_text[:1950],
    )
    if enable_desktop_notify and notify_fn is not None:
        notify_fn(f"AMOS Morning Triage ({date_str})", brief_text[:280], urgent=False)

    synthesis_dag_id = ""
    synthesis_job_id = ""
    offline_mode = bool(model_router.effective_routing(cfg).get("offline_mode", False))
    dag_title = f"Morning Triage Synthesis ({date_str})"
    if dispatch_synthesis and not offline_mode:
        existing_dag_id = _today_triage_dag_exists(dags, dag_title)
        if existing_dag_id:
            synthesis_dag_id = existing_dag_id
        else:
            active_cache = brain.get_company_cache(active_tid, now=current) if active_tid else None
            operator_name = (
                ((active_cache or {}).get("snapshot") or {}).get("operator_name")
                or _resolve_operator_name(cfg)
            )
            companies_scope = " and ".join(sync_result.get("cached_companies") or []) or "your active businesses"
            prompt = (
                f"You are AMOS, {operator_name}'s always-on personal chief-of-staff running the scheduled Morning Triage. "
                "Do NOT modify files or perform external writes. Read the freshly synced cross-company brief below "
                "and produce a concise, high-signal executive morning memo with:\n"
                f"1. Top 3 decisions {operator_name} should make today (ranked by revenue/risk impact across {companies_scope}).\n"
                "2. Up to 2 concrete read-only prep tasks you can draft next once approved.\n"
                "3. One-line health check on local repos and open alerts.\n\n"
                f"{brief_text[:2800]}"
            )
            if supervisor is not None:
                dispatched = supervisor.submit_ask(
                    prompt,
                    title=dag_title,
                    agent="orchestrator",
                    tenant_id=active_tid,
                    energy_budget=30,
                    wall_clock_budget_s=600.0,
                    auto_tick=auto_tick,
                )
                synthesis_dag_id = dispatched.get("dag_id", "")
                synthesis_job_id = dispatched.get("job_id", "")
            else:
                synthesis_dag_id = dags.create_dag(
                    dag_title,
                    prompt[:2000],
                    [{
                        "name": "synthesize",
                        "kind": "agent",
                        "agent": "orchestrator",
                        "task": prompt,
                        "energy_cost": 10,
                    }],
                    tenant_id=active_tid,
                    energy_budget=30,
                    wall_clock_budget_s=600.0,
                )

    return {
        "date": date_str,
        "inbox_id": inbox_id,
        "sync": sync_result,
        "brief": brief_text,
        "synthesis_dag_id": synthesis_dag_id,
        "synthesis_job_id": synthesis_job_id,
    }
