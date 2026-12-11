"""SQLite multi-company brain: FTS5 memory, Initiative Ledger, Decision Inbox, signed offline company cache, and Organism trace export."""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from time import time
from uuid import uuid4

SCHEMA_VERSION = "amos-organism-trace/v1"
MAX_CACHE_TTL_SECONDS = 24 * 3600
MIN_CACHE_TTL_SECONDS = 15 * 60


from state_paths import state_directory

def brain_db_path():
    return state_directory() / "amos_brain.sqlite3"


def organism_trace_path():
    return state_directory() / "organism_traces.jsonl"


class CompanyBrain:
    """Durable local executive ledger aligned with AMOS Platform multi-company and Organism trace contracts."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else brain_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self):
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    tags TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope, updated_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    id UNINDEXED,
                    scope,
                    title,
                    body,
                    tags
                );

                CREATE TABLE IF NOT EXISTS initiatives (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    company_name TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    owner_agent TEXT NOT NULL DEFAULT 'orchestrator',
                    next_action TEXT NOT NULL DEFAULT '',
                    blockers TEXT NOT NULL DEFAULT '',
                    energy_budget INTEGER NOT NULL DEFAULT 100,
                    energy_spent INTEGER NOT NULL DEFAULT 0,
                    linked_jobs TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_initiatives_tenant ON initiatives(tenant_id, status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS inbox_items (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    priority TEXT NOT NULL DEFAULT 'normal',
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    ref_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    resolution TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    resolved_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox_items(status, priority, created_at DESC);

                CREATE TABLE IF NOT EXISTS company_caches (
                    tenant_id TEXT PRIMARY KEY,
                    company_name TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    scopes TEXT NOT NULL DEFAULT '[]',
                    cache_id TEXT NOT NULL DEFAULT '',
                    issued_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    verified_signature INTEGER NOT NULL DEFAULT 0,
                    snapshot TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS active_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    # ── Scoped FTS5 Memories ──────────────────────────────────────────────

    def add_memory(self, scope, body, *, title="", tags=()):
        scope = (scope or "user").strip()
        body = (body or "").strip()
        if not scope or not 1 <= len(body) <= 4000:
            raise ValueError("Memory body must be 1–4000 characters with a valid scope.")
        item_id = uuid4().hex[:12]
        now = time()
        clean_tags = [str(t).strip() for t in (tags or ()) if str(t).strip()]
        tags_json = json.dumps(clean_tags, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO memories(id, scope, title, body, tags, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item_id, scope, title.strip()[:200], body, tags_json, now, now),
            )
            conn.execute(
                "INSERT INTO memories_fts(id, scope, title, body, tags) VALUES (?, ?, ?, ?, ?)",
                (item_id, scope, title.strip()[:200], body, " ".join(clean_tags)),
            )
        return item_id

    def search_memories(self, query, *, scope=None, limit=12):
        tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
        with self._connect() as conn:
            if not tokens:
                sql = "SELECT * FROM memories"
                params = []
                if scope:
                    sql += " WHERE scope = ?"
                    params.append(scope)
                sql += " ORDER BY updated_at DESC LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
            else:
                fts_query = " OR ".join(f'"{t}"*' for t in tokens[:10])
                sql = (
                    "SELECT m.* FROM memories_fts f JOIN memories m ON m.id = f.id "
                    "WHERE memories_fts MATCH ?"
                )
                params = [fts_query]
                if scope:
                    sql += " AND m.scope = ?"
                    params.append(scope)
                sql += " ORDER BY bm25(memories_fts), m.updated_at DESC LIMIT ?"
                params.append(limit)
                rows = conn.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "scope": r["scope"],
                "title": r["title"],
                "body": r["body"],
                "tags": json.loads(r["tags"]),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    # ── Initiative Ledger ─────────────────────────────────────────────────

    def create_initiative(self, title, *, tenant_id="", company_name="", priority="normal",
                          owner_agent="orchestrator", next_action="", energy_budget=100):
        title = (title or "").strip()
        if not 1 <= len(title) <= 240:
            raise ValueError("Initiative title must be 1–240 characters.")
        if priority not in {"urgent", "high", "normal", "low"}:
            raise ValueError("Priority must be urgent, high, normal, or low.")
        item_id = uuid4().hex[:12]
        now = time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO initiatives(
                    id, tenant_id, company_name, title, status, priority, owner_agent,
                    next_action, blockers, energy_budget, energy_spent, linked_jobs, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, '', ?, 0, '[]', ?, ?)
                """,
                (item_id, tenant_id.strip(), company_name.strip(), title, priority,
                 owner_agent.strip() or "orchestrator", next_action.strip()[:600],
                 max(1, int(energy_budget)), now, now),
            )
        return item_id

    def update_initiative(self, item_id, *, status=None, next_action=None, blockers=None,
                          add_energy_spent=0, link_job=None, priority=None):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM initiatives WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown initiative: {item_id}")
            new_status = status if status is not None else row["status"]
            if new_status not in {"active", "paused", "blocked", "completed", "cancelled"}:
                raise ValueError("Invalid initiative status.")
            new_priority = priority if priority is not None else row["priority"]
            if new_priority not in {"urgent", "high", "normal", "low"}:
                raise ValueError("Invalid initiative priority.")
            jobs_list = json.loads(row["linked_jobs"])
            if link_job and link_job not in jobs_list:
                jobs_list.append(link_job)
            conn.execute(
                """
                UPDATE initiatives
                SET status = ?, priority = ?, next_action = ?, blockers = ?,
                    energy_spent = ?, linked_jobs = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    new_priority,
                    row["next_action"] if next_action is None else str(next_action)[:600],
                    row["blockers"] if blockers is None else str(blockers)[:600],
                    max(0, int(row["energy_spent"]) + int(add_energy_spent or 0)),
                    json.dumps(jobs_list),
                    time(),
                    item_id,
                ),
            )
        return self.get_initiative(item_id)

    def get_initiative(self, item_id):
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM initiatives WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        return {**dict(row), "linked_jobs": json.loads(row["linked_jobs"])}

    def list_initiatives(self, *, tenant_id=None, status="active", limit=50):
        sql = "SELECT * FROM initiatives WHERE 1=1"
        params = []
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [{**dict(r), "linked_jobs": json.loads(r["linked_jobs"])} for r in rows]

    # ── Unified Decision Inbox ────────────────────────────────────────────

    def enqueue_decision(self, *, source, kind, title, detail="", priority="normal", tenant_id="", ref_id="", deduplicate=True):
        title = (title or "").strip()
        if not title:
            raise ValueError("Decision inbox item requires a title.")
        if priority not in {"urgent", "normal", "digest"}:
            raise ValueError("Inbox priority must be urgent, normal, or digest.")
        src = source.strip()
        knd = kind.strip()
        ref = ref_id.strip()
        now = time()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if deduplicate and ref:
                existing = conn.execute(
                    "SELECT id FROM inbox_items WHERE status = 'open' AND source = ? AND kind = ? AND ref_id = ? LIMIT 1",
                    (src, knd, ref),
                ).fetchone()
                if existing is not None:
                    return existing["id"]
            item_id = uuid4().hex[:12]
            conn.execute(
                """
                INSERT INTO inbox_items(
                    id, tenant_id, source, kind, priority, title, detail, ref_id, status, resolution, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', '', ?)
                """,
                (item_id, tenant_id.strip(), src, knd, priority,
                 title[:240], (detail or "").strip()[:2000], ref, now),
            )
        return item_id

    def list_inbox(self, *, status="open", tenant_id=None, priority=None, limit=50):
        sql = "SELECT * FROM inbox_items WHERE 1=1"
        params = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        if priority:
            sql += " AND priority = ?"
            params.append(priority)
        sql += " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def resolve_decision(self, item_id, resolution):
        resolution = (resolution or "").strip()
        if not resolution:
            raise ValueError("Provide a resolution note for this decision.")
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE inbox_items SET status = 'resolved', resolution = ?, resolved_at = ? WHERE id = ? AND status = 'open'",
                (resolution[:1000], time(), item_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Open inbox item not found: {item_id}")
        return True

    # ── Signed Offline Company Cache (Read-Only Boundary) ─────────────────

    def store_company_cache(self, *, tenant_id, company_name, user_id, role, scopes, snapshot,
                            issued_at=None, expires_at=None, cache_id="", verified_signature=False, now=None):
        """Persist a bounded read-only AMOS-COMPANY-CACHE snapshot. Never grants write/approval authority."""
        current = float(time() if now is None else now)
        issued = float(current if issued_at is None else issued_at)
        if expires_at is None:
            expires = issued + 4 * 3600
        else:
            expires = float(expires_at)
        ttl = expires - issued
        if ttl < MIN_CACHE_TTL_SECONDS or ttl > MAX_CACHE_TTL_SECONDS:
            raise ValueError("Offline company cache TTL must be between 15 minutes and 24 hours.")
        if issued > current + 300.0 or expires > current + MAX_CACHE_TTL_SECONDS + 300.0:
            raise ValueError("Offline company cache timestamps cannot exceed current time + 24 hours.")
        if not tenant_id or not user_id or not role:
            raise ValueError("Company cache requires tenant_id, user_id, and role.")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO company_caches(
                    tenant_id, company_name, user_id, role, scopes, cache_id,
                    issued_at, expires_at, verified_signature, snapshot
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id) DO UPDATE SET
                    company_name = excluded.company_name,
                    user_id = excluded.user_id,
                    role = excluded.role,
                    scopes = excluded.scopes,
                    cache_id = excluded.cache_id,
                    issued_at = excluded.issued_at,
                    expires_at = excluded.expires_at,
                    verified_signature = excluded.verified_signature,
                    snapshot = excluded.snapshot
                """,
                (
                    tenant_id.strip(),
                    (company_name or tenant_id).strip(),
                    user_id.strip(),
                    role.strip(),
                    json.dumps(sorted(set(scopes or ()))),
                    cache_id.strip(),
                    issued,
                    expires,
                    1 if verified_signature else 0,
                    json.dumps(snapshot, ensure_ascii=False),
                ),
            )

    def get_company_cache(self, tenant_id, *, now=None):
        current = time() if now is None else now
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM company_caches WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= current:
            return None
        return {
            "tenant_id": row["tenant_id"],
            "company_name": row["company_name"],
            "user_id": row["user_id"],
            "role": row["role"],
            "scopes": json.loads(row["scopes"]),
            "cache_id": row["cache_id"],
            "issued_at": row["issued_at"],
            "expires_at": row["expires_at"],
            "verified_signature": bool(row["verified_signature"]),
            "read_only": True,
            "approval_authority": False,
            "snapshot": json.loads(row["snapshot"]),
        }

    def list_companies(self, *, now=None, include_expired=False):
        current = time() if now is None else now
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM company_caches ORDER BY company_name ASC").fetchall()
        results = []
        for row in rows:
            expired = float(row["expires_at"]) <= current
            if expired and not include_expired:
                continue
            results.append({
                "tenant_id": row["tenant_id"],
                "company_name": row["company_name"],
                "role": row["role"],
                "expires_at": row["expires_at"],
                "expired": expired,
                "verified_signature": bool(row["verified_signature"]),
                "read_only": True,
                "approval_authority": False,
            })
        return results

    def set_active_company(self, tenant_id):
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO active_state(key, value, updated_at) VALUES ('active_tenant_id', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                ((tenant_id or "").strip(), time()),
            )

    def active_company(self):
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM active_state WHERE key = 'active_tenant_id'").fetchone()
        return row["value"] if row else ""

    def cross_company_brief(self, *, now=None):
        """Build a bounded executive overview across cached companies, active initiatives, and open inbox decisions."""
        current = time() if now is None else now
        companies = self.list_companies(now=current, include_expired=False)
        initiatives = self.list_initiatives(status="active", limit=25)
        inbox = self.list_inbox(status="open", limit=25)
        urgent = [i for i in inbox if i["priority"] == "urgent"]
        normal = [i for i in inbox if i["priority"] == "normal"]
        digest = [i for i in inbox if i["priority"] == "digest"]
        return {
            "generated_at": current,
            "active_tenant_id": self.active_company(),
            "companies": companies,
            "initiatives": initiatives,
            "inbox_summary": {
                "urgent_count": len(urgent),
                "normal_count": len(normal),
                "digest_count": len(digest),
                "urgent": urgent[:10],
                "normal": normal[:10],
            },
            "authority_note": "Cached company snapshots are read-only context only; live actions require authenticated AMOS Platform dispatch.",
        }

    def format_brief(self, *, now=None):
        brief = self.cross_company_brief(now=now)
        lines = ["=== AMOS Cross-Company Executive Brief ==="]
        if brief["active_tenant_id"]:
            lines.append(f"Active company tenant: {brief['active_tenant_id']}")
        lines.append(f"Valid offline company caches: {len(brief['companies'])}")
        for comp in brief["companies"]:
            sig = "signed" if comp["verified_signature"] else "unverified"
            lines.append(f"  - {comp['company_name']} ({comp['tenant_id']}) · role={comp['role']} · {sig} read-only")
        summary = brief["inbox_summary"]
        lines.append(
            f"Decision Inbox: {summary['urgent_count']} urgent, {summary['normal_count']} normal, {summary['digest_count']} digest"
        )
        for item in summary["urgent"]:
            lines.append(f"  [URGENT {item['id']}] ({item['source']}/{item['kind']}) {item['title']}")
        for item in summary["normal"][:5]:
            lines.append(f"  [NORMAL {item['id']}] ({item['source']}/{item['kind']}) {item['title']}")
        lines.append(f"Active Initiatives: {len(brief['initiatives'])}")
        for init in brief["initiatives"][:10]:
            prefix = f"[{init['company_name'] or init['tenant_id'] or 'Personal'}] "
            lines.append(
                f"  - {init['id']} ({init['priority']}) {prefix}{init['title']} "
                f"(energy {init['energy_spent']}/{init['energy_budget']})"
                + (f" -> next: {init['next_action']}" if init["next_action"] else "")
            )
        return "\n".join(lines)

    def sync_portfolio_inbox(self, portfolio):
        """Ingest live cross-business pending approvals into the local Decision Inbox (deduplicated)."""
        added = 0
        for biz in portfolio.get("businesses") or ():
            tenant_id = str(biz.get("tenant_id") or "")
            tenant_name = str(biz.get("tenant_name") or biz.get("slug") or tenant_id)
            for item in biz.get("pending_approvals") or ():
                ref = str(item.get("id") or "")
                verb = str(item.get("verb") or "pending_operation")
                before = len(self.list_inbox(status="open", tenant_id=tenant_id, limit=200))
                self.enqueue_decision(
                    source="amos-platform",
                    kind="approval",
                    priority="urgent",
                    title=f"[{tenant_name}] Approve {verb}",
                    detail=f"Requested at {item.get('requested_at', '')} (tenant {tenant_id})",
                    tenant_id=tenant_id,
                    ref_id=ref,
                    deduplicate=True,
                )
                after = len(self.list_inbox(status="open", tenant_id=tenant_id, limit=200))
                if after > before:
                    added += 1
        return added


def format_portfolio_summary(portfolio):
    """Render GET /api/v1/auth/portfolio/inbox into a concise operator summary."""
    total_biz = int(portfolio.get("total_businesses") or 0)
    total_pending = int(portfolio.get("total_pending_approvals") or 0)
    total_rev_cents = int(portfolio.get("total_revenue_30d_cents") or 0)
    lines = [
        f"=== AMOS Portfolio ({total_biz} businesses · ${total_rev_cents / 100:,.2f} 30d · {total_pending} pending approvals) ==="
    ]
    for biz in portfolio.get("businesses") or ():
        name = biz.get("tenant_name") or biz.get("slug") or biz.get("tenant_id")
        rev = int(biz.get("revenue_30d_cents") or 0) / 100.0
        conv = int(biz.get("conversions_30d") or 0)
        sites = int(biz.get("published_sites_count") or 0)
        pending = int(biz.get("pending_approvals_count") or 0)
        lines.append(
            f"  - {name} ({biz.get('slug', '')}) · ${rev:,.2f} ({conv} conv) · {sites} sites · {pending} pending [{biz.get('tenant_id', '')}]"
        )
    return "\n".join(lines)


_TRAINING_SECRET_PATTERNS = (
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I), "[redacted:secret]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|xox[baprs]|AKIA|ASIA|amos_)[A-Za-z0-9_-]{12,}\b"), "[redacted:secret]"),
    (
        re.compile(
            r'(?:"?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|secret)"?\s*[:=]\s*)"?[^"\s,}]{8,}"?',
            re.I,
        ),
        "[redacted:secret]",
    ),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[redacted:email]"),
    (re.compile(r"/home/[A-Za-z0-9._-]+"), "/workspace"),
)


