# AMOS Home Agent

Run the home agent on macOS or Omarchy with Qwen on the AMOS server. For a new Mac, start with the [Mac setup and network drive guide](docs/mac-setup.md).

## Coding jobs from the CLI and Mac

Install the worker once from this checkout on each computer where you want to edit repositories. The Mac app uses the same launcher and local jobs as the CLI.

On macOS, install the command-line dependencies with `brew install uv ripgrep` first. Git must also be installed. Use a normal Homebrew ripgrep installation so Finder-launched coding jobs can find `rg` without another application's shell environment.

```sh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
mkdir -p ~/.local/bin
ln -s "$PWD/agent" ~/.local/bin/amos-coding-agent
```

For coding commands on macOS, the launcher keeps your existing `PATH` order and appends installed `/opt/homebrew/bin`, `/usr/local/bin`, and this worker checkout's `.venv/bin`. It does not read shell startup files. A missing `rg` stops submission with setup instructions before a job is created. Launching a coding command never installs or downloads dependencies.

To start a job, open **Coding** in AMOS on the Mac, choose a committed Git checkout, pick a provider, and describe the change. From the CLI, for example:

```sh
~/.local/bin/amos-coding-agent coding start \
  --repo "$PWD" --provider amos-local \
  --task "Fix the failing zero-input test" \
  --check "python3 -m unittest discover" --share-patch
```

Use `amos-local` for Home Qwen or `amos-qwen` for AMOS Intelligence. Home Qwen needs a connection to your home model server and its inference key. AMOS Intelligence needs internet and a separate inference sign-in (`./agent --login-mcp amos`). By default every stage uses the chosen coding provider. To assign planning and review explicitly, add e.g. `--planner-model openai gpt-6.2-astra --reviewer-model openai gpt-6.2-astra` to `coding start`. The planner receives the task and can read the checkout. The reviewer receives the patch and check evidence. Configure credentials for each selected provider. The worker runs on the computer with the checkout, including when the model runs in AWS. Keep the worker awake and the chosen model reachable until the job finishes.

The command returns the job ID, checkout path, checkout access mode, and pinned base commit. Use `amos-coding-agent coding show JOB_ID` to read progress, check results, and the local diff. Changes are prepared in a separate worktree from the committed HEAD. Approve a check you can run in a read-only checkout. Each repeated `--check` takes one command with arguments. No shell expansion takes place. With no approved checks, a saved edit is reported as partially verified. Jobs and full patches live under `${XDG_STATE_HOME:-~/.local/state}/coding-harness/jobs/JOB_ID/`.

Editing workers have Bash in their detached worktree on Linux and macOS with the
platform sandbox installed. They can modify files, inspect Git status, log and
diff, and run locally installed test commands. Each shell starts in the worktree
with temporary scratch space and isolated network access. Use `--no-bash` to
disable it. Configured checks can run during implementation and run independently
on the finished patch. The orchestrator receives the patch, its base commit, and
verification results. For a requested release it handles the branch, PR and
deployment using the authorized publication environment.

When a coding job needs a Ruby tool or library, its agent can call
`install_gem(name, version)`. For example, it can install `bundler` at the
version in `Gemfile.lock`, then install `rspec` and run a spec. RubyGems
fetches packages and their dependencies from the public registry. The install
runs offline and the job keeps the gems outside its source tree. Bash calls,
approved checks and verification probes reuse them after resume. Checks
requiring a database, a different Ruby runtime or service credentials still
need an environment providing those prerequisites.

A background assignment accepts a brief up to 64,000 characters. The orchestrator
can pass a prior job ID as `brief_job` with new instructions to reuse the saved
brief and checkout. An accepted launch returns the job ID and access details.

### Review on iPhone

With the coding-review API deployed, run `amos-coding-agent coding sync --connect` once per worker and sign in to the same AMOS account and company you use on iPhone. This links future jobs. Jobs you started before connecting stay local until you explicitly select one with `amos-coding-agent coding sync --adopt JOB_ID`. In **AMOS Companion → Coding**, refresh and open a job.

Your task title, final status, provider, stage outcomes, and check commands/results are included in a linked review. Select **Share patch** or add `--share-patch` to include the diff and reviewer's write-up. Oversized patches stay on the worker. The phone can inspect the review. Applying changes remains a local action.

The worker saves the finished job before attempting delivery. While the platform is unreachable, you can close the CLI or Mac app. A background process retries delivery on the worker. An interrupted upload reuses the exact saved review. To inspect delivery locally, run `amos-coding-agent coding sync --status`. After a worker reboot, run `amos-coding-agent coding sync` to resume delivery, or configure your login service to run `amos-coding-agent coding sync --watch`. To pause sharing and keep future jobs local, run `amos-coding-agent coding sync --disconnect`. A job linked to one account can only sync to that account and company.

## Capability reference

Ask the agent what it can do in the current session. Its built-in
`harness_help` tool reads this guide and generates its capability list
from the tools registered for that turn. That list follows the active
agent, enabled connections, and planner mode. For live connection status,
use a status command such as `/mcp whoami amos`.

When adding a feature, document the user workflow here and describe its
tool where it is registered. The live list picks up the registered
description automatically.

The interactive CLI can implement and verify changes across multiple local Git checkouts in one conversation. It defaults to Qwen4 35B-A3B on the AMOS RTX 5090 over Tailscale. Foreground edits appear in the selected checkouts for local review.

Home Qwen defaults to one 131,072-token slot and a 260,000-character working-history budget.
Use `/model amos-local` to select the home GPU in an existing chat, or `/model amos-qwen` to use hosted Qwen.

### Working across projects

To work in several folders under one directory, select their common parent with `/repo ~/Work/code-projects`. Use `/pwd` to see the selection. The foreground Orchestrator, Coding, Planner and Reviewer keep that directory when you switch between them. A delegated task can still name a specific checkout.

Open the primary project with `agent --repo ~/Work/api --add-repo ~/Work/frontend`. Repeat `--add-repo` for additional checkouts. In an open chat, use `/projects add ../frontend`, `/projects` to list the checkouts, or `/projects remove ../frontend`. The conversation remembers these choices for each primary directory.

Ask Coding to “map BillingEvent across the API and frontend” to use its `project_map` tool. It ranks declarations and likely references across the selected checkouts, includes related tests and line numbers, and reports how many candidate files it indexed per checkout. The map uses identifier matches, so read the source to confirm any dependency.

Describe the shared outcome in one request, for example “Add pagination to the API, update the frontend client, and run both projects’ tests.” Coding can search, edit and inspect diffs in each attached checkout. Checks registered with `/check` run from the primary directory. Foreground coding supports progress checkpoints and `/continue`. Detached coding jobs prepare a patch in a worktree for their selected repository.


## Always-on coding roadmap

AMOS should be able to finish an API and client change while the operator moves between the CLI and the Omarchy desktop. The acceptance scenario starts a two-checkout task, closes the terminal during an edit, opens a fresh client, answers a worker question once, and verifies the changes in both repositories.

