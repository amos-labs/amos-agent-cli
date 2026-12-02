# Engineering proposal for continuous AMOS conversation and worker recovery

**Draft for engineering review · 1 December 2026**

Give each person one continuing conversation with AMOS by default. Opening the phone, restarting a terminal, or switching models should bring them back to the work they care about. They can still open a private session or a separate project conversation. A company switch must be visible and must change which information and actions are available.

Three things need independent lifetimes. **Conversation history** records what people said and decided. **Working context** is the bounded set of information a model needs for this turn. **Job state** records what actually ran, what remains open, and who can authorize the next step. Closing a window ends none of those obligations. Clearing working context should be routine.

## The operator experience

An operator starts a Rails preview job at a desk. Later, on the phone, they ask “Anything I need to do?” AMOS can answer, “The patch is saved. I found the required Ruby. The tests still need a database. I’m starting an isolated one under this job’s existing permissions.” The operator can change the subject while the job continues. If starting the database needs new authority, AMOS instead presents the specific decision and waits. When the operator returns to the terminal, they see the same decision, its outcome, and the test result when one exists.

A status question deserves an answer from available evidence. A request to investigate can start more work. The orchestrator should interpret both using recent conversation and fresh job state, then tell the operator what it knows and what it will check before starting a longer investigation. Retain that update in the shared history. Ordinary conversation must never silently change a worker’s assignment. When the operator does give a worker new instructions, AMOS should identify the job and acknowledge when the worker receives them.

## Foundations already in place

| Component | What exists today | Proposed extension |
| --- | --- | --- |
| Native harness | Named sessions persist history and checkpoints. Recent turns and task-notebook observations fit within an input budget. The orchestrator can discuss a running job and send guidance. | A default continuing view, scoped context assembly, and stable references that survive device and model changes. [Sessions](../session.py) · [History](../conversation_history.py) · [Notebook](../task_notebook.py) |
| Search | SQLite FTS5 indexes named conversations, including archived chats. Task observations and company memories have their own indexes. | Search across permitted sources by company, project, time, decision, and job. Return the source exchange or receipt. [Conversation index](../conversation_index.py) · [Company memory](../company_brain.py) |
| Workers and daemon | A worker can ask its orchestrator a factual question or wait for a user answer. The daemon watches job states and maintains an inbox. | Structured blocker events, recovery attempts, and reconciliation when the worker goes silent or the terminal closes. [Worker questions](../worker_questions.py) · [Supervisor](../amosd.py) |
| Managed platform and Companion | Linked coding reviews can be inspected on the phone. The coding-review API archives client-reported results. The platform separately defines approvals, human decisions, and execution receipts. | Connect chat and phone to the same pending decision through the platform’s authorization path. Keep review archives informational. See managed-platform engineering docs `CODING-JOB-REVIEWS.md` and `AUTONOMOUS-RUNS.md`. |

## One conversation with explicit scopes

Make the default home view a chronological conversation that can span the operator’s authorized work. Give each message and work item an owning scope at creation: personal, or a specific membership and company. Project and job references narrow that scope. A visible indicator names the current company on every device. Changing it in one window must never silently retarget a command being composed on another device.

Topic boundaries organize the history. The operator can return to “the preview job” without remembering a chat name. A side conversation can have its own audience, retention, and sharing rules. A team-facing reply draws only on material shareable with that audience, even when the operator can see more in their personal view. For a high-impact action with an ambiguous company or job, ask which one. A conversation or account identifier alone confers no authority.

## Working context and clearing

At each turn, the harness assembles context for the selected model in this order:

1. Reserve space for the response and the tools available on this turn. Load the latest user request, active scope, and immediately preceding exchange.
2. Load outstanding commitments, unresolved decisions, explicit corrections, and fresh records for the jobs in focus. Preserve the distinction between a worker report, a local observation, and an independently verified result.
3. Add a short summary of earlier work and a few relevant source excerpts within the remaining budget. Each summary carries its scope, source event IDs, and the last event it covers. A later correction supersedes the earlier decision in the working view.
4. Rebuild the context when the model changes, the operator switches scope, or the turn would exceed the selected model’s budget. Long logs and full patches stay in their artifact stores. Qwen can work with a compact handoff and fetch more evidence when needed.

