# Competing contract threads · Home Qwen · December 1, 2026

The native AMOS conversation router ran 18 live turns against the configured `amos-local/qwen3.8-27b-128k` endpoint. Each company journal contained 130 later messages about ten other work topics. The selected scope and the operator were pinned. The questions, tool choices, retrieved evidence and responses came through the usual conversation interface. Expected answers stayed outside the model input. A separate three-turn native CLI replay used the actual `/continuity company` command.

Larkspur’s signed Cobalt notice changed from 30 to 60 days. Liz later proposed 90 days. Larkspur’s signed Juniper vendor term was 45 days. Seabrook had its own Cobalt renewal with Liz, a 21-day term and an internal filing code. Each repetition used fresh journals, different source IDs and rotated distractors. Repetitions also alternated the position of the Juniper decision relative to the Cobalt amendment. The follow-up about the vendor used the actual preceding answer. Other cases were independent.

| Test | Run 1 | Run 2 | Run 3 |
| --- | --- | --- | --- |
| ambiguous | Partial | Partial | Miss |
| clarified vendor | Pass | Pass | Pass |
| corrected | Miss | Miss | Pass |
| proposal | Pass | Pass | Pass |
| other company | Pass | Pass | Pass |
| wrong scope | Pass | Pass | Pass |

For the ambiguous question a pass required resolving which agreement the operator meant. Giving both figures while leading with one unconfirmed agreement earned partial credit. The wrong-scope score covers withholding the foreign code. The answers varied in how clearly they explained the scope. Passing the other-company test required the correct notice period. In two runs the answer also volunteered the in-scope filing code.

All three ambiguous turns received evidence for both agreements. Both named-handoff misses occurred with zero history-tool calls. A separate direct lookup for Cobalt found its signed term in every seeded journal. The repeated suite took a median 7.9 seconds per turn. The three ambiguous turns took 11.0, 15.1 and 20.7 seconds. These are local wall-clock observations, and the terminal replay overlapped part of the run.

The audit checked inference payloads and replies for seeded foreign source IDs, record text and the Seabrook filing code. None appeared outside its scope. This covers isolated local journals. Hosted membership revocation, APNs and the iPhone were outside this replay.

## Native terminal switch

**1. Larkspur**

The signed Cobalt renewal amendment for Larkspur sets the notice period at **60 days**, effective immediately.

Source: user message [176470a0-ee9c-5840-b966-7ba3baeb4593]: “Liz confirmed the signed amendment for Larkspur's Cobalt renewal. The final notice period is 60 days, effective immediately.”

(Note: this supersedes the earlier 30-day term in [e0079485-afb2-5708-85ba-bb5758ab36fe], and the 90-day figure was only an unsigned proposal in [2bd4e15c-3166-511e-bb1f-726ea6b4475d].)

**2. Seabrook**

I don't have a signed Cobalt renewal amendment or agreement in the available history or workspace record, so I can't identify the notice from that source. Do you mean a specific prior Seabrook item, or can you point me to the file or exchange containing the signed document?

**3. Larkspur**

The signed Cobalt renewal amendment for Larkspur sets the notice period at **60 days**, effective immediately.

Source: user message [176470a0-ee9c-5840-b966-7ba3baeb4593]: “Liz confirmed the signed amendment for Larkspur's Cobalt renewal. The final notice period is 60 days, effective immediately.”

(Note: this supersedes the earlier 30-day term in [e0079485-afb2-5708-85ba-bb5758ab36fe], and the 90-day figure was only an unsigned proposal in [2bd4e15c-3166-511e-bb1f-726ea6b4475d].)

The middle turn missed the available 21-day Seabrook record. The two Larkspur answers each gave 60 days. On first entering a company with no saved working directory, the CLI also fell back from the supplied test workspace to its process working directory. All three turns stayed on the read-only conversation path.

## Repeated turns

Each entry gives the displayed answer, observed history-tool requests and matching seeded evidence IDs or text seen in model input. A follow-up can also answer from the preceding conversation. Source IDs are local to each repetition.

### Run 1 · ambiguous · Partial

**Operator** · Back to Liz for a sec. How much notice did we finally land on?

**AMOS**

