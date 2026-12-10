import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import amosd
import harness
import jobs


class CockpitTest(unittest.TestCase):
    def test_jobs_are_scoped_and_private_data_stays_out_of_the_bar(self):
        company = {"kind": "company", "tenant_id": "abc"}
        personal = dict(company, kind="personal")
        def job(n, status, **fields):
            return dict({"id": str(n), "status": status, "continuity": company,
                         "title": "Proposal", "updated": 99, "command": "hidden",
                         "owner": "work-session", "agent": "coding"}, **fields)
        records = [job(0, "running", private=True), job(1, "blocked", continuity=personal),
                   job(2, "interrupted", updated=1), job(3, "awaiting_decision"),
                   job(4, "stalled", owner="bad;rm -rf /", agent="bad agent!"),
                   *(job(n, "running") for n in range(5, 19))]
        view = amosd.cockpit_snapshot(records, company, now=100, synced=True, failed=False, max_age=15)
        self.assertEqual((view["running_jobs"], view["blocked_jobs"], view["pending_decisions"]), (14, 1, 1))
        self.assertEqual((view["active_scope"], view["continuity"]), ("company", "linked"))
        self.assertEqual(len(view["items"]), 12)
        self.assertEqual(view["items"][0]["job_id"], "3")
        self.assertEqual(view["items"][0]["session"], "work-session")
        self.assertEqual(view["items"][0]["agent"], "coding")
        stalled = next(item for item in view["items"] if item["job_id"] == "4")
        self.assertEqual((stalled["session"], stalled["agent"]), ("", ""))
        self.assertFalse(any(item["job_id"] in {"0", "1", "2"} or "command" in item for item in view["items"]))

    def test_unlinked_daemon_and_state_path(self):
        view = amosd.cockpit_snapshot([], None, now=1, synced=False, failed=False, max_age=10)
        self.assertEqual((view["active_scope"], view["continuity"]), ("local", "local"))
        with patch.dict(os.environ, {"AMOS_STATE_DIR": "/tmp/amos-test-cockpit"}):
            self.assertEqual(str(amosd.cockpit_status_path()), "/tmp/amos-test-cockpit/cockpit_status.json")

    def test_attach_job_resolves_owner_session_and_rejects_invalid_args(self):
        job_id = "a1b2c3d4e5f6"
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(os.environ, {"XDG_STATE_HOME": temp}):
                directory = jobs.job_directory(job_id)
                directory.mkdir(parents=True, exist_ok=True)
                jobs.save_job(directory, {
                    "id": job_id,
                    "owner": "sprint-alpha",
                    "status": "running",
                    "title": "Refactor billing worker",
                    "agent": "coding",
                })
                captured = {}
                def fake_attach(name, argv, *, control=False):
                    captured["name"] = name
                    captured["argv"] = argv
                    raise SystemExit(0)
                with patch.object(sys, "argv", ["amos-coding-agent", "--attach-job", job_id]), \
                     patch.object(sys.stdin, "isatty", return_value=True), \
                     patch.object(sys.stdout, "isatty", return_value=True), \
                     patch.object(harness, "which", return_value="/usr/bin/tmux"), \
                     patch.object(harness.persistent_terminal, "attach", side_effect=fake_attach):
                    with self.assertRaises(SystemExit) as cm:
                        harness.main()
                    self.assertEqual(cm.exception.code, 0)
                self.assertEqual(captured["name"], "sprint-alpha")
                self.assertIn("--attach-job", captured["argv"])

                with patch.object(sys, "argv", ["amos-coding-agent", "--attach-job", "bad-id"]):
                    with self.assertRaises(SystemExit) as cm:
                        harness.main()
                    self.assertNotEqual(cm.exception.code, 0)

    def test_bar_widget_uses_plaintext_and_validated_reattach_command(self):
        qml = (Path(__file__).resolve().parents[1] / "omarchy/amos.cockpit/BarWidget.qml").read_text()
        self.assertIn("textFormat: Text.PlainText", qml)
        self.assertIn("amos-coding-agent --attach-job ", qml)
        self.assertIn("/^[0-9a-f]{12}$/", qml)
        self.assertIn("/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/", qml)