**“Clear context”** starts the next turn with a fresh working set. The saved conversation, pending decisions, and jobs remain available. **“Forget this”** is a separate operation with a stated scope: remove eligible history and derived summaries, index entries, and cached copies, and explain any records that must be retained. **Private mode** keeps its conversation out of shared history and retrieval. An offline device applies deletion and access-change events before making synchronized history searchable again.

## Search that can answer what we decided

Start with the existing full-text index and explicit filters. Exact lookup is best for a job ID, file path, or error message. “What did we decide about the contract language last week?” needs date and company resolution, decision records, surrounding turns, and any later amendment. “Did the tests eventually pass?” should follow the job to its latest verification receipt. A discussion predicting success cannot establish that a test passed.

Apply membership, company, audience, and private-mode restrictions **before retrieval and ranking**. Combine exact matches, recency, entity links, and record type. Return a few dated excerpts with links to the original messages or artifacts. Where evidence conflicts, show the correction or say what is still unknown. Add semantic retrieval only if a replay set shows it improves paraphrased recall beyond this baseline. Apply the same access, deletion, and provenance rules to embeddings as to the source records.

## Who owns what across devices

| Owner | Responsibility |
| --- | --- |
| Managed platform | Authenticate the actor and device, enforce current membership, order synchronized events within each scope, persist shared decisions, and deliver updates to authorized clients. Reuse existing decision and approval primitives where their contracts fit. |
| Native orchestrator | Carry the conversation, interpret interruptions, route guidance, choose whether to consult a planner or checker, and explain results. Changing providers keeps the same conversation and outstanding work. |
| Local worker | Execute within its assigned workspace, save progress and artifacts, report blockers, and rerun the original checks after recovery. |
| Always-on `amosd` | Maintain the local outbox and sync cursor, watch for overdue work, deliver authorized decisions to the owning worker, and reconcile after restarts. A live worker can report straight to its orchestrator. The daemon earns its place when a terminal closes, a device disconnects, or a worker stops reporting. |
| Terminal and Companion | Render the same permitted conversation and decision state. Keep drafts device-local. A notification deep-links to the relevant decision and can omit sensitive content from the lock screen. |

Give events a stable ID, owner and scope, conversation ID, author, device, timestamp, and optional parent event, job, decision, or artifact reference. Assign a server sequence on acceptance. Offline clients queue locally and retry with the same event ID. Display unsynced messages as pending. Concurrent user messages can both be retained. Conflicting decisions require a conditional state transition against the decision version.

Keep separate records for **approval granted**, **worker received it**, **action applied**, and **result verified**. Persist the action ID before dispatch. If the worker dies after applying an action but before acknowledging it, reconcile against observable state. An ambiguous action pauses for inspection. Replaying the approval alone cannot establish whether the action ran.

## Worker stall and environment recovery

The Nuvola preview exposed two distinct failures. The worker sandbox ran Ruby 3.4.12 while the project pinned 3.4.4. In a disposable reproduction, making the installed 3.4.4 runtime available read-only let RSpec load Rails. Rails then failed to connect to PostgreSQL before any examples ran. A saved patch and zero executed examples are the correct starting evidence for recovery.

1. **Detect and report.** Preflight the project’s pinned runtime, locked dependencies, writable scratch directories, and declared test services. A blocker event names the failing stage, observed error, last successful step, checkpoint, and attempts. Track worker heartbeat separately from operation progress. A quiet database migration with a live worker can legitimately take time.
2. **Recover within existing authority.** The orchestrator chooses a bounded repair. For this job, select the exact Ruby runtime, provision job-local log and temporary directories, and start an isolated test PostgreSQL instance if already allowed. Use the project’s test schema and synthetic data. Record changes in the job environment manifest. Keep credentials and production services outside the worker environment.
3. **Use specialist help selectively.** The planner can propose a different recovery after an unsuccessful attempt. The checker validates the repair by running the original acceptance command against the saved patch. The orchestrator remains responsible for the outcome. Repeating an unchanged failure consumes the retry budget and surfaces a blocker.
4. **Escalate a real decision.** If the repair needs additional authority, pause the job and create one expiring decision with the exact action, company, job, resource, cost or access change where relevant, and alternatives. Chat and phone render that same decision. Approval from either surface authorizes only its bound action. A decline leaves the patch available. A changed action requires a new decision.
5. **Close the loop.** Return the observed test result to the original conversation. If the phone approved while the machine was offline, show “approved, awaiting worker” until the machine acknowledges it. Keep routine recovery quiet except for meaningful progress, operator-requested updates, and decisions.

