"""Regression tests for nested OpenCode free providers, strict free-only safety, TLS verification, project-scoped auth, and consolidated recovery."""
from __future__ import annotations

import io
import json
import os
import ssl
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from orchestrator import ai_providers, blockers, opencode_providers, project_chat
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
    def test_only_structurally_free_models_are_zero_cost(self) -> None:
        or_free = model_registry.heuristic_classify("openrouter/google/gemma-4-31b-it:free", "opencode")
        or_paid = model_registry.heuristic_classify("openrouter/anthropic/claude-sonnet-4", "opencode")
        groq_m = model_registry.heuristic_classify("groq/qwen/qwen3.8-27b", "opencode")
        google_m = model_registry.heuristic_classify("google/gemini-2.5-flash-lite", "opencode")
        copilot_m = model_registry.heuristic_classify("github-copilot/gpt-4o", "opencode")

        self.assertEqual(or_free.cost_factor, 0.0)
        self.assertGreater(or_paid.cost_factor, 0.0)
        # Providers with free tiers that can still incur charges must NOT be cost_factor == 0.0.
        self.assertGreater(groq_m.cost_factor, 0.0)
        self.assertGreater(google_m.cost_factor, 0.0)
        self.assertGreater(copilot_m.cost_factor, 0.0)
        self.assertEqual(or_free.required_clis, ["opencode"])
        self.assertTrue(model_registry.can_edit_files(or_free))


class CredentialDetectionAndSecurityTests(unittest.TestCase):
    def test_detect_opencode_auth_parses_cli_output(self) -> None:
        fake_res = mock.Mock(stdout="github-copilot  oauth\nopenrouter  api\n", stderr="", returncode=0)
        with mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
            found = opencode_providers.detect_opencode_auth(runner=lambda *a, **kw: fake_res)
        self.assertEqual(found, {"github-copilot", "openrouter"})

    def test_unconnected_free_providers_respects_verified_only(self) -> None:
        all_unconnected = opencode_providers.unconnected_free_providers(
            {"groq_api_key": "gsk_test"},
            opencode_installed=True,
            opencode_auth={"github-copilot"},
            usage_holds=[],
        )
        self.assertEqual([p["id"] for p in all_unconnected], ["openrouter", "google"])

        verified_unconnected = opencode_providers.unconnected_free_providers(
            {"groq_api_key": "gsk_test"},
            opencode_installed=True,
            opencode_auth={"github-copilot"},
            usage_holds=[],
            verified_only=True,
        )
        self.assertEqual([p["id"] for p in verified_unconnected], ["openrouter"])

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

    def test_tls_errors_fail_closed_without_unverified_fallback(self) -> None:
        def raise_ssl(req, timeout=10):
            raise ssl.SSLCertVerificationError("certificate verify failed")

        ok, err = opencode_providers.validate_provider_key("groq", "gsk_ok", opener=raise_ssl)
        self.assertFalse(ok)
        self.assertIn("tls certificate verification failed", err.lower())

        started = opencode_providers.start_openrouter_oauth("http://127.0.0.1:8080/cb")
        with self.assertRaises(RuntimeError) as ctx:
            opencode_providers.exchange_openrouter_code("code", started["state"], opener=raise_ssl)
        self.assertIn("tls certificate verification failed", str(ctx.exception).lower())

    def test_save_provider_key_is_project_scoped_and_does_not_mutate_os_environ(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored: dict[str, str] = {}

            class OkResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GROQ_API_KEY", None)
                opencode_providers.save_provider_key(
                    root,
                    "groq",
                    "gsk_project_only",
                    lambda _r: dict(stored),
                    lambda _r, data: stored.update(data),
                    opener=lambda req, timeout=10: OkResp(),
                )
                self.assertEqual(stored.get("groq_api_key"), "gsk_project_only")
                self.assertNotIn("GROQ_API_KEY", os.environ)

    def test_disconnect_provider_fails_closed_if_logout_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = {"openrouter_api_key": "sk-or-v1-keep"}
            fake_list = mock.Mock(stdout="openrouter  api\n", stderr="", returncode=0)
            fake_logout_fail = mock.Mock(stdout="", stderr="logout failed", returncode=1)

            def fake_run(cmd, **kwargs):
                if cmd[1:3] == ["auth", "list"]:
                    return fake_list
                return fake_logout_fail

            with mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
                with self.assertRaises(RuntimeError):
                    opencode_providers.disconnect_provider(
                        root,
                        "openrouter",
                        lambda _r: dict(stored),
                        lambda _r, data: stored.clear() or stored.update(data),
                        runner=fake_run,
                    )
            self.assertEqual(stored.get("openrouter_api_key"), "sk-or-v1-keep")

    def test_extra_api_keys_registered_in_ai_providers(self) -> None:
        envs = {env for _setting, _label, env in ai_providers.API_KEYS}
        self.assertIn("OPENROUTER_API_KEY", envs)
        self.assertIn("GROQ_API_KEY", envs)
        self.assertIn("GEMINI_API_KEY", envs)


class BlockerAndRecoveryTests(unittest.TestCase):
    def test_usage_limit_blocker_clears_when_alternative_route_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blocker = {"kind": "usage_limit", "until": time.time() + 3600, "free_only": True}
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False):
                self.assertFalse(blockers.is_cleared(blocker, root))
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=True):
                self.assertTrue(blockers.is_cleared(blocker, root))

    def test_quota_recovery_state_derived_from_remaining_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {
                "job_id": "j1",
                "free_only": True,
                "blocker": {"kind": "usage_limit", "until": time.time() + 1800},
                "last_error": "Error: Free usage limit reached.",
            }
            primary = {"label": "AI usage limit reached"}
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=True):
                self.assertEqual(opencode_providers.quota_recovery_state(job, primary, root), {})
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False), \
                 mock.patch("orchestrator.opencode_providers.detect_opencode_auth", return_value=set()):
                st = opencode_providers.quota_recovery_state(job, primary, root, settings={})
                self.assertTrue(st["free_ai_exhausted"])
                self.assertTrue(st["auto_resume_enabled"])
                self.assertEqual([p["id"] for p in st["unconnected_free_providers"]], ["openrouter"])


if __name__ == "__main__":
    unittest.main()
