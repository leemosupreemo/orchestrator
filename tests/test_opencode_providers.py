"""Regression tests for nested OpenCode free providers, quota isolation, OAuth PKCE, and job auto-resume."""
from __future__ import annotations

import io
import json
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from orchestrator import ai_providers, opencode_providers, project_chat
from orchestrator.scripts import model_registry


class QuotaGroupIsolationTests(unittest.TestCase):
    def test_exhausting_opencode_zen_does_not_disable_other_opencode_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checks_file = Path(tmp) / "checks.json"
            with mock.patch.object(project_chat, "checks_path", return_value=checks_file):
                now = time.time()
                hold = project_chat.record_out_of_usage(
                    "opencode/flint-40b-free",
                    "Error: Free usage limit reached.",
                    now=now,
                )
                self.assertEqual(hold["family"], "opencode-zen")
                self.assertIsNotNone(project_chat.out_of_usage("opencode/iceman-free", now=now + 1))
                self.assertIsNone(project_chat.out_of_usage("openrouter/google/gemma-4-31b-it:free", now=now + 1))
                self.assertIsNone(project_chat.out_of_usage("groq/qwen/qwen3.8-27b", now=now + 1))
                self.assertIsNone(project_chat.out_of_usage("google/gemini-2.5-flash-lite", now=now + 1))
                self.assertIsNone(project_chat.out_of_usage("github-copilot/gpt-4o", now=now + 1))


class FreeOnlyClassificationTests(unittest.TestCase):
    def test_openrouter_free_vs_paid_and_groq_google_copilot(self) -> None:
        or_free = model_registry.heuristic_classify("openrouter/google/gemma-4-31b-it:free", "opencode")
        or_paid = model_registry.heuristic_classify("openrouter/anthropic/claude-sonnet-4", "opencode")
        groq_m = model_registry.heuristic_classify("groq/qwen/qwen3.8-27b", "opencode")
        google_m = model_registry.heuristic_classify("google/gemini-2.5-flash-lite", "opencode")
        copilot_m = model_registry.heuristic_classify("github-copilot/gpt-4o", "opencode")

        self.assertEqual(or_free.cost_factor, 0.0)
        self.assertGreater(or_paid.cost_factor, 0.0)
        self.assertEqual(groq_m.cost_factor, 0.0)
        self.assertEqual(google_m.cost_factor, 0.0)
        self.assertEqual(copilot_m.cost_factor, 0.0)
        self.assertEqual(or_free.required_clis, ["opencode"])
        self.assertTrue(model_registry.can_edit_files(or_free))


class CredentialDetectionAndAuthTests(unittest.TestCase):
    def test_detect_opencode_auth_parses_cli_output(self) -> None:
        fake_res = mock.Mock(stdout="github-copilot  oauth\nopenrouter  api\n", stderr="", returncode=0)
        with mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
            found = opencode_providers.detect_opencode_auth(runner=lambda *a, **kw: fake_res)
        self.assertEqual(found, {"github-copilot", "openrouter"})

    def test_unconnected_free_providers_excludes_connected(self) -> None:
        unconnected = opencode_providers.unconnected_free_providers(
            {"groq_api_key": "gsk_test"},
            opencode_installed=True,
            opencode_auth={"github-copilot"},
            usage_holds=[],
        )
        ids = [p["id"] for p in unconnected]
        self.assertEqual(ids, ["openrouter", "google"])

    def test_openrouter_pkce_round_trip(self) -> None:
        started = opencode_providers.start_openrouter_oauth(
            "http://127.0.0.1:8080/api/opencode/openrouter/callback",
            retry_job="job-123",
            return_hash="/jobs/job-123",
            project_root="/tmp/proj",
        )
        self.assertIn("https://openrouter.ai/auth?", started["auth_url"])
        self.assertIn("code_challenge_method=S256", started["auth_url"])

        class FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps({"key": "sk-or-v1-abc"}).encode("utf-8")

        result = opencode_providers.exchange_openrouter_code(
            "auth-code-xyz",
            started["state"],
            opener=lambda req, timeout=15: FakeResp(),
        )
        self.assertEqual(result["key"], "sk-or-v1-abc")
        self.assertEqual(result["retry_job"], "job-123")
        self.assertEqual(result["project_root"], "/tmp/proj")

    def test_validate_provider_key_handles_success_and_401(self) -> None:
        class OkResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        ok, err = opencode_providers.validate_provider_key("groq", "gsk_ok", opener=lambda req, timeout=10: OkResp())
        self.assertTrue(ok)
        self.assertEqual(err, "")

        def fail_401(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))

        ok2, err2 = opencode_providers.validate_provider_key("groq", "gsk_bad", opener=fail_401)
        self.assertFalse(ok2)
        self.assertIn("rejected", err2.lower())

    def test_extra_api_keys_registered_in_ai_providers(self) -> None:
        envs = {env for _setting, _label, env in ai_providers.API_KEYS}
        self.assertIn("OPENROUTER_API_KEY", envs)
        self.assertIn("GROQ_API_KEY", envs)
        self.assertIn("GEMINI_API_KEY", envs)


if __name__ == "__main__":
    unittest.main()
