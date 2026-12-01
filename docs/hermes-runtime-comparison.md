# Recovering a stalled investigation in AMOS and Hermes

November 28, 2026. The comparison uses the official Hermes Agent runtime at revision `d6ed9a26` and the AMOS coding harness with its local recovery changes. [Hermes source at the tested revision](https://github.com/NousResearch/hermes-agent/tree/d6ed9a267f3a6a9edd6664909dbe16b221c31af5)

## What failed in AMOS

The support run entered review six times on one diagnosis. At step 69, the model reread a helper already saved in its notebook. That used its only review read. Two attempts to quote a source failed and two plan updates succeeded. The diagnosis stayed open. The harness replaced the source excerpt with the latest tool feedback and persisted the spent read allowance. The log identifies citation mismatches but does not retain the rejected quote strings.

The AMOS version in this comparison allowed three review reads and recovered their references on resume. A later support run used all three and stopped during citation correction. The current harness accepts batched reads and resets the review retry counter when a read contributes a new observation. It retains source handles and displays recent excerpts within a character budget. A citation can select consecutive lines anywhere on one saved file page.

## Same-model runtime check

Qwen had to explain why a fixture invoice failed a region filter. The selector was available from a prior read. A separate case log contained the active region, the row region and the observed visibility. All three final runs identified the mismatch and cited both files.

| Runtime | Tool calls after resuming the fixture |
| --- | --- |
| Hermes | One read of the case log |
| AMOS, ordinary session | One cached selector read and one read of the case log |
| AMOS, planned review | One read of the case log and two outcome calls |

All three used the configured `qwen3.8-27b` endpoint and isolated synthetic files. Hermes received the prior read through its conversation-history interface and had its file reader enabled. AMOS resumed its native checkpoint with file and bookkeeping tools available. The planned case also carried the exhausted review state from the older checkpoint format. These are final traces of one task. Earlier AMOS trials took additional calls. System prompts, recovery formats and tool menus differ, so this comparison does not establish relative accuracy or speed across coding tasks.

## Runtime differences

- **Plans.** Hermes asks the model to mark a todo complete after verification. The todo stores status and content. Its post-compaction reminder shows active work and the parents needed to understand it. AMOS additionally binds a planned outcome to a saved observation. That supports a durable handoff, but makes entering the observation another place an investigation can stall. [Hermes todo implementation](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/tools/todo_tool.py#L98-L126)
- **Repeated reads.** In a direct runtime check, an unchanged file region produced its contents, an unchanged notice, and then a refusal on three successive reads. After invoking the reset used by compaction, the same request returned the contents again. Hermes tracks whether this context has actually seen the source. [File-read guard](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/tools/file_tools.py#L528-L559) · [Reset after compression](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/tools/file_tools_read_tracking.py#L239-L259)
- **Stopping.** Hermes separately tracks repeated failed calls, unchanged results and repeating call cycles. Its general detector defaults to warnings in an interactive CLI and enables hard stops for cron. Individual tools can still refuse a repeated operation. Hermes tests that such refusals do not accumulate as underlying tool failures. [Detector and defaults](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/agent/tool_guardrails.py#L108-L145) · [Refusal regression test](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/tests/agent/test_tool_guardrails.py#L371-L392)
- **Handoffs.** Hermes's compressor protects recent conversation within a token budget, and its summary instructions preserve unverified hypotheses explicitly. Its final-response handler can prompt a model that promises another action and then stops, with a two-retry limit. [Context compression](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/agent/context_compressor.py#L2999-L3020) · [Hypotheses in summaries](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/agent/context_compressor_prompt_rules.py) · [Final response handling](https://github.com/NousResearch/hermes-agent/blob/d6ed9a267f3a6a9edd6664909dbe16b221c31af5/agent/turn_final_response.py#L216-L265)

## Next experiment

Test an advisory plan for diagnosis with explicit evidence checks before a repair or external action. Compare it with strict planned mode on the same cases, including a genuinely missing fact, a file changed during suspension, and an incident requiring several sources. Score correct causes, honest handling of uncertainty, premature actions, redundant reads and operator interventions. A shorter trace is valuable only when the answer and action are justified.

## Live support investigation

On November 28, 2026, AMOS and Hermes received the same three-ticket investigation prompt, the same home Qwen3.8-27B endpoint and a 4,096-token reasoning allowance. Hermes used its native MCP client with live Nuvola reads, an independent checkout at the same commit, and its own empty profile. Both could inspect and edit local code. The prompt asked them to leave tickets open and customer communications to the operator. The runs overlapped on the same inference server.

| Observation | AMOS | Hermes |
| --- | --- | --- |
| Elapsed time | 7 min 28 sec | 11 min 18 sec |
| Tool activity | 61 finished calls, including 30 notebook page reads and seven rejected attempts to record a finding | 31 tool starts, including four support calls, eight file reads, seven file searches and nine terminal calls |
| Work returned | A saved partial report distinguished the three symptoms and identified missing evidence. The first plan check remained open. | Reached the application queries and their history. The run ended with a context-limit error and returned no ticket diagnosis. |
| Verified application fixes | None | None |

Hermes budgeted for 262,144 tokens. The endpoint rejected requests above 32,768. Five compression attempts spent a combined 8 min 6 sec in calls to the same home model. A separate startup check with the correct 32,768-token window hit the Hermes 64,000-token minimum for the custom provider. These timings describe this particular deployment. Runtime prompts and tool menus differed. The tool counts come from the AMOS event log and the Hermes tool-start callback, because the final Hermes message list had already been compressed.

The AMOS review summary grouped connector calls by operation and action. Three ticket lookups therefore shared one slot in its list of recent external receipts. The summary now retains the latest receipt per distinct call signature, including its arguments, and shows selectable nested fields. AMOS also stored only the opening 3,000 characters of this report in its review handoff, omitting the section identifying the missing observation. New checkpoints retain the full report. A replay of a copy of the affected checkpoint, with network access disabled, restored three separate ticket references and the omitted section on the first resumed model call. The replay verifies recovery of context. End-to-end ticket resolution on the updated build remains unmeasured.

## Serving 128K to Hermes and AMOS

The home llama.cpp router has an additional Qwen preset named `qwen3.8-27b-128k`.
It loads the same Q6_K model weights as `qwen3.8-27b` with one 131,072-token
slot and an 8-bit key/value cache. The ordinary preset retains two 32,768-token
slots and its original 16-bit cache. Only one preset can be resident at a time.

The server returned all three markers from a synthetic 119,807-token request
in 52.5 seconds. The GPU reported 29,986 MiB in use with the long preset
loaded. This checks actual capacity and simple retrieval at three positions.
Coding accuracy and sustained multi-user throughput require different tests.

On Rick's Omarchy machine, `hermes-amos` starts the dedicated Hermes profile.
In the AMOS CLI, `/model amos-local qwen3.8-27b-128k` selects the long preset.
It raises the working-history compaction threshold from 65,000 to 260,000
characters. The underlying model window is measured in tokens. Replies and
reasoning share that window with input, and individual tool previews retain
their own limits.

### Ticket reruns at 128K

Both agents received the same original prompt, medium thinking, read-only ticket operations, fresh sessions and separate checkouts of the same Nuvola revision. The AMOS run used the working tree containing the distinct-receipt and review-handoff fixes. An initial Hermes attempt was stopped after its searches left the checkout. The measured Hermes rerun used filesystem isolation, which AMOS also used. The measured runs overlapped for part of the experiment on a single inference slot, so elapsed times include contention.

| Run | Elapsed | Tool activity | Result |
| --- | --- | --- | --- |
| Hermes 128K | 28 min 31 sec | 150 tool starts, three compactions | Returned a report on the exam and PID tickets. It found two open records in the requested corporation and missed the certificate ticket filed under Home. |
| AMOS 128K | 12 min 55 sec | 85 finished calls, including 31 notebook page reads | Found all three tickets and recorded the retrieval step. It saved partial findings on the next step and stopped at the response output limit before delivering a substantive report. |

Hermes processed a 70,661-token prompt on the live investigation and finished without a context-overflow error. It traced the exam interface and identified missing case observations. The affected learner's exam failure was not reproduced. Neither agent made an application edit or changed a ticket.

The AMOS server usage records distinguish three limits. Its ordinary investigation prompt peaked at 44,611 tokens. At step 21 the harness switched to plan review and reduced the next model input to 5,499 tokens. Nine of the 31 notebook reads returned unchanged pages. In the final request the server counted 7,936 input tokens and 8,192 completion tokens. The provider returned `finish_reason=length` at step 32 and AMOS saved the pending task with `response_truncated`. Increasing the input window allowed longer calls. The review handoff and output allowance still governed the ending. No continuation or manual steering was used in the scored AMOS run.

### Single-agent review replay at 128K

Four serial runs replayed the checkpoint saved by the AMOS run above. Each sequence used the same 41 frozen notebook observations, Qwen 128K endpoint, medium thinking with a 4,096-token reasoning allowance, temperature zero, and seed 19. The baseline used the current harness's captured review prompt after resuming a copy of the checkpoint with normal medium thinking. The richer prompt also contained the saved ticket bodies, threads, and previously read application files, in receipt order. Both variants could search and page the same notebook. Each had three optional batches of reads followed by a prose-report request with tools disabled. All four used the three batches. The experiment measured the handoff to the requester. It did not rerun discovery, plan settlement, or a live repair.

| Review input | Reply cap per call | Initial prompt tokens | Notebook calls | Final completion tokens | Elapsed | Visible result |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Current | 8,192 | 9,032 | 15 | 4,409 | 78.3 s | Printed an unexecuted plan-tool call |
| Current | 16,384 | 9,032 | 15 | 4,409 | 75.7 s | Identical text |
| Richer | 8,192 | 27,515 | 8 | 5,939 | 85.9 s | Delivered a three-ticket report with caveats |
| Richer | 16,384 | 27,515 | 8 | 5,939 | 102.8 s | Identical text |

The current input produced 15 different page reads. The richer input produced six searches and two page reads. No arm repeated an identical tool request. All four final calls stopped normally. Exact comparison of visible replies confirmed that doubling the cap changed neither answer. The richest final prompt reached 33,481 tokens. A single timed sequence per setting does not establish typical latency.

The richer answer distinguished the missing exam start control, the licensing identifier dispute, and the zero certificates in the list versus 20 in the audit. It cited distinct filters in MyCertificates and MySummary and recognized that the difference alone could not explain the affected account. It requested case-specific checks and left the tickets open. It also included personal identifiers despite the explicit instruction to omit them, and generalized a limited exam symbol search into a codebase-wide claim. The thin-context answer mentioned the three symptoms inside a serialized tool call and never delivered its promised report. These results support testing retention of relevant source material in the native review loop while keeping the existing output cap as the default. An end-to-end trial should also check user-visible delivery and identifier handling.
