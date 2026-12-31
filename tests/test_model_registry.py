from __future__ import annotations

import sys
import unittest
import json
import tempfile
import os
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PACKAGE_ROOT / "orchestrator" / "scripts"

if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Import model_registry after path setup
import model_registry

class ModelRegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self.tmp_dir.name)
        codex = patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_home / "no-codex"), "CLAUDE_CONFIG_DIR": str(self.tmp_home / "no-claude"),
                                        "ORCHESTRATOR_USER_STATE_DIR": str(self.tmp_home / ".orchestrator")})  # not this computer's logins or model lists
        codex.start()
        self.addCleanup(codex.stop)
        # Clear cache before each test
        model_registry._ALL_MODELS_CACHE = None
        
    def tearDown(self):
        self.tmp_dir.cleanup()
        # Clear environment after each test
        if "ORCHESTRATOR_PROJECT_ROOT" in os.environ:
            del os.environ["ORCHESTRATOR_PROJECT_ROOT"]

    @patch("pathlib.Path.home")
    @patch("urllib.request.urlopen")
    def test_sync_models_success(self, mock_urlopen, mock_home):
        mock_home.return_value = self.tmp_home
        
        # Setup mock response
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "models": [
                {
                    "id": "claude-opus-4-8",
                    "family": "claude",
                    "tier": "EXTREME",
                    "capabilities": ["reasoning", "coding"],
                    "cost_factor": 10.0,
                    "required_clis": ["claude"]
                }
            ]
        }).encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        
        success, msg = model_registry.sync_models()
        
        self.assertTrue(success)
        self.assertIn("Successfully synced 1 models", msg)
        
        # Verify file creation
        config_path = self.tmp_home / ".orchestrator" / "custom_models.json"
        self.assertTrue(config_path.exists())
        
        data = json.loads(config_path.read_text())
        self.assertEqual(len(data["models"]), 1)
        self.assertEqual(data["models"][0]["id"], "claude-opus-4-8")
        
        # Verify cache invalidation and loading
        all_models = model_registry.get_all_models()
        model_ids = [m.id for m in all_models]
        self.assertIn("claude-opus-4-8", model_ids)

    @patch("pathlib.Path.home")
    @patch("urllib.request.urlopen")
    def test_sync_models_merges_with_existing(self, mock_urlopen, mock_home):
        mock_home.return_value = self.tmp_home
        
        # Create existing local custom model
        config_dir = self.tmp_home / ".orchestrator"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "custom_models.json"
        config_path.write_text(json.dumps({
            "models": [
                {
                    "id": "my-local-model",
                    "tier": "LOW",
                    "capabilities": ["speed"]
                }
            ]
        }))
        
        # Setup mock response for new model
        mock_response = MagicMock()
        mock_response.read.return_value = json.dumps({
            "models": [
                {
                    "id": "claude-opus-4-8",
                    "tier": "EXTREME",
                    "capabilities": ["coding"]
                }
            ]
        }).encode("utf-8")
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response
        
        success, msg = model_registry.sync_models()
        self.assertTrue(success)
        
        data = json.loads(config_path.read_text())
        ids = [m["id"] for m in data["models"]]
        self.assertIn("my-local-model", ids)
        self.assertIn("claude-opus-4-8", ids)

    @patch("pathlib.Path.home")
    @patch("urllib.request.urlopen")
    def test_sync_models_falls_back_to_bundled_registry_on_404(self, mock_urlopen, mock_home):
        mock_home.return_value = self.tmp_home
        
        # Mock HTTPError 404
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "url", 404, "Not Found", {}, None
        )
        
        success, msg = model_registry.sync_models()
        self.assertTrue(success)
        self.assertIn("bundled registry", msg)

        config_path = self.tmp_home / ".orchestrator" / "custom_models.json"
        data = json.loads(config_path.read_text())
        ids = [m["id"] for m in data["models"]]
        self.assertIn("gemini-3.1-pro-preview", ids)

    @patch("pathlib.Path.home")
    @patch("urllib.request.urlopen")
    def test_sync_models_falls_back_to_bundled_registry_on_network_failure(self, mock_urlopen, mock_home):
        mock_home.return_value = self.tmp_home
        mock_urlopen.side_effect = Exception("Network error")
        
        success, msg = model_registry.sync_models()
        self.assertTrue(success)
        self.assertIn("bundled registry", msg)

    def test_antigravity_alias_resolves_to_gemini_family(self):
        model = model_registry.get_model("antigravity")
        self.assertIsNotNone(model)
        self.assertEqual(model.id, "gemini-3.1-pro-preview")
        self.assertEqual(model.family, "gemini")

    def test_agy_alias_resolves_to_gemini_family(self):
        model = model_registry.get_model("agy")
        self.assertIsNotNone(model)
        self.assertEqual(model.id, "gemini-3.1-pro-preview")
        self.assertEqual(model.family, "gemini")

    def test_bundled_models_load_without_custom_registry(self):
        all_models = model_registry.get_all_models()
        model_ids = [m.id for m in all_models]
        self.assertIn("gemini-3.1-pro-preview", model_ids)
        self.assertIn("gpt-5.4", model_ids)

    @patch("pathlib.Path.home")
    def test_custom_models_override_bundled_without_duplicates(self, mock_home):
        mock_home.return_value = self.tmp_home
        config_dir = self.tmp_home / ".orchestrator"
        config_dir.mkdir(parents=True)
        (config_dir / "custom_models.json").write_text(json.dumps({
            "models": [
                {
                    "id": "gpt-5.4",
                    "family": "openai",
                    "tier": "LOW",
                    "capabilities": ["speed"],
                    "aliases": ["codex"]
                }
            ]
        }))

        all_models = model_registry.get_all_models()
        gpt54_models = [m for m in all_models if m.id == "gpt-5.4"]
        self.assertEqual(len(gpt54_models), 1)
        self.assertEqual(gpt54_models[0].tier, model_registry.ModelTier.LOW)

    def test_preferred_cli_prefers_antigravity_when_available(self):
        installed = {"agy": True, "antigravity": True, "gemini": True}
        self.assertTrue(model_registry.cli_is_available("gemini", installed))
        self.assertEqual(model_registry.preferred_cli("gemini", installed), "agy")

    def test_parse_agy_models_output_extracts_gemini_ids(self):
        output = """
Available models:
  gemini-3.1-pro-preview
* models/gemini-3-flash-preview
  claude-sonnet-4-6
  Gemini 3.5 Flash (Medium)
"""
        self.assertEqual(
            model_registry.parse_agy_models_output(output),
            ["claude-sonnet-4-6", "gemini-3-flash-preview", "gemini-3.1-pro-preview", "gemini-3.5-flash-medium"],
        )

    def test_summarize_cli_error_prefers_actionable_error_line(self):
        output = """
E0619 05:00:20.212383 main.go:273] Failed to redirect output for CLI
Error: Please sign in to view available models.
"""
        self.assertEqual(
            model_registry.summarize_cli_error(output),
            "Error: Please sign in to view available models.",
        )

    def test_a_coloured_error_label_wins_over_words_in_the_answer(self):
        output = ("> build \u00b7 flint\nError: Unable to load skill debugging\n+- NPC count breakdown: NOT_RUN / not available.\n"
                  "\x1b[91m\x1b[1mError: \x1b[0mFree usage limit reached. Switch models.")
        self.assertEqual(model_registry.summarize_cli_error(output), "Error: Free usage limit reached. Switch models.")

    def test_summarize_cli_error_compacts_permission_failure(self):
        output = "E0619 main.go:273] opening log file: operation not permitted"
        self.assertEqual(
            model_registry.summarize_cli_error(output),
            "CLI could not start (operation not permitted)",
        )

    @patch("urllib.request.urlopen")
    @patch("model_registry.subprocess.run")
    @patch("model_registry.shutil.which")
    def test_live_discovery_asks_anthropic_using_a_key_saved_in_settings(self, mock_which, mock_run, mock_urlopen):
        mock_which.return_value = None
        seen = []

        def answer(request, *args, **kwargs):
            url = getattr(request, "full_url", request)
            seen.append((url, dict(getattr(request, "headers", {}))))
            if "api.anthropic.com" not in url:
                raise Exception("no network")
            body = MagicMock()
            body.read.return_value = json.dumps({"data": [{"id": "claude-fable-5-1"}, {"id": "claude-opus-5-5"}, {"id": "not-a-claude"}]}).encode()
            body.__enter__.return_value = body
            return body

        mock_urlopen.side_effect = answer
        with patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_home / "no-codex"), "CLAUDE_CONFIG_DIR": str(self.tmp_home / "no-claude"), "ORCHESTRATOR_USER_STATE_DIR": str(self.tmp_home / "state")}, clear=True):
            result = model_registry.discover_from_sources_with_details({"ANTHROPIC_API_KEY": "sk-saved"})
        self.assertEqual(sorted(m.id for m in result.models), ["claude-fable-5-1", "claude-opus-5-5"])
        self.assertEqual({m.family for m in result.models}, {"claude"})
        self.assertIn("Anthropic API: found 2 model(s).", result.details)
        anthropic = next(headers for url, headers in seen if "api.anthropic.com" in url)
        self.assertEqual(anthropic.get("X-api-key"), "sk-saved")
        with patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_home / "no-codex"), "CLAUDE_CONFIG_DIR": str(self.tmp_home / "no-claude"), "ORCHESTRATOR_USER_STATE_DIR": str(self.tmp_home / "state")}, clear=True):
            self.assertIn("Anthropic API: skipped (ANTHROPIC_API_KEY not set).", model_registry.discover_from_sources_with_details().details)

    @patch("urllib.request.urlopen")
    @patch("model_registry.subprocess.run")
    @patch("model_registry.shutil.which")
    def test_live_discovery_uses_agy_models_when_signed_in(self, mock_which, mock_run, mock_urlopen):
        mock_which.side_effect = lambda name: "/usr/bin/agy" if name == "agy" else None
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="gemini-3.1-pro-preview\ngemini-3-flash-preview\n",
            stderr="",
        )
        mock_urlopen.side_effect = Exception("no network")

        with patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_home / "no-codex"), "CLAUDE_CONFIG_DIR": str(self.tmp_home / "no-claude"), "ORCHESTRATOR_USER_STATE_DIR": str(self.tmp_home / "state")}, clear=True):
            models = model_registry.discover_from_sources()

        ids = [m.id for m in models]
        self.assertIn("gemini-3.1-pro-preview", ids)
        self.assertIn("gemini-3-flash-preview", ids)
        mock_run.assert_called_with(["agy", "models"], capture_output=True, text=True, timeout=10)

    @patch("urllib.request.urlopen")
    @patch("model_registry.subprocess.run")
    @patch("model_registry.shutil.which")
    def test_live_discovery_reports_each_source(self, mock_which, mock_run, mock_urlopen):
        mock_which.side_effect = lambda name: "/usr/bin/agy" if name == "agy" else None
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: Please sign in to view available models.",
        )
        mock_urlopen.side_effect = Exception("no network")

        with patch.dict(os.environ, {"CODEX_HOME": str(self.tmp_home / "no-codex"), "CLAUDE_CONFIG_DIR": str(self.tmp_home / "no-claude"), "ORCHESTRATOR_USER_STATE_DIR": str(self.tmp_home / "state")}, clear=True):
            success, msg = model_registry.sync_models(live_discovery=True)

        self.assertFalse(success)
        self.assertIn("OpenAI API: skipped", msg)
        self.assertIn("Gemini API: skipped", msg)
        self.assertIn("Antigravity CLI (agy): unavailable", msg)
        self.assertIn("Ollama: unavailable", msg)
        self.assertIn("OpenCode CLI: skipped", msg)

    def test_parse_opencode_models_output(self) -> None:
        raw_output = """
opencode/big-pickle
opencode/deepseek-v4-flash-free
opencode/laguna-s-2.1-free
opencode/ling-3.0-flash-free
opencode/longcat-2.0-free
opencode/mimo-v2.5-free
opencode/nemotron-3-ultra-free
opencode/north-mini-code-free
"""
        parsed = model_registry.parse_opencode_models_output(raw_output)
        self.assertEqual(parsed, [
            "opencode/big-pickle",
            "opencode/deepseek-v4-flash-free",
            "opencode/laguna-s-2.1-free",
            "opencode/ling-3.0-flash-free",
            "opencode/longcat-2.0-free",
            "opencode/mimo-v2.5-free",
            "opencode/nemotron-3-ultra-free",
            "opencode/north-mini-code-free",
        ])

    def test_opencode_says_which_models_take_images(self) -> None:
        def entry(mid, image):
            return f"{mid}\n" + json.dumps({"id": mid, "capabilities": {"input": {"text": True, "image": image}}}, indent=2) + "\n"
        said = entry("opencode/sees-free", True) + entry("openrouter/a/blind-vl:free", False) + "opencode/silent-free\n{}\nopencode/plain-free\n"
        self.assertEqual(model_registry.parse_opencode_image_input(said), {"opencode/sees-free": True, "openrouter/a/blind-vl:free": False})
        self.assertEqual(model_registry.parse_opencode_image_input("opencode/plain-free\n"), {})

    def test_llm_command_routing_for_qwen_and_ollama(self) -> None:
        from orchestrator.scripts.llm import get_llm_command
        
        # 1. Test qwen2.5-coder routing (should route to: ollama run qwen2.5-coder --nowordwrap)
        cmd_qwen = get_llm_command("qwen2.5-coder", "prompt.txt")
        self.assertIn("ollama run qwen2.5-coder --nowordwrap", cmd_qwen)
        
        # 2. Test qwen-3.7-max routing (should route to: ollama run qwen-3.7-max --nowordwrap)
        cmd_qwen_max = get_llm_command("qwen-3.7-max", "prompt.txt")
        self.assertIn("ollama run qwen-3.7-max --nowordwrap", cmd_qwen_max)

        # 3. Test deepseek routing (should route to: ollama run deepseek-coder --nowordwrap)
        cmd_deepseek = get_llm_command("deepseek", "prompt.txt")
        self.assertIn("ollama run deepseek-coder --nowordwrap", cmd_deepseek)
        
        # 4. Test opencode/qwen-3.7-max routing (should route to opencode, in auto-approve/--auto mode so it won't stall)
        cmd_opencode_qwen = get_llm_command("opencode/qwen-3.7-max", "prompt.txt")
        self.assertIn("opencode run --model opencode/qwen-3.7-max", cmd_opencode_qwen)
        self.assertIn("--auto", cmd_opencode_qwen)
        cmd_opencode_default = get_llm_command("opencode", "prompt.txt")
        self.assertIn("opencode run --model opencode/big-pickle --auto", cmd_opencode_default)

        # 6. Test Muse Code routing (Meta Muse Spark models)
        self.assertIsNotNone(model_registry.get_model("muse-spark-1.3"))
        self.assertIsNotNone(model_registry.get_model("muse-spark-1.2"))
        self.assertIn("muse exec --yolo --prompt-file prompt.txt", get_llm_command("muse-spark-1.3", "prompt.txt"))
        self.assertIn("muse exec --yolo --prompt-file prompt.txt", get_llm_command("muse", "prompt.txt"))

        # 7. Test Kilo Code CLI routing & free-tier verification
        from orchestrator.scripts.llm import model_cli
        kilo_free = model_registry.get_model("kilo-auto/free")
        kilo_frontier = model_registry.get_model("kilo-auto/frontier")
        self.assertIsNotNone(kilo_free)
        self.assertIsNotNone(kilo_frontier)
        self.assertEqual(kilo_free.cost_factor, 0.0)
        self.assertGreater(kilo_frontier.cost_factor, 0.0)
        self.assertIn("kilo-auto/free", [m.id for m in model_registry.get_free_models()])
        self.assertNotIn("kilo-auto/frontier", [m.id for m in model_registry.get_free_models()])
        self.assertEqual(model_cli("kilo-auto/free"), "kilo")
        self.assertEqual(model_cli("kilo"), "kilo")
        self.assertIn('cat "prompt.txt" | kilo run --model kilo-auto/free --auto', get_llm_command("kilo-auto/free", "prompt.txt"))
        self.assertIn('cat "prompt.txt" | kilo run --model kilo-auto/free --auto', get_llm_command("kilo", "prompt.txt"))
        self.assertEqual(model_registry.parse_kilo_models_output("kilo-auto/free\nqwen/qwen3-coder:free\ncustom-free\n"),
                         ["kilo-auto/free", "kilo/custom-free", "qwen/qwen3-coder:free"])
        self.assertEqual(model_registry.heuristic_classify("qwen/qwen3-coder:free", "kilo").cost_factor, 0.0)
        self.assertGreater(model_registry.heuristic_classify("anthropic/claude-sonnet-4", "kilo").cost_factor, 0.0)

    def test_copilot_has_reasoning_and_is_not_free(self) -> None:
        from orchestrator.scripts.llm import get_llm_command
        copilot = model_registry.get_model("copilot")
        self.assertIsNotNone(copilot)
        self.assertGreater(copilot.cost_factor, 0.0)  # it spends its plan's requests
        self.assertNotIn("hermes", [m.id for m in model_registry.get_free_models()])  # it may run a paid model
        self.assertIn('cat "prompt.txt" | copilot -s --no-ask-user', get_llm_command("copilot", "prompt.txt"))
        self.assertIn(model_registry.ModelCapability.REASONING, copilot.capabilities)

    @patch("orchestrator.scripts.llm.preferred_cli")
    def test_llm_command_routing_for_gemini(self, mock_preferred_cli) -> None:
        from orchestrator.scripts.llm import get_llm_command
        
        # Test routing when preferred_cli is "agy"
        mock_preferred_cli.return_value = "agy"
        cmd_gemini_agy = get_llm_command("gemini-3.1-pro-preview", "prompt.txt", session_id="abc-123")
        self.assertIn("agy --model 'Gemini 3.1 Pro (High)' --dangerously-skip-permissions", cmd_gemini_agy)
        # agy's --conversation resumes an existing conversation: a new id made every call fail with "not found"
        self.assertNotIn("--conversation", cmd_gemini_agy)
        self.assertNotIn("--conversation", get_llm_command("gemini", "prompt.txt", session_id="abc-123"))
        self.assertNotIn("--prompt -", cmd_gemini_agy)
        
        # Test routing when preferred_cli is "gemini"
        mock_preferred_cli.return_value = "gemini"
        cmd_gemini_cli = get_llm_command("gemini-3.1-pro-preview", "prompt.txt", session_id="abc-123")
        self.assertIn("gemini --model 'Gemini 3.1 Pro (High)' --skip-trust --prompt - --yolo --allowed-mcp-server-names context7,exa,swiftlens --allowed-tools read_file,grep_search,glob --raw-output --accept-raw-output-risk --session-id abc-123", cmd_gemini_cli)

        # Test routing when preferred_cli is "agy" without session_id
        mock_preferred_cli.return_value = "agy"
        cmd_gemini_agy_no_session = get_llm_command("gemini-3.1-pro-preview", "prompt.txt")
        self.assertEqual(cmd_gemini_agy_no_session, "cat \"prompt.txt\" | agy --model 'Gemini 3.1 Pro (High)' --dangerously-skip-permissions")

    @patch("orchestrator.scripts.llm._run_llm_single")
    def test_run_llm_fallback_on_runtime_error(self, mock_run_single) -> None:
        from orchestrator.scripts.llm import run_llm
        from model_router import ModelRole
        
        # Primary fails with auth/runtime error, second succeeds with valid json
        mock_run_single.side_effect = [
            RuntimeError("claude-opus-4-7 failed (code 1): Invalid API key"),
            '{"title": "Test Plan", "status": "ok"}'
        ]
        
        output, model, session_id = run_llm(
            "claude-opus-4-7",
            "Generate plan",
            allowed_models=["claude-opus-4-7", "gemini-3.1-pro-preview"],
            role=ModelRole.PLANNER
        )
        self.assertEqual(model, "gemini-3.1-pro-preview")
        self.assertIn('"title": "Test Plan"', output)
        self.assertEqual(mock_run_single.call_count, 2)


