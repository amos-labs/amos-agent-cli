# AMOS Companion (`amos-companion`) — Operator Continuity & Worker Recovery Spec for Lincoln

## 1. What’s Net-New & Why We’re Building It

Historically, terminal sessions (`amos-agent-cli`), desktop jobs (`amos-desktop`), and phone voice/chat (`amos-companion`) lived in separate silos: closing the laptop meant losing visibility into running local coding workers, and phone voice chats started from scratch without terminal context.

This net-new capability turns **AMOS Companion on iPhone** into a live continuity and recovery client of `amos-managed-platform` while keeping code execution, worktrees, and sandboxed checks strictly on the operator’s workstation:

1. **One Continuing Conversation per Scope (Company + Linked Personal):** Start a thread in the terminal, walk away, see the recent conversation on iPhone, continue by voice or text (including interruption and model switching between `included` and `frontier`), and return to the desk with the full exchange intact.
2. **Live Worker Progress & Bounded Recovery Approvals:** See background coding jobs (`worker_reports`) and blocked environment requests (`worker_decisions`) from your phone—even when the terminal window is closed (`amosd` syncs in the background every ~5s). Authorize a specific, cryptographically bound recovery action (starting with an isolated disposable PostgreSQL test cluster for Rails/RSpec verification) and watch the 4-stage execution receipts settle (`approved` → `worker_received` → `action_applied` → `result_verified` / `check_failed`).
3. **Strict Scope Isolation, Clear vs. Forget, and Revocation Safety:** Company data and personal streams never mix, `/clear` resets working model context without deleting history, `/forget` purges specific messages across local/hosted caches, and any `401`/`403` immediately locks cached display/outbox for that company until re-authenticated.

