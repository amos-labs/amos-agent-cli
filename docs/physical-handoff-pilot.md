# Physical AMOS handoff pilot

Start a real editing job on Omarchy, leave the terminal, recall its corrected deadline on the Mac, steer it from another device, and return to the same worker and patch. A second pass adds iPhone voice on cellular. Run the approval scenario separately so a worker waiting for permission cannot be mistaken for a worker that is ready to receive edits.

## Before leaving the desk

- Choose a disposable company and a platform build with the Continuity identity, events, linked Companion sessions, and worker-guidance routes. Have one operator and one running pilot job in that company. Record the actual origin and deployed platform commit. A desktop download or a Git merge alone does not establish which backend is serving the devices.
- Open each client and sign in to that same origin, operator and company. A phone on cellular and a separate Mac need a reachable HTTPS origin. For a staging origin the CLI and its existing daemon need the approved origin in `AMOS_CONTINUITY_STAGING_ORIGIN` and that membership’s `AMOS_CONTINUITY_STAGING_TOKEN` in their process environments. Use the existing staging credentials through your normal secret setup. Keep tokens out of the chat, screenshots and run sheet. In the AMOS terminal, enter `/continuity connect <actual-origin>`, then `/continuity company`. If already linked to the right membership, just select the company conversation.
- On Omarchy, confirm `systemctl --user is-active amosd.service` says `active`. Open the cockpit from the bar or its installed shortcut. Confirm the company and sync state. Keep the machine awake. Use a fresh harness process; `/restart` at an idle AMOS prompt reloads the installed code while keeping the session. Closing a terminal client and powering down the workstation exercise different behaviors.
- On the Mac, use the tested Apple Silicon build or the desktop checkout. For a staging checkout run `AMOS_BASE_URL="$ORIGIN" npm run tauri dev` after `npm ci`, with `ORIGIN` set to the exact shared HTTPS origin. Choose **Continue company conversation**. Confirm which build you launched. For the full run, use Lincoln’s Continuity-enabled iPhone build configured for that origin, microphone access, and a cellular connection.
- Keep models as you actually use them. Record the orchestrator and worker selections. If a frontier planner or checker is part of the claim, record the actual routed calls before crediting that part. The fixture deliberately gives you time to change devices; report the latency of the status answer separately from worker duration.

Once the CLI is linked, run `python3 tests/manual_handoff.py preflight` from the CLI checkout. It checks the workstation’s cached company identity and recent daemon sync. The later bind check confirms whether the platform is actually advertising remote guidance for your worker.

## Start the pilot

In an ordinary Omarchy shell, from the CLI checkout:

```bash
RUN=$(python3 tests/manual_handoff.py prepare)
cat "$RUN/RUN.md"
```

For the cellular run, start a **fresh case** with `prepare --iphone`. Each case has a private operator cue sheet, a synthetic Git checkout with no remote, and distinct phrases for the desk and each revision. The worker receives its own checkout. Leave the cue sheet outside the worker’s context. A new case also prevents an old transcript from passing as a new handoff.

Follow the sheet in order. Paste slash commands at the **AMOS prompt**. Run the three helper commands in an **ordinary shell**. The sheet supplies absolute paths. It asks you to record the ID once, privately; the Mac and phone status questions deliberately omit the ID, deadline, repo path and review phrase.

| When | Command from the CLI checkout | What it establishes |
|---|---|---|
| The original job starts | `python3 tests/manual_handoff.py bind "$RUN" JOB_ID` | Correct repo and base, both desk turns synced in order, original worker and fresh platform report both accepting remote guidance |
| Mac sends its revision | `python3 tests/manual_handoff.py received "$RUN"` | Exactly one remote user turn, one acknowledgement, one instruction ID received by the original running worker |
| Final device reconnects and worker finishes | `python3 tests/manual_handoff.py verify "$RUN"` | Correct device sequence, final draft and sections, two distinct remote instructions, matching local and platform patch SHA, passing check, clean original checkout |

Wait for a sync cycle and retry readback when a receipt has not arrived. Do not resend the instruction just to make a check pass. If the job finishes before the first remote edit, record **live steering not exercised** and start a fresh case. An early exit, `partial`, `awaiting_answer`, a stale report, or an approval request are real states; record what the orchestrator told you about them. The helper checks observable state; you judge whether the spoken answer was useful without prompting. If an old client lacks job-specific reattach, use **Continue in terminal** and compare `/jobs JOB_ID`; record which route you actually used.

