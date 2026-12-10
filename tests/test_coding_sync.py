"""Exercise the offline queue through its real HTTP client and private on-disk state."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import coding_sync as sync
from session import write_private_json


class ReviewServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def authenticated(self):
        if self.headers.get("Authorization") == "Bearer test-token":
            return True
        self.reply(401, {})
        return False

    def do_GET(self):
        if self.authenticated():
            if not self.server.online:
                return self.reply(503, {})
            if self.path == sync.ROUTE + "/identity":
                self.reply(200, self.server.identity)
            else:
                self.reply(404, {})

    def do_PUT(self):
        if not self.authenticated():
            return
        owner = self.server.identity
        if (self.headers.get("X-AMOS-Review-User") != owner["user_id"] or
                self.headers.get("X-AMOS-Review-Tenant") != owner["tenant_id"]):
            return self.reply(403, {})
        job = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != sync.ROUTE + "/" + job["id"]:
            return self.reply(400, {})
        self.server.attempts.append(job)
        previous = self.server.reviews.setdefault(job["id"], job)
        if previous != job:
            return self.reply(409, {})
        if self.server.drop:
            self.server.drop = False
            self.close_connection = True
            return
        self.reply(200, job)


class CodingSyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"XDG_STATE_HOME": directory.name, "AMOS_CODING_REVIEW_DEV_TOKEN": "test-token"})
        env.start()
        self.addCleanup(env.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), ReviewServer)
        self.server.identity = {"user_id": "user-1", "tenant_id": "team"}
        self.server.attempts = []
        self.server.reviews = {}
        self.server.drop = False
        self.server.online = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def job(self, share=True):
        directory = sync.job_directory("abcd1234beef")
        directory.mkdir(mode=0o700, parents=True)
        job = {"id": directory.name, "coding_cli": True, "review_sync": sync.review_metadata(share),
               "provider": "amos-local", "title": "Handle zero", "status": "completed",
               "result": "Detailed report with code excerpts", "verification": [{"command": "pytest", "status": "passed"}]}
        write_private_json(directory / "job.json", job)
        (directory / "changes.patch").write_text("+return 0\n")
        return directory

    def test_replays_identical_snapshot_after_lost_acknowledgment(self):
        sync.connect(self.url)
        directory = self.job()
        self.server.drop = True
        self.assertIn("error", sync.cycle())
        self.assertFalse((directory / sync.RECEIPT).exists())
        (directory / "changes.patch").write_text("new local content")
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "synced")
        self.assertEqual(self.server.attempts[0], self.server.attempts[1])
        self.assertEqual(self.server.attempts[1]["patch"], "+return 0\n")
        sync.cycle()
        self.assertEqual(len(self.server.reviews), 1)
        self.assertEqual(len(self.server.attempts), 2)

    def test_unlinked_offline_job_requires_adoption_and_omits_private_content(self):
        directory = self.job(False)
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "needs_link")
        sync.connect(self.url)
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "needs_link")
        sync.adopt(directory.name)
        sync.cycle()
        body, = self.server.attempts
        self.assertIsNone(body["patch"])
        self.assertNotIn("code excerpts", body["summary"])
        self.assertEqual(body["checks"], [{"command": "pytest", "status": "passed"}])

    def test_changed_user_or_tenant_cannot_receive_pinned_upload(self):
        sync.connect(self.url)
        directory = self.job()
        self.server.identity["tenant_id"] = "elsewhere"
        self.assertIn("error", sync.cycle())
        sync.connect(self.url)
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "other_account")
        with self.assertRaises(ValueError):
            sync.adopt(directory.name)
        retried = sync.retry_metadata(directory, sync.coding_job(directory))
        self.assertEqual(retried["destination"]["tenant_id"], "team")
        self.assertEqual(self.server.attempts, [])

    def test_conflict_is_reported_and_stops_retries(self):
        sync.connect(self.url)
        directory = self.job()
        self.server.reviews[directory.name] = {"different": True}
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "conflict")
        self.assertEqual(sync.cycle()["jobs"][0]["state"], "conflict")
        self.assertEqual(len(self.server.attempts), 1)

    def test_worker_delivers_after_reconnect_without_another_start(self):
        sync.connect(self.url)
        directory = self.job()
        self.server.online = False

        def reconnect_or_stop(_seconds):
            if self.server.online:
                (sync.state_directory() / sync.DESTINATION).unlink()
            else:
                self.assertTrue((directory / sync.OUTBOX).exists())
                self.assertFalse((directory / sync.RECEIPT).exists())
                self.server.online = True

        with patch.object(sync.time, "sleep", side_effect=reconnect_or_stop):
            sync.watch()
        self.assertEqual(len(self.server.attempts), 1)
        self.assertTrue((directory / sync.RECEIPT).is_file())

    def test_bearer_destinations_are_limited_to_platform_or_dev_loopback(self):
        self.assertEqual(sync.origin("https://app.amoslabs.com"), "https://app.amoslabs.com")
        self.assertEqual(sync.origin("https://platform.custom.amoslabs.com"), "https://platform.custom.amoslabs.com")
        for unsafe in ("https://unrelated.example", "http://platform.custom.amoslabs.com",
                       "http://app.amoslabs.com",
                       "http://localhost:8080@unrelated.example", "http://localhost:8080/redirect"):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                sync.origin(unsafe)

    def test_oversize_patch_stays_on_worker(self):
        sync.connect(self.url)
        directory = self.job()
        (directory / "changes.patch").write_bytes(b"+" * 262145)
        sync.cycle()
        body, = self.server.attempts
        self.assertIsNone(body["patch"])
        self.assertIn("exceeds", body["summary"])
        self.assertEqual((directory / "changes.patch").stat().st_size, 262145)
