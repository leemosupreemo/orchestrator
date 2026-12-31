"""Exercise the path from provider connection through discovery to a constrained job."""
import io
import json
import os
import shlex
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from orchestrator import agent_servers, free_gateways, model_stats, opencode_providers as providers, usage_limits
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import llm
import model_registry as registry


class GatewayTests(unittest.TestCase):
    def test_keys_are_checked_on_the_intended_host_without_project_data(self):
        for pid, gateway in free_gateways.GATEWAYS.items():
            with self.subTest(pid=pid):
                opener = Mock(return_value=io.BytesIO(b'{"choices":[{"message":{"content":"OK"}}]}'))
                self.assertEqual(providers.validate_provider_key(pid, "secret", opener=opener), (True, ""))
                req = opener.call_args.args[0]
                self.assertEqual(req.full_url, gateway.base + "/chat/completions")
                self.assertEqual(req.get_header("Authorization"), "Bearer secret")
                self.assertEqual(json.loads(req.data)["model"], gateway.models[0])
                self.assertNotIn(b"secret", req.data)
                for bad in (b'{}', b'{"error":"quota"}', b'not json'):
                    opener.return_value = io.BytesIO(bad)
                    self.assertFalse(providers.validate_provider_key(pid, "secret", opener=opener)[0])

    def test_only_reviewed_ids_and_chat_endpoints_can_run(self):
        for mid in ("zai-free/glm-5.3-flash", "zai-free/glm-4.7-flashx", "dl-free/paid",
                    "nous-free/other:free", "groq/x-free", "opencode/crux-alpha-free",
                    "openrouter/langchain/raven-1:free", "openrouter/scaledown/toolcall-fast:free",
                    "openrouter/perplexity/pplx-decider-v1.3:free"):
            self.assertFalse(registry.free_endpoint(mid), mid)
            self.assertFalse(registry.model_usable(registry.heuristic_classify(mid, "opencode")), mid)
        for mid in ("ollama-cloud/model", "cloudflare-workers-ai/llama", "openrouter/vendor/billed"):
            self.assertFalse(registry.free_endpoint(mid))
        self.assertTrue(registry.free_endpoint("openrouter/vendor/next:free"))
        self.assertTrue(registry.free_endpoint("opencode/next-free"))

    def test_discovery_and_runtime_match_and_preserve_permissions(self):
        keys = {g.env: "fake-" + pid for pid, g in free_gateways.GATEWAYS.items()}
        config = {"providers": {"existing": {}}, "permission": {"external_directory": "deny"}}
        with patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": json.dumps(config), **keys}, clear=True), \
             patch.object(agent_servers.mcp_status, "configured", return_value=["unapproved"]), \
             patch.object(llm, "CONFIG_DIR", Path("/missing-test-config")):
            discovered = json.loads(free_gateways.discovery_env(None)["OPENCODE_CONFIG_CONTENT"])
            for pid, g in free_gateways.GATEWAYS.items():
                for model in g.models:
                    route = pid + "/" + model
                    self.assertTrue(registry.free_endpoint(route))
                    meta = registry.heuristic_classify(route, "opencode")
                    self.assertEqual(meta.cost_factor, 0)
                    self.assertEqual(providers.quota_group_of(route), pid)
                    with patch.object(llm, "get_model", return_value=meta):
                        command = llm.get_llm_command(route, "input")
                    command, _, error = agent_servers.hold(command, "opencode", Path.cwd(), read_only=True)
                    self.assertFalse(error)
                    self.assertNotIn("fake-", command)
                    inline = next(s for s in shlex.split(command) if s.startswith("OPENCODE_CONFIG_CONTENT="))
                    actual = json.loads(inline.split("=", 1)[1])
                    self.assertEqual(actual["providers"][pid], discovered["providers"][pid])
                    self.assertEqual(set(actual["providers"]), {"existing", pid})
                    self.assertEqual(actual["small_model"], route)
                    self.assertEqual(actual["permission"]["edit"], "deny")
                    self.assertEqual(actual["permission"]["external_directory"], "deny")
                    self.assertFalse(actual["mcp"]["unapproved"]["enabled"])
                    self.assertEqual(set(llm.get_llm_env(route)) & set(keys), {g.env})
            self.assertFalse(set(llm.get_llm_env("claude")) & set(keys))

    def test_project_credentials_and_missing_key(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=True), \
             patch.object(llm, "CONFIG_DIR", Path(td)):
            route = "zai-free/glm-4.7-flash"
            with self.assertRaises(RuntimeError):
                llm.get_llm_env(route)
            (Path(td) / "settings.json").write_text('{"zai_free_api_key":"test-key"}')
            self.assertEqual(llm.get_llm_env(route)["ZAI_FREE_API_KEY"], "test-key")
            with self.assertRaises(RuntimeError):
                llm.get_llm_env("zai-free/glm-5.3-flash")

    def test_refresh_adds_and_retires_routes_without_saving_credentials(self):
        with tempfile.TemporaryDirectory() as td, patch.object(registry, "provider_cache_path", return_value=Path(td)/"models.json"), \
             patch.object(registry.shutil, "which", side_effect=lambda name, **kw: "/test" if name == "opencode" else None), \
             patch.object(registry.subprocess, "run") as run, patch("urllib.request.urlopen", side_effect=OSError), \
             patch.object(registry, "_ALL_MODELS_CACHE", None):
            keys = {"ZAI_FREE_API_KEY": "secret-value"}
            mid = "zai-free/glm-4.7-flash"
            run.return_value = Mock(returncode=0, stdout=mid+"\nopencode/new-free\ngroq/x\nopenrouter/langchain/raven-1:free")
            first = registry.refresh_provider_models(keys=keys)
            self.assertEqual(set(first["opencode"]), {mid, "opencode/new-free"})
            self.assertNotIn("secret-value", json.dumps(first))
            self.assertIn("zai-free", run.call_args.kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(registry.get_model(mid).cost_factor, 0)
            run.return_value = Mock(returncode=1, stdout="")
            self.assertEqual(registry.refresh_provider_models(keys=keys)["opencode"], first["opencode"])
            run.return_value = Mock(returncode=0, stdout="opencode/next-free")
            registry.refresh_provider_models(keys=keys)
            self.assertFalse(registry.model_usable(registry.heuristic_classify(mid, "opencode")))
            self.assertEqual(registry.get_model("opencode/next-free").cost_factor, 0)

    def test_quota_and_independent_review(self):
        self.assertEqual(model_stats.identity("dl-free/deepseek/deepseek-v4.1-flash-1214"),
                         model_stats.identity("opencode/deepseek-v4.1-flash-free"))
        self.assertEqual(model_stats.identity("openrouter/nvidia/nemotron-3-ultra-550b-a55b:free"),
                         model_stats.identity("opencode/nemotron-3-ultra-free"))
        now = datetime(2026, 12, 30, 18, tzinfo=timezone.utc).timestamp()
        message = "Weekly budget exhausted until Monday 00:00 UTC"
        self.assertEqual(usage_limits.detect(message), "usage")
        self.assertEqual(usage_limits.until(message, now), datetime(2027, 1, 4, tzinfo=timezone.utc).timestamp())

    def test_refresh_fallback_and_cost_or_capability_changes(self):
        mid = "opencode/new-free"
        meta = registry.heuristic_classify(mid, "opencode")
        with tempfile.TemporaryDirectory() as td, patch.object(registry, "provider_cache_path", return_value=Path(td)/"models.json"), \
             patch.object(registry.shutil, "which", side_effect=lambda name, **kw: "/test" if name == "opencode" else None), \
             patch.object(registry.subprocess, "run") as run, patch("urllib.request.urlopen", side_effect=OSError), \
             patch.object(registry, "_ALL_MODELS_CACHE", None):
            for price, tools, usable in ((1, True, False), (0, False, False), (0, True, True)):
                info = {"cost": {"input": price, "output": 0}, "capabilities": {"toolcall": tools}}
                run.side_effect = [Mock(returncode=1), Mock(returncode=0, stdout=mid),
                                   Mock(returncode=0, stdout=mid + "\n" + json.dumps(info))]
                registry.refresh_provider_models()
                self.assertEqual(run.call_args_list[-3].args[0][-1], "--refresh")
                self.assertEqual(run.call_args_list[-2].args[0][-1], "models")
                self.assertEqual(registry.model_usable(meta), usable)

    def test_catalog_and_legacy_opencode_config(self):
        bundled = {m.id for m in registry.load_bundled_models() if m.cost_factor == 0}
        self.assertTrue({"openrouter/particle-ai/particle-1:free", "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
                         "openrouter/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
                         "openrouter/google/gemma-4-26b-a4b-it:free", "openrouter/liquid/lfm-3-1.7b:free",
                         "opencode/jev-1.13-free", "opencode/hy4-flash-free", "opencode/tidepool-alpha-free",
                         "opencode/muse-ember-1.1-free"} <= bundled)
        for pid, gateway in free_gateways.GATEWAYS.items():
            config = {}
            free_gateways.configure(config, [pid])
            legacy = config["provider"][pid]
            self.assertEqual(legacy["options"]["baseURL"], gateway.base)
            self.assertEqual(legacy["options"]["apiKey"], "{env:" + gateway.env + "}")
            self.assertEqual(legacy["models"], config["providers"][pid]["models"])

    def test_project_readiness_respects_connection_and_quota_isolation(self):
        from orchestrator import project_setup, project_chat
        from orchestrator.scripts import model_registry as package_registry
        routes = [pid + "/" + mid for pid, gateway in free_gateways.GATEWAYS.items() for mid in gateway.models]
        models = [package_registry.heuristic_classify(mid, "opencode") for mid in routes]
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=True), \
             patch.object(package_registry, "get_all_models", return_value=models), \
             patch.object(package_registry, "runnable_here", return_value=True), \
             patch("orchestrator.setup_checklist.ready_llm_providers", return_value=["opencode"]), \
             patch.object(providers, "detect_opencode_auth", return_value=set()), \
             patch.object(project_chat, "checks_path", return_value=Path(td) / "checks.json"):
            root = Path(td)
            settings = root / ".orchestrator/config/settings.json"
            settings.parent.mkdir(parents=True)
            self.assertEqual(project_setup.models_ready_here(root), [])
            settings.write_text('{"zai_free_api_key":"only-here"}')
            self.assertEqual(project_setup.models_ready_here(root), [m for m in routes if m.startswith("zai-free/")])
            self.assertEqual(project_setup.models_ready_here(root / "other"), [])
            project_chat.record_out_of_usage("zai-free/glm-4.7-flash", "Usage limit reached", now=1000)
            self.assertIsNotNone(project_chat.out_of_usage("zai-free/glm-4.5-flash", now=1001))
            self.assertIsNone(project_chat.out_of_usage(routes[0], now=1001))
            self.assertIsNone(project_chat.out_of_usage(routes[-1], now=1001))
            self.assertIsNone(project_chat.out_of_usage("opencode/big-pickle", now=1001))