Roll this out in [amos-labs/amos-companion](https://github.com/amos-labs/amos-companion) behind a per-account feature toggle until the Device Acceptance checklist (§8) passes end-to-end.

**Matching backend implementation (already wired):**
- Platform migration: `amos-managed-platform/migrations/20261202000000_operator_continuity.sql`
- Platform routes: `amos-managed-platform/src/routes/continuity.rs`, `src/routes/companion.rs`, `src/services/companion.rs`, `src/services/assistant.rs`
- Local runtime & daemon: `amos-agent-cli/{continuity_sync.py, conversation_events.py, conversation_focus.py, turn_input.py, worker_env.py, worker_recovery.py, amosd.py}`
- Desktop inbox parity: `amos-desktop/src/WorkerInbox.tsx`, `src-tauri/src/coding.rs`

---

## 2. Authentication, OAuth Scope & Pinned Headers

1. **OAuth Scope:** Request `continuity:sync` in the user's OAuth grant (in addition to existing Companion sign-in and `Conversation` entitlement for hosted voice/chat). Note: service/API keys are rejected; human sign-in intersecting current company role grants is enforced on every request.
2. **Device Installation ID:** Generate one persistent random UUIDv4 (`device_id`) per app installation and store it in Keychain / protected app storage.
3. **Bootstrap Identity (`GET /api/v1/continuity/identity`):**
   - **Request:** `Authorization: Bearer <token>`
   - **Response (`200 OK`):**
     ```json
     {
       "tenant_id": "550e8400-e29b-41d4-a716-446655440000",
       "user_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
       "company_conversation_id": "2c6f1d9c-...",
       "personal_conversation_id": "9a81b304-..."
     }
     ```
   - `company_conversation_id` and `personal_conversation_id` are deterministic server-verified UUIDs (`SHA-256("amos-continuity-v1/{company|personal}/{tenant_id}/{user_id}")[0..16]`). Arbitrary conversation UUIDs return `403 Forbidden`.
4. **Mandatory Pinned Headers on Every Continuity & Linked Companion Call:**
   ```http
   Authorization: Bearer <oauth_access_token>
   X-AMOS-Tenant: <tenant_id>
   X-AMOS-User: <user_id>
   ```
   Every continuity endpoint (`pinned()`) verifies that `X-AMOS-Tenant` and `X-AMOS-User` match the token’s active membership. Keep the hosting origin, `(tenant_id, user_id)`, selected `conversation_id` (`company` vs `personal`), and unsent drafts pinned per window/view. **Always display the active company name (or "Personal") visibly above the composer before accepting voice or text input.**

---

## 3. Exact Wire Contracts

All `/api/v1/continuity/*` and `/api/v1/worker-decisions*` responses return `Cache-Control: private, no-store` and enforce a `64 KiB` request body limit.

### 3.1 Pull Conversation Event Feed
`GET /api/v1/continuity/events?conversation_id=<UUID>&after=<SEQ>`
- Query params:
  - `conversation_id` (required UUID): either `company_conversation_id` or `personal_conversation_id`.
  - `after` (optional `Int64`, default `0`): last applied monotonic server `seq` for this scope.
- Response (`200 OK`):
  ```json
  {
    "more": false,
    "events": [
      {
        "seq": 41,
        "event": {
          "event_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
          "conversation_id": "2c6f1d9c-...",
          "device_id": "11223344-...",
          "topic_id": "nuvola",
          "project": "nuvola_academy",
          "supersedes": null,
          "kind": "user",
          "turn_id": "8f2a...",
          "created_at": 1764700123,
          "text": "Run the TCOLE amendment specs",
          "target": null
        }
      },
      {
        "seq": 42,
        "event": {
          "event_id": "a1b2c3d4-...",
          "conversation_id": "2c6f1d9c-...",
          "device_id": "11223344-...",
          "topic_id": "",
          "kind": "forget",
          "created_at": 1764700200,
          "text": "",
          "target": "09876543-..."
        }
      }
    ]
  }
  ```
- Note on already-forgotten historical rows: if an older `user` or `assistant` event was forgotten before this device synced, its row in `events` arrives with `"kind": "forgotten"` and no `"text"` key.
- **`supersedes` semantics (Corrections & Resumed Turns):** `amos-agent-cli` populates `"supersedes": "<prior_event_uuid>"` in two cases that iOS should distinguish cleanly:
  1. **Resumed or revised assistant reply (`kind == "assistant"`, `supersedes == <prior_assistant_event_id>` on the same `turn_id`):** When an interrupted/parked foreground task on the workstation is later resumed or revised (`conversation_focus.py`), the updated reply is journaled as a new `assistant` event whose `supersedes` points to the earlier `assistant` event for that `turn_id`. In the transcript UI, replace/collapse the superseded `assistant` bubble in place so only the latest non-forgotten reply for that chain renders by default.
  2. **Explicit user decision amendment (`kind == "user"`, `supersedes == <earlier_event_id>`):** When the operator explicitly amends an earlier decision (`acknowledge_correction` verifies verbatim replacement text against a recalled `event_id`), the new `user` message sets `supersedes` to that earlier `event_id`. Keep both chronological turns visible in the chat scrollback (with a subtle *"Amends earlier message"* jump pill), omit superseded events from active context summaries, and follow `supersedes` links in local FTS search so searching old wording surfaces the newer amendment (ignoring any `supersedes` edge from an event whose `kind` later became `"forgotten"`).

### 3.2 Append Offline / Local Event or Forget Tombstone
`POST /api/v1/continuity/events`
- Strict schema (`#[serde(deny_unknown_fields)]` — do **not** send extra keys):
  ```json
  {
    "event_id": "UUIDv4",
    "conversation_id": "UUID",
    "device_id": "UUID",
    "topic_id": "string (<=128 chars)",
    "project": "optional string (<=512 chars) or null",
    "supersedes": "optional UUID or null",
    "kind": "user | assistant | forget",
    "turn_id": "optional string (<=128 chars) or null",
    "created_at": 1764700123,
    "text": "non-empty <=48000 bytes for user/assistant; MUST be \"\" for forget",
    "target": "null for user/assistant; MUST be target event UUID for forget"
  }
  ```
- Validation & Idempotency:
  - `created_at` must be `>= 0` and `<= now + 86400`.
  - Retrying the **exact same JSON** with the same `event_id` returns `200 OK` with the original `{"seq": 41, "event_id": "..."}`. Mutating any field on an existing `event_id` returns `409 Conflict`.
  - **Important:** Do **not** double-post live phone turns here! Live voice/typed turns sent over a linked Companion session (§3.3) are automatically journaled into `operator_events` by the server. Use `POST /api/v1/continuity/events` on iOS for `kind: "forget"` tombstones (and only for completed local-only exchanges if iOS ever runs an offline local turn).

### 3.3 Start a Continuity-Linked Live Voice / Chat Session
`POST /api/v1/companion/sessions`
- Include the pinned headers (`Authorization`, `X-AMOS-Tenant`, `X-AMOS-User`) and extend the existing create body:
  ```json
  {
    "mode": "conversation",
    "model": "included",
    "continuity_id": "2c6f1d9c-...",
    "device_id": "11223344-...",
    "clear_after": 0
  }
  ```
  - `model`: `"included"` (default) or `"frontier"`. Switching models starts a new linked session on the same `continuity_id` + `clear_after`.
  - `clear_after`: local clear-context sequence cursor (`0` by default; set to latest seen `seq` when the user taps **Clear Context** on this window).
- Response (`201 Created`):
  ```json
  {
    "session_id": "UUID",
    "mode": "conversation",
    "model": "included",
    "websocket_path": "/api/v1/companion/sessions/<session_id>/events",
    "operator_context_path": "/api/v1/companion/operator-context",
    "speech_path": "/api/v1/companion/sessions/<session_id>/responses/{response_id}/speech",
    "voice": true
  }
  ```
- **Critical Header Requirement on Companion Sub-Routes:** Because the session has `continuity_id` set, `authorize_session` requires `Authorization`, `X-AMOS-Tenant`, and `X-AMOS-User` on:
  - WebSocket upgrade `GET /api/v1/companion/sessions/{id}/events` (also re-verified every ~5s and on every inbound WS text frame—if membership is revoked, the socket closes immediately)
  - `GET .../responses/{response_id}/speech`
  - `GET .../files/{file_id}` and `POST .../files`
- When a spoken or typed reply finishes on the WebSocket, trigger an incremental `GET /api/v1/continuity/events?conversation_id=...&after=...` catch-up so local SQLite acquires the server-assigned `event_id` and `seq` for those turns.

### 3.4 Read Worker Progress Reports
`GET /api/v1/continuity/jobs?conversation_id=<UUID>`
- Response (`200 OK`):
  ```json
  {
    "jobs": [
      {
        "device_id": "UUID",
        "conversation_id": "UUID",
        "job_id": "30da90608f21",
        "revision": 3,
        "status": "awaiting_decision",
        "stage": "verification",
        "summary": "The Rails checks need an isolated test database.",
        "patch_sha256": "ff82a1... (64-char hex or null)",
        "checks": [
          {
            "command": "bundle exec rspec spec/requests/tcole_spec.rb",
            "exit_code": null,
            "status": "environment_blocked",
            "base": "855acf02...",
            "patch_sha256": "ff82a1...",
            "examples": null
          }
        ]
      }
    ]
  }
  ```
- **UI distinction:** Label these as worker-reported status. Keep them visually distinct from an independent Reviewer verdict or a GitHub PR/CI delivery receipt.

### 3.5 Read Worker Decisions & Authorize via System Browser
1. **List all decisions for current `(tenant_id, user_id)`:**
   `GET /api/v1/worker-decisions`
   ```json
   {
     "decisions": [
       {
         "status": "pending",
         "spec": {
           "conversation_id": "2c6f1d9c-...",
           "base": "855acf02d55c5c6dd7bc4dab26fb7d35ffd656dd",
           "patch_sha256": "ff82a1...",
           "checks": ["bundle exec rspec spec/requests/tcole_spec.rb"],
           "action_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
           "job_id": "30da90608f21",
           "device_id": "11223344-...",
           "binding": "ae91... (64-char sha256 of [job_id, base, patch_sha256, checks])",
           "action": "isolated_postgres",
           "expires_at": 1764786523,
           "version": 1
         }
       }
     ]
   }
   ```
   *(Filter client-side by `spec.conversation_id == activeConversationId` when showing a specific stream, or show a badge across linked streams.)*
2. **Fetch a single decision card:**
   `GET /api/v1/worker-decisions/{action_id}` → returns `{"spec": { ... }, "status": "..."}` (`404` if unknown).
   - **Note on patch data:** `spec` intentionally carries `base` (commit SHA) and `patch_sha256` (digest of saved `changes.patch`) plus exact `checks`—it does **not** carry raw diff source text unless the job was separately uploaded to `/api/v1/coding-jobs/{job_id}` via `--share-patch`. Render the company, `job_id`, short `base` SHA, `patch_sha256` fingerprint, expiration countdown, and exact `checks` commands.
3. **Approve or decline by voice on the signed-in phone** (Lincoln owns the app implementation).
   - Fetch the pending card in the active company and conversation. Read back its company, job, precise action and checks. Wait for a deliberate answer to that readback. Interruption, an ambiguous answer, changing companies, or a different decision on screen cancels that prompt. Offer the browser action below as a fallback.
   - On an affirmative or negative answer, POST to `/api/v1/worker-decisions/{action_id}/challenge` with the pinned headers, the OAuth access token bound to the installation key, and `{"choice":"approved","binding":"<spec.binding>"}` (or `declined`). The response contains `message`, `challenge`, and integer Unix `until`. Lifetime is at most 120 seconds and ends sooner if the decision expires.
   - Validate the returned UTF-8 message against the reviewed card and signed-in account. Its eight newline-separated lines have no trailing newline: `AMOS-WORKER-DECISION-V1`, `tenant_id=…`, `user_id=…`, `installation_id=…` (server membership installation UUID), `action_id=…`, `binding=…`, `choice=…`, `until=…`. Sign the exact bytes with the enrolled Ed25519 key. Use base64url without padding for the signature.
   - POST `{choice,binding,until,challenge,signature}` to `/api/v1/worker-decisions/{action_id}/choice` using the same pinned grant. On success read back the returned status. On timeout or conflict re-fetch the card before speaking. A via-voice approval grants the displayed isolated database check. Report its result when the workstation posts its receipt.
   - Enable hands-free decisions once in Companion settings. Generate a worker-only Ed25519 key under `kSecAttrAccessibleWhenUnlockedThisDeviceOnly`. Use the existing `.userPresence` installation key at setup to sign a worker-key certificate. `GET /api/v1/continuity/identity` returns the OAuth membership’s `approval_installation_id`. The certificate message has seven newline-separated UTF-8 lines with no trailing newline: `AMOS-ISOLATED-POSTGRES-VOICE-KEY-V1`, `tenant_id=…`, `user_id=…`, `installation_id=…`, `public_key=…`, `issued_at=…`, `expires_at=…`. Use lowercase canonical UUIDs, base64url without padding for key/signature, and integer Unix seconds with a maximum 30-day lifetime. Scope local keys by platform and membership. On a deliberate spoken choice sign the decision message with this worker key, and include `voice_key: {public_key, issued_at, expires_at, signature}` alongside the choice. Here the nested signature is the installation’s signature on the certificate. Disable hands-free by deleting the worker key and certificate. The existing general approval key keeps its Keychain protection. OAuth access tokens alone cannot submit a choice.
   - When `status == "pending"` and the user taps **Review & Decide**, open the system browser / Safari session on the trusted AMOS web origin:
     `https://app.amoslabs.com/worker-decisions/{action_id}` (or `<configured_web_origin>/worker-decisions/{action_id}` in staging).
   - That page authenticates the operator's `amos_session` web cookie (redirecting to `/login?next=/worker-decisions/{action_id}` if needed) and renders a 120-second HMAC-signed form (**Approve** / **Decline**) bound to `(tenant_id, user_id, action_id, binding, choice, until)`.
   - When the user returns to AMOS Companion (`scenePhase == .active`), immediately re-fetch `GET /api/v1/worker-decisions/{action_id}` and `GET /api/v1/continuity/jobs?conversation_id=...`.
   - Note: worker receipt endpoints (`POST /api/v1/worker-decisions/{id}/receipts`), `POST /api/v1/worker-decisions`, and `POST /api/v1/continuity/jobs` require `X-AMOS-Worker-Key` owned exclusively by the workstation daemon—iOS never calls them.

---

## 4. Decision Lifecycle & Phone Display Mapping

Once the signed phone or browser choice commits, `amosd` on the workstation polls every ~5s, writes `approved-action.json`, posts `worker_received`, launches `--replay-checks` in an ephemeral Bubblewrap PostgreSQL sandbox without invoking any model edits, and posts terminal verification receipts:

| Server `status` | iPhone Badge / Copy | Terminal / Final? |
| --- | --- | --- |
| `pending` | **Needs your decision** (show *Review & Decide* button) | No |
| `approved` | **Approved — waiting for workstation** (workstation offline or next 5s poll pending) | No |
| `worker_received` | **Workstation received approval — starting check** | No |
| `action_applied` | **Isolated test database ran — verifying checks** | No |
| `result_verified` | **Approved checks passed** (server verified `exit_code == 0`, `examples > 0`, matching `patch_sha256`) | Yes |
| `check_failed` | **Verification failed** (checks ran against isolated DB and exited non-zero) | Yes |
| `environment_blocked` | **Environment still blocked** (workstation received approval, but local DB/runtime setup failed before checks exited) | Yes |
| `declined` | **Declined** | Yes |
| `expired` | **Expired** (`expires_at <= now()` before worker applied approval) | Yes |

---

## 5. Realtime Wakeups, Push & Lock-Screen Privacy

1. **ActivityKit / Live Activities (Push-to-Start / Update):**
   - Reuse Companion’s existing ActivityKit registration (`register_activity_token`).
   - When a decision opens (`pending`) or finishes (`result_verified` / `check_failed`), the platform sends an APNs Live Activity payload containing **only** the single word `"Blocked"` or `"Done"` and a timestamp.
   - **Privacy invariant:** Never place repo names, shell commands, patch digests, or company conversation text into Lock Screen / Live Activity / local notification payloads. Fetch authoritative details inside the app after unlock/activation.
2. **WebSocket Refresh Hints & Polling:**
   - A capturing meeting socket and a connected conversation socket both receive `worker.decision_changed` for the signed-in company and operator. The event carries `payload.action_id` and `payload.status`. Conversation hints use the ordinary live envelope with the conversation session ID and no replay sequence. A retried transition produces one hint.
   - Treat hints as requests to fetch. On foreground entry (including return from the browser), on a hint, and every five seconds while active, refresh the whole decision inbox. The listing includes the authoritative status and specification for the visible card and discovers newly blocked workers. Pause polling in the background. Polling also covers missed hints, including when the socket is connected to another platform instance.
   - Lincoln can test the opt-in client in [Companion PR 5](https://github.com/amos-labs/amos-companion/pull/5) with the backend in [platform PR 1349](https://github.com/amos-labs/amos-managed-platform/pull/1349). Enable **Coding → Worker decisions for this company**, keep a conversation open, block a fresh worker, approve the disposable database in the browser, and return to see the worker progress in the inbox. Repeat with a declined decision and check a second company cannot see either record. Verify lock-screen delivery on a physical iPhone.

---

## 6. Local SQLite Storage, Sync Ordering & Security Rules on iOS

Partition local SQLite storage strictly by `(origin, tenant_id, user_id, conversation_id)` (or scope every table primary key and query by `conversation_id`):

1. **Atomic Page Application:**
   - Pull `GET /api/v1/continuity/events?conversation_id=<UUID>&after=<cursor>` starting at `0`.
   - Apply each 100-event page **and** advance `cursor = last_event.seq` inside a **single SQLite transaction**. Loop while `more == true`. Deduplicate by `event_id`.
2. **Deletions Before Display or Search (Reconnect Rule):**
   - When coming back online, drain all `more == true` pages from `GET /api/v1/continuity/events` **before** displaying FTS search results, hydrating UI transcripts, or flushing pending outbox writes.
   - When applying an event with `kind == "forget"` (with `target = <UUID>`) or `kind == "forgotten"`:
     - Immediately delete `<target>` from local FTS5 search indexes, summary caches, and transcript text, replacing the stored row with a textless `kind: "forgotten"` tombstone (so out-of-order replays can never resurrect the deleted message).
3. **Clear Context vs. Forget vs. Private:**
   - **Clear Context (`clear_after`):** Advances a local per-window sequence marker (`clear_seq = current_cursor`) and starts a fresh `POST /api/v1/companion/sessions` with `clear_after: clear_seq`. Older messages stay searchable in history and active worker decisions stay visible, but the hosted model only receives background excerpts after `clear_after`.
   - **Forget Message:** Queues a `POST /api/v1/continuity/events` item in the local outbox with a new `event_id`, `kind: "forget"`, `target: <source_event_id>`, `text: ""`, and immediately purges `<source_event_id>` locally. (On the server, this also deletes the derived `assistant_messages` / `assistant_events` row if that message originated in a hosted voice/chat session.)
   - **Private Mode:** Ephemeral in-memory/local-only conversation; never passes `continuity_id` and never reads/writes `/api/v1/continuity/*`.
4. **Revocation & Auth Errors (`401` / `403`):**
   - On `401` or `403` from any continuity or linked session call, mark that `(tenant_id, user_id)` scope `unavailable` immediately: stop displaying cached company messages/decisions, pause outbox retries for that scope, and prompt to re-authenticate. Never re-route one company’s queued outbox items to another company’s credentials.

---

## 7. Concrete iOS UI / UX Checklist for `amos-companion`

1. **Top Scope Bar (Always Visible):**
   - Shows pinned **Company Name** (or **Personal — Linked to `<Company>`**) + model pill (`Included` / `Frontier`) + **Clear Context** action. Switching between `company_conversation_id` and `personal_conversation_id` swaps the pinned stream cleanly without cross-contaminating drafts.
2. **Unified Continuity Transcript:**
   - Renders synced `user` and `assistant` turns (whether authored in CLI or on iPhone) in `seq` order, with distinct badges/styling for unsynced offline items vs. live streaming voice/text replies.
   - Collapses superseded `assistant` turns (`kind == "assistant"` with `supersedes`) onto the latest non-forgotten revision, and renders an *"Amends earlier message"* indicator on `user` events with `supersedes` (see §3.1).
   - Long-press context menu on any synced message → **Forget Message** (confirms and writes `kind: "forget"`). If a forgetting action targets an amendment event that had `supersedes`, un-hide/un-supersede the original event in local search/summary views.
   - Side-question parity: just as talking to the workstation orchestrator mid-run (`conversation_focus.py`) answers status/history questions without clobbering parked foreground checkpoints or steering background workers, asking about job progress on iPhone reads `worker_reports` / `worker_decisions` without mutating running workstation jobs.
3. **Worker Activity Banner & Sheet:**
   - Compact banner at the top of the conversation when `worker_decisions` has a `pending` / `approved` / `worker_received` item or `worker_reports` has an active job for this `conversation_id`.
   - Tapping opens the **Worker Recovery Card** showing:
     - Status pill mapped from §4
     - Company, `job_id`, `stage`, and worker `summary`
     - `base` commit (first 12 hex), `patch_sha256` (first 12 hex + copy full digest), `expires_at` relative timer, and monospaced `checks` list
     - Offer spoken review for a pending card. **Review on AMOS Web** opens the selected platform origin in Safari and refreshes on return.

---

## 8. End-to-End Setup & Device Acceptance Matrix

### Workstation & Platform Setup
1. Apply the operator continuity and worker guidance migrations through the staging platform release.
2. Ensure the test company has the hosted Assistant entitlement enabled (`AMOS__ASSISTANT__ENABLED=true` / tenant allowlist).
3. In `amos-agent-cli`, run `/continuity connect` to link the company (and `/continuity personal` / `/continuity company <TENANT_UUID>` to switch streams). Restart `amosd` (`systemctl --user restart amosd.service`) so CLI and `amosd` share the single `~/.local/state/amos-agent-cli` directory.
4. Ensure PostgreSQL server binaries (`initdb`, `pg_ctl`, `postgres`) exist at `/usr/bin` or `~/.local/share/amos-agent-cli/runtimes/postgresql/bin`, and leave `AMOS_ALLOW_TEST_POSTGRES` **unset** so Rails/Postgres checks trigger `awaiting_decision` (`isolated_postgres`). (For standalone `agent coding start` jobs, pass `--sync-decisions`.)

### Workstation revision contract

Send the user's instruction as an ordinary linked conversation turn. The hosted model chooses whether the person is asking for status or requesting a change. A change uses `steer_workstation_job` with the job and device IDs from the report. The platform attaches the user's actual words. A queued receipt means AMOS has saved the request for the workstation. Received means the existing worker has accepted it into its input queue. A closed receipt means the worker finished accepting guidance first. Confirm changes to the draft from the resulting artifact. On a lost phone connection, resume the session from the last received sequence and fetch history before offering a fresh send. The existing voice upload has no idempotent resend contract.

### Repeat the local transport proof

With the CLI and platform checked out, point the platform integration suite at its usual disposable PostgreSQL and Valkey databases. Run this from `amos-managed-platform`:

```sh
AMOS_HANDOFF_CLI="$(cd ../amos-agent-cli && pwd)" cargo test --test integration_tests continuity::continuity_workstation_handoff -- --exact --ignored --test-threads=1
```

The test creates a temporary Git repository, launches the ordinary CLI and its detached editing worker, syncs through the daemon's scoped sync routine, sends conversation turns over an authenticated WebSocket, disconnects during a reply and resumes from the server cursor. It checks the Tuesday draft, the risks edit, and that the desk receives one copy of the revision and acknowledgment. Both model responses are scripted. Microphone capture, speech recognition, spoken reply latency and the unlocked iPhone signing experience are covered by the device run below.

### Primary release test — leave the desk and continue the work by voice

**Lincoln owns the physical-iPhone run.** Use a staging company and a disposable work item. Run this first from the AMOS terminal Rick uses on his desktop. The Omarchy cockpit, terminal, and Mac Desktop handoff can be exercised while the iPhone build is in development. Add the physical phone to the same company stream and record its result separately. Keep the workstation awake and `amosd` running. The offline-workstation case below covers a different condition.

1. **At the desk**, start a real background job on a test project. Give AMOS a detail unique to this run, then correct it in a second turn. For example, ask for a handoff draft for Friday, change it to Tuesday, and tell AMOS to keep it as a draft. Record the job ID privately for comparison. Leave the job running and walk away.
2. **In a parked car**, take the physical iPhone off Wi-Fi and open Companion on cellular, signed in to the same company. From its ordinary conversation screen, say **“Where were we, and what’s still running?”** Give it no recap, project name, job ID, or hint about Tuesday. AMOS should identify the work, recall the corrected deadline and draft constraint, and report the actual worker state. If status is stale, it should say when it last heard from the workstation.
3. **Continue the same work.** Say **“Add a short risks section to that draft.”** Let AMOS acknowledge the instruction. Check that it reaches the intended work item once and that the draft reflects it. Exercise a pending isolated database check in this run. Let AMOS read the scope and checks, approve by voice, then verify the phone reports the workstation receipt. Record any Keychain prompt or tap needed. The original assignment and the spoken change should both survive.
4. **Back at the desk**, reopen the original conversation and ask **“What did I change from the phone?”** Verify the voice instruction and reply appear once, the same job is traceable, and the draft has the risks section and Tuesday deadline. Compare the result with the worker’s actual output.

Astra owns the CLI, daemon, platform, Desktop, Omarchy and website. The broader rollout waits for Lincoln’s cellular run. Record the app build, desktop entry point, platform SHA, shared conversation ID, job ID, and elapsed time from asking on cellular to hearing the first useful answer. Capture the actual spoken reply and final draft using synthetic data. Repeat the phone step after a brief network loss and verify reconnection preserves the exchange without duplicating work. Mark this test pending until someone runs it on the device. A simulator pass, a visible transcript, or a working approval card alone covers only part of this scenario.

### Acceptance Cases (Record App Build, Platform SHA, `conversation_id`, and `action_id`)
1. **Offline Workstation Approval & Deferred Replay:** Start a Rails/Postgres job from the scoped terminal until it hits `awaiting_decision`. Close the terminal **and** stop `amosd` (simulating sleeping laptop). Open iPhone → verify card shows `Needs your decision`. Approve in Safari → return to app → verify card stays `Approved — waiting for workstation` (never falsely claims completion). Start `amosd` → within ~5–10s observe `worker_received` → `action_applied` → `result_verified` (or `check_failed`) with identical check exit codes on both phone and terminal (`/jobs ID`).
2. **Adversarial & Boundary Cases:** Verify Decline, double-submitting the browser form (`409 Conflict` on replay), expired consent (`expires_at`), modified patch/binding rejection, and strict isolation when signed into a second company (`403 Forbidden` on mismatched `X-AMOS-Tenant`).
3. **Desk-to-Phone Voice Continuity, Amendments & Forget:** Run 2 turns in terminal + 1 explicit decision correction (`supersedes`) → open phone → verify amended decision appears in linked voice context and search while superseded partial replies collapse cleanly → continue by voice → interrupt mid-reply → switch `included` → `frontier` → tap **Clear Context** and verify history stays readable while model context resets → take phone offline, `/forget <EVENT_ID>` on terminal, bring phone back online, and verify the forgotten message disappears before search or UI renders it.