def scrub_training_text(text):
    """De-identify secrets, emails, and local home paths before exporting coding learning episodes."""
    clean = str(text or "")
    for pattern, replacement in _TRAINING_SECRET_PATTERNS:
        clean = pattern.sub(replacement, clean)
    return clean


def export_organism_trace(*, episode_id="", tenant_id="", role="coding", provider="", model="",
                          task="", energy_spent=0, verifier_outcome="unverified", checks=(),
                          artifacts=(), training_payload=None, path=None):
    """Append a canonical AMOS Organism-compatible JSONL episode trace (verifier-attested, not model-minted)."""
    target = Path(path) if path is not None else organism_trace_path()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "schema_version": SCHEMA_VERSION,
        "episode_id": episode_id or uuid4().hex[:16],
        "tenant_id": tenant_id or "",
        "role": role,
        "provider": provider,
        "model": model,
        "task_digest": hashlib.sha256((task or "").encode("utf-8")).hexdigest()[:24],
        "energy_spent": max(0, int(energy_spent or 0)),
        "verifier_outcome": verifier_outcome,
        "checks": list(checks or ()),
        "artifacts": list(artifacts or ()),
        "timestamp": time(),
    }
    if isinstance(training_payload, dict) and training_payload:
        record["training_payload"] = training_payload
    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
    return record


