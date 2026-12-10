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
            [{"name": "inspect", "agent": "coding", "task": "Inspect files", "effort": "high", "repo": str(self.root)}],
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
        self.assertEqual(persisted_job["effort"], "high")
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

    def test_crash_window_recovery_across_all_dispatch_phases(self):
        import jobs

        # Case A: Crash AFTER claiming 'dispatching' (with pre-allocated job_id & energy) and BEFORE job creation on disk.
        dag_a = self.dags.create_dag(
            "Crash Before Create",
            "Recover dispatching node when job dir does not exist",
            [{"name": "step1", "agent": "coding", "energy_cost": 15}],
            energy_budget=50,
        )
        node_a = self.dags.get_dag(dag_a)["nodes"][0]
        pre_id = "111111111111"
        claim = self.dags._claim_node(dag_a, node_a["id"], "dispatching", energy_cost=15, job_id=pre_id, now=100.0)
        self.assertEqual(claim, "claimed")
        with self.dags._connect() as conn:
            conn.execute("UPDATE dags SET status = 'running', started_at = 100.0 WHERE id = ?", (dag_a,))

        re_dispatched = []
        job_states = {}

        def recover_dispatcher(dag, node):
            re_dispatched.append(node["job_id"])
            job_states[node["job_id"]] = {"status": "running"}
            return {"status": "running", "job_id": node["job_id"]}

        # Tick 1 after restart: poll_job returns None -> cleanly re-dispatches with same job_id and NO double energy charge.
        d = self.dags.tick(dag_a, dispatcher=recover_dispatcher, poll_job=lambda jid: job_states.get(jid), now=105.0)
        self.assertEqual(re_dispatched, [pre_id])
        self.assertEqual(d["energy_spent"], 15)
        self.assertEqual(d["nodes"][0]["status"], "running")
        self.assertEqual(d["nodes"][0]["job_id"], pre_id)

        # Case B: Crash AFTER jobs.create_job wrote 'created' job.json on disk and BEFORE jobs.launch().
        dag_b = self.dags.create_dag(
            "Crash After Stage Before Launch",
            "Idempotently launch staged created job",
            [{"name": "step1", "agent": "coding", "task": "Run checks", "repo": str(self.root), "energy_cost": 10}],
        )
        node_b = self.dags.get_dag(dag_b)["nodes"][0]
        staged_id = "222222222222"
        self.assertEqual(
            self.dags._claim_node(dag_b, node_b["id"], "dispatching", energy_cost=10, job_id=staged_id, now=200.0),
            "claimed",
        )
        with self.dags._connect() as conn:
            conn.execute("UPDATE dags SET status = 'running', started_at = 200.0 WHERE id = ?", (dag_b,))
        staged_dir = jobs.job_directory(staged_id)
        staged_dir.mkdir(parents=True, exist_ok=True)
        jobs.save_job(staged_dir, {"id": staged_id, "owner": f"dag:{dag_b}", "status": "created", "agent": "coding"})

        launched_dirs = []

        def fake_launch(directory, entry_point, **kwargs):
            launched_dirs.append(directory.name)
            j = jobs.read_job(directory)
            jobs.save_job(directory, j, status="queued")
            return j

        with patch.object(jobs, "launch", side_effect=fake_launch):
            d_b = self.dags.tick(
                dag_b,
                dispatcher=amosd.default_job_dispatcher,
                poll_job=lambda jid: jobs.inspect_job(jobs.job_directory(jid)) if (jobs.job_directory(jid) / "job.json").exists() else None,
                now=205.0,
            )
        self.assertEqual(launched_dirs, [staged_id])
        self.assertEqual(d_b["nodes"][0]["status"], "running")
        self.assertEqual(d_b["nodes"][0]["job_id"], staged_id)

        # Case C: Crash AFTER launch ('running' on disk) and BEFORE dag_nodes updated from 'dispatching' -> 'running'.
        dag_c = self.dags.create_dag("Crash After Launch", "Adopt running job without re-dispatch", [{"name": "step1", "agent": "coding"}])
        node_c = self.dags.get_dag(dag_c)["nodes"][0]
        live_id = "333333333333"
        self.assertEqual(
            self.dags._claim_node(dag_c, node_c["id"], "dispatching", energy_cost=10, job_id=live_id, now=300.0),
            "claimed",
        )
        with self.dags._connect() as conn:
            conn.execute("UPDATE dags SET status = 'running', started_at = 300.0 WHERE id = ?", (dag_c,))
        c_dispatches = []
        c_states = {live_id: {"status": "running"}}
        d_c = self.dags.tick(
            dag_c,
            dispatcher=lambda dag, node: c_dispatches.append(node) or {"status": "running", "job_id": live_id},
            poll_job=lambda jid: c_states.get(jid),
            now=305.0,
        )
        self.assertEqual(c_dispatches, [])
        self.assertEqual(d_c["nodes"][0]["status"], "running")
        c_states[live_id] = {"status": "completed", "result": "All done"}
        d_c2 = self.dags.tick(dag_c, dispatcher=lambda *a: {}, poll_job=lambda jid: c_states.get(jid), now=310.0)
        self.assertEqual(d_c2["status"], "completed")
        self.assertEqual(d_c2["nodes"][0]["result_summary"], "All done")

        # Case D: Legacy orphaned running row with empty job_id fails cleanly instead of wedging.
        dag_d = self.dags.create_dag("Legacy Orphan", "Fail orphaned row", [{"name": "orphan", "agent": "coding"}])
        with self.dags._connect() as conn:
            conn.execute("UPDATE dags SET status = 'running', started_at = 400.0 WHERE id = ?", (dag_d,))
            conn.execute("UPDATE dag_nodes SET status = 'running', job_id = '' WHERE dag_id = ?", (dag_d,))
        d_d = self.dags.tick(dag_d, poll_job=lambda jid: None, now=405.0)
        self.assertEqual(d_d["status"], "failed")
        self.assertIn("no persisted job_id", d_d["nodes"][0]["result_summary"])

    def test_per_node_provider_model_and_upstream_summary_handoff(self):
        import jobs

        dag_id = self.dags.create_dag(
            "Cross-Model Pipeline",
            "Frontier plans, Qwen executes, different model reviews",
            [
                {"name": "plan", "agent": "planner", "provider": "google", "model": "gemini-3.5-pro", "task": "Draft plan", "repo": str(self.root)},
                {"name": "work", "agent": "coding", "provider": "amos-local", "model": "qwen3.8-27b-128k", "depends_on": ["plan"], "task": "Execute plan", "repo": str(self.root)},
                {"name": "review", "agent": "reviewer", "provider": "openai", "model": "gpt-6.2-astra", "depends_on": ["work"], "task": "Review result", "repo": str(self.root)},
            ],
        )

        dispatched_jobs = {}

        def fake_launch(directory, entry_point, **kwargs):
            j = jobs.read_job(directory)
            jobs.save_job(directory, j, status="running")
            dispatched_jobs[j["id"]] = j
            return j

        def poll_from_disk(jid):
            d = jobs.job_directory(jid)
            return jobs.read_job(d) if (d / "job.json").exists() else None

        with patch.object(jobs, "launch", side_effect=fake_launch):
            d1 = self.dags.tick(dag_id, dispatcher=amosd.default_job_dispatcher, poll_job=poll_from_disk, now=100.0)
            plan_jid = d1["nodes"][0]["job_id"]
            self.assertEqual(dispatched_jobs[plan_jid]["provider"], "google")
            self.assertEqual(dispatched_jobs[plan_jid]["model"], "gemini-3.5-pro")

            jobs.save_job(jobs.job_directory(plan_jid), dispatched_jobs[plan_jid], status="completed", result="Step 1: update billing copy")
            d2 = self.dags.tick(dag_id, dispatcher=amosd.default_job_dispatcher, poll_job=poll_from_disk, now=110.0)
            work_jid = d2["nodes"][1]["job_id"]
            self.assertEqual(dispatched_jobs[work_jid]["provider"], "amos-local")
            self.assertEqual(dispatched_jobs[work_jid]["model"], "qwen3.8-27b-128k")
            self.assertIn("Step 1: update billing copy", dispatched_jobs[work_jid]["task"])

            jobs.save_job(jobs.job_directory(work_jid), dispatched_jobs[work_jid], status="completed", result="Updated copy and passed tests")
            d3 = self.dags.tick(dag_id, dispatcher=amosd.default_job_dispatcher, poll_job=poll_from_disk, now=120.0)
            review_jid = d3["nodes"][2]["job_id"]
            self.assertEqual(dispatched_jobs[review_jid]["provider"], "openai")
            self.assertEqual(dispatched_jobs[review_jid]["model"], "gpt-6.2-astra")
            self.assertIn("Updated copy and passed tests", dispatched_jobs[review_jid]["task"])

    def test_amosd_bidirectional_comms_http_api(self):
        import fcntl
        import jobs

        dispatched = []
        held_locks = []

        def fake_dispatcher(dag, node):
            jid = node["job_id"]
            dispatched.append((dag["id"], node["name"], jid))
            d = jobs.job_directory(jid)
            d.mkdir(parents=True, exist_ok=True)
            lock_f = (d / "worker.lock").open("a")
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held_locks.append(lock_f)
            jobs.save_job(d, {
                "id": jid,
                "owner": f"dag:{dag['id']}",
                "agent": node["agent"],
                "status": "running",
                "provider": node.get("provider") or "amos-local",
                "model": node.get("model") or "qwen3.8-27b-128k",
                "repo": node.get("repo") or str(self.root),
                "task": node.get("task") or dag["objective"],
                "progress": "working",
                "detail": "",
                "result": "",
                "questions": [],
            })
            return {"status": "running", "job_id": jid}

        sup = amosd.Supervisor(brain=self.brain, dags=self.dags, dispatcher=fake_dispatcher, enable_desktop_notify=False)
        server, token = amosd.start_control_server(sup, port=0, token="comms-secret")
        try:
            port = server.server_port

            # 1. POST /ask dispatches a tracked single-node DAG and returns dag_id + job_id.
            ask_res = amosd.daemon_api_request(
                "POST",
                "/ask",
                {"prompt": "Summarize today's priorities", "agent": "orchestrator", "repo": str(self.root)},
                port=port,
                token=token,
            )
            self.assertRegex(ask_res["dag_id"], r"^[0-9a-f]{12}$")
            self.assertRegex(ask_res["job_id"], r"^[0-9a-f]{12}$")
            self.assertEqual(ask_res["status"], "running")

            # 2. GET /dags/<id> and GET /jobs/<id>.
            dag_res = amosd.daemon_api_request("GET", f"/dags/{ask_res['dag_id']}", port=port, token=token)
            self.assertEqual(dag_res["dag"]["id"], ask_res["dag_id"])
            job_res = amosd.daemon_api_request("GET", f"/jobs/{ask_res['job_id']}", port=port, token=token)
            self.assertEqual(job_res["job"]["id"], ask_res["job_id"])
            self.assertEqual(job_res["job"]["agent"], "orchestrator")
            self.assertEqual(job_res["job"]["status"], "running")

            # 3. POST /jobs/<id>/steer queues live guidance.
            steer_res = amosd.daemon_api_request(
                "POST",
                f"/jobs/{ask_res['job_id']}/steer",
                {"message": "Focus on urgent customer items first"},
                port=port,
                token=token,
            )
            self.assertEqual(steer_res["queued_guidance"], 1)

            # 4. POST /jobs/<id>/answer resumes a worker awaiting an answer and auto-resolves its watchdog alert.
            for lf in held_locks:
                lf.close()
            held_locks.clear()
            job_dir = jobs.job_directory(ask_res["job_id"])
            jdata = jobs.read_job(job_dir)
            jobs.save_job(job_dir, jdata, status="awaiting_answer", questions=[{"id": "q1", "text": "Which tenant?"}])
            self.brain.enqueue_decision(
                source="amosd:job_watchdog",
                kind="awaiting_answer",
                priority="urgent",
                title="Worker awaiting answer",
                detail="Which tenant?",
                ref_id=ask_res["job_id"],
            )
            answered_calls = []

            def fake_answer_launch(directory, entry_point, **kwargs):
                answered_calls.append(kwargs.get("answer"))
                lock_f = (directory / "worker.lock").open("a")
                fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held_locks.append(lock_f)
                j = jobs.read_job(directory)
                jobs.save_job(directory, j, status="queued")
                return j

            with patch.object(jobs, "launch", side_effect=fake_answer_launch):
                ans_res = amosd.daemon_api_request(
                    "POST",
                    f"/jobs/{ask_res['job_id']}/answer",
                    {"answer": "Tenant A"},
                    port=port,
                    token=token,
                )
            self.assertEqual(answered_calls, [("q1", "Tenant A")])
            self.assertEqual(ans_res["job"]["status"], "queued")
            open_watchdog = [
                i for i in self.brain.list_inbox(status="open")
                if i["source"] == "amosd:job_watchdog" and i["ref_id"] == ask_res["job_id"]
            ]
            self.assertEqual(open_watchdog, [])

            # 5. POST /dags with approval gate -> POST /dags/<id>/gates/<gate> approves & completes.
            dag_create = amosd.daemon_api_request(
                "POST",
                "/dags",
                {
                    "title": "Decision Gate Flow",
                    "objective": "Approve then notify",
                    "nodes": [
                        {"name": "approve_send", "kind": "approval_gate", "task": "Approve customer email"},
                        {"name": "notify_done", "kind": "notify", "depends_on": ["approve_send"], "task": "Sent"},
                    ],
                },
                port=port,
                token=token,
            )
            self.assertEqual(dag_create["dag"]["status"], "awaiting_approval")
            gate_res = amosd.daemon_api_request(
                "POST",
                f"/dags/{dag_create['dag_id']}/gates/approve_send",
                {"approved": True, "note": "Looks great"},
                port=port,
                token=token,
            )
            self.assertEqual(gate_res["dag"]["status"], "completed")

            # 6. POST /inbox/<id>/resolve resolves an open inbox item.
            inbox_id = self.brain.enqueue_decision(source="test", kind="review", priority="normal", title="Check report")
            res_out = amosd.daemon_api_request(
                "POST",
                f"/inbox/{inbox_id}/resolve",
                {"resolution": "Reviewed and closed"},
                port=port,
                token=token,
            )
            self.assertTrue(res_out["resolved"])

            # 7. Error handling: 400 on bad prompt, 404 on unknown DAG, 401 on wrong token.
            with self.assertRaises(RuntimeError) as ctx_400:
                amosd.daemon_api_request("POST", "/ask", {"prompt": "   "}, port=port, token=token)
            self.assertIn("HTTP 400", str(ctx_400.exception))

            with self.assertRaises(RuntimeError) as ctx_404:
                amosd.daemon_api_request("GET", "/dags/doesnotexist", port=port, token=token)
            self.assertIn("HTTP 404", str(ctx_404.exception))

            with self.assertRaises(RuntimeError) as ctx_401:
                amosd.daemon_api_request("GET", "/status", port=port, token="wrong-token")
            self.assertIn("HTTP 401", str(ctx_401.exception))
        finally:
            for lf in held_locks:
                lf.close()
            server.shutdown()
            server.server_close()

    def test_execute_job_stage_uses_load_providers_config(self):
        import inspect
        import harness

        src = inspect.getsource(harness.execute_job_stage)
        self.assertIn("model_router.load_providers_config(profile_path)", src)
        self.assertNotIn("json.loads(profile_path.read_text())", src)

    def test_http_validation_limits_legacy_migration_proxy_bypass_and_cli(self):
        import io
        import sqlite3
        from contextlib import redirect_stdout

        # 1. Legacy SQLite schema missing provider/model columns upgrades cleanly.
        legacy_db = self.root / "legacy_dags.sqlite3"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE dags (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, objective TEXT NOT NULL,
                tenant_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
                energy_budget INTEGER NOT NULL DEFAULT 100, energy_spent INTEGER NOT NULL DEFAULT 0,
                wall_clock_budget_s REAL NOT NULL DEFAULT 3600.0, started_at REAL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE dag_nodes (
                id TEXT PRIMARY KEY, dag_id TEXT NOT NULL, name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'agent', agent TEXT NOT NULL DEFAULT 'coding',
                task TEXT NOT NULL DEFAULT '', repo TEXT NOT NULL DEFAULT '',
                depends_on TEXT NOT NULL DEFAULT '[]', energy_cost INTEGER NOT NULL DEFAULT 10,
                status TEXT NOT NULL DEFAULT 'pending', job_id TEXT NOT NULL DEFAULT '',
                result_summary TEXT NOT NULL DEFAULT '', inbox_item_id TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            );
            """
        )
        conn.commit()
        conn.close()
        upgraded = dag_runner.DAGStore(legacy_db, brain=self.brain)
        uid = upgraded.create_dag("Upgraded", "test", [{"name": "s1", "kind": None, "provider": "google", "model": "gemini-3.5-pro"}])
        self.assertEqual(upgraded.get_dag(uid)["nodes"][0]["kind"], "agent")
        self.assertEqual(upgraded.get_dag(uid)["nodes"][0]["provider"], "google")

        # 2. Invalid dispatcher status fails node cleanly instead of stalling.
        bad_dag = self.dags.create_dag("Bad Status", "test", [{"name": "s1", "agent": "coding"}])
        d_bad = self.dags.tick(bad_dag, dispatcher=lambda dag, node: {"status": "weird_state", "job_id": node["job_id"]}, now=10.0)
        self.assertEqual(d_bad["status"], "failed")
        self.assertIn("invalid status", d_bad["nodes"][0]["result_summary"])

        # 3. HTTP input validation (malformed types, non-finite budgets, path traversal, 413, proxy bypass).
        sup = amosd.Supervisor(
            brain=self.brain,
            dags=self.dags,
            dispatcher=lambda dag, node: {"status": "running", "job_id": node["job_id"]},
            enable_desktop_notify=False,
        )
        server, token = amosd.start_control_server(sup, port=0, token="sec-token")
        try:
            port = server.server_port
            bad_payloads = [
                ("/dags", {"title": 123, "nodes": [{"name": "a"}]}),
                ("/dags", {"title": "Bad Nodes", "nodes": ["not-a-dict"]}),
                ("/dags", {"title": "Bad Dep", "nodes": [{"name": "a", "depends_on": "abc"}]}),
                ("/dags", {"title": "NaN Clock", "nodes": [{"name": "a"}], "wall_clock_budget_s": "nan"}),
                ("/dags", {"title": "Bool Budget", "nodes": [{"name": "a"}], "energy_budget": True}),
                ("/ask", {"prompt": "hi", "wall_clock_budget_s": float("inf")}),
                ("/ask", {"prompt": "hi", "title": 999}),
            ]
            for endpoint, payload in bad_payloads:
                with self.assertRaises(RuntimeError, msg=f"Expected 400 for {endpoint} {payload}") as ctx:
                    # Handle NaN/Inf via raw json if needed; standard json.dumps allows Infinity by default.
                    amosd.daemon_api_request("POST", endpoint, payload, port=port, token=token)
                self.assertIn("HTTP 400", str(ctx.exception))

            # Non-string question_id on /jobs/<id>/answer returns 400 (not silent fallback).
            import jobs as jobs_mod
            qid_job = "abcdef123456"
            qdir = jobs_mod.job_directory(qid_job)
            qdir.mkdir(parents=True, exist_ok=True)
            jobs_mod.save_job(qdir, {"id": qid_job, "owner": "test", "status": "awaiting_answer", "questions": [{"id": "q1", "text": "?"}]})
            with self.assertRaises(RuntimeError) as ctx_qid:
                amosd.daemon_api_request("POST", f"/jobs/{qid_job}/answer", {"answer": "yes", "question_id": 123}, port=port, token=token)
            self.assertIn("HTTP 400", str(ctx_qid.exception))

            # Path traversal job_id rejected with 400.
            with self.assertRaises(RuntimeError) as ctx_trav:
                amosd.daemon_api_request("GET", "/jobs/..%2F..%2Fetc", port=port, token=token)
            self.assertIn("HTTP 400", str(ctx_trav.exception))

            # Oversized body (>256 KiB) rejected with 413.
            big_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ask",
                data=(b"{" + b" " * (amosd.MAX_REQUEST_BODY_BYTES + 10) + b"}"),
                method="POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with self.assertRaises(urllib.error.HTTPError) as ctx_413:
                opener.open(big_req, timeout=5)
            try:
                self.assertEqual(ctx_413.exception.code, 413)
            finally:
                ctx_413.exception.close()

            # Loopback client ignores HTTP_PROXY so Bearer token is never sent to a proxy.
            with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                st = amosd.daemon_api_request("GET", "/status", port=port, token=token)
            self.assertIn("ticks", st)

            # CLI subcommands (ask, dags, inbox) against live loopback server.
            with patch.object(amosd, "load_or_create_token", return_value=token):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = amosd.main(["ask", "Check morning status", "--port", str(port)])
                self.assertEqual(rc, 0)
                asked = json.loads(buf.getvalue())
                self.assertIn("dag_id", asked)

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = amosd.main(["dags", asked["dag_id"], "--port", str(port)])
                self.assertEqual(rc2, 0)
                self.assertEqual(json.loads(buf2.getvalue())["dag"]["id"], asked["dag_id"])

                item_id = self.brain.enqueue_decision(source="cli-test", kind="note", priority="normal", title="Test CLI resolve")
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = amosd.main(["inbox", "--resolve", item_id, "Done via CLI", "--port", str(port)])
                self.assertEqual(rc3, 0)
                self.assertTrue(json.loads(buf3.getvalue())["resolved"])
        finally:
            server.shutdown()
            server.server_close()

    def test_harness_daemon_ask_and_dag_show_slash_commands(self):
        import argparse
        import io
        from contextlib import redirect_stderr, redirect_stdout
        import harness
        import session as session_mod

        dag_id = self.dags.create_dag("Slash Test", "Verify /dag show", [{"name": "step1", "agent": "coding", "provider": "amos-local", "model": "qwen3.8-27b-128k"}])
        args = argparse.Namespace(
            agent="orchestrator", repo=self.root, provider="amos-local", model="qwen3.8-27b-128k",
            background=False, background_edit=False, mail=False, private=False, check=[], github=None,
            web=False, mcp=[], bash=False, effort="medium", verification="standard", thinking_preview=False,
            max_turns=10, profiles=harness.HERE / "providers.json",
            planner=None, planner_model=None, session="test-sess", resume_on_start=False,
            log=argparse.Namespace(exit_reason=""),
        )
        sess = session_mod.Session(self.root / "interactive_sess.json", load=False)
        config = {"profiles": {"amos-local": {"model": "qwen3.8-27b-128k"}}, "routing": {}}

        class FakeConversations:
            def names(self):
                return []

        inputs = iter([
            "/daemon ask Check Qwen status",
            "/daemon ask trigger error",
            f"/dag show {dag_id}",
            "/exit",
        ])

        def fake_ask(prompt, **kwargs):
            self.assertEqual(kwargs.get("repo"), str(self.root))
            if "error" in prompt:
                raise RuntimeError("amosd HTTP 400: simulated error")
            return {"dag_id": dag_id, "job_id": "123456abcdef", "status": "running"}

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(harness, "prompt_reader", return_value=lambda *a, **kw: next(inputs)), \
             patch.object(amosd, "ask_daemon", side_effect=fake_ask), \
             patch.object(dag_runner, "DAGStore", return_value=self.dags), \
             redirect_stdout(out), redirect_stderr(err):
            harness.interactive(args, config, sess, FakeConversations())
        text = out.getvalue()
        self.assertIn(f"dag={dag_id}", text)
        self.assertIn("simulated error", err.getvalue())
        self.assertIn("Slash Test", text)
        self.assertIn("amos-local/qwen3.8-27b-128k", text)


if __name__ == "__main__":
    unittest.main()
