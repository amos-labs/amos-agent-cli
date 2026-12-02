import os
import unittest
from unittest.mock import patch

import amosd


class CockpitTest(unittest.TestCase):
    def test_jobs_are_scoped_and_private_data_stays_out_of_the_bar(self):
        company = {"kind": "company", "tenant_id": "abc"}
        personal = dict(company, kind="personal")
        def job(n, status, **fields):
            return dict({"id": str(n), "status": status, "continuity": company,
                         "title": "Proposal", "updated": 99, "command": "hidden"}, **fields)
        records = [job(0, "running", private=True), job(1, "blocked", continuity=personal),
                   job(2, "interrupted", updated=1), job(3, "awaiting_decision"),
                   job(4, "stalled"), *(job(n, "running") for n in range(5, 19))]
        view = amosd.cockpit_snapshot(records, company, now=100, synced=True, failed=False, max_age=15)
        self.assertEqual((view["running_jobs"], view["blocked_jobs"], view["pending_decisions"]), (14, 1, 1))
        self.assertEqual((view["active_scope"], view["continuity"]), ("company", "linked"))
        self.assertEqual(len(view["items"]), 12)
        self.assertEqual(view["items"][0]["job_id"], "3")
        self.assertFalse(any(item["job_id"] in {"0", "1", "2"} or "command" in item for item in view["items"]))

    def test_unlinked_daemon_and_state_path(self):
        view = amosd.cockpit_snapshot([], None, now=1, synced=False, failed=False, max_age=10)
        self.assertEqual((view["active_scope"], view["continuity"]), ("local", "local"))
        with patch.dict(os.environ, {"AMOS_STATE_DIR": "/tmp/amos-test-cockpit"}):
            self.assertEqual(str(amosd.cockpit_status_path()), "/tmp/amos-test-cockpit/cockpit_status.json")