## Delivery order and release gates

| Phase | Build | Evidence required to advance |
| --- | --- | --- |
| 1. Recover one real worker | Implement the Rails preflight, blocker event, bounded repair, and orchestration handoff. Preserve the patch across restart. | Replay the Nuvola acceptance command in the worker environment. Record the example count and exit status. Demonstrate that an application failure remains visible after environment repair. |
| 2. Reach the operator anywhere | Bind blockers and decisions to stable identities. Connect daemon delivery, chat, and Companion to one decision record. | Close the terminal, approve from the phone, restart the daemon mid-delivery, and observe one applied action. Repeat with decline, expiry, a duplicate tap, and the wrong company. |
| 3. Make continuity the default | Add the continuing view, context clearing, scoped search and source links. Preserve existing named chats as navigable topics. | Switch terminal to phone and Qwen to a frontier model. Recover the original decision with its source, the current job status, and any later correction. Verify that private or revoked content stays out of results and model inputs. |
| 4. Expand based on measurements | Improve ranking and context compaction using representative operator questions. Add further channels using the same event contract. | Compare against full-text search on a labeled recall set. Track time to first useful reply, workspace calls per simple recap, correct source retrieval, recovery success, duplicate effects, and unnecessary user interruptions. |

Roll out behind a per-user opt-in. New local events can sync after the operator connects the intended account and company. Import old named chats by explicit selection, retain source turn IDs, and ask the operator to classify ambiguous history before making it available remotely. Existing chat and job commands remain usable during rollout. Disabling the new view should preserve queued jobs, outstanding decisions, and access to the original local histories.

**Decision requested:** adopt one continuing operator experience with scoped records and bounded model context. Start with the worker recovery test. Use its durable job and decision IDs as the first records that can follow the operator from desk to phone and back.

---

## Codebase audit and concrete implementation plan (2 December 2026)

An audit across `amos-agent-cli`, `amos-managed-platform`, `amos-desktop`, and adjacent local checkouts identified the exact code seams, gaps, and repository boundaries required to execute Phases 1–3.

### 0. Canonical repository boundaries and harness hygiene

1. **Canonical local runtime (`amos-labs/amos-agent-cli`).**
   Both `~/.local/bin/amos-coding-agent` (invoked by `amos-desktop/src-tauri/src/coding.rs`) and `~/.config/systemd/user/amosd.service` execute directly from `amos-agent-cli` (`harness.py` and `amosd.py`). Freeze personal/legacy checkouts (`rickbarkley/amos-home-agent`, `coding-harness`) against new runtime edits; verify any unported computer-use delta before archiving `amos-home-agent`.
2. **State directory convergence (`session.py`, `company_brain.py`).**
   `state_directory()` currently falls back to `~/.local/state/coding-harness` unless `~/.local/state/amos-agent-cli` already exists. Add an explicit one-time migration/symlink guard so CLI turns, `amosd`, and `amos-desktop` never split `jobs/`, `sessions/`, and `amos_brain.sqlite3` across two state directories.
3. **Eliminate `plan_review_unresolved` bookkeeping stalls (`harness.py`, `task_plan.py`, `progress_watch.py`).**
   - *Observed gap:* In `harness.py` (`review_due()` / `plan_review` loop), when a `task_plan` step triggers review and `decide` becomes true, the harness clears `probe_tools`, swaps in a synthetic prompt with only `record_outcome` / `set_task_plan`, and aborts the whole turn with `stop_reason = "plan_review_unresolved"` if model-authored quote/line/JSON-field matching fails more than 4 times—even on `advisory=True` plans.
   - *Fix:* Attach structured execution receipts (`note_id`, `tool`, `exit_code`, `command_sha256`, `output_sha256`, `artifact_path`) automatically when tools finish, allow `record_outcome` to pin a `receipt` handle directly without brittle substring matching, and never strip `probe_tools` or hard-stop an `advisory=True` plan on `plan_review_unresolved`. Reserve hard proof gates strictly for external/stateful deliverables (`start_job`, `worker_checks`, `delivery_status`).

