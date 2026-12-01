import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import company_brain
from session import Notes


class Phase3CompanyBrainTest(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self._env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)})
        self._env.start()
        self.brain = company_brain.CompanyBrain(self.root / "brain.sqlite3")

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def test_fts5_scoped_memories_and_lifted_notes_cap(self):
        self.brain.add_memory("company:nuvola", "Nuvola uses Stripe webhook v2 for academy billing.", title="Billing", tags=["stripe", "nuvola"])
        self.brain.add_memory("company:smilewise", "SmileWise BAA v1.1 signed with dental group.", title="Compliance", tags=["baa"])

        hits = self.brain.search_memories("Stripe billing", scope="company:nuvola")
        self.assertEqual(len(hits), 1)
        self.assertIn("Stripe webhook", hits[0]["body"])
        self.assertEqual(self.brain.search_memories("Stripe", scope="company:smilewise"), [])

        # Notes cap lifted beyond 10 (now 50 x 500 chars).
        notes = Notes(self.root / "prefs.json")
        for idx in range(15):
            notes.edit(note=f"Preference {idx}: " + "x" * 320)
        self.assertEqual(len(notes.read()), 15)

    def test_initiatives_and_decision_inbox_priority_and_resolution(self):
        init_id = self.brain.create_initiative(
            "Launch Nuvola cohort Q2", tenant_id="tenant-nuvola", company_name="Nuvola Academy",
            priority="high", next_action="Verify payment webhook", energy_budget=50,
        )
        updated = self.brain.update_initiative(init_id, add_energy_spent=12, link_job="abc123def456")
        self.assertEqual(updated["energy_spent"], 12)
        self.assertEqual(updated["linked_jobs"], ["abc123def456"])

        urgent_id = self.brain.enqueue_decision(
            source="coding-worker", kind="approval", priority="urgent",
            title="Approve migration PR", detail="Adds tenant index", tenant_id="tenant-nuvola",
        )
        normal_id = self.brain.enqueue_decision(
            source="amosd", kind="digest", priority="digest",
            title="Weekly metrics ready", tenant_id="tenant-smilewise",
        )
        inbox = self.brain.list_inbox(status="open")
        self.assertEqual([i["id"] for i in inbox], [urgent_id, normal_id])

        self.brain.resolve_decision(urgent_id, "Approved to merge")
        remaining = self.brain.list_inbox(status="open")
        self.assertEqual([i["id"] for i in remaining], [normal_id])

    def test_signed_offline_company_cache_ttl_and_read_only_boundary(self):
        # Rejects out-of-bounds TTL (< 15m or > 24h) matching OFFLINE-COMPANY-CACHE.md.
        with self.assertRaises(ValueError):
            self.brain.store_company_cache(
                tenant_id="t1", company_name="AMOS Labs", user_id="u1", role="owner",
                scopes=["data:read"], snapshot={"summary": "ok"}, issued_at=1000.0, expires_at=1100.0,
            )
        with self.assertRaises(ValueError):
            self.brain.store_company_cache(
                tenant_id="t1", company_name="AMOS Labs", user_id="u1", role="owner",
                scopes=["data:read"], snapshot={"summary": "ok"}, issued_at=1000.0, expires_at=1000.0 + 30 * 3600,
            )

        self.brain.store_company_cache(
            tenant_id="t1", company_name="AMOS Labs", user_id="u1", role="owner",
            scopes=["app:read", "data:read"], snapshot={"open_missions": 3},
            issued_at=1000.0, expires_at=1000.0 + 14400.0, cache_id="cache-1", verified_signature=True, now=1000.0,
        )
        # Rejects far-future issued_at bypassing 24h expiry bound.
        with self.assertRaises(ValueError):
            self.brain.store_company_cache(
                tenant_id="t2", company_name="Future Co", user_id="u1", role="owner",
                scopes=["data:read"], snapshot={}, issued_at=999999.0, expires_at=999999.0 + 3600.0, now=1000.0,
            )
        # Inbox deduplication prevents duplicate open alerts for the same (source, kind, ref_id).
        first = self.brain.enqueue_decision(source="amosd:job_watchdog", kind="blocked", title="Worker stuck", ref_id="job1")
        second = self.brain.enqueue_decision(source="amosd:job_watchdog", kind="blocked", title="Worker stuck", ref_id="job1")
        self.assertEqual(first, second)
        valid = self.brain.get_company_cache("t1", now=2000.0)
        self.assertIsNotNone(valid)
        self.assertTrue(valid["read_only"])
        self.assertFalse(valid["approval_authority"])
        self.assertTrue(valid["verified_signature"])
        self.assertEqual(valid["snapshot"]["open_missions"], 3)

        # Expiry is the offline revocation boundary.
        self.assertIsNone(self.brain.get_company_cache("t1", now=20000.0))

        brief_text = self.brain.format_brief(now=2000.0)
        self.assertIn("AMOS Labs (t1)", brief_text)
        self.assertIn("signed read-only", brief_text)

    def test_organism_canonical_trace_export(self):
        trace_file = self.root / "traces.jsonl"
        rec = company_brain.export_organism_trace(
            episode_id="ep-001", tenant_id="t1", role="coding",
            provider="amos-local", model="qwen3.8-27b-128k",
            task="Fix retry logic", energy_spent=7,
            verifier_outcome="passed", checks=[{"command": "unittest", "status": "passed"}],
            artifacts=["patch.diff"], path=trace_file,
        )
        lines = trace_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        loaded = json.loads(lines[0])
        self.assertEqual(loaded["schema_version"], company_brain.SCHEMA_VERSION)
        self.assertEqual(loaded["episode_id"], rec["episode_id"])
        self.assertEqual(loaded["verifier_outcome"], "passed")
        self.assertEqual(loaded["energy_spent"], 7)


if __name__ == "__main__":
    unittest.main()
