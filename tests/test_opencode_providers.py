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
        self.assertEqual([p["id"] for p in all_unconnected], ["openrouter", "google", "dl-free", "zai-free", "nous-free"])

        verified_unconnected = opencode_providers.unconnected_free_providers(
            {"groq_api_key": "gsk_test"},
            opencode_installed=True,
            opencode_auth={"github-copilot"},
            usage_holds=[],
            verified_only=True,
        )
        self.assertEqual([p["id"] for p in verified_unconnected], ["openrouter", "dl-free", "zai-free", "nous-free"])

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
                 mock.patch("orchestrator.opencode_providers.detect_opencode_auth", return_value=set()), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
                st = opencode_providers.quota_recovery_state(job, primary, root, settings={})
                self.assertTrue(st["free_ai_exhausted"])
                self.assertTrue(st["auto_resume_enabled"])
                self.assertEqual([p["id"] for p in st["unconnected_free_providers"]], ["openrouter", "dl-free", "zai-free", "nous-free"])

    def test_quota_recovery_respects_allowed_models_capabilities_and_machine_eligibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = {"label": "AI usage limit reached"}
            # Allowed model restricts to Groq only: excluded from automatic recovery in both modes.
            groq_meta = model_registry.heuristic_classify("groq/qwen/qwen3.8-27b", "opencode")
            img_meta = model_registry.heuristic_classify("google/gemini-2.5-flash-image", "opencode")
            known_map = {groq_meta.id: groq_meta, img_meta.id: img_meta}
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False), \
                 mock.patch("orchestrator.opencode_providers.detect_opencode_auth", return_value=set()), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"), \
                 mock.patch("orchestrator.scripts.model_registry.get_model", side_effect=lambda mid: known_map.get(mid)):
                free_job = {
                    "job_id": "j-free",
                    "free_only": True,
                    "allowed_models": ["groq/qwen/qwen3.8-27b"],
                    "blocker": {"kind": "usage_limit", "until": time.time() + 1800},
                }
                st_free = opencode_providers.quota_recovery_state(free_job, primary, root, settings={})
                self.assertEqual(st_free["unconnected_free_providers"], [])

                paid_job = {
                    "job_id": "j-paid",
                    "free_only": False,
                    "allowed_models": ["groq/qwen/qwen3.8-27b"],
                    "blocker": {"kind": "usage_limit", "until": time.time() + 1800},
                }
                st_paid = opencode_providers.quota_recovery_state(paid_job, primary, root, settings={})
                self.assertEqual(st_paid["unconnected_free_providers"], [])

                # Non-coding (image-only) allowed model cannot unblock a builder job.
                img_job = {
                    "job_id": "j-img",
                    "free_only": False,
                    "allowed_models": ["google/gemini-2.5-flash-image"],
                    "blocker": {"kind": "usage_limit", "until": time.time() + 1800},
                }
                st_img = opencode_providers.quota_recovery_state(img_job, primary, root, settings={})
                self.assertEqual(st_img["unconnected_free_providers"], [])

            # If opencode is not installed on this machine, nested OpenCode providers are not eligible.
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value=None):
                st_no_cli = opencode_providers.quota_recovery_state(
                    {"job_id": "j-no-cli", "free_only": True, "blocker": {"kind": "usage_limit", "until": time.time() + 1800}},
                    primary,
                    root,
                    settings={},
                )
                self.assertEqual(st_no_cli["unconnected_free_providers"], [])

    def test_shared_credentials_for_google_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored: dict[str, str] = {}

            class OkResp:
                status = 200
                def __enter__(self): return self
                def __exit__(self, *a): return False

            opencode_providers.save_provider_key(
                root,
                "google",
                "AIza-shared-test",
                lambda _r: dict(stored),
                lambda _r, data: stored.update(data),
                opener=lambda req, timeout=10: OkResp(),
            )
            self.assertEqual(stored.get("gemini_api_key"), "AIza-shared-test")
            statuses = {
                p["id"]: p
                for p in opencode_providers.provider_statuses(stored, opencode_installed=True, opencode_auth=set(), ready_models=set())
            }
            self.assertTrue(statuses["google"]["connected"])
            self.assertEqual(statuses["google"]["source"], "settings")
            self.assertFalse(statuses["google"]["ready"])

    def test_after_provider_connected_without_eligible_models_does_not_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            resume_called = []
            with mock.patch("orchestrator.project_setup.refresh_ready_models"), \
                 mock.patch("orchestrator.project_setup.models_ready_here", return_value=["groq/qwen/qwen3.8-27b"]), \
                 mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False):
                outcome = opencode_providers.after_provider_connected(
                    root,
                    "openrouter",
                    retry_job="j1",
                    job_data={"free_only": True},
                    settings={},
                    refresh_models_fn=lambda _r: None,
                    resume_fn=lambda: resume_called.append("called") or ["j1"],
                )
            self.assertTrue(outcome["connected"])
            self.assertFalse(outcome["ready"])
            self.assertFalse(outcome["eligible"])
            self.assertEqual(outcome["resumed"], [])
            self.assertEqual(resume_called, [])

    def test_oauth_cancellation_and_failure_preserve_originating_context(self) -> None:
        from orchestrator.web import server as ui
        started = opencode_providers.start_openrouter_oauth(
            "http://127.0.0.1:8080/api/opencode/openrouter/callback",
            retry_job="job-42",
            return_hash="/jobs/job-42",
            project_root="/tmp/proj",
        )
        sent = []
        fake_handler = mock.Mock()
        fake_handler._send = lambda status, body, ctype, headers=None: sent.append((status, headers or {}))
        fake_handler._audit = mock.Mock()
        ui.UIHandler._handle_openrouter_oauth_callback(
            fake_handler,
            {"error": ["access_denied"], "state": [started["state"]]},
        )
        self.assertEqual(len(sent), 1)
        status, headers = sent[0]
        self.assertEqual(int(status), 303)
        self.assertIn("/#/jobs/job-42?oc_error=", headers.get("Location", ""))

    def test_opencode_connect_skips_picker_when_single_provider_or_preselected(self) -> None:
        import subprocess
        js_path = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "opencode-connect.js"
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = ["html.js", "opencode-connect.js"].map((name) => fs.readFileSync({json.dumps(str(js_path.parent))} + "/" + name, "utf8")).join("\\n");
async function runCase(opts) {{
  let dialogTitle = "", dialogBody = "";
  const sandbox = {{
    window: {{}},
    document: {{}},
    TextDecoder,
    URLSearchParams,
    console,
  }};
  sandbox.window = sandbox;
  vm.runInNewContext(code, sandbox);
  const el = {{ hidden: false, disabled: false, innerHTML: "", querySelectorAll: () => [], onclick: null }};
  await sandbox.OpenCodeConnect.open({{
    ...opts,
    api: async () => ({{ opencode_providers: opts.providers || [] }}),
    formDialog: (title, body) => {{ dialogTitle = title; dialogBody = body; return new Promise(() => {{}}); }},
    toast: () => {{}},
    route: async () => {{}},
    esc: (s) => String(s || ""),
    $: () => el,
  }});
  return {{ dialogTitle, hasPicker: dialogBody.includes("Choose a free provider") }};
}}
(async () => {{
  const single = await runCase({{
    retryJob: "j1",
    providers: [{{ id: "openrouter", name: "OpenRouter", subtitle: "Free tier", auth_type: "oauth_pkce", connected: false }}],
  }});
  const preselected = await runCase({{
    provider: "groq",
    providers: [
      {{ id: "openrouter", name: "OpenRouter", subtitle: "Free tier", connected: false }},
      {{ id: "groq", name: "Groq", subtitle: "Free tier", connected: false }},
    ],
  }});
  const multi = await runCase({{
    retryJob: "j1",
    providers: [
      {{ id: "openrouter", name: "OpenRouter", subtitle: "Free tier", connected: false }},
      {{ id: "groq", name: "Groq", subtitle: "Free tier", connected: false }},
    ],
  }});
  process.stdout.write(JSON.stringify({{ single, preselected, multi }}));
}})();
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertFalse(data["single"]["hasPicker"])
        self.assertEqual(data["single"]["dialogTitle"], "Connect OpenRouter")
        self.assertFalse(data["preselected"]["hasPicker"])
        self.assertEqual(data["preselected"]["dialogTitle"], "Connect Groq")
        self.assertTrue(data["multi"]["hasPicker"])
        self.assertEqual(data["multi"]["dialogTitle"], "Add free AI")

    def test_zen_readiness_and_unknown_readiness_distinction(self) -> None:
        statuses_ready = {
            p["id"]: p
            for p in opencode_providers.provider_statuses(
                {}, opencode_installed=True, opencode_auth=set(), usage_holds=[],
                ready_models={"opencode/big-pickle"},
            )
        }
        self.assertTrue(statuses_ready["opencode-zen"]["connected"])
        self.assertTrue(statuses_ready["opencode-zen"]["ready"])

        statuses_empty = {
            p["id"]: p
            for p in opencode_providers.provider_statuses(
                {}, opencode_installed=True, opencode_auth=set(), usage_holds=[],
                ready_models=set(),
            )
        }
        self.assertFalse(statuses_empty["opencode-zen"]["ready"])

        statuses_unknown = {
            p["id"]: p
            for p in opencode_providers.provider_statuses(
                {}, opencode_installed=True, opencode_auth=set(), usage_holds=[],
                ready_models=None,
            )
        }
        self.assertIsNone(statuses_unknown["opencode-zen"]["ready"])

    def test_assigned_machine_and_stage_restrictions_and_preserved_job_cost_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator" / "config").mkdir(parents=True)
            (root / ".orchestrator" / "config" / "machines.json").write_text(json.dumps({
                "machines": [
                    {"name": "Local Mac", "execution_mode": "local", "enabled": True},
                    {"name": "Build Mac", "execution_mode": "ssh", "enabled": True},
                ]
            }))
            primary = {"label": "AI usage limit reached"}
            # Assigned to SSH machine -> local providers cannot unblock it.
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False):
                st_ssh = opencode_providers.quota_recovery_state(
                    {"job_id": "j-ssh", "assigned_machine": "Build Mac", "blocker": {"kind": "usage_limit", "until": time.time() + 600}},
                    primary, root, settings={},
                )
            self.assertTrue(st_ssh["machine_restricted"])
            self.assertEqual(st_ssh["unconnected_free_providers"], [])

            # Planning & verification stages use planner/verifier roles; existing job free_only=False is preserved even if settings["free_only"]=True.
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False), \
                 mock.patch("orchestrator.opencode_providers.detect_opencode_auth", return_value=set()), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
                st_plan = opencode_providers.quota_recovery_state(
                    {"job_id": "j-plan", "status": "planning", "free_only": False, "blocker": {"kind": "usage_limit", "until": time.time() + 600}},
                    primary, root, settings={"free_only": True},
                )
                self.assertNotIn("groq", [p["id"] for p in st_plan["unconnected_free_providers"]])
                st_verify = opencode_providers.quota_recovery_state(
                    {"job_id": "j-verify", "status": "verifying", "free_only": True, "blocker": {"kind": "usage_limit", "until": time.time() + 600}},
                    primary, root, settings={"free_only": True},
                )
                self.assertEqual([p["id"] for p in st_verify["unconnected_free_providers"]], ["openrouter", "dl-free", "zai-free", "nous-free"])

    def test_unrelated_job_resuming_and_failed_model_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Unrelated job resumes, but retry_job does not -> job_resumed=False and remaining_blocker surfaced.
            with mock.patch("orchestrator.project_setup.refresh_ready_models"), \
                 mock.patch("orchestrator.project_setup.models_ready_here", return_value=["openrouter/google/gemma-4-31b-it:free"]), \
                 mock.patch("orchestrator.opencode_providers.has_available_route", return_value=True):
                outcome = opencode_providers.after_provider_connected(
                    root, "openrouter", retry_job="j-target",
                    job_data={"free_only": True, "blocker": {"kind": "git_lock", "title": "Git is locked"}},
                    settings={}, refresh_models_fn=lambda _r: None, resume_fn=lambda: ["j-unrelated"],
                )
            self.assertFalse(outcome["job_resumed"])
            self.assertEqual(outcome["resumed"], ["j-unrelated"])
            self.assertIn("Git is locked", outcome["remaining_blocker"])

            # Failed model discovery -> ready=None (unknown), eligible=False, no resume.
            def boom(_r):
                raise RuntimeError("discovery failed")

            with mock.patch("orchestrator.project_setup.refresh_ready_models"), \
                 mock.patch("orchestrator.project_setup.models_ready_here", return_value=[]):
                failed = opencode_providers.after_provider_connected(
                    root, "openrouter", retry_job="j-target",
                    job_data={"free_only": True}, settings={},
                    refresh_models_fn=boom, resume_fn=lambda: ["j-target"],
                )
            self.assertIsNone(failed["ready"])
            self.assertFalse(failed["eligible"])
            self.assertFalse(failed["job_resumed"])
            self.assertIn("Could not verify", failed["remaining_blocker"])

    def test_after_provider_connected_forgets_prior_rejected_key_failures(self) -> None:
        from orchestrator import project_chat
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checks_file = root / "model_checks.json"
            with mock.patch.object(project_chat, "checks_path", return_value=checks_file):
                project_chat._CHECKS_MEMO = None
                project_chat.record_model_failure("openrouter/google/gemma-4-31b-it:free", "401 Unauthorized", key_rejected=True)
                self.assertIn("openrouter", project_chat.rejected_providers(project_chat.load_checks()))
                with mock.patch("orchestrator.project_setup.refresh_ready_models"), \
                     mock.patch("orchestrator.project_setup.models_ready_here", return_value=["openrouter/google/gemma-4-31b-it:free"]):
                    opencode_providers.after_provider_connected(
                        root, "openrouter", settings={}, refresh_models_fn=lambda _r: None,
                    )
                self.assertNotIn("openrouter", project_chat.rejected_providers(project_chat.load_checks()))

    def test_shared_gemini_removal_and_env_credential_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stored = {"gemini_api_key": "AIza-shared"}
            with mock.patch("orchestrator.opencode_providers._opencode_bin", return_value=None), \
                 mock.patch("shutil.which", return_value="/usr/local/bin/gemini"):
                with self.assertRaises(RuntimeError) as ctx:
                    opencode_providers.disconnect_provider(
                        root, "google", lambda _r: dict(stored),
                        lambda _r, d: stored.clear() or stored.update(d),
                        remove_shared=False,
                    )
                self.assertIn("shared with Gemini CLI", str(ctx.exception))
                self.assertEqual(stored.get("gemini_api_key"), "AIza-shared")

                res = opencode_providers.disconnect_provider(
                    root, "google", lambda _r: dict(stored),
                    lambda _r, d: stored.clear() or stored.update(d),
                    remove_shared=True,
                )
                self.assertTrue(res["disconnected"])
                self.assertNotIn("gemini_api_key", stored)

            with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_env_only"}, clear=False), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value=None):
                statuses = {
                    p["id"]: p for p in opencode_providers.provider_statuses(
                        {}, opencode_installed=True, opencode_auth=set(), usage_holds=[], ready_models=set(),
                    )
                }
                self.assertEqual(statuses["groq"]["credential_scope"], "environment")
                with self.assertRaises(RuntimeError) as env_ctx:
                    opencode_providers.disconnect_provider(
                        root, "groq", lambda _r: {}, lambda _r, _d: None,
                    )
                self.assertIn("environment variable GROQ_API_KEY", str(env_ctx.exception))

    def test_opencode_connect_multi_provider_locks_switching_during_auth(self) -> None:
        import subprocess
        js_path = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "opencode-connect.js"
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = ["html.js", "opencode-connect.js"].map((name) => fs.readFileSync({json.dumps(str(js_path.parent))} + "/" + name, "utf8")).join("\\n");
(async () => {{
  let dialogBody = "", assigned = "";
  const pickButtons = [{{ disabled: false, dataset: {{ ocPick: "openrouter" }}, onclick: null }}, {{ disabled: false, dataset: {{ ocPick: "groq" }}, onclick: null }}];
  const elements = {{
    "#oc-connect-modal": {{
      innerHTML: "",
      querySelectorAll: (sel) => sel === "[data-oc-pick]" ? pickButtons : [],
    }},
    "#oc-connect-status": {{ className: "", textContent: "" }},
    "#dialog-ok": {{ hidden: false }},
  }};
  const sandbox = {{
    window: {{}}, document: {{ getElementById: (id) => elements["#" + id] || null }}, TextDecoder, URLSearchParams, console,
    location: {{ origin: "https://app.example", assign: (url) => {{ assigned = url; }} }}, URL, Account: {{ isHosted: () => true }},
  }};
  sandbox.window = sandbox;
  vm.runInNewContext(code, sandbox);
  let resolveApi;
  await sandbox.OpenCodeConnect.open({{
    retryJob: "j1",
    providers: [
      {{ id: "openrouter", name: "OpenRouter", subtitle: "Free tier", verified_free: true, connected: false }},
      {{ id: "groq", name: "Groq", subtitle: "Free tier", verified_free: false, connected: false }},
    ],
    api: () => new Promise((r) => {{ resolveApi = r; }}),
    formDialog: (_t, body) => {{ dialogBody = body; return new Promise(() => {{}}); }},
    toast: () => {{}}, route: async () => {{}}, esc: (s) => String(s || ""),
    $: (sel) => elements[sel] || null,
  }});
  const oauthPromise = elements["#dialog-ok"].onclick();
  const disabledDuringAuth = pickButtons.every((b) => b.disabled);
  resolveApi({{ auth_url: "https://openrouter.ai/auth?callback_url=" + encodeURIComponent("https://mac.example/api/opencode/openrouter/callback") + "&state=s1", state: "s1" }});
  await oauthPromise;
  const sent = new URL(assigned);
  process.stdout.write(JSON.stringify({{ hasSelectableRows: dialogBody.includes('class="list"'), disabledDuringAuth, back: sent.searchParams.get("callback_url"), state: sent.searchParams.get("state") }}));
}})();
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["hasSelectableRows"])
        self.assertTrue(data["disabledDuringAuth"])
        self.assertEqual(data["back"], "https://app.example/openrouter-auth.html", "the hosted app is where OpenRouter comes back to, at an address with no query string")
        self.assertEqual(data["state"], "s1", "state travels as its own parameter")

    def test_consistent_eligibility_across_execution_recommendations_clearance_and_auto_resume(self) -> None:
        from types import SimpleNamespace
        from orchestrator.scripts import model_router
        from orchestrator.web import server as ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator" / "config").mkdir(parents=True)
            (root / ".orchestrator" / "jobs").mkdir(parents=True)
            (root / ".orchestrator" / "config" / "machines.json").write_text(json.dumps({
                "machines": [
                    {"name": "Local Mac", "execution_mode": "local", "enabled": True},
                    {"name": "Remote Mac", "execution_mode": "ssh", "enabled": True},
                ]
            }))
            blocker = {"kind": "usage_limit", "until": time.time() + 1800, "detected_at": time.time() - 60}
            # Job 1: assigned to Remote Mac -> ineligible locally across execution, recommendations, clearance, and auto-resume.
            remote_job = {
                "job_id": "j-remote",
                "status": "human-needed",
                "assigned_machine": "Remote Mac",
                "free_only": False,
                "blocker": blocker,
            }
            # Job 2: planning stage, local, free_only=True -> eligible only for verified-free planner-capable routes.
            local_plan_job = {
                "job_id": "j-plan",
                "status": "human-needed",
                "stage": "planning",
                "free_only": True,
                "blocker": blocker,
            }
            ui.write_json_file(root / ".orchestrator" / "jobs" / "j-remote.json", remote_job)
            ui.write_json_file(root / ".orchestrator" / "jobs" / "j-plan.json", local_plan_job)

            ready_or_free = "openrouter/google/gemma-4-31b-it:free"
            or_meta = model_registry.heuristic_classify(ready_or_free, "opencode")
            with mock.patch("orchestrator.project_setup.models_ready_here", return_value=[ready_or_free]), \
                 mock.patch("orchestrator.project_chat.load_checks", return_value={}), \
                 mock.patch("orchestrator.scripts.model_router.get_all_models", return_value=[or_meta]), \
                 mock.patch("orchestrator.scripts.model_router.model_usable", return_value=True):
                # Execution routing
                self.assertFalse(model_router.job_has_eligible_route(root, remote_job))
                self.assertTrue(model_router.job_has_eligible_route(root, local_plan_job))
                # Blocker clearance
                self.assertFalse(blockers.is_cleared(blocker, root, job=remote_job))
                self.assertTrue(blockers.is_cleared(blocker, root, job=local_plan_job))
                # Recovery recommendations (remote ineligible -> empty; local already has route -> empty)
                self.assertEqual(
                    opencode_providers.quota_recovery_state(remote_job, {"label": "AI usage limit reached"}, root, settings={})["unconnected_free_providers"],
                    [],
                )
                self.assertEqual(
                    opencode_providers.quota_recovery_state(local_plan_job, {"label": "AI usage limit reached"}, root, settings={}),
                    {},
                )
                # Automatic resumption resumes only j-plan, never j-remote
                started = []
                srv = SimpleNamespace(
                    sessions=SimpleNamespace(
                        running_job_ids=lambda: set(),
                        start=lambda key, title, argv, *a, **k: started.append(argv) or SimpleNamespace(),
                    ),
                    _publishing_jobs=set(),
                    child_env=lambda: {},
                    audit=mock.Mock(),
                )
                resumed = ui.UIServer.resume_cleared_jobs(srv, root)
                self.assertEqual(resumed, ["j-plan"])

    def test_unknown_allowed_model_not_treated_as_eligible_and_connect_uses_job_endpoint(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = {"label": "AI usage limit reached"}
            with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False), \
                 mock.patch("orchestrator.opencode_providers.detect_opencode_auth", return_value=set()), \
                 mock.patch("orchestrator.opencode_providers._opencode_bin", return_value="/usr/local/bin/opencode"):
                st = opencode_providers.quota_recovery_state(
                    {"job_id": "j-unknown", "allowed_models": ["openrouter/does-not-exist:free"], "blocker": {"kind": "usage_limit", "until": time.time() + 600}},
                    primary, root, settings={},
                )
            self.assertEqual(st["unconnected_free_providers"], [])

        js_path = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "opencode-connect.js"
        script = f"""
const fs = require("fs");
const vm = require("vm");
const code = ["html.js", "opencode-connect.js"].map((name) => fs.readFileSync({json.dumps(str(js_path.parent))} + "/" + name, "utf8")).join("\\n");
(async () => {{
  const calls = [];
  const el = {{ hidden: false, disabled: false, innerHTML: "", querySelectorAll: () => [], onclick: null }};
  const sandbox = {{ window: {{}}, document: {{}}, TextDecoder, URLSearchParams, console }};
  sandbox.window = sandbox;
  vm.runInNewContext(code, sandbox);
  await sandbox.OpenCodeConnect.open({{
    retryJob: "job-77",
    api: async (path) => {{
      calls.push(path);
      return {{ state: {{ unconnected_free_providers: [{{ id: "openrouter", name: "OpenRouter", verified_free: true }}] }} }};
    }},
    formDialog: () => new Promise(() => {{}}),
    toast: () => {{}}, route: async () => {{}}, esc: (s) => String(s || ""),
    $: () => el,
  }});
  process.stdout.write(JSON.stringify({{ calls }}));
}})();
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["calls"], ["jobs/job-77"])

    def test_cross_origin_hosted_oauth_uses_root_callback_and_exchanges_via_api(self) -> None:
        import urllib.parse
        from orchestrator.web import server as ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            replies = []
            handler = mock.Mock()
            handler.headers = {
                "Host": "mac-tunnel.trycloudflare.com",
                "Origin": "https://swift-orch-web-20260923.web.app",
            }
            handler.server = mock.Mock(server_address=("127.0.0.1", 8765), root=root)
            handler._json = lambda payload, *a: replies.append(payload)
            handler._audit = mock.Mock()
            handler._after_opencode_provider_connected = mock.Mock(return_value={"ready": True, "resumed": [], "job_resumed": False})

            ui.UIHandler._handle_opencode_connect(
                handler, root,
                {"provider": "openrouter", "mode": "oauth", "return_hash": "/config/ai"},
            )
            auth_url = replies[-1]["auth_url"]
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
            cb = qs["callback_url"][0]
            self.assertEqual(cb, "https://swift-orch-web-20260923.web.app/openrouter-auth.html")
            self.assertNotIn("?", cb, "nothing for OpenRouter to append a code onto")
            state_tok = qs["state"][0]
            self.assertEqual(replies[-1]["state"], state_tok)

            with mock.patch("orchestrator.opencode_providers.exchange_openrouter_code", return_value={
                "key": "sk-or-v1-test", "retry_job": "", "return_hash": "/config/ai", "project_root": str(root),
            }):
                ui.UIHandler._handle_opencode_connect(
                    handler, root,
                    {"provider": "openrouter", "mode": "oauth_exchange", "code": "code-123", "state": state_tok},
                )
            done = replies[-1]
            self.assertTrue(done["ok"])
            self.assertEqual(done["return_hash"], "/config/ai")
            self.assertEqual(done["param"], "oc_notice")
            self.assertEqual(ui.read_settings(root).get("openrouter_api_key"), "sk-or-v1-test")


if __name__ == "__main__":
    unittest.main()