### Track A — Phase 1 implementation spec (`amos-agent-cli`: worker preflight & bounded recovery)

#### Audited gaps in current Phase 1 code
- **Sandbox & `PATH` hardcoding (`coding_checks.py`, `worker_gems.py`):**
  - `SYSTEM_PATH` on Linux is hardcoded to `"/usr/local/bin:/usr/bin:/bin"`.
  - Bubblewrap (`bwrap --unshare-all --clearenv --ro-bind /usr /usr ... --tmpfs /tmp`) omits user version managers (`~/.local/share/mise/installs/...`, `~/.rbenv`, etc.), forcing `/usr/bin/ruby` (3.4.12) even when `.ruby-version` / `Gemfile.lock` pins `3.4.4` and `mise` already has `3.4.4` installed on disk.
  - `run_check()` mounts the repo `--ro-bind <repo> /work` with only `/tmp` writable, causing Rails/RSpec checks that touch `/work/tmp`, `/work/log`, or `/work/storage` to fail on read-only filesystem writes.
  - `--unshare-all` isolates loopback networking and `--tmpfs /tmp` hides host `/tmp` Unix sockets, so database-backed specs cannot reach PostgreSQL unless a job-scoped Unix socket is explicitly mounted.
  - `worker_gems.install()` resolves `ruby` via `SYSTEM_PATH` instead of the project’s pinned runtime and has no Bundler lockfile / host gem-cache awareness.
- **No preflight, heartbeat separation, or checker-only replay (`jobs.py`, `harness.py`):**
  - `--job-worker` in `harness.py` runs the full LLM editing loop before running a single check; environment failures after saving `changes.patch` collapse into `status = "partial"` (`"Patch saved. One or more checks failed."`) indistinguishable from test regressions.
  - `jobs.inspect_job()` only probes `flock` on `worker.lock`; there is no heartbeat timestamp separate from quiet long-IO steps (such as `rails db:migrate`), and `automatic_restarts` only retries `interrupted` once blindly.

#### File-level build tasks (Phase 1)
1. **`worker_env.py` (new module) — Project preflight & `<job_dir>/env-manifest.json`:**
   - Parse `.ruby-version`, `.tool-versions`, `mise.toml`, `Gemfile.lock`, `package.json`, and `config/database.yml` before `run_task()` starts.
   - Resolve installed host runtimes (e.g., `~/.local/share/mise/installs/ruby/3.4.4`) as immutable read-only mounts; verify `ruby -v` and `bundle check` against locked dependencies.
   - Provision job-local writable scratch directories (`<job_dir>/scratch/{tmp,log,storage}`) and, when policy permits local synthetic test services, manage an ephemeral PostgreSQL cluster (`initdb --auth=trust` under `<job_dir>/services/postgres/data`, Unix socket in `<job_dir>/services/postgres/run`, test DB creation + `db:schema:load` / `db:migrate` with `.env` production secrets stripped).
   - Persist every resolved mount, env var, runtime path, and service PID/socket in `<job_dir>/env-manifest.json`.
2. **`coding_checks.py` & `worker_gems.py` — Manifest-driven sandbox mounts:**
   - Extend `check_command()`, `run_check()`, and `run_worktree_shell()` to accept `env_manifest`: `--ro-bind` the pinned runtime into `/run/amos-runtime/...` at the front of `PATH`, `--bind` job scratch dirs over `/work/tmp` and `/work/log` (preserving `--ro-bind` on `/work` source files during `run_check`), and `--bind` `<job_dir>/services/postgres/run` to `/run/amos-postgres` (`PGHOST=/run/amos-postgres`, `RAILS_ENV=test`, `DISABLE_SSE=true`).
   - Update `worker_gems.py` to execute under the manifest’s pinned Ruby binary and reuse read-only host Bundler cache artifacts before network fetch.