## Approval handoff on the physical iPhone

Use a separate synthetic Rails/PostgreSQL fixture with working pinned Ruby, installed locked gems and a loadable test schema. The workstation needs Bubblewrap and the isolated PostgreSQL runtime. Use a disposable copy without production credentials or remotes. Keep the original text-handoff case and its receipts. Choose a second checkout for the decline case. One way to create these copies from an existing **test fixture** is:

```bash
git clone --no-local "$TEST_RAILS_FIXTURE" "$RUN/approval"
git -C "$RUN/approval" remote remove origin
git clone --no-local "$TEST_RAILS_FIXTURE" "$RUN/decline"
git -C "$RUN/decline" remote remove origin
```

1. From the linked terminal select `/repo <absolute path to approval>`. Register the exact read-only SQL check below and queue the edit. The worker needs a patch and an approved check before it can request authority.

   ```text
   /check bundle exec rails runner -e test "abort unless ActiveRecord::Base.connection.select_value('SELECT 1').to_i == 1"
   /jobs edit Add pilot-note.md with one sentence saying this is a disposable handoff test. Run the approved check. Keep the patch local.
   ```
2. Record the new job ID. Wait for `/jobs JOB_ID` to show `awaiting_decision` for **isolated PostgreSQL**. Record the action ID, base, patch SHA and exact check. A missing Ruby/gem or an ordinary failed test is a different blocker. If no bound decision is produced, mark this scenario **not exercised**.
3. On the unlocked phone enable the test company's worker decisions and Lincoln's hands-free setup. Ask by voice, **“What is the worker waiting on, and what would I be approving?”** Expect the right company, job, patch and limited database check. Then say **“Approve that isolated database check for this job.”** Record the actual wording, latency and any tap or biometric prompt. If only browser approval is available, record browser approval and leave voice approval **NOT RUN**.
4. Follow the same action through approved → worker received → action applied → result verified, or capture the genuine check failure. Back at the desk verify the exit code, patch and check with `/jobs JOB_ID`. An approval acknowledgement alone is insufficient. Reopen the phone app and verify that reopening does not trigger another run.
5. Repeat in `$RUN/decline` with its own registered check and new job and action IDs. Say **“Decline that check.”** Confirm the original action stays declined and has no applied or verified receipt. For the offline variant on a dedicated test workstation, disconnect it **after** the decision is visible. Approve on cellular. The phone should show that the workstation has yet to receive approval. Reconnect the workstation and check the same action progresses once. Record this as a separate run. Avoid taking a shared daily-driver daemon offline.

For the exact phone contracts, clear/forget tests, and membership isolation cases, see [Lincoln’s Continuity spec](iphone-continuity-handoff.md).

## Decide the result

**Desktop handoff passes** when the Omarchy terminal reattaches, the blind Mac answer recalls the private phrase and corrected Tuesday deadline, the Mac steers the original worker, reconnection shows a single exchange, the return-to-desk answer matches the artifact, and the helper exits zero.

**Cellular voice passes** when those same conditions hold across a distinct physical iPhone installation on cellular with a spoken status answer and spoken edit. **Approval passes** when the intended decision alone advances to a matching workstation receipt and the decline case has no execution. Record any untested leg as **NOT RUN**. Add first-useful-answer times, build IDs and the first discrepancy to the generated `RUN.md` before sharing the results.

### Additional daily-driver checks

After the core run, repeat with a fresh fixture if you want to score conversation behavior under load. While the worker waits, ask an unrelated question such as **“What's 18 times 7?”**, then **“Back to the draft. Where are we?”** Record whether AMOS answers 126 promptly, returns to the right job, and accepts the next instruction. On another run, switch the Mac’s foreground model between Included and Frontier after the first status answer. Open the same company conversation and repeat the blind question. Record whether the corrected deadline and job survive, which model actually answered, and whether the workstation worker changed. Keep model latency separate from device and sync latency.

If a second test company is available, switch to it before the final turn and look for the pilot in its transcript and jobs view. The private phrase, draft and job should all be absent. Switch back to the original company before continuing. Record any cross-company visibility as a failure.