class CodexLoginTests(unittest.TestCase):
    """Codex signed in with a ChatGPT account can only run the models OpenAI lists for it; the CLI keeps that list fresh."""
    MODELS = [
        {"slug": "gpt-6.1-sol", "description": "Latest workhorse model for coding and everyday work.", "visibility": "list", "priority": 1},
        {"slug": "gpt-6-astra", "description": "Frontier intelligence for the most demanding work.", "visibility": "list", "priority": 2},
        {"slug": "gpt-6-luna", "description": "Fast and affordable model for easier tasks.", "visibility": "list", "priority": 5},
        {"slug": "gpt-reserve", "description": "hidden", "visibility": "hide", "priority": 4},
    ]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = patch.dict(os.environ, {"CODEX_HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / "no-claude"),
                                      "ORCHESTRATOR_USER_STATE_DIR": str(self.home / "state")})
        env.start()
        self.addCleanup(env.stop)
        model_registry._ALL_MODELS_CACHE = None
        self.addCleanup(setattr, model_registry, "_ALL_MODELS_CACHE", None)

    def login(self, mode="chatgpt", models=None, config=""):
        (self.home / "auth.json").write_text(json.dumps({"auth_mode": mode, "tokens": {"id_token": "secret"}}))
        (self.home / "models_cache.json").write_text(json.dumps({"models": self.MODELS if models is None else models}))
        (self.home / "config.toml").write_text(config)
        model_registry._ALL_MODELS_CACHE = None

    def test_the_models_the_login_lists_are_read_best_first_and_hidden_ones_left_out(self):
        self.login()
        self.assertEqual([m["slug"] for m in model_registry.codex_login_models()], ["gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"])
        tiers = {m.id: m.tier for m in model_registry.codex_login_metadata()}
        self.assertEqual(tiers, {"gpt-6.1-sol": model_registry.ModelTier.HIGH, "gpt-6-astra": model_registry.ModelTier.EXTREME, "gpt-6-luna": model_registry.ModelTier.MEDIUM})

    def test_they_join_the_registry_without_a_refresh(self):
        self.login()
        self.assertIn("gpt-6.1-sol", {m.id for m in model_registry.get_all_models()})
        self.assertEqual(model_registry.get_model("gpt-6.1-sol").required_clis, ["codex"])

    def test_an_api_key_login_or_no_list_means_no_restriction(self):
        for mode, models in (("apikey", None), ("chatgpt", [])):
            self.login(mode, models)
            self.assertIsNone(model_registry.codex_login_models(), mode)
            self.assertTrue(model_registry.codex_usable(model_registry.get_model("gpt-5.4")), mode)
        (self.home / "auth.json").unlink()
        self.assertIsNone(model_registry.codex_login_models())  # not signed in to Codex at all

    def test_models_the_login_cannot_run_are_unusable_and_get_a_stand_in_of_the_same_standing(self):
        self.login(config='model = "gpt-6-luna"\n')
        old = model_registry.get_model("gpt-5.4")  # a mid-tier model
        self.assertFalse(model_registry.codex_usable(old))
        self.assertTrue(model_registry.codex_usable(model_registry.get_model("gpt-6.1-sol")))
        self.assertTrue(model_registry.codex_usable(model_registry.get_model("claude-opus-4-7")))  # other providers are not affected
        self.assertEqual(model_registry.codex_substitute(old).id, "gpt-6.1-sol")  # same standing
        self.assertEqual(model_registry.codex_substitute(model_registry.get_model("gpt-5.4-mini")).id, "gpt-6-luna")  # same standing, and the person's own default
        self.assertEqual(model_registry.codex_substitute(model_registry.get_model("o1")).id, "gpt-6-astra")

    def test_the_router_leaves_out_unusable_models_unless_nothing_else_is_left(self):
        from model_router import get_prioritized_models
        self.login()
        self.assertNotIn("gpt-5.4", get_prioritized_models(role="builder"))
        self.assertIn("gpt-6.1-sol", get_prioritized_models(role="builder"))
        self.assertEqual(get_prioritized_models(role="builder", allowed_models=["gpt-5.4"]), ["gpt-5.4"])  # nothing else to try

    def test_the_usable_list_follows_the_codex_files_without_a_restart(self):
        self.login()
        ids = model_registry.usable_model_ids()
        self.assertIn("gpt-6.1-sol", ids)
        self.assertNotIn("gpt-5.4", ids)  # the login can't run it
        self.login(models=self.MODELS + [{"slug": "gpt-7-new", "description": "Frontier", "visibility": "list", "priority": 0}])
        os.utime(self.home / "models_cache.json", ns=(1, 2_000_000_000_000_000_000))  # a later modification time, whatever the clock's resolution
        self.assertIn("gpt-7-new", model_registry.usable_model_ids())

    def test_discovery_reports_the_login_and_a_refresh_keeps_the_models(self):
        self.login()
        result = model_registry.discover_from_sources_with_details()
        self.assertIn("gpt-6-astra", {m.id for m in result.models})
        self.assertTrue(any(d.startswith("Codex ChatGPT login: 3 model(s)") for d in result.details))