def export_harness_coding_trace(*, task, answer, final_patch="", provider="", model="",
                                checks=(), initial_failed_draft="", checker_critique="",
                                checker_model="", tenant_id="", episode_id="", path=None):
    """Export a verified interactive/CLI coding turn (including frontier-checker critique -> Qwen repair pairs)."""
    clean_task = scrub_training_text(task).strip()
    clean_answer = scrub_training_text(answer).strip()
    clean_patch = scrub_training_text(final_patch).strip()
    if not clean_task or (not clean_answer and not clean_patch):
        return None
    normalized_checks = [c for c in (checks or ()) if isinstance(c, dict) and c.get("status") in {"passed", "completed"}]
    if not normalized_checks:
        return None
    resolved_tenant = str(tenant_id or "").strip() or resolve_active_tenant_id()
    assistant_body = clean_answer
    if clean_patch and clean_patch[:200] not in assistant_body:
        assistant_body = (f"{assistant_body}\n\nVerified Patch:\n{clean_patch}" if assistant_body else clean_patch)
    patch_sha = hashlib.sha256(clean_patch.encode("utf-8")).hexdigest() if clean_patch else ""
    clean_rejected = scrub_training_text(initial_failed_draft).strip()
    clean_critique = scrub_training_text(checker_critique).strip()
    has_repair = bool(clean_rejected and clean_critique and clean_rejected != assistant_body)
    payload = {
        "task_family": "amosd-coding-checker-repair" if has_repair else "amosd-coding-verified",
        "system": (
            "You are AMOS, a sovereign software engineering agent. Inspect source evidence, "
            "handle boundary edge cases, and verify every patch with executable checks before finishing."
        ),
        "user": clean_task[:8000],
        "assistant": assistant_body[:12000],
        "target_kind": "recovery-transition" if has_repair else "verified-synthesis",
        "deidentified": True,
    }
    if patch_sha:
        payload["patch_sha256"] = patch_sha
    if has_repair:
        payload["rejected_attempt"] = clean_rejected[:12000]
        payload["rejection_reason"] = clean_critique[:2000]
        payload["checker_critique"] = clean_critique[:6000]
        if checker_model:
            payload["checker_model"] = str(checker_model)[:160]
    artifacts = [f"sha256:{patch_sha}"] if patch_sha else []
    ep_id = episode_id or f"harness-{hashlib.sha256((clean_task + '|' + (patch_sha or assistant_body[:256])).encode('utf-8')).hexdigest()[:16]}"
    return export_organism_trace(
        episode_id=ep_id,
        tenant_id=resolved_tenant,
        role="coding",
        provider=str(provider or ""),
        model=str(model or ""),
        task=clean_task,
        energy_spent=20 if has_repair else 10,
        verifier_outcome="passed",
        checks=normalized_checks,
        artifacts=artifacts,
        training_payload=payload,
        path=path,
    )