1. **Keep the turn alive.** Give an independent local process ownership of the foreground turn, terminal state, and worker questions. Closing a client detaches it. Reopening it shows the same work. Explicit quit and stop remain available. [Qwen Code daemon](https://qwenlm.github.io/qwen-code-docs/en/users/qwen-serve/) and [OpenCode server](https://opencode.ai/docs/api)
2. **Measure outcomes.** Give AMOS and Qwen Code identical disposable projects, task instructions, and acceptance checks. Record patch correctness, checkout selection, recovery, model, and duration. Keep scripted regression results distinguishable from live model results. [OpenHands benchmark harness](https://github.com/OpenHands/benchmarks) and [Qwen Code headless mode](https://qwenlm.github.io/qwen-code-docs/en/users/features/headless/)
3. **Find related code across projects.** Give the coding agent a bounded map of relevant files, symbols, dependencies, and tests across the primary and attached checkouts. [Aider repository map](https://aider.chat/docs/repomap.html)
4. **Recover individual edits and coordinate dependent work.** Record reversible file changes and preserve the conversation when restoring a step. Give background tasks durable dependencies and identify the agent responsible for each task. [Cline checkpoints](https://docs.cline.bot/core-workflows/checkpoints) and [Learn Claude Code](https://github.com/shareAI-lab/learn-claude-code)

The earlier partial client-build job exposed a handoff failure: the assigned checkout differed from the one named in the task, and the job had inspection access. Coding handoffs now validate an explicitly named target and record checkout access. A chat-owned worker can ask its orchestrator for an existing decision or pause for an operator answer. Interactive drafts survive terminal loss. These features form the starting point for the four milestones.

### Running the coding comparison

Run `python evals/coding.py --recovery` from this checkout. The runner submits the same two tasks to AMOS and Qwen Code using the configured AMOS local endpoint and model. Both receive fresh copies of each Git fixture and a 24-turn limit. The independent grader checks the exact set of changed files and runs functional assertions with the existing read-only check sandbox. JSON lines report the client exit status, elapsed time, changed paths, and both grades. The separate scripted cases exercise terminal reattachment and worker question recovery. Use `--engine amos`, `--case target-only`, or `--model ID` for a narrower run. A local model credential, Qwen Code for its comparison, and the platform check sandbox are required.

The initial live comparison on November 23, 2026 used the harness at `87af7f8`, Qwen Code 0.28.4 and the AMOS-hosted `qwen3.8-27b`. Both clients passed both cases. AMOS took 13.6 seconds for the two-checkout change and 7.8 seconds for the targeted edit. Qwen Code took 12.2 and 6.7 seconds respectively. The repeat after adding the project map and edit recovery also passed both cases for both clients. These are individual runs on small fixtures. The combined recovery fixture disconnects during the API assignment, reconnects, answers once, and verifies both the API patch and the dependent client patch in their respective worktrees.

## Agent skills

Use `/skills` to list installed packages or `/skills pdf` to search. Every agent can look up
packages with `skill_search` and open their guides and resources with `skill_read`, subject
to the agent’s tool settings. The model sees short descriptions of assigned and matching
skills and loads instructions when needed.

After selecting an agent, use `/agent skills add quote-pdf` or `/agent skills remove quote-pdf`.
You can name several packages at once. Assignments follow the conversation, its delegated
jobs, and new chats created from it. For defaults across conversations, set
`agents.<agent-name>.skills` in the profiles JSON. Use `/agent skills default` to restore
those defaults. The Orchestrator starts with `quote-pdf` assigned.

Each package is a folder containing a `SKILL.md` with YAML frontmatter whose `name`
matches the folder and whose `description` explains when to use it. Package scripts,
templates and references can live alongside it. Add your own folders to
`~/.local/share/coding-harness/skills/` (or `$XDG_DATA_HOME/coding-harness/skills/`).
A user-installed package takes precedence over a bundled package of the same name.
Packages are discovered on each task. Quote PDF rendering uses local Chromium and Poppler.

## Start

Interactive terminals use a local tmux server. Install tmux on each machine that runs the interactive CLI. Close the terminal or press Ctrl+B and then D to detach. Run `agent` and press Enter to reattach to the suggested conversation, or type `n` to start a new one. For a named conversation use `agent --session NAME`. The server retains the original process and launch settings while detached. Use `/stop` to interrupt a turn or `/quit` to end the session. A host reboot ends live processes; saved task checkpoints remain available with `/continue`. Local UI clients can use `agent --session NAME --session-control` for tmux's control protocol. Use `--direct` for a terminal-owned session. Explicit mail launches and noninteractive invocations run directly.

When a model request times out during a turn, AMOS shows a retry counter and makes up to five further attempts with the current prompt and tool results. You can interrupt or steer during the wait. With timeout failover enabled, AMOS tries available fallback providers first. If the final request still times out, use `/continue` to resume the saved task.

Run these examples from this directory. Python 3.10+, Git and ripgrep are
required. Document tools use Poppler and Tesseract when needed.

Start a chat from any directory with `agent` on this machine:

```sh
agent --repo ~/Work/code-projects/amos-agent
```

On this Omarchy desktop, **Agent → AMOS** opens a new Orchestrator window with its own saved conversation on each launch. The **AMOS** name and terminal button in the **Agents** panel do the same. Use **Agent → Focus AMOS** to bring an existing window forward. To reopen a particular conversation, run `agent --session NAME` with the name shown at startup or in `/chats`. Hover over the info icon beside **AMOS**
for prompt and session counts from the retained harness logs. The counts
refresh every two minutes.

Saved interactive conversations restore an unsent draft when reopened, including text typed while a foreground task is running. Use `/logs` to inspect recorded exits, including a terminal hangup or Python exception. Private mail drafts stay in memory.

Long prompts wrap at word boundaries as you type, including while a task runs. Enter submits the full draft. The live transcript and `/history` label your messages and assistant replies separately. Type `/` at the start of a line
to open the command picker. Type to filter, use the arrow keys to select,
and press Enter to insert the command. Press Enter again to submit it. The terminal shows model activity,
tool calls, and brief progress updates while longer tasks run. Responses stream
in the terminal. Providers that send separate thinking text get a transient
word-wrapped preview that clears when the answer starts. On AMOS local Qwen 27B,
off, low, medium, and high allow 0, 1,024, 4,096, and 12,288 reasoning tokens
respectively, plus 4,096 tokens for the answer. Medium is the initial chat setting.
Use `--effort high` at launch or with `coding start`. Chat selections persist when
reopened and apply to jobs launched from that conversation. Recovery after an
output cutoff and final evidence synthesis use direct mode on supported models.

Coding verification defaults to **auto**. Off and Low use ordinary project checks. Medium adds one
independent review for changes spanning files, requests naming a boundary or shared behavior, or an approved
check that fails again after an edit. High reviews every coding patch and runs available approved project
checks against the final revision. The verifier sees the task and bounded source excerpts using the same
model provider. With Bash enabled on a single checkout it can run a short Python example in a read-only,
offline checkout. With limited tools it suggests an example for the coding agent to check. Results state
which example ran and its exit status. A repair uses at least Medium reasoning on supported models.
A failed executable example keeps the normal repair tools available during a planned run. AMOS retries
the same example after an edit and when resuming an unfinished repair with verification and Bash enabled.
Use `--effort off --verification high` for a fast draft with thorough verification, including with
`coding start`. In chat, use `/thinking off` and `/verification high`. Use `/verification auto` to
follow thinking effort again.

| Command | Result |
| --- | --- |
| `/skills [SEARCH]` | Browse installed skill packages |
| `/agent skills` | Show or change the active agent’s assigned skills |
| `/agent` | Pick Orchestrator, Coding, AMOS, Nuvola, Omarchy, or Mail |
| `/cd ../amos-managed-platform` | Change the workspace while keeping the chat |
| `/pwd` | Show the current workspace |
| `!git status --short` | Run your Bash command in the workspace |
| `/check npm test` | Give the model an exact approved command for this workspace |
| `/model amos-local` | Use Qwen4 35B-A3B on the AMOS RTX 5090 |
| `/model local` | Use the loopback model on this computer |
| `/model openai MODEL_ID` | Use a frontier model for follow-ups |
| `/key PROFILE` | Enter a provider API key in a masked prompt |
| `/planner PROFILE MODEL_ID` | Choose a separate analysis and planning model |
| `/analyze TASK` | Analyze the repo with the read-only planner |
| `/plan TASK` / `/implement` | Create a plan, then hand it to the current worker |
| `/github OWNER/REPO` | Set GitHub context for the current workspace |
| `/web on` | Enable web research through AMOS |
| `/bash on` | Let the model run Bash in the current workspace |
| `/thinking [off\|low\|medium\|high]` | Show or set the conversation’s reasoning effort on supported local models. `med` and `on` select medium. |
| `/verification [auto\|off\|medium\|high]` | Set independent patch verification for this conversation. Auto follows thinking effort. |
| `/thinking-preview [on\|off]` | Show or hide the terminal preview independently of model effort. |
| `/remember NOTE` | Save a fact or convention for the current repo |
| `/memory` / `/forget NUMBER` | Review or remove repo notes |
| `/prefer NOTE` | Save a preference that applies across repos |
| `/preferences` / `/unprefer NUMBER` | Review or remove user preferences |
| `/mcp` | Show available MCP servers and connection commands |
| `/history` | Show the latest five turns and the current unfinished request |
| `/history 42` or `/history 41-50` | Read a turn with its earlier attempts, or a range of turns |
| `/history search TEXT` or `/history all` | Find a phrase across the conversation, or display all turns |
| `/continue` | Resume the unfinished task from its checkpoint |
| `/restart` | Reload the harness and reopen the session |
| `/update` | Refresh the harness code and reopen the current session |
| `/logs [COUNT]` | Show the log path and recent diagnostic events |
| `/reset` | Clear saved chat and the task checkpoint |
| `/quit` | Exit |

Use `/cd` for a persistent directory change. Each `!COMMAND` runs in its
own Bash process, and its output stays in your terminal. The model can run
Bash by default with your OS user permissions, and its command output goes
back to the model. Use `/bash off` or start with `--no-bash` to disable it.
`/check COMMAND` still lets you approve a specific test command.
Model switches keep the recent conversation. Use `/reset` before switching to
a cloud model if you want to start it with a fresh conversation.

For one-shot use, supply a task on the command line:

```sh
./harness.py --repo ../my-project 'Find where this app chooses its download directory.'
./harness.py --repo ../my-project --check 'npm test' 'Fix the empty-title validation and run check 1.'
```

The model can search, read, edit, and inspect individual diffs. The operator
supplies executable checks with repeatable `--check` flags. Each check runs
as your user in the project, including any project code the check invokes.
The harness never commits or pushes. Review `git diff` after each edit.

For a source audit, name the file and function, for example
`Audit AgentLoop.run in src/agentLoop.js`. The harness gathers source
anchors, checks line references and quoted code before displaying the audit,
and keeps the task checkpoint if it cannot verify the answer.

## Saved sessions

Interactive chat saves automatically. The prompt shows the current conversation name.
If a saved conversation exists, an interactive launch offers to continue it or start a new one. An explicit
`--session NAME` or `--repo PATH` selects the starting conversation or workspace.

| Command | Action |
| --- | --- |
| `/new [NAME]` | Start an empty conversation in the current workspace. Omit the name to generate one. |
| `/chats` | List active conversations. The current one has a star. |
| `/switch NAME` | Open a conversation with its saved workspace, history and checkpoints. Type `/switch` and press Space for a picker. |
| `/next` and `/prev` | Cycle through the active list in name order. |
| `/archive [NAME]` | Move a conversation to the local archive. Omit the name to archive the current chat. |
| `/archived` and `/restore NAME` | List archives and return a conversation to the active list. |

Names support up to 64 letters, digits, dots, dashes and underscores and start with
a letter or digit. Archive files are private JSON in the sessions directory's
`archive/` folder. Archiving preserves the saved messages for later review or
training-data preparation. It runs locally. New saved chats retain completed
exchanges beyond the former 50-exchange limit. Existing chats start with their
available history. The model receives bounded recent context. Mail conversations
remain in memory. Use `/archive` to retain a conversation when cleaning up.

AMOS can search active and archived conversations when you refer to a previous
discussion. For example, ask “What did we decide about the Nuvola launch in an
earlier chat?” The foreground AMOS and Coding agents can search by keyword,
open the matching exchange, and cite the chat name and turn. The shared local
full-text index lives at `~/.local/state/coding-harness/conversations.sqlite3`
under the default state directory. Session JSON remains the source of truth.
Saved exchanges and earlier attempts are indexed. Search picks up older session
files automatically. Private mail, one-shot tasks and detached job transcripts
are outside the conversation index.

While the main orchestrator is working, you can send an ordinary message. At a safe tool boundary AMOS saves the active task and gives the selected model your message, recent conversation, saved tasks and job records. The model can answer, look up an earlier exchange, ask which task you mean, start another task, or resume a specific checkpoint. In a continuing conversation it can link an explicit correction to its earlier source. Background workers keep their own assignments. Use `/steer TEXT` to explicitly revise the current task or `/jobs steer ID TEXT` to address a worker directly. In a specialist CLI, ordinary input during a run still steers that specialist.

When you return to a contract or decision, AMOS searches the current company's conversation or the current named chat. The model can ask which agreement you mean and carry your answer into the next turn. A sourced answer includes a command to reopen the exchange. In a continuous conversation, use `/history source EVENT_ID` to read it and `/history lookups TURN_ID` to inspect a search receipt. Clearing the window resets its selected subject.

Use `/queue TEXT` during a run or at the prompt to save a follow-up for later.
The current task continues. Each chat keeps its own numbered queue across
restarts. Queued text enters the model context when you choose to run it.

- `/queue` lists pending prompts and their stable IDs.
- `/queue run 3` starts item 3 in the current workspace with the selected agent.
- `/queue next` starts the oldest item.
- `/queue remove 2` drops item 2, including while another turn is running.
- `/queue add TEXT` adds the text literally, including a phrase such as `run 3`.

Starting a queued item is manual and requires an idle prompt with no unfinished
task for the selected agent. Private mail keeps its queue in memory.

Press **Ctrl+C** or enter `/stop` to stop the foreground task and return to
chat. Use `/steer TEXT` at the prompt to redirect the interrupted task, or
`/continue` to resume it. Actions already completed stay in effect. Detached
jobs have their own stop control, `/jobs cancel ID`.

When a foreground chat reaches the model's reply limit or the harness's step or
tool budget, AMOS saves the turn. In the orchestrator, continue the conversation or choose a budget with `/continue`, `/continue longer` or `/continue unlimited`. In a specialist session, reply **yes** to
resume in the original workspace with a fresh budget and recent tool evidence.
Reply **longer** or **yes and make it longer** for four times the usual model steps
and tool calls on this attempt (720 steps and 2,160 tool calls with the defaults).
Use `/continue longer` to select this budget from a paused checkpoint. On local
Qwen 27B, choosing longer after an output cutoff also requests 16,384 direct-answer
tokens for recovery. The next new task uses its normal settings.
Reply **unlimited** to remove the step and cumulative tool-call caps for the rest of this task.
Reply **no** to pause. You can resume the saved turn later with `/continue`.
The model verifies the current state before deciding what to run next.
For a multi-step investigation or implementation, AMOS can save an ordered
task plan with the observation needed to settle each step. It brings the
current step and pinned evidence back on each model step and on `/continue`.
Use `/checkpoint` to see which steps are verified, blocked, current or queued.
If new evidence or a correction changes the approach, the agent can revise the
open steps with `set_task_plan(mode="edit")` and a reason. It sends just the
changed steps and can insert a new one before a named open step. Saved
receipts stay attached to their original checks. A blocker can include a
follow-up action that appears in the checkpoint and on resume.
An answer with outstanding checks keeps the task
available to resume. Use `/planned TASK` to require a saved plan before work
begins, or `/planned` to apply this to an unfinished task in the current chat.
Quick questions use the usual direct response path.

After eight tool batches on the same open plan check, AMOS reviews saved
observations. If the model requests reads and plan updates together, AMOS runs
the offered reads, shows their receipts or errors, and asks for just the
deferred updates. The model can also deliver a partial answer during review
by citing a saved observation and identifying the missing fact. AMOS keeps the
check open and saves the handoff for the next turn. After three read batches
with a saved finding or three distinct source receipts, the reviewer asks for
a decision before gathering more evidence. New successful
investigation reads reset the review retry counter. Four consecutive rounds without
progress can pause the review, and the run's normal step and tool limits still apply.
If a citation fails at a decision and the open check already has verified
findings, AMOS writes a partial report from those findings. An unfinished
report gets one prose-only retry. If that also fails, AMOS displays the saved
observations, their sources, and the outstanding check.
Review retains recent receipt IDs and shows source text within a shared character budget.
Reading a saved page again brings its text back into view. The next offset
continues at the first character beyond that page. Returning to the same page
or finding the same receipts in a notebook search leaves the retry counter running.
During review, connector discovery shows available reads. For Nuvola support,
review can list tickets and show an individual ticket. When most recent reads
repeat earlier evidence, AMOS asks the model to record a finding or explain which
observation is missing. The review shows recent connector receipts by request, so
separate records fetched with the same tool retain their own reference and
selectable fields. Continuing restores the last partial report for the same check.
Long reports stay in the session, with their opening and ending available to the model. The review can
settle the check, record a blocker, save a partial finding with a specific
next test, or narrow the plan. Unrelated successful reads leave the check
open. The review count and partial findings survive restart. A legacy
planned checkpoint that exhausted its budget starts with this review on resume.

The agent can pin an exact quote from a full notebook receipt, even if it
has left the prompt. Planned Bash and project-check results show a receipt ID
and a ready-to-use citation. The ID alone can cite a whole command result of up to 600 characters.
The model can cite a range of command output by line number. Line 1 is the
first line after the exit status, which is retained with the selected output.
For numbered file reads it can cite a consecutive range
on a saved page using its receipt and displayed line numbers. For structured responses it can also select a scalar
or array field by receipt ID. An array count describes the returned rows
within that lookup's scope and pagination.
A returned row count can settle a check such as `Count invoices`. For a
diagnosis or change, AMOS keeps the count as a partial finding and keeps the
check open for substantive evidence. Resuming an older checkpoint recovers
counts previously accepted as proof of those checks. Reusing a stored
finding can update the next test without renewing the step budget.

For multi-part requests, the agent can pin an exact tool observation to an outcome.
These observations survive recent-history trimming and are restored with an unfinished
task. Reworded MCP searches that return previously seen operations and repeated
checks with unchanged results count toward the stall detector. AMOS first asks
the agent to use its findings or identify a blocker. A stalled run can return a
partial report with its checkpoint; use `/steer` to supply missing information.
If you use a different provider or approved check commands, supply those
again on restart. One-shot commands do not use the interactive session.

Session files are private to your OS user at
`${XDG_STATE_HOME:-~/.local/state}/coding-harness/sessions`. They can
contain code and tool output from the conversation.

Each saved task has a local SQLite notebook at
`sessions/notebooks/<turn_id>.sqlite3` under the harness state directory. A
background job keeps its notebook alongside its own `session.json`, in
`notebooks/`. The JSON still holds the conversation, checkpoint summary, pinned
outcomes and next step. Use `/checkpoint` to see the notebook path for the active
unfinished task. The notebook indexes timestamped text returned by tools,
including failed lookups. Files and excerpts can contain sensitive task data.
One-shot tasks keep their notebook in memory. Private mail skips the notebook.

When a tool batch leaves the context window or you use `/continue`, the harness
selects excerpts using the current request, working notes and recent focus.
On each agent model call, AMOS also uses spare prompt space to carry forward
bodies of saved task observations. The default target is about 28,000 input
tokens including the conversation and tool definitions, estimated using
98,000 characters. Smaller provider history budgets take precedence. Prompts
can grow past the target through normal conversation. Short requests need
only their available evidence. The same rule applies during investigation,
plan review, resumption, and final reporting.
The agent can search earlier observations by keyword with `search_notebook` and
page through the original text with `read_tool_result`. An unchanged file page
can be reused. An explicit live status check still queries its source.
Older checkpoints keep the evidence they originally saved.

## Updates and diagnostics

Use `/restart` after local edits to reload the process and recover the saved
conversation. After a budget limit, `/update` preserves your continue choice.
Other interrupted tasks resume automatically after the update.
It pulls fast-forward changes when the harness directory is a Git checkout
with a tracking upstream. A standalone install reloads the code on disk.

The harness records run IDs, timings, model finishes, tool outcomes,
exit codes, retries, and update events in private rotating JSONL logs.
Run `/logs` to locate them or `/logs 30` to see the latest 30 records.
The diagnostic logs omit conversation text, tool arguments and output,
and credentials. Saved session checkpoints and history are separate.

`/replay` shows the latest retained run timeline. Use `/replay RUN_ID`
for an older run or `/jobs replay JOB_ID` for a background job. The timeline
shows model and tool timings, retries, checker rejections, and stop
reasons. It reads the logs without rerunning tools or contacting a model.

The harness checks tool-call structure locally. Source audits of named
files also check citations and quoted excerpts, and implementation plans
check their required sections. An invalid answer can use an additional
model turn to repair the specific issue. Ordinary replies do not invoke
a second model for review. If the provider exhausts its timeout retries, AMOS pauses with
the checkpoint available for `/continue`.

Run the scripted regression cases with
`python -m unittest discover -s tests -v`. They exercise the actual
harness loop using mock provider replies. The AMOS audit case uses the
sibling `amos-agent` checkout when available.

## AMOS personal assistant and app experts

`agent` starts AMOS, your personal assistant (`/agent orchestrator`).
It can handle quick lookups and small workspace tasks itself. For longer
or specialist work, it delegates scoped tasks in sequence and uses
earlier results for dependent tasks. A
delegation returns an identifier, specialist, status, and report. If an
expert stops with a checkpoint, switch to that expert and run `/continue`.

In a saved AMOS conversation, assigning an independent task to Omarchy starts a
detached worker and returns its job ID. You can also use `/jobs omarchy TASK`
to send an inspection directly, or `/jobs omarchy --apply TASK` for a requested
desktop change. Diagnostic assignments have a read-only Bluetooth status tool.
The worker runs as the CLI user. Direct chat in `/agent omarchy` and explicitly
waiting for a dependent specialist result still use the foreground.

For independent work, ask AMOS to assign a background job. For example,
“Have Coding audit the AMOS agent loop in the background and give me the job ID.”
You can keep chatting while the job runs. Ask AMOS to check the job or wait
for its result when another step depends on it.

- `/jobs` opens the job picker. `/jobs ID` shows the status and result.
- When AMOS delegates an edit that needs follow-up, the chat saves the job ID and waits without using model turns. The interactive prompt resumes the parent when the worker returns and the input box is empty. On reconnect the same chat recovers the wait. To attach an existing editing job to a saved task, use `/jobs follow ID outcome-one,outcome-two` with the plan steps it owns. A worker question stays available through `/jobs answer`.
- Editing workers return local patches. The orchestrator can pass task-specific test and lint commands in `start_job.verification_commands` when the worktree shell is enabled. Each command runs separately in the final read-only verification sandbox. The parent receives the patch, base commit, and recorded check results, verifies the integration, and handles publication when requested. A dispatch-only request can use `follow_up=false`.
- `/jobs wait ID` waits up to 30 seconds. `/jobs cancel ID` interrupts a worker waiting for inference.
  Use `/jobs steer ID TEXT` to revise its objective at the next tool boundary.
- A chat-owned worker can ask the Orchestrator for a decision. The Orchestrator can quote an answer already present in the assignment or your instructions. When it needs your input, the job enters `awaiting_answer` and frees the worker slot. Its question appears in the terminal footer. Use `/jobs ID` for the full question and answer history, then `/jobs answer ID q2 YOUR ANSWER` with the displayed question ID. The answer is saved and the same job resumes, including after a CLI restart.
- `/jobs resume ID` resumes stopped work from its own checkpoint. If a
  service requires approval, follow its approval flow before resuming.

Individual jobs run exclusively. Team assignments share up to two coding slots on this machine. Both can outlive the interactive harness and keep
their own checkpoint under the session's job list. Completion notices
appear at the next prompt. Job state and worker logs are stored privately
under `${XDG_STATE_HOME:-~/.local/state}/coding-harness/jobs`.
Background file and desktop tools are read-only by default. Connected
services continue to enforce their own permissions and approvals.
Mail and private mail conversations use the interactive session.

### Comparing a single worker, a fixed team, and an adaptive swarm

Run `python evals/swarm.py` to compare the coding CLI, the two-checkout team with its reviewer, and an experimental Qwen coordinator that can open or retire pending assignments after each wave of worker reports. Use `--case paged-rows` for just the pagination task. Each arm gets new clones of the same fixture commits. The coordinator and reviewer draw from the same allowance as the workers. The defaults per arm and fixture are 36 model calls, 24,000 generated tokens, 1,200,000 bytes of serialized model input, and 480 seconds. The evaluation fixes the Qwen model and generation settings and records the provider's actual prompt and completion token counts.

The printed experiment directory contains the per-arm JSON reports, disposable checkouts, and the adaptive task board. Compare individual behavior checks, touched paths, and the runner's completion status separately. The fixed team can produce working code and still fail review. A repeated-read count indicates that the model saw an identical tool result again. An operator request pauses the experiment for that arm. These fixtures measure short cross-project coding changes with fixed model weights.

In the November 24, 2026 live Qwen 3.8 27B pilot, all three arms' code passed the six independent probes across the field-rename and pagination fixtures.

| Arm | Runs marked complete | Calls | Prompt tokens | Generated tokens | Repeated read results | Operator requests | Elapsed across both |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single coding worker | 2/2 | 10 | 24,308 | 1,547 | 0 | 0 | 13.87 s |
| Fixed team | 1/2 | 34 | 89,132 | 3,528 | 3 | 0 | 31.04 s |
| Adaptive swarm | 2/2 | 42 | 93,289 | 3,004 | 12 | 0 | 27.20 s |

The fixed team's pagination review opened with analysis and missed the required first-line verdict. The harness recorded `needs_work`. These are two small fixtures with one run per arm and fixture in the recorded comparison.

### Running a team across two checkouts

Open the primary repository with `agent --repo /path/to/api --add-repo /path/to/client`. In a saved Orchestrator conversation, register a check with `/team-check python3 api/tests/check_client_contract.py`. The check runs from a directory containing the two checkout basenames. Ask AMOS to assign one cross-project objective to a team and describe what each project should deliver. AMOS can split the objective, use the active model for two isolated coding workers, and send their combined changes to a read-only reviewer. Existing `/check` entries apply to their individual checkouts.

Use `/team` to list assignments and `/team ID` to inspect the objective, worktrees, patch paths, waiting questions, operator decisions, verification and reviewer findings. Close the terminal or desktop while the assignment runs. A supervisor that survives a worker exit can restart that member once and show it the actual worktree state. After a supervisor or host restart, use `/team resume ID`. Use `/team cancel ID` to stop the assignment and its workers at safe boundaries.

Open **AMOS Desktop → Coding → Worker questions** to read a question and answer it. The same inbox shows recent human answers after reopening. The terminal accepts `/jobs answer JOB q1 TEXT`. A worker can mark a question as shared when the answer applies to everyone on this assignment. Identical shared questions require one answer, and workers receive those decisions on their next model turn. Other assignments and conversations keep their own decisions.

A shared database decision opens on the platform linked to that job and account. To test against a separate HTTPS staging deployment, configure its exact origin in `AMOS_CONTINUITY_STAGING_ORIGIN` and its own credential in `AMOS_CONTINUITY_STAGING_TOKEN` for the harness and daemon, then use `/continuity connect ORIGIN`. Existing loopback development connections still use `AMOS_CONTINUITY_DEV_TOKEN`.

The supervisor assembles both patches against their pinned commits and runs the operator's integration command in the read-only check sandbox. On a failed combined check it sends the failure evidence back to the affected worker, or to both workers if the output doesn't identify a checkout, for one correction round. Both the original verification and rework record survive. Completion requires a passing combined check and an affirmative review. The resulting checkouts and patches remain local for inspection and application.

For machine-driven submission, save the following structure as a JSON file using your own checkout paths and check command.

```json
{
  "objective": "Update the API response and its desktop consumer",
  "workers": 2,
  "tasks": [
    {"name": "api", "repo": "/path/to/api", "task": "Update the response producer"},
    {"name": "client", "repo": "/path/to/client", "task": "Update the desktop consumer"}
  ],
  "check": "python3 api/tests/check_client_contract.py"
}
```

Run `agent team --owner default start team.json`, then `agent team --owner default show ID`. The configured local model is the default. Set `"workers": 1` for serial execution. Both modes use the same isolated worktrees, check and reviewer. Assignment records live under the harness state directory in `teams/ID/`. The local inbox commands are `agent coding inbox` and `agent coding answer --owner NAME --job ID --question q1`; provide the answer on standard input.

Run `python evals/team.py` to repeat the live one-versus-two comparison. It uses separate disposable state directories, identical fixture commits, the same local model and an operator reply supplied by the test. Each run interrupts one fixture worker after it edits a file. The report includes integrated verification, elapsed time, cumulative model-reply and tool-call durations across workers, failed edit calls, recovery count and integration rework. Model-reply timing includes provider waiting and excludes requests that die with their worker. The reviewer runs after both patches are available in either mode.

The November 24 pilot used the same local `qwen3.8-27b` for both runs. Both recovered one interrupted worker and accepted one scripted operator answer. The serial run stopped at 244.7 seconds when the desktop worker exhausted its output budget without producing a patch. The two-worker run produced both patches, passed the integrated round trip, and returned a written approval in 110.2 seconds. Its original status required manual inspection because the reviewer put its explanation on the verdict line. A replay confirmed the saved approval using the same reviewer and recorded completion. The harness now requests structured confirmation for that format. The native desktop round trip was also tested independently using the installed release binary and a disposable worker.

### Edit history and dependent jobs

In a saved coding conversation, each change made with `apply_edit` records its checkout, path, agent, turn, original bytes, and resulting fingerprint. Use `/edits` to see recent steps and `/undo-edit STEP` to restore one. An undo also removes a file created by that step. Later changes to the file must be resolved first. The conversation keeps its history. Shell commands and external editors have their own effects outside this journal.

A detached coding job also records edit steps. Use `/jobs edits JOB` to see them. After applying a job patch locally, use `/undo-edit JOB/STEP` in the original checkout to reverse that step. The saved job review and its worktree retain the submitted result.

Use `/jobs edit --after ID --project CHECKOUT TASK` to queue a job that depends on an earlier result. Use comma-separated IDs for multiple prerequisites. Workflow jobs support the same options, and the orchestrator can set `after` on a specialist assignment. Each job shows its assigned specialist and prerequisites in `/jobs ID`. It waits outside the execution slot, including while a prerequisite needs your answer. Once every prerequisite completes, the worker receives the earlier reports and can read their saved patches. Each edit job starts from its own pinned commit. A failed prerequisite blocks the dependent job with the reason. Register approved checks in each target checkout with `/cd` and `/check` before queueing its edit.

### Planning, editing, and reviewing

Switch to `/agent planner` or `/agent reviewer` and use `/model` to
assign a model to each role. `/agent orchestrator` returns to AMOS.
Both specialists can search and read source and documents, inspect
diffs, and query Git status and history. They can use configured
GitHub reads and web search when enabled. AMOS can call either expert
directly and hand a finished editing job to Reviewer.
`/plan TASK` saves a read-only plan. `/review` inspects tracked changes
against HEAD, including staged changes. Either role can inherit the
base model when no override is set.

For an isolated editing job, start in the target Git checkout:

1. Use `/check COMMAND` to approve a focused check.
2. Use `/jobs edit TASK`, `/jobs edit --project CHECKOUT TASK` to target another project, or `/jobs edit --plan` to implement the saved plan.
3. Use `/jobs ID` for the results and `/jobs diff ID` to inspect the patch.
4. Use `/review job:ID` for a second opinion. AMOS can also queue a
   background review when asked. A delegated reviewer can take the editing job ID in
   `review_job`. It opens the saved patch and worktree, including from a parent
   session started outside Git. Resuming that review reopens the same job.
   Relative file paths read the job worktree. Absolute paths into the original
   checkout read the live branch. The reviewer can use `git_context(view="head",
   project="source")` to verify the live branch and commit, and
   `review_diff(project="source")` to inspect its tracked changes.
   Calling `review_diff()` reads the saved patch.

An independent review step uses `proof=code_review`. A detached edit can assign
that step in `start_job.outcomes`. An inline edit uses `delegate_agent` with
the reviewer, the project, and the base commit for the change. The inline
review covers tracked and staged files, and its approval records the patch
digest. Changing the patch reopens the step. Test execution has a separate
receipt.

The edit job starts at the checkout's committed HEAD and leaves the
original working tree alone. The patch includes new files and stays
available in the job directory with the worktree. Checks run with
Bubblewrap, a read-only checkout, temporary scratch space, and no host
network. Worker checks evaluate the approved shell command, including quoted
arguments, pipelines and `&&`. A missing or failed check leaves the patch marked partial.
Applying the patch to the original checkout is a separate action.

An edit job sends the tested patch to a fresh read-only reviewer. In a saved session, an explicitly configured Reviewer model handles that stage. Otherwise the reviewer uses the coding model. A Qwen mission keeps its stages on the selected Qwen provider.
The reviewer reads the diff and returns an explicit verdict. A failed check or a
blocking review finding goes back to the coder in the same worktree for one correction
and another verification and review. Checks record the base commit and patch SHA-256.
A worker produces a local patch. The orchestrator handles requested publication.

Use `/jobs workflow TASK` or `agent coding start --plan` to include a separate planner.
On the machine CLI, repeat `--acceptance "Outcome" "command"` to bind requirements to
tests. Existing `--check` arguments also work. In an orchestrator handoff,
`start_job.acceptance_checks` associates commands with named worker outcomes. Passing
receipts on an approved patch settle those assigned checks when the job returns.
For publication, specify `publication` (push, pr or ci), `branch`, and optionally
`base_branch`. Delivery verification reads the local commit, GitHub origin ref,
open PR and commit check results.

`/jobs export ID` saves a private `training-example.jsonl` file after
Reviewer finishes. The record includes the original request, base
commit, model selections, plan, implementation report, patch, check
results, and review. It is an example to curate, and can contain
repository source or private values from check output.

Use `/agent amos` or `/agent nuvola` to work directly with the app experts.
Each loads its versioned playbook from `playbooks/` and uses its own MCP
server for live data, permissions, and approvals. Use `/mcp login SERVER`
if the relevant connection is missing. Coding, Omarchy, and Mail are also
available directly, and all share the conversation when you switch.

Unassigned experts inherit the Orchestrator's base model. Switch to an
expert and use `/model` to set its own model. The choice is saved in the
named session and applies to direct work and delegations. Mail always
uses a local profile.

Create a custom expert with a name, an existing tool scope, and instructions:

```text
/agent create release-review coding Review release diffs and focus on regressions.
/agent release-review
/model
```

Custom experts appear in the picker and are available to the Orchestrator.
Available bases are `coding`, `amos`, `nuvola`, `omarchy`, and `mail`.

Configure the active agent with `/agent prompt TEXT` and
`/agent tools NAME [NAME ...]`. The tool list narrows the tools inherited
from the base. Use `/agent tools all` to restore the inherited list or
`/agent prompt default` to restore the original instructions.

Use `/agent remember NOTE`, `/agent memory`, and `/agent forget NUMBER`
for notes specific to that expert. Agents can save durable facts and
verified lessons as they work. Saved notes are available on future turns,
and `/logs` records when a note was saved. Older proposals can still be
reviewed with `/agent learn` or discarded with `/agent reject NUMBER`.

## Thunderbird mail

Install `thunderbird/local-agent-mail.xpi` in Thunderbird using
**Add-ons and Themes → gear icon → Install Add-on From File**.
This machine already has the Thunderbird native host registered. Leave
Thunderbird running, then choose `/agent mail` in any active session.
Start with `agent --mail` to go straight to the Mail agent.

Example requests:

- “Find the latest invoice from the vendor and summarize it.”
- “Mark that message read and archive it.”
- “Draft a reply asking for the revised invoice.”
- “Send that reply.” The agent shows the actual compose window's sender,
  recipients, subject, body, and attachment names. Type the displayed
  `SEND ID` to authorize that draft. Press Enter to cancel. If the
  compose details change before sending, review the updated draft again.

Mail mode uses a loopback model and a private local socket. Thunderbird
handles account sync and delivery.

### Switching experts

Type `/agent` and press Space or Enter to pick an expert. The same
conversation follows you, with the recent chat and unfinished-task context
available to each expert. Each mode remembers its working directory and
checkpoint. Use `/continue` to resume the active expert's unfinished task.

Once you enter Mail mode, the shared conversation continues in
memory only and model calls use a local profile, even after switching
back to Coding or Omarchy. Earlier saved work remains available on disk.
Restart to return to that earlier saved context.

## Computer use on Omarchy

Start a fresh `agent` CLI and ask “Open https://example.org and tell me the
heading.” AMOS opens a temporary Chromium profile with one controlled page for
the conversation. Your normal tabs, cookies and sign-ins stay in your own
browser. `browser_open` navigates the controlled page, `browser_read` returns
its URL, title and controls, and `browser_action` clicks, fills or presses a key
on a control from the latest read. The same page stays available for follow-up
questions until you leave the CLI conversation. Web tasks use these page tools
even when you change desktop focus. Sites can still restrict automated access.

For a direct PDF or PDF attachment, `browser_read(page_number=3)` extracts text
from that numbered page and uses OCR when it has no text layer. The browser
keeps a temporary copy for subsequent reads. `browser_save_pdf(path="letter.pdf")`
saves the same bytes to a new file in the current workspace when requested.
Opening or reading alone leaves the workspace unchanged.

Home Qwen on AMOS accepts images. `browser_screen` sends the current viewport
as an image and `browser_click_at` uses its pixel coordinates. For native apps,
`desktop_open` launches a Wayland app on a headless Sway display with its own
input seat and session buses. `desktop_workspaces` lists windows there.
`desktop_inspect` reads their controls and `desktop_screen` sends the selected
window region to a vision-enabled model. You can keep typing, change workspaces
or use the physical mouse while the agent works. Native apps need Wayland
support. Explicit host workspace management is available in the Omarchy agent
through `omarchy_workspaces` and `omarchy_window`. Other profiles use OCR for native windows.
Image data stays in the live model interaction. Ask for a saved desktop PNG
to keep one under `~/.local/state/coding-harness/screenshots` or the configured
XDG state directory.

Foreground Orchestrator, Omarchy and Coding sessions can also open native apps,
focus private windows, type text, send shortcuts, click and scroll.
The browser uses the pinned Playwright dependency and installed Chromium.
Native controls use Sway and swaymsg (from PATH or the user-local installation
at `~/.local/share/coding-harness/headless-sway/usr`), distro Python with
PyGObject, GIO and AT-SPI, D-Bus, wtype, grim, ImageMagick and Tesseract.
Build the private seat's pointer device with `make -C native`; this uses a C
compiler, wayland-scanner and libwayland-client.
Background coding jobs use their worktree tools.

## Omarchy desktop agent

Start a dedicated local desktop conversation:

```sh
~/Work/code-projects/coding-harness/harness.py --agent omarchy
```

Ask in plain language, for example “Show my current screensaver and lock
delays” or “Enable natural scrolling on my trackpad.” The agent can read
the installed Omarchy skill and its topic guides, then use Bash with the
active desktop session to make and verify requested changes. It starts
in your home directory and uses the saved `omarchy` session by default.
The standard coding session still opens with no `--agent` flag.

### Google Gemini in AMOS

In [Google AI Studio](https://aistudio.google.com/apikey), select or import your Google Cloud project and create a Gemini API key with access to the models you want to test. Enter it using `/key gemini` in AMOS. Automation can supply `GEMINI_API_KEY`. The built-in Gemini profile uses the Gemini Developer API.

Select Carbon, Neon, Argon, or Hydrogen from `/model`, or enter `/model gemini gemini-4-carbon`. For a detached job with Google planning and reviewing and Qwen implementing, use:

```sh
./agent coding start --repo "$PWD" --provider amos-local \
  --planner-model gemini gemini-4-carbon --reviewer-model gemini gemini-4-neon \
  --task "Implement the requested change and verify the acceptance criteria"
```

For a Google-only job, use `--provider gemini --model gemini-4-neon`. The provider handling each stage receives the context for that stage.

## Memory

Use `/remember Run the focused tests with npm test -- agentLoop` for repo
facts. Notes are keyed to the Git worktree root, so switching into a
subdirectory keeps the same memory. Use `/prefer Keep summaries concise`
for preferences you want applied in every repo. Both are editable and shared
across named sessions. The active model receives the relevant notes on each
task, including when you use a frontier provider. Keep credentials out of notes.

## Long runs

Active model tasks hold a systemd sleep inhibitor by default. The screensaver
and screen lock can still activate. The inhibitor is released as soon as the
task finishes or is interrupted. Use `--no-keep-awake` to opt out.

Foreground tasks and coding workflow stages default to 180 model steps per attempt.
Use `--max-turns N` (1–1000) to choose a finite budget. For a single task in chat,
use `/unlimited TASK`, or use `/continue unlimited` on a saved task. That choice
follows the task through a restart. New tasks use the startup setting. Start
`amos-coding-agent --no-max-turns` or `amos-coding-agent coding start --no-max-turns …`
to remove the step and cumulative tool-call caps. Approval requests, cancellation,
provider limits and repeated lack of progress can still pause the task.

When a task pauses, AMOS shows its work, recorded findings or checks, what is
still open, and the proposed next step. Use `/checkpoint` to see the handoff
again, including after reopening the session.

Use `--bash-timeout` to set the time allowed for each model-run Bash command
and approved check. The Bash timeout defaults to 900 seconds. Set it to
`0` if a command should run without a timeout.

## Models and keys

Connect to Tailscale and use `/key amos-local` to save the AMOS server API key in
the desktop keyring. Automation can supply `AMOS_LOCAL_AI_API_KEY` instead.
The Orchestrator and specialists inherit `amos-local` by default. Per-agent
model choices take precedence, and private mail uses the loopback profile.

Use `/key openai` or `/key anthropic` to enter an API key in a masked prompt.
Keys go to the desktop keyring. For shells and automation, the corresponding
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY` environment
variable overrides the keyring. Select a model with `/model PROFILE MODEL_ID`
or at startup with `--provider PROFILE --model MODEL_ID`.

Type `/model` or `/planner` and press Space or Enter to open the model picker.
Type to filter the names, then use the arrow keys and Enter to select. It
includes GPT-6.2 Sol, GPT-6 Astra, GPT-6.2 Astra, Claude Fable 5.2, Claude
Opus 5.5, and the configured Qwen profiles. You can still enter a custom model ID.

Use `/model amos-qwen` for hosted Qwen4 35B-A3B, or start with
`agent --provider amos-qwen`. This profile uses the AMOS OAuth connection
and pins the expected served model. It uses your AMOS tenant's inference
permissions and usage accounting. Run `/mcp login amos` if sign-in is needed.

To add another local model or API endpoint, copy `providers.json`, add a
profile, and pass the copy with `--profiles`. The active provider receives
the task and any file or tool output included in the conversation. Select
`local` to keep model inference on this machine.

The command picker uses Prompt Toolkit. On another install, run
`uv pip install --target .deps -r requirements.txt` in the harness directory.

## Frontier planning and local implementation

Start with `agent --planner openai --planner-model MODEL_ID` (with the profile's
API key configured), or set it in a running coding session:

```text
/planner openai MODEL_ID
/analyze Explain the failure paths in the current agent loop
/plan Add a focused regression test for the timeout recovery branch
/implement
```

`/analyze` and `/plan` expose local file search, file reads, and diffs to the
planner. A cloud planner receives those requested excerpts, the task, and
applicable repo instructions and notes. It has no edit, Bash, check, or MCP
tools. `/plan` saves the plan in the session for review. `/implement` uses the
current worker profile, which is local Qwen by default. Switch the worker
with `/model PROFILE [ID]`. If implementation is interrupted, `/continue`
retains the plan with the checkpoint.

For more local workers, add a profile to your `--profiles` JSON for each
server or use the same profile with a different served model ID. Separate
profiles can point to different localhost ports.

## Research and repository context

- Add `--github OWNER/REPO` to read issues, pull requests, and the first page
  of PR file diffs using your existing `gh` authentication.
- Add `--web` to search Brave and read public HTML pages through your AMOS
  OAuth session. AMOS meters searches and keeps the Brave key server-side.
  To use Brave directly, change `brave.backend` to `"direct"` in your profile
  copy and supply `BRAVE_SEARCH_API_KEY` or authenticated AWS CLI access to
  the configured Secrets Manager entry.
- Ask the model to read a project PDF, DOCX, Markdown, or plain-text file.
  For PDFs, ranges are page numbers. Pages without extractable text fall
  back to OCR one page at a time. For DOCX, ranges are paragraph numbers.

## AMOS and Nuvola MCP

Signed-in servers are available for automatic tool discovery in
interactive sessions. Ask for the outcome in plain language. The harness
contacts a server when the model looks up tools for the task. AMOS supplies
task-matched operations and applies its permission and approval checks.
Other servers supply their tool list and enforce their own permissions.
To limit an expert in a custom profile, for example, set
`"agents": {"coding": {"mcp_effects": ["read"]}}`.

Run `/mcp login amos` or `/mcp login nuvola` once per connection when
authorization is needed, then complete browser sign-in. Use these commands
when you want to manage tools explicitly:

- `/mcp tools SERVER` lists what the server advertises.
- `/mcp allow SERVER TOOL [TOOL ...]` sets an exact tool list for the session.
- `/mcp auto SERVER` returns to automatic discovery.
- `/mcp off SERVER` disables the server for the saved session.

An explicit tool list can include operations that make changes. The server
still applies the selected account's permissions and approval rules.

The token carries the tenant and permissions. The CLI stores OAuth tokens
in private files under `${XDG_STATE_HOME:-~/.local/state}/coding-harness`
and refreshes them when the issuer returns a refresh token. To use an
existing token, set `AMOS_ACCESS_TOKEN` or `NUVOLA_ACCESS_TOKEN`.

For one-shot tasks, add `--mcp SERVER` to make that server available.
The standalone `--login-mcp SERVER` and `--list-mcp SERVER` commands also work.
To add another Streamable HTTP MCP server, copy `providers.json` and add
its URL and token environment variable to `mcp`. Automatic discovery ranks advertised tools for the request. Optional
`read_tools` and `read_actions` help classify tools for a read-only expert.
Pass the copy with `--profiles`.

## Long missions, live guidance and advice

While the orchestrator follows a detached job, keep using the same conversation. You can ask an unrelated question, follow up on the answer, check a worker’s progress, or ask the orchestrator to pass it an instruction. The model receives current job records with your message. It can answer immediately or tell you what it needs to check before using workspace tools. AMOS saves the original task and its job IDs across restarts. When the worker finishes, the orchestrator resumes that task after the current exchange and gives you time to finish any draft at the prompt.

In a saved conversation, use `/jobs mission local amos TASK` for the Windows Qwen or `/jobs mission hosted nuvola TASK` for the hosted Qwen. Substitute a configured specialist and a scoped objective. The default limit is 180 model steps. Set `--mission-turns N` at startup to choose 1–1000. Jobs retain the selected provider and workspace, run in the existing single-worker queue and save evidence at tool boundaries. Long-mission workers can use checkpoint_mission to retain a cumulative progress summary and next step through context trimming and resume. A model timeout or exhausted budget can leave a partial result. Use `/jobs ID` to inspect it and `/jobs resume ID` to continue. For an editable offline coding workflow use `amos-coding-agent coding start --repo PATH --provider amos-local --max-turns 180 --task TASK`. That limit applies to each of its three stages.

Use `/jobs steer ID TEXT` or `/jobs cancel ID` while a worker is queued or waiting for inference. The worker discards an interrupted model reply, applies the correction to its saved request and checks completed tool evidence before continuing. A correction during a tool call waits for its result. A stop during a write can leave the outcome uncertain. Check the recorded operation before retrying. At the idle prompt `/stop` or Ctrl+C targets the only active job. While waiting on a specific job, `/steer TEXT` or `/stop` targets that job. A foreground request still accepts its own corrections and Ctrl+C. For a machine-readable coding job use `amos-coding-agent coding steer ID "TEXT"` or `coding cancel ID`.

The orchestrator can consult a frontier model when the evidence leaves a specific question open. Select `/coach sol` for the signed-in Codex CLI or `/coach opus` for AWS Bedrock using the current AWS credentials and region. Each consultation displays the exact four-field brief for approval. Qwen owns the next check. Select `/coach off` to disable it. The coach starts off and is available in interactive, non-private orchestrator turns.

Use `/skills` to find the bundled guides for mission replacement, support and ticket handoffs, prospect suppression, reconciliation, account switches, quote PDFs and sourced training packets. The mission preview reads the current AMOS inventory. A list at the platform limit of 100 cannot establish completeness.


## Omarchy cockpit

With the AMOS Desktop binary and the `amos-coding-agent` launcher installed, run
`python3 omarchy/install.py` from this checkout inside Omarchy. It uses the existing
user-level `amosd` service and adds the AMOS widget to the bar. Click to see
active jobs and decisions or to continue in the terminal. Right-click to open AMOS Desktop.
The installer binds Super+Alt+A when that shortcut is available. The widget shows
a stale supervisor as offline and reads the owner's private status file.