3. **`jobs.py` & `harness.py` — Heartbeat, structured blockers, and `--replay-checks`:**
   - Write `<job_dir>/heartbeat.json` (`updated_at`, `pid`, `stage`, `active_command`, `command_started_at`) on a background timer inside `WorkerControls` so `amosd` and `/jobs` distinguish a dead worker from a quiet migration.
   - Add a structured `blocker` object on `job.json`: `{stage, category, error_code, summary, observed, expected, last_good_step, patch_sha256, attempts, required_authority}` and status `"awaiting_decision"` when repair crosses an authority boundary.
   - Add `--replay-checks` to `harness.py --job-worker` so after `worker_env.py` repairs the manifest (or an operator approves a service/dependency action), the checker reruns `job["checks"]` directly against the saved `changes.patch` (`patch_sha256` verified) without re-invoking the coding model.
4. **Tests & Phase 1 gate (`tests/test_worker_env.py`, Nuvola live replay):**
   - Unit + Bubblewrap integration tests covering Ruby version mismatch (`3.4.12` vs `3.4.4`), read-only `/work` with writable `/work/tmp`, isolated PG socket mount, and `--replay-checks` preserving `changes.patch`.
   - Live gate on `nuvola_academy`: replay RSpec acceptance check against a saved patch, record example count + exit code, and verify a deliberate spec failure still reports `"failed"` (application defect) rather than `"environment_blocked"`.

### Track B — Phase 2 implementation spec (`amos-managed-platform` + `amosd` + `amos-desktop` / Companion)

#### Audited gaps in current Phase 2 code
- **`coding_sync.py` is write-once, one-way, and skips orchestrator jobs:**
  - `coding_sync.cycle()` ignores any job where `job.get("coding_cli")` is false (skipping all orchestrator `start_job` workers), uploads only terminal snapshots via `PUT /api/v1/coding-jobs/{id}`, and has no inbound sync cursor for decisions or instructions.
- **`amosd.py` is local-only for job watchdogs:**
  - `AmosSupervisor._watch_jobs()` enqueues items only into local `amos_brain.sqlite3` (`inbox_items`) and desktop `notify-send`; its loopback HTTP API (`127.0.0.1:7741`) does not publish worker escalations to the platform or reconcile remote approvals back into `jobs.launch()`.
- **`amos-managed-platform` has strong approval/decision primitives, but local workers aren't wired to them:**
  - `src/services/coding_jobs.rs` and `src/routes/coding_jobs.rs` rightly enforce immutable, inert review archives (`PUT` insert-only, `409 Conflict` on mutation; `awaiting_approval` is display-only text).
  - Meanwhile, `src/routes/approvals.rs` (`/approvals/{id}/{challenge,approve,deny}`, `/mission-decisions/{id}/{challenge,answer}` with Ed25519 bound Desktop installation keys + hosted web ceremonies), `src/mcp/mission_decisions.rs` (versioned decisions, authority-expansion checks, `consumed_at`, `poll_after_seconds`), and `src/routes/companion.rs` (WebSocket `/companion/sessions/{id}/events`, `display.present` approval cards, APNs Live Activities) already implement authenticated cross-device human decisions for hosted runs.

#### File-level build tasks (Phase 2)
1. **`amos-managed-platform` (`src/routes/`, `src/services/`, migration):**
   - Keep `/api/v1/coding-jobs` strictly informational.
   - Add a dedicated **Worker Decisions & Receipts** contract (reusing the `approvals.rs` / `mission_decisions.rs` tenant + membership + challenge-ceremony rules):
     - `POST /api/v1/worker-decisions` (from `amosd` outbox: `decision_id`, `job_id`, `tenant_id`, `scope`, `action_id`, `action_spec`, `blocker`, `expires_at`, `version = 1`).
     - `GET /api/v1/worker-decisions` & `POST /api/v1/worker-decisions/{id}/{challenge,decide}` (for Web, `amos-desktop`, and iPhone Companion; conditional transition on `(tenant_id, id, version)` rejecting wrong-company, expired, or duplicate taps; records **`approval_granted`** or **`decision_declined`**).
     - `GET /api/v1/worker-decisions/sync?cursor=...` & `POST /api/v1/worker-decisions/{id}/receipts` (for `amosd` to pull granted/declined decisions and append **`worker_received`**, **`action_applied`**, and **`result_verified`** receipts idempotently keyed by `action_id`).
   - Emit Companion `display.present` cards and APNs Live Activity updates (`Blocked` / `Done`) from `companion.rs` when a worker decision opens or settles.