def export_harness_platform_trace(*, task, answer, provider="", model="",
                                  checks=(), tenant_id="", episode_id="", path=None):
    """Export a verified non-edit platform/business/MCP workflow turn from the CLI/Desktop harness."""
    clean_task = scrub_training_text(task).strip()
    clean_answer = scrub_training_text(answer).strip()
    if not clean_task or not clean_answer:
        return None
    normalized_checks = [c for c in (checks or ()) if isinstance(c, dict) and c.get("status") in {"passed", "completed"}]
    if not normalized_checks:
        return None
    resolved_tenant = str(tenant_id or "").strip() or resolve_active_tenant_id()
    payload = {
        "task_family": "amosd-platform-ops-verified",
        "system": (
            "You are AMOS, a governed company brain. Ground every recommendation in verified "
            "evidence and respect approval boundaries."
        ),
        "user": clean_task[:8000],
        "assistant": clean_answer[:12000],
        "target_kind": "verified-synthesis",
        "deidentified": True,
    }
    ep_id = episode_id or f"ops-{hashlib.sha256((clean_task + '|' + clean_answer[:256]).encode('utf-8')).hexdigest()[:16]}"
    return export_organism_trace(
        episode_id=ep_id,
        tenant_id=resolved_tenant,
        role="ops",
        provider=str(provider or ""),
        model=str(model or ""),
        task=clean_task,
        energy_spent=10,
        verifier_outcome="passed",
        checks=normalized_checks,
        artifacts=[],
        training_payload=payload,
        path=path,
    )


