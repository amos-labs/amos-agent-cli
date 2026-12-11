"""General-purpose persistent multi-agent DAG engine with Organism-aligned energy budgets and Decision Inbox gates."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
from time import time
from uuid import uuid4

import company_brain

TERMINAL_NODE_STATES = frozenset({"completed", "failed", "skipped", "cancelled"})
TERMINAL_DAG_STATES = frozenset({"completed", "failed", "budget_exhausted", "cancelled"})
VALID_NODE_KINDS = frozenset({"agent", "approval_gate", "notify"})
VALID_DISPATCH_STATUSES = frozenset({"running", "completed", "failed", "cancelled"})


def _require_str(value, field, *, default=""):
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    return value


def _require_int(value, field, *, minimum=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}.")
    return value


def _require_positive_finite_float(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a positive finite number.")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"{field} must be a positive finite number.")
    return num


def dag_db_path():
    return company_brain.state_directory() / "amos_dags.sqlite3"


def _validate_acyclic(nodes):
    if not isinstance(nodes, (list, tuple)) or not nodes:
        raise ValueError("A DAG requires a non-empty list of node objects.")
    by_name = {}
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("Every DAG node must be a JSON object.")
        name = _require_str(node.get("name"), "node.name").strip()
        if not name:
            raise ValueError("Every DAG node requires a non-empty name.")
        if name in by_name:
            raise ValueError(f"Duplicate DAG node name: {name}")
        kind = _require_str(node.get("kind", "agent"), "node.kind", default="agent")
        if kind not in VALID_NODE_KINDS:
            raise ValueError(f"Invalid node kind {kind!r}. Choose from {sorted(VALID_NODE_KINDS)}.")
        _require_str(node.get("agent"), "node.agent", default="coding")
        _require_str(node.get("task"), "node.task", default="")
        _require_str(node.get("repo"), "node.repo", default="")
        _require_str(node.get("provider"), "node.provider", default="")
        _require_str(node.get("model"), "node.model", default="")
        effort = _require_str(node.get("effort"), "node.effort", default="")
        if effort not in ("", "off", "low", "medium", "high"):
            raise ValueError(f"Invalid effort for node {name!r}: {effort!r}")
        if not isinstance(node.get("optional", False), bool):
            raise ValueError(f"Node {name!r} optional must be a boolean.")
        _require_int(node.get("energy_cost", 10), "node.energy_cost", minimum=0)
        deps = node.get("depends_on")
        if deps is not None:
            if not isinstance(deps, (list, tuple)):
                raise ValueError(f"Node {name!r} depends_on must be a list of node names.")
            for dep in deps:
                if not isinstance(dep, str) or not dep.strip():
                    raise ValueError(f"Node {name!r} depends_on entries must be non-empty strings.")
        by_name[name] = node
    indegree = {name: 0 for name in by_name}
    dependents = {name: [] for name in by_name}
    for name, node in by_name.items():
        for dep in node.get("depends_on") or ():
            if dep not in by_name:
                raise ValueError(f"Node {name!r} depends on unknown node {dep!r}.")
            indegree[name] += 1
            dependents[dep].append(name)
    queue = [name for name, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(by_name):
        raise ValueError("DAG contains a dependency cycle.")


class DAGStore:
    def __init__(self, path=None, *, brain=None):
        self.path = Path(path) if path is not None else dag_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.brain = brain if brain is not None else company_brain.CompanyBrain()
        self._active_dispatches_lock = threading.Lock()
        self._active_dispatches = set()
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
                CREATE TABLE IF NOT EXISTS dags (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    energy_budget INTEGER NOT NULL DEFAULT 100,
                    energy_spent INTEGER NOT NULL DEFAULT 0,
                    wall_clock_budget_s REAL NOT NULL DEFAULT 3600.0,
                    started_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dag_nodes (
                    id TEXT PRIMARY KEY,
                    dag_id TEXT NOT NULL REFERENCES dags(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'agent',
                    agent TEXT NOT NULL DEFAULT 'coding',
                    task TEXT NOT NULL DEFAULT '',
                    repo TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    effort TEXT NOT NULL DEFAULT '',
                    optional INTEGER NOT NULL DEFAULT 0,
                    depends_on TEXT NOT NULL DEFAULT '[]',
                    energy_cost INTEGER NOT NULL DEFAULT 10,
                    status TEXT NOT NULL DEFAULT 'pending',
                    job_id TEXT NOT NULL DEFAULT '',
                    result_summary TEXT NOT NULL DEFAULT '',
                    inbox_item_id TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL,
                    UNIQUE(dag_id, name)
                );
                CREATE INDEX IF NOT EXISTS idx_dag_nodes_dag ON dag_nodes(dag_id, status);
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(dag_nodes)").fetchall()}
            for col_name in ("provider", "model", "effort"):
                if col_name not in cols:
                    try:
                        conn.execute(f"ALTER TABLE dag_nodes ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
            if "optional" not in cols:
                try:
                    conn.execute("ALTER TABLE dag_nodes ADD COLUMN optional INTEGER NOT NULL DEFAULT 0")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def create_dag(self, title, objective, nodes, *, tenant_id="", energy_budget=100, wall_clock_budget_s=3600.0):
        title = _require_str(title, "title").strip()
        objective = _require_str(objective, "objective", default="")
        tenant_id = _require_str(tenant_id, "tenant_id", default="").strip()
        if not tenant_id:
            tenant_id = company_brain.resolve_active_tenant_id(self.brain)
        if not title or not nodes:
            raise ValueError("A DAG requires a title and at least one node.")
        energy_budget = _require_int(energy_budget, "energy_budget", minimum=1)
        wall_clock_budget_s = _require_positive_finite_float(wall_clock_budget_s, "wall_clock_budget_s")
        _validate_acyclic(nodes)
        dag_id = uuid4().hex[:12]
        now = time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO dags(
                    id, title, objective, tenant_id, status, energy_budget, energy_spent,
                    wall_clock_budget_s, started_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', ?, 0, ?, NULL, ?, ?)
                """,
                (dag_id, title[:240], (objective or title)[:2000], tenant_id,
                 energy_budget, wall_clock_budget_s, now, now),
            )
            for node in nodes:
                node_id = uuid4().hex[:12]
                conn.execute(
                    """
                    INSERT INTO dag_nodes(
                        id, dag_id, name, kind, agent, task, repo, provider, model, effort, optional, depends_on, energy_cost,
                        status, job_id, result_summary, inbox_item_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', '', '', ?)
                    """,
                    (
                        node_id,
                        dag_id,
                        node["name"].strip(),
                        _require_str(node.get("kind"), "node.kind", default="agent"),
                        (_require_str(node.get("agent"), "node.agent", default="coding").strip() or "coding"),
                        _require_str(node.get("task"), "node.task", default="").strip()[:4000],
                        _require_str(node.get("repo"), "node.repo", default="").strip(),
                        _require_str(node.get("provider"), "node.provider", default="").strip(),
                        _require_str(node.get("model"), "node.model", default="").strip(),
                        _require_str(node.get("effort"), "node.effort", default=""),
                        int(bool(node.get("optional", False))),
                        json.dumps(list(node.get("depends_on") or ())),
                        _require_int(node.get("energy_cost", 10), "node.energy_cost", minimum=0),
                        now,
                    ),
                )
        return dag_id

    def get_dag(self, dag_id):
        with self._connect() as conn:
            dag = conn.execute("SELECT * FROM dags WHERE id = ?", (dag_id,)).fetchone()
            if dag is None:
                return None
            nodes = conn.execute("SELECT * FROM dag_nodes WHERE dag_id = ? ORDER BY rowid ASC", (dag_id,)).fetchall()
        return {
            **dict(dag),
            "nodes": [{**dict(n), "optional": bool(n["optional"]), "depends_on": json.loads(n["depends_on"])} for n in nodes],
        }

    def list_dags(self, *, active_only=False, limit=30):
        sql = "SELECT * FROM dags"
        params = []
        if active_only:
            sql += " WHERE status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self.get_dag(r["id"]) for r in rows]

    def complete_node(self, dag_id, node_name, *, status="completed", result_summary="", extra_energy=0):
        if status not in {"completed", "failed", "cancelled", "skipped"}:
            raise ValueError("Node completion status must be completed, failed, cancelled, or skipped.")
        now = time()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE dag_nodes SET status = ?, result_summary = ?, updated_at = ? WHERE dag_id = ? AND name = ?",
                (status, (result_summary or "")[:2000], now, dag_id, node_name),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Unknown node {node_name!r} in DAG {dag_id}.")
            if extra_energy:
                conn.execute(
                    "UPDATE dags SET energy_spent = energy_spent + ?, updated_at = ? WHERE id = ?",
                    (max(0, int(extra_energy)), now, dag_id),
                )

    def approve_gate(self, dag_id, node_name, *, approved=True, note=""):
        dag = self.get_dag(dag_id)
        if dag is None:
            raise ValueError(f"Unknown DAG: {dag_id}")
        node = next((n for n in dag["nodes"] if n["name"] == node_name), None)
        if node is None or node["kind"] != "approval_gate":
            raise ValueError(f"Node {node_name!r} is not an approval gate in DAG {dag_id}.")
        if node["status"] != "awaiting_approval":
            raise ValueError(f"Approval gate {node_name!r} is in state {node['status']!r}, not awaiting_approval.")
        self.complete_node(
            dag_id,
            node_name,
            status="completed" if approved else "failed",
            result_summary=note or ("Approved by operator" if approved else "Rejected by operator"),
        )
        if node["inbox_item_id"]:
            try:
                self.brain.resolve_decision(
                    node["inbox_item_id"],
                    ("Approved: " if approved else "Rejected: ") + (note or "operator decision"),
                )
            except ValueError:
                pass

    def _claim_node(self, dag_id, node_id, new_status, *, energy_cost=0, job_id=None, now=None):
        """Atomically claim a pending node, persist any pre-allocated job_id, and reserve energy inside BEGIN IMMEDIATE."""
        current = time() if now is None else now
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            dag_row = conn.execute("SELECT status, energy_budget, energy_spent FROM dags WHERE id = ?", (dag_id,)).fetchone()
            if dag_row is None or dag_row["status"] in TERMINAL_DAG_STATES:
                return "dag_terminal"
            if energy_cost and int(dag_row["energy_spent"]) + int(energy_cost) > int(dag_row["energy_budget"]):
                return "budget_exceeded"
            if job_id is not None:
                cur = conn.execute(
                    "UPDATE dag_nodes SET status = ?, job_id = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                    (new_status, str(job_id), current, node_id),
                )
            else:
                cur = conn.execute(
                    "UPDATE dag_nodes SET status = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                    (new_status, current, node_id),
                )
            if cur.rowcount == 0:
                return "already_claimed"
            if energy_cost:
                conn.execute(
                    "UPDATE dags SET energy_spent = energy_spent + ?, updated_at = ? WHERE id = ?",
                    (int(energy_cost), current, dag_id),
                )
            return "claimed"

    def _invoke_dispatcher(self, dag, node, nodes_by_name, dispatcher, current):
        """Run dispatcher with in-process deduplication and upstream dependency summaries."""
        node_id = node["id"]
        with self._active_dispatches_lock:
            if node_id in self._active_dispatches:
                return
            self._active_dispatches.add(node_id)
        try:
            upstream = {
                dep: nodes_by_name[dep]["result_summary"]
                for dep in node["depends_on"]
                if dep in nodes_by_name and nodes_by_name[dep].get("result_summary")
            }
            payload_node = {**node, "upstream_summaries": upstream}
            try:
                dispatched = dispatcher(dag, payload_node)
            except Exception as exc:
                self.complete_node(dag["id"], node["name"], status="failed", result_summary=f"Dispatch failed: {exc}")
                return
            dispatched = dispatched if isinstance(dispatched, dict) else {}
            raw_status = dispatched.get("status")
            if raw_status is None or raw_status == "":
                new_status = "running"
            elif raw_status == "queued":
                new_status = "running"
            elif isinstance(raw_status, str) and raw_status in VALID_DISPATCH_STATUSES:
                new_status = raw_status
            else:
                self.complete_node(
                    dag["id"],
                    node["name"],
                    status="failed",
                    result_summary=f"Dispatch returned invalid status: {raw_status!r}",
                )
                return
            returned_job_id = str(dispatched.get("job_id") or node.get("job_id") or "")
            summary = str(dispatched.get("summary") or "")[:2000]
            with self._connect() as conn:
                conn.execute(
                    "UPDATE dag_nodes SET status = ?, job_id = ?, result_summary = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'dispatching'",
                    (new_status, returned_job_id, summary, current, node_id),
                )
        finally:
            with self._active_dispatches_lock:
                self._active_dispatches.discard(node_id)

    def tick(self, dag_id, *, dispatcher=None, poll_job=None, now=None, trace_path=None):
        """Advance one DAG deterministically with atomic SQLite claims, crash-safe dispatch recovery, and budget enforcement."""
        current = time() if now is None else now
        dag = self.get_dag(dag_id)
        if dag is None or dag["status"] in TERMINAL_DAG_STATES:
            return dag

        started_at = dag["started_at"] or current
        if dag["started_at"] is None:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE dags SET started_at = COALESCE(started_at, ?), status = 'running', updated_at = ? "
                    "WHERE id = ? AND status = 'pending'",
                    (started_at, current, dag_id),
                )
            dag = self.get_dag(dag_id)
            started_at = dag["started_at"] or current

        # 1. Poll running nodes and recover any interrupted 'dispatching' nodes across crashes/restarts.
        nodes_by_name = {n["name"]: n for n in dag["nodes"]}
        for node in dag["nodes"]:
            if node["status"] == "running" and not node["job_id"]:
                self.complete_node(
                    dag_id,
                    node["name"],
                    status="failed",
                    result_summary="Orphaned running node had no persisted job_id after supervisor restart.",
                )
                continue
            if node["status"] == "dispatching":
                if not node["job_id"]:
                    self.complete_node(
                        dag_id,
                        node["name"],
                        status="failed",
                        result_summary="Interrupted dispatching node had no pre-allocated job_id.",
                    )
                    continue
                if poll_job is None:
                    continue
                with self._active_dispatches_lock:
                    in_flight = node["id"] in self._active_dispatches
                if in_flight:
                    continue
                state = poll_job(node["job_id"])
                if isinstance(state, dict):
                    job_status = state.get("status")
                    if job_status == "completed":
                        self.complete_node(
                            dag_id,
                            node["name"],
                            status="completed",
                            result_summary=state.get("summary") or state.get("result") or "Completed",
                        )
                    elif job_status in {"failed", "blocked", "cancelled", "interrupted"}:
                        self.complete_node(
                            dag_id,
                            node["name"],
                            status="failed",
                            result_summary=state.get("detail") or job_status,
                        )
                    elif job_status == "created":
                        if dispatcher is not None:
                            self._invoke_dispatcher(dag, node, nodes_by_name, dispatcher, current)
                    else:
                        with self._connect() as conn:
                            conn.execute(
                                "UPDATE dag_nodes SET status = 'running', updated_at = ? "
                                "WHERE id = ? AND status = 'dispatching'",
                                (current, node["id"]),
                            )
                elif dispatcher is not None:
                    # Supervisor crashed after claiming 'dispatching' and before creating the job on disk.
                    self._invoke_dispatcher(dag, node, nodes_by_name, dispatcher, current)
                continue
            if poll_job is not None and node["status"] == "running" and node["job_id"]:
                state = poll_job(node["job_id"])
                if not isinstance(state, dict):
                    continue
                job_status = state.get("status")
                if job_status == "completed":
                    self.complete_node(dag_id, node["name"], status="completed",
                                       result_summary=state.get("summary") or state.get("result") or "Completed")
                elif job_status in {"failed", "blocked", "cancelled", "interrupted"}:
                    self.complete_node(dag_id, node["name"], status="failed",
                                       result_summary=state.get("detail") or job_status)
        dag = self.get_dag(dag_id)

        # 2. Enforce wall-clock budget atomically.
        if (current - started_at) > float(dag["wall_clock_budget_s"]):
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE dags SET status = 'budget_exhausted', updated_at = ? "
                    "WHERE id = ? AND status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')",
                    (current, dag_id),
                )
                if cur.rowcount > 0:
                    conn.execute(
                        "UPDATE dag_nodes SET status = 'cancelled', updated_at = ? WHERE dag_id = ? AND status = 'pending'",
                        (current, dag_id),
                    )
            if cur.rowcount > 0:
                self.brain.enqueue_decision(
                    source="dag_runner", kind="budget_exhausted", priority="urgent",
                    title=f"DAG '{dag['title']}' exceeded wall-clock budget",
                    detail=f"Elapsed {int(current - started_at)}s > {int(dag['wall_clock_budget_s'])}s",
                    tenant_id=dag["tenant_id"], ref_id=f"{dag_id}:wall_clock",
                )
            return self.get_dag(dag_id)

        nodes_by_name = {n["name"]: n for n in dag["nodes"]}

        # 3. Skip pending nodes whose dependencies failed/cancelled/skipped; atomically claim and advance ready nodes.
        for node in dag["nodes"]:
            if node["status"] != "pending":
                continue
            dep_nodes = [nodes_by_name[d] for d in node["depends_on"]]
            if any(
                dn["status"] in {"failed", "cancelled"} or (dn["status"] == "skipped" and not dn.get("optional"))
                for dn in dep_nodes
            ):
                with self._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "UPDATE dag_nodes SET status = 'skipped', result_summary = 'Skipped due to failed dependency', "
                        "updated_at = ? WHERE id = ? AND status = 'pending'",
                        (current, node["id"]),
                    )
                continue
            if not all(
                dn["status"] == "completed" or (dn["status"] == "skipped" and dn.get("optional"))
                for dn in dep_nodes
            ):
                continue

            # Node is READY!
            if node["kind"] == "approval_gate":
                claim = self._claim_node(dag_id, node["id"], "awaiting_approval", energy_cost=0, now=current)
                if claim != "claimed":
                    continue
                inbox_id = self.brain.enqueue_decision(
                    source="dag_runner", kind="approval_gate", priority="urgent",
                    title=f"Approve gate '{node['name']}' in DAG '{dag['title']}'",
                    detail=node["task"] or dag["objective"],
                    tenant_id=dag["tenant_id"], ref_id=f"{dag_id}:{node['name']}",
                )
                with self._connect() as conn:
                    conn.execute("UPDATE dag_nodes SET inbox_item_id = ?, updated_at = ? WHERE id = ?",
                                 (inbox_id, current, node["id"]))
                continue

            cost = int(node["energy_cost"])
            if node["kind"] == "notify":
                claim = self._claim_node(dag_id, node["id"], "completed", energy_cost=cost, now=current)
                if claim == "budget_exceeded":
                    self._exhaust_energy_budget(dag, node, current)
                    return self.get_dag(dag_id)
                if claim != "claimed":
                    continue
                self.brain.enqueue_decision(
                    source="dag_runner", kind="notification", priority="normal",
                    title=f"DAG '{dag['title']}': {node['name']}",
                    detail=node["task"] or dag["objective"],
                    tenant_id=dag["tenant_id"], ref_id=f"{dag_id}:notify:{node['name']}",
                )
                with self._connect() as conn:
                    conn.execute("UPDATE dag_nodes SET result_summary = 'Notified Decision Inbox', updated_at = ? WHERE id = ?",
                                 (current, node["id"]))
                continue

            # Agent node: refuse to fabricate fake unpollable job IDs when no dispatcher is configured.
            if dispatcher is None:
                # Still enforce energy budget check cleanly so budget guardrails trigger deterministically.
                fresh = self.get_dag(dag_id)
                if int(fresh["energy_spent"]) + cost > int(fresh["energy_budget"]):
                    self._exhaust_energy_budget(fresh, node, current)
                    return self.get_dag(dag_id)
                self.brain.enqueue_decision(
                    source="dag_runner", kind="dispatcher_unavailable", priority="normal",
                    title=f"DAG '{dag['title']}' node '{node['name']}' awaiting worker dispatcher",
                    detail=f"Agent '{node['agent']}' node could not launch because no job dispatcher was configured.",
                    tenant_id=dag["tenant_id"], ref_id=f"{dag_id}:nodispatch:{node['name']}",
                )
                continue

            pre_job_id = uuid4().hex[:12]
            claim = self._claim_node(dag_id, node["id"], "dispatching", energy_cost=cost, job_id=pre_job_id, now=current)
            if claim == "budget_exceeded":
                self._exhaust_energy_budget(self.get_dag(dag_id), node, current)
                return self.get_dag(dag_id)
            if claim != "claimed":
                continue

            dispatch_node = {**node, "job_id": pre_job_id}
            self._invoke_dispatcher(dag, dispatch_node, nodes_by_name, dispatcher, current)

        # 4. Recompute overall DAG status atomically (prevents duplicate Organism traces / finished alerts).
        dag = self.get_dag(dag_id)
        states = {n["status"] for n in dag["nodes"]}
        if states <= TERMINAL_NODE_STATES:
            non_optional_failures = any(
                n["status"] in {"failed", "cancelled"} for n in dag["nodes"]
            )
            has_completed = any(n["status"] == "completed" for n in dag["nodes"])
            final_status = "failed" if (non_optional_failures or not has_completed) else "completed"
            effective_tenant_id = (dag.get("tenant_id") or "").strip() or company_brain.resolve_active_tenant_id(self.brain)
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE dags SET status = ?, tenant_id = ?, updated_at = ? "
                    "WHERE id = ? AND status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')",
                    (final_status, effective_tenant_id, current, dag_id),
                )
            if cur.rowcount > 0:
                dag = self.get_dag(dag_id)
                completed_summaries = [
                    f"[{n['name']}] {(n.get('result_summary') or '').strip()}"
                    for n in dag["nodes"]
                    if n.get("status") == "completed" and (n.get("result_summary") or "").strip()
                ]
                training_payload = None
                if final_status == "completed" and completed_summaries and (dag.get("objective") or "").strip():
                    clean_obj = company_brain.scrub_training_text(dag["objective"] or "").strip()
                    clean_ans = company_brain.scrub_training_text("\n\n".join(completed_summaries)).strip()
                    if clean_obj and clean_ans:
                        training_payload = {
                            "task_family": f"amosd-dag-{(dag.get('title') or 'ops').lower().replace(' ', '-')[:48]}",
                            "user": clean_obj[:8000],
                            "assistant": clean_ans[:12000],
                            "target_kind": "verified-synthesis",
                            "deidentified": True,
                        }
                if final_status == "completed":
                    trace_checks = [
                        {"node": n["name"], "status": n["status"]}
                        for n in dag["nodes"]
                        if n["status"] != "skipped"
                    ]
                else:
                    trace_checks = [{"node": n["name"], "status": n["status"]} for n in dag["nodes"]]
                company_brain.export_organism_trace(
                    episode_id=dag_id,
                    tenant_id=effective_tenant_id,
                    role="dag_orchestrator",
                    provider="amosd",
                    model="multi-agent-dag",
                    task=dag["objective"],
                    energy_spent=dag["energy_spent"],
                    verifier_outcome="passed" if final_status == "completed" else "failed",
                    checks=trace_checks,
                    training_payload=training_payload,
                    path=trace_path,
                )
                self.brain.enqueue_decision(
                    source="dag_runner",
                    kind="dag_finished",
                    priority="normal" if final_status == "completed" else "urgent",
                    title=f"DAG '{dag['title']}' {final_status}",
                    detail=f"Nodes: {', '.join(f'{n['name']}={n['status']}' for n in dag['nodes'])} (energy {dag['energy_spent']}/{dag['energy_budget']})",
                    tenant_id=dag["tenant_id"],
                    ref_id=f"{dag_id}:finished",
                )
        elif "awaiting_approval" in states and not (states & {"running", "dispatching"}):
            with self._connect() as conn:
                conn.execute(
                    "UPDATE dags SET status = 'awaiting_approval', updated_at = ? "
                    "WHERE id = ? AND status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')",
                    (current, dag_id),
                )
            dag = self.get_dag(dag_id)
        else:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE dags SET status = 'running', updated_at = ? "
                    "WHERE id = ? AND status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')",
                    (current, dag_id),
                )
            dag = self.get_dag(dag_id)
        return dag

    def _exhaust_energy_budget(self, dag, node, current):
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE dags SET status = 'budget_exhausted', updated_at = ? "
                "WHERE id = ? AND status NOT IN ('completed', 'failed', 'budget_exhausted', 'cancelled')",
                (current, dag["id"]),
            )
            if cur.rowcount > 0:
                conn.execute(
                    "UPDATE dag_nodes SET status = 'cancelled', result_summary = 'Cancelled: mission energy budget exhausted', "
                    "updated_at = ? WHERE dag_id = ? AND status = 'pending'",
                    (current, dag["id"]),
                )
        if cur.rowcount > 0:
            self.brain.enqueue_decision(
                source="dag_runner", kind="budget_exhausted", priority="urgent",
                title=f"DAG '{dag['title']}' exhausted energy budget",
                detail=f"Node '{node['name']}' needs {node['energy_cost']} energy; spent {dag['energy_spent']}/{dag['energy_budget']}.",
                tenant_id=dag["tenant_id"], ref_id=f"{dag['id']}:energy",
            )

    def tick_all(self, *, dispatcher=None, poll_job=None, now=None, trace_path=None):
        results = []
        for dag in self.list_dags(active_only=True):
            results.append(self.tick(dag["id"], dispatcher=dispatcher, poll_job=poll_job, now=now, trace_path=trace_path))
        return results
