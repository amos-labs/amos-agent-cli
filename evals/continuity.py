"""Replay labeled operator lookups against FTS and scoped context in a temporary journal."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import conversation_events as events


def evaluate():
    scope = {"kind": "personal"}
    other = {"kind": "company", "tenant_id": "other-tenant"}
    with events.database(scope) as db:

        def add(topic, text, prior=None):
            record = events.event_for(db, scope, topic, "assistant", text)
            if prior:
                record["supersedes"] = prior
            events.put(db, record)
            return record["event_id"]

        original = add("contract", "Contract notice period agreed at thirty days.")
        amended = add("contract", "The contract amendment changes notice to sixty days.", original)
        preview = add("preview", "The preview uses the seeded dashboard.")
        add("preview", "I expect the Nuvola tests will pass.")
        removed = add("preview", "Delete this abandoned meeting label marigold.")
        events.set_meta(
            db,
            "work",
            json.dumps({"worker_reports": [{"job_id": "nuvola", "checks": [{"exit_code": 1, "failures": 12}]}]}),
        )
    with events.database(other) as db:
        events.put(db, events.event_for(db, other, "contract", "assistant", "Unrelated cobalt contract"))
    events.forget(scope, removed)
    # Each case pairs the operator's words with the explicit scope or entity a front end resolved.
    cases = [
        ("What did we decide about the contract?", {"context": True}, amended, original),
        ("Where is the seeded dashboard?", {"query": "seeded", "topic": "preview"}, preview, ""),
        ("Did the Nuvola tests pass?", {"job_id": "nuvola"}, '"exit_code": 1', "expect"),
        ("Find the cobalt contract", {"query": "cobalt"}, "", "cobalt"),
        ("Find the abandoned marigold label", {"query": "marigold"}, "", "marigold"),
    ]
    results = []
    for question, filters, expected, excluded in cases:
        row = {"question": question}
        for strategy, options in (("full_text", {"query": question}), ("scoped", filters)):
            start = perf_counter()
            answer = events.excerpts(scope, **options)
            row[strategy] = {
                "correct": (not expected or expected in answer) and (not excluded or excluded not in answer),
                "retrieval_ms": round((perf_counter() - start) * 1000, 2),
            }
        results.append(row)
    return results


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        os.environ["AMOS_STATE_DIR"] = directory
        results = evaluate()
    print(json.dumps(results, indent=2))
    sys.exit(int(any(not row["scoped"]["correct"] for row in results)))