def resolve_active_tenant_id(brain=None, *, state_dir=None):
    """Resolve active company tenant_id from amos.json OAuth state, CompanyBrain SQLite, or continuity-link.json."""
    root = Path(state_dir) if state_dir is not None else state_directory()
    amos_path = root / "amos.json"
    if amos_path.is_file():
        try:
            stored = json.loads(amos_path.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                direct = str(stored.get("tenant_id") or (stored.get("token") or {}).get("tenant_id") or "").strip()
                if direct:
                    return direct
                access_token = str((stored.get("token") or {}).get("access_token") or "").strip()
                parts = access_token.split(".")
                if len(parts) == 3:
                    padded = parts[1] + "=" * (-len(parts[1]) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                    if isinstance(claims, dict):
                        jwt_tid = str(claims.get("tenant_id") or claims.get("tid") or "").strip()
                        if jwt_tid:
                            return jwt_tid
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    if brain is not None:
        try:
            active = str(brain.active_company() or "").strip()
            if active:
                return active
        except Exception:
            pass
    db_file = root / "amos_brain.sqlite3"
    if db_file.is_file():
        try:
            conn = sqlite3.connect(str(db_file), timeout=5.0)
            try:
                row = conn.execute("SELECT value FROM active_state WHERE key = 'active_tenant_id'").fetchone()
                if row and str(row[0] or "").strip():
                    return str(row[0]).strip()
                cached = conn.execute("SELECT tenant_id FROM company_caches ORDER BY issued_at DESC LIMIT 1").fetchone()
                if cached and str(cached[0] or "").strip():
                    return str(cached[0]).strip()
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    link_path = root / "continuity-link.json"
    if link_path.is_file():
        try:
            link = json.loads(link_path.read_text(encoding="utf-8"))
            if isinstance(link, dict):
                linked_tid = str(link.get("tenant_id") or "").strip()
                if linked_tid:
                    return linked_tid
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    return ""


def extract_qualified_procedures(resume_payload):
    """Extract qualified learned procedures from a resume_company(include_procedures=True) response."""
    if not isinstance(resume_payload, dict):
        return [], ""
    section = resume_payload.get("procedures")
    snapshot_sha = ""
    raw_items = ()
    if isinstance(section, dict):
        snapshot_sha = str(section.get("procedure_snapshot_sha256") or "").strip()
        status = section.get("status")
        if status not in (None, "available"):
            return [], snapshot_sha
        if isinstance(section.get("procedures"), list):
            raw_items = section["procedures"]
    elif isinstance(section, list):
        raw_items = section
    qualified = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        proc_id = str(item.get("id") or "").strip()
        statement = str(item.get("statement") or "").strip()
        if not proc_id or not statement:
            continue
        version = item.get("version", 1)
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = 1
        qualified.append({
            "id": proc_id,
            "version": version,
            "guidance": str(item.get("guidance") or "guide").strip(),
            "statement": statement[:600],
        })
    return qualified[:16], snapshot_sha


def format_learned_procedures_block(procedures, *, max_items=8):
    """Render a compact system-prompt block for qualified company procedures."""
    if not isinstance(procedures, (list, tuple)) or not procedures:
        return ""
    lines = ["Learned Company Procedures (cite as procedure:<id>@<version> when applied):"]
    for item in procedures[:max_items]:
        if not isinstance(item, dict):
            continue
        proc_id = str(item.get("id") or "").strip()
        statement = str(item.get("statement") or "").strip()
        if not proc_id or not statement:
            continue
        version = item.get("version", 1)
        guidance = str(item.get("guidance") or "").strip()
        prefix = f"({guidance}) " if guidance else ""
        lines.append(f"- [procedure:{proc_id}@{version}] {prefix}{statement}")
    return "\n".join(lines) if len(lines) > 1 else ""
