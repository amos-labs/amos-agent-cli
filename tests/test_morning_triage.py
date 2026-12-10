"""Tests for live AMOS + Nuvola sync, daily wall-clock routine scheduling, and morning triage."""
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import amosd
import company_brain
import dag_runner
import morning_triage


class FakeMCP:
    def __init__(self, responses):
        self.responses = dict(responses)

    def call(self, name, arguments):
        value = self.responses[name]
        if isinstance(value, Exception):
            raise value
        return json.dumps({"structuredContent": value})


class TestMorningTriage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self._old_state = os.environ.get("AMOS_STATE_DIR")
        os.environ["AMOS_STATE_DIR"] = str(self.state_dir)
        self.addCleanup(self._restore_env)
        self.brain = company_brain.CompanyBrain(self.state_dir / "brain.sqlite3")
        self.dags = dag_runner.DAGStore(self.state_dir / "dags.sqlite3", brain=self.brain)

    def _restore_env(self):
        if self._old_state is None:
            os.environ.pop("AMOS_STATE_DIR", None)
        else:
            os.environ["AMOS_STATE_DIR"] = self._old_state

    def _fake_amos(self, *, pending_ops=None, decisions=None):
        return FakeMCP({
            "whoami": {
                "tenant_id": "tenant-amos",
                "tenant_slug": "amos-labs",
                "sub": "user-operator",
                "name": "Alex",
                "role": "owner",
                "scopes": ["data:read"],
                "companies": [
                    {"company": "Amos Labs", "slug": "amos-labs", "role": "owner", "current": True},
                    {"company": "Acme Academy", "slug": "acme-academy", "role": "admin", "current": False},
                ],
            },
            "list_pending_operations": {"pending_operations": pending_ops if pending_ops is not None else [
                {"id": "op-1", "verb": "delete_role", "review_summary": "Delete Role", "expires_at": "2026-12-04", "approval_url": "https://app.amoslabs.com/approvals/op-1"}
            ]},
            "list_mission_decisions": {"decisions": decisions if decisions is not None else [
                {"decision_id": "dec-1", "mission_name": "Platform A1", "plain_english_reason": "Needs 900 credits", "decision_url": "https://app.amoslabs.com/mission-decisions/dec-1"}
            ]},
            "list_briefings": {"briefings": [{"id": "b-1", "title": "$100M ARR Plan"}]},
            "list_records": {"records": [{"data": {"title": "Adira Concepts", "stage": "proposal", "amount": 22500, "mrr": 448}}]},
            "search_company_context": {"briefing": {"result": {"knowledge": {"company_records": {"records": 1328}, "documents": {"documents": 4}, "connections": {"providers": ["stripe"]}}}}},
            "resume_company": {
                "procedures": {
                    "status": "available",
                    "procedure_snapshot_sha256": "abc123sha256",
                    "procedures": [
                        {
                            "id": "gene:recover-reserved-tool-boundary",
                            "version": 1,
                            "guidance": "guide",
                            "statement": "Request the exact Run Contract boundary change before retrying.",
                        }
                    ],
                }
            },
        })

    def _fake_nuvola(self):
        return FakeMCP({
            "business_snapshot": {
                "generated_at": "2026-12-01T21:00:00Z",
                "headline": {
                    "mrr_cents": 2598091,
                    "prior_mrr_cents": 2598791,
                    "cash_this_month_cents": 1269340,
                    "cash_last_month_cents": 1766933,
                    "new_members_7d": 2,
                    "ended_members_7d": 20,
                    "involuntary_7d": 12,
                    "past_due": 67,
                    "overdue_count": 0,
                },
                "revenue_tracks": [{"track": "Classen memberships", "mrr_cents": 1775807, "detail": "2555 members"}],
            },
            "business_recommendations": {
                "recommendations": [
                    {"id": "R18", "report_week": "2026-11-30", "title": "Instrument iPhone Push for Dunning", "category": "operations"},
                    {"id": "R20", "report_week": "2026-11-30", "title": "Draft Dec 5 & Dec 16 Calendar Sends", "category": "marketing"},
                ]
            },
        })

    def test_sync_populates_caches_and_reconciles_platform_alerts(self):
        now = datetime(2026, 12, 1, 7, 35, 0).timestamp()
        res = morning_triage.sync_company_brain(
            self.brain,
            config={"routing": {"offline_mode": False}},
            amos_client=self._fake_amos(),
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            now=now,
        )
        self.assertTrue(res["amos_ok"])
        self.assertTrue(res["nuvola_ok"])
        self.assertEqual(set(res["cached_companies"]), {"Amos Labs", "Acme Academy"})
        self.assertEqual(self.brain.active_company(), "tenant-amos")
        amos_cached = self.brain.get_company_cache("tenant-amos", now=now)
        self.assertIsNotNone(amos_cached)
        self.assertEqual(amos_cached["snapshot"]["procedures"][0]["id"], "gene:recover-reserved-tool-boundary")
        sec = self.brain.get_company_cache("acme-academy", now=now)
        self.assertEqual(sec["snapshot"]["headline"]["mrr_usd"], 25980.91)
        open_inbox = self.brain.list_inbox(status="open")
        refs = {i["ref_id"] for i in open_inbox}
        self.assertIn("approval:op-1", refs)
        self.assertIn("decision:dec-1", refs)

        # Re-sync after approval is cleared on the live platform -> auto-resolves local inbox item.
        res2 = morning_triage.sync_company_brain(
            self.brain,
            config={"routing": {"offline_mode": False}},
            amos_client=self._fake_amos(pending_ops=[], decisions=[]),
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            now=now + 60,
        )
        self.assertEqual(res2["resolved_alerts"], 2)
        self.assertEqual(self.brain.list_inbox(status="open"), [])

    def test_sync_degrades_gracefully_when_one_mcp_fails(self):
        now = datetime(2026, 12, 1, 7, 35, 0).timestamp()
        broken_amos = FakeMCP({"whoami": RuntimeError("offline")})
        res = morning_triage.sync_company_brain(
            self.brain,
            config={},
            amos_client=broken_amos,
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            now=now,
        )
        self.assertFalse(res["amos_ok"])
        self.assertTrue(res["nuvola_ok"])
        self.assertEqual(res["cached_companies"], ["Secondary Business"])

    def test_routine_is_due_wall_clock_at_time(self):
        routine = {"name": "morning_triage", "at_time": "07:30", "last_run": 0.0}
        before = datetime(2026, 12, 1, 7, 29, 0).timestamp()
        at_730 = datetime(2026, 12, 1, 7, 30, 5).timestamp()
        later = datetime(2026, 12, 1, 10, 0, 0).timestamp()
        next_day_before = datetime(2026, 12, 2, 7, 15, 0).timestamp()
        next_day_after = datetime(2026, 12, 2, 7, 31, 0).timestamp()

        self.assertFalse(amosd._routine_is_due(routine, before))
        self.assertTrue(amosd._routine_is_due(routine, at_730))
        routine["last_run"] = at_730
        self.assertFalse(amosd._routine_is_due(routine, later))
        self.assertFalse(amosd._routine_is_due(routine, next_day_before))
        self.assertTrue(amosd._routine_is_due(routine, next_day_after))

    def test_run_morning_triage_deduplicates_dag_and_respects_offline_mode(self):
        now = datetime(2026, 12, 1, 7, 35, 0).timestamp()
        out = morning_triage.run_morning_triage(
            self.brain,
            dags=self.dags,
            config={"routing": {"offline_mode": False}},
            amos_client=self._fake_amos(),
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            dispatch_synthesis=True,
            now=now,
        )
        self.assertIn("MRR $25,980.91", out["brief"])
        self.assertTrue(out["synthesis_dag_id"])

        # Second run same day reuses existing synthesis DAG and deduplicates inbox item.
        out2 = morning_triage.run_morning_triage(
            self.brain,
            dags=self.dags,
            config={"routing": {"offline_mode": False}},
            amos_client=self._fake_amos(),
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            dispatch_synthesis=True,
            now=now + 120,
        )
        self.assertEqual(out2["synthesis_dag_id"], out["synthesis_dag_id"])
        triage_items = [i for i in self.brain.list_inbox(status="open") if i["kind"] == "morning_triage"]
        self.assertEqual(len(triage_items), 1)

        # Offline mode skips synthesis DAG creation.
        next_day = datetime(2026, 12, 2, 7, 35, 0).timestamp()
        out_off = morning_triage.run_morning_triage(
            self.brain,
            dags=self.dags,
            config={"routing": {"offline_mode": True}},
            amos_client=self._fake_amos(),
            nuvola_client=self._fake_nuvola(),
            workspace_root=self.state_dir,
            dispatch_synthesis=True,
            now=next_day,
        )
        self.assertEqual(out_off["synthesis_dag_id"], "")

    def test_http_triage_endpoint(self):
        sup = amosd.Supervisor(brain=self.brain, dags=self.dags, dispatcher=lambda dag, node: "job-mock")
        server, token = amosd.start_control_server(sup, port=0)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        with mock.patch.object(sup, "run_morning_triage", return_value={"date": "2026-12-01", "inbox_id": "abc"}) as mocked:
            resp = amosd.daemon_api_request("POST", "/triage", {"dispatch_synthesis": False, "auto_tick": False}, port=port, token=token)
            self.assertEqual(resp["inbox_id"], "abc")
            mocked.assert_called_once_with(dispatch_synthesis=False, auto_tick=False)


if __name__ == "__main__":
    unittest.main()
