import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from evals.swarm import plan_wave
from evals.swarm_budget import Budget, metered_provider
from services import HTTPStatusError, request


class SwarmComparisonTest(unittest.TestCase):
    def test_replan_retires_only_pending_and_dispatches_disjoint_checkouts(self):
        board = []
        wave = plan_wave(board, {"open": [{"project": p, "task": "inspect"} for p in ("api", "api", "client")],
                                 "retire": [], "done": False})
        self.assertEqual([row["id"] for row in wave], [1, 3])
        for row in wave:
            row["status"] = "finished"
        with self.assertRaises(ValueError):
            plan_wave(board, {"open": [], "retire": [1], "done": True})
        wave = plan_wave(board, {"open": [{"project": "client", "task": "check newly discovered boundary"}],
                                 "retire": [2], "done": False})
        self.assertEqual([row["id"] for row in wave], [4])
        self.assertEqual(board[1]["status"], "retired")
        with self.assertRaises(ValueError):
            plan_wave(board, {"open": [], "retire": [], "done": True})

    def test_concurrent_calls_share_one_output_allowance(self):
        b = Budget(10, 7, 10000)
        def claim(_):
            return b.reserve({"messages": []}, 5)
        with ThreadPoolExecutor(2) as pool:
            grants = list(pool.map(claim, range(2)))
        self.assertEqual(sorted(grants), [2, 5])
        with self.assertRaises(ValueError):
            claim(None)
        b.settle(5, {"completion_tokens": 2, "prompt_tokens": 10})
        self.assertEqual(claim(None), 3)
        b.settle(2, None)
        self.assertEqual(b.used["output_tokens"], 4)

    def test_provider_meters_coordinator_and_workers_at_same_boundary(self):
        budget = Budget(2, 20, 10000)
        reply = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                 "usage": {"prompt_tokens": 12, "completion_tokens": 3}}
        with patch("evals.swarm_budget.request", return_value=(reply, {})) as upstream, \
             metered_provider({"url": "http://localhost:9000"}, {}, "fixture", budget, 10) as url:
            message = {"model": "fixture", "messages": []}
            request(url + "/chat/completions", message)
            request(url + "/chat/completions", dict(message, tools=[
                {"type": "function", "function": {"name": "read_file"}},
                {"type": "function", "function": {"name": "unrelated"}}]))
            with self.assertRaises(HTTPStatusError):
                request(url + "/chat/completions", message)
        sent = upstream.call_args.args[1]
        self.assertEqual({t["function"]["name"] for t in sent["tools"]}, {"read_file", "ask_operator"})
        self.assertEqual(sent["max_tokens"], 10)
        self.assertEqual(budget.used["prompt_tokens"], 24)
        self.assertEqual(budget.used["completion_tokens"], 6)
        self.assertEqual(upstream.call_count, 2)