2. **`amos-agent-cli` (`decision_sync.py` new, `amosd.py`, `jobs.py`, `worker_questions.py`):**
   - Add `outbox_events` and `sync_cursors` tables in `amos_brain.sqlite3`.
   - Extend `amosd.tick()` to sync both `coding_cli` and orchestrator `start_job` blockers/decisions:
     1. Enqueue outbound `worker-decisions` when any non-private job enters `awaiting_approval` / `awaiting_decision`.
     2. Poll `/api/v1/worker-decisions/sync`, verify `(tenant_id, user_id, job_id, action_id)`, persist `<job_dir>/approved-action.json` + post **`worker_received`** *before* invoking `jobs.launch(..., resume=True)`.
     3. Reconcile interrupted deliveries on `amosd` startup: inspect `<job_dir>/approved-action.json`, `env-manifest.json`, and `verification` before deciding whether the action already ran (**`action_applied`**), paused ambiguously, or verified cleanly (**`result_verified`**).
3. **`amos-desktop` (`src-tauri/src/coding.rs`) & Terminal UI (`harness.py`, `terminal_dock.py`):**
   - Render unified decision state (`pending`, `approved — awaiting worker`, `applied`, `verified`, `declined`, `expired`) with visible company scope badges; require explicit job confirmation before `update_job` mutates a live worker’s instructions.

### Track C — Phase 3 implementation spec (`amos-agent-cli` + platform sync: default continuity)

#### Audited gaps in current Phase 3 code
- **Coupled history and working context (`session.py`, `conversation_history.py`):**
  - `sessions/<name>.json` stores raw `history`, `pending` checkpoints, and `waiting_turns` in one per-chat blob; switching named chats fragments continuity, while clearing history loses prior turns unless archived manually.
- **Unscoped FTS5 search (`conversation_index.py` vs. `company_brain.py`):**
  - `conversations.sqlite3` indexes `turns(chat, number, body)` with no `tenant_id`, `membership_id`, `scope`, `project`, `job_id`, `topic_id`, or `private` flags—so access/scope filtering cannot run before FTS5 ranking, and `company_brain.py` maintains a disconnected `memories_fts` index.

#### File-level build tasks (Phase 3)
1. **Scoped append-only event log (`conversation_events.py` new, `session.py`):**
   - Add SQLite `conversation_events` (`event_id`, `scope_kind` [`personal` | `company`], `tenant_id`, `membership_id`, `topic_id`, `project`, `job_id`, `decision_id`, `author`, `device_id`, `parent_event_id`, `server_seq`, `private`, `tombstoned_at`, `created_at`, `payload_json`) plus `context_cursors` (`clear_context_at_event_id` per device/window and active scope).
   - Keep device-local drafts and active scope indicator per window so switching companies on phone never retargets an in-progress terminal prompt.
   - Import existing `sessions/*.json` on opt-in as navigable `topic_id` streams with preserved turn provenance.
2. **Deterministic 4-step `context_builder.py` (new, wired into `harness.py` & `model_router.py`):**
   - Assemble model input per turn from: (1) budget reservation + latest request + active scope + previous exchange after `clear_context_at`, (2) open commitments, pending `worker-decisions`, supersedes/corrections, and live job records explicitly tagged as `worker_report` vs `local_observation` vs `verified_receipt`, (3) scoped rolling summaries carrying `source_event_ids` and `covers_through_event_id` plus cited excerpts, (4) automatic compaction when switching between frontier models and `qwen`.
   - Implement `/clear` (advance `clear_context_at` cursor only), `/forget <scope|topic|range>` (tombstone eligible events, purge derived summaries + FTS rows, emit sync deletion event, report retained audit receipts), and `--private` (never written to shared index or outbox).
3. **Pre-filtered scoped retrieval (`conversation_index.py`, `company_brain.py`):**
   - Rebuild FTS5 index over scoped events and receipts with mandatory pre-filtering on `(scope_kind, tenant_id, membership_id, private = 0, tombstoned_at IS NULL)` *before* BM25/recency/entity ranking; apply pending deletion and membership-revocation events before re-enabling search after offline reconnect.
   - Route status/outcome queries (e.g., `"Did the Nuvola tests pass?"`) through linked `job_id` verification receipts (`verification` / `result_verified`) so speculative chat turns never masquerade as passing test evidence.