class ProviderModelsTests(unittest.TestCase):
    """Each provider CLI says which models it can run; those answers are kept, read without waiting, and used like the Codex list."""
    AGY = ("gemini-4-argon-high\tGemini 4 Argon (High)\ngemini-4-argon-low\tGemini 4 Argon (Low)\ngemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
           "claude-opus-5-5-high\tClaude Opus 5.5 (High)\ngpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(base / "state"), "CODEX_HOME": str(base / "no-codex"),
                                      "CLAUDE_CONFIG_DIR": str(base / "claude")})
        env.start()
        self.addCleanup(env.stop)
        (base / "claude").mkdir()
        model_registry._ALL_MODELS_CACHE = None
        self.addCleanup(setattr, model_registry, "_ALL_MODELS_CACHE", None)
        self.base = base

    def cache(self, **data):
        path = model_registry.provider_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"fetched_at": 1, **data}))
        model_registry._ALL_MODELS_CACHE = None

    def test_the_antigravity_list_is_read_as_slug_and_display_name(self):
        self.assertEqual(model_registry.parse_agy_models_with_names(self.AGY)[0], ("gemini-4-argon-high", "Gemini 4 Argon (High)"))
        self.assertIn("gemini-4-argon-high", model_registry.parse_agy_models_output(self.AGY))  # not one long slug of both columns

    def test_gemini_models_the_login_offers_are_added_and_run_by_display_name(self):
        self.cache(agy=[{"slug": "gemini-4-argon-high", "name": "Gemini 4 Argon (High)"}, {"slug": "gemini-3.8-flash-low", "name": "Gemini 3.8 Flash (Low)"}])
        with patch.object(model_registry, "preferred_cli", return_value="agy"):
            new = model_registry.get_model("gemini-4-argon-high")
            self.assertEqual((new.family, new.api_model_id), ("gemini", "Gemini 4 Argon (High)"))
            self.assertEqual(model_registry.get_model("gemini-3.8-flash-low").tier, model_registry.ModelTier.LOW)  # low effort, small model

    def test_a_gemini_model_antigravity_no_longer_offers_is_unusable_and_gets_a_stand_in(self):
        self.cache(agy=[{"slug": "gemini-4-argon-low", "name": "Gemini 4 Argon (Low)"}, {"slug": "gemini-4-argon-high", "name": "Gemini 4 Argon (High)"},
                        {"slug": "gemini-3.8-flash-high", "name": "Gemini 3.8 Flash (High)"}])
        with patch.object(model_registry, "preferred_cli", return_value="agy"):
            old = model_registry.get_model("gemini-3.1-pro-preview")
            self.assertFalse(model_registry.model_usable(old))
            self.assertEqual(model_registry.model_substitute(old).id, "gemini-4-argon-high")  # same standing, highest effort
            self.assertEqual(model_registry.model_substitute(model_registry.get_model("gemini-3-flash-preview")).id, "gemini-3.8-flash-high")
            self.assertTrue(model_registry.model_usable(model_registry.get_model("gemini-4-argon-low")))
        with patch.object(model_registry, "preferred_cli", return_value="gemini"):  # the Gemini CLI itself says nothing, so nothing is ruled out
            self.assertTrue(model_registry.model_usable(old))

    def test_opencode_and_ollama_models_follow_what_is_installed(self):
        self.cache(opencode=["opencode/beam-free", "opencode/big-pickle"], ollama=["qwen3:8b", "deepseek-coder:6.7b"])
        ids = {m.id for m in model_registry.get_all_models()}
        self.assertTrue({"opencode/beam-free", "qwen3:8b"} <= ids)
        self.assertEqual(model_registry.get_model("qwen3:8b").cost_factor, 0.0)  # local models are free
        self.assertFalse(model_registry.model_usable(model_registry.get_model("opencode/nemotron-3-super-free")))
        self.assertTrue(model_registry.model_usable(model_registry.get_model("opencode/big-pickle")))
        self.assertTrue(model_registry.model_usable(model_registry.get_model("deepseek")))  # runs deepseek-coder, which is installed
        self.assertFalse(model_registry.model_usable(model_registry.get_model("qwen2.5-coder")))  # not installed
        self.assertIn(model_registry.model_substitute(model_registry.get_model("qwen2.5-coder")).id, {"qwen3:8b", "deepseek-coder:6.7b"})  # an installed one

    def test_with_no_answers_nothing_is_added_or_ruled_out(self):
        for mid in ("gemini-3.1-pro-preview", "opencode/nemotron-3-super-free", "qwen2.5-coder", "claude-opus-4-7"):
            self.assertTrue(model_registry.model_usable(model_registry.get_model(mid)), mid)

    def test_claude_models_it_offered_or_you_used_are_added_without_a_key(self):
        claude = self.base / "claude"
        (claude / "stats-cache.json").write_text(json.dumps({"modelUsage": {"claude-opus-5-5": {}, "claude-sonnet-5-5": {}, "<synthetic>": {}}}))
        (claude / ".claude.json").write_text(json.dumps({"additionalModelOptionsCache": [{"value": "claude-fable-5-1[1m]", "label": "Fable"}]}))
        self.assertEqual(model_registry.claude_seen_models(), ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual(model_registry.get_model("claude-fable-5-1").tier, model_registry.ModelTier.EXTREME)

    def test_refreshing_keeps_each_providers_last_answer_when_it_cannot_be_reached(self):
        self.cache(agy=[{"slug": "gemini-4-argon-high", "name": "Gemini 4 Argon (High)"}], opencode=["opencode/beam-free"])
        with patch.object(model_registry, "preferred_cli", return_value="agy"), \
             patch.object(model_registry.shutil, "which", return_value="/bin/x"), \
             patch.object(model_registry.subprocess, "run", side_effect=[MagicMock(returncode=1, stdout="", stderr="Please sign in"),
                                                                        MagicMock(returncode=0, stdout="opencode/beam-free\nopencode/new-free\n", stderr="")]), \
             patch("urllib.request.urlopen", side_effect=OSError("no ollama")):
            data = model_registry.refresh_provider_models()
        self.assertEqual(data["agy"][0]["slug"], "gemini-4-argon-high")  # Antigravity wasn't signed in: its last answer stays
        self.assertEqual(data["opencode"], ["opencode/beam-free", "opencode/new-free"])
        self.assertEqual(model_registry.read_provider_cache()["opencode"], data["opencode"])
        self.assertLess(model_registry.provider_cache_age(), 5)

    def test_a_list_kept_before_image_answers_were_asked_for_is_asked_again(self):
        self.cache(opencode=["opencode/beam-free"], fetched_at=time.time())
        self.assertTrue(model_registry.provider_cache_stale())
        self.cache(opencode=["opencode/beam-free"], opencode_images={}, fetched_at=time.time())
        self.assertFalse(model_registry.provider_cache_stale())

    def _refresh_seeing(self, keys, environ=None):
        """Refresh with OpenCode as the only CLI, and report the environment it was started with."""
        seen = []
        def run(cmd, **kw):
            seen.append(kw.get("env"))
            return MagicMock(returncode=0, stdout="opencode/beam-free\n", stderr="")
        clean = {k: v for k, v in os.environ.items() if k != "OPENROUTER_API_KEY"}
        with patch.object(model_registry, "preferred_cli", return_value="none"), \
             patch.object(model_registry.shutil, "which", side_effect=lambda name, **kw: "/bin/x" if name == "opencode" else None), \
             patch.object(model_registry.subprocess, "run", side_effect=run), \
             patch("urllib.request.urlopen", side_effect=OSError("no ollama")), \
             patch.dict(os.environ, {**clean, **(environ or {})}, clear=True):
            data = model_registry.refresh_provider_models(keys=keys)
        return data, seen

    def test_opencode_is_asked_what_it_offers_with_the_saved_keys_so_a_connected_provider_lists_models(self):
        data, seen = self._refresh_seeing({"OPENROUTER_API_KEY": "sk-or-v1-saved", "GROQ_API_KEY": ""})
        self.assertEqual(seen[0]["OPENROUTER_API_KEY"], "sk-or-v1-saved")  # OpenCode lists no OpenRouter models without it
        self.assertNotEqual(seen[0].get("GROQ_API_KEY"), "", "an empty key isn't sent")
        self.assertEqual(data["keyed"], ["OPENROUTER_API_KEY"])  # only keys that exist are remembered, never their values
        self.assertNotIn("sk-or-v1-saved", json.dumps(model_registry.read_provider_cache()))

    def test_a_key_already_in_the_environment_wins_and_no_keys_change_nothing(self):
        _, seen = self._refresh_seeing({"OPENROUTER_API_KEY": "sk-or-v1-saved"}, environ={"OPENROUTER_API_KEY": "sk-or-env"})
        self.assertIsNone(seen[0], "nothing to add: it keeps the environment it would have had")
        _, seen = self._refresh_seeing(None)
        self.assertIsNone(seen[0])

    def test_answers_asked_under_other_keys_are_stale_so_a_newly_connected_provider_is_picked_up(self):
        self._refresh_seeing({"OPENROUTER_API_KEY": "k"})
        self.assertFalse(model_registry.provider_cache_stale({"OPENROUTER_API_KEY": "k"}))
        self.assertTrue(model_registry.provider_cache_stale({"OPENROUTER_API_KEY": "k", "GROQ_API_KEY": "g"}), "a provider connected since")
        self.assertTrue(model_registry.provider_cache_stale({}), "a key removed since")
        self.assertFalse(model_registry.provider_cache_stale(None), "no key information: only age counts")

    def test_the_server_refresh_and_background_refresher_both_pass_the_saved_keys(self):
        server = (Path(__file__).resolve().parents[1] / "orchestrator/web/server.py").read_text()
        self.assertIn("model_registry.refresh_provider_models(keys=keys)", server)
        self.assertIn("start_provider_refresher(keys_fn=lambda: saved_provider_keys(server.root))", server)

    def test_antigravity_hosted_claude_models_are_kept_and_routed_via_agy(self):
        import llm
        agy_out = (
            self.AGY
            + "claude-sonnet-5-5-high\tClaude Sonnet 5.5 (High)\n"
            + "gemini-image-2\tGemini Image 2\n"
        )
        with patch.object(model_registry, "preferred_cli", return_value="agy"), \
             patch.object(llm, "preferred_cli", return_value="agy"), \
             patch.object(model_registry.shutil, "which", return_value="/bin/x"), \
             patch.object(model_registry.subprocess, "run", side_effect=[MagicMock(returncode=0, stdout=agy_out, stderr=""),
                                                                        MagicMock(returncode=1, stdout="", stderr="")]), \
             patch("urllib.request.urlopen", side_effect=OSError("no ollama")):
            data = model_registry.refresh_provider_models()
            slugs = {e["slug"] for e in data["agy"]}
            self.assertIn("claude-opus-5-5-high", slugs)
            self.assertIn("claude-sonnet-5-5-high", slugs)
            self.assertIn("gpt-oss-120b-medium", slugs)
            self.assertNotIn("gemini-image-2", slugs)  # image models stay out
            opus = model_registry.get_model("claude-opus-5-5-high")
            sonnet = model_registry.get_model("claude-sonnet-5-5-high")
            self.assertEqual((opus.family, opus.required_clis, opus.tier, opus.api_model_id),
                             ("gemini", ["gemini"], model_registry.ModelTier.EXTREME, "Claude Opus 5.5 (High)"))
            self.assertEqual((sonnet.family, sonnet.required_clis, sonnet.tier),
                             ("gemini", ["gemini"], model_registry.ModelTier.HIGH))
            self.assertTrue(model_registry.model_usable(sonnet))
            cmd = llm.get_llm_command("claude-sonnet-5-5-high", "/tmp/p.txt")
            self.assertIn("agy --model 'Claude Sonnet 5.5 (High)'", cmd)
            self.assertNotIn("claude -p", cmd)
            self.assertFalse(llm.web_capable("claude-sonnet-5-5-high"))


class ModelsNoticeTests(unittest.TestCase):
    """The page points out a change to the list of models once, until it is dismissed."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(base / "state"), "CODEX_HOME": str(base / "no-codex"), "CLAUDE_CONFIG_DIR": str(base / "no-claude")})
        env.start()
        self.addCleanup(env.stop)
        self.ids = ["a-model", "b-model"]
        ids = patch.object(model_registry, "usable_model_ids", side_effect=lambda: list(self.ids))
        ids.start()
        self.addCleanup(ids.stop)

    def test_the_first_look_only_records_the_list(self):
        self.assertIsNone(model_registry.models_notice())
        self.assertIsNone(model_registry.models_notice())

    def test_a_change_is_described_and_stays_until_dismissed(self):
        model_registry.models_notice()
        self.ids = ["b-model", "c-model", "d-model"]
        note = model_registry.models_notice()
        self.assertEqual((note["added"], note["removed"]), (["c-model", "d-model"], ["a-model"]))
        self.assertEqual(note["summary"], "2 new, 1 no longer available.")  # counts: the names are on the AI tools page
        self.assertEqual(model_registry.models_notice()["id"], note["id"])  # same note on every look, so the page shows it once
        model_registry.dismiss_models_notice()
        self.assertIsNone(model_registry.models_notice())

    def test_a_second_change_before_dismissing_adds_to_the_same_note(self):
        model_registry.models_notice()
        self.ids = ["a-model", "b-model", "c-model"]
        first = model_registry.models_notice()
        self.ids = ["a-model", "b-model", "c-model", "d-model"]
        second = model_registry.models_notice()
        self.assertEqual(second["added"], ["c-model", "d-model"])
        self.assertNotEqual(first["id"], second["id"])  # a changed note is shown again

    def test_long_lists_are_shortened(self):
        model_registry.models_notice()
        self.ids = self.ids + [f"new-{i}" for i in range(9)]
        note = model_registry.models_notice()
        self.assertEqual(note["summary"], "9 new.")  # a long list stays one short line; the names are on the AI tools page
        self.assertEqual(len(note["added"]), 9)


if __name__ == "__main__":
    unittest.main()


class FreeModelNamingTests(unittest.TestCase):
    """A hosted model is only free when OpenCode says so. `opencode/qwen-3.7-max`, an Alibaba flagship, was listed at no cost,
    ranked first in the Free tier of Ask AI, and failed for anyone whose plan doesn't include it."""

    def test_every_free_model_hosted_by_opencode_carries_its_free_marker(self):
        from orchestrator.scripts.model_registry import get_all_models
        free_without_marker = {"opencode/big-pickle"}  # OpenCode's own free model, which just isn't named that way
        unmarked = [m.id for m in get_all_models()
                    if m.cost_factor == 0.0 and "opencode" in m.required_clis and "ollama" not in m.required_clis
                    and not (m.id.startswith("opencode/") and m.id.endswith("-free"))
                    and not (m.id.startswith("openrouter/") and m.id.endswith(":free")) and m.id not in free_without_marker]
        self.assertEqual(unmarked, [], "hosted by OpenCode and listed as costing nothing, but not named -free")

    def test_the_qwen_flagship_is_not_in_the_free_tier(self):
        from orchestrator import project_chat
        from orchestrator.scripts.model_registry import get_model
        for model_id in ("qwen-3.7-max", "opencode/qwen-3.7-max"):
            with self.subTest(model=model_id):
                self.assertEqual(project_chat.classify(get_model(model_id)), "balanced")


class ModelAbilityTests(unittest.TestCase):
    """What the agent each model runs in can do: eligibility for work comes from abilities, quality only ranks."""

    def test_coding_agents_can_read_edit_and_run_commands(self):
        for model_id in ("claude-opus-4-8", "gemini-3.5-pro", "opencode/big-pickle", "copilot", "hermes"):
            model = model_registry.get_model(model_id)
            if model is None:
                continue
            with self.subTest(model=model_id):
                self.assertTrue({"repo_read", "file_edit", "shell", "structured_output"} <= model_registry.abilities(model))
                self.assertTrue(model_registry.can_edit_files(model))

    def test_text_only_local_models_only_answer(self):
        for model_id in ("qwen2.5-coder", "qwen-3.7-max"):
            with self.subTest(model=model_id):
                model = model_registry.get_model(model_id)
                self.assertEqual(model_registry.abilities(model) - {"long_context", "vision"}, {"structured_output"})
                self.assertFalse(model_registry.can_edit_files(model))
        # The same model through OpenCode is an agent, so it can edit.
        self.assertTrue(model_registry.can_edit_files(model_registry.get_model("opencode/qwen-3.7-max")))

    def test_vision_and_long_context_come_from_the_model(self):
        meta = model_registry.ModelMetadata(id="x", family="claude", tier=model_registry.ModelTier.HIGH,
                                            capabilities=[model_registry.ModelCapability.VISION, model_registry.ModelCapability.CONTEXT])
        self.assertTrue({"vision", "long_context"} <= model_registry.abilities(meta))
        plain = model_registry.ModelMetadata(id="y", family="claude", tier=model_registry.ModelTier.HIGH)
        self.assertFalse({"vision", "long_context"} & model_registry.abilities(plain))
        self.assertTrue(model_registry.abilities(plain) <= set(model_registry.ABILITIES))

    def test_verifier_prefers_high_tier_over_low_tier_free_local_model(self):
        low_local = model_registry.ModelMetadata(
            id="deepseek-coder:latest",
            family="ollama",
            tier=model_registry.ModelTier.LOW,
            capabilities=[model_registry.ModelCapability.CODING, model_registry.ModelCapability.REASONING],
            cost_factor=0.0,
        )
        high_cloud = model_registry.ModelMetadata(
            id="claude-opus-4-8",
            family="claude",
            tier=model_registry.ModelTier.HIGH,
            capabilities=[model_registry.ModelCapability.CODING, model_registry.ModelCapability.REASONING],
            cost_factor=1.0,
        )
        from model_router import get_prioritized_models
        with unittest.mock.patch.object(model_registry, "MODELS", [low_local, high_cloud]):
            ranked = get_prioritized_models(
                role="verifier",
                allowed_models=["deepseek-coder:latest", "claude-opus-4-8"],
            )
        self.assertEqual(ranked[0], "claude-opus-4-8")

    def test_free_only_never_falls_back_to_paid(self):
        paid = model_registry.ModelMetadata(
            id="claude-opus-4-8",
            family="claude",
            tier=model_registry.ModelTier.EXTREME,
            capabilities=[model_registry.ModelCapability.CODING, model_registry.ModelCapability.REASONING],
            cost_factor=10.0,
        )
        from model_router import get_prioritized_models
        with unittest.mock.patch.object(model_registry, "MODELS", [paid]):
            ranked = get_prioritized_models(role="verifier", allowed_models=["claude-opus-4-8"], free_only=True)
        self.assertEqual(ranked, [])

    def test_text_only_ollama_excluded_from_tool_dependent_roles(self):
        text_only = model_registry.ModelMetadata(
            id="deepseek-coder:latest",
            family="ollama",
            tier=model_registry.ModelTier.LOW,
            capabilities=[model_registry.ModelCapability.CODING],
            cost_factor=0.0,
        )
        opencode_agent = model_registry.ModelMetadata(
            id="opencode/qwen-3.7-max",
            family="opencode",
            tier=model_registry.ModelTier.MEDIUM,
            capabilities=[model_registry.ModelCapability.CODING],
            cost_factor=0.0,
            required_clis=["opencode"],
        )
        from model_router import get_prioritized_models
        with unittest.mock.patch.object(model_registry, "MODELS", [text_only, opencode_agent]):
            ranked = get_prioritized_models(role="builder", allowed_models=["deepseek-coder:latest", "opencode/qwen-3.7-max"])
        self.assertEqual(ranked, ["opencode/qwen-3.7-max"])

    def test_capability_checks_cache_roundtrip(self):
        import tempfile
        from pathlib import Path
        from orchestrator import capability_checks

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cap_cache.json"
            def fake_runner(model_id, prompt, ws):
                if "valid JSON" in prompt:
                    return '{"status": "approved", "comments": "ok"}'
                if "Read probe.txt" in prompt:
                    return (ws / "probe.txt").read_text(encoding="utf-8")
                if "Edit probe.txt" in prompt:
                    token = prompt.rsplit(": ", 1)[-1].strip()
                    (ws / "probe.txt").write_text(token, encoding="utf-8")
                    return "done"
                if "shell_out.txt" in prompt:
                    token = prompt.split("'")[1]
                    (ws / "shell_out.txt").write_text(token, encoding="utf-8")
                    return "done"
                return ""

            res = capability_checks.verify_model_capabilities(
                "opencode/qwen-3.7-max", "opencode", fake_runner, cache_path=cache_path, machine="test-host", config_hash="v1"
            )
            self.assertTrue(all(res.values()))
            verified = capability_checks.get_verified_capabilities(
                "opencode/qwen-3.7-max", "opencode", cache_path=cache_path, machine="test-host", config_hash="v1"
            )
            self.assertEqual(verified, frozenset({"structured_output", "repo_read", "file_edit", "shell"}))
            # Config change invalidates cache
            self.assertEqual(
                capability_checks.get_verified_capabilities(
                    "opencode/qwen-3.7-max", "opencode", cache_path=cache_path, machine="test-host", config_hash="v2"
                ),
                frozenset(),
            )

    def test_mandatory_capabilities_never_restore_incapable_models(self):
        text_only = model_registry.ModelMetadata(
            id="deepseek-coder:latest",
            family="ollama",
            tier=model_registry.ModelTier.LOW,
            capabilities=[model_registry.ModelCapability.CODING],
            cost_factor=0.0,
        )
        from model_router import get_prioritized_models
        with unittest.mock.patch.object(model_registry, "MODELS", [text_only]):
            ranked = get_prioritized_models(role="builder", allowed_models=["deepseek-coder:latest"], free_only=False)
        self.assertEqual(ranked, [])
