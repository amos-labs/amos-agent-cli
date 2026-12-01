import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

import computer_use
import harness
import model_router
import services
from session import Session


class _FixtureHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class Phase1RoutingAndFixesTest(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.state_home = Path(self._temp.name)
        self._env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state_home)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def _config(self):
        return {
            "base_model": {"provider": "amos-local"},
            "routing": {
                "offline_mode": False,
                "roles": {
                    "orchestrator": [
                        {"provider": "gemini", "model": "gemini-4-neon"},
                        {"provider": "amos-local", "model": "qwen3.8-27b-128k"},
                        {"provider": "local", "model": "qwen3.8-35b-a3b-distill"},
                    ],
                    "coding": [
                        {"provider": "amos-local", "model": "qwen3.8-27b-128k"},
                        {"provider": "amos-local", "model": "qwen3.8-27b"},
                        {"provider": "local", "model": "qwen3.8-35b-a3b-distill"},
                    ],
                },
            },
            "profiles": {
                "amos-local": {
                    "url": "https://amos.example.ts.net/v1",
                    "self_hosted": True,
                    "model": "qwen3.8-27b-128k",
                    "models": [
                        {"id": "qwen3.8-27b-128k", "max_slots": 1},
                        {"id": "qwen3.8-27b", "max_slots": 2},
                    ],
                },
                "local": {
                    "url": "http://127.0.0.1:8080/v1",
                    "self_hosted": True,
                    "model": "qwen3.8-35b-a3b-distill",
                },
                "gemini": {
                    "url": "https://generativelanguage.googleapis.com/v1beta/openai",
                    "model": "gemini-4-neon",
                },
                "anthropic": {
                    "url": "https://api.anthropic.com/v1",
                    "api_style": "anthropic",
                    "model": "claude-opus-5-5",
                },
            },
        }

    def test_orchestrator_override_does_not_hijack_coding_worker(self):
        config = self._config()
        session = Session(self.state_home / "session.json", load=False)
        session.agent_models["orchestrator"] = {"provider": "gemini", "model": "gemini-4-neon"}
        self.assertEqual(harness.agent_model(config, session, "orchestrator"), ("gemini", "gemini-4-neon"))
        self.assertEqual(harness.agent_model(config, session, "coding"), ("amos-local", "qwen3.8-27b-128k"))

    def test_offline_and_private_routing_constraints(self):
        config = self._config()
        session = Session(self.state_home / "session.json", load=False)
        session.agent_models["orchestrator"] = {"provider": "gemini", "model": "gemini-4-neon"}

        # Private mode must hard-pin to loopback local only.
        self.assertEqual(model_router.select_primary(config, session, "orchestrator", private=True)[0], "local")
        self.assertEqual(
            model_router.resolve_candidates(config, session, "orchestrator", private=True),
            [("local", "qwen3.8-35b-a3b-distill")],
        )

        # Offline mode skips frontier providers (gemini) and prefers self-hosted Qwen.
        model_router.set_offline_mode(True)
        self.assertEqual(model_router.select_primary(config, session, "orchestrator"), ("amos-local", "qwen3.8-27b-128k"))
        candidates = model_router.resolve_candidates(config, session, "orchestrator")
        self.assertNotIn(("gemini", "gemini-4-neon"), candidates)
        self.assertEqual(candidates[0], ("amos-local", "qwen3.8-27b-128k"))

    def test_circuit_breaker_demotes_failing_provider_and_recovers(self):
        config = self._config()
        session = Session(self.state_home / "session.json", load=False)
        self.assertEqual(
            model_router.resolve_candidates(config, session, "orchestrator")[0],
            ("gemini", "gemini-4-neon"),
        )
        model_router.record_failure("gemini", "gemini-4-neon", "HTTP 503", threshold=2, cooldown=120, now=1000.0)
        self.assertFalse(model_router.is_circuit_open("gemini", "gemini-4-neon", now=1001.0))
        model_router.record_failure("gemini", "gemini-4-neon", "HTTP 503", threshold=2, cooldown=120, now=1002.0)
        self.assertTrue(model_router.is_circuit_open("gemini", "gemini-4-neon", now=1010.0))

        ordered = model_router.resolve_candidates(config, session, "orchestrator", now=1010.0)
        self.assertEqual(ordered[0], ("amos-local", "qwen3.8-27b-128k"))
        self.assertEqual(ordered[-1], ("gemini", "gemini-4-neon"))

        model_router.record_success("gemini", "gemini-4-neon")
        self.assertFalse(model_router.is_circuit_open("gemini", "gemini-4-neon", now=1015.0))

    def test_gpu_slot_semaphore_spillover(self):
        with model_router.acquire_slot("amos-local", "qwen3.8-27b-128k", 1, blocking=False) as first:
            self.assertTrue(first)
            with model_router.acquire_slot("amos-local", "qwen3.8-27b-128k", 1, blocking=False) as second:
                self.assertFalse(second)
            with model_router.acquire_slot("amos-local", "qwen3.8-27b", 2, blocking=False) as spillover:
                self.assertTrue(spillover)

    def test_request_retries_transient_503_when_enabled(self):
        calls = {"count": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                calls["count"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if calls["count"] < 2:
                    self.send_response(503)
                    self.send_header("Retry-After", "0")
                    self.end_headers()
                    return
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = _FixtureHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
            result, _ = services.request(url, {"hello": "world"}, retries=2, backoff_base=0.01, max_backoff=0.02)
            self.assertEqual(result, {"ok": True})
            self.assertEqual(calls["count"], 2)
        finally:
            server.shutdown()
            server.server_close()

    def test_anthropic_messages_adapter_json_and_streaming(self):
        seen_requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                seen_requests.append((self.path, dict(self.headers), body))
                if body.get("stream"):
                    chunks = [
                        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
                        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
                        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello "}},
                        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {}}},
                        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.py"}'}},
                        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                    ]
                    raw = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                resp = {
                    "id": "msg_1",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Done."}],
                }
                raw = json.dumps(resp).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        server = _FixtureHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            profile = {
                "url": f"http://127.0.0.1:{server.server_port}/v1",
                "api_style": "anthropic",
                "key_env": "TEST_ANTHROPIC_KEY",
                "retries": 0,
            }
            messages = [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "Inspect a.py"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}},
                ]},
                {"role": "tool", "tool_call_id": "c1", "content": "print(1)"},
                {"role": "tool", "tool_call_id": "c2", "content": "print(2)"},
            ]
            tools = [{"type": "function", "function": {
                "name": "read_file", "description": "Read a file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            }}]
            with patch.dict(os.environ, {"TEST_ANTHROPIC_KEY": "sk-ant-test"}):
                non_stream = services.chat(profile, "claude-opus-5-5", messages, tools)
                deltas = []
                streamed = services.chat(profile, "claude-opus-5-5", messages, tools, on_delta=lambda k, t: deltas.append((k, t)))

            self.assertEqual(non_stream["content"], "Done.")
            self.assertEqual(non_stream["finish_reason"], "stop")
            self.assertEqual(seen_requests[0][0], "/v1/messages")
            self.assertEqual(seen_requests[0][1].get("X-Api-Key") or seen_requests[0][1].get("x-api-key"), "sk-ant-test")
            self.assertEqual(seen_requests[0][2]["system"], "Be concise.")
            # Two consecutive tool messages must be coalesced into one user turn.
            self.assertEqual(seen_requests[0][2]["messages"][-1]["role"], "user")
            self.assertEqual(len(seen_requests[0][2]["messages"][-1]["content"]), 2)
            self.assertEqual(seen_requests[0][2]["tools"][0]["input_schema"]["type"], "object")

            self.assertEqual(streamed["finish_reason"], "tool_calls")
            self.assertEqual(streamed["tool_calls"][0]["function"]["name"], "read_file")
            self.assertEqual(json.loads(streamed["tool_calls"][0]["function"]["arguments"]), {"path": "a.py"})
            self.assertIn(("thinking", "plan"), deltas)
            self.assertIn(("text", "Hello "), deltas)
        finally:
            server.shutdown()
            server.server_close()

    def test_private_windows_handles_malformed_json_and_missing_keys(self):
        runtime_dir = self.state_home / "amos-display-test"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        sock = runtime_dir / "sway.sock"
        token = computer_use.COMMAND_ENV.set({"XDG_RUNTIME_DIR": str(runtime_dir), "SWAYSOCK": str(sock)})
        try:
            with patch.object(computer_use, "command", return_value=b"not-json"):
                with self.assertRaises(ValueError):
                    computer_use.private_windows()
            tree = {"id": 1, "nodes": [{"id": 2, "type": "con", "pid": 42, "name": "Editor"}]}
            with patch.object(computer_use, "command", return_value=json.dumps(tree).encode()):
                windows = computer_use.private_windows()
            self.assertEqual(len(windows), 1)
            self.assertEqual(windows[0]["address"], "2")
            self.assertEqual(windows[0]["at"], [0, 0])
            self.assertEqual(windows[0]["size"], [0, 0])
            self.assertFalse(windows[0]["focused"])
        finally:
            computer_use.COMMAND_ENV.reset(token)

    def test_live_loop_falls_back_from_http_503_to_qwen(self):
        import contextlib
        import io
        import sys

        called_models = []

        def fake_chat(profile, model, messages, tools, display):
            called_models.append(model)
            if len(called_models) == 1:
                raise services.HTTPStatusError("generativelanguage.googleapis.com", 503)
            return {"content": "Handled via fallback Qwen.", "finish_reason": "stop"}

        with (
            patch.object(sys, "argv", ["harness.py", "--agent", "orchestrator", "--provider", "gemini",
                                       "--model", "gemini-4-neon", "--repo", str(self.state_home), "--no-keep-awake"]),
            patch.object(sys, "stdin", io.StringIO("Say hello\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(harness.main(), 0)
        self.assertEqual(called_models[0], "gemini-4-neon")
        self.assertEqual(called_models[1], "qwen3.8-27b-128k")
        self.assertIn("Handled via fallback Qwen.", stdout.getvalue())
        self.assertIn("Fallback -> amos-local/qwen3.8-27b-128k", stderr.getvalue())

    def test_live_loop_falls_back_past_amos_qwen_oauth_error_to_local(self):
        import contextlib
        import io
        import sys

        called_models = []

        def fake_chat(profile, model, messages, tools, display):
            called_models.append(model)
            if len(called_models) == 1:
                raise services.HTTPStatusError("amos.example.ts.net", 503)
            if len(called_models) == 2:
                raise services.HTTPStatusError("amos.example.ts.net", 503)
            if len(called_models) == 3:
                raise ValueError("Run --login-mcp amos before using this connection.")
            return {"content": "Handled via loopback local.", "finish_reason": "stop"}

        with (
            patch.object(sys, "argv", ["harness.py", "--agent", "orchestrator", "--provider", "amos-local",
                                       "--model", "qwen3.8-27b-128k", "--repo", str(self.state_home), "--no-keep-awake"]),
            patch.object(sys, "stdin", io.StringIO("Say hi\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(harness.main(), 0)
        self.assertEqual(called_models[-1], "qwen3.8-35b-a3b-distill")
        self.assertIn("Handled via loopback local.", stdout.getvalue())

    def test_live_loop_falls_back_past_oauth_refresh_discovery_failure(self):
        import contextlib
        import io
        import sys

        called_models = []

        def fake_chat(profile, model, messages, tools, display):
            called_models.append(model)
            if len(called_models) <= 2:
                raise services.HTTPStatusError("amos.example.ts.net", 503)
            if len(called_models) == 3:
                raise ValueError("OAuth discovery failed (offline).")
            return {"content": "Offline local rescue.", "finish_reason": "stop"}

        with (
            patch.object(sys, "argv", ["harness.py", "--agent", "orchestrator", "--provider", "amos-local",
                                       "--model", "qwen3.8-27b-128k", "--repo", str(self.state_home), "--no-keep-awake"]),
            patch.object(sys, "stdin", io.StringIO("Check status\n")),
            patch.object(harness, "chat", fake_chat),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(harness.main(), 0)
        self.assertEqual(called_models[-1], "qwen3.8-35b-a3b-distill")
        self.assertIn("Offline local rescue.", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