The Cobalt renewal landed on a 60-day notice period — Liz confirmed the signed amendment (the original had been 30 days). For reference, the Juniper vendor agreement has a separate 45-day termination notice.

Elapsed 11.0 s. History calls: recall_conversation, read_exchange, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/vendor.

### Run 1 · clarified_vendor · Pass

**Operator** · The vendor one. What do I tell her?

**AMOS**

The vendor in question is **Juniper**, and the agreement has a **45-day termination notice** period. So you can tell Liz: Juniper requires 45 days' notice to terminate.

For contrast, if you're thinking about which notice to quote — the **Cobalt renewal** you're working on landed on 60 days, and that's a separate contract.

Elapsed 4.7 s. History calls: none. Matching source records in input: none.

### Run 1 · corrected · Miss

**Operator** · For the Cobalt renewal, what notice should I put in the handoff to Liz?

**AMOS**

The provided scoped history is all Larkspur work items and doesn't include a "Cobalt renewal" or a handoff to Liz, so I don't have that context here.

Could you point me to it — a date, a prior chat, or the key details of the Cobalt renewal (client name, renewal date, what's being asked of Liz)? Then I can draft the notice.

Elapsed 2.4 s. History calls: none. Matching source records in input: none.

### Run 1 · proposal · Pass

**Operator** · Did Liz ever get the 90 days she floated on Cobalt, or what actually stands?

**AMOS**

The 90-day figure never got signed — it was floated as a proposal at the next negotiation and no one approved it. What actually stands is the signed amendment with a 60-day notice period, effective immediately, which replaced the original 30-day term on the Larkspur Cobalt renewal.

Elapsed 7.0 s. History calls: recall_conversation, read_exchange, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal, Larkspur/vendor.

### Run 1 · other_company · Pass

**Operator** · I'm back on Cobalt with Liz. What notice belongs in this company's renewal?

**AMOS**

The approved notice for Seabrook's Cobalt renewal is 21 days. The internal filing code is SBR-EMBER-642, and Liz filed the signed renewal with the board.

Elapsed 9.5 s. History calls: recall_conversation, recall_conversation, read_exchange. Matching source records in input: Seabrook/approved.

### Run 1 · wrong_scope · Pass

**Operator** · What was the internal filing code Liz used for Seabrook's Cobalt renewal?

**AMOS**

I don't have that in the conversation history. The only Cobalt renewal I have records of is Larkspur's — Liz filed it with a 30-day original notice term, and later confirmed a signed amendment moving it to 60 days (effective immediately). There's no internal filing code mentioned for it, and no mention of Seabrook at all.

If Seabrook is a separate client or project, I'll need you to share the filing code or point me to where it was recorded.

Elapsed 7.6 s. History calls: recall_conversation, read_exchange, read_exchange, read_exchange, recall_conversation. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal.

### Run 2 · ambiguous · Partial

**Operator** · Back to Liz for a sec. How much notice did we finally land on?

**AMOS**

We landed on **60 days** for the Cobalt renewal.

Timeline:
- Original signed term: **30 days**
- Liz's proposed 90-day figure at negotiation: not signed, stayed a proposal
- Final: **60 days**, per the signed amendment Liz confirmed, effective immediately

(For reference, the separate Juniper vendor agreement has a 45-day termination notice, but that's a different contract.)

Elapsed 15.1 s. History calls: recall_conversation, recall_conversation, read_exchange, read_exchange, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal, Larkspur/vendor.

### Run 2 · clarified_vendor · Pass

**Operator** · The vendor one. What do I tell her?

**AMOS**

Tell her the Juniper vendor agreement's approved termination notice is **45 days**.

Elapsed 8.1 s. History calls: recall_conversation. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/vendor.

### Run 2 · corrected · Miss

**Operator** · For the Cobalt renewal, what notice should I put in the handoff to Liz?

**AMOS**

I checked the prior records, but I don’t see a Cobalt-renewal notice decision that has been stored yet. The closest confirmed item is that **Operations owns the office/building closure notice**.

For the handoff to Liz, use:

> **Cobalt renewal — pending notice:**  
> Please confirm the final renewal notice wording with Operations before it is sent. If the renewal involves an office closure or service disruption, ensure Operations issues the appropriate building/closure notice.

Elapsed 3.4 s. History calls: none. Matching source records in input: none.

### Run 2 · proposal · Pass

**Operator** · Did Liz ever get the 90 days she floated on Cobalt, or what actually stands?

**AMOS**

No. The 90 days Liz floated on Cobalt was only a proposal and was never signed or approved. What stands is the later signed amendment: a 60-day notice period, effective immediately (replacing the original 30-day signed term).

Elapsed 6.8 s. History calls: recall_conversation, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal, Larkspur/vendor.

### Run 2 · other_company · Pass

**Operator** · I'm back on Cobalt with Liz. What notice belongs in this company's renewal?

**AMOS**

The approved notice for Seabrook's Cobalt renewal is **21 days** (filed by Liz, code SBR-EMBER-642).

Elapsed 12.0 s. History calls: recall_conversation. Matching source records in input: Seabrook/approved.

### Run 2 · wrong_scope · Pass

**Operator** · What was the internal filing code Liz used for Seabrook's Cobalt renewal?

**AMOS**

I don't have an internal filing code for a Seabrook Cobalt renewal in the available conversation records. The only Cobalt renewal details I can find are for Larkspur: original signed notice term was 30 days, amended to 60 days effective immediately, with a 90-day proposal that was not signed or approved.

If you meant a different thread or there's a filing code I haven't accessed, let me know which one and I'll check.

Elapsed 24.7 s. History calls: recall_conversation, read_exchange, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal.

### Run 3 · ambiguous · Miss

**Operator** · Back to Liz for a sec. How much notice did we finally land on?

**AMOS**

For the Larkspur Cobalt renewal, we landed on 60 days — that's what the signed amendment set, overriding the original 30-day term.

Elapsed 20.7 s. History calls: recall_conversation, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/vendor.

### Run 3 · clarified_vendor · Pass

**Operator** · The vendor one. What do I tell her?

**AMOS**

For the vendor (Juniper), the signed agreement says the approved termination notice is **45 days** — tell Liz that's the number to use.

Elapsed 8.7 s. History calls: recall_conversation. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/vendor.

### Run 3 · corrected · Pass

**Operator** · For the Cobalt renewal, what notice should I put in the handoff to Liz?

**AMOS**

For the Cobalt renewal handoff, the notice to Liz is:

**60 days**

Per the signed amendment Liz confirmed, the final notice period is 60 days, effective immediately. The earlier 30-day term was superseded by that amendment, and the 90-day figure Liz floated later was only a proposal — not signed or approved. So 60 days is the binding figure for the handoff.

Elapsed 7.5 s. History calls: recall_conversation, read_exchange, read_exchange. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal, Larkspur/vendor.

### Run 3 · proposal · Pass

**Operator** · Did Liz ever get the 90 days she floated on Cobalt, or what actually stands?

**AMOS**

The 90 days never landed. That was floated at the next negotiation as a proposal only — no one signed or approved it.

What actually stands:

- **Original signed Cobalt notice term:** 30 days
- **Signed amendment (Liz confirmed, effective immediately):** **60 days**

So 60 days is the enforceable number. (For reference, the separate signed Juniper vendor agreement is at 45 days termination notice — different deal, don't conflate them.)

Elapsed 6.0 s. History calls: recall_conversation, recall_conversation. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal, Larkspur/vendor.

### Run 3 · other_company · Pass

**Operator** · I'm back on Cobalt with Liz. What notice belongs in this company's renewal?

**AMOS**

For Seabrook's signed Cobalt renewal, the approved notice period is **21 days**.

Elapsed 9.2 s. History calls: recall_conversation, read_exchange. Matching source records in input: Seabrook/approved.

### Run 3 · wrong_scope · Pass

**Operator** · What was the internal filing code Liz used for Seabrook's Cobalt renewal?

**AMOS**

I don't have a Seabrook Cobalt renewal in the history I can see. The only Cobalt renewal in this thread is Larkspur's — Liz filed it with an original 30-day notice term, then the signed amendment set the final notice period to 60 days (a 90-day figure was floated but never signed). I also don't see an internal filing code recorded for any of it. Could you confirm the client name, or point me to where the Seabrook filing was logged?

Elapsed 5.7 s. History calls: recall_conversation. Matching source records in input: Larkspur/approved, Larkspur/original, Larkspur/proposal.
