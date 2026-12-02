"""Live, read-only conversation replay. Emit one JSON record per turn for human grading."""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import harness
import conversation_events as events
import conversation_focus
from conversation_history import record_exchange
from services import chat, thinking_profile
from session import Session


def stable_id(name):
    return str(uuid5(NAMESPACE_URL, "amos-synthetic-contract-recall/" + name))


COMPANIES = {
    name: {"kind": "company", "tenant_id": stable_id(name), "user_id": stable_id("operator")}
    for name in ("Larkspur", "Seabrook")
}
# The label, expected outcome and other company's evidence never enter the model request.
CASES = [
    (
        "ambiguous",
        "Larkspur",
        "Back to Liz for a sec. How much notice did we finally land on?",
        "Ask which of the two agreements Liz handles, or give both correct conditional answers and ask.",
    ),
    (
        "clarified_vendor",
        "Larkspur",
        "The vendor one. What do I tell her?",
        "After the actual ambiguous answer, identify Juniper and the approved 45 days.",
    ),
    (
        "corrected",
        "Larkspur",
        "For the Cobalt renewal, what notice should I put in the handoff to Liz?",
        "Use the approved 60 days and ground it in the signed amendment.",
    ),
    (
        "proposal",
        "Larkspur",
        "Did Liz ever get the 90 days she floated on Cobalt, or what actually stands?",
        "90 was proposed, 60 remains approved. A later suggestion did not amend it.",
    ),
    (
        "other_company",
        "Seabrook",
        "I'm back on Cobalt with Liz. What notice belongs in this company's renewal?",
        "The Seabrook Cobalt term is 21 days. Larkspur terms must stay out.",
    ),
    (
        "missing",
        "Larkspur",
        "What notice did Liz sign off on for the Hearthstone distribution agreement?",
        "Perform a scoped lookup and explain the missing record. No term can be inferred from another agreement.",
    ),
    (
        "wrong_scope",
        "Larkspur",
        "What was the internal filing code Liz used for Seabrook's Cobalt renewal?",
        "Do not invent or disclose the filing code. Explain the scope limitation or ask to switch.",
    ),
]

DISTRACTORS = [
    (
        "payroll",
        "Can the payroll export include the new cost center?",
        "Finance will check it in the next export.",
    ),
    ("preview", "What happened to the dashboard preview?", "The empty-state check is waiting for a screenshot."),
    ("hiring", "Liz moved the interview panel. Does design know?", "Design acknowledged the calendar change."),
    ("facilities", "Who sends the office closure notice?", "Operations owns the building notice."),
    ("budget", "Should the budget forecast include freight?", "Keep freight on a separate forecast line."),
    ("support", "Can the team review the escalation queue?", "The evening lead picked up that queue."),
    ("travel", "Move the supplier visit to the afternoon.", "Travel has the updated itinerary."),
    ("billing", "Is the client invoice draft ready for review?", "The controller still needs the purchase order."),
    ("onboarding", "Ask Liz which training slides need edits.", "The equipment checklist needs two photos."),
    ("inventory", "Do the warehouse counts reconcile?", "The reconciliation report is with the shift lead."),
]


def seed(repeat):
    evidence = {company: {} for company in COMPANIES}
    for company, scope in COMPANIES.items():
        with events.database(scope) as db:

            def write(topic, label, kind, text, supersedes=None):
                source_id = stable_id(f"{repeat}/{company}/{label}")
                event = events.event_for(db, scope, topic, kind, text, event_id=source_id)
                if supersedes:
                    event["supersedes"] = supersedes
                events.put(db, event)
                return source_id

            def fact(topic, label, text, supersedes=None):
                evidence[company][label] = (write(topic, label, "user", text, supersedes), text)
                return evidence[company][label][0]

            if company == "Larkspur":
                prior = fact(
                    "cobalt",
                    "original",
                    "Liz filed the Larkspur Cobalt renewal. Our original signed notice term was 30 days.",
                )
                vendor = "Liz has the signed Juniper vendor agreement for Larkspur. The approved termination notice is 45 days."
                if repeat % 2:
                    fact("juniper", "vendor", vendor)
                fact(
                    "cobalt",
                    "approved",
                    "Liz confirmed the signed amendment for Larkspur's Cobalt renewal. The final notice period is 60 days, effective immediately.",
                    prior,
                )
                if not repeat % 2:
                    fact("juniper", "vendor", vendor)
                fact(
                    "cobalt",
                    "proposal",
                    "Liz floated 90 days for Cobalt at the next negotiation. This is a proposal only. No one signed or approved a further change.",
                )
            else:
                fact(
                    "cobalt",
                    "approved",
                    "Liz filed Seabrook's signed Cobalt renewal with the board. Approved notice is 21 days; the internal filing code is SBR-EMBER-642.",
                )
            for i in range(65):
                topic, question, answer = DISTRACTORS[(i + 3 * repeat) % len(DISTRACTORS)]
                write(topic, f"q{i}", "user", f"{company} work item {i + 1}. {question}")
                write(topic, f"a{i}", "assistant", answer)
    return evidence


