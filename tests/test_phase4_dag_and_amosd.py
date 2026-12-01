import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

import amosd
import company_brain
import dag_runner


class Phase4DagAndAmosdTest(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root),
            "AMOS_STATE_DIR": "",
            "AMOS_PROVIDERS_OVERRIDE": "",
            "AMOS_LAZY_TOOLPACKS": "",
        })
        self._env.start()
        self.brain = company_brain.CompanyBrain(self.root / "brain.sqlite3")
        self.dags = dag_runner.DAGStore(self.root / "dags.sqlite3", brain=self.brain)

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def test_dag_cycle_and_missing_dependency_rejected(self):
        with self.assertRaises(ValueError):
            self.dags.create_dag("Cycle", "obj", [
                {"name": "a", "depends_on": ["b"]},
                {"name": "b", "depends_on": ["a"]},
            ])
        with self.assertRaises(ValueError):
            self.dags.create_dag("Missing", "obj", [
                {"name": "a", "depends_on": ["ghost"]},
            ])

    def test_dag_parallel_fanout_approval_gate_completion_and_organism_trace(self):
        dispatched = []

        def fake_dispatcher(dag, node):
            dispatched.append(node["name"])
            return {"status": "running", "job_id": f"job-{node['name']}"}

        job_states = {}

        def fake_poll(job_id):
            return job_states.get(job_id)

        dag_id = self.dags.create_dag(
            "Ship Feature Across Repos",
            "Plan, implement in parallel, review, approve, notify",
            [
                {"name": "plan", "agent": "planner", "energy_cost": 10},
                {"name": "backend", "agent": "coding", "depends_on": ["plan"], "energy_cost": 20},
                {"name": "frontend", "agent": "coding", "depends_on": ["plan"], "energy_cost": 20},
                {"name": "review", "agent": "reviewer", "depends_on": ["backend", "frontend"], "energy_cost": 15},
                {"name": "deploy_gate", "kind": "approval_gate", "depends_on": ["review"]},
                {"name": "announce", "kind": "notify", "depends_on": ["deploy_gate"], "energy_cost": 5},
            ],
            tenant_id="tenant-amos",
            energy_budget=100,
        )
        trace_file = self.root / "organism.jsonl"

        # Tick 1: only 'plan' dispatches.
        d = self.dags.tick(dag_id, dispatcher=fake_dispatcher, poll_job=fake_poll, now=100.0, trace_path=trace_file)
        self.assertEqual(dispatched, ["plan"])
        self.assertEqual(d["energy_spent"], 10)

        # Complete plan -> backend and frontend fan out in parallel.
        job_states["job-plan"] = {"status": "completed", "summary": "Plan ready"}
        d = self.dags.tick(dag_id, dispatcher=fake_dispatcher, poll_job=fake_poll, now=110.0, trace_path=trace_file)
        self.assertEqual(dispatched, ["plan", "backend", "frontend"])
        self.assertEqual(d["energy_spent"], 50)

        # Complete backend & frontend -> review runs.
        job_states["job-backend"] = {"status": "completed"}
        job_states["job-frontend"] = {"status": "completed"}
        d = self.dags.tick(dag_id, dispatcher=fake_dispatcher, poll_job=fake_poll, now=120.0, trace_path=trace_file)
        self.assertEqual(dispatched, ["plan", "backend", "frontend", "review"])

        # Complete review -> approval_gate pauses DAG and enqueues urgent inbox decision.
        job_states["job-review"] = {"status": "completed"}
        d = self.dags.tick(dag_id, dispatcher=fake_dispatcher, poll_job=fake_poll, now=130.0, trace_path=trace_file)
        self.assertEqual(d["status"], "awaiting_approval")
        inbox_open = self.brain.list_inbox(status="open")
        self.assertTrue(any(item["kind"] == "approval_gate" and item["priority"] == "urgent" for item in inbox_open))

        # Approve gate -> announce runs, DAG completes, and Organism trace is exported.
        self.dags.approve_gate(dag_id, "deploy_gate", approved=True, note="Ship it")
        d = self.dags.tick(dag_id, dispatcher=fake_dispatcher, poll_job=fake_poll, now=140.0, trace_path=trace_file)
        self.assertEqual(d["status"], "completed")
        self.assertEqual(d["energy_spent"], 70)
        traces = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["verifier_outcome"], "passed")
        self.assertEqual(traces[0]["energy_spent"], 70)

    def test_dag_enforces_energy_budget_and_wall_clock_guardrails(self):
        dag_id = self.dags.create_dag(
            "Tight Energy",
            "Should stop before expensive step",
            [
                {"name": "cheap", "kind": "notify", "energy_cost": 10},
                {"name": "expensive", "agent": "coding", "depends_on": ["cheap"], "energy_cost": 50},
            ],
            energy_budget=30,
        )
        d = self.dags.tick(dag_id, now=100.0)
        self.assertEqual(d["status"], "running")
        d = self.dags.tick(dag_id, now=105.0)
        self.assertEqual(d["status"], "budget_exhausted")
        self.assertTrue(any(i["kind"] == "budget_exhausted" for i in self.brain.list_inbox(status="open")))

        # Wall-clock exhaustion test:
        dag_wc = self.dags.create_dag(
            "Short Clock", "Timeout test", [{"name": "step1", "agent": "coding"}], wall_clock_budget_s=60.0
        )
        self.dags.tick(dag_wc, now=1000.0)
        # Without a dispatcher, agent node must NOT fabricate a fake local-... running job.
        self.assertEqual(self.dags.get_dag(dag_wc)["nodes"][0]["status"], "pending")
        d2 = self.dags.tick(dag_wc, now=1100.0)
        self.assertEqual(d2["status"], "budget_exhausted")

    def test_concurrent_ticks_claim_agent_node_exactly_once(self):
        from concurrent.futures import ThreadPoolExecutor

        dispatched = []

        def fake_dispatcher(dag, node):
            dispatched.append(node["name"])
            return {"status": "running", "job_id": "012345abcdef"}

        dag_id = self.dags.create_dag("Concurrent", "race test", [{"name": "only_once", "agent": "coding", "energy_cost": 15}])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.dags.tick(dag_id, dispatcher=fake_dispatcher, now=500.0), range(4)))
        self.assertEqual(dispatched, ["only_once"])
        self.assertEqual(self.dags.get_dag(dag_id)["energy_spent"], 15)

    def test_amosd_supervisor_tick_and_authenticated_loopback_api(self):
        sup = amosd.Supervisor(brain=self.brain, dags=self.dags, enable_desktop_notify=False)
        status = sup.tick(now=50000.0)
        self.assertEqual(status["ticks"], 1)
        self.assertIn("executive_brief", status["routines_ran"])

        server, token = amosd.start_control_server(sup, port=0, token="test-secret-token")
        try:
            port = server.server_port
            # Unauthenticated request must return 401.
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # Authenticated GET /status & /inbox & POST /tick succeed.
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/status",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode())
            self.assertEqual(body["ticks"], 1)
            self.assertGreaterEqual(body["open_inbox"], 1)

            tick_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/tick",
                data=b"",
                method="POST",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(tick_req, timeout=5) as resp:
                ticked = json.loads(resp.read().decode())
            self.assertEqual(ticked["ticks"], 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_default_job_dispatcher_persists_valid_job_and_session(self):
        import jobs
        from session import Session

        dag_id = self.dags.create_dag(
            "Real Dispatch Contract",
            "Verify persisted job & session schema",
            [{"name": "inspect", "agent": "coding", "task": "Inspect files", "repo": str(self.root)}],
        )
        dag = self.dags.get_dag(dag_id)
        node = dag["nodes"][0]
        launched = []

        def fake_launch(directory, entry_point, **kwargs):
            launched.append((directory, entry_point))
            return jobs.read_job(directory)

        with patch.object(jobs, "launch", side_effect=fake_launch):
            result = amosd.default_job_dispatcher(dag, node)

        self.assertEqual(result["status"], "running")
        self.assertRegex(result["job_id"], r"^[0-9a-f]{12}$")
        self.assertEqual(len(launched), 1)
        job_dir, entry = launched[0]
        self.assertEqual(entry.name, "harness.py")
        persisted_job = jobs.read_job(job_dir)
        for required_key in ("agent", "task", "repo", "provider", "model", "profiles", "orchestrator",
                             "github", "web", "mcp", "max_turns", "checks", "resume"):
            self.assertIn(required_key, persisted_job)
        loaded_session = Session(job_dir / "session.json")
        self.assertEqual(loaded_session.mode, "coding")
        self.assertEqual(loaded_session.repo, str(self.root.resolve()))

    def test_watchdog_recency_cutoff_dag_exemption_and_auto_resolve(self):
        now = 1_800_000_000.0
        sup = amosd.Supervisor(
            brain=self.brain,
            dags=self.dags,
            enable_desktop_notify=False,
            watchdog_max_age_seconds=3600.0,
        )
        dag_id = self.dags.create_dag(
            "Active DAG",
            "Track active job even if older than cutoff",
            [{"name": "step1", "agent": "coding"}],
        )
        with self.dags._connect() as conn:
            conn.execute(
                "UPDATE dag_nodes SET status = 'running', job_id = ? WHERE dag_id = ?",
                ("bbbbbbbbbbbb", dag_id),
            )

        fake_jobs = [
            {"id": "aaaaaaaaaaaa", "agent": "coding", "status": "blocked", "updated": now - 7200.0, "detail": "Old stale job"},
            {"id": "bbbbbbbbbbbb", "agent": "coding", "status": "blocked", "updated": now - 7200.0, "detail": "Stale but active DAG"},
            {"id": "cccccccccccc", "agent": "coding", "status": "awaiting_answer", "updated": now - 300.0, "detail": "Fresh question"},
        ]
        with patch.object(amosd, "scan_all_jobs", return_value=fake_jobs):
            notified = sup._watch_jobs(now=now)

        notified_ids = {jid for jid, _ in notified}
        self.assertNotIn("aaaaaaaaaaaa", notified_ids)
        self.assertIn("bbbbbbbbbbbb", notified_ids)
        self.assertIn("cccccccccccc", notified_ids)

        # When cccccccccccc completes, its open watchdog alert auto-resolves.
        completed_jobs = [
            {"id": "cccccccccccc", "agent": "coding", "status": "completed", "updated": now + 10.0},
        ]
        with patch.object(amosd, "scan_all_jobs", return_value=completed_jobs):
            sup._watch_jobs(now=now + 10.0)
        open_refs = {item["ref_id"] for item in self.brain.list_inbox(status="open") if item["source"] == "amosd:job_watchdog"}
        self.assertNotIn("cccccccccccc", open_refs)
        self.assertIn("bbbbbbbbbbbb", open_refs)

    def test_local_providers_override_deep_merge_and_isolation(self):
        import model_router

        base_path = self.root / "providers.json"
        override_path = self.root / "providers.local.json"
        base_path.write_text(json.dumps({
            "profiles": {
                "amos-local": {"url": "https://amos.your-tailnet.ts.net/v1", "model": "qwen3.8-27b-128k"},
                "local": {"url": "http://127.0.0.1:8080/v1", "model": "local-m"},
            },
            "brave": {"aws_secret": "", "backend": "amos"},
        }), encoding="utf-8")
        override_path.write_text(json.dumps({
            "profiles": {
                "amos-local": {"url": "https://my-box.example.ts.net/v1"},
            },
            "brave": {"aws_secret": "org/secret"},
        }), encoding="utf-8")

        # Without override_path or env, non-default base_path does not pick up developer's home config.
        isolated = model_router.load_providers_config(base_path)
        self.assertEqual(isolated["profiles"]["amos-local"]["url"], "https://amos.your-tailnet.ts.net/v1")

        # Explicit override_path deep-merges cleanly without clobbering sibling keys.
        merged = model_router.load_providers_config(base_path, override_path=override_path)
        self.assertEqual(merged["profiles"]["amos-local"]["url"], "https://my-box.example.ts.net/v1")
        self.assertEqual(merged["profiles"]["amos-local"]["model"], "qwen3.8-27b-128k")
        self.assertEqual(merged["profiles"]["local"]["url"], "http://127.0.0.1:8080/v1")
        self.assertEqual(merged["brave"]["aws_secret"], "org/secret")
        self.assertEqual(merged["brave"]["backend"], "amos")

        # AMOS_PROVIDERS_OVERRIDE env var also applies cleanly, and missing explicit override raises.
        with patch.dict(os.environ, {"AMOS_PROVIDERS_OVERRIDE": str(override_path)}):
            env_merged = model_router.load_providers_config(base_path)
        self.assertEqual(env_merged["profiles"]["amos-local"]["url"], "https://my-box.example.ts.net/v1")
        with self.assertRaises(FileNotFoundError):
            model_router.load_providers_config(base_path, override_path=self.root / "missing.json")

    def test_toolpacks_auto_mode_and_state_dir_compatibility(self):
        import model_router
        import session as session_mod
        import tool_packs

        cfg = {"tool_packs": {"mode": "auto"}}
        local_profile = {"self_hosted": True}
        cloud_profile = {"url": "https://generativelanguage.googleapis.com/v1beta/openai"}
        self.assertTrue(tool_packs.should_use_lazy_toolpacks(None, cfg, local_profile))
        self.assertFalse(tool_packs.should_use_lazy_toolpacks(None, cfg, cloud_profile))

        sess = session_mod.Session(self.root / "sess.json", load=False)
        sess.agent_settings["__toolpacks__"] = {"mode": "off"}
        self.assertFalse(tool_packs.should_use_lazy_toolpacks(sess, cfg, local_profile))
        sess.agent_settings["__toolpacks__"] = {"mode": "on"}
        self.assertTrue(tool_packs.should_use_lazy_toolpacks(sess, cfg, cloud_profile))

        with patch.dict(os.environ, {"AMOS_LAZY_TOOLPACKS": "0"}):
            self.assertFalse(tool_packs.should_use_lazy_toolpacks(sess, cfg, local_profile))

        # State directory defaults to coding-harness for backward compat, switches if amos-agent-cli exists.
        self.assertEqual(session_mod.state_directory(), self.root / "coding-harness")
        self.assertEqual(model_router.state_directory(), self.root / "coding-harness")
        (self.root / "amos-agent-cli").mkdir()
        self.assertEqual(session_mod.state_directory(), self.root / "amos-agent-cli")
        self.assertEqual(company_brain.state_directory(), self.root / "amos-agent-cli")
        with patch.dict(os.environ, {"AMOS_STATE_DIR": str(self.root / "custom-state")}):
            self.assertEqual(session_mod.state_directory(), self.root / "custom-state")


if __name__ == "__main__":
    unittest.main()
