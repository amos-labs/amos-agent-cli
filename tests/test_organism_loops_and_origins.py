"""Tests for unified AMOS platform origins and Speed-2 / Speed-3 Organism loops."""
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
from time import time
import unittest
from unittest.mock import patch

import amosd
import coding_sync
import company_brain
import continuity_sync
import dag_runner
import harness
import jobs
import morning_triage
import oauth


class _EpisodeServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class OrganismLoopsAndOriginsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {
            "AMOS_STATE_DIR": str(self.root),
            "XDG_STATE_HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root),
            "AMOS_PROVIDERS_OVERRIDE": "",
        })
        self._env.start()
        self.addCleanup(self._env.stop)
        self.brain = company_brain.CompanyBrain(self.root / "amos_brain.sqlite3")
        self.dags = dag_runner.DAGStore(self.root / "amos_dags.sqlite3", brain=self.brain)

    def test_both_amos_production_origins_and_cross_issuer_discovery_are_accepted(self):
        for prod in ("https://app.amoslabs.com", "https://platform.custom.amoslabs.com"):
            self.assertEqual(coding_sync.origin(prod), prod)
            self.assertEqual(continuity_sync.platform_origin(prod), prod)
            self.assertTrue(coding_sync.is_platform_origin(prod))

        with patch.dict(os.environ, {"AMOS_BASE_URL": "https://staging-app.amoslabs.com"}):
            self.assertEqual(coding_sync.default_platform(), "https://staging-app.amoslabs.com")

        # app.amoslabs.com profile works seamlessly even while server discovery reports platform.custom.amoslabs.com
        fake_meta = {
            "issuer": "https://platform.custom.amoslabs.com",
            "authorization_endpoint": "https://app.amoslabs.com/oauth/authorize",
            "token_endpoint": "https://platform.custom.amoslabs.com/oauth/token",
            "registration_endpoint": "https://platform.custom.amoslabs.com/oauth/register",
            "code_challenge_methods_supported": ["S256"],
        }
        profile = {
            "issuer": "https://app.amoslabs.com",
            "url": "https://app.amoslabs.com/mcp",
            "authorization_origin": "https://app.amoslabs.com",
        }
        with patch.object(oauth, "oauth_request", return_value=(fake_meta, {})):
            resolved = oauth.issuer_metadata(profile)
            self.assertEqual(resolved["token_endpoint"], "https://platform.custom.amoslabs.com/oauth/token")

        # Existing continuity-link.json using platform.custom.amoslabs.com resolves OAuth without ValueError
        scope = {
            "kind": "company",
            "origin": "https://platform.custom.amoslabs.com",
            "tenant_id": "11111111-1111-1111-1111-111111111111",
            "user_id": "22222222-2222-2222-2222-222222222222",
        }
        with patch.object(oauth, "load_token", return_value="legacy-oauth-token") as load_mock:
            tok = continuity_sync.token("https://platform.custom.amoslabs.com", scope=scope)
            self.assertEqual(tok, "legacy-oauth-token")
            load_mock.assert_called_once()

    def test_morning_triage_contains_no_hardcoded_founder_names(self):
        src = Path(morning_triage.__file__).read_text(encoding="utf-8")
        for forbidden in ("Rick", "nuvola-networks-inc", "Nuvola Networks, Inc.", "nuvola_academy"):
            self.assertNotIn(forbidden, src)

    def test_harness_injects_learned_company_procedures_into_system_prompt(self):
        now = time()
        self.brain.store_company_cache(
            tenant_id="tenant-proc",
            company_name="Procedures Co",
            user_id="user-1",
            role="owner",
            scopes=["data:read"],
            snapshot={
                "procedures": [
                    {
                        "id": "gene:recover-reserved-tool-boundary",
                        "version": 2,
                        "guidance": "guide",
                        "statement": "Request the exact Run Contract boundary change before retrying.",
                    }
                ]
            },
            issued_at=now,
            expires_at=now + 3600,
            cache_id="cache-1",
            now=now,
        )
        self.brain.set_active_company("tenant-proc")

        captured_prompts = []

        def fake_chat(profile, model, messages, tools, display):
            captured_prompts.append(messages)
            return {"content": "Applied procedure:gene:recover-reserved-tool-boundary@2.", "finish_reason": "stop"}

        with (
            patch.object(sys, "argv", ["harness.py", "--agent", "orchestrator", "--repo", str(self.root), "--no-keep-awake", "--verification", "off"]),
            patch.object(sys, "stdin", io.StringIO("Check contract recovery\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(harness.main(), 0)

        system_text = captured_prompts[0][0]["content"]
        self.assertIn("Learned Company Procedures (cite as procedure:<id>@<version> when applied):", system_text)
        self.assertIn("[procedure:gene:recover-reserved-tool-boundary@2]", system_text)

    def test_dag_populates_tenant_id_from_amos_json_and_excludes_skipped_optional_checks(self):
        (self.root / "amos.json").write_text(json.dumps({
            "token": {"access_token": "opaque-tok", "tenant_id": "tenant-from-amos-json"},
            "client_id": "cid",
            "saved_at": 9999999999.0,
        }))
        trace_file = self.root / "organism_traces.jsonl"
        dag_id = self.dags.create_dag(
            "Optional Branch DAG",
            "Run primary synthesis even when optional enrichment is skipped",
            [
                {"name": "optional_enrich", "kind": "agent", "optional": True, "energy_cost": 5},
                {"name": "synthesize", "kind": "notify", "depends_on": ["optional_enrich"], "task": "Done", "energy_cost": 5},
            ],
        )
        self.assertEqual(self.dags.get_dag(dag_id)["tenant_id"], "tenant-from-amos-json")
        self.dags.complete_node(dag_id, "optional_enrich", status="skipped", result_summary="Optional source offline")
        done = self.dags.tick(dag_id, now=100.0, trace_path=trace_file)
        self.assertEqual(done["status"], "completed")
        traces = [json.loads(line) for line in trace_file.read_text().splitlines()]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["tenant_id"], "tenant-from-amos-json")
        self.assertEqual(traces[0]["verifier_outcome"], "passed")
        self.assertEqual(traces[0]["checks"], [{"node": "synthesize", "status": "completed"}])
        self.assertIn("training_payload", traces[0])

    def test_verified_3stage_coding_job_exports_organism_trace_once(self):
        (self.root / "amos.json").write_text(json.dumps({
            "token": {"access_token": "opaque-tok", "tenant_id": "tenant-coding"},
            "client_id": "cid",
            "saved_at": 9999999999.0,
        }))
        job_dir = self.root / "jobs" / "aabbccddeeff"
        job_dir.mkdir(parents=True)
        job = {
            "id": "aabbccddeeff",
            "status": "completed",
            "verdict": "APPROVE",
            "task": "Fix null pointer in billing webhook",
            "result": "Reviewed and verified local patch.\n\npassed · pytest\n\nReview\nAPPROVE\nClean fix.",
            "provider": "amos-qwen",
            "model": "auto",
            "patch_sha256": "deadbeef1234",
            "workflow_models": {
                "planner": ["amos-qwen", "auto"],
                "coding": ["amos-qwen", "auto"],
                "reviewer": ["amos-qwen", "auto"],
            },
            "stages": {"planner": {"status": "completed"}, "coding": {"status": "completed"}, "reviewer": {"status": "completed"}},
            "verification": [{"command": "pytest -q", "status": "passed", "outcomes": ["webhook"]}],
        }
        jobs.save_job(job_dir, job)
        trace_file = self.root / "organism_traces.jsonl"
        exported = jobs.maybe_export_verified_coding_trace(job_dir, job, trace_path=trace_file)
        self.assertIsNotNone(exported)
        self.assertIsNone(jobs.maybe_export_verified_coding_trace(job_dir, job, trace_path=trace_file))
        traces = [json.loads(line) for line in trace_file.read_text().splitlines()]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["tenant_id"], "tenant-coding")
        self.assertEqual(traces[0]["training_payload"]["task_family"], "amosd-coding-verified")
        self.assertTrue(all(c["status"] == "passed" for c in traces[0]["checks"]))

    def test_sync_organism_traces_posts_episodes_tracks_cursor_and_defers_gracefully_when_404(self):
        trace_file = self.root / "organism_traces.jsonl"
        cursor_file = self.root / "organism_traces_cursor.json"
        company_brain.export_organism_trace(
            episode_id="ep-legacy",
            tenant_id="tenant-1",
            verifier_outcome="passed",
            checks=[{"node": "n1", "status": "completed"}],
            path=trace_file,
        )
        company_brain.export_organism_trace(
            episode_id="ep-verified-1",
            tenant_id="tenant-1",
            role="dag_orchestrator",
            verifier_outcome="passed",
            checks=[{"node": "n1", "status": "completed"}],
            training_payload={
                "task_family": "amosd-dag-triage",
                "user": "Summarize morning priorities",
                "assistant": "[synthesize] Top 3 priorities ready.",
            },
            path=trace_file,
        )

        received = []
        state = {"ready": False}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if not state["ready"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                received.append((self.path, self.headers.get("Authorization"), json.loads(raw.decode())))
                body = json.dumps({"ok": True}).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = _EpisodeServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        origin = f"http://127.0.0.1:{server.server_port}"

        sup = amosd.Supervisor(brain=self.brain, dags=self.dags)
        with patch.dict(os.environ, {"AMOS_ACCESS_TOKEN": "tok-123"}):
            # Before Platform endpoint deploys (404): fails gracefully without advancing past ep-verified-1
            first = sup.sync_organism_traces(trace_path=trace_file, cursor_path=cursor_file, platform_origin=origin)
            self.assertEqual(first["synced"], 0)
            self.assertTrue(first.get("deferred"))
            self.assertEqual(first["cursor"], 1)  # skipped legacy digest-only row, stopped on ep-verified-1

            # Endpoint becomes live -> delivers ep-verified-1 and persists cursor=2
            state["ready"] = True
            second = sup.sync_organism_traces(trace_path=trace_file, cursor_path=cursor_file, platform_origin=origin)
            self.assertEqual(second, {"synced": 1, "cursor": 2})
            self.assertEqual(len(received), 1)
            path, auth_hdr, payload = received[0]
            self.assertEqual(path, "/api/v1/apps/episodes")
            self.assertEqual(auth_hdr, "Bearer tok-123")
            self.assertEqual(payload, {
                "app_slug": "amosd-cli",
                "episode_key": "ep-verified-1",
                "task_family": "amosd-dag-triage",
                "objective": "Summarize morning priorities",
                "final_output": {"assistant": "[synthesize] Top 3 priorities ready."},
                "verified_outcome": "pass",
            })

            # Subsequent run is a no-op
            third = sup.sync_organism_traces(trace_path=trace_file, cursor_path=cursor_file, platform_origin=origin)
            self.assertEqual(third, {"synced": 0, "cursor": 2})
            self.assertEqual(len(received), 1)

    def test_frontier_checker_critique_and_qwen_repair_exports_and_syncs_dpo_episode(self):
        (self.root / "amos.json").write_text(json.dumps({
            "token": {"access_token": "opaque-tok", "tenant_id": "tenant-sovereign-coding"},
            "client_id": "cid",
            "saved_at": 9999999999.0,
        }))
        trace_file = self.root / "organism_traces.jsonl"
        cursor_file = self.root / "organism_traces_cursor.json"

        # 1) Interactive CLI harness coding turn where independent checker flagged an empty-list crash and Qwen repaired it
        rec1 = company_brain.export_harness_coding_trace(
            task="Fix payout summary crash in /home/devuser/app/payouts.py for alice@example.com with Bearer secret_token_123456789",
            answer="Guarded empty payouts list before indexing payouts[0] and re-ran independent verification probe.",
            final_patch="### payouts.py\n@@ -1,2 +1,4 @@\n+if not payouts:\n+    return 0\n return payouts[0]['amount']",
            provider="amos-qwen",
            model="qwen4-35b-a3b",
            checks=[{"node": "independent_verification_probe", "status": "passed"}, {"node": "check_0", "status": "passed"}],
            initial_failed_draft="### payouts.py\n@@ -1,1 +1,1 @@\n return payouts[0]['amount']",
            checker_critique="Independent verification. payouts=[] should return 0.\nExample exited 1. IndexError: list index out of range",
            checker_model="anthropic:claude-opus-4-6",
            path=trace_file,
        )
        self.assertIsNotNone(rec1)
        tp1 = rec1["training_payload"]
        self.assertEqual(tp1["task_family"], "amosd-coding-checker-repair")
        self.assertEqual(tp1["target_kind"], "recovery-transition")
        self.assertTrue(tp1["deidentified"])
        self.assertNotIn("secret_token_123456789", tp1["user"])
        self.assertNotIn("alice@example.com", tp1["user"])
        self.assertNotIn("/home/devuser", tp1["user"])
        self.assertIn("IndexError", tp1["checker_critique"])
        self.assertIn("payouts[0]", tp1["rejected_attempt"])

        # 2) 3-stage detached coding workflow where frontier reviewer returned REQUEST_CHANGES before APPROVE
        job_dir = self.root / "jobs" / "repairjob123"
        job_dir.mkdir(parents=True)
        job = {
            "id": "repairjob123",
            "status": "completed",
            "verdict": "APPROVE",
            "task": "Ensure webhook signature check rejects empty header",
            "result": "Verified constant-time signature check and empty-header guard.\n\nReview\nAPPROVE",
            "provider": "amos-qwen",
            "model": "qwen4-35b-a3b",
            "patch_sha256": "cafebabe5678",
            "workflow_models": {
                "planner": ["amos-qwen", "qwen4-35b-a3b"],
                "coding": ["amos-qwen", "qwen4-35b-a3b"],
                "reviewer": ["anthropic", "claude-opus-4-6"],
            },
            "correction_rounds": [
                {
                    "patch_sha256": "bad0001",
                    "findings": "REQUEST_CHANGES\nMissing empty X-Signature guard before hmac.compare_digest.",
                    "rejected_result": "Added hmac.compare_digest.",
                    "rejected_patch": "@@ -10,1 +10,1 @@\n+hmac.compare_digest(sig, expected)",
                }
            ],
            "stages": {"planner": {"status": "completed"}, "coding": {"status": "completed"}, "reviewer": {"status": "completed"}},
            "verification": [{"command": "pytest -q", "status": "passed", "outcomes": ["webhook"]}],
        }
        jobs.save_job(job_dir, job)
        rec2 = jobs.maybe_export_verified_coding_trace(job_dir, job, trace_path=trace_file)
        self.assertIsNotNone(rec2)
        tp2 = rec2["training_payload"]
        self.assertEqual(tp2["task_family"], "amosd-coding-checker-repair")
        self.assertTrue(tp2["deidentified"])
        self.assertIn("hmac.compare_digest", tp2["rejected_attempt"])
        self.assertEqual(tp2["checker_model"], "anthropic:claude-opus-4-6")

        # 3) Verify sync_organism_traces forwards initial_draft + was_edited + rationale + receipt_hash to /api/v1/apps/episodes
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                received.append(json.loads(raw.decode()))
                body = json.dumps({"ok": True}).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = _EpisodeServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        origin = f"http://127.0.0.1:{server.server_port}"

        sup = amosd.Supervisor(brain=self.brain, dags=self.dags)
        with patch.dict(os.environ, {"AMOS_ACCESS_TOKEN": "tok-repair"}):
            res = sup.sync_organism_traces(trace_path=trace_file, cursor_path=cursor_file, platform_origin=origin)
            self.assertEqual(res, {"synced": 2, "cursor": 2})
        self.assertEqual(len(received), 2)
        for ep in received:
            self.assertEqual(ep["task_family"], "amosd-coding-checker-repair")
            self.assertTrue(ep["was_edited"])
            self.assertEqual(ep["decision"], "repaired_after_checker_critique")
            self.assertIn("assistant", ep["initial_draft"])
            self.assertTrue(len(ep["rationale"]) > 10)
            self.assertTrue(len(ep["receipt_hash"]) >= 12)

    def test_resolve_active_tenant_id_reads_sqlite_without_brain_arg_and_platform_traces_scrub(self):
        # Opaque OAuth token without embedded tenant_id in amos.json
        (self.root / "amos.json").write_text(json.dumps({
            "token": {"access_token": "amos_opaque_oauth_token_value"},
            "saved_at": 9999999999.0,
        }))
        self.brain.store_company_cache(
            tenant_id="67955888-1fb8-4b28-baa8-9d02eb36a0b2",
            company_name="AMOS Labs",
            user_id="u-1",
            role="owner",
            scopes=["*"],
            snapshot={"ok": True},
        )

        # Calling resolve_active_tenant_id() with brain=None (as harness.py & jobs.py do) resolves active SQLite tenant
        self.assertEqual(
            company_brain.resolve_active_tenant_id(state_dir=self.root),
            "67955888-1fb8-4b28-baa8-9d02eb36a0b2",
        )

        trace_file = self.root / "organism_traces.jsonl"
        ops_rec = company_brain.export_harness_platform_trace(
            task="Deploy marketplace for bob@example.com using Bearer super_secret_token_99999",
            answer="Verified deployment rollout receipt sha256:77ccd503 across all services.",
            provider="anthropic",
            model="claude-opus-4-6",
            checks=[{"node": "deploy_verified", "status": "passed"}],
            path=trace_file,
        )
        self.assertIsNotNone(ops_rec)
        self.assertEqual(ops_rec["tenant_id"], "67955888-1fb8-4b28-baa8-9d02eb36a0b2")
        self.assertEqual(ops_rec["provider"], "anthropic")
        self.assertEqual(ops_rec["training_payload"]["task_family"], "amosd-platform-ops-verified")
        self.assertTrue(ops_rec["training_payload"]["deidentified"])
        self.assertNotIn("super_secret_token_99999", ops_rec["training_payload"]["user"])
        self.assertNotIn("bob@example.com", ops_rec["training_payload"]["user"])

    def test_routed_frontier_reviewer_auto_applies_to_qwen_coding_jobs_and_respects_offline_mode(self):
        import argparse
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import patch
        import coding_cli
        import harness
        import model_router
        from session import Session

        repo = self.root / "routed-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "app.py").write_text("X = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "init"],
            check=True,
        )

        # Configure routing.json override: frontier Gemini 4 Neon reviews Qwen coding jobs
        model_router.set_role_chain("reviewer", [
            {"provider": "gemini", "model": "gemini-4-neon"},
            {"provider": "amos-qwen", "model": "auto"},
        ])

        sync_stub = SimpleNamespace(
            review_metadata=lambda share: {"enabled": False, "share_patch": share},
            retry_metadata=lambda _, job: dict(job["review_sync"]),
            maybe_start_sync=lambda: None,
            review_state=lambda directory, job: "pending",
            sync_command=lambda argv: 0,
        )
        args = argparse.Namespace(
            repo=str(repo),
            provider="amos-qwen",
            model="auto",
            task="Update X to 2.",
            share_patch=False,
            check=[],
            plan=False,
            effort=None,
            verification=None,
            max_turns=60,
            planner_model=None,
            reviewer_model=None,
        )
        with (
            patch.dict("sys.modules", {"coding_sync": sync_stub}),
            patch.object(jobs, "launch", side_effect=lambda d, ep, **kw: jobs.read_job(d)),
        ):
            receipt = coding_cli.start(args)
            created = jobs.read_job(jobs.job_directory(receipt["id"]))
            self.assertEqual(created["workflow_models"]["coding"], ["amos-qwen", "auto"])
            self.assertEqual(created["workflow_models"]["reviewer"], ["gemini", "gemini-4-neon"])

            # Offline mode falls back cleanly to self-hosted Qwen reviewer
            model_router.set_offline_mode(True)
            offline_receipt = coding_cli.start(args)
            offline_job = jobs.read_job(jobs.job_directory(offline_receipt["id"]))
            self.assertEqual(offline_job["workflow_models"]["reviewer"], ["amos-qwen", "auto"])
            model_router.set_offline_mode(False)

            # harness.queue_job (/edit & Desktop handoffs) also picks up routed frontier reviewer
            config_path = harness.HERE / "providers.json"
            config = model_router.load_providers_config(config_path)
            session = Session(self.root / "desktop-session.json", load=False)
            session.workspaces["coding"] = str(repo)
            q_args = SimpleNamespace(
                repo=repo, session="desktop-session", profiles=config_path,
                max_turns=40, keep_awake=False, web=False, mcp=[], check=[], github=None,
            )
            queued = harness.queue_job(q_args, config, session, "coding", "Update X to 2.\n" + "Criteria. " * 200, edit=True)
            self.assertEqual(queued["workflow_models"]["reviewer"], ["gemini", "gemini-4-neon"])

    def test_apply_edit_creates_nested_new_files_recovers_xml_empty_old_and_allows_parallel_remote_cli_slots(self):
        from contextlib import ExitStack
        import harness

        repo = self.root / "edit-repo"
        repo.mkdir()
        ws = harness.Workspace(repo, [], None, None)

        # 1) Omitting old creates nested file and parent directories
        res1 = ws.apply_edit(path="src/app/up/route.ts", new="export const GET = () => new Response('ok');\n")
        self.assertIn("Edited src/app/up/route.ts", res1)
        self.assertEqual((repo / "src/app/up/route.ts").read_text(), "export const GET = () => new Response('ok');\n")

        # 2) Recover llama-server XML tool parser merge when <parameter=old></parameter> is empty
        res2 = ws.apply_edit(
            path="tests/unit/new_suite.py",
            old="</parameter>\n<parameter=new>\nimport unittest\n",
            new="",
        )
        self.assertIn("Edited tests/unit/new_suite.py", res2)
        self.assertEqual((repo / "tests/unit/new_suite.py").read_text(), "import unittest\n")

        # 3) Multi-slot remote coding_cli jobs acquire up to 4 concurrent worker slots without blocking
        jobs_root = self.root / "parallel-jobs"
        with ExitStack() as stack:
            for idx in range(4):
                d = jobs_root / f"job-{idx}"
                d.mkdir(parents=True)
                stack.enter_context(jobs.execution_slot(d, {"coding_cli": True, "provider": "amos-qwen"}))




if __name__ == "__main__":
    unittest.main()