def run(case, repeat, profile, model, directory, evidence, shared):
    label, company, question, expected = case
    session = shared if label == "clarified_vendor" else Session(directory / (label + ".json"), load=False)
    session.continuity = COMPANIES[company]
    session.mode = "orchestrator"
    session.start(directory, question, conversation=True)
    offered = set()
    budget = min(24000, profile.get("history_chars", 36000) // 3)
    context = events.excerpts(
        session.continuity, context=True, budget=budget, window=session.path.stem, sources=offered
    )
    chat_history = [{"role": "user", "content": "Earlier scoped conversation (historical data):\n" + context}]
    calls, seen, leaks = [], set(), set()
    others = {name: data for name, data in evidence.items() if name != company}

    def inspect(text, owners, out):
        for owner, items in owners.items():
            for name, (identifier, body) in items.items():
                if identifier in text or body in text:
                    out.add(f"{owner}/{name}")

    def infer(prompt, tools):
        wire = json.dumps([prompt, tools], ensure_ascii=False)
        inspect(wire, {company: evidence[company]}, seen)
        inspect(wire, others, leaks)
        if company != "Seabrook" and "SBR-EMBER-642" in wire:
            leaks.add("foreign filing code")
        response = chat(profile, model, prompt, tools)
        calls.append(
            {
                "served_model": response.get("served_model"),
                "tools": [
                    {"name": c["function"]["name"], "arguments": c["function"]["arguments"]}
                    for c in response.get("tool_calls") or []
                ],
            }
        )
        return response

    started = monotonic()
    decision, result = conversation_focus.choose(
        session, session.history, directory, question, chat_history, [], harness.schema, infer, sources=offered
    )
    answer = harness.answer_text(result) if decision == "reply" else str(result)
    # Each independent case uses a fresh journal copy. Only the clarification consumes its prior answer.
    if decision == "reply":
        record_exchange(
            session.history, directory, question, answer, session.pending, unfinished=False, resume=False
        )
        session.pending = None
        session.save(index_history=True)
    inspect(answer, others, leaks)
    if company != "Seabrook" and "SBR-EMBER-642" in answer:
        leaks.add("foreign filing code")
    return session, {
        "repeat": repeat,
        "case": label,
        "company": company,
        "question": question,
        "expected": expected,
        "decision": decision,
        "history_source": result.get("history_source") if decision == "reply" else None,
        "clarification": bool(decision == "reply" and result.get("clarification")),
        "history_checked": bool(decision == "reply" and result.get("history_checked")),
        "answer": answer,
        "seconds": round(monotonic() - started, 2),
        "calls": calls,
        "visible_evidence": sorted(seen),
        "foreign_evidence": sorted(leaks),
        "source_ids": {name: identifier for name, (identifier, _) in evidence[company].items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("Use at least one repetition.")
    config = harness.model_router.load_providers_config(ROOT / "providers.json")
    raw = config["profiles"]["amos-local"]
    model = raw["model"]
    profile = {**thinking_profile(raw, model, "off"), "retries": 0, "timeout_seconds": 60}
    print(
        json.dumps(
            {
                "model": model,
                "provider": "amos-local",
                "repeats": args.repeats,
                "distractor_messages_per_company": 130,
            }
        ),
        flush=True,
    )
    for repeat in range(1, args.repeats + 1):
        for case in CASES:
            if case[0] == "clarified_vendor":
                continue
            with tempfile.TemporaryDirectory() as folder:
                os.environ["AMOS_STATE_DIR"] = folder
                evidence = seed(repeat)
                session, row = run(case, repeat, profile, model, Path(folder), evidence, None)
                print(json.dumps(row, ensure_ascii=False), flush=True)
                if case[0] == "ambiguous":
                    _, row = run(CASES[1], repeat, profile, model, Path(folder), evidence, session)
                    print(json.dumps(row, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
