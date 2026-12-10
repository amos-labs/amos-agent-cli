import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import model_router
import services
from session import Session


class NativeEffortTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.state_home = Path(self._temp.name)
        self._env = patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.state_home),
            "XDG_CONFIG_HOME": str(self.state_home),
            "AMOS_OFFLINE_MODE": "",
            "AMOS_PROVIDERS_OVERRIDE": "",
        })
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._temp.cleanup()

    def _config(self):
        providers = Path(services.__file__).parent / "providers.json"
        return model_router.load_providers_config(providers, override_path=providers)

    def test_qwen4_native_reasoning_efforts(self):
        profile = json.loads((Path(services.__file__).parent / "providers.json").read_text())["profiles"]["amos-local"]
        for effort in ("low", "high"):
            options = services.thinking_profile(profile, "qwen4-35b-a3b-q6-128k", effort)["options"]
            self.assertEqual(options["reasoning_effort"], effort)
            self.assertEqual(options["chat_template_kwargs"], {"enable_thinking": True, "reasoning_effort": effort})
            self.assertEqual(options["max_tokens"], profile["options"]["max_tokens"])
            self.assertNotIn("reasoning_budget_tokens", options)
        off = services.thinking_profile(profile, "qwen4-35b-a3b-q6-128k", "off")["options"]
        self.assertEqual(off["chat_template_kwargs"], {"enable_thinking": False})
        self.assertNotIn("reasoning_effort", off)

    def test_medium_maps_to_high_for_native_model(self):
        profile = json.loads((Path(services.__file__).parent / "providers.json").read_text())["profiles"]["amos-local"]
        options = services.thinking_profile(profile, "qwen4-35b-a3b-q6-128k", "medium")["options"]
        self.assertEqual(options["reasoning_effort"], "high")

    def test_public_default_routes_to_hosted_qwen_and_local_override_routes_to_amos_local(self):
        config = self._config()
        self.assertNotIn("nuvola", config.get("mcp", {}))
        self.assertNotIn("nuvola", config.get("routing", {}).get("roles", {}))
        amos_local = config["profiles"]["amos-local"]
        self.assertEqual(amos_local["model"], "qwen4-35b-a3b-q6-128k")
        model_ids = [choice["id"] for choice in amos_local["models"]]
        self.assertIn("qwen4-35b-a3b-q6-128k", model_ids)
        self.assertNotIn("qwen3.8-27b-128k", model_ids)
        self.assertNotIn("qwen3.8-27b", model_ids)
        self.assertIn("inkling-2-mini", model_ids)

        amos_qwen = config["profiles"]["amos-qwen"]
        self.assertEqual(amos_qwen["url"], "https://app.amoslabs.com/v1")
        self.assertIn("qwen4-35b-a3b-q6-128k", amos_qwen["expected_served_model"])
        self.assertIn("amos-qwen38-27b-fp8", amos_qwen["expected_served_model"])

        session = Session(self.state_home / "session.json", load=False)
        for role in ("orchestrator", "planner", "coding", "reviewer"):
            self.assertEqual(
                model_router.select_primary(config, session, role),
                ("amos-qwen", "auto"),
            )
        candidates = model_router.resolve_candidates(config, session, "worker_parallel")
        self.assertIn(("amos-qwen", "auto"), candidates)
        self.assertIn(("amos-local", "qwen4-35b-a3b-q6-128k"), candidates)
        self.assertNotIn(("amos-local", "qwen3.8-27b"), candidates)
        self.assertNotIn(("amos-local", "qwen3.8-27b-128k"), candidates)

        # Workstation providers.local.json override restores amos-local as primary.
        override = self.state_home / "providers.local.json"
        override.write_text(json.dumps({
            "base_model": {"provider": "amos-local"},
            "routing": {
                "roles": {
                    role: [{"provider": "amos-local", "model": "qwen4-35b-a3b-q6-128k"}, {"provider": "amos-qwen", "model": "auto"}]
                    for role in ("orchestrator", "planner", "coding", "reviewer")
                }
            },
            "profiles": {"amos-local": {"url": "https://amos.example.ts.net/v1"}},
        }))
        local_cfg = model_router.load_providers_config(Path(services.__file__).parent / "providers.json", override_path=override)
        for role in ("orchestrator", "planner", "coding", "reviewer"):
            self.assertEqual(
                model_router.select_primary(local_cfg, session, role),
                ("amos-local", "qwen4-35b-a3b-q6-128k"),
            )

    def test_expected_served_model_list_accepts_qwen4_and_qwen38(self):
        profile = {
            "url": "https://app.amoslabs.com/v1",
            "key_env": "TEST_KEY",
            "expected_served_model": ["qwen4-35b-a3b-q6-128k", "amos-qwen38-27b-fp8"],
        }
        with patch.dict(os.environ, {"TEST_KEY": "secret"}):
            for allowed in ("qwen4-35b-a3b-q6-128k", "amos-qwen38-27b-fp8"):
                payload = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "amos": {"served_model": allowed}}
                with patch.object(services, "request", return_value=(payload, {})):
                    reply = services.chat(profile, "auto", [{"role": "user", "content": "hi"}], [])
                    self.assertEqual(reply["served_model"], allowed)
            bad = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "amos": {"served_model": "unexpected-model"}}
            with patch.object(services, "request", return_value=(bad, {})):
                with self.assertRaises(ValueError):
                    services.chat(profile, "auto", [{"role": "user", "content": "hi"}], [])

    def test_legacy_thinking_budgets_behavior(self):
        profile = {
            "options": {"max_tokens": 4096},
            "models": [
                {"id": "qwen3.8-27b-128k", "supports_thinking_toggle": True,
                 "thinking_budgets": {"low": 1024, "medium": 4096, "high": 12288}},
            ],
        }
        legacy = services.thinking_profile(profile, "qwen3.8-27b-128k", "high")["options"]
        self.assertEqual(legacy["reasoning_budget_tokens"], 12288)
        self.assertEqual(legacy["max_tokens"], 4096 + 12288)
        self.assertEqual(legacy["chat_template_kwargs"], {"enable_thinking": True})
        off = services.thinking_profile(profile, "qwen3.8-27b-128k", "off")["options"]
        self.assertEqual(off["reasoning_budget_tokens"], 0)
        self.assertEqual(off["max_tokens"], 4096)
        self.assertNotIn("reasoning_effort", off)


if __name__ == "__main__":
    unittest.main()
