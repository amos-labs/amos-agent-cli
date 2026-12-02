from pathlib import Path
import json
import os
import tempfile
import unittest
import sys
import shutil
import hashlib
from unittest.mock import patch
from uuid import uuid4

import conversation_events as events
import continuity_sync as sync
import jobs
from session import Conversations, Session, write_private_json
import worker_recovery as recovery
import worker_env


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = patch.dict(os.environ, {"AMOS_STATE_DIR": temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.scope = {
            "kind": "company",
            "user_id": str(uuid4()),
            "tenant_id": str(uuid4()),
            "origin": "http://localhost:9999",
        }
        write_private_json(self.root / "continuity-link.json", self.scope)
        self.chat = Session(self.root / "chat.json", load=False)
        self.chat.continuity = self.scope
        self.chat.history = [
            {"role": "user", "content": "What did we decide?"},
            {"role": "assistant", "content": "Use the seeded preview.", "turn_id": uuid4().hex},
        ]

    def test_two_terminal_windows_same_scope(self):
        primary, secondary = Conversations(), Conversations()
        self.addCleanup(lambda: secondary.guard.close())
        first = primary.enter("company-chat")
        self.addCleanup(lambda: primary.guard.close())
        first.repo = str(self.root)
        first.continuity = self.scope
        first.history = self.chat.history
        first.save(index_history=True)
        other = secondary.enter("company-chat")
        self.assertNotEqual(first.path, other.path)
        self.assertEqual(first.continuity, other.continuity)
        self.assertEqual(other.repo, first.repo)
        events.clear(self.scope, other.path.stem)
        self.assertNotIn("seeded preview", events.excerpts(self.scope, context=True, window=other.path.stem))
        self.assertIn("seeded preview", events.excerpts(self.scope, context=True, window=first.path.stem))

    def test_workstation_offers_remote_guidance_only_after_compatible_worker_starts(self):
        directory = self.root / "job"
        directory.mkdir()
        job = {"id":"0123456789ab", "status":"running", "worker_pid":20, "continuity":self.scope}
        reports = []
        def api(path, report, key):
            reports.append(report)
            return {"revision": report["revision"]}
        for capability, expected in [(None, False), (19, False), (20, True)]:
            job["guidance_consumer_pid"] = capability
            sync.send_job_report(directory, job, "device", api, guidance_enabled=True)
            self.assertEqual(reports[-1]["accepts_guidance"], expected)

    def test_guidance_receipt_retry_after_worker_closes_preserves_local_updates(self):
        directory = self.root / "work"
        directory.mkdir()
        identifier = str(uuid4())
        with patch.object(jobs, "inspect_job", return_value={"status":"running","worker_pid":20,"guidance_consumer_pid":20}):
            jobs.steer_job(directory, "Keep the Tuesday deadline.")
            jobs.steer_job(directory, "Add risks.", instruction_id=identifier)
            jobs.steer_job(directory, "Keep it a draft.")
        with patch.object(jobs, "inspect_job", return_value={"status":"completed"}):
            self.assertEqual(jobs.steer_job(directory, "Add risks.", instruction_id=identifier), 2)
            with self.assertRaises(jobs.GuidanceClosed):
                jobs.steer_job(directory, "Change the deadline.", instruction_id=str(uuid4()))
            with self.assertRaises(ValueError):
                jobs.steer_job(directory, "Change the deadline.", instruction_id=identifier)
        self.assertEqual(jobs.guidance(directory), ["Keep the Tuesday deadline.", "Add risks.", "Keep it a draft."])

    def test_shared_jobs_require_matching_window_scope(self):
        directory = jobs.job_directory("0123456789ab")
        directory.mkdir(parents=True)
        write_private_json(
            directory / "job.json",
            {"id": directory.name, "owner": "first", "status": "partial", "updated": 1, "continuity": self.scope},
        )
        sessions = self.root / "sessions"
        sessions.mkdir()
        window = Session(sessions / "second.json", load=False)
        window.continuity = self.scope
        window.save()
        self.assertEqual(jobs.owned_job(directory.name, "second"), directory)
        self.assertEqual(jobs.list_jobs("second")[0]["id"], directory.name)
        window.continuity = {"kind": "personal"}
        window.save()
        self.assertEqual(jobs.list_jobs("second"), [])
        with self.assertRaises(ValueError):
            jobs.owned_job(directory.name, "second")

    def test_clear_forget_scope_and_reconnect(self):
        self.chat.save(index_history=True)
        self.assertEqual(json.loads(self.chat.path.read_text())["history"], [])
        self.assertIn("seeded preview", events.excerpts(self.scope, context=True))
        events.clear(self.scope)
        self.assertNotIn("seeded preview", events.excerpts(self.scope, context=True))
        self.assertIn("seeded preview", events.excerpts(self.scope, query="seeded"))
        self.assertNotIn("seeded preview", events.excerpts({"kind": "personal"}, query="seeded"))
        self.assertEqual(events.forget(self.scope, "topic chat"), 2)
        self.chat.save(index_history=True)
        self.assertNotIn("seeded", events.excerpts(self.scope, query="seeded"))
        with events.database(self.scope) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE pending=1").fetchone()[0], 2)
            events.set_meta(db, "unavailable", "revoked")
        with self.assertRaises(ValueError):
            events.excerpts(self.scope, query="seeded")

    def test_model_linked_correction_survives_a_distant_topic_switch(self):
        from conversation_history import record_exchange
        import conversation_focus
        import harness

        self.chat.save(index_history=True)
        with events.database(self.scope) as db:
            old = db.execute("SELECT id FROM words WHERE words MATCH 'seeded'").fetchone()[0]

        def tool(name, **arguments):
            return {"tool_calls": [{"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}]}

        self.chat.start(self.root, "Correction. Use the manual dashboard.", conversation=True)
        replies = iter(
            [
                tool("recall_conversation", query="seeded"),
                tool(
                    "acknowledge_correction",
                    source=old,
                    replacement="Use the manual dashboard.",
                    message="I’ll use the manual dashboard.",
                ),
            ]
        )
        actions = []

        def model(prompt, _tools):
            actions.append(str(prompt))
            return next(replies)

        decision, value = conversation_focus.choose(
            self.chat, self.chat.history, self.root, self.chat.pending["task"], [], [], harness.schema, model
        )
        self.assertEqual(decision, "correction")
        self.assertIn(old, actions[-1])
        self.chat.pending["supersedes"], answer = value
        record_exchange(
            self.chat.history,
            self.root,
            self.chat.pending["task"],
            answer,
            self.chat.pending,
            unfinished=False,
            resume=False,
        )
        self.chat.save(index_history=True)
        with events.database(self.scope) as db:
            for i in range(120):
                events.put(db, events.event_for(db, self.scope, "another-topic", "user", f"Another task {i}"))
        found = events.excerpts(self.scope, query="seeded")
        self.assertIn("Use the manual dashboard", found)
        self.assertIn(old, found)
        with events.database(self.scope) as db:
            correction = db.execute(
                "SELECT id FROM events WHERE json_extract(event,'$.supersedes')=?", (old,)
            ).fetchone()[0]
        events.forget(self.scope, correction)
        self.assertNotIn("manual dashboard", events.excerpts(self.scope, query="seeded"))

    def test_model_can_read_two_sources_and_cannot_invent_replacement_wording(self):
        import conversation_focus
        import harness

        self.chat.save(index_history=True)
        with events.database(self.scope) as db:
            sources = set(key for (key,) in db.execute("SELECT id FROM words"))
        first, second = sorted(sources)

        def call(i, name, **fields):
            return {"id": i, "function": {"name": name, "arguments": json.dumps(fields)}}

        replies = iter(
            [
                {
                    "tool_calls": [
                        call("first", "read_exchange", source=first),
                        call("second", "read_exchange", source=second),
                    ]
                },
                {
                    "tool_calls": [
                        call(
                            "change",
                            "acknowledge_correction",
                            source=first,
                            replacement="never ship",
                            message="Changed.",
                        )
                    ]
                },
                {"tool_calls": [call("reply", "reply_to_user", message="You chose the seeded preview.")]},
            ]
        )
        prompts = []

        def model(prompt, _tools):
            prompts.append(list(prompt))
            return next(replies)

        decision, _ = conversation_focus.choose(
            self.chat,
            self.chat.history,
            self.root,
            "What did we decide?",
            [],
            [],
            harness.schema,
            model,
            sources=sources,
        )
        self.assertEqual(decision, "reply")
        self.assertEqual([row["tool_call_id"] for row in prompts[1] if row["role"] == "tool"], ["first", "second"])
        self.assertIn("quote the new decision verbatim", prompts[2][-1]["content"])
        with events.database(self.scope) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 2)

    def test_scoped_lookup_receipt_and_operator_selection_lifecycle(self):
        from conversation_history import record_exchange

        events.capture(self.chat)
        self.chat.start(self.root, "Use the seeded preview", conversation=True)
        turn = self.chat.pending["turn_id"]
        result = events.lookup_candidates(self.scope, "seeded", window="chat", turn_id=turn, automatic=True)
        source = result["matches"][0]["id"]
        self.assertEqual(events.lookup_receipts(self.scope, turn)[0]["sources"], [source])
        self.chat.pending["subject_source"] = source
        record_exchange(
            self.chat.history,
            self.root,
            self.chat.pending["task"],
            "Confirmed.",
            self.chat.pending,
            unfinished=False,
            resume=False,
        )
        self.chat.save(index_history=True)

        def selection(window):
            return events.lookup_candidates(self.scope, "another matter", window=window)["last_user_selection"]

        carried = events.lookup_candidates(self.scope, "zzzzzz", window="chat", automatic=True)
        self.assertIn(source, [row["id"] for row in carried["matches"]])
        self.assertEqual(selection("chat")["source"], source)
        self.assertIsNone(selection("another-window"))
        events.clear(self.scope, "chat")
        self.assertIsNone(selection("chat"))
        self.assertEqual(
            events.lookup_candidates(self.scope, "seeded", window="chat", automatic=True)["matches"], []
        )
        events.forget(self.scope, source)
        self.assertFalse(events.lookup_receipts(self.scope, turn))

    def test_shared_contact_cannot_silently_confirm_a_subject(self):
        import conversation_focus
        import harness

        with events.database(self.scope) as db:
            for topic, n in (("red", 1), ("blue", 2)):
                events.put(
                    db, events.event_for(db, self.scope, topic, "user", f"Liz approved {topic} for {n} days.")
                )
        self.chat.start(self.root, "Back to Liz. How long?", conversation=True)

        def model(prompt, tools):
            lookup = json.loads(
                next(
                    m["content"].split("\n", 1)[1]
                    for m in prompt
                    if m["content"].startswith("Scoped lookup receipt")
                )
            )
            chosen = lookup["matches"][0]
            if len(prompt) > 3:
                name, args = "clarify_subject", {"question": "Red or blue?"}
            else:
                name, args = (
                    "answer_from_history",
                    {
                        "source": chosen["ref"],
                        "subject": "Liz",
                        "quote": chosen["text"],
                        "message": "I picked one.",
                    },
                )
            return {"tool_calls": [{"id": "c", "function": {"name": name, "arguments": json.dumps(args)}}]}

        _, response = conversation_focus.choose(
            self.chat, [], self.root, self.chat.pending["task"], [], [], harness.schema, model
        )
        self.assertTrue(response["clarification"])
        self.assertNotIn("subject_source", self.chat.pending)

    def test_sync_idempotent_lost_response_and_two_device_forget(self):
        events.capture(self.chat)
        remote = {}
        lose = True

        def api(path, data=None):
            nonlocal lose
            if data:
                key = data["event_id"]
                seq = remote.setdefault(key, (len(remote) + 1, data))[0]
                if lose:
                    lose = False
                    raise OSError("response lost")
                return {"seq": seq, "event_id": key}
            from urllib.parse import urlparse, parse_qs

            cursor = int(parse_qs(urlparse(path).query)["after"][0])
            return {
                "more": False,
                "events": [{"seq": seq, "event": e} for seq, e in remote.values() if seq > cursor],
            }

        with self.assertRaises(OSError):
            sync.sync_events(self.scope, api)
        sync.sync_events(self.scope, api)
        self.assertEqual(len(remote), 2)
        other = self.root / "phone"
        other.mkdir()
        with patch.dict(os.environ, {"AMOS_STATE_DIR": str(other)}):
            write_private_json(other / "continuity-link.json", self.scope)
            sync.sync_events(self.scope, api)
            self.assertIn("seeded", events.excerpts(self.scope, query="seeded"))
            events.forget(self.scope, "all")
            sync.sync_events(self.scope, api)
        sync.sync_events(self.scope, api)
        self.assertNotIn("seeded", events.excerpts(self.scope, query="seeded"))

    def test_approval_bound_to_current_input_and_owner_worker(self):
        job = {
            "id": "123456789abc",
            "status": "partial",
            "base": "a" * 40,
            "patch_sha256": "b" * 64,
            "checks": ["true"],
            "attempts": 1,
            "owner": "home",
            "continuity": self.scope,
        }
        exc = worker_env.EnvironmentBlocked(
            "database_permission", "Test database needed", authority="isolated_postgres"
        )
        job.update(recovery.blocked(job, exc, job["patch_sha256"]))
        self.chat.path.parent.mkdir(exist_ok=True)
        jobs.save_job(self.root, job)
        action = job["blocker"]["action_id"]
        recovery.approve(job, action)
        with self.assertRaises(ValueError):
            recovery.approve({**job, "checks": ["false"]}, action)
        remote = {"status": "pending"}
        state = []

        def api(path, data=None, key=None):
            if path == "/worker-decisions":
                remote["spec"] = data
                return {"action_id": data["action_id"]}
            if path.endswith("/receipts"):
                remote["status"] = data["state"]
                state.append(data["state"])
                return {"state": data["state"]}
            return remote

        device = str(uuid4())
        sync.sync_job(self.scope, self.root, job, api, device)
        remote["status"] = "approved"
        with patch.object(jobs, "launch") as launch:
            sync.sync_job(self.scope, self.root, job, api, device)
            launch.assert_called_once()
        self.assertTrue((self.root / "approved-action.json").exists())
        job.update(status="running", replay_checks=True)
        sync.sync_job(self.scope, self.root, job, api, device)
        job.update(
            status="completed",
            last_replay=recovery.check_binding(job),
            replay_checks=False,
            verification=[
                {
                    "command": "true",
                    "base": job["base"],
                    "patch_sha256": job["patch_sha256"],
                    "exit_code": 0,
                    "status": "passed",
                }
            ],
        )
        sync.sync_job(self.scope, self.root, job, api, device)
        sync.sync_job(self.scope, self.root, job, api, device)
        self.assertEqual(state, ["worker_received", "action_applied", "result_verified"])

    def test_interrupted_replay_uses_existing_receipt(self):
        job = {
            "status": "interrupted",
            "id": "123456789abc",
            "checks": ["true"],
            "patch_sha256": "1" * 64,
            "base": "0" * 40,
            "replay_checks": True,
            "replay_id": uuid4().hex,
        }
        jobs.save_job(self.root, job)
        (self.root / "replays").mkdir()
        write_private_json(
            self.root / "replays" / (job["replay_id"] + ".json"),
            {
                "status": "completed",
                "detail": "passed",
                "verification": [],
                "binding": recovery.check_binding(job),
                "blocker": None,
            },
        )
        self.assertTrue(recovery.reconcile(self.root, job))
        self.assertEqual(jobs.read_job(self.root)["status"], "completed")
        self.assertFalse(recovery.reconcile(self.root, job))

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "Linux sandbox required")
    def test_disposable_checkout_passes_and_exposes_a_failing_application_check(self):
        import harness

        repo = self.root / "source"
        repo.mkdir()
        jobs.git(repo, "init", "-q")
        (repo / "value").write_text("old")
        jobs.git(repo, "add", "value")
        jobs.git(
            repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "fixture"
        )
        base = jobs.git(repo, "rev-parse", "HEAD").strip()
        (repo / "value").write_text("new")
        data = jobs.worktree_patch(repo)
        folder = self.root / "job"
        folder.mkdir()
        (folder / "changes.patch").write_bytes(data)
        (repo / "value").write_text("unrelated local edit")
        ok = 'test "$(cat value)" = new'
        job = {
            "repo": str(repo),
            "id": "abcdef012345",
            "base": base,
            "patch_sha256": hashlib.sha256(data).hexdigest(),
            "checks": [ok],
        }
        first = recovery.replay(folder, job, harness.process)
        self.assertEqual(first["status"], "completed", first)
        failed = recovery.replay(folder, {**job, "checks": [ok, "exit 7"]}, harness.process)
        self.assertEqual([r["exit_code"] for r in failed["verification"]], [0, 7])
        self.assertEqual(failed["status"], "partial")
        self.assertEqual((repo / "value").read_text(), "unrelated local edit")
        self.assertEqual((folder / "changes.patch").read_bytes(), data)
        with self.assertRaises(ValueError):
            recovery.replay(folder, {**job, "patch_sha256": "a" * 64}, harness.process)
