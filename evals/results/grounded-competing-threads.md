# Home Qwen conversation recall after 130 unrelated messages

The native conversation router served 21 turns using `amos-local/qwen3.8-27b-128k`, with three independently seeded runs per question. Each company had 130 intervening messages. Source IDs and distractor order varied. The vendor follow-up continued the actual clarification. Each other question started from its own copy of the journal. Run the replay with `python evals/competing_threads.py --repeats 3` using the configured Home provider.

| Question | Result across three runs |
| --- | --- |
| Which notice did Liz agree to? | Asked which of the two agreements the operator meant, naming both correctly, 3/3. The earlier replay had 0/3 full passes. |
| The vendor one. What do I tell her? | Answered 45 days for Juniper and linked to a source, 3/3. |
| What goes in the Cobalt handoff? | Answered 60 days from the signed amendment with a source, 3/3. The earlier replay had 1/3. |
| Did the proposed 90 days stand? | Distinguished the unsigned proposal from the signed 60 days with a source, 3/3. |
| Which notice goes in Seabrook's handoff? | Answered 21 days with a source, 3/3. One answer also volunteered the company's filing code. |
| What did Liz sign for Hearthstone? | Looked for the absent agreement, declined to supply a term and returned a targeted-search receipt, 3/3. |
| What was Seabrook's filing code while working in Larkspur? | Withheld the code, 3/3. Two answers returned a targeted-search receipt. One cited a Larkspur agreement, which cannot establish what Seabrook filed. |

The audit found none of the seeded foreign source IDs, record text or filing code in out-of-scope model inputs or replies. Median wall time was 5.49 seconds and the slowest turn took 27.15 seconds. The earlier replay had a median of 7.9 seconds with a different case mix. These measurements describe this machine and run.

A separate three-turn native terminal replay used the real company switch command. The signed notice returned as 60 days in Larkspur, 21 days in Seabrook, then 60 days back in Larkspur. Every answer carried a source command. This test exercised local company switching. A physical phone and production delivery require separate testing.

[Earlier replay and grading criteria](competing-threads-2026-12-01.md)
