from __future__ import annotations

import base64
import http.client
import shutil
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
from datetime import datetime
from types import SimpleNamespace
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from orchestrator import packages as package_store
from orchestrator import prd as prd_mod
from orchestrator.web import server as ui  # noqa: E402

UI_HEADERS = {"Content-Type": "application/json", "X-Orchestrator-UI": "1"}
# Page scripts escape through html.js (loaded first on the page), so node loads it first too.
HTML_JS = str(PACKAGE_ROOT / "orchestrator" / "web" / "static" / "html.js")


def make_project(root: Path) -> None:
    runtime = root / ".orchestrator"
    (runtime / "jobs").mkdir(parents=True)
    (runtime / "project.json").write_text(json.dumps({"project_name": "Demo", "scheme": "Demo"}))
    (runtime / "jobs" / "20260922-bug-1.json").write_text(json.dumps({
        "title": "Lobby seat stays empty", "type": "bug", "status": "debugging", "branch": "ai/issue-1",
        "tasks": ["repro", "fix"], "completed_tasks": ["0"],
    }))
    out = runtime / "output" / "20260922-bug-1"
    out.mkdir(parents=True)
    (out / "brief.md").write_text("# Brief\n")


def isolate_state(test: unittest.TestCase) -> None:
    """Point ~/.orchestrator at a throwaway folder for this test."""
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # a reader thread may still be writing its log
    test.addCleanup(tmp.cleanup)
    env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": tmp.name})
    env.start()
    test.addCleanup(env.stop)


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "project"
        make_project(self.root)
        self.env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(base / "state")})
        self.env.start()
        self.server = ui.UIServer(("127.0.0.1", 0), self.root, token="test-token")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.sessions.stop_all()
        self.server.shutdown()
        self.server.server_close()
        self.env.stop()
        # A thread the server started can still be writing into the project as it closes (seen: "Directory not empty"
        # under .orchestrator): try again briefly, then leave the temporary folder rather than fail a test that passed.
        for attempt in range(5):
            try:
                self.tmp.cleanup()
                break
            except OSError:
                time.sleep(0.2 * (attempt + 1))

    def request(self, method, path, body=None, headers=None, auth=True, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if auth:
            hdrs["Authorization"] = "Bearer test-token"
        if host is not None:
            hdrs["Host"] = host
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            data = json.loads(raw) if raw else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = raw
        return res, data


class LocalModelCatalogTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        from orchestrator import ollama_models as om
        self.enterContext(patch.dict(os.environ, {"OLLAMA_HOST": "http://localhost:11434"}))
        self.enterContext(patch.object(om, "machine_specs", return_value=dict(
            ram_gb=16, available_bytes=10 * 1024**3, free_bytes=60 * 1024**3)))
        self.enterContext(patch.object(om, "manifest_size_bytes", return_value=7 * 1024**3))
        self.installed = self.enterContext(patch.object(om, "installed_models", return_value=[
            {"tag": "qwen3.5:9b"}, {"tag": "gemma4:12b"}, {"tag": "custom:latest"}]))

    def catalog_request(self, path):
        response, body = self.request("GET", path)
        assert isinstance(body, dict), body
        return response, body

    def test_role_context_and_inventory(self):
        for role, expected in (("coding", "gemma4:12b"), ("reasoning", "qwen3.5:9b")):
            res, data = self.catalog_request("/api/ollama/models?role=" + role + "&context=8192")
            self.assertEqual(res.status, 200, data)
            self.assertEqual(data["picks"][0]["tag"], expected)
            self.assertIn("custom:latest", [m["tag"] for m in data["installed"]])
            self.assertNotIn("custom:latest", [m["tag"] for m in data["picks"]])
        for query in ("role=builder", "context=16384"):
            res, data = self.catalog_request("/api/ollama/models?" + query)
            self.assertEqual(res.status, 200)
            self.assertEqual(data["picks"], [])
            self.assertTrue(data["reason"])

    def test_invalid_filters_rejected_before_discovery(self):
        for query in ("role=unknown", "context=-1"):
            res, _ = self.catalog_request("/api/ollama/models?" + query)
            self.assertEqual(res.status, 400)
        self.installed.assert_not_called()

    def test_unreachable_and_remote(self):
        self.installed.return_value = None
        res, data = self.catalog_request("/api/ollama/models")
        self.assertEqual(res.status, 200)
        self.assertFalse(data["picks"])
        self.assertIn("reach Ollama", data["reason"])
        self.installed.return_value = [{"tag": "gemma4:12b"}]
        with patch.dict(os.environ, {"OLLAMA_HOST": "http://another-mac:11434"}):
            res, data = self.catalog_request("/api/ollama/models")
        self.assertEqual(data["location"], "remote")
        self.assertFalse(data["picks"])

    def test_ready_and_downloads_are_disjoint(self):
        res, data = self.catalog_request("/api/ollama/recommendations")
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ready"] and data["recommendations"])
        self.assertTrue(all(m["installed"] for m in data["ready"]))
        self.assertFalse(any(m["installed"] for m in data["recommendations"]))


class SuiteLastRunTests(unittest.TestCase):
    """Each suite says when it last ran and how that went: its own Run, or Run all tests, whichever was later."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_suites_own_run_and_run_all_are_both_counted_whichever_is_latest(self):
        suites = [{"name": "LobbyTests", "tests": 3}, {"name": "ScoreTests", "tests": 2}, {"name": "NeverRun", "tests": 1}]
        ui.record_test_run(self.root, "LobbyTests", at=100)
        ui.record_test_run(self.root, "LobbyTests", at=100, ok=False)
        ui.record_test_run(self.root, None, at=200, ok=True)  # Run all tests, later
        ui.record_test_run(self.root, "ScoreTests", at=300)   # its own run, later still and still going
        out = {s["name"]: s.get("last_run") for s in ui.with_last_runs(self.root, suites)}
        self.assertEqual(out["LobbyTests"], {"at": 200, "ok": True, "all": True})
        self.assertEqual(out["ScoreTests"], {"at": 300, "ok": None, "all": False})
        self.assertEqual(out["NeverRun"], {"at": 200, "ok": True, "all": True})  # Run all tests ran it too
        with tempfile.TemporaryDirectory() as fresh:
            self.assertIsNone(ui.with_last_runs(Path(fresh), suites)[0]["last_run"])  # nothing has run yet

    def test_the_page_says_when_and_how_each_suite_last_ran(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        fn = js[js.index("function suiteRowHtml"):][:1500]  # the row every suite view shares
        self.assertIn("suiteLastRun(s.last_run)", fn)
        self.assertIn("suiteRowHtml", js[js.index("function suiteGroupsHtml"):][:1500])
        helper = js[js.index("function suiteLastRun"):][:900]
        for part in ("Not run yet", "passed", "failed", "running", "(all tests)", "ago("):
            self.assertIn(part, helper, part)
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn('if key in ("test_suite", "test_plan", "test"):', server)  # recorded when one starts, and again when it ends
        self.assertIn("self._record_test_run(session, root, name, kind=kind)", server)


class FreeAiSetupTests(ServerTestCase):
    """Add free AI: one button runs ai_setup.ensure_free_ai in the background, reporting each step."""

    def test_it_runs_in_the_background_and_reports_each_step(self):
        from orchestrator import ai_setup
        def fake(root, progress=None, **kw):
            for step, _ in ai_setup.STEPS:
                progress.update(step, f"doing {step}")
            return {"ok": True, "model": "opencode/x-free", "models": ["opencode/x-free"], "installed_now": True}
        with patch.object(ai_setup, "ensure_free_ai", fake):
            res, started = self.request("POST", "/api/ai-providers/free", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 202, started)
            for _ in range(50):
                _, task = self.request("GET", f"/api/product/task/{started['task']}")
                if task["status"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(task["status"], "done", task)
        self.assertTrue(task["result"]["ok"])

    def test_the_page_shows_a_live_checklist_and_a_way_to_connect_another(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        flow = js[js.index("const FREE_AI_STEPS"):][:4500]
        for part in ('api("ai-providers/free"', "onProgress", "Checking this computer", "Installing OpenCode",
                     "Testing the free models", "Turning it on for jobs", "result.fallback", "#/config/ai"):
            self.assertIn(part, flow, part)
        self.assertIn('item.action.type === "free_ai"', js)
        self.assertIn('id="ai-free-setup"', js)  # also on the AI tools page


class SentrySignInTests(ServerTestCase):
    """Connect Sentry by approving a code in the browser: the device code stays here, and the org comes from the token."""

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {}, headers=UI_HEADERS)

    def test_it_is_offered_once_a_client_id_is_set(self):
        from orchestrator import integrations
        sentry = lambda settings: next(p for p in integrations.public_catalog({}, settings=settings) if p["id"] == "sentry")  # noqa: E731
        self.assertNotIn("authorize_key", sentry({}))
        self.assertEqual(sentry({"sentry_client_id": "cid"})["authorize_key"], "cid")

    def test_approving_the_code_connects_sentry_with_the_tokens_organization(self):
        from orchestrator import sentry_device
        polls = [{"status": "pending"}, {"status": "done", "token": "tok", "refresh_token": "r", "expires": "2026-12-09"}]
        connected = []
        with patch.object(sentry_device, "client_id", lambda settings=None, env=None: "cid"), \
             patch.object(sentry_device, "start", lambda cid: {"device_code": "secret-dev", "user_code": "ABCD-EFGH",
                                                               "url": "https://sentry.io/oauth/device/?user_code=ABCD-EFGH", "expires_in": 600, "interval": 5}), \
             patch.object(sentry_device, "poll", lambda cid, code: polls.pop(0)), \
             patch.object(sentry_device, "organization", lambda token: {"slug": "acme", "name": "Acme"}), \
             patch.object(ui, "connect_integration", lambda root, pid, values: connected.append((pid, values)) or {"ok": True, "who": "Acme"}):
            res, started = self.post("/api/integrations/sentry/device")
            self.assertEqual(res.status, 200, started)
            self.assertEqual((started["user_code"], started["url"], started["interval"]), ("ABCD-EFGH", "https://sentry.io/oauth/device/?user_code=ABCD-EFGH", 5))
            self.assertNotIn("device_code", started)  # the secret half never reaches the browser
            _, waiting = self.post(f"/api/integrations/sentry/device/{started['id']}")
            self.assertEqual(waiting["status"], "pending")
            _, done = self.post(f"/api/integrations/sentry/device/{started['id']}")
        self.assertEqual((done["status"], done["who"]), ("done", "Acme"))
        self.assertEqual(connected, [("sentry", {"host": "sentry.io", "org": "acme", "token": "tok", "expires": "2026-12-09", "auth_type": "oauth"})])
        res, gone = self.post(f"/api/integrations/sentry/device/{started['id']}")
        self.assertEqual(res.status, 404)  # used up

    def test_the_connect_dialog_offers_sign_in_first_and_keeps_the_token_form_for_self_hosted(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('const sentryOptionA = p.id === "sentry" && p.authorize_key ?', js)
        self.assertIn('Advanced: use a token instead (self-hosted Sentry)', js)
        flow = js[js.index("async function signInWithSentry"):][:3000]
        for part in ('api("integrations/sentry/device"', "window.open(s.url", "s.user_code", "r.slow_down) interval += 5000",
                     'r.status === "done"', '$("#dialog")?.close("cancel")', "Start again"):
            self.assertIn(part, flow, part)

    def test_without_a_client_id_it_says_to_use_a_token(self):
        res, data = self.post("/api/integrations/sentry/device")
        self.assertEqual(res.status, 400)
        self.assertIn("Use a token instead", data["error"])


class EmailConnectionEndpointTests(ServerTestCase):
    def test_resend_authorize_test_and_disconnect_over_the_existing_api(self):
        from urllib.parse import parse_qs, urlsplit

        from orchestrator import email_alerts

        origin = ui.HOSTED_ORIGINS[0]
        headers = {**UI_HEADERS, "Origin": origin}

        def post(action, body):
            path = "/api/config/email" + (f"/{action}" if action else "")
            return self.request("POST", path, body, headers=headers)

        replies = [
            {"client_id": "resend-client", "client_secret": "private-client-secret"},
            {"access_token": "private-access", "refresh_token": "private-refresh", "expires_in": 900, "scope": "emails:send"},
            {"id": "sent"},
            {},
        ]
        with patch.object(email_alerts, "_request", side_effect=replies) as provider:
            denied, _ = self.request("POST", "/api/config/email/authorize",
                                     {"provider": "resend", "sender": "alerts@example.com"}, headers=headers, auth=False)
            self.assertEqual(denied.status, 401)
            self.assertEqual(post("", {"op": "add", "email": "recipient@example.org"})[0].status, 200)
            res, started = post("authorize", {"provider": "resend", "sender": "alerts@example.com"})
            self.assertEqual(res.status, 200, started)
            params = parse_qs(urlsplit(started["url"]).query)
            self.assertEqual(params["redirect_uri"], [origin + "/email-auth.html"])
            self.assertNotIn("private-client-secret", str(started))
            res, completed = post("complete", {"state": params["state"][0], "code": "code"})
            self.assertEqual(res.status, 200, completed)
            _, config = self.request("GET", "/api/config")
            self.assertEqual(config["email"]["status"], "connected")
            self.assertEqual(config["email"]["sender"], "alerts@example.com")
            self.assertNotIn("private-", json.dumps(config["email"]))

            res, started = post("test", {})
            self.assertEqual(res.status, 202, started)
            for _ in range(60):
                _, task = self.request("GET", f"/api/product/task/{started['task']}")
                if task["status"] != "running":
                    break
                time.sleep(0.025)
            self.assertEqual(task["status"], "done", task)
            delivery = provider.call_args_list[2]
            self.assertEqual(delivery.kwargs["body"]["to"], ["recipient@example.org"])
            self.assertNotIn(str(self.root), delivery.kwargs["body"]["text"])
            self.assertEqual(post("", {"op": "disconnect"})[1], {"ok": True, "revoked": True})
            self.assertTrue(provider.call_args.args[0].endswith("/oauth/revoke"))
            _, config = self.request("GET", "/api/config")
            self.assertEqual(config["email"]["status"], "disconnected")
            self.assertEqual(config["email"]["recipients"], ["recipient@example.org"])


class AuthTests(ServerTestCase):
    def test_api_requires_token(self):
        res, _ = self.request("GET", "/api/state", auth=False)
        self.assertEqual(res.status, 401)
        res, data = self.request("GET", "/api/state")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["project"]["name"], "Demo")

    def test_changes_without_the_page_header_are_refused_even_with_no_body(self):
        # These routes never read a body, so a check made only when reading one used to miss them.
        for method, path in (("POST", "/api/product/draft"), ("POST", "/api/product/dismiss"), ("POST", "/api/epics/breakdown"),
                             ("POST", "/api/auth/logout"), ("DELETE", "/api/jobs/20260922-bug-1")):
            with self.subTest(path=path):
                res, data = self.request(method, path)
                self.assertEqual(res.status, 403)
                self.assertEqual(data["error"], "Missing UI headers")
        self.assertTrue((ui.jobs_dir(self.root) / "20260922-bug-1.json").exists())  # nothing was deleted
        res, _ = self.request("GET", "/api/state")
        self.assertEqual(res.status, 200)  # reading needs no header

    def test_query_token_authenticates(self):
        res, data = self.request("GET", "/api/state?token=test-token", auth=False)
        self.assertEqual(res.status, 200)
        self.assertEqual(data["project"]["name"], "Demo")

    def test_options_cors_preflight(self):
        res, _ = self.request("OPTIONS", "/api/state", auth=False, headers={"Origin": ui.HOSTED_APP_URL})
        self.assertEqual(res.status, 204)
        self.assertEqual(res.getheader("Access-Control-Allow-Origin"), ui.HOSTED_APP_URL)
        self.assertIn("Authorization", res.getheader("Access-Control-Allow-Headers", ""))

    def test_cors_refuses_other_sites(self):
        res, _ = self.request("OPTIONS", "/api/state", auth=False, headers={"Origin": "https://example.com"})
        self.assertEqual(res.status, 403)
        self.assertIsNone(res.getheader("Access-Control-Allow-Origin"))
        res, _ = self.request("GET", "/api/state", headers={"Origin": "https://example.com"})
        self.assertIsNone(res.getheader("Access-Control-Allow-Origin"))

    def test_cors_allows_the_servers_own_name_and_this_computer(self):
        for origin, host in ((f"http://127.0.0.1:{self.port}", None), ("http://localhost:5000", None),
                             ("https://mac.example.ts.net", "mac.example.ts.net")):
            res, _ = self.request("GET", "/api/state", headers={"Origin": origin}, host=host)
            self.assertEqual(res.getheader("Access-Control-Allow-Origin"), origin, origin)

    def test_extra_origins_come_from_the_environment(self):
        with patch.dict(os.environ, {"ORCHESTRATOR_ALLOWED_ORIGINS": "https://app.example.com/, https://b.example.com"}):
            server = ui.UIServer(("127.0.0.1", 0), self.root, token="t2")
        self.addCleanup(server.server_close)
        self.assertIn("https://app.example.com", server.allowed_origins)
        self.assertIn("https://b.example.com", server.allowed_origins)


class SignInTests(ServerTestCase):
    def sign_in(self, email="tester@example.com", source="git"):
        with patch("orchestrator.web.server.verify_firebase_id_token", return_value={"email": email}), \
             patch("orchestrator.web.server.allowed_auth_sources", return_value={email: source}):
            res, data = self.request("POST", "/api/auth", body={"id_token": "id"}, headers=UI_HEADERS, auth=False)
        self.assertEqual(res.status, 200, data)
        return data["token"]

    def as_user(self, token, method, path, body=None, allowed=("tester@example.com",), sources=None):
        headers = {"Authorization": f"Bearer {token}", **(UI_HEADERS if body is not None else {})}
        auth_sources = sources or {e: "git" for e in allowed}
        with patch("orchestrator.web.server.allowed_auth_sources", return_value=auth_sources):
            self.server.forget_allowed_emails()
            return self.request(method, path, body=body, headers=headers, auth=False)

    def test_sign_in_gets_its_own_token_never_the_servers(self):
        token = self.sign_in()
        self.assertNotEqual(token, "test-token")
        res, data = self.as_user(token, "GET", "/api/state")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["token"], token)  # state echoes the caller's credential, not the access token
        self.assertEqual(data["you"], {"kind": "sign_in", "email": "tester@example.com", "role": "owner"})
        self.assertNotIn("test-token", json.dumps(data))

    def test_owner_state_reports_the_owner(self):
        _, data = self.request("GET", "/api/state")
        self.assertEqual(data["you"]["kind"], "owner")

    def test_member_state_reports_member_and_keeps_safe_project_settings(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        res, state = self.as_user(token, "GET", "/api/state", sources=member)
        self.assertEqual(res.status, 200)
        self.assertEqual(state["you"]["role"], "member")

        res, _ = self.as_user(token, "POST", "/api/config/setup-seen", body={}, sources=member)
        self.assertEqual(res.status, 200)
        self.assertTrue(ui.read_settings(self.root)["setup_seen"])

    def test_member_cannot_change_secrets_or_start_owner_only_tools(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        res, data = self.as_user(token, "POST", "/api/config/keys", body={"id": "openai", "value": "secret"}, sources=member)
        self.assertEqual(res.status, 403)
        self.assertIn("Only the owner", data["error"])

        res, data = self.as_user(token, "POST", "/api/runs", body={"action": "console"}, sources=member)
        self.assertEqual(res.status, 403)
        self.assertIn("Only the owner", data["error"])
        denied = [entry for entry in self.server.audit.recent() if entry["event"] == "denied"]
        self.assertEqual([entry["what"] for entry in denied], ["use interactive console", "change keys settings"])

    def test_member_cannot_start_provider_sign_in_even_with_a_valid_provider(self):
        token = self.sign_in(source="settings")
        for provider in ("claude", "codex", "pool", "agy"):
            with self.subTest(provider=provider):
                res, data = self.as_user(token, "POST", "/api/runs",
                    body={"action": "ai_connect", "params": {"provider": provider}},
                    sources={"tester@example.com": "settings"})
                self.assertEqual(res.status, 403)
                self.assertIn("Only the owner", data["error"])
        res, data = self.request("GET", "/api/runs")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["runs"], [])

    def test_member_cannot_install_an_ai_provider_or_probe_worker_setup(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        for path, body in (("/api/ai-providers/install", {"provider": "opencode"}),
                           ("/api/ai-providers/uninstall", {"provider": "opencode", "confirmed": True}),
                           ("/api/ai-providers/check-machines", {}),
                           ("/api/ai-providers/yolo", {"cli": "opencode", "on": False})):
            with self.subTest(path=path):
                res, data = self.as_user(token, "POST", path, body=body, sources=member)
                self.assertEqual(res.status, 403)
                self.assertIn("Only the owner", data["error"])

    def test_member_cannot_change_connected_app_credentials_or_create_projects(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        for path, body in (
            ("/api/integrations/jira/connect", {"values": {}}),
            ("/api/integrations/jira/options", {"options": {}}),
            ("/api/integrations/jira/disconnect", {}),
            ("/api/new-project/draft", {"name": "Private idea"}),
            ("/api/delivery/release", {"tag": "v0.1.0", "commit": "a" * 40}),
        ):
            with self.subTest(path=path):
                res, data = self.as_user(token, "POST", path, body=body, sources=member)
                self.assertEqual(res.status, 403)
                self.assertIn("Only the owner", data["error"])

    def test_member_cannot_scan_or_add_project_folders(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        for path, body in (("/api/projects/scan", {}), ("/api/projects/add", {"root": str(self.root)})):
            with self.subTest(path=path):
                res, data = self.as_user(token, "POST", path, body=body, sources=member)
                self.assertEqual(res.status, 403)
                self.assertIn("Only the owner", data["error"])

    def test_member_sees_only_their_access_record_and_not_the_audit_log(self):
        ui.config_update(self.root, "allowed-email", {"op": "add", "email": "other@example.com"})
        self.server.audit.record("settings_changed", "access token", part="keys")
        token = self.sign_in(source="settings")
        res, config = self.as_user(token, "GET", "/api/config", sources={"tester@example.com": "settings", "other@example.com": "settings"})
        self.assertEqual(res.status, 200)
        self.assertEqual(config["viewer"], {"role": "member", "email": "tester@example.com"})
        self.assertEqual(config["allowed_emails"], [{"email": "tester@example.com", "source": "settings"}])
        self.assertNotIn("audit", config)

    def test_member_config_omits_owner_only_machine_and_credential_metadata(self):
        token = self.sign_in(source="settings")
        res, config = self.as_user(
            token, "GET", "/api/config", sources={"tester@example.com": "settings"},
        )
        self.assertEqual(res.status, 200)
        for field in ("keys", "ollama_host", "email", "analytics", "webhook", "instructions", "machines", "firebase", "role_prompts", "menus"):
            self.assertNotIn(field, config)
        for field in ("base_branch", "branches", "archived", "docs", "models", "xcode_cloud"):
            self.assertIn(field, config)

    def test_member_cannot_read_runtime_configuration_files_but_can_read_job_output(self):
        ui.write_settings(self.root, {"openai_api_key": "do-not-leak"})
        output = self.root / ".orchestrator" / "output" / "report.txt"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("safe report")
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}

        res, data = self.as_user(token, "GET", "/api/file?path=config/settings.json", sources=member)
        self.assertEqual(res.status, 403)
        self.assertNotIn("do-not-leak", json.dumps(data))
        res, data = self.as_user(token, "GET", "/api/file?path=output/report.txt", sources=member)
        self.assertEqual(res.status, 200)
        self.assertEqual(data["text"], "safe report")

    def test_waiting_and_status_lines_never_trigger_false_input_prompt(self):
        session = ui.PtySession.__new__(ui.PtySession)
        session._cond = threading.Condition()
        for line in (
            b"        [waiting] opencode/nemotron-3.5-super-vl-free: 1m so far, last output 28s ago (gives up after 5m with no output, or 15m in all)\n",
            b"        [progress] {\"event\":\"start\",\"stage\":\"review\"}\n",
            b"        [stderr] some log line ending with colon:\n",
            b"  app-playwright (required): passed in 2.3s (10 tests, 0 failed, 0 skipped)\n",
            b"\xf0\x9f\x92\xa1 [Stall Notice] No output received for 2m (waiting on remote model/process).\n",
        ):
            session._buffer = bytearray(line)
            self.assertFalse(session._looks_like_prompt(), f"False prompt for: {line!r}")
        for prompt in (
            b"Your Answer (or Enter to pause): ",
            b"Continue? [y/N] ",
            b"Proceed (y/n)? ",
            b"Enter password",
            b"menu> ",
        ):
            session._buffer = bytearray(prompt)
            self.assertTrue(session._looks_like_prompt(), f"Missed real prompt: {prompt!r}")
            self.assertEqual(session._tail_prompt_line(), prompt.decode().strip())

        # Verify summary() exposes stripped prompt text when waiting and "" for heartbeat/status lines.
        live = self.server.sessions.start(
            "execute", "Build", [sys.executable, "-c", "import time; time.sleep(30)"],
            self.root, dict(os.environ), None,
        )
        self.addCleanup(live.stop)
        with live._cond:
            live._buffer = bytearray(b"        [waiting] model: 1m so far (gives up after 5m with no output, or 15m in all)\n")
            live.last_output = time.time() - ui.IDLE_PROMPT_SECONDS - 1
        snap_wait = live.summary()
        self.assertFalse(snap_wait["waiting"])
        self.assertEqual(snap_wait["prompt"], "")
        with live._cond:
            live._buffer = bytearray(b"\x1b[1;96mContinue with migration? [y/N] \x1b[0m")
            live.last_output = time.time() - ui.IDLE_PROMPT_SECONDS - 1
        snap_prompt = live.summary()
        self.assertTrue(snap_prompt["waiting"])
        self.assertEqual(snap_prompt["prompt"], "Continue with migration? [y/N]")
        with live._cond:
            live._buffer = bytearray((b"x" * 350) + b"?")
            live.last_output = time.time() - ui.IDLE_PROMPT_SECONDS - 1
        snap_long = live.summary()
        self.assertTrue(snap_long["waiting"])
        self.assertLessEqual(len(snap_long["prompt"]), 300)

    def test_member_cannot_see_or_control_an_owner_only_run(self):
        session = self.server.sessions.start(
            "console", "Interactive console", [sys.executable, "-c", "import time; time.sleep(30)"],
            self.root, dict(os.environ), None,
        )
        with session._cond:
            session._buffer.extend(b"PRIVATE owner prompt?")
            session.last_output = time.time() - ui.IDLE_PROMPT_SECONDS - 1
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}

        _, state = self.as_user(token, "GET", "/api/state", sources=member)
        self.assertNotIn(session.id, [run["id"] for run in state["runs"]])
        self.assertNotIn("PRIVATE owner prompt", json.dumps(state["inbox"]))
        _, inbox = self.as_user(token, "GET", "/api/inbox", sources=member)
        self.assertNotIn("PRIVATE owner prompt", json.dumps(inbox))
        _, runs = self.as_user(token, "GET", "/api/runs", sources=member)
        self.assertNotIn(session.id, [run["id"] for run in runs["runs"]])
        for method, endpoint, body in (
            ("GET", "output?offset=0", None),
            ("POST", "input", {"data": "echo arbitrary-command\r"}),
            ("POST", "stop", {}),
        ):
            with self.subTest(endpoint=endpoint):
                res, data = self.as_user(token, method, f"/api/runs/{session.id}/{endpoint}", body=body, sources=member)
                self.assertEqual(res.status, 403)
                self.assertIn("Only the owner", data["error"])

    def test_owner_config_includes_recent_audit_events(self):
        self.server.audit.record("settings_changed", "access token", part="keys")
        res, config = self.request("GET", "/api/config")
        self.assertEqual(res.status, 200)
        self.assertEqual(config["viewer"]["role"], "owner")
        self.assertEqual(config["audit"][0]["event"], "settings_changed")

    def test_state_reports_the_runner_version(self):
        _, data = self.request("GET", "/api/state")
        self.assertEqual(data["runner"]["api_version"], ui.account.API_VERSION)
        self.assertTrue(data["runner"]["version"])

    def test_state_identifies_owner_only_actions_for_the_ui(self):
        _, data = self.request("GET", "/api/state")
        self.assertTrue(data["actions"]["console"]["owner_only"])
        self.assertTrue(data["actions"]["wizard"]["owner_only"])
        self.assertTrue(data["actions"]["logs_setup"]["owner_only"])
        self.assertFalse(data["actions"]["test"]["owner_only"])

    def test_sign_ins_survive_a_restart_and_only_hashes_are_stored(self):
        token = self.sign_in()
        stored = (Path(os.environ["ORCHESTRATOR_USER_STATE_DIR"]) / "ui_sign_ins.json").read_text()
        self.assertNotIn(token, stored)
        again = ui.SignInStore(self.server.sign_ins.path)
        self.assertEqual(again.lookup(token)["email"], "tester@example.com")

    def test_logout_ends_the_sign_in(self):
        token = self.sign_in()
        res, _ = self.as_user(token, "POST", "/api/auth/logout", body={})
        self.assertEqual(res.status, 200)
        res, _ = self.as_user(token, "GET", "/api/state")
        self.assertEqual(res.status, 401)

    def test_owner_logout_leaves_the_access_token_working(self):
        self.request("POST", "/api/auth/logout", body={}, headers=UI_HEADERS)
        res, _ = self.request("GET", "/api/state")
        self.assertEqual(res.status, 200)

    def test_sign_ins_are_listed_and_can_be_revoked(self):
        mine, other = self.sign_in(), self.sign_in()
        _, config = self.as_user(mine, "GET", "/api/config")
        self.assertEqual(len(config["sign_ins"]), 2)
        self.assertEqual(sum(s["current"] for s in config["sign_ins"]), 1)
        other_id = next(s["id"] for s in config["sign_ins"] if not s["current"])
        res, data = self.as_user(mine, "POST", "/api/sign-ins/revoke", body={"id": other_id})
        self.assertEqual(res.status, 200)
        self.assertEqual(len(data["sign_ins"]), 1)
        self.assertEqual(self.as_user(other, "GET", "/api/state")[0].status, 401)
        self.assertEqual(self.as_user(mine, "GET", "/api/state")[0].status, 200)
        res, _ = self.as_user(mine, "POST", "/api/sign-ins/revoke", body={"id": other_id})
        self.assertEqual(res.status, 404)

    def test_a_sign_in_stops_working_once_its_email_is_no_longer_allowed(self):
        token = self.sign_in()
        res, _ = self.as_user(token, "GET", "/api/state", allowed=("someone-else@example.com",))
        self.assertEqual(res.status, 401)

    def test_removing_an_allowed_email_ends_its_sign_ins(self):
        ui.config_update(self.root, "allowed-email", {"op": "add", "email": "tester@example.com"})
        token = self.sign_in()
        res, _ = self.request("POST", "/api/config/allowed-email", body={"op": "remove", "email": "tester@example.com"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertIsNone(self.server.sign_ins.lookup(token))

    def test_expired_sign_ins_are_refused(self):
        store = ui.SignInStore(Path(self.tmp.name) / "s.json", ttl=-1)
        self.assertIsNone(store.lookup(store.create("tester@example.com")))

    def test_url_token_is_exchanged_for_http_only_cookie(self):
        res, _ = self.request("GET", "/?token=test-token", auth=False)
        self.assertEqual(res.status, 303)
        cookie = res.getheader("Set-Cookie")
        self.assertIn("orchestrator_ui=test-token", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        res, _ = self.request("GET", "/api/jobs", auth=False, headers={"Cookie": "orchestrator_ui=test-token"})
        self.assertEqual(res.status, 200)

    def test_wrong_url_token_rejected(self):
        res, _ = self.request("GET", "/?token=nope", auth=False)
        self.assertEqual(res.status, 401)

    def test_foreign_host_header_rejected(self):
        res, _ = self.request("GET", "/api/state", host="evil.example:80")
        self.assertEqual(res.status, 403)

    def test_post_requires_ui_header(self):
        res, _ = self.request("POST", "/api/runs", body={"action": "check"},
                              headers={"Content-Type": "application/json"})
        self.assertEqual(res.status, 403)

    def test_static_index_served_with_csp(self):
        res, body = self.request("GET", "/", auth=False)
        self.assertEqual(res.status, 200)
        self.assertIn(b"Orchestrator", body)
        self.assertIn("frame-ancestors 'none'", res.getheader("Content-Security-Policy"))
        self.assertIn("img-src 'self' data: blob:", res.getheader("Content-Security-Policy"))  # fetched design images are shown from blob: URLs

    def test_html_helper_is_served_and_loaded_before_the_scripts_that_use_it(self):
        res, body = self.request("GET", "/html.js", auth=False)
        self.assertEqual(res.status, 200)
        html = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html").read_text()
        for script in ("project-picker.js", "configuration.js", "feature-plan.js", "account.js", "app.js"):
            self.assertLess(html.index('src="html.js"'), html.index(f'src="{script}"'), script)

    def test_static_traversal_blocked(self):
        res, _ = self.request("GET", "/../server.py", auth=False)
        self.assertEqual(res.status, 404)

    def test_static_docs_recommended_mcp_plugins_served(self):
        res, body = self.request("GET", "/docs/recommended-mcp-plugins.md", auth=False)
        self.assertEqual(res.status, 200)
        self.assertIn(b"Recommended MCP Servers", body)


class ProjectPickerUiTests(unittest.TestCase):
    def test_discovered_project_add_request_tracks_without_switching(self):
        picker = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "project-picker.js"
        script = """
let request = null;
try {
  require(process.argv[1]);
  request = globalThis.ProjectPicker.addRequest({root: '/code/demo', name: 'Demo'});
} catch (error) {}
process.stdout.write(JSON.stringify(request));
"""
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", script, str(picker)],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(json.loads(result.stdout), {
            "path": "projects/add",
            "options": {
                "method": "POST",
                "body": {"root": "/code/demo", "name": "Demo", "active": False},
            },
        })

    def test_project_picker_excludes_tracked_projects_from_discovery_rows(self):
        picker = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "project-picker.js"
        script = """
require(process.argv[1]);
const rows = globalThis.ProjectPicker.availableProjects(
  [
    {root: '/code/alpha', name: 'Alpha'},
    {root: '/code/beta', name: 'Beta', configured: true, type: 'orchestrator'}
  ],
  [{root: '/code/alpha'}]
);
process.stdout.write(JSON.stringify(rows));
"""
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", script, str(picker)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            {"root": "/code/beta", "name": "Beta", "configured": True, "type": "orchestrator"},
        ])

    def test_project_picker_renders_compact_list_rows_with_add_actions(self):
        picker = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "project-picker.js"
        script = """
require(process.argv[1]);
const html = globalThis.ProjectPicker.renderRows([
  {root: '/code/demo', name: 'Demo <App>', configured: false, type: 'swift'}
]);
process.stdout.write(JSON.stringify({
  listRow: html.includes('class="project-discovery-row"'),
  addAction: html.includes('data-add-project-path="/code/demo"') && html.includes('>Add</button>'),
  escapedName: html.includes('Demo &lt;App&gt;'),
  cardLayout: html.includes('project-card')
}));
"""
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", script, str(picker)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "listRow": True,
            "addAction": True,
            "escapedName": True,
            "cardLayout": False,
        })

    def test_project_picker_serializes_add_requests(self):
        picker = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "project-picker.js"
        script = """
require(process.argv[1]);
let active = 0;
let maxActive = 0;
const completed = [];
const enqueue = globalThis.ProjectPicker.createAddQueue(async (name) => {
  active += 1;
  maxActive = Math.max(maxActive, active);
  await new Promise((resolve) => setTimeout(resolve, name === 'first' ? 20 : 1));
  completed.push(name);
  active -= 1;
});
Promise.all([enqueue('first'), enqueue('second')]).then(() => {
  process.stdout.write(JSON.stringify({maxActive, completed}));
});
"""
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", script, str(picker)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "maxActive": 1,
            "completed": ["first", "second"],
        })

    def test_project_select_change_keeps_product_and_ask_ai_routes(self):
        app_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        start = app_js.index('matches("#project-select, .home-project-select, .mobile-project-select")')
        end = app_js.index("showSigningIn", start)
        handler_code = app_js[start:end]
        # Home is the default. Product and Ask AI stay on the same view for the selected project.
        self.assertIn('current.page === "ask-ai" ? "#/ask-ai" : location.hash.startsWith("#/product") ? "#/product" : "#/"', handler_code)


class FakeTunnelProcess:
    def __init__(self):
        self.exit_code = None
        self.terminated = False

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.terminated = True
        self.exit_code = -15

    def wait(self, timeout=None):
        return self.exit_code

    def kill(self):
        self.exit_code = -9


class EpicsJiraTests(ServerTestCase):
    sign_in = SignInTests.sign_in  # the same helpers, without re-running that class's tests
    as_user = SignInTests.as_user
    CREDS = {"site": "team.atlassian.net", "email": "me@x.co", "token": "tok", "project": "APP"}

    def setUp(self):
        super().setUp()
        ui.write_settings(self.root, {"integrations": {"jira": dict(self.CREDS)}})
        self.approved = self.approve_one("Play a round")

    def approve_one(self, name):
        epic_store = ui.epic_store
        epic_store.add_suggestions(ui.runtime_dir(self.root), {"technique": "list", "features": [
            {"name": name, "summary": "One game", "requirements": ["A round has 6 turns"], "stories": [], "slice": "", "paths": [], "depends_on": [], "serves": "", "layer": 0}]})
        epic = next(e for e in epic_store.load(ui.runtime_dir(self.root))["epics"] if e["name"] == name)
        epic_store.approve(ui.runtime_dir(self.root), [epic["id"]])
        return epic_store.get(ui.runtime_dir(self.root), epic["id"])

    def http(self, routes):
        calls = []

        def http_json(url, headers=None, secrets=None, method="GET", body=None):
            calls.append((method, url, body))
            for key, value in routes.items():
                if key in url:
                    if isinstance(value, Exception):
                        raise value
                    return value
            raise AssertionError(f"unexpected request: {method} {url}")
        http_json.calls = calls
        return http_json

    def test_overview_says_what_jira_can_do(self):
        _, data = self.request("GET", "/api/epics")
        self.assertEqual(data["jira"], {"connected": True, "site": "team.atlassian.net", "project": "APP"})
        self.assertNotIn("tok", json.dumps(data))  # the token never leaves the computer
        self.assertEqual(data["epics"][0]["job_info"]["label"], "Epic · no plan yet")

    def test_send_to_jira_creates_each_approved_epic_once_and_links_it_to_its_job(self):
        http = self.http({"/rest/api/3/issue": {"key": "APP-5"}})
        with patch.object(ui.integrations, "http_json", http):
            res, data = self.request("POST", "/api/epics/jira/send", {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, data)
        self.assertEqual(data["sent"], ["APP-5"])
        epic = data["epics"][0]
        self.assertEqual(epic["jira"], {"key": "APP-5", "url": "https://team.atlassian.net/browse/APP-5"})
        texts = [p["content"][0]["text"] for p in http.calls[0][2]["fields"]["description"]["content"] if p["content"]]
        self.assertIn("A round has 6 turns", " ".join(texts))  # the epic's requirements go to Jira with it
        _, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(next(j for j in jobs["jobs"] if j["id"] == epic["job"])["jira"]["key"], "APP-5")  # the Jira icon on the job
        res, data = self.request("POST", "/api/epics/jira/send", {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # nothing left to send; no duplicates
        self.assertEqual(len(http.calls), 1)

    def test_send_reports_which_epics_jira_refused_and_keeps_the_ones_it_took(self):
        self.approve_one("Scores")
        answers = iter([{"key": "APP-5"}, ui.integrations.IntegrationError("The service rejected the request.")])

        def http_json(url, headers=None, secrets=None, method="GET", body=None):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(ui.integrations, "http_json", http_json):
            _, data = self.request("POST", "/api/epics/jira/send", {}, headers=UI_HEADERS)
        self.assertEqual(data["sent"], ["APP-5"])
        self.assertEqual(len(data["errors"]), 1)
        self.assertIn("Scores", data["errors"][0])
        self.assertEqual(sorted(bool(e["jira"]) for e in data["epics"]), [False, True])

    def test_sending_needs_a_project_key_and_a_connection(self):
        ui.write_settings(self.root, {"integrations": {"jira": {**self.CREDS, "project": ""}}})
        res, data = self.request("POST", "/api/epics/jira/send", {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("project key", data["error"])
        res, data = self.request("POST", "/api/epics/jira/project", {"project": 'x" OR 1=1'}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, data = self.request("POST", "/api/epics/jira/project", {"project": "web"}, headers=UI_HEADERS)
        self.assertEqual((res.status, data["jira"]["project"]), (200, "WEB"))
        ui.write_settings(self.root, {})
        res, data = self.request("GET", "/api/epics/jira")
        self.assertEqual(res.status, 400)
        self.assertIn("Connect Jira", data["error"])

    def test_importing_reads_the_epics_again_from_jira_instead_of_trusting_the_page(self):
        listing = {"/rest/api/3/search/jql": {"issues": [
            {"key": "APP-1", "fields": {"summary": "Lobby", "status": {"name": "To Do"}, "description": None}},
            {"key": "APP-2", "fields": {"summary": "Chat", "status": {"name": "To Do"}, "description": None}}]}}
        with patch.object(ui.integrations, "http_json", self.http(listing)):
            _, found = self.request("GET", "/api/epics/jira")
            self.assertEqual([e["key"] for e in found["epics"]], ["APP-1", "APP-2"])
            res, data = self.request("POST", "/api/epics/jira/import", {"keys": ["APP-2", "APP-99"], "summary": "ignored"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200, data)
            imported = [e for e in data["epics"] if e["source"] == "jira"]
            self.assertEqual([(e["name"], e["status"], e["jira"]["key"]) for e in imported], [("Chat", "approved", "APP-2")])
            _, again = self.request("GET", "/api/epics/jira")
            self.assertEqual([e["key"] for e in again["epics"]], ["APP-1"])  # already imported ones are not offered again
            res, _ = self.request("POST", "/api/epics/jira/import", {"keys": ["APP-77"]}, headers=UI_HEADERS)
            self.assertEqual(res.status, 400)

    def test_only_the_owner_can_touch_jira(self):
        token = self.sign_in(source="settings")
        member = {"tester@example.com": "settings"}
        for method, path, body in (("POST", "/api/epics/jira/send", {}), ("POST", "/api/epics/jira/import", {"keys": ["APP-1"]}),
                                   ("POST", "/api/epics/jira/project", {"project": "APP"}), ("GET", "/api/epics/jira", None)):
            with self.subTest(path=path):
                res, _ = self.as_user(token, method, path, body, sources=member)
                self.assertEqual(res.status, 403)

    def test_build_the_plan_from_approved_epics_plans_each_as_its_epic(self):
        # The Product page's Build the plan (on the Approved epics card) starts a plan run with the approved epics' features;
        # each feature job it plans is marked as its epic's, so it takes the waiting Epic job's place.
        started = []
        with patch.object(self.server.sessions, "start", side_effect=lambda action, title, argv, *a, **k: started.append((action, argv))
                          or SimpleNamespace(id=f"run-{len(started)}", running=True, job_id=None)):
            res, data = self.request("POST", "/api/plan-run", {"features": [self.approved["feature"]], "auto_approve": False}, headers=UI_HEADERS)
            self.assertEqual(res.status, 201, data)
            self.assertEqual([r["feature"] for r in data["plan"]["rows"]], [self.approved["feature"]])
            for _ in range(100):
                if started:
                    break
                time.sleep(0.02)
        argv = next(a for action, a in started if action == "new_job")
        self.assertEqual(argv[argv.index("--epic") + 1], self.approved["id"])
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('canBuild: owner && !building()', app)  # the button, back since the Features page went away
        self.assertIn('FeaturePlan.renderStartForm(choices, mvp.size ? mvp : null)', app)  # MVP epics ticked

    def test_planning_an_epic_builds_a_feature_job_that_replaces_the_waiting_one(self):
        argv = ui.build_plan_epic({"epic": self.approved["id"]}, self.root)
        self.assertEqual(argv[argv.index("--epic") + 1], self.approved["id"])
        self.assertEqual(argv[argv.index("--feature") + 1], self.approved["feature"])
        self.assertIn("--no-dispatch", argv)
        spec = Path(argv[argv.index("--spec-file") + 1]).read_text()
        self.assertIn("A round has 6 turns", spec)  # the epic's requirements ride along
        by_job = ui.build_plan_epic({"job": self.approved["job"]}, self.root)
        self.assertEqual(by_job[by_job.index("--epic") + 1], self.approved["id"])  # the Make a plan button on the job page
        with self.assertRaises(ui.UIError):
            ui.build_plan_epic({"epic": "ep-gone"}, self.root)

    def test_make_a_plan_works_for_work_left_for_later(self):
        jobs = ui.runtime_dir(self.root) / "jobs"
        (jobs / "archive").mkdir(parents=True, exist_ok=True)
        (jobs / "archive" / "20990101-000000-feature-1.json").write_text(json.dumps({"branch_mode": "current"}))
        slice_id, new = "20990101-000000-slice-timings", "20990101-000000-feature-2"
        waiting = {"job_id": slice_id, "type": "epic", "status": "backlog", "title": "Measure frame time",
                   "description": "Time the route on a named iPhone.", "deferred_from": "20990101-000000-feature-1"}
        (jobs / f"{slice_id}.json").write_text(json.dumps(waiting))
        argv = ui.build_plan_epic({"job": slice_id}, self.root)
        self.assertEqual(argv[argv.index("--replaces") + 1], slice_id)
        self.assertEqual(argv[argv.index("--summary") + 1], "Measure frame time")
        self.assertEqual(argv[argv.index("--branch-mode") + 1], "current")  # as the job it was left over from
        self.assertIn("Time the route on a named iPhone.", Path(argv[argv.index("--spec-file") + 1]).read_text())
        self.assertIn("--no-dispatch", argv)
        # What new_job.py --replaces does once the plan is saved; the run then belongs to the planned job
        stand_in = (f"import json, sys; sys.path.insert(0, {str(PACKAGE_ROOT)!r}); from pathlib import Path; "
                    f"from orchestrator import living_spec; rt = Path({str(jobs.parent)!r}); "
                    f"job = {{'job_id': '{new}', 'title': 'Planned timings', 'type': 'feature-plan', 'status': 'planned'}}; "
                    f"assert living_spec.replace_waiting_job(rt, sys.argv[2], job); "
                    f"(rt / 'jobs' / '{new}.json').write_text(json.dumps(job)); print('Skipping dispatch')")
        real = self.server.sessions.start
        with patch.object(self.server.sessions, "start", side_effect=lambda action, title, argv, *a, **k: real(
                action, title, [sys.executable, "-c", stand_in, "--replaces", slice_id], *a, **k)):
            res, data = self.request("POST", "/api/runs", {"action": "plan_epic", "params": {"job": slice_id}}, headers=UI_HEADERS)
        self.assertEqual(res.status, 201, data)
        session = self.server.sessions.get(data["run"]["id"])
        for _ in range(200):
            if not session.running and any(r["id"] == session.id for r in ui.job_runs.recorded(jobs.parent)):
                break
            time.sleep(0.05)
        run = session.summary()
        self.assertEqual((run["job"], run["replaced_job"]), (new, slice_id))
        planned = json.loads((jobs / f"{new}.json").read_text())
        self.assertEqual((planned["replaces"], planned["deferred_from"]), (slice_id, waiting["deferred_from"]))
        self.assertFalse((jobs / f"{slice_id}.json").exists())
        (jobs / f"{slice_id}.json").write_text(json.dumps({**waiting, "status": "planned"}))
        with self.assertRaisesRegex(ui.UIError, "already planned"):
            ui.build_plan_epic({"job": slice_id}, self.root)

    def test_a_planning_run_moves_to_the_planned_job_and_cannot_plan_it_twice(self):
        rt, old, new = ui.runtime_dir(self.root), self.approved["job"], "20990101-000000-feature-9"
        stand_in = (  # what new_job.py --epic does: write the planned job, then take the waiting one's place
            f"import json, sys; sys.path.insert(0, {str(PACKAGE_ROOT)!r}); from pathlib import Path; from orchestrator import epics; "
            f"rt = Path({str(rt)!r}); (rt / 'jobs' / '{new}.json').write_text(json.dumps("
            f"{{'job_id': '{new}', 'title': 'Planned round', 'type': 'feature-plan', 'status': 'planned', 'epic': sys.argv[2]}})); "
            f"epics.attach_job(rt, sys.argv[2], '{new}'); print('Skipping dispatch')")
        real = self.server.sessions.start
        with patch.object(self.server.sessions, "start", side_effect=lambda action, title, argv, *a, **k: real(
                action, title, [sys.executable, "-c", stand_in, "--epic", argv[argv.index("--epic") + 1]], *a, **k)):
            res, data = self.request("POST", "/api/runs", {"action": "plan_epic", "params": {"job": old}}, headers=UI_HEADERS)
        self.assertEqual(res.status, 201, data)
        session = self.server.sessions.get(data["run"]["id"])
        recorded = []
        for _ in range(200):
            recorded = [r for r in ui.job_runs.recorded(rt) if r["id"] == session.id]
            if recorded and not session.running:
                break
            time.sleep(0.05)
        self.assertEqual([r["job"] for r in recorded], [new])  # the saved history is the planned job's
        run = session.summary()
        self.assertEqual((run["job"], run["result_job"], run["replaced_job"], run["job_title"]), (new, new, old, "Planned round"))
        for params in ({"job": new}, {"epic": self.approved["id"]}):
            with self.subTest(params=params), self.assertRaisesRegex(ui.UIError, "already planned"):
                ui.build_plan_epic(params, self.root)


class SignOutTests(unittest.TestCase):
    def test_the_sidebar_offers_sign_out_not_a_session_lock(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        html, js = (static / "index.html").read_text(), (static / "app.js").read_text()
        button = html[html.index('id="signout-btn"'):][:200]
        self.assertIn("Sign out</button>", button)
        self.assertIn('id="i-help"', html)
        self.assertIn('<use href="#i-help"/>', html)
        css = (static / "style.css").read_text()
        self.assertIn(".sidebar-footer .signout-btn { color: var(--bad); }", css)
        self.assertNotIn("Lock session", html + js)
        self.assertNotIn("Session locked", js)
        self.assertIn('act_("Sign out", "Sign out of this browser"', js)  # also in the command palette
        sign_out = js[js.index("async function signOut"):][:900]
        self.assertIn("showSignInGate()", sign_out)
        self.assertNotIn('toast("Signed out"', sign_out)
        self.assertIn('auth/logout', sign_out)  # the server ends the sign-in, not just the browser


class SignInPrivacyTests(unittest.TestCase):
    def test_the_sidebar_picks_the_computer_and_manages_them(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js, html = (static / "app.js").read_text(), (static / "index.html").read_text()
        self.assertIn('<select id="computer-select" aria-label="Computer" hidden></select>', html)
        box = html[html.index('id="machine-switch"'):][:400]
        self.assertIn('<span class="label">Computer</span>', box)
        self.assertIn('id="session-computer"', box)  # the chip lives in the same labelled group
        self.assertLess(html.index('id="machine-switch"'), html.index('id="search-btn"'))
        css = (static / "style.css").read_text()
        self.assertIn(".machine-switch { display: flex; flex-direction: column; gap: var(--space-2); padding: 0 var(--space-2) var(--space-4); margin-bottom: var(--space-1); border-bottom: 1px solid var(--divider); }", css)
        self.assertLess(html.index('id="project-select"'), html.index('id="computer-select"'))
        fn = js[js.index("function renderComputerSelect"):][:3000]
        for text in ("Account.active()", 'cpApi("machines")', "Manage computers...", "openAccount({ list: true })", "enterMachine(machine)", "🟢", "🔴"):
            self.assertIn(text, fn)
        self.assertIn('renderComputerSelect($("#computer-select"))', js)
        # Manage computers… keeps the list up: only a list shown because nothing could be opened opens one on its own
        self.assertIn("showAccountScreen(machines, message, troubleshoot, { chosen: list, invitations })", js)
        self.assertIn("const pick = !chosen && ", js)

    def test_every_context_menu_closes_on_a_tap_outside_it(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app, config = (static / "app.js").read_text(), (static / "configuration.js").read_text()
        # pointerdown, because phones send no click for a tap on plain page: More menus (the profile menu is one),
        # the computer picker, the setup health popover and the configuration menu.
        for handler in ('document.querySelectorAll("details.more[open]").forEach((d) => { if (!d.contains(e.target)) closeMenu(d); });',
                        'document.addEventListener("pointerdown", (e) => { if (!menu.hidden && !picker.contains(e.target)) close(); }, true);',
                        'document.addEventListener("pointerdown", (event) => { // not click'):
            self.assertIn(handler, app)
        self.assertIn('document.addEventListener("pointerdown", onPointerDown);', config)

    def test_profile_rows_open_their_view_and_back_returns_to_the_computers(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
require(process.argv[2]); require(process.argv[3]);
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function showAccountScreen(');
const code = source.slice(start, source.indexOf('// The token is shown once', start));
const view = { innerHTML: '', contains: () => false, querySelector: () => null, querySelectorAll: () => [] };
const document = { body: { classList: { add() {} }, removeAttribute() {} }, activeElement: null, querySelector: () => null };
const window = {}, localStorage = { getItem: () => null }, state = {}, location = { hash: '#/computers' };
const Notifications = { tabTitle: (t) => t, enabled: () => false }, $ = () => null, setHeader = () => {};
const getToken = () => '', getBackendUrl = () => '', themePreference = () => 'dark', stopAccountPoll = () => {};
const fetch = () => new Promise(() => {}), setInterval = () => 0;
let accountScreenGeneration = 0, accountPoll = null, signingIn = false, menuClosed = 0;
eval(code);
showAccountScreen([]);
const tap = (action) => view.onclick({ target: { closest: () => ({
  dataset: { accountAction: action }, closest: () => ({ removeAttribute: () => { menuClosed++; } }) }) } });
(async () => {
  assert(view.innerHTML.includes('Connect a computer'));
  await tap('open-settings');
  assert(view.innerHTML.includes('>Account settings</h1>') && view.innerHTML.includes('data-avatar-upload'));
  await tap('close-panel');
  assert(view.innerHTML.includes('Connect a computer'));
  await tap('open-preferences');
  assert(view.innerHTML.includes('>Preferences</h1>') && view.innerHTML.includes('data-account-theme'));
  assert.equal(menuClosed, 3);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(static / "app.js"), str(static / "html.js"), str(static / "account.js")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_profile_menu_only_navigates_and_settings_have_their_own_views(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        script = """
require(process.argv[1]); require(process.argv[2]);
const who = {email: 'n@x.com', displayName: 'Neema <M> Meskin'};
process.stdout.write(JSON.stringify({
  list: Account.renderMachines([], who),
  settings: Account.renderSettings('settings', who),
  preferences: Account.renderSettings('preferences', who),
  initials: [Account.initials('Neema Meskin', 'a@x.com'), Account.initials('', 'zed@x.com'), Account.initials('Cher', '')],
}));"""
        out = json.loads(subprocess.run(["node", "-e", script, str(static / "html.js"), str(static / "account.js")],
                                        check=True, capture_output=True, text=True).stdout)
        menu = out["list"][out["list"].index('<div class="more-menu account-profile-menu">'):out["list"].index("</details>")]
        for nested in ("<details", "<summary", "<select", "<input"):
            self.assertNotIn(nested, menu)
        rows = re.findall(r'data-account-action="([a-z-]+)"', menu)
        self.assertEqual(rows, ["open-settings", "open-preferences", "documentation", "support", "sign-out"])
        self.assertIn("Neema &lt;M&gt; Meskin", menu)
        self.assertIn("data-avatar-upload", out["settings"])
        self.assertNotIn("data-account-theme", out["settings"])
        for bit in ("data-account-theme", "data-profile-notifications", 'data-account-action="close-panel"'):
            self.assertIn(bit, out["preferences"])
        self.assertEqual(out["initials"], ["NM", "Z", "C"])

    def test_the_computers_page_opened_from_the_app_has_a_way_back(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        script = """
require(process.argv[1]); require(process.argv[2]);
const machines = [{id: 'm1', name: 'Studio', online: true, reachable: true, api_version: 2}];
process.stdout.write(JSON.stringify({
  back: Account.renderMachines(machines, {email: 'a@x.com', back: '<Studio>'}),
  plain: Account.renderMachines(machines, {email: 'a@x.com'}),
}));"""
        out = json.loads(subprocess.run(["node", "-e", script, str(static / "html.js"), str(static / "account.js")],
                                        check=True, capture_output=True, text=True).stdout)
        self.assertIn('data-account-action="back-to-app"', out["back"])
        self.assertIn('Back to &lt;Studio&gt;', out["back"])
        self.assertIn('class="back-link account-back"', out["back"])
        self.assertLess(out["back"].index("back-to-app"), out["back"].index("Your computers"))  # beside the title
        self.assertNotIn("back-to-app", out["plain"])  # straight after sign-in there's nowhere to go back to
        js = (static / "app.js").read_text()
        self.assertIn('action === "back-to-app"', js)
        self.assertIn("async function returnToApp()", js)
        self.assertIn("back: chosen && connected ? backName", js)
        self.assertIn('Manage computers...', js[js.index("function renderComputerSelect"):][:3000])

    def test_open_account_retries_when_registered_machine_is_not_yet_reachable(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js = (static / "app.js").read_text()
        fn = js[js.index("async function openAccount"):][:2500]
        self.assertIn("Account.pickMachine(machines, remembered)", fn)
        self.assertIn("for (let attempt = 0; attempt < 3; attempt++)", fn)
        self.assertIn("accountMachines = machines", fn)
        self.assertIn("showAccountScreen(machines, message, troubleshoot, { chosen: list, invitations })", fn)

    def test_freestyle_is_a_job_type_with_one_box_and_its_questions_read_as_a_conversation(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        html = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html").read_text()
        self.assertIn('["freestyle", "Auto-detect", "Say it your way"]', js)
        page = js[js.index("pages.new = async"):js.index("const FEATURE_STATUS")]
        self.assertIn('<textarea name="summary" id="nj-request-box" required', page)   # one request box: freestyle is no shortcut
        self.assertIn('JOB_TYPE_INFO.filter(([v]) => v !== "freestyle")', page)
        self.assertNotIn("asks a question or two", page)
        job = js[js.index("pages.job = async"):]
        self.assertIn("function clarificationThread", js)
        self.assertIn("heroAsks ? askBox", job)
        self.assertNotIn("data-clarify-start", js)  # an unnamed ▶ beside Send that answered for you
        self.assertIn('id="i-send"', html)
        self.assertIn('.clarify-input-row { display: flex;', css)
        self.assertIn('.clarify-btn', css)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_automatic_clarification_appears_as_a_separate_reply(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        thread = app[app.index("function clarificationThread("):app.index("function wipRestoreNote(")]
        script = rf'''
const assert = require("node:assert/strict");
require({json.dumps(HTML_JS)});
require({json.dumps(str(Path(HTML_JS).with_name('home-status.js')))});
const esc = Html.escape;
{thread}
const pending = clarificationThread([{{asker: "builder", question: "Can I proceed?", blocking: true}}]);
assert.match(pending, /pill attention">Paused: needs answer</);
assert.match(clarificationThread([{{asker: "builder", question: "Which blue?", blocking: false}}]), /pill neutral">Optional</);
assert.doesNotMatch(pending, /is-you/);
const answered = clarificationThread([{{
  asker: "planner", auto: true,
  question: "1. Conflicting requirements between README.md and World/CamelotHills/zone-manifest.json: Use the verified folder.. Which requirement should take precedence?",
  answer: "Nobody is available to answer (this job runs in YOLO mode), so decide for yourself. Choose <the right option>."
}}]);
assert.match(answered, /README\.md.*World\/CamelotHills\/zone-manifest\.json/s);
assert.match(answered, /<p>Use the verified folder\.<\/p>\s*<p>Which requirement should take precedence\?<\/p>/);
assert.match(answered, /is-you[\s\S]*Answered for you \(YOLO\)/);
assert.match(answered, /<\/p><p>Choose &lt;the right option&gt;\.<\/p>/);

const arch = clarificationThread([{{
  asker: "architect",
  blocking: true,
  asked_at: "2026-11-26T12:04:00Z",
  run_id: "20261126-120000-abc123",
  run_label: "Answer",
  question: "Architect raised concerns: Plan's factual anchors check out against the repo and files exist across the tree with matching structure and hashes. However there are three concrete concerns: (1) FoliageViewComparison.cs is 499 lines and will cross the 500-line limit. (2) ZoneFloraProfileVerification.RunBatch does not exist. (3) No test case runs dotnet test on Daoc.Protocol.Tests. Test-case coverage is otherwise appropriate.",
}}]);
assert.match(arch, /<span class="clarify-who">Architect<\/span>/);
assert.match(arch, /Paused: needs answer/);
assert.match(arch, /href="#\/runs\/20261126-120000-abc123"/);
assert.match(arch, /From Answer/);
assert.match(arch, /clarify-meta-time/);
assert.match(arch, /The architect flagged 3 concerns before building\./);
assert.match(arch, /<li>FoliageViewComparison\.cs is 499 lines/);
assert.match(arch, /<li>ZoneFloraProfileVerification\.RunBatch does not exist\.<\/li>/);
assert.match(arch, /<li>No test case runs dotnet test on Daoc\.Protocol\.Tests\.<\/li>/);
assert.match(arch, /Full review notes/);
'''
        subprocess.run(["node", "-e", script], check=True)
        self.assertIn("clarificationThread([...visibleQuestions, ...answeredClarifications])", app)

    def test_device_logs_has_no_subtitle_and_its_connect_button_lines_up_with_the_text(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        page = js[js.index("pages.devlogs = async"):][:1600]
        self.assertIn('const base = { title: "App logs" };', page)
        self.assertIn('<section class="card"><div class="card-b stack">', page)  # text and button in the same inset
        self.assertNotIn('<section class="card card-b stack">', page)

    def test_forgot_password_is_a_step_of_its_own_on_the_sign_in_screen(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        gate = js[js.index("function showSignInGate"):js.index("function showSignInGate") + 20000]
        # Reachable straight from the sign-in screen, not only from inside the email panel
        self.assertIn('id="signin-forgot-link"', gate)
        self.assertLess(gate.index('id="email-signin-btn"'), gate.index('id="signin-forgot-link"'))
        step = gate[gate.index('id="email-reset-step"'):][:2000]
        for part in ("Reset your password", 'id="email-reset-form"', 'id="email-reset-email"', "Send reset link",
                     'id="email-reset-sent"', 'id="email-reset-again"', "Back to sign in"):
            self.assertIn(part, step, part)
        wiring = js[js.index("function openPasswordReset"):][:3500]
        self.assertIn("PasswordReset.requestReset(firebase.auth(), email)", wiring)  # the same answer for every address
        self.assertIn("RESEND_AFTER_S", wiring)  # Send again waits a little
        self.assertIn("emailForgotBtn.addEventListener(\"click\", () => openPasswordReset(", js)  # opens the step, no longer sends at once

    def test_sign_in_is_a_plain_column_with_the_animation_above_the_options(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js, css = (static / "app.js").read_text(), (static / "style.css").read_text()
        gate = js[js.index("function showSignInGate"):][:8000]
        self.assertIn('class="signin-card signin-plain"', gate)
        self.assertIn('class="brand-mark signin-logo"', gate)
        self.assertLess(gate.index('class="signin-title"'), gate.index('<figure class="signin-preview">'))
        self.assertLess(gate.index('<figure class="signin-preview">'), gate.index('class="sso-buttons"'))
        self.assertLess(gate.index('id="github-signin-btn"'), gate.index('class="signin-or"'))
        self.assertLess(gate.index('class="signin-or"'), gate.index('id="email-signin-btn"'))
        for rule in (".signin-card.signin-plain {", ".signin-plain .sso-btn {", "border-radius: var(--r-pill);", ".signin-or {"):
            self.assertIn(rule, css)


class ProjectTitleTests(unittest.TestCase):
    def test_home_poll_waits_for_dropdowns_even_when_opened_during_fetch(self):
        script = r"""
const assert = require('node:assert/strict');
const code = require('node:fs').readFileSync(process.argv[1], 'utf8');
const start = code.indexOf('function homeDropdownInUse(');
let open = false, focused = false, openDuringFetch = false, polls = 0, draws = 0;
const document = {
  hidden: false, activeElement: {matches: () => focused},
  querySelector: (selector) => open && selector.includes('.home-health-inline[open]'),
};
const $ = () => null, view = {querySelector: () => null, contains: () => false};
const routeToken = 0, projectSwitch = false, state = {project: {}};
const current = {page: 'home', args: []}, LIVE = new Set(['home']);
const refreshState = async () => { polls++; }, loadSetup = async () => {};
const pages = {home: async () => { if (openDuringFetch) open = true; return {}; }};
const signatureOf = () => 'changed', apply = () => { draws++; };
const poll = eval(code.slice(start, code.indexOf('window.addEventListener("hashchange"', start)) + '\ntick');
(async () => {
  open = true; await poll(); assert.equal(draws, 0);
  open = false; focused = true; await poll(); assert.equal(draws, 0);
  focused = false; openDuringFetch = true; await poll(); assert.equal(draws, 0);
  open = false; openDuringFetch = false; await poll(); assert.equal(draws, 1);
  assert.equal(polls, 4);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_home_names_the_project_without_a_second_switcher_and_branch_is_labelled(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js, css, html = (static / "app.js").read_text(), (static / "style.css").read_text(), (static / "index.html").read_text()
        home = js[js.index("  return {\n    title: p.name,"):][:400]
        self.assertNotIn("select", home)  # switching projects lives in the menu's picker and on Projects
        self.assertNotIn("project-select-inline", js + css)
        status = js[js.index("function statusLine"):][:1600]
        self.assertIn('<span class="status-branch"><span class="label">Branch</span>', status)
        header = js[js.index("function setHeader"):][:900]
        self.assertIn("heading.dataset.title = title", header)  # the tab title stays the name
        self.assertIn('$("#page-title")?.dataset.title', js)

    def test_the_phone_header_centres_the_project_name_with_the_logo_and_no_wordmark(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js, css, html = (static / "app.js").read_text(), (static / "style.css").read_text(), (static / "index.html").read_text()
        header = html[html.index('<header class="mobile-header">'):html.index("</header>")]
        self.assertIn('<span class="mobile-title" id="mobile-title"></span>', header)
        self.assertIn('role="img" aria-label="Orchestrator"', html)  # brand mark kept in hamburger side menu
        self.assertNotIn("<span>Orchestrator</span>", html)
        self.assertIn('<span class="mobile-title-name">${esc(name || "")}</span>${kindPill(kind)}', js)  # with its Web/Desktop/Mobile label
        self.assertIn("grid-template-columns: 1fr minmax(0, auto) 1fr;", css)  # truly centred
        self.assertIn('body[data-page="home"] #page-title { display: none; }', css)  # not said twice on phones

    def test_mobile_run_page_fits_status_and_cli_feed_without_scrolling(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        js, css = (static / "app.js").read_text(), (static / "style.css").read_text()
        self.assertIn('body[data-page="run"] {\n    height: 100%;\n    overflow: hidden;', css)
        self.assertIn('body[data-page="run"] .main {\n    height: 100dvh;\n    max-height: 100dvh;', css)
        self.assertIn('body[data-page="run"] #view {\n    flex: 1 1 0;\n    min-height: 0;\n    display: flex;\n    flex-direction: column;', css)
        self.assertIn('body[data-page="run"] #next-step {\n    flex-shrink: 0;', css)
        self.assertIn('body[data-page="run"] .term-wrap {\n    flex: 1 1 0;\n    min-height: 0;', css)
        self.assertIn('body[data-page="run"] .term {\n    flex: 1 1 0;\n    min-height: 120px;\n    height: auto;', css)
        self.assertIn('body[data-page="run"] .keybar {\n    flex-shrink: 0;\n    display: flex;\n    flex-wrap: nowrap;\n    overflow-x: auto;', css)
        self.assertIn('body[data-page="run"] .keybar .btn {\n    min-height: var(--control-sm);', css)
        self.assertIn("ResizeObserver", js)
        self.assertIn('document.body.dataset.page = r.page || "";', js)



class ProductStripTests(unittest.TestCase):
    def test_the_card_itself_opens_the_product_requirements(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        strip = js[js.index("function productStripHtml"):js.index("pages.product =")]  # every state of the card
        self.assertIn('<h2><a class="card-title-link" href="#/product">Product</a></h2>', strip)
        self.assertIn('<p class="product-pitch"', strip)
        self.assertNotIn(">Open</a>", strip)  # no separate Open link

    def test_model_choices_are_inside_ai_steps_and_automatic_ai_settings(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('prdModelField(p, "prd-draft-model")', js)
        self.assertIn('prdModelField({ ...p, available_models: supported }, "prd-reverse-model")', js)
        self.assertIn('id="prd-update-model-select"', js)
        self.assertIn('api("product/model"', js)

    def test_manual_product_entry_does_not_show_model_controls(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        strip = js[js.index("function productStripHtml"):js.index("pages.product =")]
        self.assertNotIn("<select", strip)
        self.assertNotIn("__manage_llms__", strip)


class UiShutdownTests(unittest.TestCase):
    """Stopping `orchestrator ui` the way a service manager or `kill` does must close its tunnel, as Ctrl-C does."""

    # A command started in the background by a non-interactive shell inherits SIGINT as ignored, and Python then installs no Ctrl-C
    # handler, so a test run launched that way gave a server that (correctly, as any program would) ignored the SIGINT it was sent
    # and hung for the whole wait. The server under test starts with the signals as a terminal and a service manager leave them.
    SCRIPT = """
import signal, sys
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
from orchestrator.web import server

class FakeKeeper:
    def __init__(self, *args, **kwargs): pass
    def start(self): return "https://fake.trycloudflare.com"
    def stop(self): Path(sys.argv[2]).write_text("stopped")

server.start_managed_connection = lambda *args, **kwargs: FakeKeeper()
server.find_project_root = lambda *a, **k: Path(sys.argv[1])
raise SystemExit(server.main(["--no-open", "--tunnel", "--port", "0"]))
"""

    def run_until_ready(self, folder):
        from orchestrator.project_setup import apply_project_setup
        base = Path(folder).resolve()
        root = base / "project"
        root.mkdir()
        env = {**os.environ, "ORCHESTRATOR_USER_STATE_DIR": str(base / "state"), "PYTHONPATH": str(PACKAGE_ROOT)}
        with patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(base / "state")}):
            apply_project_setup(root, {"build_command": "true", "test_command": "true", "models": ["codex"]})
        marker = base / "tunnel-stopped"
        proc = subprocess.Popen([sys.executable, "-c", self.SCRIPT, str(root), str(marker)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())   # a server that doesn't stop must not outlive the test
        for line in proc.stdout:
            if "Ctrl-C to stop" in line:
                return proc, marker
        proc.wait(5)
        self.fail("orchestrator ui didn't start")

    def test_terminate_and_hangup_close_the_tunnel(self):
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=sig.name), tempfile.TemporaryDirectory() as folder:
                proc, marker = self.run_until_ready(folder)
                proc.send_signal(sig)
                self.assertEqual(proc.wait(30), 0)  # a full test run loads the machine; 10 s wasn't always enough
                proc.stdout.close()
                self.assertEqual(marker.read_text(), "stopped")


class TunnelKeeperTests(unittest.TestCase):
    def setUp(self):
        isolate_state(self)  # cloudflared's output is copied to the state folder's logs

    def keeper(self, results, **kwargs):
        """A keeper whose starter hands out `results` in order: (process, address) pairs."""
        self.calls = []
        queue = list(results)

        def starter(port, token=None):
            self.calls.append((port, token))
            return queue.pop(0) if queue else (None, None)

        self.changes = []
        keeper = ui.TunnelKeeper(8765, starter=starter, on_url=self.changes.append, interval=0.01, max_wait=0.05, **kwargs)
        self.addCleanup(keeper.stop)
        return keeper

    def wait_for(self, condition, seconds=3):
        deadline = time.time() + seconds
        while time.time() < deadline and not condition():
            time.sleep(0.01)
        return condition()

    def test_a_healthy_tunnel_is_left_alone(self):
        first = FakeTunnelProcess()
        keeper = self.keeper([(first, "https://one.trycloudflare.com")])
        self.assertEqual(keeper.start(), "https://one.trycloudflare.com")
        time.sleep(0.15)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.changes, [])

    def test_a_tunnel_that_exits_is_started_again_and_the_new_address_reported(self):
        first, second = FakeTunnelProcess(), FakeTunnelProcess()
        keeper = self.keeper([(first, "https://one.trycloudflare.com"), (second, "https://two.trycloudflare.com")])
        keeper.start()
        first.exit_code = 1
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertEqual(self.changes, ["https://two.trycloudflare.com"])
        self.assertEqual(keeper.url, "https://two.trycloudflare.com")

    def test_a_fixed_address_is_kept_when_the_tunnel_restarts(self):
        first, second = FakeTunnelProcess(), FakeTunnelProcess()
        keeper = self.keeper([(first, "https://random.trycloudflare.com"), (second, "https://other.trycloudflare.com")],
                             fixed_url="https://mac.example.com/")
        self.assertEqual(keeper.start(), "https://mac.example.com")
        first.exit_code = 1
        self.assertTrue(self.wait_for(lambda: len(self.calls) == 2))
        time.sleep(0.05)
        self.assertEqual(self.changes, [])  # same address as before: nothing new to report
        self.assertEqual(keeper.url, "https://mac.example.com")

    def test_a_named_tunnel_needs_no_address_to_be_healthy(self):
        proc = FakeTunnelProcess()
        keeper = self.keeper([(proc, None)], fixed_url="")
        keeper.token = "named-token"
        keeper.start()
        time.sleep(0.1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0], (8765, "named-token"))

    def test_it_keeps_trying_when_cloudflared_cannot_start(self):
        late = FakeTunnelProcess()
        keeper = self.keeper([(None, None), (None, None), (late, "https://late.trycloudflare.com")])
        self.assertEqual(keeper.start(), "")
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertEqual(self.changes, ["https://late.trycloudflare.com"])

    def test_a_quick_tunnel_that_never_prints_an_address_is_restarted(self):
        stuck, good = FakeTunnelProcess(), FakeTunnelProcess()
        keeper = self.keeper([(stuck, None), (good, "https://ok.trycloudflare.com")])
        keeper.start()
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertTrue(stuck.terminated)

    def test_stop_ends_the_process_and_the_watching(self):
        proc = FakeTunnelProcess()
        keeper = self.keeper([(proc, "https://one.trycloudflare.com")])
        keeper.start()
        keeper.stop()
        self.assertTrue(proc.terminated)
        count = len(self.calls)
        time.sleep(0.1)
        self.assertEqual(len(self.calls), count)

    def test_concurrent_recycle_calls_are_serialized_safely(self):
        p1, p2, p3 = FakeTunnelProcess(), FakeTunnelProcess(), FakeTunnelProcess()
        keeper = self.keeper([(p1, "https://one.trycloudflare.com"),
                              (p2, "https://two.trycloudflare.com"),
                              (p3, "https://three.trycloudflare.com")])
        keeper.start()
        threads = [threading.Thread(target=keeper.recycle) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertTrue(keeper._healthy())

    def test_broken_tunnel_process_is_restarted_and_reported(self):
        first, second = FakeTunnelProcess(), FakeTunnelProcess()
        keeper = self.keeper([(first, "https://one.trycloudflare.com"), (second, "https://two.trycloudflare.com")])
        keeper.start()
        first.broken = True
        self.assertTrue(self.wait_for(lambda: self.changes))
        self.assertEqual(self.changes, ["https://two.trycloudflare.com"])
        self.assertEqual(keeper.url, "https://two.trycloudflare.com")

    def test_cloudflared_output_is_read_so_it_can_never_fill_the_pipe(self):
        # A child that writes far more than a pipe holds (about 64 KB) finishes only if somebody reads what it writes.
        proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdout.write('x' * 1_000_000)"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        ui._drain(proc)
        self.assertEqual(proc.wait(timeout=10), 0)


class AccountUiTests(unittest.TestCase):
    def test_offline_managed_computers_do_not_show_stale_connection_progress(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const base = {id: 'mac', name: 'Mac', api_version: 4, online: false, reachable: false,
  last_seen: 100, updatable: true};
process.stdout.write(JSON.stringify([false, true].flatMap(pending =>
  ['checking', 'repairing', 'connected', 'needs_setup', 'failed', ''].map(state =>
    A.renderMachines([{...base, connection_command_pending: pending, connection: {state, detail: 'Stale connection detail',
      setup_url: 'https://login.tailscale.com/f/funnel?node=abc'}}], {now: 7300})))));
""")
        for rendered in result:
            self.assertRegex(rendered, r'class="account-status [^"]*"[^>]*>Offline</p>')
            self.assertIn('last seen 2 h ago', rendered.lower())
            self.assertIn('Wake it and open Orchestrator', rendered)
            for stale in ('>Checking<', '>Repairing<', '>Connected<', 'Stale connection detail', 'Enable Funnel', 'Repair requested'):
                self.assertNotIn(stale, rendered)

    def test_mac_setup_requires_a_complete_https_release_and_preserves_pairing(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const release = {version: '0.2.0', build: 2, commit: 'a'.repeat(40), minimum_macos: '13.0',
 arm64: {url: 'https://example.com/arm.dmg', sha256: 'a'.repeat(64)},
 x86_64: {url: 'https://example.com/intel.dmg', sha256: 'b'.repeat(64)}};
process.stdout.write(JSON.stringify({
 good: A.macRelease(release),
 bad: [null, {}, {...release, x86_64: null}, {...release, arm64: {...release.arm64, url: 'javascript:alert(1)'}},
 {...release, arm64: {...release.arm64, url: 'https://user:password@example.com/app.dmg'}},
 {...release, arm64: {...release.arm64, sha256: '0'.repeat(64)}}].map(A.macRelease),
 ready: A.renderMacSetup(release), missing: A.renderMacSetup(null)
}));""")
        self.assertEqual(result['good']['version'], '0.2.0')
        self.assertEqual(result['bad'], [None] * 6)
        self.assertIn('Apple Silicon', result['ready'])
        self.assertIn('https://example.com/intel.dmg', result['ready'])
        self.assertIn('Applications', result['ready'])
        self.assertNotIn('download href=', result['missing'])
        self.assertIn('Copy install command', result['missing'])
        self.assertIn('data-account-form="code"', result['missing'])

    def run_account_script(self, source: str, preload: str = ""):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", f"{preload}\nrequire(process.argv[1]);\nrequire(process.argv[2]);\n{source}",
             str(static / "account.js"), str(static / "configuration.js")],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_account_mode_is_the_hosted_app_whatever_the_link_says(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const hosted = A.HOSTED_ORIGINS[0];
process.stdout.write(JSON.stringify([
  A.active({origin: hosted, search: ""}),
  A.active({origin: hosted, search: "?backend=https://x.example.com"}),
  A.active({origin: "http://127.0.0.1:8765", search: ""}),
  A.active({origin: "https://abc.trycloudflare.com", search: ""}),
]));""")
        self.assertEqual(result, [True, True, False, False])  # a link can't switch the hosted app to another backend

    def test_codes_from_links_are_kept_for_the_visit(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const store = {}; const storage = {setItem: (k, v) => { store[k] = v; }, getItem: (k) => store[k] ?? null, removeItem: (k) => { delete store[k]; }};
const fromLink = A.pendingCode(storage, "#/connect?code=abcd-2345");
const later = A.pendingCode(storage, "#/");
A.clearPendingCode(storage);
const cleared = A.pendingCode(storage, "#/");
const tooShort = A.pendingCode(storage, "#/connect?code=AB");
process.stdout.write(JSON.stringify({fromLink, later, cleared, tooShort, formatted: A.formatCode("ABCD2345")}));""")
        self.assertEqual(result, {"fromLink": "ABCD2345", "later": "ABCD2345", "cleared": "", "tooShort": "", "formatted": "ABCD-2345"})

    def test_pick_machine_opens_the_last_used_else_the_first_reachable_one(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const a = {id: "a", reachable: true}, b = {id: "b", reachable: true}, off = {id: "c", reachable: false};
process.stdout.write(JSON.stringify([
  A.pickMachine([a, b], "b")?.id ?? null,
  A.pickMachine([a, b], null)?.id ?? null,
  A.pickMachine([a, off], null)?.id ?? null,
  A.pickMachine([off], "c")?.id ?? null,
  A.pickMachine([], null)?.id ?? null,
  A.pickMachine([off, a, b], "c")?.id ?? null,
]));""")
        # No chooser: the remembered computer if it's reachable, else the first reachable one (the account lists the most
        # recently seen first); only when none is reachable is there nothing to open.
        self.assertEqual(result, ["b", "a", "a", None, None, "a"])

    def test_machine_list_and_add_steps(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const machines = [
  {id: "m1", name: "<Studio>", os: "macOS 26", version: "0.1.0", reachable: true, online: true, last_seen: 100},
  {id: "m2", name: "Laptop", reachable: false, online: true, last_seen: 100},
  {id: "m3", name: "Old", reachable: false, online: false, last_seen: 0},
];
process.stdout.write(JSON.stringify({
  list: A.renderMachines(machines, {email: "a@x.com", now: 160}),
  missing: A.renderMachines(undefined),
  malformed: A.renderMachines({}),
  empty: A.renderMachines([], {email: "a@x.com", message: "Run `orchestrator connect`", idea: {pitch: "A word game", name: "", existing: false}}),
  pair: A.renderPair({name: "<Mac>", os: "macOS", version: "1"}, "ABCD2345", {email: "a@x.com"}),
}));""")
        # One Open as the main action (m1); m2 is still connecting so Open is in its menu; m3 is offline with nothing to open.
        self.assertEqual(result["list"].count('data-account-action="open"'), 2)
        self.assertEqual(result["list"].count('class="btn small primary"'), 1)
        self.assertEqual(result["list"].count('data-account-action="remove"'), 3)
        self.assertIn("&lt;Studio&gt;", result["list"])
        self.assertNotIn("<Studio>", result["list"])
        self.assertIn("Orchestrator is installed on these connected computers.", result["list"])
        self.assertIn("Connecting", result["list"])
        self.assertIn("<code>orchestrator ui --tunnel</code>", result["list"])
        for key in ("missing", "malformed"):
            self.assertIn("Couldn't load your computers", result[key])
            self.assertIn('data-account-action="refresh"', result[key])
            self.assertNotIn("Connect a computer", result[key])
        self.assertIn("Connect a computer", result["empty"])  # once they've said what they're building
        self.assertNotIn("account-sub", result["empty"])  # with no computers, the install section says what to do
        self.assertIn("Copy install command", result["empty"])
        self.assertNotIn("Advanced: command-line installation", result["empty"])
        self.assertIn("web.app/install.sh | sh</code>", result["empty"])  # the one-command install is offered first
        self.assertIn('data-account-form="code"', result["empty"])
        self.assertIn("<code>orchestrator connect</code>", result["empty"])  # the message's `code` is shown as code
        self.assertIn("ABCD-2345", result["pair"])
        self.assertIn("&lt;Mac&gt;", result["pair"])
        self.assertIn('data-account-action="claim">Connect Mac', result["pair"])
        self.assertIn("a@x.com", result["pair"])
        self.assertIn("Connect this Mac?", result["pair"])
        # Both ways in are laid out flat, nothing to open first: installing, then a Mac that already has Orchestrator.
        self.assertEqual(re.findall(r"<h2>([^<]*)</h2>", result["empty"]),
                         ["Install Orchestrator on a Mac", "Connect a Mac that already has Orchestrator"])
        self.assertEqual(result["empty"].count("data-cmd=\"orchestrator connect --switch\""), 1, "each command is given once")
        self.assertLess(result["empty"].index("Its owner can share it"), result["empty"].index("orchestrator connect --switch"))
        self.assertNotIn("<summary>Connect a Mac", result["empty"])
        self.assertNotIn("<summary>Install Orchestrator", result["empty"])
        self.assertGreater(result["empty"].index("install.sh | sh"), result["empty"].index("Install Orchestrator on a Mac"))
        self.assertEqual(len(re.findall(r'class="btn (?:small )?primary', result["empty"])), 1)
        self.assertNotIn("Connect a remote Mac", result["empty"])

    def test_a_released_mac_app_leads_and_terminal_and_ssh_stay_as_alternatives(self):
        result = self.run_account_script("""
const artifact = (arch) => ({url: `https://example.com/${arch}.dmg`, sha256: "a".repeat(64)});
const release = {version: "1.0.0", build: 1, commit: "b".repeat(40), minimum_macos: "14.0", arm64: artifact("arm64"), x86_64: artifact("x86_64")};
process.stdout.write(JSON.stringify({html: globalThis.Account.renderMacSetup(release, {remote: true})}));""")
        html = result["html"]
        self.assertLess(html.index("Download (Apple Silicon)"), html.index("Install using Terminal instead"))
        self.assertIn('class="btn primary" href="https://example.com/arm64.dmg"', html)
        self.assertIn('class="btn ghost icon-only" data-account-action="copy-cmd"', html)
        self.assertLess(html.index("Connect a Mac that already has Orchestrator"), html.index("Connect a remote Mac"))
        self.assertEqual(len(re.findall(r'class="btn (?:small )?primary', html)), 1)
        # Purpose precedes each command, with copy buttons and Connect Mac in the same view.
        self.assertNotIn("New computer", html)
        self.assertLess(html.index("Connect to this account"), html.index("orchestrator connect"))
        self.assertLess(html.index("Move from another account"), html.index("orchestrator connect --switch"))
        self.assertIn('data-cmd="orchestrator connect"', html)
        self.assertIn('data-cmd="orchestrator connect --switch"', html)
        self.assertIn('placeholder="XXXX-XXXX"', html)
        self.assertIn(">Connect Mac</button>", html)

    def test_a_mac_running_orchestrator_is_offered_first_unless_it_is_already_this_accounts(self):
        out = self.run_account_script("""
const A = globalThis.Account, show = (list, local, more = {}) => A.renderMachines(list, {email: "a@x.com", local, now: 1, ...more});
const mac = (machine_id, pairing = "", error = "") => ({name: "Mac <1>", machine_id, pairing, error});
const mine = [{id: "m1", name: "Studio", last_seen: 0}];
process.stdout.write(JSON.stringify({
  other: show([], mac("m-old")), loose: show([], mac(null)), beside: show(mine, mac("m-old")), same: show(mine, mac("m1")),
  unknown: show(null, mac("m-old"), {loadError: true}), missing: show([], null),
  asking: show([], mac("m-old", "approving")), no: show([], mac("m-old", "declined", "Not approved")),
}));""")
        self.assertIn("Connected to another account", out["other"])
        self.assertIn("Request access", out["other"])
        self.assertIn("Mac &lt;1&gt;", out["other"])
        # This Mac first; ways to connect another computer are collapsed under a single disclosure.
        self.assertEqual(re.findall(r"<h2>([^<]*)</h2>", out["other"]), ["Mac &lt;1&gt;"])
        self.assertIn("<summary>Connect a different computer</summary>", out["other"])
        self.assertLess(out["other"].index("<summary>Install Orchestrator</summary>"), out["other"].index("<summary>Connect a Mac that already has it</summary>"))
        self.assertEqual(len(re.findall(r'class="btn (?:small )?primary', out["other"])), 1)
        self.assertIn("Not connected", out["loose"])
        self.assertIn("Connect this Mac", out["loose"])
        self.assertIn("connect-local", out["beside"])
        for state in ("same", "unknown", "missing"):  # this account's already, can't tell, or nothing found
            self.assertNotIn("connect-local", out[state], state)
            self.assertNotIn("not installed", out[state].lower(), state)
        for state in ("missing",):
            self.assertIn("Connect a Mac that already has Orchestrator", out[state])
            self.assertIn("Install Orchestrator on a Mac", out[state])
        self.assertIn('data-why="Waiting for an answer on your Mac" disabled>Answer the question on your Mac', out["asking"])
        self.assertIn("Not approved", out["no"])

    def test_asking_this_mac_fails_quietly_and_phones_are_not_asked(self):
        out = self.run_account_script("""
const A = globalThis.Account;
const reply = (ok, body) => async () => ({ok, json: async () => body});
(async () => {
  let sent;
  const code = await A.startLocalConnect(async (url, options) => { sent = [url, options.method, options.headers]; return {ok: true, json: async () => ({code: "ABCD2345"})}; });
  let refused = "";
  try { await A.startLocalConnect(reply(false, {error: "Answer the question on your Mac first."})); } catch (e) { refused = e.message; }
  process.stdout.write(JSON.stringify({
    found: await A.findLocal(reply(true, {orchestrator: true, name: "Mac", machine_id: null})),
    blocked: await A.findLocal(async () => { throw new TypeError("blocked"); }),
    stranger: await A.findLocal(reply(true, {name: "something else on the port"})),
    old: await A.findLocal(reply(false, {})),
    devices: [["MacIntel", 0], ["iPhone", 5], ["MacIntel", 5], ["Win32", 0]].map(([platform, maxTouchPoints]) => A.mightBeThisMac({platform, maxTouchPoints})),
    code, sent, refused,
  }));
})();""")
        self.assertEqual(out["found"]["name"], "Mac")
        self.assertEqual((out["blocked"], out["stranger"], out["old"]), (None, None, None))
        self.assertEqual(out["devices"], [True, False, False, False])
        self.assertEqual(out["code"], "ABCD2345")
        self.assertEqual(out["sent"], ["http://127.0.0.1:8765/api/local/connect", "POST", {"X-Orchestrator-UI": "1"}])
        self.assertEqual(out["refused"], "Answer the question on your Mac first.")

    def test_probe_local_classifies_failures_and_hides_install_while_searching(self):
        out = self.run_account_script("""
const A = globalThis.Account;
(async () => {
  const detected = await A.probeLocal(async (url) => ({ ok: true, json: async () => ({ orchestrator: true, name: "Leemo Mac", machine_id: "m1" }) }));
  const blocked = await A.probeLocal(async () => { throw new TypeError("Failed to fetch"); });
  const timeout = await A.probeLocal(async () => { const e = new Error("timed out"); e.name = "TimeoutError"; throw e; });
  const auth = await A.probeLocal(async () => ({ ok: false, status: 401, json: async () => ({}) }));
  const unreachable = await A.probeLocal(async () => ({ ok: false, status: 503, json: async () => ({}) }));
  const searchingHtml = A.renderMachines([], { localSearching: true });
  const failedHtml = A.renderMachines([], { localProbe: blocked });
  process.stdout.write(JSON.stringify({ detected, blocked, timeout, auth, unreachable, searchingHtml, failedHtml }));
})();""")
        self.assertTrue(out["detected"]["ok"])
        self.assertEqual(out["detected"]["status"], "detected")
        self.assertTrue(out["detected"]["otherAccount"])
        self.assertEqual(out["blocked"]["status"], "blocked")
        self.assertEqual(out["timeout"]["status"], "timeout")
        self.assertEqual(out["auth"]["status"], "auth_required")
        self.assertEqual(out["unreachable"]["status"], "unreachable")
        self.assertIn("Looking for Orchestrator", out["searchingHtml"])
        self.assertNotIn("Install Orchestrator", out["searchingHtml"])
        self.assertIn("Try again", out["failedHtml"])
        self.assertIn("blocked access", out["failedHtml"])
        self.assertLess(out["failedHtml"].index("<summary>Install Orchestrator</summary>"), out["failedHtml"].index("<summary>Connect a Mac that already has it</summary>"))

    def test_account_text_boxes_name_their_type_so_the_app_styles_them(self):
        source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "account.js").read_text()
        untyped = [tag for tag in re.findall(r"<input\b[^\n]*", source) if 'type="' not in tag]
        self.assertEqual(untyped, [])  # style.css styles input[type=text]; without the type the browser's own look shows

    def test_an_unreachable_computer_names_its_host_in_a_wrapping_address(self):
        endpoint = "https://very-long-generated-name-for-a-quick-tunnel.trycloudflare.com/x?token=secret"
        result = self.run_account_script(f"""
const html = globalThis.Account.renderMachines([], {{troubleshoot: {{error: "Load failed", endpoint: "{endpoint}", machine: {{id: "m1", name: "Mac"}}}}}});
process.stdout.write(JSON.stringify({{html}}));""")
        self.assertIn('<code class="account-address" title="', result["html"])
        self.assertIn(">very-long-generated-name-for-a-quick-tunnel.trycloudflare.com</code>", result["html"])  # the host, not the token
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".account-card code.account-address { white-space: normal; overflow-wrap: anywhere; }", css)
        self.assertIn(".account-card .account-install-command code { white-space: normal; overflow-wrap: anywhere; }", css)

    def test_machines_and_computers_share_one_menu_entry(self):
        source = """
const entries = globalThis.ConfigurationPages.groups().flatMap((g) => g.entries);
const menu = globalThis.ConfigurationPages.renderMenu();
process.stdout.write(JSON.stringify({ids: entries.map((e) => e.id), menu}));"""
        local = self.run_account_script(source)
        hosted = self.run_account_script(source, preload='globalThis.location = {origin: "https://swift-orch-web-20260923.web.app", search: ""};')
        for result in (local, hosted):
            self.assertIn("fleet", result["ids"])
            self.assertNotIn("computers", result["ids"])
            self.assertIn("Computers", result["menu"])
            self.assertNotIn("Your computers</span>", result["menu"])

    def test_the_hosted_app_can_be_installed_and_receive_push(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        html = (static / "index.html").read_text()
        manifest = json.loads((static / "manifest.webmanifest").read_text())
        self.assertIn('rel="manifest"', html)
        self.assertIn('rel="apple-touch-icon"', html)
        self.assertIn("firebase-messaging-compat.js", html)
        self.assertEqual(manifest["display"], "standalone")  # iOS only allows web push for home-screen apps
        for icon in manifest["icons"]:
            self.assertTrue((static / icon["src"]).is_file(), icon["src"])
        worker = (static / "firebase-messaging-sw.js").read_text()
        self.assertIn("onBackgroundMessage", worker)
        self.assertIn("tag: data.tag", worker)  # replaces the open tab's alert for the same event
        self.assertLess(worker.index('addEventListener("notificationclick"'), worker.index("importScripts("))
        js = (static / "app.js").read_text()
        self.assertIn('serviceWorker.register("firebase-messaging-sw.js")', js)
        self.assertIn("disablePush()", js[js.index("async function signOut"):][:400])  # signing out stops alerts
        follow = js[js.index("function followAlertLink"):][:900]
        self.assertIn('params.get("machine")', follow)
        self.assertLess(js.index("function followAlertLink"), js.index("refreshState().then(async () => { if (!signingIn) { await completePendingReturns(); route(); } });"))

    def test_computers_behind_the_page_are_flagged(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const mk = (api, reachable = true) => ({id: "m", name: "Mac", version: "0.0.9", api_version: api, reachable, online: true, last_seen: 100});
process.stdout.write(JSON.stringify({
  old: A.renderMachines([mk(1)], {email: "a@x.com", now: 160}),
  none: A.renderMachines([mk(undefined)], {email: "a@x.com", now: 160}),
  current: A.renderMachines([mk(A.REQUIRED_RUNNER_API)], {email: "a@x.com", now: 160}),
  newer: A.outdated(A.REQUIRED_RUNNER_API + 1),
}));""")
        self.assertIn("older Orchestrator (0.0.9)", result["old"])
        self.assertIn("pipx install --force", result["old"])
        self.assertIn("@web-ui", result["old"])
        self.assertIn("older Orchestrator", result["none"])  # a computer that never reported one is older than any that does
        self.assertNotIn("older Orchestrator", result["current"])
        self.assertFalse(result["newer"])

    def test_app_installs_offer_update_and_show_its_progress(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const mk = (extra) => ({id: "m1", name: "Closet mini", version: "0.2.0", api_version: A.REQUIRED_RUNNER_API, reachable: true,
                        online: true, last_seen: 100, ...extra});
process.stdout.write(JSON.stringify({
  app: A.renderMachines([mk({updatable: true})], {email: "a@x.com", now: 160}),
  pipx: A.renderMachines([mk({updatable: false})], {email: "a@x.com", now: 160}),
  waiting: A.renderMachines([mk({updatable: true, update_state: "waiting_for_work"})], {email: "a@x.com", now: 160}),
  offline: A.renderMachines([mk({updatable: true, online: false, reachable: false})], {email: "a@x.com", now: 1000}),
  oldApp: A.renderMachines([mk({updatable: true, api_version: 1})], {email: "a@x.com", now: 160}),
  hostile: A.renderMachines([mk({updatable: true, update_state: "<img src=x>"})], {email: "a@x.com", now: 160}),
  added: A.renderComputerDetails(mk({added_with_command: true}), 160),
}));""")
        self.assertIn('data-account-action="update"', result["app"])
        self.assertNotIn('data-account-action="update"', result["pipx"])
        self.assertNotIn('data-account-action="update"', result["waiting"])
        self.assertIn("installs when the current work finishes", result["waiting"])
        self.assertNotIn('data-account-action="update"', result["offline"])
        self.assertIn("Choose Update", result["oldApp"])
        self.assertNotIn("<img", result["hostile"])
        self.assertIn("With a command", result["added"])

    def test_readiness_warnings_show_their_fixes_and_match_the_mac(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const mk = (readiness) => ({id: "m1", name: "Closet mini", api_version: A.REQUIRED_RUNNER_API, reachable: true, online: true,
                            last_seen: 100, readiness});
process.stdout.write(JSON.stringify({
  two: A.renderMachines([mk({auto_login: "off", power_restart: "off", sleep: "ok"})], {email: "a@x.com", now: 160}),
  twoDialog: A.renderReadiness(mk({auto_login: "off", power_restart: "off", sleep: "ok"})),
  none: A.renderMachines([mk({auto_login: "ok", power_restart: "unknown"})], {email: "a@x.com", now: 160}),
  keys: Object.keys(A.READINESS_FIXES),
}));""")
        self.assertIn('data-account-action="show-readiness"', result["two"])  # in the menu, not on the card
        self.assertNotIn("sudo pmset", result["two"])
        self.assertIn("2 settings need changing", result["twoDialog"])
        self.assertIn("<code>sudo pmset -a autorestart 1</code>", result["twoDialog"])
        self.assertNotIn("show-readiness", result["none"])
        from orchestrator import mac_readiness
        self.assertEqual(sorted(result["keys"]), sorted(f"{check}:{state}" for check, state in mac_readiness.FIXES))

    def test_add_a_mac_stays_hidden_until_releases_are_published_with_it(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        result = self.run_account_script("""
const A = globalThis.Account;
process.stdout.write(JSON.stringify({
  released: A.MAC_APP_RELEASED,
  hidden: A.renderMachines([], {email: "a@x.com", now: 1}),
  shown: A.renderMachines([], {email: "a@x.com", now: 1, macAppReleased: true}),
}));""")
        published = (static / "install-mac.sh").exists() and (static / "releases" / "macos.json").exists()
        self.assertEqual(result["released"], published)  # turn Add a Mac on only together with what it points at
        self.assertNotIn('data-account-form="enroll"', result["hidden"])
        self.assertIn('data-account-form="enroll"', result["shown"])

    def test_enroll_command_quotes_what_people_type(self):
        result = self.run_account_script("""
const A = globalThis.Account;
process.stdout.write(JSON.stringify({
  url: A.enrollCommand("enroll_abc-_1", "git@github.com:me/app.git", "https://host.example"),
  folder: A.enrollCommand("enroll_abc", "~/My Projects/it's here; rm -rf ~", "https://host.example"),
  empty: A.enrollCommand("enroll_abc", "", "https://host.example"),
  live: A.renderEnroll("cmd <b>", 125),
  expired: A.renderEnroll("cmd", 0),
}));""")
        self.assertEqual(result["url"], "curl -fsSL https://host.example/install-mac.sh | sh -s -- --token enroll_abc-_1 --project git@github.com:me/app.git")
        self.assertTrue(result["folder"].endswith("""--project '~/My Projects/it'"'"'s here; rm -rf ~'"""))
        self.assertIn("--project PROJECT", result["empty"])
        self.assertIn("3 more minutes", result["live"])
        self.assertIn("cmd &lt;b&gt;", result["live"])
        self.assertIn("expired", result["expired"])
        self.assertNotIn("cmd", result["expired"])

    def test_provider_sign_in_is_offered_only_where_firebase_allows_it(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const at = (href) => { const u = new URL(href); return {origin: u.origin, hostname: u.hostname}; };
process.stdout.write(JSON.stringify([
  "https://swift-orch-web-20260923.web.app/", "https://swift-orch-web-20260923.firebaseapp.com/#/",
  "http://localhost:8765/", "http://127.0.0.1:8765/", "https://some-words-here.trycloudflare.com/",
].map((href) => A.providerSignInWorks(at(href)))));""")
        self.assertEqual(result, [True, True, True, False, False])
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        gate = js[js.index("function showSignInGate"):][:4000]
        self.assertIn("Account.providerSignInWorks()", gate)
        self.assertIn(">Sign in</a>", gate)
        self.assertIn('class="sso-buttons" ${providers ? "" : "hidden"}', gate)
        self.assertIn('err.code === "auth/unauthorized-domain"', js)  # explained, not Firebase's raw message

    def test_computers_screen_separates_empty_failed_offline_and_migrates_legacy_idea(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const store = (init = {}) => {
  const m = {...init};
  return {getItem: (k) => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = String(v); }, removeItem: (k) => { delete m[k]; }, _dump: () => m};
};
const legacyStore = store({orchestrator_idea: JSON.stringify({pitch: "  A word game <script>x</script>  ", name: "Word Duel"})});
const migrated = A.migratePendingIdea(legacyStore);
const legacyExisting = store({orchestrator_idea: JSON.stringify({existing: true})});
const migratedExisting = A.migratePendingIdea(legacyExisting);
process.stdout.write(JSON.stringify({
  empty: A.renderMachines([], {email: "a@x.com", now: 1}),
  failed: A.renderMachines(null, {email: "a@x.com", now: 1, message: "Control plane unreachable", loadError: true}),
  offline: A.renderMachines([{id: "m1", name: "Studio Mac", online: false, reachable: false, last_seen: 1, api_version: A.REQUIRED_RUNNER_API}], {email: "a@x.com", now: 1}),
  online: A.renderMachines([{id: "m2", name: "Mac", online: true, reachable: true, last_seen: 1, api_version: A.REQUIRED_RUNNER_API}], {email: "a@x.com", now: 1}),
  migrated,
  legacyGone: legacyStore.getItem("orchestrator_idea"),
  migratedExisting,
  legacyExistingGone: legacyExisting.getItem("orchestrator_idea"),
}));""")
        self.assertNotIn('data-account-form="idea"', result["empty"])
        self.assertNotIn("What do you want to build?", result["empty"])
        self.assertIn("Connect a computer", result["empty"])
        self.assertNotIn("Advanced: command-line installation", result["empty"])
        self.assertIn("Couldn't load your computers", result["failed"])
        self.assertIn("Control plane unreachable", result["failed"])
        self.assertIn('data-account-action="refresh"', result["failed"])
        self.assertNotIn("Set up where it runs", result["failed"])
        self.assertIn("Your computers", result["offline"])
        self.assertIn("is-offline", result["offline"])
        self.assertIn("Offline", result["offline"])
        self.assertIn("Your computers", result["online"])
        self.assertEqual(result["migrated"]["intent"]["mode"], "create")
        self.assertEqual(result["migrated"]["intent"]["originalRequest"], "A word game <script>x</script>")
        self.assertEqual(result["migrated"]["intent"]["targetProjectName"], "Word Duel")
        self.assertIsNone(result["legacyGone"])
        self.assertEqual(result["migratedExisting"]["intent"]["mode"], "import")
        self.assertIsNone(result["legacyExistingGone"])

    def test_render_snapshot_and_offline_view_actions(self):
        result = self.run_account_script("""
const A = globalThis.Account;
const snapshot = {
  machine_id: "m_123",
  machine_name: "<Leemos Mac>",
  synced_at: 100,
  metadata: {os: "macOS 15.1", version: "0.2.0"},
  projects: [
    {name: "<DemoApp>", root: "/Users/dev/<app>", jobs_count: 2, latest_job: {job_id: "j1", title: "<Fix auth>", status: "completed"}}
  ],
  recent_jobs: [
    {job_id: "j1", project: "DemoApp", title: "<Fix auth>", type: "bug", status: "completed", summary: "Fixed login <token>",
     tasks: [{title: "Write <test>", status: "done"}, {title: "Deploy", status: "planned"}]}
  ]
};
const machines = [
  {id: "m_offline", name: "Offline Mac", reachable: false, online: false, has_snapshot: true, snapshot_synced_at: 100},
  {id: "m_online", name: "Online Mac", reachable: true, online: true, has_snapshot: true, snapshot_synced_at: 100},
  {id: "m_plain", name: "Plain Mac", reachable: false, online: false, has_snapshot: false}
];
process.stdout.write(JSON.stringify({
  rendered: A.renderSnapshot(snapshot, {now: 160}),
  many: A.renderSnapshot({...snapshot, projects: Array.from({length: 10}, (_, i) => ({name: `Project ${i + 1}`, jobs_count: 0}))}, {now: 160}),
  empty: A.renderSnapshot(null),
  machines: A.renderMachines(machines, {now: 160, email: "u@x.com"}),
}));""")
        # Snapshot rendering checks
        rendered = result["rendered"]
        self.assertIn("&lt;Leemos Mac&gt;", rendered)
        self.assertIn("Saved snapshot", rendered)
        self.assertIn("macOS 15.1 · Orchestrator 0.2.0", rendered)
        self.assertIn("&lt;DemoApp&gt;", rendered)
        self.assertIn("/Users/dev/&lt;app&gt;", rendered)
        self.assertIn("&lt;Fix auth&gt;", rendered)
        self.assertIn("Fixed login &lt;token&gt;", rendered)
        self.assertIn("Write &lt;test&gt;", rendered)
        self.assertIn('data-account-action="back-machines"', rendered)
        self.assertIn('data-account-action="open" data-id="m_123"', rendered)
        self.assertEqual(rendered.count('data-account-action="open"'), 1)
        self.assertEqual(rendered.count('data-account-action="back-machines"'), 1)
        self.assertIn('<h1 class="account-title">&lt;Leemos Mac&gt;</h1>', rendered)
        self.assertIn("Show 5 more", result["many"])
        for i in range(1, 11):
            self.assertIn(f"Project {i}</", result["many"])
        self.assertLess(rendered.index('data-account-action="open"'), rendered.index("Projects ("))
        self.assertEqual(result["empty"], "")

        # One Open per computer: an offline one with a snapshot opens the snapshot, so there's no separate button for it
        mac_html = result["machines"]
        self.assertNotIn("view-snapshot", mac_html)
        self.assertNotIn("View offline snapshot", mac_html)
        # Offline with a snapshot: its one main action opens the saved work, labelled as such; without one there is none.
        self.assertEqual(mac_html.count('data-account-action="open"'), 2)
        self.assertIn(">View saved work<", mac_html)
        self.assertEqual(mac_html.count('class="btn small primary"'), 2)
        self.assertIn("read-only and may be out of date", mac_html)
        self.assertIn("if (!machine.reachable && machine.has_snapshot", js :=(PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text())

        # App.js wiring checks
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('async function showSnapshotScreen(machineId, machine)', js)
        self.assertIn('cpApi("machine/snapshot"', js)
        self.assertIn('Account.renderSnapshot(snapshot, headerProfileInfo())', js)
        self.assertIn('machine.has_snapshot', js)

    def test_new_project_form_starts_from_a_pending_draft_without_overwriting_a_draft(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        page = js[js.index('pages["new-project"]'):][:5000]
        self.assertIn('query.get("pitch")', page)
        self.assertIn("loadPendingDraft", page)
        arrive = page[page.index("if (!data.draft) {"):page.index("} else if (current === ideaAnswers.pitch)")]
        self.assertIn("await npSave(draft)", arrive)  # saved as the draft on arrival, not only on Next
        self.assertIn("forgetIdea()", arrive)
        self.assertIn("You were already starting", page)  # a different draft in progress: ask, don't drop the idea
        choice = page[page.index("const wireIdeaChoice"):][:600]
        self.assertLess(choice.index("new-project/discard"), choice.index("npSave({ answers: ideaAnswers"))
        self.assertEqual(js.count("wireIdeaChoice();"), 1)  # single-page create form shows and wires the choice
        enter = js[js.index("async function enterMachine"):][:2200]
        self.assertLess(enter.index("loadPendingDraft"), enter.index("await unlockWith"))  # routed before the page renders

    def test_projectless_setup_uses_unified_create_composer_and_allows_codebase_import(self):
        composer_script = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "create-composer.js"
        script = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "setup.js"
        source = """
globalThis.window = globalThis;
require(process.argv[1]);
require(process.argv[2]);
const esc = (v) => String(v).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const api = async (path) => path === "bootstrap" ? {selected_root: ""} : {stack: "Python", inferred: {project_name: "App"}};
(async () => {
  const fresh = await window.DesktopSetup.render({api, esc, root: "", onReady: () => {}});
  const folder = await window.DesktopSetup.render({api, esc, root: "/tmp/app", onReady: () => {}});
  const C = globalThis.CreateComposer;
  const capsDisconnected = C.capabilities({connected: false, project: null});
  const capsConnectedNoProj = C.capabilities({connected: true, project: null});
  const capsActive = C.capabilities({connected: true, project: {root: "/tmp/app", name: "App"}, features: [{id: "f1"}], testCases: [{id: "t1"}]});
  const targetActive = C.defaultTarget({connected: true, project: {root: "/tmp/app", name: "App"}, projects: [{root: "/tmp/a"}, {root: "/tmp/b"}]});
  const targetMulti = C.defaultTarget({connected: true, project: null, projects: [{root: "/tmp/a", name: "A"}, {root: "/tmp/b", name: "B"}]});
  const targetFirst = C.defaultTarget({connected: true, project: null, projects: []});
  process.stdout.write(JSON.stringify({
    fresh: fresh.title + fresh.html,
    folder: folder.title + folder.html,
    capsDisconnected,
    capsConnectedNoProj,
    capsActive,
    targetActive,
    targetMulti,
    targetFirst,
  }));
})();"""
        result = subprocess.run(["node", "--require", HTML_JS, "-e", source, str(composer_script), str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = json.loads(result.stdout)
        self.assertIn('id="desktop-create-form"', pages["fresh"])
        self.assertIn('class="nj-hero"', pages["fresh"])
        self.assertIn('id="nj-request-box"', pages["fresh"])
        self.assertLess(pages["fresh"].index('id="desktop-create-form"'), pages["fresh"].index('id="desktop-folder"'))
        self.assertNotIn('id="desktop-create-form"', pages["folder"])
        self.assertIn("Set up your project", pages["folder"])
        self.assertIn('id="desktop-setup-error"', pages["folder"])
        self.assertLess(pages["folder"].index('id="desktop-setup-error"'), pages["folder"].index('id="desktop-apply"'))
        self.assertIn('class="fold advanced-settings"', pages["folder"])
        self.assertFalse(pages["capsDisconnected"]["canInterpret"])
        self.assertFalse(pages["capsDisconnected"]["canCreateProject"])
        self.assertTrue(pages["capsConnectedNoProj"]["canCreateProject"])
        self.assertTrue(pages["capsConnectedNoProj"]["canImportCodebase"])
        self.assertFalse(pages["capsConnectedNoProj"]["canPickLogs"])
        self.assertTrue(pages["capsActive"]["canInterpret"])
        self.assertTrue(pages["capsActive"]["canPickFeatures"])
        self.assertTrue(pages["capsActive"]["canPickLogs"])
        self.assertEqual(pages["targetActive"]["mode"], "active")
        self.assertEqual(pages["targetActive"]["targetProjectRoot"], "/tmp/app")
        self.assertEqual(pages["targetMulti"]["mode"], "existing")
        self.assertEqual(pages["targetFirst"]["mode"], "create")
        script_code = script.read_text()
        self.assertIn('window.scrollTo({ top: 0, behavior: "smooth" })', script_code)
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn('.desktop-setup, .desktop-idea { max-width: 720px; }', css)
        self.assertIn('.setup-detected-summary', css)

    def test_unified_creation_draft_scoping_migration_and_production_wiring(self):
        composer_script = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "create-composer.js"
        source = """
globalThis.window = globalThis;
require(process.argv[1]);
const C = globalThis.CreateComposer;
const store = (init = {}) => {
  const m = {...init};
  return {getItem: (k) => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = String(v); }, removeItem: (k) => { delete m[k]; }};
};
// 1. Non-destructive legacy migration when a unified draft already exists
const conflictStore = store({
  orchestrator_idea: JSON.stringify({pitch: "Legacy pitch", name: "Legacy"}),
  orchestrator_create_draft: JSON.stringify({draftId: "d1", intent: {mode: "create", originalRequest: "Newer"}, v: {summary: "Newer"}, at: Date.now()}),
});
const conflictMigrated = C.migrateLegacyIdea(conflictStore);
const legacyPreserved = JSON.parse(conflictStore.getItem("orchestrator_idea"));

// 2. Target scoping prevents resuming a draft on the wrong computer or wrong project
const scopedDraft = {intent: {mode: "existing", targetMachineId: "mac-1", targetProjectRoot: "/Users/me/projA", originalRequest: "Add auth"}};
const rightBoth = C.matchesTarget(scopedDraft, {machineId: "mac-1", projectRoot: "/Users/me/projA"});
const wrongMachine = C.matchesTarget(scopedDraft, {machineId: "mac-2", projectRoot: "/Users/me/projA"});
const wrongProject = C.matchesTarget(scopedDraft, {machineId: "mac-1", projectRoot: "/Users/me/projB"});
const unscopedOk = C.matchesTarget({intent: {mode: "create", originalRequest: "Build app"}}, {machineId: "mac-2", projectRoot: "/Users/me/projB"});

process.stdout.write(JSON.stringify({
  conflictMigrated,
  legacyPreserved,
  rightBoth,
  wrongMachine,
  wrongProject,
  unscopedOk,
}));"""
        result = subprocess.run(["node", "--require", HTML_JS, "-e", source, str(composer_script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["conflictMigrated"])
        self.assertEqual(out["legacyPreserved"]["pitch"], "Legacy pitch")
        self.assertTrue(out["rightBoth"])
        self.assertFalse(out["wrongMachine"])
        self.assertFalse(out["wrongProject"])
        self.assertTrue(out["unscopedOk"])

        # 3. Production wiring in app.js, setup.js, and server.py
        app_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        pages_new = app_js[app_js.index("pages.new = async"):app_js.index("const FEATURE_STATUS")]
        self.assertIn("renderHeroShell(", pages_new)
        self.assertIn("capabilities?.", pages_new)
        self.assertIn('query.get("resume_draft") === "1"', pages_new)
        self.assertIn("onSuccess: dropDraft", pages_new)
        self.assertNotIn("dropDraft();  // it's being sent now", pages_new)
        self.assertIn("pitch: durableContext.slice(0, 600)", app_js)
        setup_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "setup.js").read_text()
        self.assertIn('<details class="fold">', setup_js)
        self.assertIn("resumeCreate: hasRequest", setup_js)
        server_py = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn('"idempotency_key"', server_py)
        self.assertIn("_idempotent_runs", server_py)
        self.assertIn("_idempotent_projects", server_py)

    def test_the_pages_required_version_is_what_this_runner_provides(self):
        # Bump both together: the page asks for exactly what the runner in this repo reports.
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "account.js").read_text()
        import re
        required = int(re.search(r"REQUIRED_RUNNER_API = (\d+);", js).group(1))
        self.assertEqual(required, ui.account.API_VERSION)

    def test_app_loads_account_before_app(self):
        html = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html").read_text()
        self.assertLess(html.index('src="account.js"'), html.index('src="app.js"'))
        hosted = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "account.js").read_text()
        for origin in ui.HOSTED_ORIGINS:  # the page and the server agree on where the hosted app lives
            self.assertIn(origin, hosted)


class ConfigurationPagesUiTests(unittest.TestCase):
    def run_configuration_script(self, source: str):
        helper = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "configuration.js"
        result = subprocess.run(
            ["node", "--require", HTML_JS, "-e", f"require(process.argv[1]);\n{source}", str(helper)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_add_an_ai_page_shows_steps_only_for_what_is_missing(self):
        result = self.run_configuration_script("""
const P = globalThis.ConfigurationPages;
const ai = {checked: "October 2026", any_ready: false, plugins: [{name: "Playwright MCP", why: "Drive <web> apps"}], providers: [
  {id: "opencode", name: "OpenCode", cost_label: "Free", what: "Free models", install: "curl -fsSL https://opencode.ai/install | bash",
   install_alt: "brew install opencode", sign_in: "Nothing to sign in to", link: "https://opencode.ai/docs", installed: false, ready: false},
  {id: "codex", name: "Codex <OpenAI>", cost_label: "Subscription", what: "Plans", install: "x", install_alt: "", sign_in: "Run codex once",
   link: "https://developers.openai.com/codex/cli", key: "openai_api_key", installed: true, ready: false},
  {id: "claude", name: "Claude Code", cost_label: "Subscription", what: "Plans", install: "y", install_alt: "", sign_in: "z",
   link: "https://docs.claude.com", installed: true, ready: true},
]};
const page = P.render("ai", {ai, keys: [{id: "openai_api_key", label: "Codex / OpenAI", saved: false, env: false}]});
const member = P.render("ai", {ai});  // members' config carries no keys
process.stdout.write(JSON.stringify({title: page.title, sub: page.sub, html: page.html, member: member.html, entry: P.resolve("ai", "member")?.route || null}));
""")
        html = result["html"]
        self.assertEqual(result["title"], "AI providers & models")
        self.assertIn("Install and connect an AI tool", result["sub"])
        self.assertIn('data-free-ai', html)
        self.assertNotIn('data-ai-install="opencode"', html)
        installed = html[html.index('<h2>Available to connect</h2>'):html.index('<h2>Not installed</h2>')]
        not_installed = html[html.index('<h2>Not installed</h2>'):html.index('id="team-models"')]
        self.assertIn('data-provider="codex"', installed)
        self.assertIn("Needs sign-in", installed)
        self.assertNotIn("Install here", installed)  # already installed: only the sign-in step
        self.assertIn('data-provider="opencode"', not_installed)
        codex = installed[installed.index('data-provider="codex"'):]
        self.assertIn('data-config-action="key-set" data-id="openai_api_key"', codex)  # the key lives with its service
        self.assertNotIn('id="api-keys"', html)  # no separate keys card when every key has its service
        self.assertNotIn("key-set", result["member"])
        self.assertNotIn('id="api-keys"', result["member"])
        claude = html[html.index('data-provider="claude"'):]
        self.assertIn("Ready", claude)
        self.assertNotIn("Run", claude.split("</section>")[0])
        self.assertIn("Codex &lt;OpenAI&gt;", html)
        self.assertIn("Drive &lt;web&gt; apps", html)
        self.assertEqual(result["entry"], "#/config/ai")  # members can use it too

    def test_ai_settings_visible_opencode_providers_dedup_keys_and_distinguish_ready(self):
        result = self.run_configuration_script("""
const P = globalThis.ConfigurationPages;
const ai = {
  checked: "October 2026",
  any_ready: true,
  providers: [
    {id: "opencode", name: "OpenCode", cost_label: "Free", what: "Free models", sign_in: "Ready",
     link: "https://opencode.ai/docs", installed: true, ready: true},
  ],
  opencode_providers: [
    {id: "opencode-zen", name: "OpenCode Zen", subtitle: "Included", connected: true, ready: true},
    {id: "openrouter", name: "OpenRouter", subtitle: "Free tier", setting_key: "openrouter_api_key", connected: true, ready: false},
    {id: "groq", name: "Groq", subtitle: "Free tier", setting_key: "groq_api_key", connected: false, ready: false},
    {id: "google", name: "Google Gemini", subtitle: "Free tier", connected: false, ready: false},
    {id: "github-copilot", name: "GitHub Copilot", subtitle: "Free tier available", connected: true, ready: true, detected_in_opencode: true},
  ],
  plugins: [],
};
const page = P.render("ai", {
  viewer: {role: "owner"},
  ai,
  keys: [
    {id: "openrouter_api_key", label: "OpenRouter", saved: true, env: false},
    {id: "groq_api_key", label: "Groq", saved: false, env: false},
  ],
});
process.stdout.write(JSON.stringify({html: page.html}));
""")
        html = result["html"]
        self.assertNotIn('id="api-keys"', html)
        self.assertIn("Providers via OpenCode", html)
        self.assertLess(html.index('</details>'), html.index('data-opencode-provider="openrouter"'))
        self.assertLess(html.index('data-opencode-provider="openrouter"'), html.index('<h2>Available to connect'))
        self.assertNotIn("Groq", html)
        self.assertIn('data-opencode-disconnect="openrouter"', html)
        self.assertNotIn("Not connected", html)
        self.assertNotIn("Tools and providers set up", html)
        self.assertIn("Connected on this computer", html)
        self.assertIn("Included with OpenCode", html)
        self.assertIn('No models ready yet', html)
        self.assertIn('class="pill done">Ready</span>', html)
        self.assertNotIn("data-free-only-toggle", html)
        self.assertNotIn('id="free-only"', html)
        self.assertNotIn("Manage execution settings", html)
        self.assertNotIn('data-config-action="free-only-toggle"', html)

        # Keep providers discoverable before the prerequisite is installed.
        hidden_res = self.run_configuration_script("""
const P = globalThis.ConfigurationPages;
const page = P.render("ai", {
  viewer: {role: "owner"},
  ai: {
    providers: [{id: "opencode", name: "OpenCode", cost_label: "Free", what: "Free models", sign_in: "Ready",
      link: "https://opencode.ai/docs", installed: false, ready: false}],
    opencode_providers: [{id: "openrouter", name: "OpenRouter", subtitle: "Free tier", connected: false}],
    plugins: [],
  },
});
process.stdout.write(JSON.stringify({html: page.html}));
""")
        self.assertIn('data-opencode-provider="openrouter"', hidden_res["html"])
        self.assertIn("Needs OpenCode", hidden_res["html"])
        self.assertNotIn("data-opencode-connect=", hidden_res["html"])

    def test_stale_model_inventory_retries_after_refresh_failure(self):
        rendered = self.run_configuration_script("""
const P = globalThis.ConfigurationPages;
const ownerHtml = P.render("ai", {viewer: {role: "owner"}, ai: {providers: []}}).html;
const memberHtml = P.render("ai", {viewer: {role: "member"}, ai: {providers: []}}).html;
process.stdout.write(JSON.stringify({ownerHtml, memberHtml}));
""")
        self.assertNotIn("ai-models-refresh", rendered["ownerHtml"])
        self.assertNotIn("ai-refresh-models", rendered["ownerHtml"])
        self.assertNotIn("Refresh models", rendered["ownerHtml"])
        self.assertNotIn("Model lists last refreshed", rendered["ownerHtml"])
        self.assertIn('id="ai-models-error" role="alert" hidden', rendered["ownerHtml"])
        self.assertNotIn("ai-models-error", rendered["memberHtml"])

        result = self.run_configuration_script("""
const source = require('fs').readFileSync(require('path').join(require('path').dirname(process.argv[1]),'app.js'),'utf8');
const start = source.indexOf('const modelsError = $("#ai-models-error")');
const code = source.slice(start, source.indexOf('const refreshButton = $("#ai-refresh-machines")', start));
let calls = 0, routes = 0, toasts = [];
const modelsError = {isConnected: true, hidden: true, innerHTML: ""};
const $ = id => id === '#ai-models-error' ? modelsError : null;
const esc = globalThis.Html.escape;
const config = {ai: {models_synced: Date.now()/1000}};
let nextReply = () => { throw Error("Provider offline."); };
const api = async () => { calls++; return nextReply(); };
const waitForTask = async x => x, route = async () => { routes++; }, toast = (m, bad) => toasts.push([m, Boolean(bad)]);

// 1. Fresh model inventory does not trigger an automatic refresh.
eval(code);
const freshCalls = calls, freshHidden = modelsError.hidden;

// 2. Stale inventory refreshes automatically; thrown errors unhide #ai-models-error without re-routing.
config.ai.models_synced -= 2 * 86400;
eval(code);
setImmediate(async () => {
  const thrownHidden = modelsError.hidden, thrownHtml = modelsError.innerHTML, thrownRoutes = routes;

  // 3. Explicit {ok: false, message} response shows the failure message inline.
  modelsError.hidden = true; modelsError.innerHTML = "";
  nextReply = () => ({ok: false, message: "OpenRouter timed out."});
  eval(code);
  await new Promise(r => setImmediate(r));
  const notOkHidden = modelsError.hidden, notOkHtml = modelsError.innerHTML, notOkRoutes = routes;

  // 4. Successful refresh clears any error, surfaces partial provider errors, and re-routes.
  nextReply = () => ({ok: true, details: ["OpenCode unavailable"]});
  eval(code);
  await new Promise(r => setImmediate(r));
  process.stdout.write(JSON.stringify({
    freshCalls, freshHidden,
    thrownHidden, thrownHtml, thrownRoutes,
    notOkHidden, notOkHtml, notOkRoutes,
    finalHidden: modelsError.hidden, finalHtml: modelsError.innerHTML,
    calls, routes, toasts,
  }));
});
""")
        self.assertEqual((result["freshCalls"], result["freshHidden"]), (0, True))
        self.assertFalse(result["thrownHidden"])
        self.assertIn("Couldn't refresh model lists", result["thrownHtml"])
        self.assertIn("Provider offline. Showing the last available model list.", result["thrownHtml"])
        self.assertEqual(result["thrownRoutes"], 0)
        self.assertFalse(result["notOkHidden"])
        self.assertIn("OpenRouter timed out.", result["notOkHtml"])
        self.assertEqual(result["notOkRoutes"], 0)
        self.assertTrue(result["finalHidden"])
        self.assertEqual(result["finalHtml"], "")
        self.assertEqual((result["calls"], result["routes"]), (3, 1))
        self.assertEqual(result["toasts"], [["OpenCode unavailable", True]])

    def test_provider_inventory_respects_free_mode_limits_and_permissions(self):
        result = self.run_configuration_script("""
const ai = {providers: [{id:"opencode", name:"OpenCode", installed:true, ready:true, cli:"opencode", yolo_supported:true, auto_approve:true}],
  opencode_providers: [
    {id:"openrouter",name:"OpenRouter",connected:true,ready:true,verified_free:true,source:"env"},
    {id:"google",name:"Google Gemini",connected:true,ready:true,shared_with:["gemini"],out_of_usage:true},
    {id:"github-copilot",name:"GitHub Copilot",connected:false,auth_type:"device_code"}],
  models:{opencode:[{id:"free",connection:"openrouter",free:true},{id:"paid",connection:"openrouter",free:false},
    {id:"limited",connection:"google",free:true},{id:"blocked",connection:"openrouter",free:true,usable:false}]}};
const render = (role, free_only) => ConfigurationPages.render("ai",{ai,viewer:{role},free_only}).html;
process.stdout.write(JSON.stringify([render("owner", true), render("member", false)]));
""")
        owner, member = result
        self.assertIn("4 models · 1 free to use", owner)
        tool = owner.split('data-provider="opencode"', 1)[1]
        self.assertNotIn("data-yolo-cli", tool.split("</summary>", 1)[0])
        self.assertIn("Advanced settings", tool)
        self.assertIn('data-yolo-cli="opencode" checked', tool)
        self.assertIn("Auto-approve commands", tool)
        self.assertNotIn("data-yolo-cli", member)
        self.assertIn("4 models · 2 you can use", member)
        self.assertIn("Limit reached", owner)
        self.assertIn("Excluded from free-only jobs", owner)
        self.assertIn('data-opencode-shared="1"', owner)
        self.assertNotIn('data-opencode-disconnect="openrouter"', owner)
        self.assertNotIn('data-opencode-connect=', member)
        self.assertNotIn('data-opencode-disconnect=', member)

    def test_ai_setup_is_a_collapsible_tool_list_with_local_install_and_fleet_status(self):
        result = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('ai', {
  viewer: {role: 'owner'}, keys: [], machines: [{name: 'Build Mac', mode: 'ssh', enabled: true}],
  ai: {checked: 'today', providers: [
    {id: 'claude', name: 'Claude Code', cost_label: 'Subscription', what: 'Use Claude', installed: true, ready: true, link: 'https://example.com', sign_in: 'Sign in'},
    {id: 'codex', name: 'Codex', cost_label: 'Subscription', what: 'Use Codex', installed: true, ready: false, link: 'https://example.com', sign_in: 'Sign in'},
    {id: 'opencode', name: 'OpenCode', cost_label: 'Free', what: 'Use OpenCode', installed: false, ready: false, install: 'fixed command', link: 'https://example.com', sign_in: 'Ready'},
  ], plugins: []},
});
process.stdout.write(JSON.stringify({title: page.title, html: page.html}));
""")
        html = result["html"]
        self.assertEqual(result["title"], "AI providers & models")
        self.assertIn('<span class="pill done">Ready</span>', html)
        self.assertIn("Needs sign-in", html)
        self.assertIn("Not installed", html)
        self.assertIn('data-free-ai', html)
        self.assertNotIn('data-ai-install="opencode"', html)
        self.assertIn('id="ai-secondary-computers"', html)
        self.assertIn("Build Mac", html)
        self.assertNotIn("Run the install commands in Terminal", html)

    def test_ai_tool_status_failure_is_not_presented_as_an_empty_inventory(self):
        result = self.run_configuration_script("const page = globalThis.ConfigurationPages.render('ai', {ai: null}); process.stdout.write(JSON.stringify(page.html));")
        self.assertIn("Couldn't check the AI tools on this computer", result)
        self.assertNotIn("No AI tools installed", result)

    def test_save_model_team_starts_disabled_and_not_installed_has_extra_spacing(self):
        result = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('ai', {
  ai: {
    providers: [
      {id: 'claude', name: 'Claude Code', installed: true, ready: true, cost_label: 'Subscription', link: 'https://example.com'},
      {id: 'opencode', name: 'OpenCode', installed: false, ready: false, cost_label: 'Free', link: 'https://example.com'}
    ]
  }
});
process.stdout.write(JSON.stringify({html: page.html}));
""")
        html = result["html"]
        self.assertIn('<button class="btn primary" type="submit" disabled title="No changes were made">Save</button>', html)
        self.assertNotIn("Save model team", html)
        self.assertIn('id="ai-not-installed"', html)
        self.assertIn('class="ai-provider-group ai-provider-group-not-installed"', html)
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text(encoding="utf-8")
        self.assertNotIn("margin-bottom: var(--space-6);", css[css.index(".configuration-page {"):css.index(".configuration-page {") + 800])  # cards are spaced by the page's one gap, not extra margins
        self.assertIn("gap: var(--space-4)", css[css.index(".configuration-page {"):css.index(".configuration-page {") + 120])
        self.assertIn(".btn:disabled[title]", css)
        app_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('submitBtn.title = "No changes were made"', app_js)
        self.assertIn('submitBtn.removeAttribute("title")', app_js)

    def test_job_page_says_why_auto_picked_its_models(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("conciseReasonText", js)
        self.assertIn('<details class="fold hero-error-details"><summary>Error details</summary>', js)
        self.assertNotIn("Stage &amp; model details", js)

    def test_team_roles_default_to_auto_and_keep_a_chosen_model(self):
        result = self.run_configuration_script("""
const models = {available: [{id: 'gpt-6.1-sol', label: 'gpt-6.1-sol', provider: 'OpenAI'}],
                assignments: {architect: 'auto', planner: 'auto', builder: 'gpt-6.1-sol', reviewer: 'gemini-3.1-pro-preview'}};
const page = globalThis.ConfigurationPages.render('ai', {ai: {providers: []}, models});
process.stdout.write(JSON.stringify({html: page.html}));
""")
        html = result["html"]
        self.assertEqual(html.count('<option value="auto" selected>Auto: best for each job</option>'), 2)
        self.assertIn('<option value="gpt-6.1-sol" selected>gpt-6.1-sol (OpenAI)</option>', html)
        # a saved model this computer can no longer run stays visible instead of silently switching
        self.assertIn('<option value="gemini-3.1-pro-preview" selected>gemini-3.1-pro-preview (not available here)</option>', html)
        from orchestrator.web import server
        self.assertFalse(hasattr(server, "pick_best_default_models"))  # no fixed per-tool defaults: Auto decides per job
        self.assertEqual(server._team_model({"reviewer": "auto"}, "reviewer"), "")
        self.assertEqual(server._team_model({"reviewer": "claude-sonnet-5"}, "reviewer"), "claude-sonnet-5")

    def test_firebase_settings_are_named_as_setup_separate_from_app_delivery(self):
        result = self.run_configuration_script("""
const P = globalThis.ConfigurationPages;
const entry = P.find('firebase');
const page = P.render('firebase', {firebase: {}});
process.stdout.write(JSON.stringify({entry, title: page.title, sub: page.sub, html: page.html}));
""")
        self.assertEqual(result["entry"]["label"], "Tester build setup")
        self.assertIn("Configure Firebase App Distribution", result["entry"]["description"])
        self.assertEqual(result["title"], "Tester build setup")
        self.assertIn("Delivery", result["sub"])
        self.assertNotIn('data-config-action="distribute-now"', result["html"])

    def test_build_the_plan_views(self):
        helper = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "feature-plan.js"
        source = """
const P = globalThis.FeaturePlan;
const form = P.renderStartForm([
  {id: "chat", name: "Chat", status: "planned", jobs_total: 0, layer: 1},
  {id: "play", name: "Play <a>", status: "planned", jobs_total: 0, layer: 0},
  {id: "old", name: "Old", status: "in-progress", jobs_total: 2, layer: 0}]);
const plan = {auto_approve: false, paused: false, stopped: false, finished: false, rows: [
  {feature: "play", name: "Play", state: "done", job: "j1", detail: ""},
  {feature: "chat", name: "Chat <b>", state: "waiting", job: null, detail: "Waiting on Play"}]};
process.stdout.write(JSON.stringify({
  form, chosen: P.chosenFeatures({f_play: "on", f_chat: "on", auto_approve: "on"}),
  run: P.renderRun(plan), paused: P.renderRun({...plan, paused: true}), finished: P.renderRun({...plan, finished: true}),
  none: P.renderRun(null)}));"""
        result = subprocess.run(["node", "--require", HTML_JS, "-e", f"require(process.argv[1]);\n{source}", str(helper)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertLess(out["form"].index("Play &lt;a&gt;"), out["form"].index(">Chat<"))  # build order
        self.assertIn('name="f_play"\n        checked', out["form"])
        self.assertIn("has 2 jobs", out["form"])
        self.assertNotIn('name="f_old"\n        checked', out["form"])
        self.assertEqual(out["chosen"], ["play", "chat"])
        self.assertIn("1/2", out["run"])
        self.assertIn('href="#/jobs/j1"', out["run"])
        self.assertIn("Chat &lt;b&gt;", out["run"])
        self.assertIn('data-plan-action="pause"', out["run"])
        self.assertIn('data-plan-action="resume"', out["paused"])
        self.assertIn("The plan is built", out["finished"])
        self.assertEqual(out["none"], "")

    def test_build_the_plan_starts_from_the_approved_epics_with_the_mvp_ticked(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const epics = [{id: "e1", name: "Play", status: "approved", job_info: {id: "j1", group: "needs_you"}},
               {id: "e2", name: "Chat", status: "approved", job_info: {id: "j2", group: "done"}}];
process.stdout.write(JSON.stringify({
  form: P.renderStartForm([{id: "play", name: "Play", status: "in-progress", jobs_total: 1, layer: 0},
                           {id: "chat", name: "Chat", status: "planned", jobs_total: 0, layer: 1}], new Set(["play"])),
  can: P.renderApproved(epics, {canBuild: true}), cannot: P.renderApproved(epics, {canBuild: false}),
  allBuilt: P.renderApproved([epics[1]], {canBuild: true})}));""")
        self.assertIn('name="f_play"\n        checked', out["form"])  # the MVP epic, though it has a waiting job
        self.assertNotIn('name="f_chat"\n        checked', out["form"])
        self.assertIn('id="epic-build-plan"', out["can"])
        self.assertNotIn('id="epic-build-plan"', out["cannot"])  # a plan is already building, or a member is looking
        self.assertNotIn('id="epic-build-plan"', out["allBuilt"])  # nothing left to build

    def test_the_plans_card_checks_its_branches_together_then_offers_the_combined_build(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const act = (a, p) => `data-action="${a}" data-params='${JSON.stringify(p)}'`;
const plan = (combine) => P.renderRun({auto_approve: false, paused: false, finished: true, rows: [], combine}, {act});
const two = ["ai/one", "ai/two"];
process.stdout.write(JSON.stringify({
  none: plan({branches: [], result: null}), one: plan({branches: ["ai/one"], result: null}),
  unchecked: plan({branches: two, result: null}),
  pass: plan({branches: two, stale: false, result: {status: "pass", merged: two, branch: "integration/plan-ab12"}}),
  stale: plan({branches: two, stale: true, result: {status: "pass", merged: two, branch: "integration/plan-ab12"}}),
  failing: plan({branches: two, result: {status: "test-failed", merged: two}}),
  conflict: plan({branches: two, result: {status: "conflict", merged: [], conflicts: [{branch: "ai/two", files: ["a.py"]}]}})}));""")
        self.assertNotIn("plan-combine", out["none"])
        self.assertIn('data-action="distribute"', out["one"])  # one branch: that branch is the build
        self.assertIn('"branch":"ai/one"', out["one"])
        self.assertIn('data-action="verify_plan"', out["unchecked"])
        self.assertIn("Check together", out["unchecked"])
        self.assertNotIn('data-action="distribute"', out["unchecked"])
        self.assertIn("Works together", out["pass"])
        self.assertIn('"branch":"integration/plan-ab12"', out["pass"])
        for not_ready in ("stale", "failing", "conflict"):
            self.assertNotIn('data-action="distribute"', out[not_ready], not_ready)  # never a build that wasn't proven together
        self.assertIn("Tests fail together", out["failing"])
        self.assertIn("ai/two (a.py)", out["conflict"])

    def run_feature_plan(self, source):
        helper = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "feature-plan.js"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", f"require(process.argv[1]);\n{source}", str(helper)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_epic_views_show_the_technique_slices_requirements_and_questions(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const epic = (o) => ({id: "ep-" + o.name, status: "suggested", summary: "", requirements: [], stories: [], depends_on: [], paths: [], layer: 0, slice: "", ...o});
const story = {technique: "story_map", technique_name: "Story map", rationale: "People use it <through> a flow.", detail: "sparse", open_questions: ["Who pays?"]};
const mapEpics = [epic({name: "Later thing", slice: "Later"}),
  epic({name: "Play", summary: "One game", requirements: ["A round has 6 turns <b>"], stories: ["As a player"], slice: "MVP"})];
const wbsEpics = [epic({name: "Auth", requirements: ["Tokens expire"]})];
process.stdout.write(JSON.stringify({info: P.renderBreakdownInfo(story), map: P.renderSuggested(mapEpics, story),
  wbs: P.renderSuggested(wbsEpics, {technique: "wbs"}), none: P.renderSuggested([], story), noInfo: P.renderBreakdownInfo(null)}));""")
        self.assertIn("Story map.", out["info"])
        self.assertIn("People use it &lt;through&gt; a flow.", out["info"])
        self.assertIn("so these are broad", out["info"])  # a brief PRD says so
        self.assertNotIn("Who pays?", out["info"])  # the questions have their own card, beneath this one
        self.assertLess(out["map"].index("MVP: the smallest version"), out["map"].index("Later</div>"))  # slices, not layers
        self.assertIn("A round has 6 turns &lt;b&gt;", out["map"])
        self.assertIn("Start with these", out["wbs"])  # other techniques group by build order
        self.assertNotIn('class="pill"', out["wbs"])
        self.assertEqual((out["none"], out["noInfo"]), ("", ""))

    def test_open_questions_get_answer_boxes_that_say_where_the_answer_goes(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const questions = ["What controls does the game use (swipe, on-screen D-pad, tilt)?", "How does the player lose <b>?", "Is there a high-score system?",
  "Should the Nokia look be monochrome green LCD, and is there sound?", "Is this one shared codebase or separate native iOS and Android builds?", "Which features should we leave out of scope?",
  "Who is the target audience?"];
process.stdout.write(JSON.stringify({html: P.renderQuestions({open_questions: questions.slice(0, 2)}), none: P.renderQuestions({open_questions: []}), nobreakdown: P.renderQuestions(null),
  guesses: questions.map((q) => P.guessSection(q))}));""")
        html = out["html"]
        self.assertIn('id="epic-questions"', html)
        self.assertIn('id="epic-questions-fold"', html)
        self.assertIn("Open questions (2)", html)
        self.assertIn('data-question="How does the player lose &lt;b&gt;?"', html)
        self.assertIn('name="a0"', html)
        self.assertNotIn('name="s1"', html)  # where an answer goes is inferred, not asked
        self.assertNotIn("Goes in", html)
        self.assertNotIn("Requires attention", html)
        self.assertNotIn("card-attention", html)
        self.assertIn("Help refine your project", html)
        self.assertIn("Optional", html)
        self.assertIn("Work continues while you answer.", html)
        self.assertIn("Save automatically", html)
        self.assertNotIn("Save and break down again", html)  # saving asks afterwards, in a dialog
        self.assertNotIn("<b>?", html)
        self.assertEqual(out["guesses"], ["features", "features", "features", "look", "pitch", "not", "who"])
        self.assertEqual((out["none"], out["nobreakdown"]), ("", ""))

    def test_suggested_epics_are_ticked_escaped_and_know_what_they_build_on(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const epic = (o) => ({status: "suggested", summary: "", requirements: [], stories: [], depends_on: [], paths: [], layer: 0, slice: "", ...o});
const html = P.renderSuggested([
  epic({id: "ep-1", name: "Play a round", summary: "One game", stories: ["As a player I can play."], paths: ["app/game/"]}),
  epic({id: "ep-2", name: "Chat <script>", depends_on: ["Play a round"], layer: 1}),
  epic({id: "ep-3", name: "Done already", status: "approved"})], {technique: "list"});
process.stdout.write(JSON.stringify({html}));""")
        html = out["html"]
        self.assertLess(html.index("Start with these"), html.index("Then these (layer 2)"))
        self.assertLess(html.index("Play a round"), html.index("Chat &lt;script&gt;"))
        self.assertIn('value="ep-1" checked', html)
        self.assertIn('data-needs="ep-1"', html)  # ticking Chat also ticks Play a round
        self.assertNotIn("<script>", html)
        self.assertNotIn("Done already", html)  # approved epics are listed elsewhere
        self.assertIn("Builds on Play a round", html)

    def test_built_epics_are_listed_apart_with_their_files_and_partly_built_ones_say_so(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const epic = (o) => ({summary: "", requirements: [], stories: [], depends_on: [], paths: [], evidence: [], ...o});
const epics = [
  epic({id: "ep-1", name: "Sign <in>", status: "built", state: "built", evidence: ["app/auth/login.swift"]}),
  epic({id: "ep-2", name: "Billing", status: "suggested", state: "partial", evidence: ["app/billing/"]}),
  epic({id: "ep-3", name: "Chat", status: "suggested", state: "new"})];
process.stdout.write(JSON.stringify({built: P.renderBuilt(epics), suggested: P.renderSuggested(epics, {}), none: P.renderBuilt([epic({id: "x", name: "x", status: "suggested"})])}));""")
        self.assertIn("Already built", out["built"])
        self.assertIn("Sign &lt;in&gt;", out["built"])
        self.assertIn("app/auth/login.swift", out["built"])
        self.assertIn('data-epic-restore="ep-1"', out["built"])  # one that isn't finished can come back
        self.assertNotIn("Sign", out["suggested"])  # built epics aren't ticked for approval
        self.assertEqual(out["suggested"].count("Partly built"), 1)  # only the partial one
        self.assertIn("Already in: app/billing/", out["suggested"])
        self.assertEqual(out["none"], "")

    def test_approved_epics_are_one_line_each_with_jira_and_implemented(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
const epic = (o) => ({status: "approved", summary: "", requirements: [], stories: [], jira: null, ...o});
const epics = [
  epic({id: "ep-1", name: "Waiting", job_info: {id: "j-1", label: "Epic · no plan yet", group: "needs_you", backlog: true}}),
  epic({id: "ep-2", name: "Built <b>", jira: {key: "APP-5", url: "https://t.atlassian.net/browse/APP-5"}, job_info: {id: "j-2", label: "Merged", group: "done"}}),
  epic({id: "ep-3", name: "Odd link", jira: {key: "APP-6", url: "javascript:alert(1)"}, job_info: null}),
  epic({id: "ep-4", name: "Gone", status: "declined"})];
process.stdout.write(JSON.stringify({html: P.renderApproved(epics, {jiraConnected: true}), plain: P.renderApproved(epics),
  declined: P.renderDeclined(epics), none: P.renderApproved([], {})}));""")
        html = out["html"]
        rows = {n: part for part in html.split('<div class="item epic-row"')[1:] for n in range(1, 4) if f'data-epic="ep-{n}"' in part}
        row = rows.get
        self.assertIn('<a href="#/jobs/j-1">Waiting</a>', html)  # the name links to its job
        self.assertIn("Not implemented", row(1))
        self.assertIn("Implemented", row(2))
        self.assertNotIn("Not implemented", row(2))
        self.assertIn('href="https://t.atlassian.net/browse/APP-5"', html)
        self.assertIn('<use href="#i-jira"/>', html)
        self.assertNotIn("javascript:", html)  # a link that isn't https is shown as text, never as a link
        self.assertIn("APP-6", html)
        self.assertIn("Built &lt;b&gt;", html)
        self.assertIn('data-epic-send="ep-1"', html)  # Send to Jira when connected and not linked
        self.assertNotIn("data-epic-send", out["plain"])
        self.assertNotIn('data-epic-send="ep-2"', html)  # already in Jira
        for gone in ("Make a plan", "Review plan", "Plan ready", "requirement"):
            self.assertNotIn(gone, html)
        self.assertIn("Bring back", out["declined"])
        self.assertNotIn("Waiting", out["declined"])
        self.assertEqual(out["none"], "")

    def test_jira_import_list_escapes_and_says_when_nothing_is_left(self):
        out = self.run_feature_plan("""
const P = globalThis.FeaturePlan;
process.stdout.write(JSON.stringify({list: P.renderJiraImport([{key: "APP-1", summary: "Lobby <i>", description: "Friends meet."}], "APP"),
  empty: P.renderJiraImport([], "APP")}));""")
        self.assertIn('name="keys" value="APP-1" checked', out["list"])
        self.assertIn("Lobby &lt;i&gt;", out["list"])
        self.assertIn("already here", out["empty"])

    def test_alerts_page_gathers_every_channel_in_one_place(self):
        page = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('alerts', {
  webhook: {set: true, host: 'hooks.slack.com', paused: true},
  email: {provider: 'gmail', recipients: ['a@x.co'], smtp_email: 'me@x.co', smtp_password_set: true},
  desktop_notifications: false,
});
process.stdout.write(JSON.stringify(page));
""")
        html = page["html"]
        order = [html.index(marker) for marker in ('id="device-alerts"', 'id="chat-alerts"', 'id="email-alerts"', 'id="desktop-alerts"')]
        self.assertEqual(order, sorted(order))
        self.assertIn('data-config-action="chat-resume"', html)  # paused, so the switch offers to resume
        self.assertIn("Connected, paused", html)
        self.assertIn('data-config-action="email-test"', html)
        self.assertIn('data-desktop-toggle><span>Off</span>', html)

    def test_slack_card_shows_oauth_channel_and_manual_setup(self):
        html = self.run_configuration_script("""
const html = globalThis.ConfigurationPages.chatCard({oauth_enabled: true, set: true, workspace: 'Workspace',
  channel: '#builds', manage_url: 'https://workspace.slack.com/services/B456'});
process.stdout.write(JSON.stringify(html));
""")
        for label in ("Workspace · #builds", "Change channel", "Send test message", "Disconnect", "Manage in Slack", "Manual setup"):
            self.assertIn(label, html)
        self.assertIn("https://workspace.slack.com/services/B456", html)

    def test_registry_exposes_phase_one_native_routes(self):
        entries = self.run_configuration_script("""
const pages = globalThis.ConfigurationPages;
const ids = ["ai", "projects", "email"];
process.stdout.write(JSON.stringify(Object.fromEntries(ids.map((id) => [id, pages.find(id)]))));
""")
        self.assertEqual({key: entry["route"] for key, entry in entries.items()}, {
            "ai": "#/config/ai", "projects": "#/projects", "email": "#/config/email"})
        self.assertTrue(all(entry["enabled"] for entry in entries.values()))

    def test_settings_that_moved_are_gone_from_configuration(self):
        found = self.run_configuration_script("""
const ids = ["api-keys", "archived-jobs", "documentation", "chat", "audit", "self-tests", "setup-wizard", "ui-review"];
process.stdout.write(JSON.stringify(ids.filter((id) => globalThis.ConfigurationPages.find(id))));
""")
        self.assertEqual(found, [])  # each has one home now; routes.js sends their old addresses there

    def test_registry_exposes_all_configuration_entries_enabled(self):
        result = self.run_configuration_script("""
const ids = ['models', 'ai-instructions', 'fleet', 'firebase', 'verification', 'updates'];
const active = Object.fromEntries(ids.map((id) => [id, globalThis.ConfigurationPages.resolve(id)]));
process.stdout.write(JSON.stringify({active, menu: globalThis.ConfigurationPages.renderMenu()}));
""")
        for entry_id, entry in result["active"].items():
            self.assertTrue(entry["enabled"])
            self.assertEqual(entry["route"], f"#/config/{entry_id}")
            self.assertIsNone(entry["status"])
        self.assertEqual(result["menu"].count(" disabled"), 0)
        self.assertNotIn('data-config-route="null"', result["menu"])
        self.assertNotIn("Coming next", result["menu"])

    def test_member_registry_omits_owner_only_configuration(self):
        result = self.run_configuration_script("""
const pages = globalThis.ConfigurationPages;
const ids = pages.groups('member').flatMap((group) => group.entries.map((entry) => entry.id));
process.stdout.write(JSON.stringify({ids, menu: pages.renderMenu('member'), access: pages.resolve('access', 'member'), models: pages.resolve('models', 'member')}));
""")
        for entry_id in ("ai-instructions", "fleet", "access", "email", "firebase", "updates"):
            self.assertNotIn(entry_id, result["ids"])
        for entry_id in ("ai", "git"):
            self.assertIn(entry_id, result["ids"])
        self.assertNotIn("Access &amp; permissions", result["menu"])
        self.assertNotIn("models", result["ids"])  # models are part of the shared AI destination
        self.assertIsNone(result["access"])
        self.assertEqual(result["models"]["route"], "#/config/models")  # existing links remain usable
        hosted = self.run_configuration_script("""
globalThis.Account = {active: () => true};
const entries = globalThis.ConfigurationPages.groups('member').flatMap((group) => group.entries);
process.stdout.write(JSON.stringify(entries.filter((entry) => entry.id === 'fleet')));
""")
        self.assertEqual(len(hosted), 1)
        self.assertEqual(hosted[0]["route"], "#/computers")  # hosted members can switch their own computers

    def test_member_configuration_chooser_uses_the_filtered_registry(self):
        html = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render(undefined, {viewer: {role: 'member'}});
process.stdout.write(JSON.stringify(page.html));
""")
        self.assertNotIn("Project instructions", html)
        self.assertNotIn("Access &amp; permissions", html)
        self.assertNotIn("Base branch", html)
        self.assertIn("AI providers &amp; models", html)
        self.assertNotIn("#/config/fleet", html)  # local members cannot manage the build fleet

    def test_role_ui_hides_owner_controls_and_can_restore_them(self):
        result = self.run_configuration_script("""
const elements = [{hidden: false}, {hidden: false}];
const document = {querySelectorAll: (selector) => selector === '[data-owner-only]' ? elements : []};
globalThis.ConfigurationPages.applyRole('member', document);
const hidden = elements.map((element) => element.hidden);
globalThis.ConfigurationPages.applyRole('owner', document);
process.stdout.write(JSON.stringify({hidden, restored: elements.map((element) => element.hidden)}));
""")
        self.assertEqual(result["hidden"], [True, True])
        self.assertEqual(result["restored"], [False, False])

    def test_action_permissions_follow_server_metadata(self):
        result = self.run_configuration_script("""
const state = {you: {role: 'member'}, actions: {wizard: {owner_only: true}, test: {owner_only: false}}};
const allowed = globalThis.ConfigurationPages.canRunAction;
process.stdout.write(JSON.stringify({wizard: allowed('wizard', state), test: allowed('test', state), unknown: allowed('unknown', state)}));
""")
        self.assertEqual(result, {"wizard": False, "test": True, "unknown": True})

    def test_access_page_lists_emails_and_sign_ins(self):
        html = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('access', {
  allowed_emails: [{email: 'owner@x.com', source: 'git'}, {email: 'friend@x.com', source: 'settings'}],
  sign_ins: [{id: 'a1', email: 'friend@x.com', created: 1, last_seen: 2, expires: 3, current: false},
             {id: 'b2', email: 'owner@x.com', created: 1, last_seen: 2, expires: 3, current: true}],
});
process.stdout.write(JSON.stringify(page.html));
""")
        self.assertIn("Owner (git config)", html)
        self.assertEqual(html.count('data-config-action="access-remove"'), 1)  # only emails added here can be removed here
        self.assertIn('data-email="friend@x.com"', html)
        self.assertEqual(html.count('data-config-action="access-revoke"'), 1)  # only this browser can sign out; other sign-ins have no button
        self.assertEqual(html.count("data-current"), 1)
        self.assertNotIn(">End<", html)
        self.assertIn("This browser", html)
        empty = self.run_configuration_script("process.stdout.write(JSON.stringify(globalThis.ConfigurationPages.render('access', {}).html));")
        self.assertIn("sign-in is closed", empty)

    def test_access_groups_sessions_and_separates_activity(self):
        html = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('access', {
  sign_ins: Array.from({length:160}, (_,i) => ({email:'a@example.org', created:1, last_seen:2, expires:3, current:i===159})),
  audit: [{event:'run_started', action:'dev_preview', who:'a@example.org', at:3},
          {event:'sign_in', ip:'2001:db8::1', who:'a@example.org', at:2},
          {event:'run_started', action:'<unsafe>', at:1}],
});
process.stdout.write(JSON.stringify(page.html));
""")
        self.assertLess(html.index('This browser'), html.index('<details'))
        self.assertIn('Other sessions</span><span class="count">159', html)
        self.assertEqual(html.count('Last used'), 159)
        self.assertIn('Show 154 more', html)
        self.assertIn('Expires', html)
        self.assertNotIn(' open', html)
        self.assertNotIn('<unsafe>', html)
        security, other = html.split('Other activity')
        self.assertIn('IP 2001:db8::1', security)
        self.assertNotIn('started a preview', security)
        self.assertIn('started a preview', other)

    def test_access_member_has_no_owner_controls(self):
        html = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('access', {viewer:{role:'member'},
  allowed_emails:[{email:'a@example.org',source:'settings'}], audit:[{event:'sign_in',at:1}]});
process.stdout.write(JSON.stringify(page.html));
""")
        for item in ('access-add', 'access-remove', 'Recent activity'):
            self.assertNotIn(item, html)

    def test_access_page_shows_recent_security_activity_without_sensitive_values(self):
        html = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('access', {
  allowed_emails: [], sign_ins: [], viewer: {role: 'owner'},
  audit: [
    {at: 1760000000, event: 'sign_in', who: 'owner@x.com', ip: '127.0.0.1', how: 'Google'},
    {at: 1760000001, event: 'settings_changed', who: 'owner@x.com', part: 'keys'},
    {at: 1760000002, event: 'denied', who: 'friend@x.com', what: 'use full console'},
  ],
});
process.stdout.write(JSON.stringify(page.html));
""")
        self.assertIn("Recent activity", html)
        self.assertIn("Sign-ins &amp; permissions", html)
        self.assertIn("owner@x.com signed in", html)
        self.assertIn("owner@x.com changed keys settings", html)
        self.assertIn("friend@x.com was denied permission to use full console", html)
        self.assertNotIn("secret", html.lower())

    def test_resolver_accepts_only_enabled_native_configuration_pages(self):
        result = self.run_configuration_script("""
const pages = globalThis.ConfigurationPages;
process.stdout.write(JSON.stringify({
  enabled: pages.resolve('email'),
  models: pages.resolve('models'),
  external: pages.resolve('projects'),
  unknown: pages.resolve('unknown')
}));
""")
        self.assertEqual(result["enabled"]["route"], "#/config/email")
        self.assertEqual(result["models"]["route"], "#/config/models")
        self.assertIsNone(result["external"])
        self.assertIsNone(result["unknown"])

    def test_menu_controller_closes_accessibly_and_navigates_enabled_entries(self):
        result = self.run_configuration_script("""
class EventTarget {
  constructor() {
    this.listeners = {};
    this.attributes = {};
    this.hidden = true;
    this.focusCount = 0;
  }
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  removeEventListener(type, listener) {
    this.listeners[type] = (this.listeners[type] || []).filter((item) => item !== listener);
  }
  dispatch(type, event = {}) {
    event.type = type;
    event.target ||= this;
    event.preventDefault ||= () => {};
    for (const listener of this.listeners[type] || []) listener(event);
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  contains(target) { return target === this || target.owner === this; }
  focus() { this.focusCount += 1; }
}
const trigger = new EventTarget();
const menu = new EventTarget();
const documentTarget = new EventTarget();
const routes = [];
const controller = globalThis.ConfigurationPages.createMenuController({
  trigger,
  menu,
  document: documentTarget,
  navigate: (route) => routes.push(route)
});
controller.open();
const expanded = trigger.attributes['aria-expanded'];
documentTarget.dispatch('keydown', {key: 'Escape'});
const escapeClosed = menu.hidden;
controller.open();
documentTarget.dispatch('pointerdown', {target: {}});
const outsideClosed = menu.hidden;
const enabled = {
  disabled: false,
  closest: (selector) => selector === '[data-config-route]' ? enabled : null,
  getAttribute: () => '#/config/api-keys'
};
controller.open();
menu.dispatch('click', {target: enabled});
const disabled = {
  disabled: true,
  closest: (selector) => selector === '[data-config-route]' ? disabled : null,
  getAttribute: () => '#/config/models'
};
controller.open();
menu.dispatch('click', {target: disabled});
controller.destroy();
process.stdout.write(JSON.stringify({
  expanded,
  escapeClosed,
  outsideClosed,
  focusCount: trigger.focusCount,
  routes,
  disabledStayedOpen: !menu.hidden
}));
""")
        self.assertEqual(result, {
            "expanded": "true",
            "escapeClosed": True,
            "outsideClosed": True,
            "focusCount": 1,
            "routes": ["#/config/api-keys"],
            "disabledStayedOpen": True,
        })

    def test_configuration_chooser_uses_registry_without_terminal_actions(self):
        result = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render(undefined, {});
process.stdout.write(JSON.stringify(page));
""")
        self.assertEqual(result["title"], "Settings")
        for group in ("Project", "AI &amp; automation", "System"):
            self.assertIn(group, result["html"])
        self.assertNotIn("Troubleshooting", result["html"])  # its checks are on Readiness now
        for route in ("#/checkup", "#/git", "#/connections", "#/config/ai", "#/config/alerts",
                      "#/config/ai-instructions", "#/config/fleet"):
            self.assertIn(route, result["html"])
        for hidden in ("#/config/models", "#/config/email", "#/projects", "#/config/firebase"):
            self.assertNotIn(hidden, result["html"])
        for route in ("#/checkup", "#/connections"):  # pages of their own, reached from Settings
            self.assertIn(route, result["html"])
        for route in ("#/config/documentation", "#/config/setup-wizard", "#/config/audit", "#/ux-review"):
            self.assertNotIn(route, result["html"])  # reachable elsewhere, not repeated
        self.assertEqual(result["html"].count(" disabled"), 0)
        self.assertNotIn("Coming next", result["html"])
        self.assertNotIn('data-action="config_menu"', result["html"])

    def test_api_keys_page_shows_status_without_rendering_secrets(self):
        result = self.run_configuration_script("""
const page = globalThis.ConfigurationPages.render('ai', {
  ai: {providers: [], plugins: []},
  keys: [
    {id: 'anthropic_api_key', label: 'Anthropic', saved: true, env: true, value: 'sk-do-not-render'},
    {id: 'openai_api_key', label: 'OpenAI', saved: false, env: true},
    {id: 'ollama_api_key', label: 'Ollama', saved: false, env: false}
  ],
  ollama_host: 'http://ollama.example'
});
process.stdout.write(JSON.stringify(page));
""")
        self.assertEqual(result["title"], "AI providers & models")
        self.assertIn('id="api-keys"', result["html"])  # the keys card, on the page for adding an AI
        for label in ("Anthropic", "OpenAI", "Ollama", "Saved", "From environment", "Not set"):
            self.assertIn(label, result["html"])
        self.assertNotIn("sk-do-not-render", result["html"])
        self.assertEqual(result["html"].count("Host URL"), 1)
        self.assertIn("http://ollama.example", result["html"])

    def test_mutation_guard_blocks_duplicates_and_recovers(self):
        result = self.run_configuration_script("""
(async () => {
  let release;
  let calls = 0;
  const run = globalThis.ConfigurationPages.createMutationGuard((request) => {
    calls += 1;
    if (request.mode === 'pending') return new Promise((resolve) => { release = resolve; });
    if (request.mode === 'reject') return Promise.reject(new Error('nope'));
    return Promise.resolve(request.mode);
  });
  const firstPromise = run({mode: 'pending'});
  const blocked = await run({mode: 'blocked'});
  release('done');
  const first = await firstPromise;
  const afterResolve = await run({mode: 'after-resolve'});
  let rejection = '';
  try { await run({mode: 'reject'}); } catch (error) { rejection = error.message; }
  const afterReject = await run({mode: 'after-reject'});
  process.stdout.write(JSON.stringify({calls, blocked, first, afterResolve, rejection, afterReject}));
})();
""")
        self.assertEqual(result, {
            "calls": 4,
            "blocked": None,
            "first": "done",
            "afterResolve": "after-resolve",
            "rejection": "nope",
            "afterReject": "after-reject",
        })

    def test_route_match_rejects_responses_for_pages_the_user_left(self):
        result = self.run_configuration_script("""
const matches = globalThis.ConfigurationPages.routeMatches;
process.stdout.write(JSON.stringify({
  sameSection: matches({page: 'config', args: ['api-keys']}, 'api-keys'),
  chooser: matches({page: 'config', args: []}, undefined),
  otherSection: matches({page: 'config', args: ['email']}, 'api-keys'),
  otherPage: matches({page: 'projects', args: []}, 'api-keys')
}));
""")
        self.assertEqual(result, {
            "sameSection": True,
            "chooser": True,
            "otherSection": False,
            "otherPage": False,
        })

    def test_base_branch_old_route_redirects_to_git_setup(self):
        routes = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "routes.js").read_text()
        self.assertIn('"config/base-branch": "git"', routes)

    def test_home_has_jobs_then_completed_then_archived_sections(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        home = app[app.index("pages.home = async"):app.index("function jobHeaderActions")]
        self.assertIn('id="home-jobs"', home)
        self.assertIn('id="home-finished"', home)
        self.assertLess(home.index('id="home-jobs"'), home.index('id="home-finished"'))
        self.assertNotIn("Completed &amp; archived", home)
        self.assertIn('<h2>Completed <span class="count">', home)
        self.assertLess(home.index('id="home-finished"'), home.index('id="home-archived-section"'))
        self.assertIn('api("jobs/archived")', home)
        self.assertNotIn('done: ["Completed"', home)  # finished work isn't a filter of the first list any more
        self.assertIn("all: [\"All\", (j) => !isFinished(j)]", home)
        self.assertIn('requested === "done" || requested === "archived"', home)  # old links land on the second section
        self.assertIn("data-restore-job", home)
        self.assertIn('api("config/archived-restore"', home)
        self.assertIn("this archive can't be read", home)  # a corrupt archive is listed, without Restore

    def test_run_detail_can_copy_and_export_its_log(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        header = app[app.index("function runHeader(r"):app.index("function openImageModal")]
        self.assertIn('data-run-log="copy"', header)
        self.assertIn('data-run-log="export"', header)
        self.assertIn('state.you?.role === "member") ? ""', header)  # logs stay private to owners
        self.assertIn("const log = `logs/ui/${r.id}-${r.action}.log`", header)
        self.assertIn("navigator.clipboard.writeText(log)", app)
        self.assertIn('downloadText(file.endsWith(".log")', app)
        activity = app[app.index("pages.activity = async"):app.index("pages.file = async")]
        self.assertIn('href="#/runs/${encodeURIComponent(r.id)}"', activity)  # earlier runs open the same detail page

    def test_run_log_path_matches_how_runs_are_saved(self):
        self.assertTrue(ui.RUN_LOG.fullmatch("20261107-101500-a1b2c3-run_tests.log"))

    def test_action_buttons_are_tinted_green_to_go_and_red_to_stop(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        css = (static / "style.css").read_text()
        self.assertIn(".btn.go, .btn.danger { --tone: var(--ok);", css)
        self.assertIn(".btn.danger { --tone: var(--bad); }", css)
        app = (static / "app.js").read_text()
        self.assertIn('class="btn small primary" id="git-repair-labels">Create labels', app)
        self.assertIn(".btn.text {", css)
        for cancel in ('id="pkg-cancel"', 'id="prd-busy-cancel"', 'id="epic-break-cancel"', "data-cancel-autorecover"):
            self.assertIn(f'class="btn small danger" {cancel}', app)  # cancel actions are shaded red
        self.assertIn('class="btn small danger" data-plan-action="stop">Stop', (static / "feature-plan.js").read_text())

    def test_view_test_suites_works_on_the_tests_page_itself(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertEqual(app.count('<a class="btn small" href="#/tests?show=suites" data-show-suites>View tests</a>'), 2)
        self.assertNotIn('href="#/tests">View tests', app)  # the failed run's card shows on Tests too: #/tests alone went nowhere
        tests = app[app.index("pages.tests = async"):]
        tests = tests[:tests.index("\npages.")]
        self.assertIn('<section class="card" id="test-suites">', tests)
        self.assertIn('if (query.get("show") === "suites") toSuites();', tests)
        self.assertIn('e.target.closest("[data-show-suites]")', tests)

    def test_epics_explains_itself_and_sits_above_keeping_it_up_to_date(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('<h2>Epics ${infoTip("An epic is a big piece of work', app)
        self.assertLess(app.index('${epics ? epics.html() : ""}'), app.index(">Keeping it up to date<"))
        self.assertEqual(app.count('${epics ? epics.html() : ""}'), 1)
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".info-tip:hover::after, .info-tip:focus::after { opacity: 1; visibility: visible; }", css)  # tap focuses it on phones

    def test_uncommitted_link_opens_the_changed_files(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('Uncommitted changes${g.branch ? ` on <span class="mono">${esc(g.branch)}</span>` : ""}', app)
        git = app[app.index("pages.git = async (_, query)"):]
        git = git[:git.index("\npages.")]
        self.assertIn('id="git-changes"', git)
        self.assertIn('query?.get("show") === "changes"', git)
        self.assertIn("${branchCard}${changesCard}", git)  # the changes card is on the page itself, not inside a collapsed section
        self.assertIn("if (files.length === 1) files[0].open = true;", git)  # a single changed file opens on its own
        self.assertIn('$("#git-changes")?.scrollIntoView', git)

    def test_home_lists_every_job_however_long_it_has_waited(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        home = app[app.index("pages.home = async"):app.index("function jobHeaderActions")]
        filters = home[home.index("const HOME_FILTERS"):home.index("const requested")]
        self.assertNotIn("stale", filters.lower())  # the job filters never hide older jobs; suggestions have their own cache freshness
        self.assertIn("const filteredGroups = homeGroups(filteredJobs, groupPool);", home)   # every job is in a group; groups are paged, not hidden
        self.assertIn("listRows(listedRequests, filteredGroups, listedPlanningRuns)", home)
        self.assertIn("homeGroupHtml(g, { hidden: n >= HOME_JOBS_SHOWN,", home)
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".job-table-body > .job-table-row:last-child", css)

    def test_empty_jobs_on_home_has_simplified_message_and_link_to_start_new_job(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        home = app[app.index("pages.home = async"):app.index("function jobHeaderActions")]
        self.assertIn('No jobs yet. <a href="#/new">Start a new job</a> to plan work from a description, bug report, or design.', home)
        self.assertNotIn("<strong>New job</strong>", home)

    def test_email_page_reports_sender_readiness_without_secret_values(self):
        result = self.run_configuration_script("""
const config = globalThis.ConfigurationPages;
const gmail = config.render('email', {email: {
  provider: 'gmail', recipients: ['person<one>@example.com'], status: 'connected',
  sender: 'sender@example.com', mode: 'manual'
}});
const resend = config.render('email', {email: {
  provider: 'resend', recipients: ['person@example.com'], status: 'reconnect', sender: 'updates@example.com'
}});
const empty = config.render('email', {email: {provider: 'gmail', recipients: [], status: 'disconnected'}});
const email = {provider: 'gmail', manual: {
  gmail: {sender: 'sender@example.com', saved: true, secret: 'mail-secret'},
  resend: {sender: 'updates@example.com', saved: true, secret: 'resend-secret'}
}};
const gmailFields = config.emailProviderFields('gmail', email);
const resendFields = config.emailProviderFields('resend', email);
process.stdout.write(JSON.stringify({gmail, resend, empty, gmailFields, resendFields}));
""")
        gmail = result["gmail"]["html"]
        resend = result["resend"]["html"]
        empty = result["empty"]["html"]
        self.assertEqual(result["gmail"]["title"], "Email alerts")
        self.assertIn("Gmail · Connected", gmail)
        self.assertIn("sender@example.com", gmail)
        self.assertIn("person&lt;one&gt;@example.com", gmail)
        self.assertIn('data-config-action="email-test"', gmail)
        self.assertIn('data-config-action="email-disconnect"', gmail)
        self.assertIn("Resend · Reconnect needed", resend)
        self.assertIn("No recipients yet", empty)
        self.assertNotIn('data-config-action="email-test"', empty)
        self.assertIn('name="smtp_password"', result["gmailFields"])
        self.assertNotIn('name="resend_api_key"', result["gmailFields"])
        self.assertNotIn("updates@example.com", result["gmailFields"])
        self.assertIn('name="resend_api_key"', result["resendFields"])
        self.assertNotIn('name="smtp_password"', result["resendFields"])
        self.assertNotIn("sender@example.com", result["resendFields"])
        self.assertNotIn("mail-secret", result["gmailFields"])
        self.assertNotIn("resend-secret", result["resendFields"])
        self.assertNotIn(" open", result["resendFields"])

    def test_there_is_no_docs_index_and_settings_have_no_terminal_handoff(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        docs = app[app.index("pages.docs = async"):app.index('pages["project-docs"] = async')]  # the Documentation page after it is a page of its own
        self.assertIn('location.replace("#/help")', docs)  # the old index lands on Help
        self.assertNotIn('api("docs")', docs)
        self.assertIn('kind === "job" || kind === "feature" || kind === "file"', docs)  # job, feature and file pages are still reached from where they're used
        result = self.run_configuration_script("""
const R = globalThis.ConfigurationPages.render;
const pages = [R(undefined, {}), R('ai', {ai: {providers: [], plugins: []}, keys: []}), R('email', {email: {recipients: []}})];
process.stdout.write(JSON.stringify(pages.map((page) => page.html).join('')));
""")
        for terminal_handoff in ('data-action="config_menu"', "Open Full CLI Menu"):
            self.assertNotIn(terminal_handoff, result)


class PlanRunApiTests(ServerTestCase):
    """Build the plan, through the API, with job runs replaced by recorders: nothing real is started."""

    class FakeRun:
        def __init__(self, n):
            self.id, self.running, self.job_id = f"run-{n}", True, None

    def setUp(self):
        super().setUp()
        self.started = []

        def start(action, title, argv, cwd, env, transcript_dir, cols=110, rows=32):
            run = self.FakeRun(len(self.started))
            self.started.append({"action": action, "argv": argv, "run": run})
            return run

        self.start_patch = patch.object(self.server.sessions, "start", side_effect=start)
        self.start_patch.start()
        for name, deps in (("Play a round", ""), ("Chat", "play-a-round"), ("Lobby", "")):
            self.request("POST", "/api/features", {"name": name, "depends_on": deps}, headers=UI_HEADERS)

    def tearDown(self):
        self.start_patch.stop()
        super().tearDown()

    def plan_argv(self):
        return [entry["argv"] for entry in self.started if entry["action"] == "new_job"]

    def write_job(self, job_id, feature, run_id, status, archived=False, **extra):
        folder = ui.jobs_dir(self.root) / ("archive" if archived else "")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{job_id}.json").write_text(json.dumps({"job_id": job_id, "title": feature, "type": "feature-plan", "status": status,
                                                          "feature": feature, "plan_run": run_id, **extra}))

    def wait_started(self, count):
        for _ in range(100):
            if len(self.plan_argv()) >= count:
                return
            time.sleep(0.02)

    def test_first_layer_starts_planning_and_dependents_wait(self):
        res, data = self.request("POST", "/api/plan-run", {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 201, data)
        self.wait_started(2)
        self.server.plan_tick()
        argvs = self.plan_argv()
        machines = json.loads((ui.runtime_dir(self.root) / "config" / "machines.json").read_text())["machines"] \
            if (ui.runtime_dir(self.root) / "config" / "machines.json").exists() else []
        self.assertEqual(len(argvs), min(2, ui.plan_run.capacity(machines)))  # Play and Lobby are both ready; machines limit it
        self.assertIn("--no-dispatch", argvs[0])
        self.assertIn("play-a-round", argvs[0][argvs[0].index("--feature") + 1:][:1])
        self.assertIn("--plan-run", argvs[0])
        plan = self.request("GET", "/api/features")[1]["plan"]
        rows = {r["feature"]: r for r in plan["rows"]}
        self.assertEqual(rows["chat"]["state"], "waiting")
        self.assertIn("Play a round", rows["chat"]["detail"])

    def test_the_plan_reports_whether_its_branches_work_together(self):
        self.request("POST", "/api/plan-run", {}, headers=UI_HEADERS)
        self.write_job("j1", "play-a-round", "r", "review-needed", branch="ai/one")
        self.write_job("j2", "lobby", "r", "review-needed", branch="ai/two")
        self.write_job("j3", "lobby", "r", "discarded", branch="ai/three")
        combine = self.request("GET", "/api/plan-run")[1]["plan"]["combine"]
        self.assertEqual((sorted(combine["branches"]), combine["result"]), (["ai/one", "ai/two"], None))  # not the discarded one
        self.assertIn("verify_plan", ui.ACTIONS)

    def test_light_poll_reports_the_run_without_starting_anything(self):
        res, data = self.request("GET", "/api/plan-run")
        self.assertEqual((res.status, data["plan"]), (200, None))
        self.request("POST", "/api/plan-run", {"features": ["play-a-round", "chat"]}, headers=UI_HEADERS)
        self.wait_started(1)
        before = len(self.started)
        _, data = self.request("GET", "/api/plan-run")
        self.assertEqual([r["feature"] for r in data["plan"]["rows"]], ["play-a-round", "chat"])
        self.assertEqual(len(self.started), before)  # looking never starts work

    def test_a_finished_feature_releases_its_dependents(self):
        self.request("POST", "/api/plan-run", {"features": ["play-a-round", "chat"]}, headers=UI_HEADERS)
        self.wait_started(1)
        run_id = ui.plan_run.load(ui.runtime_dir(self.root))["id"]
        self.write_job("j-play", "play-a-round", run_id, "completed", archived=True)
        self.server.plan_tick()
        last = self.plan_argv()[-1]
        self.assertEqual(last[last.index("--feature") + 1], "chat")
        self.write_job("j-chat", "chat", run_id, "completed", archived=True)
        self.server.plan_tick()
        self.assertTrue(ui.plan_run.load(ui.runtime_dir(self.root))["finished"])

    def test_pause_stops_new_starts_and_resume_carries_on(self):
        self.request("POST", "/api/plan-run", {"features": ["play-a-round", "chat"]}, headers=UI_HEADERS)
        self.wait_started(1)
        run_id = ui.plan_run.load(ui.runtime_dir(self.root))["id"]
        res, data = self.request("POST", "/api/plan-run/pause", {"paused": True}, headers=UI_HEADERS)
        self.assertTrue(data["plan"]["paused"])
        self.write_job("j-play", "play-a-round", run_id, "completed", archived=True)
        self.server.plan_tick()
        self.assertEqual(len(self.plan_argv()), 1)  # chat is ready but the run is paused
        self.request("POST", "/api/plan-run/pause", {"paused": False}, headers=UI_HEADERS)
        self.server.plan_tick()
        self.assertEqual(len(self.plan_argv()), 2)

    def test_stop_ends_new_starts_and_a_new_run_can_begin(self):
        self.request("POST", "/api/plan-run", {"features": ["play-a-round"]}, headers=UI_HEADERS)
        res, _ = self.request("POST", "/api/plan-run", {"features": ["lobby"]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # one plan at a time
        res, data = self.request("POST", "/api/plan-run/stop", {}, headers=UI_HEADERS)
        self.assertIsNone(data["plan"])  # stopping removes the run; running work carries on
        res, _ = self.request("POST", "/api/plan-run", {"features": ["lobby"]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 201)

    def test_planning_that_ends_without_a_job_is_reported_not_retried(self):
        self.request("POST", "/api/plan-run", {"features": ["play-a-round"]}, headers=UI_HEADERS)
        self.wait_started(1)
        self.server.plan_tick()
        self.started[0]["run"].running = False  # the planning run ended and no job appeared
        self.server.plan_tick()
        self.server.plan_tick()
        self.assertEqual(len(self.plan_argv()), 1)
        row = self.request("GET", "/api/features")[1]["plan"]["rows"][0]
        self.assertEqual(row["state"], "failed_start")
        self.request("POST", "/api/plan-run/pause", {"paused": False}, headers=UI_HEADERS)  # resume retries it
        self.server.plan_tick()
        self.assertEqual(len(self.plan_argv()), 2)

    def test_auto_approve_uses_the_approve_action(self):
        self.request("POST", "/api/plan-run", {"features": ["play-a-round"], "auto_approve": True}, headers=UI_HEADERS)
        self.wait_started(1)
        run_id = ui.plan_run.load(ui.runtime_dir(self.root))["id"]
        self.write_job("j-play", "play-a-round", run_id, "planned")
        self.server.plan_tick()
        approvals = [e for e in self.started if e["action"] == "approve"]
        self.assertEqual(len(approvals), 1)
        self.assertIn("approve", approvals[0]["argv"])
        self.assertEqual(approvals[0]["run"].job_id, "j-play")


class ReadApiTests(ServerTestCase):
    def write_prd(self):
        from orchestrator import prd as prd_doc
        path = self.root / prd_doc.PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(prd_doc.replace_section(prd_doc.template("Word Duel"), "pitch", "A turn-based word game to play with friends."))

    def wait_task(self, task):
        for _ in range(100):
            _, data = self.request("GET", f"/api/product/task/{task}")
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("the task never finished")

    def break_down(self, answer, body=None):
        with patch.object(ui.UIHandler, "_model_call", lambda handler, root, prompt, model="", timeout=150: answer):
            res, started = self.request("POST", "/api/epics/breakdown", body or {}, headers=UI_HEADERS)
            self.assertEqual(res.status, 202, started)
            return self.wait_task(started["task"])

    def test_breakdown_needs_product_requirements(self):
        res, data = self.request("POST", "/api/epics/breakdown", {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, _ = self.request("POST", "/api/epics/breakdown", {})
        self.assertEqual(res.status, 403)  # another site can't start a model run
        self.assertIn("product requirements", data["error"])

    def test_breakdown_saves_suggestions_and_approving_makes_features_and_waiting_epic_jobs(self):
        self.write_prd()
        answer = json.dumps({"technique": "story_map", "rationale": "It is used through a flow.", "features": [
            {"name": "Challenge a friend", "summary": "Invite someone", "stories": ["As a player I can invite a friend."],
             "paths": ["app/social/"], "depends_on": ["Play a round"], "serves": "Playing with friends"},
            {"name": "Play a round", "summary": "One game", "stories": ["As a player I can play a round."], "paths": ["app/game/"],
             "depends_on": [], "serves": "Play"}]})
        task = self.break_down(answer, {"technique": "story_map"})
        self.assertEqual(task["status"], "done", task)
        overview = task["result"]
        self.assertEqual(overview["breakdown"]["technique"], "story_map")
        self.assertEqual([e["name"] for e in overview["epics"]], ["Play a round", "Challenge a friend"])
        self.assertEqual({e["status"] for e in overview["epics"]}, {"suggested"})
        self.assertEqual(self.request("GET", "/api/features")[1]["features"], [])  # nothing is a feature until approved
        self.assertEqual(self.request("GET", "/api/epics")[1]["epics"][0]["name"], "Play a round")  # kept on the server, not the page

        challenge = next(e for e in overview["epics"] if e["name"] == "Challenge a friend")
        res, data = self.request("POST", "/api/epics/decide", {"ids": [challenge["id"]], "decision": "approve"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, data)
        self.assertEqual(data["also_approved"], ["Play a round"])  # what it builds on comes with it
        approved = {e["name"]: e for e in data["epics"]}
        self.assertEqual({e["status"] for e in approved.values()}, {"approved"})
        features = {f["name"]: f for f in self.request("GET", "/api/features")[1]["features"]}
        self.assertEqual(features["Challenge a friend"]["depends_on"], [features["Play a round"]["id"]])
        job = ui.read_json_file(ui.jobs_dir(self.root) / f"{approved['Play a round']['job']}.json")
        self.assertEqual((job["status"], job["type"], job["epic"]), ("backlog", "epic", approved["Play a round"]["id"]))
        _, jobs = self.request("GET", "/api/jobs")
        waiting = next(j for j in jobs["jobs"] if j["id"] == approved["Play a round"]["job"])
        self.assertEqual((waiting["kind"], waiting["state"]["group"], waiting["state"]["next"]["action"]), ("Epic", "backlog", "plan_epic"))
        self.assertEqual(waiting["epic"], approved["Play a round"]["id"])
        res, page = self.request("GET", f"/api/jobs/{waiting['id']}")
        self.assertEqual(res.status, 200, page)  # the job page opens on a waiting epic
        self.assertEqual(page["summary"]["state"]["next"]["action"], "plan_epic")

    def test_declined_epics_stay_listed_and_can_come_back(self):
        self.write_prd()
        task = self.break_down(json.dumps({"features": [{"name": "Play a round", "summary": "One game"}]}))
        epic = task["result"]["epics"][0]
        _, data = self.request("POST", "/api/epics/decide", {"ids": [epic["id"]], "decision": "decline"}, headers=UI_HEADERS)
        self.assertEqual(data["epics"][0]["status"], "declined")
        self.assertEqual(self.request("GET", "/api/features")[1]["features"], [])
        _, data = self.request("POST", "/api/epics/decide", {"ids": [epic["id"]], "decision": "restore"}, headers=UI_HEADERS)
        self.assertEqual(data["epics"][0]["status"], "suggested")
        res, _ = self.request("POST", "/api/epics/decide", {"ids": [epic["id"]], "decision": "nonsense"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)

    def test_breakdown_keeps_detail_matched_to_the_requirements_and_a_chosen_technique(self):
        self.write_prd()
        prd_path = self.root / "docs" / "product" / "prd.md"
        prd_path.write_text(prd_path.read_text() + "\n## Who it's for\n" + "Friends who like word games. " * 30)
        answer = json.dumps({"technique": "list", "rationale": "x", "features": [
            {"name": "Play a round", "summary": "One game", "stories": ["As a player I can play a round."], "slice": "MVP",
             "requirements": ["A round has 6 turns"], "paths": [], "depends_on": []}]})
        task = self.break_down(answer, {"technique": "wbs"})
        overview = task["result"]
        self.assertEqual((overview["breakdown"]["detail"], overview["breakdown"]["technique"]), ("moderate", "wbs"))  # the person's choice wins
        epic = overview["epics"][0]
        self.assertEqual((epic["stories"], epic["requirements"], epic["slice"]), (["As a player I can play a round."], ["A round has 6 turns"], ""))
        res, data = self.request("POST", "/api/epics/breakdown", {"technique": "mind-map"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)

    def test_answering_the_breakdown_questions_writes_them_into_the_chosen_prd_sections_and_closes_them(self):
        self.write_prd()
        task = self.break_down(json.dumps({"technique": "list", "rationale": "x", "open_questions": ["What controls does it use?", "Is there sound?"],
                                           "features": [{"name": "Play a round", "summary": "One game"}]}))
        self.assertEqual(task["result"]["breakdown"]["open_questions"], ["What controls does it use?", "Is there sound?"])
        res, data = self.request("POST", "/api/epics/answers", {"answers": [
            {"question": "What controls does it use?", "answer": "Swipe, with an on-screen D-pad as a setting.", "section": "features"},
            {"question": "Is there sound?", "answer": "  ", "section": "look"}]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, data)
        self.assertEqual(data["breakdown"]["open_questions"], ["Is there sound?"])  # only the answered one is closed
        _, product = self.request("GET", "/api/product")
        features = next(s for s in product["sections"] if s["id"] == "features")["body"]
        self.assertIn("- What controls does it use? → Swipe, with an on-screen D-pad as a setting.", features)
        self.assertEqual(product["history"][0]["source"], "answers")
        self.assertEqual(product["history"][0]["summary"], "Answered 1 breakdown question")
        self.assertIn("A turn-based word game", next(s for s in product["sections"] if s["id"] == "pitch")["body"])  # nothing else changed
        _, again = self.request("POST", "/api/epics/answers", {"answers": [{"question": "Is there sound?", "answer": "Beeps only.", "section": "look"}]}, headers=UI_HEADERS)
        self.assertEqual(again["breakdown"]["open_questions"], [])
        res, data = self.request("POST", "/api/epics/answers", {"answers": [{"question": "Q?", "answer": "A", "section": "nope"}]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, data = self.request("POST", "/api/epics/answers", {"answers": [{"question": "Q?", "answer": "", "section": "look"}]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # nothing to save
        res, _ = self.request("POST", "/api/epics/answers", {"answers": []})
        self.assertEqual(res.status, 403)

    def test_a_new_breakdown_replaces_undecided_suggestions_and_keeps_approved_epics(self):
        self.write_prd()
        first = self.break_down(json.dumps({"features": [{"name": "Play a round", "summary": "One game"}, {"name": "Scores", "summary": "Keep score"}]}))["result"]
        play = next(e for e in first["epics"] if e["name"] == "Play a round")
        self.request("POST", "/api/epics/decide", {"ids": [play["id"]], "decision": "approve"}, headers=UI_HEADERS)
        second = self.break_down(json.dumps({"features": [{"name": "Play a round", "summary": "again"}, {"name": "Chat", "summary": "Talk"}]}))["result"]
        by_name = {e["name"]: e for e in second["epics"]}
        self.assertEqual(sorted(by_name), ["Chat", "Play a round"])  # the undecided "Scores" went; the approved epic stayed, not repeated
        self.assertEqual((by_name["Play a round"]["status"], by_name["Chat"]["status"]), ("approved", "suggested"))

    def test_ai_providers_lists_free_first_with_status_here(self):
        with patch("orchestrator.setup_checklist.ready_llm_providers", return_value=["claude"]), \
                patch("orchestrator.web.server.shutil.which", side_effect=lambda cli, path=None: "/bin/x" if cli == "claude" else None):
            res, data = self.request("GET", "/api/ai-providers")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["providers"][0]["cost"], "free")
        claude = next(p for p in data["providers"] if p["id"] == "claude")
        self.assertTrue(claude["installed"] and claude["ready"])
        self.assertTrue(data["any_ready"])
        self.assertTrue(data["plugins"])

    def test_yolo_switch_is_saved_per_tool_and_shown_in_the_provider_list(self):
        res, data = self.request("POST", "/api/ai-providers/yolo", {"cli": "opencode", "on": False}, headers=UI_HEADERS)
        self.assertEqual((res.status, data), (200, {"cli": "opencode", "on": False}))
        self.assertEqual(ui.read_settings(self.root)["cli_yolo"], {"opencode": False})
        res, data = self.request("GET", "/api/ai-providers")
        by_id = {p["id"]: p for p in data["providers"]}
        self.assertFalse(by_id["opencode"]["auto_approve"])
        self.assertTrue(by_id["agy"]["auto_approve"])
        res, data = self.request("POST", "/api/ai-providers/yolo", {"cli": "claude", "on": True}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # plan-first tools have no YOLO flag

    def test_ai_provider_install_runs_as_a_background_task(self):
        with patch("orchestrator.ai_providers.install_provider", return_value={"provider": "OpenCode"}) as install:
            res, data = self.request("POST", "/api/ai-providers/install", {"provider": "opencode"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 202, data)
            for _ in range(50):
                _, task = self.request("GET", f"/api/product/task/{data['task']}")
                if task["status"] != "running":
                    break
                time.sleep(0.01)
        self.assertEqual(task, {"status": "done", "result": {"provider": "OpenCode"}})
        install.assert_called_once_with("opencode")

    def test_ai_provider_machine_check_returns_secondary_computer_statuses(self):
        result = {"machines": [{"name": "worker", "reachable": True,
                                "providers": {"claude": {"installed": False, "ready": False}}}]}
        with patch("orchestrator.web.server.ai_machine_statuses", return_value=result) as check:
            res, data = self.request("POST", "/api/ai-providers/check-machines", {}, headers=UI_HEADERS)
            self.assertEqual(res.status, 202, data)
            for _ in range(50):
                _, task = self.request("GET", f"/api/product/task/{data['task']}")
                if task["status"] != "running":
                    break
                time.sleep(0.01)
        self.assertEqual(task, {"status": "done", "result": result})
        check.assert_called_once_with(self.root)

    def test_ai_machine_statuses_probe_only_enabled_secondary_computers(self):
        config = ui.runtime_dir(self.root) / "config" / "machines.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"machines": [
            {"name": "local", "execution_mode": "local", "enabled": True},
            {"name": "worker", "execution_mode": "ssh", "enabled": True},
            {"name": "offline", "execution_mode": "ssh", "enabled": False},
        ]}))
        probe = {"reachable": True, "llm_providers": {"claude": {"installed": False, "ready": False}}}
        with patch("orchestrator.scripts.probe_machine.probe_machine", return_value=probe) as run_probe:
            result = ui.ai_machine_statuses(self.root)
        self.assertEqual(result["machines"], [{"name": "worker", "reachable": True, "providers": probe["llm_providers"]}])
        run_probe.assert_called_once_with({"name": "worker", "execution_mode": "ssh", "enabled": True})

    def test_jobs_list_and_detail(self):
        _, data = self.request("GET", "/api/jobs")
        job = data["jobs"][0]
        self.assertEqual((job["id"], job["status"], job["tasks_total"], job["tasks_done"]),
                         ("20260922-bug-1", "debugging", 2, 1))
        res, detail = self.request("GET", "/api/jobs/20260922-bug-1")
        self.assertEqual(res.status, 200)
        self.assertEqual(detail["outputs"][0]["path"], "output/20260922-bug-1/brief.md")

    def test_the_workers_per_task_scratch_copy_is_not_listed_as_a_second_job(self):
        jobs = self.root / ".orchestrator" / "jobs"
        (jobs / "20260922-bug-1_task_1.json").write_text((jobs / "20260922-bug-1.json").read_text())
        _, data = self.request("GET", "/api/jobs")
        self.assertEqual([j["id"] for j in data["jobs"]].count("20260922-bug-1"), 1)

    def test_job_detail_says_why_a_planned_job_cannot_start(self):
        runtime = self.root / ".orchestrator"
        (runtime / "config").mkdir(exist_ok=True)
        (runtime / "config" / "machines.json").write_text('{"machines": []}')
        jobs = runtime / "jobs"
        (jobs / "20260922-planned-1.json").write_text(json.dumps({"job_id": "20260922-planned-1", "status": "planned", "title": "Planned", "type": "feature-plan"}))
        _, detail = self.request("GET", "/api/jobs/20260922-planned-1")
        self.assertEqual([b["id"] for b in detail["blockers"]], ["no-machine"])
        _, done = self.request("GET", "/api/jobs/20260922-bug-1")
        self.assertEqual(done["blockers"], [])

    def test_version_restore_appends_checkpoint_via_api(self):
        import subprocess
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                                           cwd=self.root, text=True).strip()
        git("init", "-b", "job")
        versions = []
        for name in ("first", "second"):
            (self.root / "demo.txt").write_text(name)
            git("add", "demo.txt")
            git("commit", "-m", name)
            versions.append({"version": name, "commit": git("rev-parse", "HEAD")})
        path = self.root / ".orchestrator/jobs/20260922-history-2.json"
        path.write_text(json.dumps({"job_id": path.stem, "branch": "job", "experience_versions": versions}))
        res, data = self.request("POST", f"/api/jobs/{path.stem}/restore-version",
                                 {**versions[0], "latest": "second"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, data)
        self.assertEqual((self.root / "demo.txt").read_text(), "first")
        saved = json.loads(path.read_text())
        self.assertEqual(saved["status"], "review-needed")
        self.assertEqual(saved["experience_versions"][-1]["version"], data["version"])
        self.assertEqual(saved["experience_versions"][:-1], versions)

    def test_version_restore_rejects_stale_history_without_mutating_job(self):
        path = self.root / ".orchestrator/jobs/20260922-history-1.json"
        original = json.dumps({"job_id": path.stem, "experience_versions": [{"version": "0.3"}]})
        path.write_text(original)
        url = f"/api/jobs/{path.stem}/restore-version"
        res, _ = self.request("POST", url, {}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, data = self.request("POST", url, {"version": "0.1", "latest": "0.2", "commit": "a"*40}, headers=UI_HEADERS)
        self.assertEqual(res.status, 409, data)
        self.assertIn("Refresh", data["error"])
        self.assertEqual(path.read_text(), original)

    def test_undoing_a_task_is_refused_cleanly_when_it_cannot_be_done(self):
        jobs = self.root / ".orchestrator" / "jobs"
        (jobs / "20260922-undo-1.json").write_text(json.dumps({"job_id": "20260922-undo-1", "status": "review-needed", "title": "U", "type": "feature-plan", "branch": "ai/x",
                                                               "completed_task_indices": [0], "task_commits": {"0": "0" * 40}}))
        _, detail = self.request("GET", "/api/jobs/20260922-undo-1")
        self.assertEqual(detail["undoable_task"], 0)
        res, data = self.request("POST", "/api/jobs/20260922-undo-1/revert-task", {"index": 0}, headers=UI_HEADERS)
        self.assertEqual(res.status, 409)  # not on the job's branch (the test project is not even a git repo)
        self.assertIn("Switch to ai/x", data["error"])
        res, _ = self.request("POST", "/api/jobs/20260922-undo-1/revert-task", {"index": "0"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, _ = self.request("POST", "/api/jobs/20260922-undo-1/revert-task", {"index": 5}, headers=UI_HEADERS)
        self.assertEqual(res.status, 409)

    def test_rerunning_a_failed_ci_run_asks_github_and_reports_its_refusal(self):
        import stat
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir()
        log = self.root / "gh-calls.txt"
        gh = bin_dir / "gh"
        gh.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n[ "$3" = "99" ] && {{ echo "run 99 cannot be rerun" >&2; exit 1; }}\nexit 0\n')
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            res, data = self.request("POST", "/api/delivery/rerun", {"run_id": 12}, headers=UI_HEADERS)
            self.assertEqual((res.status, data["ok"]), (200, True))
            self.assertEqual(log.read_text().strip(), "run rerun 12 --failed")  # only the failed jobs
            res, data = self.request("POST", "/api/delivery/rerun", {"run_id": 99}, headers=UI_HEADERS)
            self.assertEqual(res.status, 502)
            self.assertIn("cannot be rerun", data["error"])
        for bad in ("12", -1, 0, True, None):
            res, _ = self.request("POST", "/api/delivery/rerun", {"run_id": bad}, headers=UI_HEADERS)
            self.assertEqual(res.status, 400, bad)
        res, _ = self.request("POST", "/api/delivery/rerun", {"run_id": 12}, headers={"Content-Type": "application/json"})
        self.assertEqual(res.status, 403)  # needs the UI headers like every other write

    def test_mobile_app_detection_decides_whether_device_tools_are_offered(self):
        _, state = self.request("GET", "/api/state")
        self.assertIs(state["project"]["mobile_app"], False)  # the test project is a plain Python project
        (self.root / "ios").mkdir()
        _, state = self.request("GET", "/api/state")
        self.assertIs(state["project"]["mobile_app"], True)
        self.assertIn('state.project?.mobile_app === false', (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text())

    def test_features_carry_the_combined_check_result_and_say_when_it_is_stale(self):
        import subprocess as sp
        run = lambda *a: sp.run(["git", *a], cwd=self.root, capture_output=True, text=True, check=True, env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()
        run("init", "-q", "-b", "main")
        (self.root / "x.txt").write_text("x")
        run("add", "x.txt")
        run("commit", "-q", "-m", "base")
        for b in ("ai/one", "ai/two"):
            run("branch", b)
        runtime = self.root / ".orchestrator"
        (runtime / "features.json").write_text(json.dumps({"features": [{"id": "feat", "name": "Feat", "status": "in-progress", "paths": [], "depends_on": []}]}))
        for n, b in ((1, "ai/one"), (2, "ai/two")):
            (runtime / "jobs" / f"20260922-comb-{n}.json").write_text(json.dumps({"job_id": f"20260922-comb-{n}", "status": "review-needed", "title": f"C{n}", "type": "feature-plan", "branch": b, "feature": "feat"}))
        _, data = self.request("GET", "/api/features")
        combine = next(f for f in data["features"] if f["id"] == "feat")["combine"]
        self.assertEqual((sorted(combine["branches"]), combine["result"], combine["stale"]), (["ai/one", "ai/two"], None, False))
        from orchestrator import integration_check as ic
        heads = ic.branch_heads(self.root, ["ai/one", "ai/two"])
        saved = {"status": "pass", "base_head": run("rev-parse", "main"), "heads": heads, "merged": ["ai/one", "ai/two"]}
        ic.save_result(runtime, "feat", saved)  # saved before results listed their jobs: it can't show it covered them
        _, data = self.request("GET", "/api/features")
        self.assertTrue(next(f for f in data["features"] if f["id"] == "feat")["combine"]["stale"])
        ic.save_result(runtime, "feat", {**saved, "jobs": ["20260922-comb-1", "20260922-comb-2"]})
        _, data = self.request("GET", "/api/features")
        self.assertFalse(next(f for f in data["features"] if f["id"] == "feat")["combine"]["stale"])
        run("checkout", "-q", "ai/one")
        (self.root / "y.txt").write_text("y")
        run("add", "y.txt")
        run("commit", "-q", "-m", "moved")
        run("checkout", "-q", "main")
        _, data = self.request("GET", "/api/features")
        self.assertTrue(next(f for f in data["features"] if f["id"] == "feat")["combine"]["stale"])
        res, data = self.request("POST", "/api/runs", body={"action": "verify_feature", "params": {"feature": "nope"}}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # an unknown feature is refused before anything runs
        res, _ = self.request("POST", "/api/runs", body={"action": "verify_feature", "params": {}}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)

    def test_preflight_reports_a_missing_build_tool_and_blocks_a_planned_job_with_it(self):
        runtime = self.root / ".orchestrator"
        cfg = json.loads((runtime / "project.json").read_text()) if (runtime / "project.json").exists() else {}
        cfg.update({"build_command": "definitely-not-a-real-tool --build", "test_command": "python3 -m unittest"})
        (runtime / "project.json").write_text(json.dumps(cfg))
        (runtime / "config").mkdir(exist_ok=True)
        (runtime / "config" / "machines.json").write_text(json.dumps({"machines": [{"name": "local", "enabled": True, "execution_mode": "local", "models": ["m"]}]}))
        (runtime / "jobs" / "20260922-pre-1.json").write_text(json.dumps({"job_id": "20260922-pre-1", "status": "planned", "title": "P", "type": "feature-plan"}))
        _, data = self.request("GET", "/api/preflight?refresh=1")
        items = {i["id"]: i for i in data["items"]}
        self.assertEqual(items["build-tool"]["status"], "fail")
        self.assertIn("definitely-not-a-real-tool", items["build-tool"]["detail"])
        self.assertEqual(items["test-tool"]["status"], "ok")
        self.assertNotIn("xcode", items)  # not an Apple project
        _, detail = self.request("GET", "/api/jobs/20260922-pre-1")
        self.assertIn("build-tool", [b["id"] for b in detail["blockers"]])
        _, done = self.request("GET", "/api/jobs/20260922-bug-1")
        self.assertEqual(done["blockers"], [])  # finished jobs aren't blocked by the machine

    def test_job_id_validated(self):
        res, _ = self.request("GET", "/api/jobs/..%2Fproject")
        self.assertEqual(res.status, 400)
        res, _ = self.request("GET", "/api/jobs/missing")
        self.assertEqual(res.status, 404)

    def test_startup_recheck_refreshes_models_and_build_tool_status(self):
        runtime = self.root / ".orchestrator"
        config_dir = runtime / "config"
        config_dir.mkdir(exist_ok=True)
        tool = self.root / "Unity Editor"
        (runtime / "project.json").write_text(json.dumps({
            "code_host": "git", "build_command": f'"${{UNITY_PATH:-{tool}}}" -batchmode',
            "test_command": "python3 -m unittest",
        }))
        machines = config_dir / "machines.json"
        machines.write_text(json.dumps({"machines": [
            {"name": "local", "execution_mode": "local", "models_follow_ready": True, "models": []},
            {"name": "other", "execution_mode": "remote", "models": ["manually-chosen"]},
        ]}))
        job_id = "20260922-recheck"
        (runtime / "jobs" / f"{job_id}.json").write_text(json.dumps({
            "job_id": job_id, "status": "planned", "title": "Check startup", "allowed_models": ["test-model"],
        }))
        _, before = self.request("GET", f"/api/jobs/{job_id}")
        self.assertTrue(before["startup_recheck"])
        self.assertTrue({"model-not-on-machine", "build-tool"} <= {b["id"] for b in before["blockers"]})
        tool.write_text("A placeholder that preflight must only check for executability.")
        tool.chmod(0o755)
        with patch("orchestrator.project_setup.models_ready_here", return_value=["test-model"]) as ready:
            res, after = self.request("POST", f"/api/jobs/{job_id}/startup-check", body={}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertFalse({"model-not-on-machine", "build-tool"} & {b["id"] for b in after["blockers"]})
        self.assertEqual(ready.call_count, 1)
        self.assertEqual([m["models"] for m in json.loads(machines.read_text())["machines"]],
                         [["test-model"], ["manually-chosen"]])

    def test_file_reads_are_confined_to_runtime_dir(self):
        res, data = self.request("GET", "/api/file?path=output/20260922-bug-1/brief.md")
        self.assertEqual((res.status, data["text"]), (200, "# Brief\n"))
        res, _ = self.request("GET", "/api/file?path=../../etc/passwd")
        self.assertEqual(res.status, 404)

    def test_configuration_documents_are_allowlisted_by_opaque_id(self):
        docs = self.root / "docs"
        docs.mkdir()
        guide = docs / "private-guide.md"
        guide.write_text("project-only marker\n")
        entry = next(item for item in ui.doc_entries(self.root) if item["name"] == guide.name)

        res, data = self.request("GET", f"/api/config/doc?id={entry['id']}")
        self.assertEqual((res.status, data), (200, {"name": guide.name, "text": "project-only marker\n"}))
        for invalid in ("missing", "..%2F0"):
            res, _ = self.request("GET", f"/api/config/doc?id={invalid}")
            self.assertEqual(res.status, 404)

    def test_devlogs_reports_unconfigured(self):
        _, data = self.request("GET", "/api/devlogs")
        self.assertEqual(data["sessions"]["configured"], False)
        self.assertEqual(data["pulls"], [])

    def test_switch_project_rejects_unknown_dirs(self):
        res, _ = self.request("POST", "/api/project", body={"root": "/tmp"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_project(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def spec_of(self, argv):
        return Path(argv[argv.index("--spec-file") + 1]).read_text()

    def test_new_job_writes_spec_file_and_passes_flags(self):
        argv = ui.build_new_job({"type": "feature", "summary": "Add rematch", "spec": "Details",
                                 "branch_mode": "new", "no_dispatch": True}, self.root)
        self.assertEqual(argv[4:9], ["script", "new_job.py", "feature", "--summary", "Add rematch"])
        spec = Path(argv[argv.index("--spec-file") + 1])
        self.assertTrue(spec.read_text().startswith("VISION: Add rematch\n\nADDITIONAL DETAILS:\nDetails"))
        self.assertIn(self.root / ".orchestrator" / "ui" / "specs", spec.parents)
        self.assertIn("--no-dispatch", argv)
        self.assertEqual(argv[argv.index("--branch-mode") + 1], "new")

    def test_each_job_type_is_composed_the_way_the_terminal_flow_asks_for_it(self):
        bug = self.spec_of(ui.build_new_job({"type": "bug", "summary": "Seat empty", "repro": "1. Join\n2. Background", "expected": "Seat kept"}, self.root))
        self.assertIn("REPRO STEPS:\n1. Join\n2. Background", bug)
        self.assertIn("EXPECTED BEHAVIOR:\nSeat kept", bug)
        self.assertNotIn("Anything left open", bug)  # a bug report has nothing left to decide
        design = self.spec_of(ui.build_new_job({"type": "design", "summary": "Profile screen", "vibe": "brutalist"}, self.root))
        self.assertIn("DESIGN VISION: Profile screen\nPREFERRED VIBE: brutalist", design)
        cov = self.spec_of(ui.build_new_job({"type": "coverage", "summary": "Lobby", "subsystems": "Seat service"}, self.root))
        self.assertIn("COVERAGE FOCUS: Lobby\n\nSUBSYSTEMS: Seat service", cov)

    def test_quick_is_just_the_instruction(self):
        argv = ui.build_new_job({"type": "quick", "summary": "Rename Foo to Bar\nand update docs " + "x" * 800}, self.root)
        self.assertEqual(argv[argv.index("--summary") + 1].splitlines()[0], "Rename Foo to Bar")
        self.assertNotIn("--spec-file", argv)

    def test_features_and_designs_are_told_to_choose_sensible_defaults_and_say_so(self):
        for kind in ("feature", "design"):
            self.assertIn("record each choice in `assumptions`", self.spec_of(ui.build_new_job({"type": kind, "summary": "Something"}, self.root)))
        self.assertNotIn("--spec-file", ui.build_new_job({"type": "quick", "summary": "Tweak"}, self.root))

    def test_freestyle_is_planned_as_a_feature_marked_freestyle(self):
        long = "Make the lobby feel faster\n" + "and more " * 200
        argv = ui.build_new_job({"type": "freestyle", "summary": long}, self.root)
        self.assertEqual(argv[4:7], ["script", "new_job.py", "feature"])
        self.assertIn("--freestyle", argv)
        self.assertEqual(argv[argv.index("--summary") + 1], "Make the lobby feel faster")
        spec = self.spec_of(argv)
        self.assertIn("REQUEST (in their own words", spec)
        self.assertIn("and more and more", spec)  # long requests are fine
        self.assertNotIn("Anything left open", spec)  # its own instructions, added when it's planned
        job = {"job_id": "x", "type": "feature-plan", "freestyle": True, "status": "planned"}
        (self.root / "x.json").write_text(json.dumps(job))
        summary = ui.job_summary(self.root / "x.json", job)
        self.assertEqual(summary["kind"], "Freestyle")

    def test_the_old_you_decide_toggle_is_gone(self):
        argv = ui.build_new_job({"type": "bug", "summary": "x", "recommend": True}, self.root)
        self.assertNotIn("Decision latitude", self.spec_of(argv))
        self.assertNotIn("recommend", ui.ACTIONS["new_job"].fields)

    def test_attached_logs_are_quoted_for_the_planner_and_recorded_on_the_job(self):
        logs = self.root / ".orchestrator" / "logs" / "ui"
        logs.mkdir(parents=True)
        (logs / "20260922-101010-abcdef-test.log").write_text("starting\nFAILED: seat test\n")
        params = {"type": "bug", "summary": "Seat empty", "logs": [".orchestrator/logs/ui/20260922-101010-abcdef-test.log"]}
        spec = self.spec_of(ui.build_new_job(params, self.root))
        self.assertIn("### Log: test.log", spec)
        self.assertIn("FAILED: seat test", spec)
        path = self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
        ui.UIHandler._record_attachments(path, params["_attachments"])
        self.assertEqual(json.loads(path.read_text())["last_manual_log_paths"], [".orchestrator/logs/ui/20260922-101010-abcdef-test.log"])

    def test_uploaded_references_are_listed_and_recorded_as_reference_artifacts(self):
        saved = ui.save_upload(self.root, "Login mock.PNG", b"\x89PNG\r\n")
        params = {"type": "design", "summary": "Login screen", "files": [saved["path"]]}
        spec = self.spec_of(ui.build_new_job(params, self.root))
        self.assertIn("Reference files", spec)
        self.assertIn(saved["path"], spec)
        path = self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
        ui.UIHandler._record_attachments(path, params["_attachments"])
        ref = json.loads(path.read_text())["reference_artifacts"][0]
        self.assertEqual((ref["type"], ref["path"], ref["note"]), ("image_reference", saved["path"], "Login-mock.PNG"))

    def test_uploaded_text_logs_are_treated_as_logs_not_references(self):
        saved = ui.save_upload(self.root, "crash.log", b"EXC_BAD_ACCESS at seat.swift:42\n")
        params = {"type": "bug", "summary": "Crash", "files": [saved["path"]]}
        spec = self.spec_of(ui.build_new_job(params, self.root))
        self.assertIn("EXC_BAD_ACCESS", spec)
        self.assertEqual(params["_attachments"]["refs"], [])
        self.assertEqual(params["_attachments"]["logs"], [saved["path"]])

    def test_design_links_are_listed_and_recorded_and_junk_is_refused(self):
        params = {"type": "design", "summary": "Login screen", "urls": ["https://www.figma.com/design/abc/Login", "https://example.com/mock"]}
        for junk in ("javascript:alert(1)", "not a url", "ftp://x/y"):
            with self.assertRaises(ui.UIError, msg=junk):  # said, not silently dropped
                ui.build_new_job({**params, "urls": [junk]}, self.root)
        spec = self.spec_of(ui.build_new_job(params, self.root))
        self.assertIn("https://www.figma.com/design/abc/Login", spec)
        self.assertEqual([r["type"] for r in params["_attachments"]["refs"]], ["figma_url", "url_reference"])
        path = self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
        ui.UIHandler._record_attachments(path, params["_attachments"])
        refs = json.loads(path.read_text())["reference_artifacts"]
        self.assertEqual((refs[0]["url"], refs[0]["type"], "path" in refs[0]), ("https://www.figma.com/design/abc/Login", "figma_url", False))

    def test_attachments_must_be_files_inside_the_runtime_folder(self):
        (self.root / "secret.txt").write_text("TOPSECRET")
        for rel in ("secret.txt", "../secret.txt", "/etc/hosts", ".orchestrator/nope.log"):
            with self.assertRaises(ui.UIError, msg=rel):
                ui.build_new_job({"type": "bug", "summary": "x", "logs": [rel]}, self.root)

    def test_new_job_for_a_feature_gives_the_planner_its_context(self):
        feature_store = ui.feature_store
        rt = self.root / ".orchestrator"
        feature_store.create(rt, "Auth", "Sign in", "Sources/Auth/")
        feature_store.create(rt, "Lobby", "Seats", "Sources/Lobby/", ["auth"])
        params = {"type": "feature", "summary": "Add rematch", "feature": "lobby"}
        argv = ui.build_new_job(params, self.root)
        text = Path(argv[argv.index("--spec-file") + 1]).read_text()
        self.assertIn('belongs to the feature "Lobby"', text)
        self.assertIn("Sources/Lobby/", text)
        self.assertIn("It builds on: Auth", text)
        self.assertIn("Auth: Sources/Auth/", text)  # other features' paths to stay out of
        self.assertEqual(params["_feature"], "lobby")

    def test_the_planner_is_told_which_use_case_a_feature_serves(self):
        ui.feature_store.create(self.root / ".orchestrator", "Rematch", "Ask again", serves="As a player I can ask for a rematch")
        argv = ui.build_new_job({"type": "feature", "summary": "Add rematch button", "feature": "rematch"}, self.root)
        text = Path(argv[argv.index("--spec-file") + 1]).read_text()
        self.assertIn("It serves this use case: As a player I can ask for a rematch", text)

    def test_new_job_rejects_an_unknown_feature(self):
        with self.assertRaises(ui.UIError):
            ui.build_new_job({"type": "feature", "summary": "x", "feature": "ghost"}, self.root)

    def test_new_job_for_a_feature_hands_new_job_its_feature(self):
        # new_job.py records it on the job as it's created (tests/test_e2e_workflow.py covers that side).
        ui.feature_store.create(self.root / ".orchestrator", "Lobby")
        argv = ui.build_new_job({"type": "bug", "summary": "Timer resets", "feature": "lobby"}, self.root)
        self.assertEqual(argv[argv.index("--feature") + 1], "lobby")
        self.assertNotIn("--feature", ui.build_new_job({"type": "bug", "summary": "Timer resets"}, self.root))

    def test_new_job_validates_input(self):
        with self.assertRaises(ui.UIError):
            ui.build_new_job({"type": "rm -rf", "summary": "x"}, self.root)
        with self.assertRaises(ui.UIError):
            ui.build_new_job({"type": "bug", "summary": ""}, self.root)

    def test_job_actions_resolve_job_file(self):
        argv = ui.ACTIONS["debug"].build({"job": "20260922-bug-1", "logs": "cloud:latest", "feedback": "still broken"}, self.root)
        self.assertTrue(argv[6].endswith(".orchestrator/jobs/20260922-bug-1.json"))
        self.assertEqual(argv[-4:], ["--logs", "cloud:latest", "--feedback", "still broken"])
        with self.assertRaises(ui.UIError):
            ui.ACTIONS["execute"].build({"job": "../../x"}, self.root)

    def test_logs_pull_session_validated(self):
        self.assertEqual(ui.build_logs_pull({}, self.root)[-2:], ["pull", "--latest"])
        self.assertEqual(ui.build_logs_pull({"session": "1a2b3c4d", "level": "warn"}, self.root)[-4:],
                         ["--session", "1a2b3c4d", "--level", "warn"])
        with self.assertRaises(ui.UIError):
            ui.build_logs_pull({"session": "x; rm -rf /"}, self.root)

    def test_every_action_uses_the_cli_entry_point_or_plain_git(self):
        import subprocess as sp
        sp.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"], cwd=self.root, check=True)
        sp.run(["git", "remote", "add", "origin", str(self.root / ".git" / "remote.git")], cwd=self.root, check=True)
        sp.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=self.root, check=True)
        sp.run(["git", "config", "branch.main.remote", "origin"], cwd=self.root, check=True)
        sp.run(["git", "config", "branch.main.merge", "refs/heads/main"], cwd=self.root, check=True)
        params = {"job": "20260922-bug-1", "summary": "s", "feedback": "f", "answer": "a", "change": "c", "request": "r",
                  "provider": "claude", "name": "Suite", "branch": "main", "menu": "keys", "feature": "word-score", "epic": "ep-test", "framework": "xcbeautify",
                  "id": "srv-default", "file": "AuthKey_ABC123DEFG.p8", "issuer": "6b2330c7-0203-4e58-9924-ba5c1f42e1a8",
                  "platform": "ios", "from": "The Air", "to": "local", "acknowledged": True, "ability": "codex-review", "tool": "dotnet"}
        (self.root / ".orchestrator" / "epics.json").write_text(json.dumps({"epics": [
            {"id": "ep-test", "name": "Word score", "summary": "", "status": "approved", "feature": "word-score", "requirements": [], "stories": [], "depends_on": []}]}))
        (self.root / ".orchestrator" / "features.json").write_text(json.dumps({"features": [{"id": "word-score", "name": "Word score", "status": "planned", "paths": [], "depends_on": []}]}))
        for key, action in ui.ACTIONS.items():
            if key == "git_pull":
                # Earlier builders create spec files. Pull requires a clean working tree.
                sp.run(["git", "add", "."], cwd=self.root, check=True)
                sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "Specs"], cwd=self.root, check=True)
            chosen = dict(params, name="feature/x") if key == "git_new_branch" else params
            if key == "package_update":
                (self.root / "package.json").write_text(json.dumps({"dependencies": {"left-pad": "^1.3.0"}}))
                chosen = {"ecosystem": "npm", "name": "left-pad", "manifest": "package.json"}
            if key == "check_resource":  # it looks only for something the job asks for
                path = self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
                path.write_text(json.dumps({**json.loads(path.read_text()), "required_resources": [{"id": "N-1", "name": "Client folder", "kind": "folder"}]}))
                chosen = {**params, "id": "N-1"}
            argv = action.build(chosen, self.root)
            if key == "stash_checkout":
                self.assertEqual(argv[:2], ["sh", "-c"], key)
            elif key.startswith("git_"):
                self.assertEqual(argv[0], "git", key)
            else:
                self.assertEqual(argv[:4], [sys.executable, "-P", "-m", "orchestrator"], key)

    def test_actions_run_the_package_that_serves_the_ui_not_the_projects_copy(self):
        import subprocess as sp
        server = ui.UIServer(("127.0.0.1", 0), self.root)
        try:
            env = server.child_env()
        finally:
            server.server_close()
        # A look-alike package in the project folder must not shadow the real one.
        fake = self.root / "orchestrator"
        fake.mkdir(exist_ok=True)
        (fake / "__init__.py").write_text("FAKE = True\n")
        out = sp.run([sys.executable, "-P", "-c", "import orchestrator; print(orchestrator.__file__)"],
                     cwd=self.root, env=env, capture_output=True, text=True).stdout.strip()
        self.assertEqual(Path(out).parent, Path(ui.__file__).resolve().parents[1])

    def test_config_menu_is_allowlisted(self):
        self.assertEqual(ui.build_config_menu({"menu": "fleet"}, self.root)[-2:], ["config_menu.py", "fleet"])
        for bad in ("", "fleet; rm -rf /", "../x"):
            with self.assertRaises(ui.UIError):
                ui.build_config_menu({"menu": bad}, self.root)

    def test_config_settings_roundtrip_and_validation(self):
        import subprocess as sp
        sp.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"], cwd=self.root, check=True)
        ui.config_update(self.root, "email", {"op": "add", "email": "a@b.co"})
        ui.config_update(self.root, "email", {"op": "add", "email": "a@b.co"})
        ui.config_update(self.root, "email", {
            "op": "provider", "provider": "gmail", "smtp_email": "sender@example.com",
            "smtp_password": "mail-secret",
        })
        ui.config_update(self.root, "email", {"op": "provider", "provider": "gmail", "smtp_password": ""})
        ui.config_update(self.root, "keys", {"id": "anthropic_api_key", "value": "sk-secret"})
        ui.config_update(self.root, "base-branch", {"branch": "main"})
        state = ui.config_state(self.root)
        self.assertEqual(state["email"]["recipients"], ["a@b.co"])
        self.assertTrue(state["email"]["manual"]["gmail"]["saved"])
        self.assertEqual(state["email"]["status"], "connected")
        self.assertNotIn("smtp_password", ui.read_settings(self.root))
        self.assertEqual(state["base_branch"], "main")
        self.assertNotIn("sk-secret", json.dumps(state))  # secrets never leave the server
        self.assertNotIn("mail-secret", json.dumps(state))
        self.assertTrue([k for k in state["keys"] if k["id"] == "anthropic_api_key"][0]["saved"])
        archive = ui.jobs_dir(self.root) / "archive"
        archive.mkdir(parents=True)
        archived_file = archive / "job-ready.json"
        archived_file.write_text(json.dumps({"job_id": "job-ready", "title": "Ready", "status": "completed"}))
        ui.config_update(self.root, "archived-restore", {"id": "job-ready"})
        self.assertFalse(archived_file.exists())
        self.assertTrue((ui.jobs_dir(self.root) / "job-ready.json").is_file())
        for part, body in (("email", {"op": "add", "email": "nope"}), ("keys", {"id": "evil", "value": "x"}),
                           ("email", {"op": "provider", "provider": "carrier-pigeon"}),
                           ("base-branch", {"branch": "origin/evil"}), ("archived-restore", {"id": "../x"}), ("bogus", {})):
            with self.assertRaises(ui.UIError):
                ui.config_update(self.root, part, body)

    def test_stash_checkout_keeps_branch_out_of_the_shell_string(self):
        import subprocess as sp
        sp.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"], cwd=self.root, check=True)
        argv = ui.build_stash_checkout({"branch": "main"}, self.root)
        self.assertEqual(argv[-1], "main")
        self.assertNotIn("main", argv[2])
        with self.assertRaises(ui.UIError):
            ui.build_stash_checkout({"branch": "main; rm -rf /"}, self.root)

    def test_git_actions_validate_branches(self):
        import subprocess as sp
        sp.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"], cwd=self.root, check=True)
        self.assertEqual(ui.build_git_checkout({"branch": "main"}, self.root), ["git", "checkout", "main"])
        with self.assertRaises(ui.UIError):
            ui.build_git_checkout({"branch": "origin/evil"}, self.root)
        with self.assertRaises(ui.UIError):
            ui.build_git_new_branch({"name": "bad..name"}, self.root)
        with self.assertRaises(ui.UIError):
            ui.build_git_new_branch({"name": "-rf"}, self.root)
        sp.run(["git", "remote", "add", "origin", "git@gitlab.com:team/app.git"], cwd=self.root, check=True)
        self.assertEqual(ui.build_git_push({}, self.root), ["git", "push", "-u", "origin", "main"])

    def test_revise_and_test_names_are_validated(self):
        argv = ui.build_revise({"job": "20260922-bug-1", "change": "Split helper", "where": "Lobby"}, self.root)
        self.assertEqual(argv[6:8], ["revise", str((self.root / ".orchestrator/jobs/20260922-bug-1.json"))])
        self.assertEqual(argv[-6:], ["--change", "Split helper", "--where", "Lobby", "--done-when", ""])
        with self.assertRaises(ui.UIError):
            ui.ACTIONS["test_suite"].build({"name": "x; rm -rf /"}, self.root)

    def test_revise_can_use_the_saved_brief(self):
        job = "20260922-bug-1"
        brief = self.root / ".orchestrator" / "output" / job / "brief.md"
        updated = "# Updated scope\n" + ("Include a regression check.\n" * 200)
        brief.write_text(updated)
        argv = ui.build_revise({"job": job, "from_brief": True}, self.root)
        self.assertIn("--brief-file", argv)
        self.assertEqual(Path(argv[argv.index("--brief-file") + 1]), brief)
        self.assertNotIn(updated, argv)
        brief.unlink()
        with self.assertRaisesRegex(ui.UIError, "Save the brief"):
            ui.build_revise({"job": job, "from_brief": True}, self.root)


class WorktreeBranchTests(unittest.TestCase):
    """A branch checked out in another worktree can't be switched to here; say where it is instead of git's fatal."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.root, self.other = base / "repo", base / "repo-other"
        self.root.mkdir()
        run = lambda *a, cwd=self.root: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)  # noqa: E731
        run("init", "-q", "-b", "main")
        run("-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "start")
        run("branch", "cloud-logs")
        run("branch", "feature")
        run("worktree", "add", "-q", str(self.other), "cloud-logs")

    def tearDown(self):
        self.tmp.cleanup()

    def test_branches_in_other_folders_are_found(self):
        self.assertEqual(ui.branches_elsewhere(self.root), {"cloud-logs": str(self.other)})
        self.assertEqual(ui.branches_elsewhere(self.other), {"main": str(self.root)})

    def test_switching_to_one_explains_instead_of_failing(self):
        with self.assertRaises(ui.UIError) as refused:
            ui.build_git_checkout({"branch": "cloud-logs"}, self.root)
        self.assertIn(str(self.other), str(refused.exception))
        self.assertIn("one place at a time", str(refused.exception))
        self.assertEqual(ui.build_git_checkout({"branch": "feature"}, self.root), ["git", "checkout", "feature"])

    def test_the_branch_you_switch_to_is_remembered_for_next_time(self):
        self.assertEqual(ui.last_branch(self.root), "")
        ui.build_git_checkout({"branch": "feature"}, self.root)
        self.assertEqual(ui.last_branch(self.root), "feature")
        with self.assertRaises(ui.UIError):
            ui.build_git_checkout({"branch": "cloud-logs"}, self.root)  # refused: not remembered
        self.assertEqual(ui.last_branch(self.root), "feature")
        ui.build_stash_checkout({"branch": "main"}, self.root)
        self.assertEqual(ui.last_branch(self.root), "main")
        ui.build_git_new_branch({"name": "fresh"}, self.root)
        self.assertEqual(ui.read_settings(self.root).get("last_branch"), "fresh")
        self.assertEqual(ui.last_branch(self.root), "")  # until it exists
        subprocess.run(["git", "branch", "fresh"], cwd=self.root, check=True)
        self.assertEqual(ui.last_branch(self.root), "fresh")
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        state = server[server.index("def project_state("):]
        self.assertIn('"last_branch": last_branch(root),', state[:state.index("\ndef ")])

    def test_the_page_puts_the_last_used_branch_back(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('const isLast = last === b;', js)
        self.assertIn(' (Last used)', js)
        self.assertNotIn('kind-latest', js)
        restore = js[js.index("async function restoreLastBranch"):][:2500]
        for guard in ("p.dirty_files", "p.elsewhere", "r.running", "(p.branches || []).includes(last)", "RESTORED_BRANCH.has(p.root)"):
            self.assertIn(guard, restore)
        self.assertIn('action: "git_checkout"', restore)
        self.assertIn("the branch you last used", restore)
        self.assertIn("restoreLastBranch();", js)
        self.assertIn("RESTORED_BRANCH.clear()", js[js.index("async function unlockWith"):][:800])  # signing in again
        self.assertIn("AWAY_FOR_BRANCH_MS", js)  # coming back to the tab after a while

    def test_the_page_labels_them_and_explains(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        switch = js[js.index("async function switchBranch"):][:2000]
        self.assertLess(switch.index("state.project?.elsewhere?.[branch]"), switch.index("runAction"))  # explained, never run
        self.assertIn('" (Existing workspace)"', js)
        self.assertEqual(js.count("branchOptions("), 3)  # shared groups in Home and Git
        self.assertEqual(js.count("branchOption("), 2)  # local option labels stay shared inside the groups


class JobStateTests(unittest.TestCase):
    def state(self, **job):
        return ui.job_state(job)

    def test_each_status_has_one_next_action(self):
        cases = {
            "planned": ("needs_you", "attention", "schedule"),
            "scheduled": ("working", "working", "execute"),
            "executing": ("working", "working", None),
            "completed": ("done", "done", None),
        }
        alive = {"worker_pid": os.getpid(), "worker_host": socket.gethostname()}  # "executing" means building only while a worker runs
        for status, (group, tone, action) in cases.items():
            st = self.state(status=status, **(alive if status == "executing" else {}))
            self.assertEqual((st["group"], st["tone"], st["next"] and st["next"]["action"]), (group, tone, action), status)

    def test_review_needed_offers_merge_with_a_pr_and_mark_complete_without(self):
        self.assertEqual(self.state(status="review-needed", pr_number=141)["next"]["action"], "merge")
        self.assertEqual(self.state(status="review-needed")["next"]["action"], "complete")
        self.assertTrue(ui.ACTIONS["complete"].confirm)

    def test_a_debugging_job_waiting_for_you_says_it_needs_a_fix(self):
        waiting = self.state(status="debugging")
        self.assertEqual((waiting["label"], waiting["tone"], waiting["next"]["action"]), ("Needs a fix", "attention", "debug"))

    def test_debugging_is_red_only_when_tests_fail(self):
        failing = self.state(status="debugging", test_status="tests-failed")
        self.assertEqual((failing["tone"], failing["label"], failing["next"]["action"]), ("failed", "Tests failing", "debug"))
        self.assertEqual(self.state(status="debugging")["tone"], "attention")

    def test_approvals(self):
        self.assertEqual(self.state(status="designing")["next"]["action"], "approve")
        self.assertEqual(self.state(status="planned", type="feature-plan")["next"]["label"], "Approve plan")
        self.assertEqual(self.state(status="planned", type="feature-plan")["label"], "Pending approval")  # the status; the button says what to do
        self.assertEqual(self.state(status="planned", type="feature-plan", approved=True)["next"]["action"], "schedule")
        review = self.state(status="human-needed", verification={"status": "concerns", "comments": "Missing tests"})
        self.assertEqual((review["next"]["action"], review["label"]), ("approve", "Review suggestions"))
        self.assertIn("Missing tests", review["reason"])

    def test_question_needs_an_answer(self):
        st = self.state(status="human-needed", human_clarification_question="Which lobby size?")
        self.assertEqual((st["group"], st["next"]["action"]), ("needs_you", "answer"))

    def test_kind_labels_are_plain_language(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j.json"
            path.write_text("{}")
            self.assertEqual(ui.job_summary(path, {"type": "bug-fix"})["kind"], "Bug fix")
            self.assertEqual(ui.job_summary(path, {"type": "test-audit"})["kind"], "Tests")


class LinkedLogTests(unittest.TestCase):
    def test_directories_expand_to_log_files_and_cloud_refs_are_described(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            pull = root / ".orchestrator" / "output" / "cloud_logs" / "20260921-1a2b"
            pull.mkdir(parents=True)
            (pull / "cloud.log").write_text("x")
            entry = ui.resolve_linked_log(root, ".orchestrator/output/cloud_logs/20260921-1a2b")
            self.assertEqual(entry["files"], ["output/cloud_logs/20260921-1a2b/cloud.log"])
            self.assertEqual(ui.resolve_linked_log(root, "cloud:latest")["files"], [])
            self.assertIn("Newest device launch", ui.resolve_linked_log(root, "cloud:latest")["label"])
            self.assertEqual(ui.resolve_linked_log(root, "/etc")["files"], [])


class JobDetailExtrasTests(unittest.TestCase):
    def test_docs_changes_and_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            (root / ".orchestrator" / "project.json").write_text(json.dumps({"project_name": "Demo", "git_remote": "git@github.com:acme/app.git"}))
            job_file = root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
            job = json.loads(job_file.read_text())
            job.update({"pr_number": 141, "issue_number": 12, "ai_modified_files": ["App/Lobby.swift"], "builder_hypothesis": "Stale presence"})
            job_file.write_text(json.dumps(job))
            (root / ".orchestrator" / "output" / "20260922-bug-1" / "builder_summary.md").write_text("Did the thing")
            detail = ui.job_detail(root, "20260922-bug-1")
        self.assertEqual([d["title"] for d in detail["docs"]], ["Brief", "Builder summary"])
        self.assertEqual(detail["changes"]["files"], ["App/Lobby.swift"])
        self.assertEqual(detail["changes"]["hypothesis"], "Stale presence")
        self.assertEqual(detail["links"], [
            {"label": "Issue #12", "url": "https://github.com/acme/app/issues/12"},
            {"label": "Pull request #141", "url": "https://github.com/acme/app/pull/141"},
        ])

    def test_job_detail_carries_the_four_state_verification_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            job_file = root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
            job = json.loads(job_file.read_text())
            job.update({"status": "review-needed", "test_status": "passed"})
            job_file.write_text(json.dumps(job))
            detail = ui.job_detail(root, "20260922-bug-1")
        self.assertIn("verification_status", detail)
        found = detail["verification_status"]
        self.assertIn(found["state"], ("verified", "checking", "failed", "incomplete", "blocked", "outdated", "decision"))
        self.assertEqual(found["headline"], {"verified": "Verified", "checking": "Checking", "failed": "Tests failed",
                                              "incomplete": "Verification incomplete", "blocked": "Verification blocked",
                                              "outdated": "Verification outdated", "decision": "Decision needed"}[found["state"]])

    def test_repo_web_url_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            for remote, expected in [("git@github.com:acme/app.git", "https://github.com/acme/app"),
                                     ("https://github.com/acme/app", "https://github.com/acme/app"),
                                     ("https://token@github.com/acme/app.git", "https://github.com/acme/app"),
                                     ("not a url", None)]:
                (root / ".orchestrator" / "project.json").write_text(json.dumps({"git_remote": remote}))
                self.assertEqual(ui.repo_web_url(root), expected, remote)

    def test_git_state(self):
        import subprocess as sp
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_project(root)
            sp.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
            sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "first"], cwd=root, check=True)
            (root / "tracked.txt").write_text("a")
            sp.run(["git", "add", "tracked.txt"], cwd=root, check=True)
            sp.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "add"], cwd=root, check=True)
            (root / "tracked.txt").write_text("b")  # " M tracked.txt": leading space on the first line
            (root / "new.txt").write_text("x")
            g = ui.git_state(root)
        self.assertIn({"status": "M", "path": "tracked.txt"}, g["changes"])
        self.assertEqual((g["branch"], g["upstream"], g["branches"]), ("main", None, ["main"]))
        self.assertIn("add", g["last_commit"])
        self.assertIn({"status": "??", "path": "new.txt"}, g["changes"])


class PtySessionTests(unittest.TestCase):
    def collect(self, session, until, timeout=10):
        offset, out = 0, b""
        deadline = time.time() + timeout
        while time.time() < deadline:
            offset, data, finished = session.read(offset, timeout=0.5)
            out += data
            if until(out) or finished:
                return out, finished
        return out, False

    def test_runs_in_a_real_tty_and_takes_input(self):
        script = "import os; print('tty', os.isatty(0)); print('got', input('name? '))"
        with tempfile.TemporaryDirectory() as tmp:
            session = ui.PtySession("t1", "test", "Test", [sys.executable, "-c", script], Path(tmp), dict(os.environ))
            out, _ = self.collect(session, lambda o: b"name?" in o)
            self.assertIn(b"tty True", out)
            session.write(b"alice\r")
            out, finished = self.collect(session, lambda o: False)
            self.assertTrue(finished)
            self.assertIn(b"got alice", out)
            self.assertEqual(session.exit_code, 0)

    def test_last_line_drops_braille_spinner_frames(self):
        script = "print('\\u280b 8s')"
        with tempfile.TemporaryDirectory() as tmp:
            session = ui.PtySession("t0", "test", "Test", [sys.executable, "-c", script], Path(tmp), dict(os.environ))
            self.collect(session, lambda o: False)
            self.assertEqual(session._last_line(), "8s")

    def test_has_controlling_terminal_for_getpass(self):
        script = "import os; fd = os.open('/dev/tty', os.O_RDWR); os.write(fd, b'ctty ok\\n')"
        with tempfile.TemporaryDirectory() as tmp:
            session = ui.PtySession("t2", "test", "Test", [sys.executable, "-c", script], Path(tmp), dict(os.environ))
            out, finished = self.collect(session, lambda o: False)
            self.assertTrue(finished)
            self.assertIn(b"ctty ok", out)

    def test_disk_full_during_transcript_io_does_not_leave_a_run_running(self):
        import errno
        import threading
        class FullDisk:
            def __init__(self, fail):
                self.fail = fail
            def write(self, data):
                if self.fail == "write":
                    raise OSError(errno.ENOSPC, "No space left on device")
            def flush(self):
                if self.fail == "flush":
                    raise OSError(errno.ENOSPC, "No space left on device")
            def close(self):
                if self.fail == "close":
                    raise OSError(errno.ENOSPC, "No space left on device")
        for operation in ("write", "flush", "close"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as tmp:
                errors, released = [], []
                with patch.object(Path, "open", return_value=FullDisk(operation)), patch.object(threading, "excepthook", errors.append):
                    session = ui.PtySession("disk-full", "test", "Test",
                        [sys.executable, "-c", "print('work completed', flush=True)"],
                        Path(tmp), dict(os.environ), transcript=Path(tmp) / "run.log", on_exit=lambda: released.append(True))
                    out, finished = self.collect(session, lambda _: False, timeout=2)
                    session._proc.wait(timeout=5)
                self.assertTrue(finished, f"{operation} failure left the run running")
                self.assertEqual(session.exit_code, 0)
                self.assertIsNotNone(session.ended)
                self.assertIn(b"work completed", out)
                self.assertEqual(errors, [])
                session._settled.wait(5)  # the gate is released right after the run is seen to be over
                self.assertEqual(released, [True])
                self.assertIn(b"Run log could not be saved", out)

    def test_stop_still_finishes_when_the_transcript_disk_is_full(self):
        import errno
        class FullDisk:
            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")
            def flush(self):
                pass
            def close(self):
                raise OSError(errno.ENOSPC, "No space left on device")
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "open", return_value=FullDisk()):
            session = ui.PtySession("stop-disk-full", "test", "Test",
                [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)"],
                Path(tmp), dict(os.environ), transcript=Path(tmp) / "run.log")
            try:
                output, _ = self.collect(session, lambda out: b"Run log could not be saved" in out, timeout=2)
                self.assertIn(b"ready", output)
                session.stop()
                _, finished = self.collect(session, lambda _: False, timeout=5)
                self.assertTrue(finished)
                self.assertTrue(session.stopped)
                self.assertNotEqual(session.exit_code, 0)
                self.assertIsNotNone(session.ended)
            finally:
                if session._proc.poll() is None:
                    session._proc.kill()
                session._proc.wait(timeout=5)

    def test_stop_terminates_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = ui.PtySession("t3", "test", "Test", [sys.executable, "-c", "import time; time.sleep(60)"],
                                    Path(tmp), dict(os.environ))
            session.stop()
            _, finished = self.collect(session, lambda o: False)
            self.assertTrue(finished)
            self.assertNotEqual(session.exit_code, 0)

    def test_late_reader_catches_up_from_offset_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = ui.PtySession("t4", "test", "Test", [sys.executable, "-c", "print('early')"], Path(tmp), dict(os.environ))
            self.collect(session, lambda o: False)
            _, data, finished = session.read(0, timeout=0)
            self.assertIn(b"early", data)
            self.assertTrue(finished)


class RunApiTests(ServerTestCase):
    def test_start_stream_and_input(self):
        echo = ui.Action("Echo", lambda p, r: [sys.executable, "-c", "print('ready'); print('you said', input())"])
        with patch.dict(ui.ACTIONS, {"echo": echo}):
            res, data = self.request("POST", "/api/runs", body={"action": "echo"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 201)
        sid = data["run"]["id"]
        session = self.server.sessions.get(sid)
        deadline = time.time() + 10
        while b"ready" not in session.read(0, 0.2)[1] and time.time() < deadline:
            pass
        res, _ = self.request("POST", f"/api/runs/{sid}/input", body={"data": "hi\r"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.request("GET", f"/api/runs/{sid}/stream?offset=0", headers={"Authorization": "Bearer test-token"})
        stream = conn.getresponse()
        self.assertEqual(stream.getheader("Content-Type"), "text/event-stream")
        text = stream.read().decode()
        conn.close()
        chunks = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ") and '"data"' in line]
        output = b"".join(base64.b64decode(c["data"]) for c in chunks)
        self.assertIn(b"you said hi", output)
        self.assertIn("event: end", text)
        transcript = list((self.root / ".orchestrator" / "logs" / "ui").glob(f"{sid}-echo.log"))
        self.assertEqual(len(transcript), 1)

    def test_output_endpoint_follows_a_run_with_plain_requests(self):
        # Tunnels that hold back event streams (Cloudflare's free ones) still carry ordinary requests.
        slow = ui.Action("Slow", lambda p, r: [sys.executable, "-u", "-c",
                                               "import time; print('first'); time.sleep(1.5); print('second')"])
        with patch.dict(ui.ACTIONS, {"slow": slow}):
            _, data = self.request("POST", "/api/runs", body={"action": "slow"}, headers=UI_HEADERS)
        sid, offset, output, started, finished, exit_code = data["run"]["id"], 0, b"", time.time(), False, None
        arrivals = []
        while not finished and time.time() - started < 20:
            res, out = self.request("GET", f"/api/runs/{sid}/output?offset={offset}&wait=5")
            self.assertEqual(res.status, 200)
            offset, finished, exit_code = out["offset"], out["finished"], out["exit_code"]
            chunk = base64.b64decode(out["data"])
            if chunk:
                arrivals.append((time.time() - started, chunk))
            output += chunk
        self.assertTrue(finished)
        self.assertEqual(exit_code, 0)
        self.assertIn(b"first", output)
        self.assertIn(b"second", output)
        # "first" arrived on its own, before "second" was printed: the wait ends when there is something new
        self.assertIn(b"first", arrivals[0][1])
        self.assertNotIn(b"second", arrivals[0][1])
        self.assertLess(arrivals[0][0], 1.2)

    def test_output_endpoint_rules(self):
        res, _ = self.request("GET", "/api/runs/nope/output?offset=0", auth=False)
        self.assertEqual(res.status, 401)
        quick = ui.Action("Quick", lambda p, r: [sys.executable, "-c", "print('x')"])
        with patch.dict(ui.ACTIONS, {"quick": quick}):
            _, data = self.request("POST", "/api/runs", body={"action": "quick"}, headers=UI_HEADERS)
        sid = data["run"]["id"]
        res, out = self.request("GET", f"/api/runs/{sid}/output?offset=abc")
        self.assertEqual(res.status, 400)
        res, out = self.request("GET", f"/api/runs/{sid}/output?offset=0&wait=9999")  # capped, and returns as soon as it finishes
        self.assertEqual(res.status, 200)
        self.assertTrue(out["finished"] or out["data"])

    def test_run_page_uses_polling_through_a_tunnel_and_the_stream_locally(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("backend ? followByPolling(", js)
        self.assertIn("followByStream(", js)
        polling = js[js.index("function followByPolling"):][:1400]
        self.assertIn("runs/${id}/output?offset=${offset}&wait=", polling)
        self.assertNotIn("EventSource", polling)

    def test_run_starts_at_requested_terminal_size(self):
        probe = ui.Action("Size", lambda p, r: [sys.executable, "-c",
                                                "import os; s = os.get_terminal_size(); print('size', s.columns, s.lines)"])
        with patch.dict(ui.ACTIONS, {"size": probe}):
            _, data = self.request("POST", "/api/runs", body={"action": "size", "cols": 48, "rows": 20}, headers=UI_HEADERS)
        session = self.server.sessions.get(data["run"]["id"])
        out, deadline = b"", time.time() + 10
        while b"size" not in out and time.time() < deadline:
            out = session.read(0, 0.2)[1]
        self.assertIn(b"size 48 20", out)

    def wait_finished(self, sid, timeout=10):
        session = self.server.sessions.get(sid)
        deadline = time.time() + timeout
        while session.running and time.time() < deadline:
            time.sleep(0.05)
        return session

    def test_job_runs_are_titled_and_linked_to_their_job(self):
        noop = ui.Action("Run fix", lambda p, r: [sys.executable, "-c", "pass"], fields=["job"])
        with patch.dict(ui.ACTIONS, {"noop": noop}):
            _, data = self.request("POST", "/api/runs", body={"action": "noop", "params": {"job": "20260922-bug-1"}}, headers=UI_HEADERS)
        self.assertEqual(data["run"]["title"], "Run fix · Lobby seat stays empty")
        self.assertEqual(data["run"]["job"], "20260922-bug-1")
        _, detail = self.request("GET", "/api/jobs/20260922-bug-1")
        self.assertEqual([r["id"] for r in detail["runs"]], [data["run"]["id"]])

    def test_retry_keeps_the_request_identity_and_cannot_launch_twice(self):
        from orchestrator import pending_requests
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "first", {"summary": "example", "feature": "independent-feature", "idempotency_key": "draft-1"})
        fake = ui.Action("New job", lambda p, r: [sys.executable, "-c", "pass"])
        path = "/api/new-job/unfinished/first/restart"
        with patch.dict(ui.ACTIONS, {"new_job": fake}):
            response, data = self.request("POST", path, body={}, headers=UI_HEADERS)
            self.assertEqual(response.status, 201, data)
            self.wait_finished(data["run"]["id"])
            repeated, _ = self.request("POST", path, body={}, headers=UI_HEADERS)
            self.assertEqual(repeated.status, 404)
        _, result = self.request("GET", "/api/new-job/unfinished")
        self.assertEqual(result["history"][0]["id"], "first")
        self.assertEqual(result["requests"][0]["request_id"], "draft:draft-1")

    def test_paused_request_archive_preserves_inputs_and_restores_without_retry(self):
        from orchestrator import pending_requests
        runtime = self.root / ".orchestrator"
        params = {"summary": "Docs: Resolve documentation gaps", "spec": "Private input", "type": "freestyle"}
        for key in ("first", "paused"):
            pending_requests.save(runtime, key, params)
        url = "/api/new-job/unfinished"
        def post(op):
            return self.request("POST", url + "/paused/" + op, body={}, headers=UI_HEADERS)[0].status
        with patch.object(ui.UIHandler, "_is_owner", return_value=False):
            self.assertEqual(post("archive"), 403)
        with patch.object(self.server.sessions, "list", return_value=[{"id": "first", "running": True}]):
            self.assertEqual(post("archive"), 409)
        self.assertEqual(post("archive"), 200)
        _, data = self.request("GET", url)
        self.assertEqual(data["requests"], [])
        self.assertEqual([item["id"] for item in data["archived"]], ["paused"])
        self.assertNotIn("Private input", str(data["archived"]))
        self.assertEqual(post("restart"), 404)
        self.assertEqual(post("restore"), 200)
        _, data = self.request("GET", url)
        self.assertEqual(data["archived"], [])
        self.assertEqual(len(data["requests"][0]["attempts"]), 2)
        self.assertFalse(data["planning"])
        self.assertEqual(pending_requests.get(runtime, "paused")["params"], params)

    def test_planning_retry_requires_review_of_existing_work_and_dismiss_retains_history(self):
        from orchestrator import pending_requests
        runtime = self.root / ".orchestrator"
        folder = ui.jobs_dir(self.root)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "existing.json").write_text(json.dumps({"job_id":"existing","title":"Snake engine","status":"planned","feature":"engine"}))
        pending_requests.save(runtime, "failed", {"summary":"Build Snake","type":"freestyle","feature":"engine"})
        _, data = self.request("GET", "/api/new-job/unfinished")
        self.assertIn("existing", data["requests"][0]["candidate_job_ids"])
        response, data = self.request("POST", "/api/new-job/unfinished/failed/restart", body={}, headers=UI_HEADERS)
        self.assertEqual(response.status, 409, data)
        self.assertIsNotNone(pending_requests.get(runtime,"failed"))
        response, _ = self.request("POST", "/api/new-job/unfinished/failed/dismiss", body={}, headers=UI_HEADERS)
        self.assertEqual(response.status, 200)
        _, data = self.request("GET", "/api/new-job/unfinished")
        self.assertEqual(data["requests"], [])
        self.assertEqual(data["history"][0]["id"], "failed")

    def test_remote_shared_work_requires_reconciliation_and_proven_lineage_is_archived(self):
        from orchestrator import pending_requests
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "remote-request", {"summary":"Build Snake","feature":"remote-feature"})
        shared = {"jobs":[{"job_id":"remote-job","machine":"MacBook Pro","title":"Snake engine","feature":"remote-feature"}]}
        with patch.object(ui.job_sync, "shared_jobs", return_value=shared):
            _, data = self.request("GET", "/api/new-job/unfinished")
            self.assertEqual(data["requests"][0]["candidate_job_ids"], ["remote-job"])
            response, _ = self.request("POST", "/api/new-job/unfinished/remote-request/restart", body={}, headers=UI_HEADERS)
            self.assertEqual(response.status, 409)
            shared["jobs"][0]["planning_request_id"] = "remote-request"
            _, data = self.request("GET", "/api/new-job/unfinished")
            self.assertEqual(data["requests"], [])
            self.assertEqual(data["history"][0]["id"], "remote-request")

    def test_new_job_run_reports_the_job_it_created(self):
        jobs = self.root / ".orchestrator" / "jobs"
        script = f"""
import json, os, time
from pathlib import Path
time.sleep(0.3)
jobs = Path({str(jobs)!r})
(jobs / "new-1.json").write_text(json.dumps({{"title": "x", "planning_run_id": os.environ["ORCHESTRATOR_RUN_ID"]}}))
(jobs / "other.json").write_text(json.dumps({{"title": "x", "planning_run_id": "other-run"}}))
"""
        fake = ui.Action("New job", lambda p, r: [sys.executable, "-c", script])
        with patch.dict(ui.ACTIONS, {"new_job": fake}):
            _, data = self.request("POST", "/api/runs", body={"action": "new_job"}, headers=UI_HEADERS)
        self.wait_finished(data["run"]["id"])
        time.sleep(1.2)
        _, runs = self.request("GET", "/api/runs")
        self.assertEqual(runs["runs"][0]["result_job"], "new-1")

    def test_coverage_job_run_is_titled_coverage_expanding(self):
        fake = ui.Action("New job", lambda p, r: [sys.executable, "-c", "import time; time.sleep(0.1)"])
        with patch.dict(ui.ACTIONS, {"new_job": fake}):
            _, data = self.request("POST", "/api/runs", body={"action": "new_job", "params": {"type": "coverage", "summary": "Improve test coverage"}}, headers=UI_HEADERS)
        self.assertEqual(data["run"]["title"], "Coverage expanding")
        self.wait_finished(data["run"]["id"])

    def test_jobs_list_marks_jobs_with_a_running_run(self):
        sleeper = ui.Action("Run fix", lambda p, r: [sys.executable, "-c", "import time; time.sleep(30)"], fields=["job"])
        with patch.dict(ui.ACTIONS, {"sleep": sleeper}):
            self.request("POST", "/api/runs", body={"action": "sleep", "params": {"job": "20260922-bug-1"}}, headers=UI_HEADERS)
        _, data = self.request("GET", "/api/jobs")
        self.assertTrue(data["jobs"][0]["active_run"])

    def test_unknown_action_rejected(self):
        res, data = self.request("POST", "/api/runs", body={"action": "shell", "params": {"cmd": "ls"}}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("Unknown action", data["error"])

    def test_auth_endpoint_valid_token_sets_cookie(self):
        res, data = self.request("POST", "/api/auth", body={"token": "test-token"}, headers=UI_HEADERS, auth=False)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        cookie = res.getheader("Set-Cookie")
        self.assertIn("orchestrator_ui=test-token", cookie)
        self.assertIn("HttpOnly", cookie)

    def test_auth_endpoint_invalid_token_rejected(self):
        res, data = self.request("POST", "/api/auth", body={"token": "wrong"}, headers=UI_HEADERS, auth=False)
        self.assertEqual(res.status, 401)
        self.assertIn("Invalid access token", data["error"])

    def test_auth_endpoint_valid_id_token(self):
        with patch("orchestrator.web.server.verify_firebase_id_token", return_value={"email": "tester@example.com"}), \
             patch("orchestrator.web.server.allowed_auth_sources", return_value={"tester@example.com": "git"}):
            res, data = self.request("POST", "/api/auth", body={"id_token": "valid-id-token"}, headers=UI_HEADERS, auth=False)
            self.assertEqual(res.status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(data["email"], "tester@example.com")
            cookie = res.getheader("Set-Cookie")
            self.assertIn(f"orchestrator_ui={data['token']}", cookie)
            self.assertNotIn("test-token", cookie)

    def test_auth_endpoint_unauthorized_email(self):
        with patch("orchestrator.web.server.verify_firebase_id_token", return_value={"email": "intruder@example.com"}), \
             patch("orchestrator.web.server.allowed_auth_sources", return_value={"owner@example.com": "git"}):
            res, data = self.request("POST", "/api/auth", body={"id_token": "some-id-token"}, headers=UI_HEADERS, auth=False)
            self.assertEqual(res.status, 403)
            self.assertIn("not authorized", data["error"])

    def test_auth_refuses_accounts_without_a_verified_email(self):
        # e.g. a GitHub account whose email is missing, or one the provider hasn't verified
        for info, expected in (({"email": ""}, "didn't share an email"),
                               ({"email": "tester@example.com", "emailVerified": False}, "isn't verified")):
            with patch("orchestrator.web.server.verify_firebase_id_token", return_value=info), \
                 patch("orchestrator.web.server.allowed_auth_sources", return_value={"tester@example.com": "git"}):
                res, data = self.request("POST", "/api/auth", body={"id_token": "t"}, headers=UI_HEADERS, auth=False)
                self.assertEqual(res.status, 403, info)
                self.assertIn(expected, data["error"])

    def test_auth_is_closed_when_no_emails_are_allowed(self):
        with patch("orchestrator.web.server.verify_firebase_id_token", return_value={"email": "anyone@example.com"}), \
             patch("orchestrator.web.server.allowed_auth_sources", return_value={}):
            res, data = self.request("POST", "/api/auth", body={"id_token": "t"}, headers=UI_HEADERS, auth=False)
            self.assertEqual(res.status, 403)
            self.assertIn("sign-in is closed", data["error"])
        # the access token path is unaffected
        res, _ = self.request("POST", "/api/auth", body={"token": "test-token"}, headers=UI_HEADERS, auth=False)
        self.assertEqual(res.status, 200)

    def test_allowed_emails_can_be_managed_and_report_their_source(self):
        with patch.dict(os.environ, {"ORCHESTRATOR_ALLOWED_EMAILS": "env@example.com"}):
            ui.config_update(self.root, "allowed-email", {"op": "add", "email": "New@Example.com"})
            sources = ui.allowed_auth_sources(self.root)
            self.assertEqual(sources["env@example.com"], "environment")
            self.assertEqual(sources["new@example.com"], "settings")
            with self.assertRaises(ui.UIError):  # can't remove what this page didn't add
                ui.config_update(self.root, "allowed-email", {"op": "remove", "email": "env@example.com"})
            with self.assertRaises(ui.UIError):
                ui.config_update(self.root, "allowed-email", {"op": "add", "email": "not-an-email"})
            ui.config_update(self.root, "allowed-email", {"op": "remove", "email": "new@example.com"})
            self.assertNotIn("new@example.com", ui.allowed_auth_sources(self.root))

    def test_auth_logout_clears_cookie(self):
        res, data = self.request("POST", "/api/auth/logout", body={}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        cookie = res.getheader("Set-Cookie")
        self.assertIn("Max-Age=0", cookie)

    def test_projects_endpoint_lists_all_projects_and_active(self):
        res, data = self.request("GET", "/api/projects")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["active"], str(ui.safe_resolve(self.root)))
        active_proj = next(p for p in data["projects"] if p["root"] == str(ui.safe_resolve(self.root)))
        self.assertTrue(active_proj["active"])
        self.assertIn("source_type", active_proj)
        self.assertEqual(active_proj["source_type"], "local")

    def test_detect_project_source_github_and_local(self):
        s_type, s_label, repo = ui.detect_project_source(self.root)
        self.assertEqual(s_type, "local")
        self.assertEqual(s_label, "Local")

        s_type, s_label, repo = ui.detect_project_source(self.root, {"github_repo": "my-org/my-project"})
        self.assertEqual(s_type, "github")
        self.assertEqual(s_label, "GitHub Tracked")
        self.assertEqual(repo, "my-org/my-project")

        s_type, s_label, repo = ui.detect_project_source(self.root, {"git_remote": "git@github.com:my-org/my-project.git"})
        self.assertEqual(s_type, "github")
        self.assertEqual(s_label, "GitHub Tracked")
        self.assertEqual(repo, "my-org/my-project")

        s_type, s_label, repo = ui.detect_project_source(self.root, {"git_remote": "https://github.com/my-org/my-project"})
        self.assertEqual(s_type, "github")
        self.assertEqual(s_label, "GitHub Tracked")
        self.assertEqual(repo, "my-org/my-project")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                ["gh", "repo", "view"], 0, stdout=json.dumps({"nameWithOwner": "my-org/my-project"}), stderr=""
            )
            s_type, s_label, repo = ui.detect_project_source(self.root.parent / "nonexistent")
            self.assertEqual(s_type, "github")
            self.assertEqual(repo, "my-org/my-project")

    def test_projects_add_and_forget(self):
        other_dir = self.root.parent / "other_project"
        make_project(other_dir)
        res, data = self.request("POST", "/api/projects/add", body={"root": str(other_dir), "name": "Other"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])

        res, data = self.request("GET", "/api/projects")
        self.assertTrue(any(p["root"] == str(ui.safe_resolve(other_dir)) for p in data["projects"]))

        res, data = self.request("DELETE", "/api/projects", body={"root": str(other_dir)}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertFalse(any(p["root"] == str(ui.safe_resolve(other_dir)) for p in data["projects"]))

    def test_all_projects_info_preserves_github_source_when_local_fs_is_inaccessible(self):
        other_dir = self.root.parent / "restricted_project"
        other_dir.mkdir(parents=True, exist_ok=True)
        ui.remember_project(other_dir, "Restricted", active=False, source_type="github", source_label="GitHub Tracked", github_repo="my-org/restricted")
        info = ui.all_projects_info(self.root)
        matched = next((p for p in info if p["name"] == "Restricted"), None)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["source_type"], "github")
        self.assertEqual(matched["github_repo"], "my-org/restricted")

    def test_projects_scan_finds_projects(self):
        other_dir = self.root.parent / "scanned_project"
        make_project(other_dir)
        res, data = self.request("POST", "/api/projects/scan", body={"paths": [str(self.root.parent)]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        discovered = data["discovered"]
        self.assertTrue(any(p["root"] == str(ui.safe_resolve(other_dir)) for p in discovered))

    def test_projects_scan_asks_about_projects_at_once_and_stops_at_a_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for n in range(6):
                (base / f"p{n}" / ".git").mkdir(parents=True)
            def slow(root, *_args, **kwargs):
                self.assertFalse(kwargs.get("guess_github", True))  # a scan never asks GitHub to guess by folder name
                time.sleep(0.4)
                return "github", "GitHub Tracked", f"me/{root.name}"
            with patch.object(ui, "detect_project_source", side_effect=slow), \
                 patch.object(ui, "get_project_languages", return_value=[{"name": "Swift"}]):
                started = time.monotonic()
                found = ui.scan_for_projects([base])
                self.assertLess(time.monotonic() - started, 1.5)  # six 0.4s lookups at once, not 2.4s in a row
                self.assertEqual(len(found), 6)
                self.assertTrue(all(p["source_type"] == "github" and p["languages"] for p in found))
                started = time.monotonic()
                found = ui.scan_for_projects([base], details_budget=0.05)
                self.assertLess(time.monotonic() - started, 0.4)  # the time limit wins
                self.assertEqual(len(found), 6)  # everything found is still listed, just without the details
                self.assertTrue(all(p["source_type"] == "local" and p["languages"] == [] for p in found))

    def test_the_scan_dialog_stops_waiting_and_offers_to_try_again(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        scan = js[js.index("const showScanResults"):][:1400]
        self.assertIn('signal: AbortSignal.timeout(60000)', scan)
        self.assertIn("data-project-scan-retry", scan)
        self.assertIn('if (event.target.closest("[data-project-scan-retry]")) { showScanResults(); return; }', js)

    def test_scan_local_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "App.swift").write_text("A" * 3000)
            (tmp_path / "script.py").write_text("B" * 1000)
            langs = ui.scan_local_languages(tmp_path)
            self.assertEqual(len(langs), 2)
            self.assertEqual(langs[0]["name"], "Swift")
            self.assertEqual(langs[0]["percent"], 75.0)
            self.assertEqual(langs[0]["color"], "#F05138")
            self.assertEqual(langs[1]["name"], "Python")
            self.assertEqual(langs[1]["percent"], 25.0)
            self.assertEqual(langs[1]["color"], "#3572A5")

    def test_get_project_languages_github_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_output = json.dumps({"Swift": 8000, "Python": 2000})
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=["gh"], returncode=0, stdout=fake_output, stderr=""
                )
                langs = ui.get_project_languages(tmp_path, github_repo="test-owner/test-repo")
                self.assertEqual(len(langs), 2)
                self.assertEqual(langs[0]["name"], "Swift")
                self.assertEqual(langs[0]["percent"], 80.0)
                self.assertEqual(langs[1]["name"], "Python")
                self.assertEqual(langs[1]["percent"], 20.0)

    def test_state_and_projects_include_languages(self):
        res, data = self.request("GET", "/api/state")
        self.assertEqual(res.status, 200)
        self.assertIn("languages", data["project"])
        self.assertIsInstance(data["project"]["languages"], list)

        res, data = self.request("GET", "/api/projects")
        self.assertEqual(res.status, 200)
        self.assertTrue(len(data["projects"]) > 0)
        for p in data["projects"]:
            self.assertIn("languages", p)
            self.assertIsInstance(p["languages"], list)

    def test_opening_workspace_does_not_scan_inactive_projects(self):
        inactive = self.root.resolve() / "inactive"
        inactive.mkdir()
        ui.remember_project(inactive, "Inactive", active=False)
        original = ui.project_kind

        def check_kind(path, config):
            self.assertNotEqual(path, inactive)
            return original(path, config)

        with patch.object(ui, "project_kind", side_effect=check_kind), \
             patch.object(ui, "auto_discover_local_projects") as discover:
            res, data = self.request("GET", "/api/state")
        self.assertEqual(res.status, 200)
        self.assertIn(str(inactive), [p["root"] for p in data["project"]["recent"]])
        discover.assert_not_called()

    def test_job_export_zip_endpoint(self):
        res, data = self.request("GET", "/api/jobs/20260922-bug-1/export-zip")
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "application/zip")
        self.assertIn("20260922-bug-1-export.zip", res.getheader("Content-Disposition", ""))
        zip_bytes = io.BytesIO(data)
        with zipfile.ZipFile(zip_bytes, "r") as zf:
            names = zf.namelist()
            self.assertIn("20260922-bug-1/job.json", names)

    def test_visual_checks_endpoint(self):
        res, data = self.request("GET", "/api/visual-checks")
        self.assertEqual(res.status, 200)
        self.assertIn("checks", data)
        self.assertIsInstance(data["checks"], list)

    def test_config_models_update(self):
        body = {
            "models": {
                "architect": "claude-3-7-sonnet",
                "planner": "gpt-4o",
                "builder": "claude-3-5-sonnet",
                "reviewer": "claude-3-7-sonnet"
            }
        }
        res, data = self.request("POST", "/api/config/models", body=body, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        state = ui.config_state(self.root)
        self.assertEqual(state["models"]["architect"], "claude-3-7-sonnet")

    def test_config_role_prompts_update(self):
        body = {
            "id": "architect",
            "content": 'Custom architect system instructions. Reply as JSON with "status" and "comments".'
        }
        res, data = self.request("POST", "/api/config/role-prompts", body=body, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        state = ui.config_state(self.root)
        architect_prompt = next(p for p in state["role_prompts"] if p["id"] == "architect")
        self.assertTrue(architect_prompt["customized"])
        self.assertIn("Custom architect system instructions", architect_prompt["content"])

    def test_role_prompts_start_from_the_built_in_text_and_unchanged_saves_are_not_overrides(self):
        state = ui.config_state(self.root)
        reviewer = next(p for p in state["role_prompts"] if p["id"] == "reviewer")
        self.assertFalse(reviewer["custom"])
        self.assertIn("reviewer agent", reviewer["content"])  # the editor opens on the standard definition
        res, _ = self.request("POST", "/api/config/role-prompts", body={"id": "reviewer", "content": reviewer["content"]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertFalse((ui.runtime_dir(self.root) / "prompts" / "reviewer.md").exists())
        res, _ = self.request("POST", "/api/config/role-prompts", body={"id": "reviewer", "content": reviewer["content"] + "\nAlso check accessibility."}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        state = ui.config_state(self.root)
        reviewer = next(p for p in state["role_prompts"] if p["id"] == "reviewer")
        self.assertTrue(reviewer["custom"])
        self.assertIn("Also check accessibility.", reviewer["content"])

    def test_architect_edits_the_plan_verifier_and_saves_must_keep_the_response_fields(self):
        state = ui.config_state(self.root)
        architect = next(p for p in state["role_prompts"] if p["id"] == "architect")
        self.assertEqual(architect["file"], "verifier.md")  # the "Senior Architect Review" of a plan, not the agent-loop lead
        res, data = self.request("POST", "/api/config/role-prompts", body={"id": "architect", "content": "Be strict."}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn('"status"', data["error"])
        self.assertFalse((ui.runtime_dir(self.root) / "prompts" / "verifier.md").exists())
        for role in ("planner", "builder"):
            res, _ = self.request("POST", "/api/config/role-prompts", body={"id": role, "content": "Do it well."}, headers=UI_HEADERS)
            self.assertEqual(res.status, 400, role)
        res, _ = self.request("POST", "/api/config/role-prompts", body={"id": "reviewer", "content": "Review kindly."}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)  # the reviewer replies in free markdown

    def test_config_fleet_actions(self):
        res, data = self.request("POST", "/api/config/fleet", body={
            "op": "add", "name": "build-mac-1", "ssh_target": "user@mac1", "repo_path": "/Users/user/repo", "mode": "remote"
        }, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        state = ui.config_state(self.root)
        mac = next(m for m in state["machines"] if m["name"] == "build-mac-1")
        self.assertEqual(mac["ssh_target"], "user@mac1")
        self.assertTrue(mac["enabled"])

        res, data = self.request("POST", "/api/config/fleet", body={"op": "toggle", "name": "build-mac-1"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        state = ui.config_state(self.root)
        mac = next(m for m in state["machines"] if m["name"] == "build-mac-1")
        self.assertFalse(mac["enabled"])

        res, data = self.request("POST", "/api/config/fleet", body={"op": "remove", "name": "build-mac-1"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        state = ui.config_state(self.root)
        self.assertFalse(any(m["name"] == "build-mac-1" for m in state["machines"]))

    def test_config_firebase_update(self):
        body = {
            "firebase_app_id": "1:123456:ios:abcdef",
            "firebase_tester_groups": "internal-testers"
        }
        res, data = self.request("POST", "/api/config/firebase", body=body, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        state = ui.config_state(self.root)
        self.assertEqual(state["firebase"]["app_id"], "1:123456:ios:abcdef")
        self.assertEqual(state["firebase"]["tester_groups"], "internal-testers")



class JobChatEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def completed(self, stdout, returncode=0, stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)

    def test_chat_stores_the_exchange_on_the_job(self):
        with patch.object(ui.subprocess, "run", return_value=self.completed("noise\n<<<ORCHESTRATOR-REPLY>>>\nIt was needed.\n")):
            res, data = self.request("POST", f"/api/jobs/{self.JOB}/chat", body={"message": "Why?"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertEqual([m["text"] for m in data["conversation"]], ["Why?", "It was needed."])
        res, detail = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual(len(detail["job"]["conversation"]), 2)

    def test_model_failure_is_reported_and_nothing_is_saved(self):
        with patch.object(ui.subprocess, "run", return_value=self.completed("", 1, "No model is available.\n")):
            res, data = self.request("POST", f"/api/jobs/{self.JOB}/chat", body={"message": "Why?"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 502)
        res, detail = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertNotIn("conversation", detail["job"])

    def test_empty_message_is_rejected(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/chat", body={"message": " "}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)

    def test_chat_requires_the_ui_header(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/chat", body={"message": "hi"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))


class InboxEndpointTests(ServerTestCase):
    def test_lists_what_needs_you_and_counts_it_in_state(self):
        res, data = self.request("GET", "/api/inbox")
        self.assertEqual(res.status, 200)
        self.assertEqual([i["job_id"] for i in data["here"]], ["20260922-bug-1"])
        self.assertEqual(data["here"][0]["next"]["action"], "debug")
        self.assertEqual(data["count"], 1)
        _, state = self.request("GET", "/api/state")
        self.assertEqual(state["inbox_count"], 1)

    def test_other_projects_show_up_after_the_active_one(self):
        other = Path(self.tmp.name) / "other"
        make_project(other)
        ui.remember_project(other, "Other")
        _, data = self.request("GET", "/api/inbox")
        self.assertEqual(data["count"], 1)  # only this project's count
        self.assertEqual([(i["project"]["name"], i["job_id"]) for i in data["elsewhere"]], [("Other", "20260922-bug-1")])

    def test_a_job_in_the_middle_of_a_run_is_not_waiting_on_you(self):
        with patch.object(ui.SessionManager, "running_job_ids", return_value={"20260922-bug-1"}):
            _, data = self.request("GET", "/api/inbox")
        self.assertEqual(data["here"], [])


class WebhookNotificationTests(ServerTestCase):
    URL = "https://hooks.slack.com/services/T000/B000/hook-token-4821"

    def post_hook(self, body):
        return self.request("POST", "/api/config/webhook", body=body, headers=UI_HEADERS)

    def test_save_never_echoes_the_url_and_clear_removes_it(self):
        res, _ = self.post_hook({"op": "set", "url": self.URL})
        self.assertEqual(res.status, 200)
        _, config = self.request("GET", "/api/config")
        self.assertEqual(config["webhook"], {"set": True, "host": "hooks.slack.com", "paused": False})
        self.assertNotIn("hook-token-4821", json.dumps(config))
        self.post_hook({"op": "clear"})
        _, config = self.request("GET", "/api/config")
        self.assertEqual(config["webhook"], {"set": False, "host": "", "paused": False})

    def test_slack_oauth_connects_and_disconnects_the_existing_alert_sender(self):
        from urllib.parse import parse_qs, urlsplit

        origin = ui.HOSTED_ORIGINS[0]
        headers = {**UI_HEADERS, "Origin": origin}
        webhook = "https://hooks.slack.com/services/T123/B456/secret-value"
        with patch.dict(os.environ, {
            "ORCHESTRATOR_SLACK_CLIENT_ID": "client",
            "ORCHESTRATOR_SLACK_CLIENT_SECRET": "client-secret",
            "ORCHESTRATOR_SLACK_REDIRECT_URI": origin + "/slack-auth.html",
        }):
            self.assertNotIn("ORCHESTRATOR_SLACK_CLIENT_SECRET", self.server.child_env())
            self.assertEqual(self.post_hook({"op": "set", "url": self.URL})[0].status, 200)
            res, _ = self.request("POST", "/api/config/webhook/authorize", {}, headers=headers, auth=False)
            self.assertEqual(res.status, 401)
            res, started = self.request("POST", "/api/config/webhook/authorize", {}, headers=headers)
            self.assertEqual(res.status, 200, started)
            state = parse_qs(urlsplit(started["url"]).query)["state"][0]
            with patch.object(ui.slack_alerts, "_exchange", return_value={
                "team": {"name": "Workspace"},
                "incoming_webhook": {"url": webhook, "channel": "#builds",
                                     "configuration_url": "https://workspace.slack.com/services/B456"},
            }):
                res, data = self.request("POST", "/api/config/webhook/complete", {"state": state, "code": "code"}, headers=headers)
            self.assertEqual(res.status, 200, data)
            _, config = self.request("GET", "/api/config")
            self.assertEqual(config["webhook"]["workspace"], "Workspace")
            self.assertEqual(config["webhook"]["channel"], "#builds")
            self.assertNotIn("secret-value", json.dumps(config))
            with patch.object(ui.notifier, "post_webhook") as post:
                self.assertEqual(self.post_hook({"op": "test"})[0].status, 200)
            self.assertEqual(post.call_args.args[0], webhook)
            self.assertEqual(self.post_hook({"op": "clear"})[0].status, 200)
            _, config = self.request("GET", "/api/config")
            self.assertFalse(config["webhook"]["set"])
            self.assertEqual(config["webhook"]["manage_url"], "https://workspace.slack.com/services/B456")
            self.assertEqual(self.post_hook({"op": "test"})[0].status, 400)

    def test_rejects_non_https_and_test_without_a_webhook(self):
        res, _ = self.post_hook({"op": "set", "url": "http://hooks.example/x"})
        self.assertEqual(res.status, 400)
        res, _ = self.post_hook({"op": "test"})
        self.assertEqual(res.status, 400)

    def test_test_message_is_posted_and_failures_are_reported(self):
        self.post_hook({"op": "set", "url": self.URL})
        with patch.object(ui.notifier, "post_webhook") as post:
            res, _ = self.post_hook({"op": "test"})
        self.assertEqual(res.status, 200)
        self.assertEqual(post.call_args[0][0], self.URL)
        self.assertIn("Test notification", post.call_args[0][1]["text"])
        with patch.object(ui.notifier, "post_webhook", side_effect=ui.notifier.NotifyError("The webhook answered 404")):
            res, data = self.post_hook({"op": "test"})
        self.assertEqual(res.status, 502)
        self.assertIn("404", data["error"])

    def test_watcher_announces_only_new_items_and_posts_them(self):
        ui.write_settings(self.root, {"notification_webhook": self.URL})
        tracker = ui.notifier.Tracker()
        self.assertEqual(self.server.notify_once(tracker), [])  # seeds with the job already waiting
        (self.root / ".orchestrator" / "jobs" / "20260923-bug-2.json").write_text(json.dumps(
            {"title": "Crash on launch", "type": "bug", "status": "failed"}))
        with patch.object(ui.notifier, "post_webhook") as post:
            events = self.server.notify_once(tracker)
            again = self.server.notify_once(tracker)
        self.assertEqual([e["path"] for e in events], ["#/jobs/20260923-bug-2"])
        self.assertEqual(again, [])
        self.assertEqual(post.call_count, 1)
        self.assertIn("Crash on launch", post.call_args[0][1]["text"])

    def test_watcher_tracks_but_sends_nothing_without_a_webhook(self):
        tracker = ui.notifier.Tracker()
        self.server.notify_once(tracker)
        (self.root / ".orchestrator" / "jobs" / "20260923-bug-2.json").write_text(json.dumps({"title": "X", "type": "bug", "status": "failed"}))
        with patch.object(ui.notifier, "post_webhook") as post:
            events = self.server.notify_once(tracker)
        self.assertEqual(len(events), 1)
        post.assert_not_called()

    def test_background_watcher_delivers_and_stops_with_the_server(self):
        ui.write_settings(self.root, {"notification_webhook": self.URL})
        with patch.object(ui.notifier, "post_webhook") as post:
            thread = self.server.start_notifier(interval=0.05)
            (self.root / ".orchestrator" / "jobs" / "20260923-bug-2.json").write_text(json.dumps({"title": "Boom", "type": "bug", "status": "failed"}))
            deadline = time.time() + 5
            while not post.called and time.time() < deadline:
                time.sleep(0.05)
        self.assertTrue(post.called)
        self.server._stopping.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())

    def test_mac_desktop_notifications_default_on_and_can_be_turned_off(self):
        _, config = self.request("GET", "/api/config")
        self.assertTrue(config["desktop_notifications"])
        res, _ = self.request("POST", "/api/config/desktop", body={"enabled": False}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertIs(ui.read_settings(self.root)["desktop_notifications"], False)
        _, config = self.request("GET", "/api/config")
        self.assertFalse(config["desktop_notifications"])
        self.request("POST", "/api/config/desktop", body={"enabled": True}, headers=UI_HEADERS)
        self.assertNotIn("desktop_notifications", ui.read_settings(self.root))  # on is the default, so nothing is stored

    def test_pausing_keeps_the_webhook_but_stops_sending_until_resumed(self):
        self.post_hook({"op": "set", "url": self.URL})
        tracker = ui.notifier.Tracker()
        self.server.notify_once(tracker)
        self.assertEqual(self.post_hook({"op": "pause"})[0].status, 200)
        _, state = self.request("GET", "/api/state")
        self.assertEqual(state["alerts"], {"webhook": True, "webhook_paused": True})
        (self.root / ".orchestrator" / "jobs" / "20260923-bug-2.json").write_text(json.dumps({"title": "Quiet", "type": "bug", "status": "failed"}))
        with patch.object(ui.notifier, "post_webhook") as post:
            events = self.server.notify_once(tracker)
        self.assertEqual(len(events), 1)  # still tracked, so resuming doesn't replay it
        post.assert_not_called()
        self.post_hook({"op": "resume"})
        (self.root / ".orchestrator" / "jobs" / "20260923-bug-3.json").write_text(json.dumps({"title": "Loud", "type": "bug", "status": "failed"}))
        with patch.object(ui.notifier, "post_webhook") as post:
            self.server.notify_once(tracker)
        self.assertEqual(post.call_count, 1)
        self.assertIn("Loud", post.call_args[0][1]["text"])

    def test_pause_needs_a_webhook_and_saving_or_clearing_one_resets_it(self):
        res, data = self.post_hook({"op": "pause"})
        self.assertEqual(res.status, 400)
        self.assertIn("Save a webhook first", data["error"])
        self.post_hook({"op": "set", "url": self.URL})
        self.post_hook({"op": "pause"})
        self.post_hook({"op": "set", "url": self.URL})  # a new webhook starts sending
        self.assertFalse(ui.read_settings(self.root).get("notification_webhook_paused"))
        self.post_hook({"op": "pause"})
        self.post_hook({"op": "clear"})
        self.assertNotIn("notification_webhook_paused", ui.read_settings(self.root))

    def test_state_says_whether_the_webhook_is_on_without_revealing_it(self):
        _, state = self.request("GET", "/api/state")
        self.assertEqual(state["alerts"], {"webhook": False, "webhook_paused": False})
        ui.write_settings(self.root, {"notification_webhook": self.URL})
        _, state = self.request("GET", "/api/state")
        self.assertEqual(state["alerts"], {"webhook": True, "webhook_paused": False})
        self.assertNotIn("hook-token-4821", json.dumps(state))

    def test_state_carries_the_inbox_items_the_browser_notifies_from(self):
        _, state = self.request("GET", "/api/state")
        self.assertEqual([(i["id"].split(":")[0], i["hash"]) for i in state["inbox"]], [("job", "#/jobs/20260922-bug-1")])


class TestCaseViewTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def setUp(self):
        super().setUp()
        ui._TEST_SCAN_CACHE.clear()
        tests_dir = self.root / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_seat.py").write_text("def test_keeps_seat():\n    pass\n\n# TC-1-03\ndef test_other():\n    pass\n")
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job["plan"] = {"test_cases": [
            {"id": "TC-1-01", "area": "Lobby", "title": "Seat kept", "type": "unit", "expected": "Seat stays", "tests": ["test_keeps_seat"], "steps": ["a"]},
            {"id": "TC-1-02", "area": "Lobby", "title": "Rejoin flow", "type": "integration", "expected": "Rejoins", "tests": ["test_not_written_yet"]},
            {"id": "TC-1-03", "area": "Lobby", "title": "Marked by id", "type": "unit", "expected": "ok"},
            {"id": "TC-1-04", "area": "Lobby", "title": "No test", "type": "ui", "expected": "ok"},
            {"id": "TC-1-05", "area": "Device", "title": "Check on phone", "type": "manual", "expected": "ok"},
        ]}
        path.write_text(json.dumps(job))

    def test_job_detail_reports_each_cases_coverage(self):
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        view = data["test_cases"]
        self.assertEqual({c["id"]: c["status"] for c in view["cases"]},
                         {"TC-1-01": "covered", "TC-1-02": "planned", "TC-1-03": "covered", "TC-1-04": "unassigned", "TC-1-05": "manual"})
        summary = view["summary"]
        self.assertEqual((summary["covered"], summary["planned"], summary["unassigned"], summary["manual"], summary["automated"]), (2, 1, 1, 1, 4))
        self.assertEqual(summary["covered_pct"], 50.0)
        # Cases saved with the older unit/integration/ui/manual names read as the eight standard categories.
        self.assertEqual({t: n for t, n in summary["by_type"].items() if n},
                         {"functionality": 2, "integration": 1, "user-interface": 1, "user-acceptance": 1})
        self.assertEqual(len(summary["by_type"]), 8)
        covered = next(c for c in view["cases"] if c["id"] == "TC-1-01")
        self.assertTrue(covered["found_in"][0].endswith("test_seat.py"))

    def test_job_without_cases_has_an_empty_view(self):
        path = self.root / ".orchestrator" / "jobs" / "20260923-feature-2.json"
        path.write_text(json.dumps({"title": "Old job", "type": "feature", "status": "planned"}))
        _, data = self.request("GET", "/api/jobs/20260923-feature-2")
        self.assertEqual(data["test_cases"]["cases"], [])
        self.assertIsNone(data["test_cases"]["summary"]["covered_pct"])

    def test_library_endpoint_reads_the_repos_case_files(self):
        lib = self.root / "docs" / "test-cases" / "lobby"
        lib.mkdir(parents=True)
        (lib / "TC-9-01.json").write_text(json.dumps({"id": "TC-9-01", "area": "Lobby", "title": "From library", "type": "unit", "expected": "ok", "tests": ["test_keeps_seat"]}))
        _, data = self.request("GET", "/api/test-cases")
        self.assertEqual([(c["id"], c["status"]) for c in data["cases"]], [("TC-9-01", "covered")])

    def test_scan_is_reused_between_requests(self):
        with patch.object(ui.test_case_lib, "scan_tests", wraps=ui.test_case_lib.scan_tests) as scan:
            self.request("GET", f"/api/jobs/{self.JOB}")
            self.request("GET", "/api/test-cases")
        self.assertEqual(scan.call_count, 1)

    def test_library_post_create_edit_and_delete(self):
        # Create
        res, data = self.request("POST", "/api/test-cases", body={
            "op": "create",
            "area": "Auth",
            "title": "Validate JWT token",
            "type": "unit",
            "priority": "high",
            "expected": "Returns active user payload",
            "tests": ["test_jwt_validation"],
        }, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(any(c["id"] == "TC-0-01" and c["title"] == "Validate JWT token" for c in data["cases"]))
        auth_file = self.root / "docs" / "test-cases" / "auth" / "TC-0-01.json"
        self.assertTrue(auth_file.exists())
        saved = json.loads(auth_file.read_text())
        self.assertEqual(saved["title"], "Validate JWT token")
        self.assertEqual(saved["priority"], "high")

        # Edit
        res, data = self.request("POST", "/api/test-cases", body={
            "op": "edit",
            "id": "TC-0-01",
            "area": "Security",
            "title": "Validate JWT and expiry",
            "expected": "Returns active user or error",
        }, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertFalse(auth_file.exists())
        sec_file = self.root / "docs" / "test-cases" / "security" / "TC-0-01.json"
        self.assertTrue(sec_file.exists())
        saved_sec = json.loads(sec_file.read_text())
        self.assertEqual(saved_sec["title"], "Validate JWT and expiry")
        self.assertEqual(saved_sec["area"], "Security")

        # Delete
        res, data = self.request("POST", "/api/test-cases", body={"op": "delete", "id": "TC-0-01"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertFalse(sec_file.exists())
        self.assertFalse(any(c["id"] == "TC-0-01" for c in data["cases"]))

    def test_library_post_validation_errors(self):
        res, data = self.request("POST", "/api/test-cases", body={"op": "create", "title": ""}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("title and an expected result", data["error"])

        res, data = self.request("POST", "/api/test-cases", body={"op": "delete", "id": ""}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("Which test case?", data["error"])


class DeliveryEndpointTests(ServerTestCase):
    def test_release_preview_and_creation_use_the_configured_base_branch(self):
        with patch.object(ui.releases, "options", return_value={"suggested_tag": "v0.1.0"}) as preview:
            res, out = self.request("GET", "/api/delivery/release")
        self.assertEqual(res.status, 200)
        preview.assert_called_once_with(self.root, "main")
        result = {"tag": "v0.1.0", "commit": "a" * 40, "pushed": False, "created": True}
        with patch.object(ui.releases, "create", return_value=result) as create:
            res, out = self.request("POST", "/api/delivery/release", body={"tag": "v0.1.0", "commit": "a" * 40, "push": False}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        create.assert_called_once_with(self.root, "main", "v0.1.0", "a" * 40, push=False)
        self.assertEqual(out["tag"], "v0.1.0")

    def test_release_rejects_invalid_publish_flag_before_mutation(self):
        with patch.object(ui.releases, "create") as create:
            res, _ = self.request("POST", "/api/delivery/release", body={"tag": "v0.1.0", "commit": "a" * 40, "push": "yes"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        create.assert_not_called()

    def test_release_conflict_is_reported_without_success(self):
        with patch.object(ui.releases, "create", side_effect=ui.releases.ReleaseError("Base branch changed")):
            res, out = self.request("POST", "/api/delivery/release", body={"tag": "v0.1.0", "commit": "a" * 40}, headers=UI_HEADERS)
        self.assertEqual(res.status, 409)
        self.assertIn("Base branch changed", out["error"])

    def setUp(self):
        super().setUp()
        ui._GH_CACHE.clear()

    def test_reports_receipts_ready_jobs_and_pipeline(self):
        delivered = self.root / ".orchestrator" / "output" / "delivery"
        delivered.mkdir(parents=True)
        (delivered / "20260922-bug-0.json").write_text(json.dumps({"status": "delivered", "job_id": "20260922-bug-0", "version": "2.1", "build": "40", "groups": "internal", "branch": "ai/issue-0"}))
        job = self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json"
        data = json.loads(job.read_text())
        data["status"] = "review-needed"
        job.write_text(json.dumps(data))
        rows = [{"name": "CI", "status": "completed", "conclusion": "success", "url": "https://x/1", "headBranch": "main"}]
        with patch.object(ui.subprocess, "run", wraps=ui.subprocess.run) as run:
            real = ui.subprocess.run

            def fake(argv, *a, **k):
                if argv[0] == "gh":
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
                return real(argv, *a, **k)

            run.side_effect = fake
            res, out = self.request("GET", "/api/delivery")
        self.assertEqual(res.status, 200)
        self.assertEqual((out["testers"]["latest"]["version"], out["testers"]["latest"]["build"]), ("2.1", "40"))
        self.assertEqual([j["id"] for j in out["ready"]], ["20260922-bug-1"])
        self.assertEqual(out["pipeline"]["runs"][0]["tone"], "done")
        self.assertIsNone(out["live"])  # the fixture isn't a git repo

    def test_without_gh_the_pipeline_is_marked_unavailable(self):
        real = ui.subprocess.run

        def fake(argv, *a, **k):
            if argv[0] == "gh":
                raise FileNotFoundError("gh")
            return real(argv, *a, **k)

        with patch.object(ui.subprocess, "run", side_effect=fake):
            res, out = self.request("GET", "/api/delivery")
        self.assertEqual(res.status, 200)
        self.assertEqual(out["pipeline"], {"available": False, "runs": []})

    def test_gh_results_are_cached_between_requests(self):
        calls = []
        real = ui.subprocess.run

        def fake(argv, *a, **k):
            if argv[0] == "gh":
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
            return real(argv, *a, **k)

        with patch.object(ui.subprocess, "run", side_effect=fake):
            self.request("GET", "/api/delivery")
            self.request("GET", "/api/delivery")
        self.assertEqual(len(calls), 1)

    def test_invite_link_is_saved_validated_and_shown_for_sharing(self):
        res, _ = self.request("POST", "/api/config/firebase", body={"firebase_invite_url": "http://insecure.example/i/1"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        link = "https://appdistribution.firebase.dev/i/abc123"
        res, _ = self.request("POST", "/api/config/firebase", body={"firebase_app_id": "1:2:ios:a", "firebase_invite_url": link}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        _, out = self.request("GET", "/api/delivery")
        self.assertEqual(out["testers"]["invite_url"], link)
        _, config = self.request("GET", "/api/config")
        self.assertEqual(config["firebase"]["invite_url"], link)
        self.request("POST", "/api/config/firebase", body={"firebase_invite_url": ""}, headers=UI_HEADERS)
        _, out = self.request("GET", "/api/delivery")
        self.assertEqual(out["testers"]["invite_url"], "")

    def test_secrets_are_not_in_the_payload(self):
        ui.write_settings(self.root, {"firebase_app_id": "1:23:ios:abc", "firebase_service_account_path": "/secret/key.json", "firebase_tester_groups": "qa, friends"})
        _, out = self.request("GET", "/api/delivery")
        self.assertEqual(out["testers"]["groups"], ["qa", "friends"])
        self.assertNotIn("/secret/key.json", json.dumps(out))


class MeasureEndpointTests(ServerTestCase):
    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def setUp(self):
        super().setUp()
        self.post("/api/features", {"name": "Lobby"})

    def kpi(self, **extra):
        return self.post("/api/features/lobby/kpis", {"op": "add", "name": "Seat claims", "event": "seat_claimed", "target": 60, **extra})

    def wait_task(self, task):
        for _ in range(100):
            _, data = self.request("GET", f"/api/product/task/{task}")
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("the task never finished")

    def suggest(self, answers, feature="lobby"):
        replies = iter(answers)
        prompts = []

        def fake(handler, root, prompt, model="", timeout=150):
            prompts.append(prompt)
            return next(replies)

        with patch.object(ui.UIHandler, "_model_call", fake):
            res, started = self.post(f"/api/features/{feature}/kpis/suggest", {})
            if res.status != 202:
                return res, started, prompts
            return res, self.wait_task(started["task"]), prompts

    def test_auto_fill_suggests_one_kpi_for_review_and_saves_nothing(self):
        good = '{"name": "Seat claim rate", "event": "lobby_seat_claimed", "direction": "up", "target": 60, "unit": "%", "why": "Seats show people playing."}'
        res, task, prompts = self.suggest([good])
        self.assertEqual((res.status, task["status"]), (202, "done"), task)
        self.assertEqual(task["result"]["event"], "lobby_seat_claimed")
        self.assertEqual(task["result"]["why"], "Seats show people playing.")
        self.assertIn("Feature: Lobby", prompts[0])
        _, data = self.request("GET", "/api/analytics")
        self.assertEqual(data["features"][0]["kpis"], [])  # shown for review; only adding it saves it

    def test_auto_fill_retries_once_then_reports_a_readable_error(self):
        good = '{"name": "Seat claim rate", "event": "lobby_seat_claimed", "direction": "up"}'
        _, task, prompts = self.suggest(["sorry, no", good])
        self.assertEqual(task["status"], "done")
        self.assertEqual(len(prompts), 2)
        self.assertIn("could not be used", prompts[1])
        _, task, _ = self.suggest(["nope", "still nope"])
        self.assertEqual(task["status"], "error")
        self.assertIn("add the KPI yourself", task["error"])

    def test_auto_fill_does_not_repeat_an_existing_kpi_and_checks_the_feature(self):
        self.kpi()
        _, task, prompts = self.suggest(['{"name": "Again", "event": "seat_claimed", "direction": "up"}'] * 2)
        self.assertEqual(task["status"], "error")
        self.assertIn("- Seat claims (event seat_claimed)", prompts[0])
        self.assertEqual(self.suggest([], feature="ghost")[0].status, 404)
        res, _ = self.request("POST", "/api/features/lobby/kpis/suggest", {})
        self.assertEqual(res.status, 403)  # another site can't start a model run

    def test_provider_setup_never_echoes_the_key_and_blank_keeps_it(self):
        res, _ = self.post("/api/config/analytics", {"op": "set", "provider": "mixpanel", "key": "SECRET-TOKEN", "region": "eu"})
        self.assertEqual(res.status, 200)
        _, data = self.request("GET", "/api/analytics")
        self.assertEqual((data["provider"], data["provider_name"], data["key_set"], data["region"]), ("mixpanel", "Mixpanel", True, "eu"))
        self.assertEqual(data.get("dashboard_url"), "https://eu.mixpanel.com/project")
        self.assertIsInstance(data.get("mixpanel_mcp"), list)
        self.assertIn("mixpanel", data.get("provider_mcp", {}))
        self.assertNotIn("SECRET-TOKEN", json.dumps(data))
        self.post("/api/config/analytics", {"op": "set", "provider": "mixpanel", "key": "", "region": "us"})
        self.assertEqual(ui.read_settings(self.root)["analytics_key"], "SECRET-TOKEN")
        self.post("/api/config/analytics", {"op": "clear"})
        _, data = self.request("GET", "/api/analytics")
        self.assertEqual((data["provider"], data["key_set"]), ("", False))

    def test_set_requires_a_known_provider_and_a_key(self):
        self.assertEqual(self.post("/api/config/analytics", {"op": "set", "provider": "nope", "key": "k"})[0].status, 400)
        self.assertEqual(self.post("/api/config/analytics", {"op": "set", "provider": "posthog"})[0].status, 400)
        self.assertEqual(self.post("/api/config/analytics", {"op": "test"})[0].status, 400)

    def test_connection_test_uses_the_saved_key_and_regional_host(self):
        self.post("/api/config/analytics", {"op": "set", "provider": "amplitude", "key": "K1", "region": "eu"})
        with patch.object(ui.analytics, "send_test") as send:
            res, _ = self.post("/api/config/analytics", {"op": "test"})
        self.assertEqual(res.status, 200)
        self.assertEqual(send.call_args[0], ("amplitude", "K1", "https://api.eu.amplitude.com"))
        with patch.object(ui.analytics, "send_test", side_effect=ui.analytics.AnalyticsError("Amplitude rejected the key (401)")):
            res, data = self.post("/api/config/analytics", {"op": "test"})
        self.assertEqual(res.status, 502)
        self.assertIn("401", data["error"])

    def metric(self) -> dict:
        _, data = self.request("GET", "/api/analytics")
        return json.loads(json.dumps(data))["features"][0]["kpis"][0]

    def test_mixpanel_numbers_connect_and_reach_the_metrics_through_the_api(self):
        from orchestrator import integrations
        kpi: dict = {}
        def mixpanel(url, *args, **kwargs):
            if "/insights?" in url:
                return {"series": {"Claims": {"all": 72}}}
            return ["x"] if "/events/names?" in url else {"data": {"values": {"seat_claimed": {"2026-12-27": 4}}}}
        with patch.object(integrations, "http_json", mixpanel):
            res, data = self.post("/api/integrations/mixpanel/connect", {"values": {"username": "orc", "secret": "HIDDEN-ONE", "project": "12"}})
            self.assertEqual((res.status, json.loads(json.dumps(data))["who"]), (200, "Project 12 (US)"))
            self.kpi(report="https://mixpanel.com/project/12/app/insights#report/456")
            for _ in range(100):
                kpi = self.metric()
                if kpi["reading"]["state"] != "reading":
                    break
                time.sleep(0.05)
        self.assertEqual((kpi["report"], kpi["reading"]["state"], kpi["reading"]["events"]), ("456", "receiving", 4))
        self.assertEqual((kpi["status"]["state"], kpi["status"]["latest"]["value"]), ("on-track", 72.0))
        self.assertNotIn("HIDDEN-ONE", json.dumps(self.request("GET", "/api/analytics")[1]) + json.dumps(self.request("GET", "/api/integrations")[1]))
        self.assertEqual(self.post("/api/features/lobby/kpis", {"op": "add", "name": "x", "event": "other_event", "report": "nonsense"})[0].status, 400)
        self.post("/api/integrations/mixpanel/disconnect", {})
        self.assertEqual(self.metric()["reading"], {})

    def test_kpi_lifecycle_through_the_api(self):
        _, data = self.kpi()
        kpi = data["features"][0]["kpis"][0]
        self.assertEqual((kpi["event"], kpi["status"]["state"]), ("seat_claimed", "no-data"))
        _, data = self.post("/api/features/lobby/kpis", {"op": "measure", "kpi": kpi["id"], "value": 72, "decision": "keep", "note": "week 1"})
        self.assertEqual(data["features"][0]["kpis"][0]["status"]["state"], "on-track")
        _, data = self.post("/api/features/lobby/kpis", {"op": "delete", "kpi": kpi["id"]})
        self.assertEqual(data["features"][0]["kpis"], [])

    def test_kpi_validation_errors(self):
        self.assertEqual(self.kpi(event="Bad Event")[0].status, 400)
        self.assertEqual(self.post("/api/features/lobby/kpis", {"op": "measure", "kpi": "ghost", "value": 1})[0].status, 404)
        self.assertEqual(self.post("/api/features/nope/kpis", {"op": "add", "name": "x", "event": "ok_event"})[0].status, 404)

    def test_tracking_plan_is_written_into_the_repo(self):
        self.kpi()
        res, data = self.post("/api/analytics/plan", {})
        self.assertEqual((res.status, data["path"]), (200, "docs/analytics/tracking-plan.md"))
        self.assertIn("`seat_claimed`", (self.root / data["path"]).read_text())

    def test_new_job_for_a_feature_with_kpis_must_emit_their_events(self):
        self.kpi()
        self.post("/api/config/analytics", {"op": "set", "provider": "posthog", "key": "k"})
        argv = ui.build_new_job({"type": "feature", "summary": "Add rematch", "feature": "lobby"}, self.root)
        text = Path(argv[argv.index("--spec-file") + 1]).read_text()
        self.assertIn("`seat_claimed`", text)
        self.assertIn("PostHog integration", text)


class HealthEndpointTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        ui._GH_CACHE.clear()
        ui._TEST_SCAN_CACHE.clear()

    def get_health(self):
        real = ui.subprocess.run

        def fake(argv, *a, **k):
            if argv[0] == "gh":
                raise FileNotFoundError("gh")
            return real(argv, *a, **k)

        with patch.object(ui.subprocess, "run", side_effect=fake):
            return self.request("GET", "/api/health")

    def items(self, data):
        return {i["id"]: i for i in data["items"]}

    def test_a_bare_project_is_told_what_is_missing_in_priority_order(self):
        res, data = self.get_health()
        self.assertEqual(res.status, 200)
        items = self.items(data)
        self.assertEqual(data["next"], "prd")
        self.assertEqual((items["prd"]["status"], items["instructions"]["status"], items["repo"]["status"], items["delivery"]["status"]),
                         ("todo", "todo", "todo", "todo"))
        self.assertEqual(data["stage"], "Building")  # the fixture has one job

    def test_technical_debt_follows_the_base_branch_without_changing_readiness(self):
        before = self.get_health()[1]
        self.assertEqual(before["technical_debt"]["status"], "unavailable")

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                                  cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q", "-b", "main")
        (self.root / ".quality-gate.json").write_text('{"oversized_file_lines": 4}')
        source = self.root / "calculator.py"
        source.write_text("\n".join(f"VALUE_{n} = {n}" for n in range(6)) + "\n")
        git("add", "--", ".quality-gate.json", "calculator.py")
        git("commit", "-qm", "Seed a hotspot")
        base = git("rev-parse", "HEAD")
        git("checkout", "-qb", "ai/repair")
        source.write_text("VALUES = range(6)\n")
        git("commit", "-qam", "Simplify on a job branch")

        res, data = self.get_health()
        self.assertEqual(res.status, 200)
        self.assertEqual(data["total"], before["total"])
        self.assertEqual(data["technical_debt"]["commit"], base)
        self.assertEqual([row["path"] for row in data["technical_debt"]["hotspots"]], ["calculator.py"])
        self.assertNotIn(str(self.root), json.dumps(data["technical_debt"]))

    def test_code_quality_endpoint_uses_base_branch_resolver_and_links_active_jobs(self):
        def git(*args):
            return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                                  cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

        git("init", "-q", "-b", "main")
        (self.root / ".quality-gate.json").write_text('{"oversized_file_lines": 4}')
        (self.root / "calc.py").write_text("\n".join(f"V_{i} = {i}" for i in range(6)) + "\n")
        git("add", "--", ".quality-gate.json", "calc.py")
        git("commit", "-qm", "Main hotspot")
        git("checkout", "-qb", "develop")
        (self.root / "develop_big.py").write_text("\n".join(f"D_{i} = {i}" for i in range(8)) + "\n")
        git("add", "--", "develop_big.py")
        git("commit", "-qm", "Develop hotspot")
        dev_head = git("rev-parse", "HEAD")

        # Override base branch via global_base_branch in settings (project.json remains main)
        settings_path = ui.settings_path(self.root)
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings["global_base_branch"] = "develop"
        settings_path.write_text(json.dumps(settings))

        # Active remediation job for develop_big.py
        job_path = self.root / ".orchestrator" / "jobs" / "20260922-rem-1.json"
        job = json.loads((self.root / ".orchestrator" / "jobs" / "20260922-bug-1.json").read_text())
        job.update(id="20260922-rem-1", job_id="20260922-rem-1", title="Refactor develop_big.py",
                   remediation_target={"path": "develop_big.py", "category": "size", "baseline_value": 8, "target_value": 4})
        job_path.write_text(json.dumps(job))

        res, data = self.request("GET", "/api/code-quality")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["branch"], "develop")
        self.assertEqual(data["commit"], dev_head)
        by_path = {h["path"]: h for h in data["hotspots"]}
        self.assertIn("develop_big.py", by_path)
        self.assertEqual(by_path["develop_big.py"]["job"]["id"], "20260922-rem-1")

    def test_prd_platforms_features_and_tests_are_read_from_the_project(self):
        (self.root / "docs" / "product").mkdir(parents=True)
        text = prd_mod.replace_section(prd_mod.template("X"), "pitch", "A thing.\n\nBuilt for: iOS app, Backend / API")
        text = prd_mod.replace_section(prd_mod.replace_section(text, "who", "Friends"), "features", "- One")
        (self.root / "docs" / "product" / "prd.md").write_text(text)
        (self.root / "AGENTS.md").write_text("# rules")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_a.py").write_text("def test_a():\n    pass\n")
        ui.feature_store.create(self.root / ".orchestrator", "Lobby")
        _, data = self.get_health()
        items = self.items(data)
        self.assertEqual((items["prd"]["status"], items["instructions"]["status"], items["tests"]["status"]), ("ok", "ok", "ok"))
        self.assertEqual(items["platforms"]["detail"], "iOS app, Backend / API")
        self.assertEqual(items["features"]["status"], "warn")  # the fixture's open job isn't in the feature

    def test_features_with_work_but_no_kpis_are_called_out(self):
        rt = self.root / ".orchestrator"
        ui.feature_store.create(rt, "Lobby")
        path = rt / "jobs" / "20260922-bug-1.json"
        job = json.loads(path.read_text())
        job["feature"] = "lobby"
        path.write_text(json.dumps(job))
        _, data = self.get_health()
        self.assertEqual(self.items(data)["kpis"]["status"], "todo")
        self.assertIn("1 feature", self.items(data)["kpis"]["detail"])

    def test_undecided_platforms_from_a_new_project_prd_are_flagged(self):
        (self.root / "docs" / "product").mkdir(parents=True)
        (self.root / "docs" / "product" / "prd.md").write_text(ui.new_project.render_prd(
            {"name": "X", "pitch": "p", "audience": "a", "problem": "q", "features": "one", "platform": ui.new_project.RECOMMEND}))
        _, data = self.get_health()
        self.assertEqual(self.items(data)["platforms"]["status"], "warn")


class TechnicalDebtCardTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_renders_measured_evidence_and_encodes_the_refactor_draft(self):
        source = (PACKAGE_ROOT / "orchestrator/web/static/app.js").read_text()
        begin = source.index("function buildRefactorTargets(")
        end = source.index('pages["code-quality"] =', begin)
        script = """
const assert = require("node:assert/strict");
const esc = Html.escape;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
""" + source[begin:end] + """
const report = {
  status: "partial", branch: "main", commit: "a".repeat(40), hotspot_count: 1,
  coverage: {source_files: 1, skipped_files: 2, history_available: true},
  hotspots: [{path: "src/<module>.py", oversized: false, cycle: [], recent_commits: 3,
              complexity: {symbol: "search", decisions: 21}}],
};
const html = technicalDebtCard(report);
assert.ok(html.includes("search has 21 decision points"));
assert.ok(html.includes("2 source files skipped"));
assert.ok(html.includes("src/&lt;module&gt;.py"));
assert.ok(!html.includes("src/<module>.py"));
const [, encoded] = html.match(/&summary=([^"]+)/);
assert.ok(decodeURIComponent(encoded).includes("Refactor src/<module>.py"));
assert.ok(!decodeURIComponent(encoded).includes("recent change"));
const unavailable = technicalDebtCard({status: "unavailable", reason: "No Git history.", hotspots: []});
assert.ok(unavailable.includes("No Git history."));
assert.ok(!unavailable.includes("Draft refactor"));
const inProgress = technicalDebtCard({
  status: "checked", branch: "main", commit: "b".repeat(40), hotspot_count: 1,
  coverage: {source_files: 1, history_available: true},
  hotspots: [{path: "app/a.py", oversized: false, cycle: ["app.a", "app.b"], recent_commits: 1,
              job: {id: "job-42", title: "Break cycle", status: "planned"}}],
});
assert.ok(inProgress.includes("Refactor job in progress"));
assert.ok(inProgress.includes("#/jobs/job-42"));
assert.ok(!inProgress.includes("Create refactor job"));
const depSummary = buildRefactorJobSummary({path: "app/a.py", cycle: ["app.a", "app.b"]}, {complexity_max: 15, oversized_file_lines: 1500});
assert.ok(depSummary.includes("app.a, app.b"));
assert.ok(depSummary.includes("relevant regression tests"));
const multiTargets = buildRefactorTargets({
  path: "app/huge.py", oversized: true, lines: 1800, cycle: ["app.huge", "app.other"],
  complexity: {symbol: "run", decisions: 30},
}, {complexity_max: 15, oversized_file_lines: 1500}, "abc123");
assert.equal(multiTargets.length, 3);
"""
        subprocess.run(["node", "--require", HTML_JS, "-e", script], check=True)


class NavigationDrawerTests(unittest.TestCase):
    def run_drawer(self, scenario):
        script = """
const assert = require('node:assert/strict');
class Element {
  constructor(name) {
    this.name = name; this.listeners = {}; this.attrs = {}; this.inert = false;
    this.hidden = false; this.disabled = false; this.style = {overflow: 'auto'};
    const classes = new Set();
    this.classList = {contains: c => classes.has(c), add: c => classes.add(c),
      remove: c => classes.delete(c), toggle: (c, on) => on ? classes.add(c) : classes.delete(c)};
  }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] || []) fn(event); }
  setAttribute(k, v) { this.attrs[k] = v; }
  removeAttribute(k) { delete this.attrs[k]; }
  focus() { document.activeElement = this; }
  getClientRects() { return this.hidden ? [] : [{}]; }
  closest(selector) {
    if (selector.includes('[data-action]') && this.attrs['data-action']) return this;
    if (selector.includes('#signout-btn') && this.name === 'lock') return this;
    if (selector.includes('#search-btn') && this.name === 'search') return this;
    return null;
  }
}
const app = new Element('app'), sidebar = new Element('sidebar');
const toggle = new Element('toggle'), close = new Element('close'), backdrop = new Element('backdrop');
const main = new Element('main'), plus = new Element('plus'), header = new Element('header');
const link = new Element('link'), actionBtn = new Element('action');
actionBtn.attrs['data-action'] = 'true';
const lockBtn = new Element('lock'), searchBtn = new Element('search');
const elements = {'.app': app, '#sidebar': sidebar, '#nav-toggle': toggle,
  '#nav-close': close, '#sidebar-backdrop': backdrop, '#signout-btn': lockBtn, '#search-btn': searchBtn};
const document = new Element('document');
document.body = new Element('body');
document.querySelector = selector => {
  if (selector === 'dialog[open]') return document.dialogOpen || null;
  return elements[selector] || null;
};
document.querySelectorAll = () => [main, plus, header];
sidebar.items = [close, link];
sidebar.querySelectorAll = () => sidebar.items;
sidebar.contains = el => sidebar.items.includes(el);
const media = new Element('media'); media.matches = true;
class MutationObserver {
  constructor(cb) { this.cb = cb; }
  observe() {}
  trigger() { this.cb(); }
}
const window = new Element('window'); window.matchMedia = () => media;
window.MutationObserver = MutationObserver;
require(process.argv[1]);
const controller = globalThis.NavigationDrawer.mount({document, window});
function key(key, shiftKey = false) {
  const event = {key, shiftKey, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
  document.emit('keydown', event);
  return event;
}
""" + scenario
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/navigation.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drawer_blocks_background_and_restores_focus_and_scroll_on_dismissal(self):
        self.run_drawer("""
assert.equal(sidebar.inert, true);
toggle.emit('click');
assert.equal(sidebar.inert, false);
assert.equal(sidebar.attrs['aria-modal'], 'true');
assert.equal(toggle.attrs['aria-expanded'], 'true');
assert.equal(backdrop.hidden, false);
assert.equal(main.inert, true);
assert.equal(plus.inert, true);
assert.equal(document.body.style.overflow, 'hidden');
assert.equal(document.activeElement, close);
assert.equal(key('Escape').defaultPrevented, true);
assert.equal(sidebar.inert, true);
assert.equal(backdrop.hidden, true);
assert.equal(main.inert, false);
assert.equal(plus.inert, false);
assert.equal(document.body.style.overflow, 'auto');
assert.equal(document.activeElement, toggle);
toggle.emit('click'); backdrop.emit('click');
assert.equal(toggle.attrs['aria-expanded'], 'false');
""")

    def test_drawer_keeps_keyboard_focus_inside_and_closes_after_navigation(self):
        self.run_drawer("""
toggle.emit('click');
close.focus(); assert.equal(key('Tab', true).defaultPrevented, true);
assert.equal(document.activeElement, link);
assert.equal(key('Tab').defaultPrevented, true);
assert.equal(document.activeElement, close);
window.emit('hashchange');
assert.equal(sidebar.inert, true);
assert.equal(main.inert, false);
toggle.emit('click');
const target = {closest: selector => selector.includes('a[href]') ? link : null};
sidebar.emit('click', {target});
assert.equal(backdrop.hidden, true);
""")

    def test_resizing_to_desktop_clears_modal_state_and_locked_sessions_cannot_open(self):
        self.run_drawer("""
toggle.emit('click');
media.matches = false; media.emit('change');
assert.equal(sidebar.inert, false);
assert.equal(main.inert, false);
assert.equal(backdrop.hidden, true);
assert.equal(sidebar.attrs['aria-modal'], undefined);
assert.equal(document.body.style.overflow, 'auto');
toggle.emit('click'); assert.equal(backdrop.hidden, true);
media.matches = true; media.emit('change');
assert.equal(sidebar.inert, true);
app.classList.add('session-locked');
toggle.emit('click'); assert.equal(backdrop.hidden, true);
""")

    def test_selecting_the_current_configuration_page_dismisses_the_drawer(self):
        self.run_drawer("""
toggle.emit('click');
// Selecting the current route emits no hashchange; the click still dismisses navigation.
const target = {closest: selector => selector.includes('[data-config-route]') ? link : null};
sidebar.emit('click', {target});
assert.equal(backdrop.hidden, true);
assert.equal(main.inert, false);
""")

    def test_selecting_project_or_action_buttons_dismisses_the_drawer(self):
        self.run_drawer("""
sidebar.items = [close, link, actionBtn, lockBtn, searchBtn];
toggle.emit('click');
assert.equal(backdrop.hidden, false);
sidebar.emit('click', {target: actionBtn});
assert.equal(backdrop.hidden, true);

toggle.emit('click');
sidebar.emit('click', {target: lockBtn});
assert.equal(backdrop.hidden, true);

toggle.emit('click');
sidebar.emit('click', {target: searchBtn});
assert.equal(backdrop.hidden, true);

toggle.emit('click');
sidebar.emit('change', {target: {id: 'project-select'}});
assert.equal(backdrop.hidden, true);
""")

    def test_open_dialog_prevents_escape_dismissal(self):
        self.run_drawer("""
toggle.emit('click');
assert.equal(backdrop.hidden, false);
document.dialogOpen = new Element('dialog');
assert.equal(key('Escape').defaultPrevented, false);
assert.equal(backdrop.hidden, false);
document.dialogOpen = null;
assert.equal(key('Escape').defaultPrevented, true);
assert.equal(backdrop.hidden, true);
""")


class ConnectionLogFrontendTests(unittest.TestCase):
    def run_node_test(self, scenario):
        script = """
const fs = require('fs');
const assert = require('node:assert/strict');
const code = fs.readFileSync(process.argv[1], 'utf8');
const match = code.match(/const ConnectionLog = \\(\\(\\) => \\{[\\s\\S]*?\\n\\}\\)\\(\\);/);
assert(match, 'ConnectionLog not found in app.js');

const storage = {};
const localStorage = {
  getItem: k => storage[k] || null,
  setItem: (k, v) => { storage[k] = String(v); },
  removeItem: k => { delete storage[k]; }
};
const navigator = { onLine: true, userAgent: 'test', connection: { effectiveType: '4g' } };
const document = { visibilityState: 'visible', hidden: false, addEventListener: () => {} };
const window = { addEventListener: () => {} };

let apiCalls = [];
let apiStatusToThrow = null;
async function api(path, opts) {
  apiCalls.push({ path, opts });
  if (apiStatusToThrow) {
    const err = new Error('HTTP error');
    err.status = apiStatusToThrow;
    throw err;
  }
  return { ok: true };
}

eval(match[0].replace('const ConnectionLog =', 'globalThis.ConnectionLog ='));
""" + scenario
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_connection_log_adds_records_and_caps_at_max(self):
        self.run_node_test("""
ConnectionLog.add('test_event', { detail_key: 'val' });
let stored = JSON.parse(storage['orchestrator_connection_log']);
assert.equal(stored.length, 1);
assert.equal(stored[0].kind, 'test_event');
assert.equal(stored[0].online, true);
assert.equal(stored[0].visible, 'visible');
assert.equal(stored[0].connection, '4g');
assert.equal(stored[0].detail_key, 'val');

for (let i = 0; i < 250; i++) {
  ConnectionLog.add(`event_${i}`);
}
stored = JSON.parse(storage['orchestrator_connection_log']);
assert.equal(stored.length, 200);
assert.equal(stored[0].kind, 'event_50');
assert.equal(stored[199].kind, 'event_249');
""")

    def test_connection_log_flush_and_handles_404(self):
        self.run_node_test("""
(async () => {
  for (let i = 0; i < 150; i++) ConnectionLog.add(`event_${i}`);
  await ConnectionLog.flush();
  assert.equal(apiCalls.length, 1);
  assert.equal(apiCalls[0].path, 'client-log');
  assert.equal(apiCalls[0].opts.body.events.length, 100);
  let stored = JSON.parse(storage['orchestrator_connection_log']);
  assert.equal(stored.length, 50);

  apiStatusToThrow = 404;
  await ConnectionLog.flush();
  stored = JSON.parse(storage['orchestrator_connection_log']);
  assert.equal(stored.length, 0);
})();
""")

    def test_last_login_method_persistence(self):
        script = """
const fs = require('fs');
const assert = require('node:assert/strict');
const appJs = fs.readFileSync(process.argv[1], 'utf8');

const storage = {};
globalThis.localStorage = {
  getItem: (k) => storage[k] || null,
  setItem: (k, v) => { storage[k] = String(v); },
  removeItem: (k) => { delete storage[k]; },
};
globalThis.document = { cookie: '' };
globalThis.window = { firebase: { auth: () => ({ currentUser: null }) } };

const fnMatch = appJs.match(/(const LAST_LOGIN_KEY = [\\s\\S]*?function setLastLoginMethod[\\s\\S]*?\\n\\})/);
assert.ok(fnMatch, 'helpers found');
eval(fnMatch[0]);

assert.equal(getLastLoginMethod(), '');

setLastLoginMethod('google');
assert.equal(storage['orchestrator_last_login_method'], 'google');
assert.ok(document.cookie.includes('orchestrator_last_login_method=google'));
assert.equal(getLastLoginMethod(), 'google');

delete storage['orchestrator_last_login_method'];
assert.equal(getLastLoginMethod(), 'google');

document.cookie = '';
assert.equal(getLastLoginMethod(), '');
window.firebase.auth = () => ({ currentUser: { providerData: [{ providerId: 'github.com' }] } });
assert.equal(getLastLoginMethod(), 'github');

setLastLoginMethod('token');
assert.equal(getLastLoginMethod(), 'token');
assert.equal(storage['orchestrator_last_login_method'], 'token');
"""
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)



class AccessibilityStaticTests(unittest.TestCase):
    STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"

    @classmethod
    def setUpClass(cls):
        cls.html = (cls.STATIC / "index.html").read_text()
        cls.css = (cls.STATIC / "style.css").read_text()
        cls.js = (cls.STATIC / "app.js").read_text()

    def test_no_duplicate_ids_in_the_page_shell(self):
        import re
        ids = re.findall(r'\bid="([^"]+)"', self.html)
        self.assertEqual([i for i in set(ids) if ids.count(i) > 1], [])

    def test_page_has_language_skip_link_and_a_focusable_heading(self):
        self.assertIn('<html lang="en">', self.html)
        self.assertIn('id="skip-link"', self.html)
        self.assertIn('<h1 id="page-title" tabindex="-1">', self.html)

    def test_the_whole_view_is_not_a_live_region(self):
        self.assertNotIn('id="view" class="view" aria-live', self.html)

    def test_phone_drawer_reuses_the_full_sidebar(self):
        from html.parser import HTMLParser

        class SidebarParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.sidebar = False
                self.links = []
                self.controls = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "aside" and attrs.get("id") == "sidebar":
                    self.sidebar = True
                if self.sidebar:
                    if tag == "a":
                        self.links.append(attrs.get("href"))
                    if attrs.get("id"):
                        self.controls.append(attrs["id"])

            def handle_endtag(self, tag):
                if tag == "aside":
                    self.sidebar = False

        sidebar = SidebarParser()
        sidebar.feed(self.html)
        for href in ("#/", "#/activity", "#/product", "#/tests", "#/delivery", "#/ux-review",
                     "#/measure"):
            self.assertIn(href, sidebar.links)
        self.assertNotIn("#/help", sidebar.links)
        self.assertNotIn("#/config/xcode-cloud", sidebar.links)
        self.assertNotIn("#/devlogs", sidebar.links)
        self.assertNotIn("#/docs", sidebar.links)  # no Docs item: the guides are on Help
        self.assertIn("#/config", sidebar.links)
        for relocated in ("#/connections", "#/checkup", "#/git", "#/config/ai", "#/config/fleet", "#/config/alerts", "#/projects", "#/config/firebase"):
            self.assertNotIn(relocated, sidebar.links)
        for control in ("project-select", "search-btn", "help-menu-trigger", "signout-btn"):
            self.assertIn(control, sidebar.controls)
        for folded in ("feedback-btn", "notify-btn"):
            self.assertNotIn(folded, sidebar.controls)

    def test_copy_stays_plain_and_consistent(self):
        """Words casual users understand, one case style, real plurals (docs/web-ui-github-audit.md #21)."""
        import re
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app = (static / "app.js").read_text()
        config = (static / "configuration.js").read_text()
        for jargon in ("Next execution", "Pending execution", "Decomposed", "Parallel subtask", "AI Worker active",
                       "Your action needed", "Phase: ", "Tracked Projects", "Open Dashboard", "PRD · ", "Something went wrong"):
            self.assertNotIn(jargon, app, jargon)
        counted = r"(?<!\.)\b(?:job|test|suite|file|feature|build|item|case|KPI|machine|model|run|task|change|project)\(s\)"
        self.assertEqual(re.findall(counted, re.sub(r"//[^\n]*", "", app)), [], "write the plural, not (s)")
        self.assertNotIn("confirm(", app, "use formDialog with a specific verb, not OK/Cancel")
        labels = re.findall(r'label: "([^"]+)"', config)
        title_case = [l for l in labels if re.search(r" [A-Z][a-z]", l) and not re.search(r"AI|Firebase|Xcode|Slack|Orchestrator|API", l)]
        self.assertEqual(title_case, [], "Configuration labels use sentence case")

    def test_design_tokens_hold(self):
        """The design system's tokens are the only source of sizes, layers and colours (docs/web-ui-github-audit.md #20)."""
        import re
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        css = (static / "style.css").read_text()
        scripts = "".join((static / name).read_text() for name in ("app.js", "configuration.js"))
        defined = set(re.findall(r"(--[a-z0-9-]+):", css))
        used = set(re.findall(r"var\((--[a-z0-9-]+)", css + scripts))
        self.assertEqual(used - defined, set(), "every var(--x) must be defined")
        self.assertEqual(re.findall(r"z-index: ?\d", css), [], "use the --z-* layers")
        self.assertEqual(re.findall(r"min-height: ?(?:28|32|36|38|40|44|48)px", css), [], "use the --control-* heights")
        token = r"var\(--(?:shadow(?:-[23])?|press-(?:inset|glow|ring))\)"
        by_hand = {s for s in re.findall(r"box-shadow:\s*([^;}]+)", css) if not re.fullmatch(rf"none|{token}(?:, {token})*", s.strip())}
        self.assertLessEqual(len(by_hand), 6, f"use --shadow, --shadow-2, --shadow-3, or --press-* for a pressed state: {sorted(by_hand)}")

    def test_text_uses_the_type_roles(self):
        """Every size and weight comes from the type roles (docs/superpowers/specs/2026-11-07-web-ui-type-and-alignment-design.md)."""
        import re
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        css = (static / "style.css").read_text()
        scripts = {p.name: p.read_text() for p in sorted(static.glob("*.js"))}
        defined = set(re.findall(r"(--[a-z0-9-]+):", css))
        used = {v for text in [css, *scripts.values()] for v in re.findall(r"var\((--[^,)\s]+)", text)}
        self.assertEqual(used - defined, set(), "every var(--x) must be defined, spelled exactly")
        sizes = [v.strip() for v in re.findall(r"font-size:\s*([^;}]+)", css)]
        allowed_size = re.compile(r"^(var\(--type-[a-z]+\)|inherit|0?\.\d+em|1em|16px !important)$")
        self.assertEqual([v for v in sizes if not allowed_size.match(v)], [], "font-size uses var(--type-*)")
        weights = [v.strip() for v in re.findall(r"font-weight:\s*([^;}]+)", css)]
        self.assertEqual([v for v in weights if not re.match(r"^(var\(--weight-[a-z]+\)|inherit|\d{3}\s+\d{3})$", v)], [],
                         "font-weight uses var(--weight-*)")
        self.assertNotRegex(css, r"(?<![-\w])font:\s*\d", "no shorthand font sizes outside the body rule's tokens")
        inline = [(name, s) for name, text in scripts.items() for s in re.findall(r'style="([^"]*)"', text)
                  if re.search(r"(^|;|\s)(font-size|font-weight|margin[a-z-]*|padding[a-z-]*|gap)\s*:", s)]
        self.assertEqual(inline, [], "inline styles don't set text size, weight or spacing")
        utility = re.compile(r"^((gap|mt|mb|pt|pb|ml|mr|text|font|t)-[a-z0-9-]+|flex-wrap|cursor-pointer)$")
        classes = {c for text in scripts.values() for attr in re.findall(r'class="([^"$]*)"', text)
                   for c in attr.split() if utility.match(c)}
        self.assertEqual(sorted(c for c in classes if not re.search(r"\." + re.escape(c) + r"(?![\w-])", css)), [],
                         "every utility class used in markup is defined")

    def test_brand_mark_uses_app_icon(self):
        self.assertIn('.brand-mark {', self.css)
        self.assertIn('url("icon-192.png")', self.css)
        block = self.css[self.css.index('.brand-mark {'):self.css.index('.project-switch {')]
        self.assertNotIn('background: var(--accent);', block)

    def test_badges_use_ink_tokens_not_hardcoded_white(self):
        for selector in (".badge {", ".pill-badge.needs-badge {", ".pill-badge.active-badge {"):
            block = self.css[self.css.index(selector):][:260].split("}")[0]
            self.assertNotIn("#fff", block, selector)

    def test_every_form_field_the_ui_builds_for_chat_has_a_name(self):
        self.assertIn('aria-label="Your question"', self.js)

    def test_connection_loss_is_a_sticky_message_over_the_page_that_clears_itself(self):
        self.assertNotIn("conn-banner", self.html + self.js)  # no separate banner: it is one of the overlay messages
        self.assertIn("pollFailures >= 2", self.js)
        self.assertIn("Can't reach Orchestrator. Check that it's running and that you're online.", self.js)
        refresh = self.js[self.js.index("async function refreshState("):self.js.index("// The hosted app's Computer menu")]
        self.assertRegex(refresh, r'\{ id: "connection", sticky: true\b')  # stays until it is over
        self.assertIn('clearMessage("connection")', refresh)  # and goes when the server answers again
        self.assertIn('"Back online."', refresh)

    def test_every_message_goes_through_one_overlay_at_the_top_of_the_page(self):
        self.assertIn('<script src="messages.js">', self.html)
        self.assertLess(self.html.index("messages.js"), self.html.index("app.js"))
        self.assertIn('id="messages" class="messages" popover="manual" role="region" aria-label="Messages"', self.html)
        self.assertNotIn('id="toast"', self.html)
        self.assertNotIn(".toast", self.css)
        toast = self.js[self.js.index("function toast("):]
        toast = toast[:toast.index("\n}\n")]
        self.assertIn("return notify(level", toast)
        self.assertIn("Errors.explain(message)", toast)  # errors still say what to do about them
        css = self.css[self.css.index(".messages {"):]
        for part in ("position: fixed", "top: calc(var(--space-4) + env(safe-area-inset-top))", "z-index: var(--z-toast)", "pointer-events: none", "prefers-reduced-motion"):
            self.assertIn(part, css, part)
        for kind in ("success", "info", "warning", "error"):
            self.assertIn(f".msg-{kind} {{ --kind:", css)  # one colour per kind, from the design tokens
        self.assertNotIn("#fff", css[:css.index("prefers-reduced-motion")])  # ink comes from tokens

    def test_validation_prompts_are_warnings_not_errors(self):
        for text in ("Wait for the upload to finish.",):
            line = next(l for l in self.js.splitlines() if text in l and "toast(" in l)
            self.assertIn('"warning")', line, text)

    def test_messages_in_the_app_are_short_and_plain(self):
        import re
        for text in re.findall(r'toast\("([^"]+)"', self.js):
            self.assertLessEqual(len(text), 110, text)  # a message is a sentence or two, not a paragraph
            self.assertNotRegex(text, r"\b(undefined|null|NaN|Exception|Traceback)\b", text)

    def test_setup_button_only_floats_on_the_pages_about_getting_started(self):
        fn = self.js[self.js.index("function renderSetupFab"):][:260]
        self.assertIn("fab.hidden = true", fn)  # floating onboarding FAB retired in favor of the header Project readiness shield

    def test_home_warns_when_jobs_cannot_run(self):
        self.assertIn("No machine set up: jobs can't run yet", self.js)
        self.assertIn("No model selected: jobs can't run yet", self.js)

    def test_help_covers_every_page_it_names_and_the_undo_window(self):
        start = self.js.index("pages.help = async")
        help_page = self.js[start:self.js.index("pages.devlogs = async")]
        wiki = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "help-wiki.js").read_text()
        for route in ("#/delivery", "#/measure", "#/checkup", "#/config/ai", "#/config/fleet", "#/connections"):
            self.assertIn(route, wiki, route)
        self.assertIn("#/auto-improve", help_page)
        self.assertIn("Orchestrator guides", help_page)  # the guides moved here from Docs
        self.assertIn('g.section === "Orchestrator docs"', help_page)
        self.assertIn("config/doc?id=", help_page)  # read by opaque id: no path is ever sent or shown
        self.assertNotIn('href="#/docs"', help_page)
        self.assertIn("Popular articles", help_page)
        self.assertIn("Browse documentation", help_page)
        for page in ("features", "tests", "delivery", "measure", "checkup"):
            self.assertIn(f"pages.{page} = async", self.js)

    def test_message_colours_use_ink_tokens(self):
        block = self.css[self.css.index(".msg-icon {"):][:260]
        self.assertIn("color: var(--panel)", block)  # the icon's ink follows the theme
        self.assertNotIn("#fff", block)

    def test_command_palette_is_an_accessible_dialog_with_keyboard_shortcuts(self):
        self.assertIn('id="palette" role="dialog" aria-modal="true"', self.html)
        self.assertIn('role="combobox"', self.html)
        self.assertIn('role="listbox"', self.html)
        self.assertIn('<script src="palette.js">', self.html)
        self.assertIn('e.key === "k"', self.js)
        self.assertIn('e.key === "/"', self.js)
        self.assertIn('aria-activedescendant', self.js)

    def test_sidebar_tools_are_grouped_by_purpose(self):
        for label in ("Build &amp; ship", "Review"):
            self.assertIn(f'<span class="label">{label}</span>', self.html)
        for hidden in ("Settings", "Project", "AI &amp; automation", "System"):
            self.assertNotIn(f'<span class="label">{hidden}</span>', self.html)

    def test_configuration_uses_plain_names_and_keeps_the_old_term_in_the_description(self):
        config = (self.STATIC / "configuration.js").read_text()
        for label, old in (("Computers", "computers"), ("Tester build setup", "firebase app distribution")):
            line = next(l for l in config.splitlines() if f'label: "{label}"' in l)
            self.assertIn(old, line.lower(), label)
        app = (self.STATIC / "app.js").read_text()
        checks = app[app.index("const READINESS_CHECKS"):app.index("pages.checkup = async")]
        for label, old in (("Tools and logins", "prerequisite audit"), ("Orchestrator health check", "self-tests")):
            self.assertIn(old, checks[checks.index(label):].split("]")[0].lower(), label)
        for jargon in ('label: "Machine Fleet"', 'label: "Prerequisite Audit"', 'label: "Self-Tests"'):
            self.assertNotIn(jargon, config)

    def test_saving_a_webhook_or_analytics_key_tests_it_straight_away(self):
        self.assertIn('body: {op: "test"}', self.js)
        self.assertIn("Saved, but the test message failed", self.js)
        self.assertIn("Saved, but the test event failed", self.js)

    def test_a_kpi_that_is_behind_offers_a_prefilled_improvement_job(self):
        fn = self.js[self.js.index("function improveKpiSummary"):self.js.index("pages.measure = async")]
        for part in ("k.event", "k.target", "last?.decision", "how we will know it worked"):
            self.assertIn(part, fn)
        self.assertIn('st.state === "behind" ? `<a class="btn small primary"', self.js)  # only when behind: one obvious next step per KPI

    def test_measure_leads_with_the_kpis_and_each_feature_can_auto_fill_one(self):
        measure = self.js[self.js.index("pages.measure = async"):self.js.index("// ---------------------------------------------------------------- UX and design review")]
        self.assertIn('title: "Success metrics"', measure)
        self.assertIn("What does success look like?", measure)
        self.assertIn("Connect analytics to track your progress.", measure)
        self.assertIn('data-kpi="autofill"', measure)
        self.assertIn("/suggest", measure)
        self.assertIn("Choosing a metric…", measure)  # progress while the model works

    def test_git_actions_show_progress_on_their_button(self):
        body = self.js[self.js.index("const mutate = async (button, path, body, message, busy"):][:900]
        self.assertIn("inline-spinner", body)  # a spinner and a label while the work runs, not just a greyed-out button
        self.assertIn('setAttribute("aria-busy", "true")', body)
        self.assertIn("button.innerHTML = idle", body)  # put back when it fails
        self.assertIn('"Job labels created", "Creating labels…")', self.js)

    def test_add_tests_on_the_tests_page_starts_the_job_without_a_form(self):
        app = self.js
        action = app[app.index("  async add_tests() {"):][:400]
        self.assertIn('runAction("new_job", coverageJobParams({}, {}, { execution: "automatic" }))', action)  # the Expand coverage > automatic job
        self.assertEqual(app.count('${act("add_tests")}'), 2)  # the empty Suites card and the no-tests notice on Tests (Run all tests asks in a dialog)
        suites = app[app.index("function suiteGroupsHtml"):][:700]
        self.assertIn('act("add_tests")', suites)
        self.assertNotIn("#/new?type=coverage", suites)
        guidance = app[app.index('title: "No tests yet"'):][:900]
        self.assertIn("onTestsPage", guidance)
        self.assertIn('act("add_tests")', guidance)
        self.assertIn('href="#/new?type=coverage"', guidance)  # off the Tests page (a run page) it still opens the form
        run_all = app[app.index('"No tests to run"'):][:420]
        self.assertIn("dialogs.add_tests()", run_all)
        self.assertNotIn('location.hash = "#/new?type=coverage"', run_all)

    def test_setup_health_is_a_shield_icon_button_in_the_top_bar(self):
        css = (self.STATIC / "style.css").read_text()
        app = (self.STATIC / "app.js").read_text()
        html = (self.STATIC / "index.html").read_text()
        line = app[app.index("function statusLine"):][:1600]
        self.assertNotIn("homeHealthIndicator", line)  # no longer beside the branch picker
        home = app[app.index("pages.home = "):]
        self.assertIn('<div class="home-topbar-tools">${homeHealthIndicator(setupState)}', home)  # top right, beside New job / Create
        self.assertIn("status: homeHealthIndicator(setupState),", home)  # and in the phone header bar
        self.assertIn('id="mobile-header-end"', html)
        trigger = app[app.index("function homeHealthIndicator"):app.index("function positionHomeHealthPopover")]
        self.assertIn('aria-label="Project readiness: ${esc(status)}">${icon(', trigger)
        self.assertNotIn("<span>${esc(status)}</span>", trigger)  # icon only: the word is in the label and tooltip
        rule = css[css.index(".home-health-trigger {"):][:500]
        for bit in ("width: var(--control-md)", "height: var(--control-md)", "cursor: pointer"):
            self.assertIn(bit, rule)
        # The shield stands alone: no square border, fill or shadow around it (it dims on hover to read as tappable)
        for bit in ("border: 0", "background: transparent"):
            self.assertIn(bit, rule)
        for bit in ("box-shadow", "border: 1px", "var(--panel)"):
            self.assertNotIn(bit, rule)
        self.assertIn(".home-health-trigger:hover {", css)
        self.assertNotIn("home-health-inline[open] > .home-health-trigger", css)  # no box to highlight when it is open
        self.assertIn(".topbar-actions:has(.home-topbar-tools) { display: none; }", css)  # phones show the header copy only
        self.assertIn('id="home-health-half"', html)  # split gradient for optional checks
        self.assertIn('stop-color="var(--ok)"', html)
        self.assertIn('stop-color="var(--warn)"', html)
        self.assertIn('stroke="url(#home-health-half)"', trigger)
        self.assertNotIn(".home-health-icon-optional::after", css)

    def test_layout_rules_that_keep_every_page_on_one_system(self):
        css = (self.STATIC / "style.css").read_text()
        self.assertIn("--control-md: 40px;", css)  # the height buttons actually render at, so inputs can match it
        self.assertIn("select {\n  min-height: var(--control-md);", css)  # every text input and select, not whatever its font made it
        self.assertIn(".view { display: flex; flex-direction: column; gap: var(--container-section-gap); }", css)  # 16px between cards, everywhere
        self.assertIn(".view > .mb-16 { margin-bottom: 0; }", css)  # so a margin doesn't stack on that gap
        for page in (".configuration-page {", ".git-page {"):
            self.assertIn("gap: var(--space-4)", css[css.index(page):css.index(page) + 120], page)
        self.assertIn("min-height: calc(var(--control-sm) + 2 * var(--space-3)); }", css[css.index(".fold > summary.card-h"):][:300])  # collapsible headers as tall as plain ones
        self.assertIn("flex-wrap: wrap", css[css.index(".card-h {"):css.index(".card-h {") + 120])  # title and actions wrap instead of squeezing
        self.assertRegex(css, r"\.btn::after \{[^}]*min-width: var\(--control-lg\); min-height: var\(--control-lg\)")  # touch targets on phones
        self.assertIn(".topbar-text:has(.back-link:not([hidden])) .sub", css)  # the subtitle sits beside the title, not under the arrow

    def test_connected_computers_leads_with_adding_one(self):
        src = (PACKAGE_ROOT / "orchestrator/web/static/configuration.js").read_text(encoding="utf-8")
        row = src[src.index("<h2>Connected computers</h2>"):][:1900]
        menu, shown = row[:row.index("ariaLabel:")], row[row.index("ariaLabel:"):row.index("configuration-setting-list")]
        self.assertEqual(shown.count("btn small primary"), 1)
        self.assertLess(shown.index("Check health</button>"), shown.index("Add computer</button>"), "the main action comes last")
        for item in ("Manage access", "Sync code", "Test LLMs", "Your computers"):
            self.assertIn(f'["{item}"', menu)

    def test_config_dialogs_reset_the_shared_ok_button(self):
        body = self.js[self.js.index("function showConfigMutationDialog("):][:1400]
        self.assertIn("ok.textContent = okLabel", body)  # not the last dialog's label, such as a stopped run's "Stop run"
        self.assertIn('ok.className = "btn primary"', body)  # nor its red danger style

    def test_sidebar_slack_switch_is_hidden_until_slack_is_connected(self):
        self.assertIn('id="slack-alerts-btn" hidden', self.html)
        self.assertIn("state.alerts?.webhook) && state.you?.role !== \"member\"", self.js)  # connected, and only the owner can change it
        self.assertIn("Slack alerts on", self.js)
        self.assertIn("showHomeScreenGuide()", self.js)  # tapping alerts on an iPhone not on the Home Screen explains how
        self.assertNotIn("First add Orchestrator to your Home Screen", self.js)

    def test_toasts_explain_errors_and_alert_setup_is_reachable(self):
        self.assertIn("Errors.explain(message)", self.js)
        self.assertIn('<script src="errors.js">', self.html)
        self.assertIn("Notify me when done", self.html + self.js)  # browser alerts
        config = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "configuration.js").read_text()
        self.assertIn("Slack &amp; chat alerts", config)  # the webhook card
        self.assertIn('href="#/config/alerts"', self.js)  # Connections points to the one Alerts page
        self.assertNotIn("ConfigurationPages.chatCard(hook)", self.js)  # the Slack card lives there now, not on Connections

    def test_there_is_no_separate_inbox_page_and_a_job_waiting_on_you_is_just_a_job_in_the_list(self):
        self.assertNotIn('data-route="inbox"', self.html)
        self.assertNotIn("pages.inbox", self.js)
        self.assertNotIn('"#/inbox"', self.js)
        self.assertIn('id="inbox-badge"', self.html.split('data-route="home"')[1].split("</a>")[0])  # the count lives on Home
        home = self.js[self.js.index("pages.home = async"):self.js.index("function jobHeaderActions")]
        self.assertNotIn("waitingSectionHtml", self.js)  # no second list above the jobs
        self.assertEqual(home.count('class="job-table"'), 2)  # the work still going, and (below it) what's completed or archived
        self.assertIn('needs_you: ["Needs you"', home)  # a filter, not a separate section
        self.assertIn('all: ["All"', home)
        row = self.js[self.js.index("function jobTableRow"):self.js.index("function elapsed")]
        self.assertIn('<a class="job-table-row job-summary-row${testsClass(j)}', row)  # the whole row is one link
        self.assertNotIn("row-hover-hint", row)
        self.assertNotIn("runStatus(", row)  # a running job's progress lives in Running now, not in the list
        self.assertNotIn("<button", row)  # no button on the row: the next step is on the job page
        self.assertIn('{ key: "status", dir: "asc" }', self.js)  # needs-you jobs sort first by default
        self.assertNotIn("pages.jobs", self.js)  # one jobs list, on Home
        self.assertNotIn("moreActionsMenu", self.js)  # nothing hidden in a Home menu that a page already has
        self.assertNotIn('id="home-running"', home)  # running jobs live inside the Jobs list, not a separate Running now section
        self.assertIn("function jobStatusPriority(", self.js)
        self.assertIn(".is-running-card::after", self.css)
        self.assertIn("running-card-sheen", self.css)

    def test_pages_new_defines_known_projects_and_tabbar_opens_create_menu(self):
        new_fn = self.js[self.js.index("pages.new = async"):self.js.index("pages.new = async") + 4000]
        self.assertIn("const knownProjects =", new_fn)
        self.assertIn("tabbar-create-pop", self.js)
        self.assertIn("CreateComposer.renderCreateMenuItems", self.js)
        self.assertIn(".tabbar-create-pop[hidden] { display: none; }", self.css)
        pop_rules = " ".join(re.findall(r"^\.tabbar-create-pop \{([^}]*)\}", self.css, re.M))  # it opens upwards, from the bar at the bottom
        self.assertIn("top: auto;", pop_rules)
        cc_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "create-composer.js").read_text()
        self.assertIn("renderCreateMenuItems", cc_js)
        err_block = self.js[self.js.index('setHeader({ title: missing ?'):self.js.index('setHeader({ title: missing ?') + 450]
        self.assertIn('${missing ? `<a class="btn small" href="#/">Go to Home</a>` : `<button type="button" class="btn small" data-retry-route>Try again</button>`}', err_block)

    def test_disclosure_chevrons_are_trailing(self):
        self.assertNotIn("summary::before {\n  content:", self.css)
        self.assertIn(".fold > summary::after", self.css)
        self.assertIn(".topbar-actions .home-health-inline { display: none; }", self.css)
        self.assertIn("archived-item-head", self.js)
        self.assertIn('<use href="#i-restore"/>', self.js)
        self.assertIn('id="i-restore"', self.html)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_header_always_places_profile_button_to_the_right_of_shield(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const dir = process.argv[1];
require(dir + '/html.js');
require(dir + '/account.js');
const src = fs.readFileSync(dir + '/app.js', 'utf8');
const els = new Map();
const makeEl = () => ({ innerHTML: '', textContent: '', hidden: false, dataset: {}, classList: { remove: () => {}, add: () => {} },
  setAttribute: () => {}, toggleAttribute: () => {}, querySelector: () => null, querySelectorAll: () => [] });
const ctx = {
  Account: globalThis.Account,
  Notifications: { tabTitle: (t) => t },
  window: { firebase: { auth: () => ({ currentUser: { email: 'leemo@example.com', displayName: 'Leemo' } }) } },
  state: { project: { name: 'App' }, you: { email: 'leemo@example.com', name: 'Leemo' }, inbox_count: 0 },
  current: { page: 'home', parent: '' },
  setupState: { complete: true },
  homeHealthIndicator: () => '<details class="home-health-inline"><summary><svg><use href="#i-shield"/></svg></summary></details>',
  setMobileProjectTitle: () => {},
  localStorage: { getItem: () => '' },
  document: { body: { classList: { remove: () => {} }, dataset: {} }, title: '', addEventListener: () => {} },
  $: (sel) => { if (!els.has(sel)) els.set(sel, makeEl()); return els.get(sel); },
};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function headerProfileInfo('), src.indexOf('// ---------------------------------------------------------------- shared pieces')), ctx);
ctx.setHeader({ title: 'Home', actions: '' });
for (const sel of ['#topbar-actions', '#mobile-header-end']) {
  const html = els.get(sel).innerHTML;
  assert(html.includes('account-profile-trigger'), sel);
  assert.ok(html.indexOf('home-health-inline') < html.indexOf('account-profile-trigger'), sel);
}
"""
        subprocess.run(["node", "-e", script, str(PACKAGE_ROOT / "orchestrator" / "web" / "static")], check=True, timeout=10)

    def test_archived_jobs_render_restore_icon_in_title_row(self):
        archived_block = self.js[self.js.index('id="home-archived-section"'):self.js.index('id="home-archived-section"') + 3000]
        self.assertIn('<div class="archived-item-head">${titleHtml}${actionHtml}</div>', archived_block)
        self.assertNotIn(">Restore</button>", archived_block)
        self.assertNotIn(">Reopen</button>", archived_block)
        self.assertIn('aria-label="${actionLabel} ${esc(j.title)}"', archived_block)
        self.assertIn('title="${actionLabel}"', archived_block)

    def test_job_page_names_test_files_that_were_added_but_not_validated(self):
        self.assertIn("test file\")} added, not yet validated", self.js)
        self.assertIn('job.test_validation?.kind === "environment"', self.js)  # try again says nothing is rewritten

    def test_ai_page_lists_models_from_the_server_and_can_refresh_them(self):
        from orchestrator.web import server
        listed = server.provider_models()
        self.assertTrue(listed["claude"] and listed["codex"])
        self.assertTrue(all({"id", "tier", "caps"} <= set(m) for m in listed["claude"]))
        self.assertTrue(all({"usable", "free", "connection"} <= set(m) for m in listed["claude"]))
        self.assertTrue(any(m["connection"] == "opencode-zen" for m in listed["opencode"]))
        from orchestrator.scripts.model_registry import get_model, runnable_here
        with patch("orchestrator.scripts.model_registry.runnable_here", side_effect=lambda m: m.id != "claude-opus-4-8"):
            ids = [m["id"] for m in server.available_models()]
        self.assertIn("claude-sonnet-4-6", ids)
        self.assertNotIn("claude-opus-4-8", ids)  # role choices are only models that can run here
        self.assertIn('parts == ["ai-providers", "refresh-models"]', Path(server.__file__).read_text())
        self.assertIn("ai.models?.[p.id]", (Path(server.__file__).parent / "static" / "configuration.js").read_text())  # not the built-in list
        self.assertIn('api("ai-providers/refresh-models"', self.js)
        self.assertIn("p.auto_approve", (Path(server.__file__).parent / "static" / "configuration.js").read_text())  # the YOLO switch / plan-first badge is surfaced on the AI tools page
        self.assertIn('api("ai-providers/yolo"', self.js)

    def test_home_job_table_shows_type_column_and_mobile_layout_keeps_date_sole_column(self):
        row = self.js[self.js.index("function jobTableRow"):self.js.index("function elapsed")]
        self.assertIn('class="col-type"', row)
        self.assertIn('class="job-mobile-info"', row)
        self.assertIn('<span class="job-type-tag', row)
        self.assertIn("job-type-epic", row)  # an epic's job is marked Epic
        self.assertIn('class="col-status"', row)

        home = self.js[self.js.index("pages.home = async"):self.js.index("function jobHeaderActions")]
        self.assertIn('class="col-type sort-head"', home)
        self.assertIn('data-sort="type"', home)

        sort_fn = self.js[self.js.index("function sortJobs"):self.js.index("const sortArrow")]
        self.assertIn('key === "type"', sort_fn)

        css = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".job-table-header {\n    display: none;", css)
        self.assertIn(".job-table-row .col-type", css)
        self.assertIn(".job-table-row .job-mobile-info", css)

    def test_projects_page_start_and_add_project_buttons_share_row_equally(self):
        projects = self.js[self.js.index('pages.projects = async'):self.js.index('pages.run = async')]
        self.assertIn('class="projects-actions"', projects)
        self.assertIn('href="#/new-project"', projects)
        self.assertIn('id="add-project-btn"', projects)

        css = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".projects-actions", css)
        self.assertIn("grid-template-columns: 1fr 1fr", css)

    def test_switch_project_handler_and_cards_navigate_to_home(self):
        js = self.js
        # Click handler defaults to #/ when dataset.then is not set, resets setup cache, and navigates
        self.assertIn('const then = switchBtn.dataset.then || "#/";', js)
        self.assertIn("setupFetched = 0;", js)
        self.assertIn("if (res?.project) state.project = res.project;", js)

        # Projects page cards have data-then="#/" and a Switch button for inactive projects
        projects = js[js.index('pages.projects = async'):js.index('pages.run = async')]
        self.assertIn('data-switch-project="${esc(p.root)}" data-then="#/"', projects)
        self.assertIn('data-then="#/">Switch</button>', projects)

    def test_signing_in_shows_a_loading_screen_and_background_refreshes_leave_it_alone(self):
        js = self.js
        self.assertIn("function showSigningIn", js)
        self.assertIn(".signing-in", (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text())
        refresh = js[js.index("async function refreshState("):][:200]
        self.assertIn("if (signingIn && !opening) return;", refresh)  # the 5 s poll must not redraw the gate mid sign-in
        self.assertIn("if (signingIn) return;", js[js.index("async function route()"):][:200])
        sso = js[js.index("const wireSso"):js.index("$(\"#redirect-fallback\")")]  # the provider buttons
        fallback = js[js.index("$(\"#redirect-fallback\")"):js.index("wireSso(\"#google-signin-btn\"")]
        self.assertLess(sso.index("signingIn = true"), sso.index("signInWithPopup"))  # set before the provider window opens
        self.assertLess(sso.index("showSigningIn("), sso.index("afterProviderSignIn("))  # loading screen before the token exchange
        self.assertEqual(sso.count("endSigningIn()"), 1)  # on failure here; on success in unlockWith, so it can never spin forever
        unlock = js[js.index("async function unlockWith"):js.index("let accountPoll =")]
        self.assertIn("endSigningIn()", unlock)
        after = js[js.index("async function afterProviderSignIn"):js.index("async function unlockWith")]
        self.assertIn("api(\"auth\"", after)
        self.assertIn("unlockWith(", after)
        # Desktop pop-up failures retain their opt-in fallback. Mobile visits use the auth hostname so the app and
        # Firebase's redirect helper share storage; the behavior tests exercise both paths.
        self.assertIn("if (useSameTabSignIn())", sso)
        self.assertIn("signInWithRedirect", sso)  # mobile stays in this tab; desktop retains its opt-in fallback
        self.assertIn("Allow pop-ups for this site", sso)
        self.assertIn('id="redirect-fallback"', js)
        self.assertIn("signInWithRedirect", fallback)  # only when asked for, from the fallback link
        self.assertIn("initial state", js[js.index("Redirect sign-in notice"):][:600])  # and that error, if it reaches the app, is explained
        self.assertIn("pendingRedirect", js)  # coming back from a redirect shows loading, not the options
        self.assertIn("orchestrator_pending_signin", js)  # preserves in-flight redirect flag across page reloads
        self.assertIn('loadingSkeleton("home")', js[js.index("function showSigningIn"):js.index("function showSigningIn") + 1400])
        self.assertIn("showSigningIn(\"Unlocking…\")", js)  # the token form too

    def test_what_the_home_menu_held_lives_on_the_page_it_belongs_to(self):
        self.assertIn('Run all tests', self.js)  # Tests
        self.assertIn('Expand coverage', self.js)
        self.assertNotIn('["Build", act("build")', self.js)
        onboarding = self.js[self.js.index("pages.checkup = async"):self.js.index("pages.help = async")]
        self.assertIn('Computer readiness', onboarding)
        self.assertIn('Technical details', onboarding)
        for action in ("check", "check_config", "worker_check", "test"):  # and every environment check, in one place
            self.assertIn(f'["{action}", ', self.js)
        self.assertNotIn('href="#/readiness"', onboarding)
        self.assertIn('act("distribute")', self.js)  # Delivery
        self.assertIn('act("logs_pull")', self.js)  # Device logs
        self.assertIn("Developer console", self.html + self.js)

    def test_test_menu_actions_and_button_widths(self):
        tests_src = self.js[self.js.index("pages.tests = async"):self.js.index("pages.git = async")]
        self.assertIn("Run all tests", tests_src)
        self.assertIn("Expand coverage", tests_src)
        self.assertNotIn("moreMenu", tests_src)
        self.assertNotIn('act("build")', tests_src)
        self.assertNotIn("Refresh list", tests_src)
        self.assertLess(tests_src.index("Expand coverage</button>"), tests_src.index("Run all tests</button>"), "the main action comes last")
        self.assertNotIn('.topbar-actions > .test-run-all-btn', self.css)  # as wide as its words, like every button
        self.assertIn("effectiveCov.total_lines", tests_src)
        self.assertIn("effectiveCov.total_lines.toLocaleString()", tests_src)
        self.assertNotIn("Coverage target (%)", tests_src)
        self.assertIn('${measured ? "Recalculate" : "Calculate"}', tests_src)
        self.assertNotIn("Measure again", tests_src)
        self.assertNotIn("Measure coverage", tests_src)
        self.assertIn(".input-with-suffix", self.css)
        self.assertIn(".input-suffix", self.css)

    def test_run_screen_stop_button_in_same_row_as_title(self):
        # Stop button on in-progress screens is placed on the right side, same row as the title
        self.assertIn('.topbar:has(> .topbar-actions > [data-stop])', self.css)
        self.assertIn('body[data-page="run"] .topbar', self.css)
        self.assertIn('"title actions"', self.css)
        self.assertIn('.topbar:has(> .topbar-actions > [data-stop]) .topbar-actions', self.css)
        self.assertIn('grid-area: actions;', self.css)

    def test_stop_job_confirmation_modal_spinner_and_toast(self):
        # Tapping stop has a confirmation modal using formDialog
        self.assertIn("async function stopJob(", self.js)
        self.assertIn('formDialog(title, body, okLabel, { danger: true, compact: true })', self.js)
        self.assertIn('"Stop this job?"', self.js)
        self.assertIn('"Stop job"', self.js)

    def test_delivery_branch_meta_container_and_labels(self):
        delivery_src = self.js[self.js.index("pages.delivery = async"):self.js.index('pages["delivery-setup"] = async')]
        self.assertNotIn("Latest commit", delivery_src)
        self.assertNotIn("Latest job", delivery_src)
        self.assertNotIn("branch-job-link", delivery_src)
        self.assertNotIn("Release versions", delivery_src)
        self.assertNotIn("Latest release", delivery_src)
        self.assertNotIn("Create release tag", delivery_src)
        self.assertIn(".branch-meta-box {", self.css)
        self.assertIn("background: var(--panel-2);", self.css)
        self.assertIn(".branch-meta-row {", self.css)
        self.assertIn(".branch-meta-tag {", self.css)
        # Stopping uses an overlay with a static status indicator.
        self.assertIn('live-run-overlay', self.js)
        self.assertIn('role="status"', self.js)
        self.assertIn('aria-busy="true"', self.js)
        self.assertIn('Stopping…', self.js)
        # Toast confirms once stopped
        self.assertIn('toast(hasJob ? "Job stopped" : "Run stopped")', self.js)
        # CSS rules for card overlay and spinner
        self.assertIn('.live-run { position: relative;', self.css)
        self.assertIn('.live-run.stopping { pointer-events: none; }', self.css)
        self.assertIn('.live-run-overlay {', self.css)
        self.assertIn('activityView.renderIcon("stopping")', self.js)


    def test_back_button_chevron_beside_title_without_text(self):
        # Back button is a chevron icon only, placed on the same row to the left of the title
        self.assertIn('<div class="topbar-title-row">', self.html)
        self.assertIn('<a class="back-link" id="back-link" href="#/" aria-label="Back" title="Back" hidden><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></a>', self.html)
        self.assertNotIn('>Back<', self.html)
        self.assertIn('.topbar-title-row {', self.css)
        self.assertIn('.back-link .icon {', self.css)
        self.assertIn('width: 22px;', self.css)
        self.assertIn('height: 22px;', self.css)
        self.assertIn('stroke-width: 2.5;', self.css)
        self.assertIn('transform: rotate(180deg);', self.css)

    def test_product_topbar_buttons_color_background_and_centered(self):
        # Product topbar buttons (Draft, Import) use color background and are centered; file link is larger
        self.assertNotIn('id="prd-view"', self.js)
        self.assertNotIn('>View .md<', self.js)
        self.assertIn('id="prd-draft">${prdFilled() ? "Update with AI" : "Draft with AI"}</button>', self.js)
        self.assertIn('<button class="btn" id="prd-import">Import PRD</button>', self.js)
        self.assertIn('prd-file-link', self.js)
        self.assertIn('.prd-file-link', self.css)
        self.assertIn('body[data-page="product"] .topbar {', self.css)
        self.assertIn('body[data-page="product"] .topbar:has(#page-sub[hidden]):has(#topbar-actions:empty):has(#back-link[hidden])', self.css)
        self.assertIn('body[data-page="product"] .topbar-actions {', self.css)
        self.assertIn('body[data-page="product"] .topbar-actions .btn {', self.css)
        self.assertIn('background: var(--accent);', self.css)
        self.assertIn('color: var(--accent-ink);', self.css)

    def test_visual_check_done_container_thumbnails_and_lightbox(self):
        # Visual check results are shown as thumbnails in the done container and can be opened
        self.assertIn('.visual-check-banner', self.css)
        self.assertIn('.visual-check-grid', self.css)
        self.assertIn('.visual-check-thumb-card', self.css)
        self.assertIn('dialog.dialog-image-viewer', self.css)
        self.assertIn('getVisualCheckForRun(', self.js)
        self.assertIn('openImageModal(', self.js)
        self.assertIn('wireImagePreviews(', self.js)
        self.assertIn('visual-check-banner', self.js)
        self.assertIn('data-preview-img', self.js)

    def test_new_job_asks_what_each_kind_needs_and_has_no_you_decide_toggle(self):
        form = self.js[self.js.index("pages.new = async"):self.js.index("const FEATURE_STATUS")]
        for needle in ("Describe repro steps 1 line at a time.", "What should happen instead?", "Look and feel", "Other logs or screenshots",
                       "Choose area to test", "What would you like to do?", "recent-logs", "uploadFile(", "Link from your apps", 'aria-label="Add context" title="Add context">'):
            self.assertIn(needle, form, needle)
        self.assertNotIn("You decide the details", self.js)
        self.assertNotIn("recommend", form.lower().replace("recommended", ""))

    def test_product_documents_are_reachable_from_home_help_palette_and_the_new_project_flow(self):
        self.assertIn("productStripHtml(home.product", self.js)
        home = self.js[self.js.index("pages.home = async"):self.js.index("function jobHeaderActions")]
        self.assertLess(home.index("productStripHtml(home.product"), home.index('class="job-table"'))  # toward the top of the main screen
        self.assertIn('"#/product"', self.js)
        self.assertIn('<script src="markdown.js">', self.html)
        self.assertIn('class="product-pitch"', self.js)
        self.assertNotIn("Product requirements ready", self.js)  # the new-project result goes straight to setup instead
        self.assertIn('href="#/product?section=architecture">Architecture', self.js)
        self.assertIn("How do I get better plans?", self.js)
        self.assertNotIn("#/product/", self.js)  # one document, no sub-pages

    def test_a_blank_screen_gets_a_loading_message_after_a_moment(self):
        route = self.js[self.js.index("async function route()"):][:4500]
        self.assertIn('classList.add("route-loading")', route)  # and tapping gives an instant cue
        self.assertIn("function loadingSkeleton(page", self.js)
        self.assertIn("loadingSkeleton(r.page)", route)  # shaped like the page being opened
        shapes = self.js[self.js.index("const SKELETON_KINDS"):self.js.index("let routeToken")]
        for kind in ("home:", "job:", "tests:", "run:", "config:", "form:", "list:", "generic:"):
            self.assertIn(kind, shapes)
        self.assertIn("prefers-reduced-motion: reduce) { .skeleton", self.css)

    def test_the_first_feature_or_design_is_nudged_toward_defining_the_product(self):
        form = self.js[self.js.index("pages.new = async"):self.js.index("const FEATURE_STATUS")]
        self.assertIn('st.type === "feature" || st.type === "design"', form)
        self.assertIn("Define product", form)
        self.assertIn("Skip for now", form)
        self.assertIn("sections.some((x) => x.filled)", form)  # nothing at all is written yet (every section is optional, so any one counts)

    def test_the_product_page_is_one_document_with_five_sections_you_can_edit_import_and_restore(self):
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        for part in ('data-prd-edit', 'api("product/settings"', 'api("product/revert"', 'product/history/', '"product/import"', '"product/design"', 'product/reference',
                     'api("product/draft"', "Update this automatically when jobs finish", "Import PRD"):
            self.assertIn(part, page, part)
        self.assertNotIn("Help me with this", self.js)  # removed
        self.assertNotIn("product/refine", self.js)
        self.assertNotIn("Import a PRD", self.js)  # the button just says Import PRD
        self.assertNotIn("product/scaffold", self.js)  # no six documents to create
        self.assertNotIn("last-review", self.js)  # and no separate review job
        self.assertNotIn("Current products", page)
        self.assertNotIn("current-products-title", page)
        self.assertIn("#prd-panel:empty { display: none; }", self.css)
        self.assertIn('title: "Product"', page)
        self.assertIn("<h2>Product requirements</h2>", page)
        self.assertIn("Press Enter to add another feature", page)
        self.assertIn("prd-features-edit", page)
        self.assertIn("prd-link-input", page)
        self.assertIn("prd-reverse", page)
        self.assertIn("Reverse engineer", page)
        self.assertIn("REA", page)
        self.assertIn('"product/reverse"', page)
        # Look and feel takes uploads, a pasted link, and an item picked from a connected app (Figma).
        self.assertIn("linkPickerHtml({ prefer: [\"figma\"]", page)

    def test_prd_markdown_rendered_flat_on_docs_page(self):
        docs = self.js[self.js.index("pages.docs = async"):self.js.index("pages.product = async")]
        prd_section = docs[docs.index('kind === "product"'):docs.index('kind === "job"')]
        self.assertIn('Markdown.render(p.text)', prd_section)
        self.assertNotIn('<pre class="file">${esc(p.text)}</pre>', prd_section)
        self.assertIn('actions: ""', prd_section)
        self.assertIn('class="card-h"', prd_section)
        self.assertIn('class="card-actions"', prd_section)
        self.assertIn('id="prd-download">Download</button>', prd_section)
        self.assertIn('id="prd-copy-path"', prd_section)

    def test_connected_apps_subsection_of_import_lists_apps_and_links_to_connections(self):
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        self.assertIn('reference-imports', page)
        self.assertIn('id="prd-link-form"', page)
        self.assertIn('id="prd-link-input"', page)
        self.assertNotIn('id="prd-add-link"', page)
        self.assertIn('connected-apps-list', page)
        self.assertIn('"Bring in designs and tickets from Figma, Jira or Trello."', page)  # nothing connected: no "None connected", just the button
        self.assertNotIn("None connected", page[page.index('id="prd-apps-section"'):][:1200])
        pkgs = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertNotIn('id="pkg-review-card"', pkgs)
        self.assertIn('providerIcon(a.id)', page)
        self.assertIn('href="#/connections"', page)
        self.assertIn('Connect more', page)
        self.assertIn('${connectedApps.length ? `<button type="button" class="btn small primary" id="prd-add-app">Choose reference</button>` : ""}', page)
        self.assertIn('data-prd-figma>Figma items</button>', page)
        self.assertIn('<a href="#/connections">Figma items</a>', page)
        self.assertNotIn('disabled title="Connect an app first"', page)
        self.assertIn('.brand-icon', self.css)
        picker = self.js[self.js.index("async function linkPickerHtml"):self.js.index("// ---- References:")]
        self.assertIn('Connected apps:', picker)
        self.assertIn('href="#/connections"', picker)
        self.assertIn('.prd-drop.reference-file-picker { background: var(--panel); }', self.css)
        rule = self.css[self.css.index(".prd-drop.file-picker { width: 100%"):][:500]
        self.assertIn("border: 2px dashed var(--border)", rule)  # the title, button, hint and types sit in one dashed container...
        self.assertNotIn(".file-picker-target { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: var(--space-3); width: 100%; min-height", self.css)
        target = self.css[self.css.index(".file-picker-target {"):][:200]
        self.assertNotIn("border:", target)  # ...not a second box inside the first

    def test_hosted_self_healing_and_reconnection(self):
        # Hosted app auto-reconnects and relocates without locking user into sign-in gate
        self.assertIn("authResolved = true", self.js)
        self.assertIn("relocateMachine().catch", self.js)
        self.assertIn("Account.pickMachine(machines, remembered)", self.js)
        self.assertIn("https://${stored}", self.js)

    def test_last_used_login_method_highlight_and_tag(self):
        # Last used login method is tracked and visually tagged in the sign-in gate
        self.assertIn("getLastLoginMethod()", self.js)
        self.assertIn("setLastLoginMethod(", self.js)
        self.assertIn("orchestrator_last_login_method", self.js)
        self.assertIn(".last-used-tag", self.css)
        self.assertIn(".sso-btn.last-used", self.css)
        self.assertIn("Last used", self.js)

    def test_signin_modal_sso_icons_alignment_and_assets(self):
        # SSO button icons align in a fixed column and preserve provider branding.
        css = (self.STATIC / "style.css").read_text()
        self.assertIn(".sso-btn .icon {", css)
        self.assertIn("position: absolute;", css)
        self.assertIn("left: var(--space-4);", css)
        self.assertIn("top: 50%;", css)
        self.assertIn("transform: translateY(-50%);", css)
        self.assertIn(".sso-btn.apple-btn,", css)
        self.assertIn(".sso-btn.github-btn {", css)
        self.assertNotIn(".sso-btn.apple-btn {\n  background: #000;", css)
        index_html = (self.STATIC / "index.html").read_text()
        self.assertIn('<use href="#i-google"/>', self.js)
        self.assertIn('<symbol id="i-google" viewBox="0 0 24 24">', index_html)
        self.assertIn("object-fit: contain;", css)
        self.assertIn('<symbol id="i-apple" viewBox="17 14 22 22">', index_html)
        self.assertIn('<symbol id="i-github" viewBox="0 0 24 24">', index_html)
        self.assertIn(".signin-wrap {", css)
        self.assertIn("align-items: flex-start;", css)
        self.assertNotIn("min-height: calc(100vh - 120px);", css)
        self.assertIn(".app.session-locked .topbar {", css)

    def test_signin_modal_email_option(self):
        # Continue with email option appears below the OAuth providers (Google, Apple, GitHub)
        index_html = (self.STATIC / "index.html").read_text()
        self.assertIn('<symbol id="i-mail" viewBox="0 0 24 24">', index_html)
        css = (self.STATIC / "style.css").read_text()
        self.assertIn(".sso-btn.email-btn {", css)
        self.assertIn(".email-signin-panel {", css)
        js = self.js
        self.assertIn('id="email-signin-btn"', js)
        self.assertIn('Continue with email', js)
        # Positioned after GitHub button
        github_idx = js.index('id="github-signin-btn"')
        email_idx = js.index('id="email-signin-btn"')
        self.assertGreater(email_idx, github_idx)
        # Email panel and handlers
        self.assertIn('id="email-signin-panel"', js)
        self.assertIn('id="email-auth-form"', js)
        self.assertIn('signInWithEmailAndPassword', js)
        self.assertIn('createUserWithEmailAndPassword', js)
        self.assertIn('PasswordReset.requestReset(', js)  # reset-password.js sends it, and says the same thing for every address
        self.assertIn('sendSignInLinkToEmail', js)
        self.assertIn('isSignInWithEmailLink', js)

    def test_create_account_email_only_and_signin_link_flow(self):
        js = self.js
        css = (self.STATIC / "style.css").read_text()
        self.assertIn(".email-auth-notice", css)
        self.assertIn(".email-auth-suggestion", css)
        self.assertIn('id="email-auth-notice"', js)
        self.assertIn('id="email-auth-suggestion"', js)
        # Create account starts with email only: password wrap is hidden and password is not required
        self.assertIn('emailPwWrap.hidden = true', js)
        self.assertIn('emailPw.required = false', js)
        # Unregistered suggestion pre-fills email and switches to signup
        self.assertIn('showUnregisteredSuggestion', js)
        self.assertIn('suggest-create-account-btn', js)
        self.assertIn('No account found for', js)
        # Email sign-in link sends link in lieu of password
        self.assertIn('sendEmailSignInLink', js)
        self.assertIn('showEmailConfirmGate', js)
        self.assertIn('orchestrator_email_for_signin', js)

    def test_signin_gate_does_not_refresh_under_user_input(self):
        # Background ticks and refreshState do not clobber inputs or redraw sign-in gate
        js = self.js
        tick_fn = js[js.index("async function tick()"):js.index("async function tick()") + 400]
        self.assertIn('view.querySelector(".signin-card:not(.signing-in)")', tick_fn)
        self.assertIn("view.contains(document.activeElement)", tick_fn)
        refresh_fn = js[js.index("async function refreshState("):js.index("async function refreshState(") + 600]
        self.assertIn('view.querySelector(".signin-card:not(.signing-in)")', refresh_fn)
        gate_fn = js[js.index("function showSignInGate"):js.index("function showSignInGate") + 400]
        gate_fn = js[js.index("function showSignInGate"):js.index("function showSignInGate") + 700]
        self.assertIn('view.querySelector(".signin-card:not(.signing-in):not(.account-card)")', gate_fn)
        self.assertIn("signin-gate-message", gate_fn)

    def test_signing_out_from_the_computers_screen_shows_the_sign_in_page(self):
        js = (self.STATIC / "app.js").read_text()
        start = js.index("function showSignInGate")
        head = js[start:js.index("setHeader(", start)]  # everything that can return before the page is drawn
        script = head + """return true; }
const drawn = {};
for (const card of ["signin-card account-card", "signin-card signing-in", "signin-card signin-plain", "signin-card email-confirm-card"]) {
  const has = card.split(" ");
  globalThis.signInMessage = () => {};
  globalThis.$ = () => null;
  globalThis.view = { querySelector: (sel) => [...sel.matchAll(/:not\\(\\.([\\w-]+)\\)/g)].every((m) => !has.includes(m[1])) ? {} : null };
  drawn[has[1]] = showSignInGate() === true;
}
process.stdout.write(JSON.stringify(drawn));"""
        out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, {"account-card": True, "signing-in": True, "signin-plain": False, "email-confirm-card": False})

    def test_signing_out_leaves_no_way_to_continue_as_the_account_just_left(self):
        js = (self.STATIC / "app.js").read_text()
        start = js.index("async function signOut()")
        script = js[start:js.index("\n}\n", start) + 3] + """
let user = "a@x.com", card = null, signingIn = false, state = {};
const view = { replaceChildren: () => { card = null; } };
globalThis.showSignInGate = () => { card ||= { offers: user }; };  // a card already showing is left alone
globalThis.stopAccountPoll = globalThis.endSigningIn = () => {};
globalThis.api = async () => {};
globalThis.disablePush = async () => {};
globalThis.localStorage = { removeItem() {} };
globalThis.window = { firebase: { auth: true }, location: { href: "https://x.example/" }, history: {} };
globalThis.firebase = { auth: () => ({ signOut: async () => { user = null; } }) };
globalThis.document = { querySelectorAll: () => [] };
signOut().then(() => { process.stdout.write(JSON.stringify(card)); process.exit(0); });
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertEqual(json.loads(out), {"offers": None})

    def test_action_icons_and_guidance_centering(self):
        # Action icons (play, alert, refresh, trash, key) are defined in index.html
        index_html = (self.STATIC / "index.html").read_text()
        for sym in ("i-play", "i-alert", "i-refresh", "i-trash", "i-key"):
            self.assertIn(f'<symbol id="{sym}"', index_html)
        css = (self.STATIC / "style.css").read_text()
        self.assertIn("text-align: center;", css[css.index(".btn, .btn.secondary {"):css.index(".btn, .btn.secondary {") + 600])
        # visual_check has dedicated failure guidance
        js = self.js
        guidance = js[js.index("function runFailureGuidance(r"):js.index("function runStatus(")]
        self.assertIn('r.action === "visual_check"', guidance)
        self.assertIn("Swift package resolution required", guidance)

    def test_signin_modal_omits_orchestrator_icon_and_title(self):
        # No "Orchestrator" title row on the sign-in screen: just the logo over "Sign in", as in the login design it follows
        gate = self.js[self.js.index("function showSignInGate"):self.js.index("function showSignInGate") + 2500]
        card = gate[gate.index('<div class="signin-card'):]
        self.assertNotIn("signin-brand", card)
        self.assertEqual(card.count("brand-mark"), 1)
        signing_in = self.js[self.js.index("function showSigningIn"):self.js.index("function cpApi")]
        signing_in_card = signing_in[signing_in.index('<div class="signin-card'):]
        self.assertNotIn("signin-brand", signing_in_card)
        self.assertNotIn("brand-mark", signing_in_card)

    def test_home_new_job_button_is_inside_jobs(self):
        home = self.js[self.js.index("pages.home = async"):self.js.index("function jobHeaderActions")]
        self.assertEqual(home.count('home-jobs-create'), 1)
        self.assertIn('home-jobs-create" href="#/new"', home)
        self.assertLess(home.index('id="home-jobs"'), home.index("home-jobs-create"))

    def test_slow_model_work_is_started_and_polled_not_held_open(self):
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        self.assertEqual(page.count("waitForTask("), 4)  # draft, import, reverse-engineering, and picking one up again on return; the epic breakdown polls the same way from its own section
        epics = self.js[self.js.index("function epicsSection("):self.js.index("pages.devlogs = async")]
        self.assertEqual(epics.count("waitForTask("), 1)
        fn = self.js[self.js.index("async function waitForTask"):self.js.index("function productStripHtml")]
        self.assertIn("product/task/", fn)
        self.assertIn("e.status === 404 || ++misses >= 4", fn)  # a dropped connection is retried, a vanished task is not
        self.assertIn("7 * 60 * 1000", fn)  # and it never spins for ever

    def test_epics_are_the_second_half_of_the_product_page_and_the_breakdown_is_offered_once(self):
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        self.assertNotIn("pages.epics", self.js)
        self.assertNotIn('data-route="epics"', (self.STATIC / "index.html").read_text())
        self.assertIn('"epics": "product?section=epics"', (self.STATIC / "routes.js").read_text())  # old links land on the section
        self.assertIn("epicsSection(epicsData", page)
        self.assertLess(page.index("epics.html()"), page.index('>Keeping it up to date<'))  # after the requirements, before upkeep and History
        self.assertIn('id="sec-epics"', self.js)
        self.assertNotIn("suggestFeatures", self.js)  # one way to break the PRD down
        self.assertNotIn('api("features/propose"', self.js)
        self.assertNotIn("function offerBreakdown", page)
        self.assertNotIn("offerBreakdown();", page)
        epics = self.js[self.js.index("function epicsSection("):][:2500]
        self.assertIn("Optional epic breakdown", epics)
        self.assertNotIn("Epics fill in here on their own", epics)
        self.assertNotIn("Anything in any field is enough", epics)
        self.assertNotIn("Write your product requirements first.", epics)
        self.assertIn('query?.get("suggest") === "1"', page)  # the old link still lands somewhere useful
        self.assertIn("epics?.mount(start)", page)  # opened from an explicit link, it starts straight away

    def test_the_epics_section_breaks_down_approves_declines_and_works_with_jira(self):
        page = self.js[self.js.index("function epicsSection("):self.js.index("pages.devlogs = async")]
        for part in ('api("epics/breakdown"', 'api("epics/decide"', 'api("epics/jira")', 'api("epics/jira/send"', 'api("epics/jira/import"',
                     'api("epics/jira/project"', "FeaturePlan.renderSuggested", "FeaturePlan.renderApproved", "FeaturePlan.renderDeclined",
                     "FeaturePlan.renderJiraImport", "dataset.needs", 'method: "DELETE"', "#/connections?connect=jira"):
            self.assertIn(part, page, part)
        self.assertIn("if (start && ov.prd_filled && !ov.epics.length) breakDown()", page)
        self.assertIn('api("epics/answers"', page)
        self.assertIn("await onPrdChanged()", page)  # an answer changed the requirements above, so they redraw
        self.assertLess(page.index("breakdownCard()}${ov.prd_filled ? FeaturePlan.renderQuestions"), page.index("FeaturePlan.renderSuggested(ov.epics"))  # the questions sit beneath the breakdown card
        self.assertIn('formDialog("Break down again?"', page)  # saving answers then asks whether to break down again
        self.assertLess(page.index("Nothing is sent until you press the button"), page.index('id="epic-jira-panel"'))

    def test_the_new_project_wizard_ends_with_an_optional_break_it_down_step(self):
        self.assertNotIn("const NP_STEPS", self.js)
        done = self.js[self.js.index('// step === "create"'):][:2800]
        for part in ('href="#/home">Open project', 'href="#/product?section=architecture">Architecture'):
            self.assertIn(part, done, part)

    def test_working_on_it_is_a_prominent_spinner_with_a_timer(self):
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        busy = page[page.index("const busy ="):][:900]
        for part in ('class="prd-busy"', 'activityView.renderLoading()', 'role="status"', "data-elapsed", "Math.floor"):
            self.assertIn(part, busy, part)
        css = self.css[self.css.index(".prd-busy {"):][:400]
        self.assertIn("var(--accent)", css)  # in the accent colour, on its soft tint
        self.assertIn("var(--accent-soft)", css)

    def test_draft_with_ai_button_and_cancellation(self):
        # Button label is "Draft with AI" across all PRD entry points
        self.assertIn('label: "Draft with AI", tone: "primary", href: "#/product?draft=1"', self.js)
        self.assertIn('id="prd-draft">${prdFilled() ? "Update with AI" : "Draft with AI"}</button>', self.js)
        self.assertNotIn('id="prd-start-draft"', self.js)
        self.assertNotIn('>Draft PRD<', self.js)
        # Busy indicator says it can take a few minutes and provides a cancel/stop option
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        self.assertIn("This can take a few minutes.", page)
        self.assertIn('id="prd-busy-cancel"', page)
        self.assertIn('method: "DELETE"', page)
        self.assertIn('toast("Draft cancelled", "cancel")', page)
        self.assertIn(".msg-cancel { --kind: var(--warn); }", self.css)
        # Proposed view shows subsections with revert and edit buttons, auto-saving without top approve/discard
        self.assertNotIn('id="prd-approve-all"', page)
        self.assertNotIn('id="prd-discard"', page)
        self.assertNotIn('data-approve-sec=', page)
        self.assertIn('data-revert-sec=', page)
        self.assertIn('data-edit-sec=', page)
        self.assertIn('id="prd-proposal-done"', page)
        self.assertIn('proposal-sections', page)
        self.assertIn('proposal-summary', page)
        proposal_fn = page[page.index("const proposalView"):page.index("const busy")]
        self.assertNotIn('<pre class="diff"', proposal_fn)
        self.assertNotIn('Read the whole proposed document', proposal_fn)

    def test_a_running_draft_or_import_is_picked_up_again_when_you_come_back_to_the_page(self):
        # The work runs on the computer; the page remembers which task it was, per project, and follows it again on return.
        self.assertIn("const prdPending = {", self.js)
        self.assertIn("orchestrator_prd_pending:", self.js)
        page = self.js[self.js.index("pages.product = async"):self.js.index("async function hydrateAuthImages")]
        self.assertIn("prdPending.set({ task: taskId, source: \"draft\"", page)
        self.assertIn("prdPending.set({ task: taskId, source: \"import\"", page)
        self.assertIn("const resumePending = async () =>", page)
        self.assertIn("else if (prdPending.get()) resumePending();", page)
        # Finishing, failing or cancelling forgets it, and a page that was left never applies the result behind the person's back.
        self.assertGreaterEqual(page.count("prdPending.clear()"), 6)
        self.assertGreaterEqual(page.count("run !== prdRun"), 5)

    def test_import_takes_a_dropped_file_and_waits_for_submit(self):
        page = self.js[self.js.index("const importPanel"):self.js.index("An existing project: read what is there")]
        for part in ('id="prd-drop"', '"dragover"', '"drop"', "e.dataTransfer?.files?.[0]", "if (f) setFile(f)", "e.preventDefault()", 'zone.addEventListener("keydown"'):
            self.assertIn(part, page, part)
        self.assertIn('id="prd-import-go" data-why="Choose a file or paste text first." disabled>Submit</button>', page)
        self.assertIn("goBtn.disabled = !picked && !textEl.value.trim()", page)
        read = self.js[self.js.index("const readPrd"):self.js.index("const importPanel")]
        self.assertIn("NJ_UPLOAD_LIMIT", read)  # a dropped file is checked like a chosen one
        self.assertIn("md|markdown|txt|docx|pdf", read)
        self.assertIn(".prd-drop.over", self.css)
        self.assertIn("pointer: coarse", self.css)  # phones have nothing to drag, so they are not told to
        self.assertIn("filePickerContent(", page)
        self.assertIn("Browse files", self.js)
        self.assertNotIn("click to choose one", page)

    def test_home_shows_what_the_product_is_without_the_section_buttons(self):
        card = self.js[self.js.index("function productStripHtml"):self.js.index("pages.product =")]
        self.assertNotIn("doc-chip", card)
        self.assertNotIn("p.sections.map", card)
        self.assertIn("Import PRD", card)
        self.assertNotIn("doc-chip", self.css)  # and the styles went with them

    def test_an_automatic_update_is_announced_over_the_page_with_see_what_changed_undo_and_dismiss(self):
        fn = self.js[self.js.index("function showPrdUpdate"):self.js.index("// Slow model work runs on the server")]
        for part in ('id: `prd:${note.id}`', "sticky: true", "See what changed", '"Undo"', "api(\"product/dismiss\"", "undoPrdUpdate(note.id)", "onDismiss: seen"):
            self.assertIn(part, fn, part)
        self.assertIn("if (!first) Notifications.show", fn)  # a browser alert only for an update that happens while you are here
        self.assertNotIn("prdNoticeHtml", self.js)  # no separate banners on Home and the Product page any more
        refresh_start = self.js.index("async function refreshState(")
        refresh = self.js[refresh_start:self.js.index("} catch (e) {", refresh_start)]
        self.assertIn("showPrdUpdate(newState.product_notice)", refresh)
        home = self.js[self.js.index("function productStripHtml"):][:1500]
        self.assertNotIn("notice", home)

    def test_a_change_to_the_model_list_is_announced_with_automatic_dismissal(self):
        fn = self.js[self.js.index("function showModelsUpdate"):self.js.index("async function undoPrdUpdate")]
        for part in ('id: `models:${note.id}`', "See models", '"#/config/ai"', 'api("models/dismiss"', "onDismiss: seen", "AI models updated"):
            self.assertIn(part, fn, part)
        self.assertNotIn("sticky: true", fn)
        self.assertIn("if (!first) Notifications.show", fn)  # a browser alert only for a change that happens while you are here
        refresh_start = self.js.index("async function refreshState(")
        refresh = self.js[refresh_start:self.js.index("} catch (e) {", refresh_start)]
        self.assertIn("showModelsUpdate(newState.models_notice)", refresh)

    def test_failing_tests_and_defects_offer_a_prefilled_bug_report(self):
        for part in ("const failingTests = ", "const bugLink = (summary, spec)", "#/new?type=bug&summary=", "Report as bug", "defectsHtml",
                     "found in the code", "job.production_defects", "Fix the tests</em> rewrites it"):
            self.assertIn(part, self.js, part)
        self.assertIn("${defectsHtml}", self.js)
        for part in ("test file\")} written", "No tasks needed"):
            self.assertIn(part, self.js)
        for part in ("testsClass(j)", "job-tests"):
            self.assertIn(part, self.js)
        self.assertIn(".job-table-row.job-tests", (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text())
        for part in ("Why no test was written", "Not written", "could not be written as automated"):
            self.assertIn(part, self.js)
        for part in ("Coverage is now", "delivery.coverage"):
            self.assertIn(part, self.js)
        for part in ("data-report-defect", "Create bug job", "Open bug job", "/defects/${btn.dataset.reportDefect}/report", "Found by"):
            self.assertIn(part, self.js)
        for part in ("What this job delivered", "Recommended next step", "Couldn't finish:", "data.delivery"):
            self.assertIn(part, self.js)

    def test_design_images_load_with_the_token_not_a_bare_img_src(self):
        self.assertIn("data-auth-src", self.js)
        self.assertIn("img-src 'self' data: blob:", (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "server.py").read_text())
        fn = self.js[self.js.index("async function hydrateAuthImages"):][:900]
        self.assertIn("Authorization", fn)
        self.assertIn("createObjectURL", fn)

    def test_visible_keyboard_focus_for_all_controls(self):
        self.assertIn(":focus-visible { outline: 2px solid var(--accent)", self.css)

    def test_job_hero_and_containers_use_design_tokens(self):
        self.assertIn(".status-title { margin: 0; min-width: 0; font-size: var(--type-heading); font-weight: var(--weight-bold);", self.css)
        self.assertIn(".status-card.tone-attention { border-color: var(--warn); background: var(--warn-soft); }", self.css)
        self.assertIn(".banner { display: flex; align-items: center; gap: var(--container-title-gap) var(--container-pad-x); padding: var(--container-pad-y) var(--container-pad-x); border-radius: var(--radius); border: 1px solid var(--border);", self.css)
        self.assertIn(".notice { padding: var(--container-pad-y) var(--container-pad-x); border-radius: var(--radius); border: 1px solid var(--warn);", self.css)

    def test_setup_checklist_js_handles_git_init_and_github_create(self):
        self.assertIn('api("setup/git-init"', self.js)
        self.assertIn('api("setup/github-create"', self.js)
        self.assertIn("Create GitHub repository", self.js)

    def test_console_stopped_message_in_js(self):
        self.assertIn("function consoleSessionState(", self.js)
        for label in ("Connected", "Reconnecting…", "Connection lost", "Session ended", "Couldn’t start console", "End session", "Open console"):
            self.assertIn(label, self.js)
        fn = self.js[self.js.index("function nextStep(r)"):self.js.index("pages.run =")]
        self.assertIn('r.action === "console"', fn)

    def test_console_ux_fullscreen_and_simplified_keys(self):
        self.assertIn('id="term-fullscreen-btn"', self.js)
        self.assertIn(".term-wrap.term-fullscreen", self.css)
        self.assertIn('wireRunTabs(id, isConsole)', self.js)
        for action in ('data-term-action="copy"', 'data-term-action="find"', 'data-term-action="download"', 'data-term-action="clear"', 'data-term-action="end"'):
            self.assertIn(action, self.js)
        keys_block = self.js[self.js.index("const KEYS = ["):self.js.index("];", self.js.index("const KEYS = [")) + 2]
        for removed in ('["y",', '["n",', '["q",'):
            self.assertNotIn(removed, keys_block)
        cfg_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "configuration.js").read_text()
        self.assertIn('id: "console", label: "Developer console"', cfg_js)

    def test_job_type_cards_have_thematic_dimmed_and_brightened_background_art(self):
        self.assertIn(".job-type-card {", self.css)
        self.assertIn(".job-type-card::before {", self.css)
        self.assertIn(".job-type-card:has(input:checked)::before {", self.css)
        for job_type in ("bug", "feature", "design", "coverage", "quick"):
            self.assertIn(f".job-type-{job_type}::before {{ background-image: url('data:image/svg+xml,", self.css)
            self.assertIn(f".job-type-{job_type} {{ --job: var(--job-{job_type}); }}", self.css)
            self.assertEqual(self.css.count(f"--job-{job_type}: #"), 2, "a light and a dark colour")
        # The selected card takes its type's colour (and must outrank `.segmented label:has(input:checked)`).
        self.assertIn(".segmented .job-type-card:has(input:checked) { border-color: var(--job);", self.css)
        self.assertIn("job-type-card job-type-${v}", self.js)

    def test_auto_improve_orchestrator_page_renders_creation_form_and_tracked_jobs(self):
        self.assertIn('pages["auto-improve"]', self.js)
        self.assertNotIn('id="auto-improve-btn"', self.html)  # improving Orchestrator is an option inside Feedback
        self.assertNotIn('href="#/auto-improve"', self.html)  # no sidebar link; Help and the palette still reach the page
        self.assertNotIn('data-route="auto-improve"', self.html)
        self.assertIn('id="auto-improve-job-form"', self.js)
        self.assertIn('Tracked improvements', self.js)
        self.assertIn('data-submit-job', self.js)
        self.assertIn('Submit for prize', self.js)
        self.assertIn('job-type-auto-improve', self.js)
        self.assertIn('Build features and fixes for Orchestrator itself', self.js)
        self.assertNotIn('Switch to swift-orchestrator', self.js)
        self.assertNotIn('You are currently in', self.js)
        self.assertIn('job-type-feature', self.js)
        self.assertIn('job-type-bug', self.js)
        # Ensure UI polish and quick fix options are removed from auto-improve
        auto_improve_page = self.js[self.js.index('pages["auto-improve"] ='):self.js.index('function attachSavedTerminal')]
        self.assertNotIn('job-type-design', auto_improve_page)
        self.assertNotIn('job-type-quick', auto_improve_page)
        # Verify button placement guidelines: no page header action competing with form
        self.assertIn('actions: ""', auto_improve_page)
        self.assertIn('Start job', auto_improve_page)


class ScopeEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def sh(self, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, env=env)

    def setUp(self):
        super().setUp()
        self.sh("init", "-q", "-b", "main")
        (self.root / "src").mkdir()
        (self.root / "src" / "seat.py").write_text("x = 1\n")
        (self.root / "src" / "other.py").write_text("y = 1\n")
        self.sh("add", "src")
        self.sh("commit", "-qm", "base")
        self.sh("checkout", "-qb", "ai/issue-1")
        (self.root / "src" / "seat.py").write_text("x = 2\n" * 5)
        (self.root / "src" / "other.py").write_text("y = 2\n")
        (self.root / "src" / "helpers.py").write_text("def h():\n    pass\n")
        (self.root / "package.json").write_text('{"dependencies": {"left-pad": "1.0.0"}}\n')
        self.sh("add", "src", "package.json")
        self.sh("commit", "-qm", "work")
        self.sh("checkout", "-q", "main")
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job["plan"] = {"likely_files": ["src/seat.py"], "tasks": [{"title": "t", "likely_files": []}]}
        path.write_text(json.dumps(job))

    def scope(self):
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        return data["scope"]

    def test_the_detail_says_how_big_the_plan_is(self):
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        size = data["plan_size"]
        self.assertEqual((size["label"], size["tasks"], size["too_large"]), ("Small", 1, False))

    def test_reports_what_went_beyond_the_plan(self):
        scope = self.scope()
        by_kind = {f["kind"]: f for f in scope["findings"]}
        self.assertEqual(by_kind["manifest"]["files"], ["package.json"])
        self.assertEqual(by_kind["new_files"]["files"], ["src/helpers.py"])
        self.assertEqual(by_kind["outside_plan"]["files"], ["src/other.py"])
        self.assertEqual((scope["files"], scope["in_scope"], scope["flagged"]), (4, 1, 3))
        self.assertIn("src/helpers.py", scope["trim"]["spec"])

    def test_accepting_files_clears_them_and_reset_brings_them_back(self):
        res, data = self.request("POST", f"/api/jobs/{self.JOB}/scope", body={"op": "accept", "paths": ["src/other.py", "src/helpers.py"]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertEqual({f["kind"] for f in data["scope"]["findings"]}, {"manifest"})
        self.assertEqual(self.scope()["accepted"], 2)
        _, data = self.request("POST", f"/api/jobs/{self.JOB}/scope", body={"op": "reset"}, headers=UI_HEADERS)
        self.assertEqual(len(data["scope"]["findings"]), 3)

    def test_adopt_files_adds_them_to_plan_likely_files(self):
        res, data = self.request("POST", f"/api/jobs/{self.JOB}/scope", body={"op": "adopt", "paths": ["src/other.py", "src/helpers.py"]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        job_data = json.loads((self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json").read_text())
        self.assertIn("src/other.py", job_data["plan"]["likely_files"])
        self.assertIn("src/helpers.py", job_data["plan"]["likely_files"])

    def test_a_files_diff_is_available_inline(self):
        res, data = self.request("GET", f"/api/jobs/{self.JOB}/diff?path=src/seat.py")
        self.assertEqual((res.status, data["source"], data["binary"], data["truncated"]), (200, "branch", False, False))
        self.assertIn("-x = 1", data["diff"])
        self.assertIn("+x = 2", data["diff"])

    def test_orchestrators_own_files_are_not_listed_as_the_jobs_changes(self):
        self.sh("checkout", "-q", "ai/issue-1")
        (self.root / ".orchestrator" / "extra.json").write_text("{}")
        self.sh("add", "-f", ".orchestrator/extra.json")
        self.sh("commit", "-qm", "state")
        self.sh("checkout", "-q", "main")
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertNotIn(".orchestrator/extra.json", data["changes"]["files"])
        self.assertIn("src/seat.py", data["changes"]["files"])

    def test_only_files_in_the_jobs_changes_can_be_read(self):
        (self.root / "secret.txt").write_text("TOPSECRET")
        for path in ("secret.txt", "../secret.txt", "/etc/hosts", "", "src/untouched.py"):
            res, data = self.request("GET", f"/api/jobs/{self.JOB}/diff?path={path}")
            self.assertEqual(res.status, 404, path)
            self.assertNotIn("TOPSECRET", json.dumps(data))

    def test_binary_and_oversized_diffs_are_handled(self):
        self.sh("checkout", "-q", "ai/issue-1")
        (self.root / "logo.bin").write_bytes(bytes(range(256)) * 4)
        (self.root / "big.txt").write_text("line\n" * 40000)
        self.sh("add", "logo.bin", "big.txt")
        self.sh("commit", "-qm", "more")
        self.sh("checkout", "-q", "main")
        _, binary = self.request("GET", f"/api/jobs/{self.JOB}/diff?path=logo.bin")
        self.assertEqual((binary["binary"], binary["diff"]), (True, ""))
        _, big = self.request("GET", f"/api/jobs/{self.JOB}/diff?path=big.txt")
        self.assertTrue(big["truncated"])
        self.assertLessEqual(len(big["diff"]), ui.MAX_DIFF_CHARS)

    def test_accept_needs_files(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/scope", body={"op": "accept", "paths": []}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)

    def test_feature_paths_add_an_outside_feature_finding(self):
        ui.feature_store.create(self.root / ".orchestrator", "Seats", paths="src/seat.py")
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job["feature"] = "seats"
        path.write_text(json.dumps(job))
        kinds = [f["kind"] for f in self.scope()["findings"]]
        self.assertIn("outside_feature", kinds)

    def test_no_branch_means_no_scope_check(self):
        path = self.root / ".orchestrator" / "jobs" / "20260923-feature-2.json"
        path.write_text(json.dumps({"title": "Local only", "type": "feature", "status": "planned"}))
        _, data = self.request("GET", "/api/jobs/20260923-feature-2")
        self.assertIsNone(data["scope"])

    def test_requires_the_ui_header(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/scope", body={"op": "reset"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))


class CruftEndpointTests(ServerTestCase):
    """The Unneeded code card's data and its Keep it / Reset kept buttons, over the real API with a real branch."""
    JOB = "20260922-bug-1"

    def sh(self, *args):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, env=env)

    def setUp(self):
        super().setUp()
        self.sh("init", "-q", "-b", "main")
        (self.root / "src").mkdir()
        (self.root / "src" / "util.py").write_text("def format_date(d):\n    return str(d)\n")
        self.sh("add", "src")
        self.sh("commit", "-qm", "base")
        self.sh("checkout", "-qb", "ai/issue-1")
        (self.root / "src" / "board.py").write_text("def format_date(d):\n    return d.isoformat()\n\n\ndef rank_everyone(scores):\n    return sorted(scores)\n")
        self.sh("add", "src")
        self.sh("commit", "-qm", "work")
        self.sh("checkout", "-q", "main")

    def cruft(self):
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        return data["cruft"]

    def test_the_job_detail_reports_the_duplicate_and_the_unused_helper(self):
        cruft = self.cruft()
        self.assertEqual(sorted((f["kind"], f["files"][0], f["line"]) for f in cruft["findings"]),
                         [("duplicate", "src/board.py", 1), ("unused", "src/board.py", 5)])
        self.assertIn("src/util.py", next(f for f in cruft["findings"] if f["kind"] == "duplicate")["detail"])
        self.assertIn("src/board.py:1", cruft["fix"]["spec"])

    def test_keeping_a_finding_hides_it_and_reset_brings_it_back(self):
        first = self.cruft()["findings"][0]["id"]
        res, data = self.request("POST", f"/api/jobs/{self.JOB}/cruft", body={"op": "accept", "ids": [first]}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertNotIn(first, [f["id"] for f in data["cruft"]["findings"]])
        self.assertEqual(self.cruft()["accepted"], 1)
        job = json.loads((self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json").read_text())
        self.assertEqual(job["cruft_accepted"], [first])  # remembered on the job
        _, data = self.request("POST", f"/api/jobs/{self.JOB}/cruft", body={"op": "reset"}, headers=UI_HEADERS)
        self.assertEqual(len(data["cruft"]["findings"]), 2)
        self.assertNotIn("cruft_accepted", json.loads((self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json").read_text()))

    def test_keeping_needs_findings_and_a_known_op_and_the_ui_header(self):
        for body in ({"op": "accept", "ids": []}, {"op": "accept"}, {"op": "bogus"}):
            res, _ = self.request("POST", f"/api/jobs/{self.JOB}/cruft", body=body, headers=UI_HEADERS)
            self.assertEqual(res.status, 400, body)
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/cruft", body={"op": "reset"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))

    def test_no_branch_means_no_card(self):
        path = self.root / ".orchestrator" / "jobs" / "20260923-feature-2.json"
        path.write_text(json.dumps({"title": "Local only", "type": "feature", "status": "planned"}))
        _, data = self.request("GET", "/api/jobs/20260923-feature-2")
        self.assertIsNone(data["cruft"])

    def test_quality_gate_verdict_is_shown_and_its_findings_can_be_accepted(self):
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        from orchestrator import quality_gate
        job["job_id"] = self.JOB
        job["quality_gate"] = {"base": "baseline", "head": "checked-head", "result": "blocked",
                               "blocking": ["quality_config_changed:pyproject.toml:sections"], "findings": []}
        path.write_text(json.dumps(job))
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual(data["quality"]["result"], "blocked")
        approval = {"op": "accept", "ids": ["quality_config_changed:pyproject.toml:sections"], "reason": "Use the team's lint policy"}
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/quality", headers=UI_HEADERS, body=approval)
        self.assertEqual(res.status, 400)
        quality_gate._record_verdict(self.root, job, job["quality_gate"])
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/quality", headers=UI_HEADERS, body=approval)
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(path.read_text())["quality_accepted"], ["quality_config_changed:pyproject.toml:sections"])
        for body in ({"op": "accept", "ids": []}, {"op": "bogus"}):
            res, _ = self.request("POST", f"/api/jobs/{self.JOB}/quality", body=body, headers=UI_HEADERS)
            self.assertEqual(res.status, 400, body)
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/quality", body={"op": "reset"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))
        self.request("POST", f"/api/jobs/{self.JOB}/quality", body={"op": "reset"}, headers=UI_HEADERS)
        self.assertNotIn("quality_accepted", json.loads(path.read_text()))

    def test_the_job_page_renders_the_card_with_its_buttons(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertNotIn('id="cruft-section"', app)
        self.assertNotIn('id="chat-section"', app)


class UndoEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def test_deleting_a_feature_returns_what_is_needed_to_undo_it(self):
        self.post("/api/features", {"name": "Lobby", "paths": "src/"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        res, data = self.request("DELETE", "/api/features/lobby", headers=UI_HEADERS)
        self.assertEqual((res.status, data["features"]), (200, []))
        self.assertEqual((data["undo"]["feature"]["id"], data["undo"]["jobs"]), ("lobby", [self.JOB]))
        res, back = self.post("/api/features/restore", {"feature": data["undo"]["feature"], "jobs": data["undo"]["jobs"]})
        self.assertEqual(res.status, 200)
        self.assertEqual((back["features"][0]["id"], back["features"][0]["job_ids"]), ("lobby", [self.JOB]))
        _, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(jobs["jobs"][0]["feature"], "lobby")

    def test_restore_does_not_steal_jobs_that_were_reassigned_meanwhile(self):
        self.post("/api/features", {"name": "Lobby"})
        self.post("/api/features", {"name": "Chat"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        _, data = self.request("DELETE", "/api/features/lobby", headers=UI_HEADERS)
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "chat"})
        self.post("/api/features/restore", {"feature": data["undo"]["feature"], "jobs": data["undo"]["jobs"]})
        _, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(jobs["jobs"][0]["feature"], "chat")

    def test_restore_validates(self):
        res, _ = self.post("/api/features/restore", {"feature": {"id": "../x", "name": "x"}})
        self.assertEqual(res.status, 400)
        res, _ = self.request("POST", "/api/features/restore", body={"feature": {"id": "ok", "name": "x"}}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))

    def test_deleting_a_kpi_can_be_undone(self):
        self.post("/api/features", {"name": "Lobby"})
        self.post("/api/features/lobby/kpis", {"op": "add", "name": "Claims", "event": "seat_claimed", "target": 5})
        self.post("/api/features/lobby/kpis", {"op": "measure", "kpi": "claims", "value": 3})
        res, data = self.post("/api/features/lobby/kpis", {"op": "delete", "kpi": "claims"})
        self.assertEqual((res.status, data["features"][0]["kpis"]), (200, []))
        res, back = self.post("/api/features/lobby/kpis", {"op": "restore", "kpi": data["undo"]["kpi"]})
        self.assertEqual(res.status, 200)
        kpi = back["features"][0]["kpis"][0]
        self.assertEqual((kpi["id"], len(kpi["measurements"])), ("claims", 1))

    def test_undoing_mark_complete_puts_the_job_back_where_it_was(self):
        jobs = self.root / ".orchestrator" / "jobs"
        job = json.loads((jobs / f"{self.JOB}.json").read_text())
        job.update({"status": "completed", "restore_status": "review-needed", "completed_at": "2026-01-01"})
        (jobs / "archive").mkdir()
        (jobs / "archive" / f"{self.JOB}.json").write_text(json.dumps(job))
        (jobs / f"{self.JOB}.json").unlink()
        res, _ = self.post("/api/config/archived-restore", {"id": self.JOB})
        self.assertEqual(res.status, 200)
        restored = json.loads((jobs / f"{self.JOB}.json").read_text())
        self.assertEqual(restored["status"], "review-needed")
        self.assertNotIn("restore_status", restored)
        self.assertNotIn("completed_at", restored)

    def test_archiving_jobs_hides_them_and_restore_brings_them_back_unchanged(self):
        jobs = self.root / ".orchestrator" / "jobs"
        before = json.loads((jobs / f"{self.JOB}.json").read_text())
        res, data = self.post("/api/jobs/archive", {"ids": [self.JOB]})
        self.assertEqual((res.status, data["archived"]), (200, [self.JOB]))
        self.assertFalse((jobs / f"{self.JOB}.json").exists())
        _, listed = self.request("GET", "/api/jobs")
        self.assertNotIn(self.JOB, [j["id"] for j in listed["jobs"]])
        self.post("/api/config/archived-restore", {"id": self.JOB})
        self.assertEqual(json.loads((jobs / f"{self.JOB}.json").read_text())["status"], before.get("status"))

    def test_archive_validates_and_skips_running_jobs(self):
        for body in ({}, {"ids": []}, {"ids": "x"}, {"ids": ["../x"]}):
            res, _ = self.post("/api/jobs/archive", body)
            self.assertEqual(res.status, 400, body)
        with patch.object(self.server.sessions, "running_job_ids", return_value=[self.JOB]):
            res, data = self.post("/api/jobs/archive", {"ids": [self.JOB]})
        self.assertEqual((res.status, data["archived"]), (200, []))


class PackagesApiTests(ServerTestCase):
    """The Packages page: what the project uses, a model's suggestions, and the person's own list."""

    def post(self, path, body=None):
        return self.request("POST", path, body=body if body is not None else {}, headers=UI_HEADERS)

    def wait_task(self, task):
        for _ in range(100):
            _, data = self.request("GET", f"/api/product/task/{task}")
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("the task never finished")

    def write_prd(self):
        from orchestrator import prd as prd_doc
        path = self.root / prd_doc.PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(prd_doc.replace_section(prd_doc.template("Word Duel"), "pitch", "A turn-based word game to play with friends."))

    def research(self, answers, searched=True):
        replies, prompts = iter(answers), []

        def fake(handler, root, prompt, timeout=240, progress=None):
            prompts.append(prompt)
            return next(replies), searched

        with patch.object(ui.UIHandler, "_research_call", fake):
            res, started = self.post("/api/packages/review")
            if res.status != 202:
                return res, started, prompts
            return res, self.wait_task(started["task"]), prompts

    def test_it_lists_what_the_project_uses_and_marks_the_list_entries_a_manifest_has(self):
        (self.root / "requirements.txt").write_text("PyYAML==6.0\nrequests\n")
        self.post("/api/packages", {"op": "add", "name": "pyyaml", "ecosystem": "pip", "purpose": "Config files"})
        self.post("/api/packages", {"op": "add", "name": "rich", "ecosystem": "pip"})
        self.post("/api/features", {"name": "Lobby"})
        _, data = self.request("GET", "/api/packages")
        self.assertEqual([i["name"] for i in data["installed"]], ["PyYAML", "requests"])
        self.assertEqual({p["name"]: p["installed"] for p in data["packages"]}, {"pyyaml": True, "rich": False})
        self.assertEqual([f["name"] for f in data["features"]], ["Lobby"])
        self.assertIn("swiftpm", data["ecosystems"])

    def test_add_edit_dismiss_restore_and_remove(self):
        res, data = self.post("/api/packages", {"op": "add", "name": "lodash", "ecosystem": "npm", "version": "4"})
        self.assertEqual(res.status, 200)
        pid = data["packages"][0]["id"]
        _, data = self.post("/api/packages", {"op": "update", "id": pid, "notes": "Pin it"})
        self.assertEqual((data["packages"][0]["notes"], data["packages"][0]["version"]), ("Pin it", "4"))
        _, data = self.post("/api/packages", {"op": "status", "id": pid, "status": "dismissed"})
        self.assertEqual(data["packages"][0]["status"], "dismissed")
        _, data = self.post("/api/packages", {"op": "remove", "id": pid})
        self.assertEqual(data["packages"], [])

    def test_a_package_can_be_added_from_its_link_alone(self):
        res, data = self.post("/api/packages", {"op": "add", "url": "https://www.npmjs.com/package/zod"})
        self.assertEqual((res.status, data["packages"][0]["name"], data["packages"][0]["ecosystem"]), (200, "zod", "npm"))
        # a GitHub link takes the project's ecosystem when it has just one
        (self.root / "Package.swift").write_text('let package = Package(name: "A", dependencies: [.package(url: "https://github.com/Quick/Nimble.git", from: "13.0.0")])')
        res, data = self.post("/api/packages", {"op": "add", "url": "https://github.com/pointfreeco/swift-snapshot-testing",
                                                "purpose": "Visual tests", "products": "SnapshotTesting"})
        self.assertEqual(res.status, 200)
        self.assertEqual([(p["name"], p["ecosystem"]) for p in data["packages"]], [("zod", "npm"), ("pointfreeco/swift-snapshot-testing", "swiftpm")])
        self.assertEqual(data["packages"][1]["products"], "SnapshotTesting")
        self.assertEqual(data["default_ecosystem"], "swiftpm")
        res, data = self.post("/api/packages", {"op": "add", "url": "https://example.com/lib"})
        self.assertEqual(res.status, 400)
        self.assertIn("I don't know that link", data["error"])

    def test_new_project_without_manifests_infers_default_ecosystem_from_prd(self):
        (self.root / "docs" / "product").mkdir(parents=True, exist_ok=True)
        (self.root / "docs" / "product" / "prd.md").write_text("# Pitch\nA Snake game.\nBuilt for: Web app\n", encoding="utf-8")
        _, view = self.request("GET", "/api/packages")
        self.assertEqual(view["default_ecosystem"], "npm")
        res, data = self.post("/api/packages", {"op": "add", "query": "canvas-confetti"})
        self.assertEqual((res.status, data["packages"][0]["name"], data["packages"][0]["ecosystem"]), (200, "canvas-confetti", "npm"))

    def test_bad_requests_are_refused_with_a_reason(self):
        self.assertEqual(self.post("/api/packages", {"op": "add", "name": "x", "ecosystem": "cobol"})[0].status, 400)
        self.assertEqual(self.post("/api/packages", {"op": "add", "name": "has space", "ecosystem": "npm"})[0].status, 400)
        self.assertEqual(self.post("/api/packages", {"op": "update", "id": "ghost", "notes": "x"})[0].status, 404)
        self.assertEqual(self.post("/api/packages", {"op": "dance"})[0].status, 400)
        self.assertEqual(self.request("POST", "/api/packages", {"op": "add", "name": "x", "ecosystem": "npm"})[0].status, 403)  # another site can't change it

    def test_the_review_needs_something_to_read(self):
        res, data = self.post("/api/packages/review")
        self.assertEqual(res.status, 400)
        self.assertIn("product requirements", data["error"])

    def test_the_review_suggests_packages_for_review_and_remembers_how_it_went(self):
        self.write_prd()
        self.post("/api/features", {"name": "Lobby", "summary": "Friends meet and pick seats"})
        (self.root / "package.json").write_text('{"dependencies": {"react": "^18"}}')
        answer = json.dumps({"packages": [
            {"name": "socket.io", "ecosystem": "npm", "purpose": "Realtime", "why": "Lobby needs live seats", "feature": "Lobby", "url": "https://socket.io", "version": "4.7"},
            {"name": "react", "ecosystem": "npm", "purpose": "UI", "why": "x"}], "notes": "Checked npm.", "sources": ["https://socket.io/docs"]})
        res, task, prompts = self.research([answer])
        self.assertEqual((res.status, task["status"]), (202, "done"), task)
        view = task["result"]
        self.assertEqual([(p["name"], p["status"], p["origin"], p["feature"]) for p in view["packages"]], [("socket.io", "suggested", "ai", "lobby")])  # react is already there
        self.assertEqual((view["review"]["searched"], view["review"]["suggested"], view["review"]["sources"]), (True, 1, ["https://socket.io/docs"]))
        self.assertIn("A turn-based word game", prompts[0])
        self.assertIn("- Lobby: Friends meet and pick seats", prompts[0])
        self.assertIn("npm: react", prompts[0])
        # a second review doesn't suggest it again, and a dismissed one stays dismissed
        self.post("/api/packages", {"op": "status", "id": "npm-socket-io", "status": "dismissed"})
        _, task, prompts = self.research([answer])
        self.assertEqual(len(task["result"]["packages"]), 1)
        self.assertEqual(task["result"]["packages"][0]["status"], "dismissed")
        self.assertIn("npm: socket.io (dismissed)", prompts[0])

    def test_recommending_is_the_blue_button_only_when_there_are_requirements_to_review(self):
        self.assertFalse(self.request("GET", "/api/packages")[1]["review_due"])  # nothing written yet
        self.write_prd()
        self.assertTrue(self.request("GET", "/api/packages")[1]["review_due"])
        answer = json.dumps({"packages": [], "notes": "", "sources": []})
        self.research([answer])
        self.assertFalse(self.request("GET", "/api/packages")[1]["review_due"])  # reviewed, and nothing changed since
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('<summary class="btn primary icon-only" aria-label="Package actions"', app)
        self.assertIn('id="pkg-review">Recommend packages</button>', app)

    def test_it_says_when_the_model_could_not_search_and_retries_once_on_a_bad_answer(self):
        self.write_prd()
        good = '{"packages": [], "notes": "Nothing needed."}'
        _, task, prompts = self.research(["I would suggest a few.", good], searched=False)
        self.assertEqual(task["status"], "done", task)
        self.assertFalse(task["result"]["review"]["searched"])  # the page says versions may be out of date
        self.assertIn("could not be used", prompts[1])
        _, task, _ = self.research(["no", "still no"])
        self.assertEqual(task["status"], "error")
        self.assertIn("add packages yourself", task["error"])

    def start_server_review(self, answer, settle=0):
        self.server.PACKAGE_REVIEW_SETTLE_SECONDS = settle
        calls = []

        def fake(server, root, prompt, timeout=240, progress=None):
            calls.append(prompt)
            return answer, True

        patcher = patch.object(ui, "research_call", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def wait_review_done(self):
        for _ in range(100):
            if not package_store.load(ui.runtime_dir(self.root))["running"]:
                return
            time.sleep(0.05)
        self.fail("the review never finished")

    def edit_prd(self, text):
        from orchestrator import prd as prd_doc
        prd_doc.Prd(self.root, ui.runtime_dir(self.root)).write(prd_doc.replace_section(prd_doc.template("Word Duel"), "pitch", text))

    ANSWER = json.dumps({"packages": [{"name": "socket.io", "ecosystem": "npm", "purpose": "Realtime", "why": "Live seats", "url": ""}], "notes": "ok", "sources": []})

    BIG = ("Players can start a daily puzzle that everyone solves once, share their result as a grid of coloured squares, and see a streak counter. "
           "Friends can challenge each other to rematches, chat during a match, and keep a leaderboard that resets every week. Purchases are handled "
           "with the platform's store, and sign in uses Apple or Google.")

    def test_changed_requirements_start_a_review_on_their_own_and_the_first_look_does_not(self):
        calls = self.start_server_review(self.ANSWER)
        rt = ui.runtime_dir(self.root)
        self.edit_prd("A turn-based word game to play with friends.")
        self.assertFalse(self.server.packages_tick())  # the first look only records what's there: existing projects aren't reviewed out of the blue
        self.assertIsNotNone(package_store.load(rt)["prd_hash"])
        self.assertFalse(self.server.packages_tick())  # unchanged: nothing to do
        self.edit_prd("A turn-based word game to play with friends. " + self.BIG)
        self.assertTrue(self.server.packages_tick())  # changed in a meaningful way: a review starts
        self.wait_review_done()
        self.assertEqual(len(calls), 1)
        self.assertIn("daily puzzle", calls[0])
        data = package_store.load(rt)
        self.assertEqual([(p["name"], p["status"], p["origin"]) for p in data["packages"]], [("socket.io", "suggested", "ai")])
        self.assertEqual(data["prd_hash"], package_store.prd_fingerprint(self.read_prd()))
        self.assertFalse(self.server.packages_tick())  # and it isn't repeated for the same requirements
        _, state = self.request("GET", "/api/state")
        self.assertEqual(state["packages_suggested"], 1)  # the sidebar badge

    def read_prd(self):
        from orchestrator import prd as prd_doc
        return prd_doc.Prd(self.root, ui.runtime_dir(self.root)).read()

    def test_small_changes_do_not_start_a_review_until_they_add_up(self):
        calls = self.start_server_review(self.ANSWER)
        self.edit_prd("A turn-based word game to play with friends.")
        self.server.packages_tick()  # baseline
        self.edit_prd("A turn-based word game to play with friends. Add a dark mode toggle.")
        self.assertFalse(self.server.packages_tick())  # a one-line feature: not worth a review
        self.edit_prd("A turn-based word game to play with friends. Add a dark mode toggle. Show a streak counter on the home screen.")
        self.assertFalse(self.server.packages_tick())
        self.assertEqual(calls, [])
        self.edit_prd("A turn-based word game to play with friends. " + self.BIG)  # a larger change qualifies, measured from what was last reviewed
        self.assertTrue(self.server.packages_tick())
        self.wait_review_done()
        self.assertEqual(len(calls), 1)

    def test_it_waits_for_edits_to_settle_and_always_recommends(self):
        self.start_server_review(self.ANSWER, settle=3600)
        rt = ui.runtime_dir(self.root)
        self.server.packages_tick()  # baseline
        self.edit_prd(self.BIG)
        self.assertFalse(self.server.packages_tick())  # just edited: still being written
        self.server.PACKAGE_REVIEW_SETTLE_SECONDS = 0
        self.post("/api/packages", {"op": "auto", "enabled": False})
        self.assertTrue(package_store.load(rt)["auto"])  # older clients cannot disable reviews
        self.assertTrue(self.server.packages_tick())
        self.wait_review_done()

    def test_a_review_in_progress_is_not_started_twice_and_a_stale_one_is_retried(self):
        self.start_server_review(self.ANSWER)
        rt = ui.runtime_dir(self.root)
        self.server.packages_tick()
        self.edit_prd(self.BIG)
        package_store.note_prd(rt, package_store.load(rt)["prd_hash"], running=datetime.now().astimezone().isoformat(timespec="seconds"))
        self.assertFalse(self.server.packages_tick())  # one is going
        package_store.note_prd(rt, package_store.load(rt)["prd_hash"], running="2020-01-01T00:00:00+00:00")
        self.assertTrue(self.server.packages_tick())  # that one never finished (the server restarted): go again
        self.wait_review_done()

    def test_a_failed_automatic_review_says_why_and_is_not_retried_in_a_loop(self):
        rt = ui.runtime_dir(self.root)
        self.server.PACKAGE_REVIEW_SETTLE_SECONDS = 0

        def boom(server, root, prompt, timeout=240, progress=None):
            raise ui.UIError("The research took too long. Try again.")

        with patch.object(ui, "research_call", boom):
            self.server.packages_tick()
            self.edit_prd(self.BIG)
            self.assertTrue(self.server.packages_tick())
            self.wait_review_done()
            self.assertFalse(self.server.packages_tick())  # the same requirements aren't tried again
        data = package_store.load(rt)
        self.assertEqual(data["review"]["error"], "The research took too long. Try again.")
        _, view = self.request("GET", "/api/packages")
        self.assertEqual(view["review"]["error"], "The research took too long. Try again.")  # the page shows it
        self.assertFalse(view["running"])

    def test_emptied_requirements_are_remembered_without_a_review(self):
        self.start_server_review(self.ANSWER)
        self.edit_prd("Something.")
        self.server.packages_tick()
        (self.root / ".orchestrator" / "docs").mkdir(parents=True, exist_ok=True)
        from orchestrator import prd as prd_doc
        prd_doc.Prd(self.root, ui.runtime_dir(self.root)).write(prd_doc.template("Word Duel"))
        self.assertFalse(self.server.packages_tick())  # nothing written any more: nothing to review

    def test_accept_package_starts_add_job_without_another_form(self):
        script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const app = fs.readFileSync(process.argv[1], 'utf8');
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
const packages = ['suggested', 'planned'].map((status, i) => ({
  id: String(i), name: `com.unity.package${i}`, ecosystem: 'unity', version: '2.4.3', status
}));
const data = {packages, installed: [], features: [], ecosystems: {unity: 'Unity packages'}};
const requests = [], buttons = packages.map(p => ({
  dataset: {id: p.id, pkg: 'accept'}, innerHTML: 'Add to project', isConnected: true,
  closest: () => null, setAttribute() {}, removeAttribute() {},
  addEventListener(event, handler) { this.click = handler; }
}));
const context = {
  activityView: RunProgressView,
  pages: {}, state: {you: {role: 'owner'}, actions: {}, runs: []}, location: {},
  api: async (path, options) => {
    if (path === 'packages' && !options) return data;
    if (path === 'jobs' && !options) return {jobs: []};
    requests.push({path, ...options});
    return {run: {id: 'add-package'}};
  },
  $: () => null, view: {querySelectorAll: selector => selector === '[data-pkg]' ? buttons : []},
  esc: String, moreMenu: () => '', PACKAGE_REVIEW_BUDGET_SECONDS: 240,
  terminalSize: () => ({}), trackWebEvent() {}, refreshState() {},
  tryAutoFailoverAction: async () => false,
  toast(message) { throw Error(message); },
  formDialog() { throw Error('Accept must not open another form'); }
};
vm.createContext(context);
vm.runInContext(app.slice(app.indexOf('async function runAction('), app.indexOf('\nfunction formDialog(')), context);
vm.runInContext(app.slice(app.indexOf('function packageJobHref('), app.indexOf('// The runner checks')), context);
vm.runInContext(app.slice(app.indexOf('function RecommendationCard('), app.indexOf('pages.measure = async')), context);
(async () => {
  const page = await context.pages.packages();
  assert(!page.html.includes('id="pkg-planned"'));
  assert(!page.html.includes('id="pkg-review-card"'));
  assert(!page.html.includes('id="pkg-auto"'));
  for (const p of packages) assert(page.html.includes(`data-id="${p.id}">Add to project</button>`));
  page.after();
  for (const button of buttons) await button.click();
  assert.equal(requests.length, 2);
  requests.forEach((request, i) => {
    assert.equal(request.path, 'runs');
    assert.equal(request.body.action, 'new_job');
    assert.equal(request.body.params.type, 'quick');
    assert.equal(request.body.params.no_dispatch, false);
    assert(request.body.params.summary.includes(`Add the package com.unity.package${i} (Unity packages), version 2.4.3`));
  });
  assert.equal(context.location.hash, '#/runs/add-package');
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        result = subprocess.run(["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_page_lists_suggests_and_starts_jobs_instead_of_editing_manifests(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        page = app[app.index("pages.packages = async"):app.index("pages.measure = async")]
        for needle in ('api("packages")', 'api("packages/review"', "Recommend packages", "Researching…", ">Suggested<",
                       ">Installed<", ">Dismissed<", 'data-pkg="dismiss"', ">Add to project</button>", ">Dismiss</button>", "Show ${installed.length - SHOWN} more"):
            self.assertTrue(needle in page, needle)
        self.assertNotIn('id="pkg-planned"', page)
        form = app[app.index("function packageFormBody("):app.index("pages.packages = async")]
        for needle in ('name="query" id="pkg-link" required', "Paste a registry page or any Git repository", "Work it out from the link",
                       'id="pkg-preview"', 'id="pkg-products-field"', "<summary>More options</summary>"):
            self.assertTrue(needle in form, needle)  # a single primary input + progressive Xcode-style preview card + folded options
        self.assertIn('<input type="text" name="name" required', form)  # the name is required when editing an existing entry
        jobs = app[app.index("function packageJobHref("):app.index("function packageFormBody(")]
        self.assertTrue("#/new?type=quick&summary=" in jobs)  # a manifest change is a job: planned, reviewed and tested
        for kind in ("add:", "update:", "remove:"):
            self.assertTrue(kind in jobs, kind)
        self.assertTrue('href="#/packages" data-route="packages"' in (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html").read_text())
        self.assertTrue('["Packages", "#/packages"' in app)  # the command palette
        for needle in ("Reviewing your requirements for packages…", "p.link ?"):
            self.assertTrue(needle in page, needle)  # it runs on its own, says so while it works, and every line has a link
        self.assertTrue('id="packages-badge"' in (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html").read_text())  # the sidebar count
        self.assertTrue("renderPackagesBadge();" in app and "state.packages_suggested" in app)


class SplitBugsTests(ServerTestCase):
    """Pasted notes about several bugs are separated into one each, for the New job form to confirm."""

    NOTES = "1. Empty seat after rejoining a lobby\n2. Score banner overlaps the timer on small phones\n- Crash when tapping Rematch twice"

    def wait_task(self, task):
        for _ in range(100):
            _, data = self.request("GET", f"/api/product/task/{task}")
            if data["status"] != "running":
                return data
            time.sleep(0.05)
        self.fail("the task never finished")

    def split(self, answers, text=None):
        replies, prompts = iter(answers), []

        def fake(handler, root, prompt, model="", timeout=150):
            prompts.append(prompt)
            return next(replies)

        with patch.object(ui.UIHandler, "_model_call", fake):
            res, started = self.request("POST", "/api/jobs/split-bugs", {"text": text or self.NOTES}, headers=UI_HEADERS)
            if res.status != 202:
                return res, started, prompts
            return res, self.wait_task(started["task"]), prompts

    def test_it_separates_the_bugs_and_includes_the_open_ones_in_the_prompt(self):
        directory = ui.jobs_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "open.json").write_text(json.dumps({"job_id": "open", "title": "Fix login crash", "type": "bug-fix", "status": "planned"}))
        answer = json.dumps({"bugs": [{"summary": "Empty seat after rejoining a lobby", "repro": "Join\nBackground", "expected": "Seat kept"},
                                      {"summary": "Score banner overlaps the timer"}, {"summary": "Crash when tapping Rematch twice"}]})
        res, task, prompts = self.split([answer])
        self.assertEqual((res.status, task["status"]), (202, "done"), task)
        self.assertEqual([b["summary"] for b in task["result"]["bugs"]], ["Empty seat after rejoining a lobby", "Score banner overlaps the timer", "Crash when tapping Rematch twice"])
        self.assertIn("Rematch twice", prompts[0])
        self.assertIn("- Fix login crash", prompts[0])  # so an open bug isn't made again

    def test_it_retries_once_then_says_what_went_wrong(self):
        good = '{"bugs": [{"summary": "One bug"}]}'
        _, task, prompts = self.split(["I think there are three.", good])
        self.assertEqual(task["status"], "done")
        self.assertIn("could not be used", prompts[1])
        _, task, _ = self.split(["nope", "still nope"])
        self.assertEqual(task["status"], "error")
        self.assertIn("didn't separate the bugs", task["error"])

    def test_it_needs_text_the_page_header_and_stays_in_bounds(self):
        self.assertEqual(self.request("POST", "/api/jobs/split-bugs", {"text": "x"})[0].status, 403)  # another site can't start a model run
        self.assertEqual(self.request("POST", "/api/jobs/split-bugs", {"text": "  "}, headers=UI_HEADERS)[0].status, 400)
        self.assertEqual(self.request("POST", "/api/jobs/split-bugs", {"text": "x" * 20_001}, headers=UI_HEADERS)[0].status, 400)

    def test_a_long_pasted_bug_is_accepted_and_the_cli_still_gets_a_short_title(self):
        long_text = "The lobby shows an empty seat after rejoining.\n" + "More detail. " * 200
        argv = ui.build_new_job({"type": "bug", "summary": long_text, "repro": "", "expected": ""}, self.root)
        title = argv[argv.index("--summary") + 1]
        self.assertEqual(title, "The lobby shows an empty seat after rejoining.")  # first line only
        spec_file = Path(argv[argv.index("--spec-file") + 1])
        self.assertIn(long_text.strip(), spec_file.read_text())  # the whole text is in the spec the planner reads
        argv = ui.build_new_job({"type": "feature", "summary": long_text}, self.root)   # every kind takes the whole request
        self.assertEqual(argv[argv.index("--summary") + 1], "The lobby shows an empty seat after rejoining.")
        with self.assertRaises(ui.UIError):
            ui.build_new_job({"type": "feature", "summary": "x" * 20_001}, self.root)


class SplitBugsFormTests(unittest.TestCase):
    APP = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"

    def looks(self, *texts):
        source = self.APP.read_text()
        start = source.index("function looksLikeSeveralBugs(")
        body = source[start:source.index("\n}\n", start) + 3]
        script = body + "\nprocess.stdout.write(JSON.stringify(JSON.parse(process.argv[1]).map(looksLikeSeveralBugs)));"
        result = subprocess.run(["node", "-e", script, json.dumps(list(texts))], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_one_short_line_is_one_bug_and_lists_or_long_messages_may_be_several(self):
        numbered = "1. Empty seat after rejoining a lobby\n2. Score banner overlaps the timer on phones"
        self.assertEqual(self.looks("Rejoining a lobby shows an empty seat", "", "x" * 79), [False, False, False])
        bullets = "- the first problem is described here in enough words to be a real report\n- the second problem is described here too"
        lines = "line one of the notes, with enough words\nline two of the notes, with enough words\nline three of the notes, with enough words"
        self.assertEqual(self.looks(numbered, bullets, lines, "y" * 401), [True, True, True, True])
        self.assertEqual(self.looks("One long single bug described in a single line of text that goes on and on, but stays under the limit."), [False])

    def test_the_bug_form_tells_people_they_can_paste_several(self):
        app = self.APP.read_text()
        self.assertIn('<textarea name="summary" id="nj-request-box" required rows="2" maxlength="20000"', app)  # auto-grows on paste
        form = app[app.index('["bugs", "", () =>'):][:800]
        self.assertIn("Add bug list…", form)  # or add a file of them
        self.assertIn("Or paste several above. Each becomes its own job.", form)

    def test_several_bugs_are_confirmed_then_each_becomes_its_own_job(self):
        app = self.APP.read_text()
        flow = app[app.index("async function splitBugsAndCreate("):app.index("pages.new = async")]
        for needle in ('api("jobs/split-bugs"', "Separating the bugs…", "formDialog(`Found ${bugs.length} bugs`", "Keep one job",
                       '"Create the jobs"', 'action: "new_job"', 'location.hash = "#/activity"', "Couldn't separate the bugs"):
            self.assertTrue(needle in flow, needle)
        submit = app[app.index('form().addEventListener("submit"'):][:6000]
        self.assertTrue('st.type === "bug" && looksLikeSeveralBugs(v.summary)' in submit)
        self.assertTrue('outcome !== "single"' in submit)  # one bug (or "keep as one") carries on as before


class YoloAllTests(ServerTestCase):
    """YOLO all continues every in-progress job without stopping for review."""

    def post(self, path, body=None):
        return self.request("POST", path, body=body or {}, headers=UI_HEADERS)

    def write(self, job_id, status, **extra):
        directory = ui.jobs_dir(self.root)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{job_id}.json").write_text(json.dumps({"job_id": job_id, "title": f"Job {job_id}", "type": "feature", "status": status, **extra}))

    def read(self, job_id):
        return json.loads((ui.jobs_dir(self.root) / f"{job_id}.json").read_text())

    def launcher(self):
        started = []

        def fake(handler, key, params, root, cols=110, rows=32):
            started.append((key, params["job"]))
            return SimpleNamespace(id=f"run-{len(started)}")

        return started, patch.object(ui.UIHandler, "_launch_run", fake)

    def test_it_continues_paused_and_queued_jobs_and_leaves_the_rest_alone(self):
        self.write("queued", "scheduled")
        self.write("paused", "executing", worker_pid=0, tasks=[{"x": 1}, {"x": 2}], completed_tasks=[0])
        self.write("waiting", "planned")  # waits on your decision
        self.write("review", "review-needed")
        self.write("done", "completed")
        started, patcher = self.launcher()
        with patcher:
            res, data = self.post("/api/jobs/yolo-all")
        self.assertEqual(res.status, 200, data)
        self.assertEqual(sorted(started), [("approve", "waiting"), ("execute", "queued"), ("resume", "paused")])  # each picks up where it was
        self.assertEqual(sorted(e["id"] for e in data["started"]), ["paused", "queued", "waiting"])
        for job in ("queued", "paused", "waiting"):
            self.assertTrue(self.read(job)["yolo"] and self.read(job)["is_yolo"], job)  # the worker reads both spellings
        for job in ("review", "done"):
            self.assertNotIn("yolo", self.read(job), job)

    def test_a_job_that_is_building_is_switched_over_not_started_twice(self):
        self.write("building", "executing", worker_pid=os.getpid())
        self.write("busy", "scheduled")
        started, patcher = self.launcher()
        with patcher, patch.object(self.server.sessions, "running_job_ids", return_value={"busy"}):
            _, data = self.post("/api/jobs/yolo-all")
        self.assertEqual(started, [])
        self.assertEqual(sorted(e["id"] for e in data["switched"]), ["building", "busy"])
        self.assertTrue(self.read("building")["is_yolo"])

    def test_a_job_with_a_run_going_counts_as_in_progress_even_if_it_waits_on_you(self):
        self.write("fixing", "debugging")  # needs you, but a fix run is on it
        started, patcher = self.launcher()
        with patcher, patch.object(self.server.sessions, "running_job_ids", return_value={"fixing"}):
            _, data = self.post("/api/jobs/yolo-all")
        self.assertEqual((started, [e["id"] for e in data["switched"]]), ([], ["fixing"]))

    def test_a_job_that_cannot_start_is_reported_and_the_others_still_go(self):
        self.write("a", "scheduled")
        self.write("b", "scheduled")

        def fake(handler, key, params, root, cols=110, rows=32):
            if params["job"] == "a":
                raise ui.UIError("This job is busy.", 409)
            return SimpleNamespace(id="run-b")

        with patch.object(ui.UIHandler, "_launch_run", fake):
            _, data = self.post("/api/jobs/yolo-all")
        self.assertEqual([e["id"] for e in data["started"]], ["b"])
        self.assertEqual([(e["id"], e["error"]) for e in data["failed"]], [("a", "This job is busy.")])

    def test_it_needs_the_page_header_and_nothing_in_progress_is_fine(self):
        self.assertEqual(self.request("POST", "/api/jobs/yolo-all", {})[0].status, 403)
        started, patcher = self.launcher()
        with patcher:
            _, data = self.post("/api/jobs/yolo-all")
        self.assertEqual((started, data), ([], {"started": [], "approved": [], "switched": [], "skipped": [], "failed": [], "project_yolo": True}))

    def test_yolo_rechecks_idle_plans_and_only_schedules_eligible_work_once(self):
        from orchestrator import living_spec, risk_engine
        spec = living_spec.normalize({"pass": "spec", "title": "Add badge", "intent": "Show bonus badge"}, raw_input="Show bonus badge")
        task = {"title": "Render bonus badge", "description": "Show bonus badge on score screen",
                "acceptance_criteria": ["Badge is visible"], "likely_files": ["score.py"]}
        for name in ("ready", "paused", "unsafe"):
            self.write(name, "planned", spec=spec, risk_assessment=risk_engine.evaluate(spec), plan={"tasks": [task]})
            path = ui.jobs_dir(self.root) / f"{name}.json"
            changes = {"type": "feature-plan"}
            if name == "paused":
                changes["paused_by_user"] = {"run_id": "one"}
            if name == "unsafe":
                changes["plan"] = {"tasks": [{**task, "likely_files": ["package.json"]}]}
            ui.update_job_file(path, lambda job: {**job, **changes})
        started, patcher = self.launcher()
        with patcher:
            for name in ("ready", "ready", "paused", "unsafe"):
                response, data = self.post(f"/api/jobs/{name}/yolo", {"on": True})
                self.assertEqual(response.status, 200, data)
        self.assertEqual(started, [("schedule", "ready")])
        self.assertEqual(self.read("ready")["plan_approval"]["by"], "gate")
        for name in ("paused", "unsafe"):
            self.assertFalse(self.read(name).get("approved"))

    def test_one_job_has_its_own_switch_that_starts_and_stops_nothing(self):
        self.write("waiting", "human-needed", yolo=True, is_yolo=True)
        self.write("other", "scheduled")
        started, patcher = self.launcher()
        with patcher:
            res, data = self.post("/api/jobs/waiting/yolo", {"on": False})
            self.assertEqual((res.status, data), (200, {"id": "waiting", "yolo": False}))
            self.assertFalse(self.read("waiting")["yolo"] or self.read("waiting")["is_yolo"])  # both spellings, as the worker reads
            _, data = self.post("/api/jobs/waiting/yolo", {"on": True})
        self.assertTrue(data["yolo"] and self.read("waiting")["is_yolo"])
        self.assertEqual(started, [])
        self.assertNotIn("yolo", self.read("other"))  # only that job
        detail = self.request("GET", "/api/jobs/waiting", headers=UI_HEADERS)[1]
        self.assertTrue(detail["summary"]["yolo"])  # what the job page shows

    def test_the_job_summary_says_whether_the_job_uses_free_ai_only(self):
        self.write("free", "scheduled", allowed_models=["opencode/deepseek-v4-flash-free"])
        self.write("paid", "scheduled")
        for job, expected in (("free", True), ("paid", False)):
            detail = self.request("GET", f"/api/jobs/{job}", headers=UI_HEADERS)[1]
            self.assertIs(detail["summary"]["free_only"], expected, job)  # what the run card's Free switch shows

    def test_the_one_job_switch_refuses_bad_input_a_missing_job_an_archived_one_and_a_request_without_the_header(self):
        self.write("job", "scheduled")
        self.assertEqual(self.request("POST", "/api/jobs/job/yolo", {"on": True})[0].status, 403)
        self.assertEqual(self.post("/api/jobs/job/yolo", {"on": "yes"})[0].status, 400)
        self.assertEqual(self.post("/api/jobs/job/yolo", {})[0].status, 400)
        self.assertEqual(self.post("/api/jobs/nope/yolo", {"on": True})[0].status, 404)
        archive = ui.jobs_dir(self.root) / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        (archive / "old.json").write_text(json.dumps({"job_id": "old", "title": "Old", "type": "feature", "status": "completed"}))
        self.assertEqual(self.post("/api/jobs/old/yolo", {"on": True})[0].status, 404)  # archived: not found, it does not run
        self.assertNotIn("yolo", self.read("job"))

    def test_turning_it_off_turns_yolo_off_for_in_progress_jobs_and_starts_nothing(self):
        self.write("queued", "scheduled", yolo=True, is_yolo=True)
        self.write("building", "executing", worker_pid=os.getpid(), is_yolo=True)
        self.write("plain", "scheduled")
        self.write("done", "completed", yolo=True, is_yolo=True)  # not in progress: left alone
        started, patcher = self.launcher()
        with patcher:
            res, data = self.post("/api/jobs/yolo-all", {"on": False})
        self.assertEqual(res.status, 200, data)
        self.assertEqual(started, [])
        self.assertEqual(sorted(e["id"] for e in data["turned_off"]), ["building", "queued"])
        for job in ("queued", "building"):
            self.assertFalse(self.read(job)["yolo"] or self.read(job)["is_yolo"], job)
        self.assertTrue(self.read("done")["is_yolo"])
        self.assertNotIn("yolo", self.read("plain"))
        self.assertEqual(self.post("/api/jobs/yolo-all", {"on": "no"})[0].status, 400)

    def test_job_summaries_say_whether_a_job_is_in_yolo_mode(self):
        self.write("a", "scheduled", is_yolo=True)
        self.write("b", "scheduled")
        jobs = {j["id"]: j["yolo"] for j in ui.list_jobs(self.root)}
        self.assertEqual((jobs["a"], jobs["b"]), (True, False))

    def test_archived_jobs_have_their_own_light_endpoint(self):
        directory = ui.jobs_dir(self.root) / "archive"
        directory.mkdir(parents=True)
        (directory / "old.json").write_text(json.dumps({"job_id": "old", "title": "Old work", "status": "completed"}))
        res, data = self.request("GET", "/api/jobs/archived")
        self.assertEqual(res.status, 200)
        self.assertEqual([(j["id"], j["title"]) for j in data["archived"]], [("old", "Old work")])

    def test_the_home_page_has_no_project_wide_switch(self):
        """The defaults are still saved by POST /api/config/yolo-default and free-only; Home no longer draws a switch for them."""
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        home = app[app.index("pages.home = async"):app.index("function jobHeaderActions")]
        for gone in ('id="yolo-all"', 'id="free-all"', 'role="switch"', "Execution settings"):
            self.assertNotIn(gone, home)
        self.assertNotIn("async function yoloAll(", app)

    def test_project_settings_require_owner_and_boolean_and_preserve_other_choices(self):
        ui.write_settings(self.root, {"cli_yolo": {"opencode": False}, "free_only": True})
        for part in ("yolo-default", "free-only"):
            endpoint = "/api/config/" + part
            with self.subTest(part=part):
                before = ui.read_settings(self.root)
                with patch.object(ui.UIHandler, "_is_owner", return_value=False):
                    self.assertEqual(self.post(endpoint, {"enabled": part == "yolo-default"})[0].status, 403)
                for value in (None, "false", 1):
                    self.assertEqual(self.post(endpoint, {"enabled": value})[0].status, 400)
                self.assertEqual(ui.read_settings(self.root), before)
        self.assertEqual(self.post("/api/config/yolo-default", {"enabled": True})[0].status, 200)
        self.assertTrue(ui.project_free_only(self.root))
        self.assertEqual(self.post("/api/config/free-only", {"enabled": False})[0].status, 200)
        self.assertTrue(ui.project_yolo(self.root))
        self.assertEqual(ui.read_settings(self.root)["cli_yolo"], {"opencode": False})

    def test_new_job_arguments_resolve_each_mode_independently(self):
        for default in (False, True):
            for locked in (False, True):
                ui.write_settings(self.root, {"yolo": default, "free_only": locked})
                for override in (None, False, True):
                    for free in (False, True):
                        with self.subTest(default=default, locked=locked, override=override, free=free):
                            params = {"type": "feature", "summary": "Add a badge", "free": free}
                            if override is not None:
                                params["yolo"] = override
                            argv = ui.build_new_job(params, self.root)
                            self.assertEqual("--yolo" in argv, default if override is None else override)
                            self.assertEqual("--free" in argv, locked or free)

    def test_bulk_confirmation_rechecks_pauses_and_new_blockers(self):
        self.post("/api/config/yolo-default", {"enabled": True})
        for name in ("paused", "question", "ready"):
            self.write(name, "planned")
        _, preview = self.request("GET", "/api/jobs/yolo-preview")
        ids = [job["id"] for job in preview["starting"]]
        self.assertCountEqual(ids, ["paused", "question", "ready"])
        self.write("paused", "planned", paused_by_user={"at": 1})
        self.write("question", "planned", human_clarification_question="Which account?")
        started, patcher = self.launcher()
        with patcher:
            for invalid in ({"ids": ids}, {"ids": ids, "starting": ["other"]}, {"ids": "ready", "starting": []}):
                self.assertEqual(self.post("/api/jobs/yolo-all", invalid)[0].status, 400)
            self.assertEqual(started, [])
            for _ in range(2):
                response, _data = self.post("/api/jobs/yolo-all", {"ids": ids, "starting": ids})
                self.assertEqual(response.status, 200)
        self.assertEqual(started, [("approve", "ready")])
        for name in ("paused", "question"):
            self.assertNotIn("yolo", self.read(name))

    def test_default_never_starts_work_and_bulk_apply_is_scoped(self):
        self.write("waiting", "planned")
        self.write("manual", "planned", paused_by_user={"at": 1})
        started, patcher = self.launcher()
        with patcher:
            self.assertEqual(self.post("/api/config/yolo-default", {"enabled": True})[0].status, 200)
            self.assertTrue(ui.project_yolo(self.root))
            self.assertNotIn("yolo", self.read("waiting"))
            self.assertEqual(started, [])
            _, preview = self.request("GET", "/api/jobs/yolo-preview")
            self.assertEqual([j["id"] for j in preview["starting"]], ["waiting"])
            self.write("later", "planned")
            self.post("/api/jobs/yolo-all", {"ids": ["waiting"], "starting": []})
            self.assertEqual(started, [])
            self.post("/api/jobs/yolo-all", {"ids": ["waiting"], "starting": ["waiting"]})
            self.assertEqual(started, [("approve", "waiting")])
            self.assertNotIn("yolo", self.read("later"))
            self.post("/api/config/yolo-default", {"enabled": False})
            self.assertTrue(self.read("waiting")["yolo"])
            self.assertEqual(self.post("/api/jobs/yolo-all", {"ids": ["later"], "starting": ["later"]})[0].status, 409)

    def test_the_home_page_offers_free_switch_alongside_yolo(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        _, state_before = self.request("GET", "/api/state")
        self.assertFalse(state_before["project"]["free_only"])
        res, _ = self.post("/api/config/free-only", {"enabled": True})
        self.assertEqual(res.status, 200)
        _, state_after = self.request("GET", "/api/state")
        self.assertTrue(state_after["project"]["free_only"])


class RunHistoryTests(ServerTestCase):
    """Activity lists earlier runs from their saved logs, so the list survives a restart."""

    def test_earlier_runs_are_read_from_saved_logs_newest_first(self):
        logs = self.root / ".orchestrator" / "logs" / "ui"
        logs.mkdir(parents=True)
        (logs / "20260101-090000-abc123-test.log").write_text("ok")
        (logs / "20260102-090000-def456-new_job.log").write_text("ok")
        (logs / "notes.txt").write_text("not a run")
        res, data = self.request("GET", "/api/runs/history")
        self.assertEqual(res.status, 200)
        self.assertEqual([r["id"] for r in data["runs"]], ["20260102-090000-def456", "20260101-090000-abc123"])
        self.assertEqual(data["runs"][0]["title"], ui.ACTIONS["new_job"].title)
        self.assertEqual(data["runs"][1]["log"], "logs/ui/20260101-090000-abc123-test.log")


class UxReviewEndpointTests(ServerTestCase):
    """The UX and design review: passes, their screenshots, the screens setting and a job's check."""
    JOB = "20260922-bug-1"
    PNG = b"\x89PNG\r\n\x1a\nfake"

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def test_ux_page_says_whether_there_is_any_interface_to_review(self):
        with patch.object(ui, "git", return_value="README.md\napp/main.py"):
            self.assertFalse(self.request("GET", "/api/ux-pass")[1]["has_interface"])
        with patch.object(ui, "git", return_value="README.md\nweb/index.html"):
            self.assertTrue(self.request("GET", "/api/ux-pass")[1]["has_interface"])
        with patch.object(ui, "git", return_value="README.md"):
            (self.root / ".orchestrator" / "project.json").write_text(json.dumps({"ui_review": {"url": "http://localhost:3000"}}))
            self.assertTrue(self.request("GET", "/api/ux-pass")[1]["has_interface"])  # a configured screen counts

    def test_passes_are_listed_newest_first_with_their_screens(self):
        out = self.root / ".orchestrator" / "output" / "ux-pass"
        for stamp, findings in (("20261001-090000", []), ("20261002-090000", [{"area": "ux", "severity": 3, "problem": "Two primaries"}])):
            (out / stamp / "screens").mkdir(parents=True)
            (out / stamp / "result.json").write_text(json.dumps({"at": "2026-10-02T09:00:00", "summary": "S", "findings": findings, "checklist": []}))
        (out / "20261002-090000" / "screens" / "home-390-light.png").write_bytes(self.PNG)
        (out / "notes").mkdir()
        res, data = self.request("GET", "/api/ux-pass")
        self.assertEqual(res.status, 200)
        self.assertEqual([p["id"] for p in data["passes"]], ["20261002-090000", "20261001-090000"])
        self.assertEqual(data["passes"][0]["counts"]["major"], 1)
        self.assertIn("completed_at", data["passes"][0])
        self.assertAlmostEqual(data["passes"][0]["completed_at"], (out / "20261002-090000" / "result.json").stat().st_mtime)
        _, detail = self.request("GET", "/api/ux-pass/20261002-090000")
        self.assertIn("Two primaries", detail["fix_text"])
        res, body = self.request("GET", "/api/ux-screens/pass/20261002-090000/home-390-light.png")
        self.assertEqual((res.status, body), (200, self.PNG))
        for bad in ("/api/ux-screens/pass/20261002-090000/..%2Fresult.json", "/api/ux-screens/pass/../x.png",
                    "/api/ux-screens/other/20261002-090000/home-390-light.png", "/api/ux-pass/..%2Fjobs"):
            self.assertEqual(self.request("GET", bad)[0].status, 404, bad)

    def test_screens_to_review_are_saved_into_project_json_and_validated(self):
        res, data = self.post("/api/ui-review", {"url": "http://localhost:3000", "routes": "/\n/settings\n", "widths": "390, 1440",
                                                 "dark_mode": True, "review_changes": True})
        self.assertEqual(res.status, 200)
        self.assertEqual(data["settings"]["routes"], ["/", "/settings"])
        project = json.loads((self.root / ".orchestrator" / "project.json").read_text())
        self.assertEqual((project["project_name"], project["ui_review"]["widths"]), ("Demo", [390, 1440]))  # nothing else changed
        for body in ({"url": "localhost"}, {"widths": "wide"}, {"widths": "100"}):
            self.assertEqual(self.post("/api/ui-review", body)[0].status, 400, body)

    def test_saving_the_screens_form_keeps_the_capture_command_and_paths_set_in_the_file(self):
        project_file = self.root / ".orchestrator" / "project.json"
        project = json.loads(project_file.read_text())
        project["ui_review"] = {"capture": {"command": "python3 tools/shots.py", "timeout": 600}, "paths": ["lib/theme/**"], "url": "http://localhost:3000"}
        project_file.write_text(json.dumps(project))
        res, data = self.post("/api/ui-review", {"url": "http://localhost:4000", "routes": "/", "widths": "390", "dark_mode": True})
        self.assertEqual(res.status, 200)
        saved = json.loads(project_file.read_text())["ui_review"]
        self.assertEqual(saved["url"], "http://localhost:4000")  # what the form owns changed
        self.assertEqual(saved["capture"], {"command": "python3 tools/shots.py", "timeout": 600})  # what it doesn't own stayed
        self.assertEqual(saved["paths"], ["lib/theme/**"])
        self.assertEqual(data["settings"]["capture"]["timeout"], 600)

    def test_android_mac_and_ios_screens_are_saved_and_validated(self):
        res, data = self.post("/api/ui-review", {
            "simulator": True, "simulator_screens": "myapp://settings\n\n", "android_package": "com.example.app", "android_screens": "myapp://profile",
            "android_avd": "Pixel_8", "macos_app": "build/My.app", "macos_build": "xcodebuild build", "dark_mode": True})
        self.assertEqual(res.status, 200)
        saved = json.loads((self.root / ".orchestrator" / "project.json").read_text())["ui_review"]
        self.assertEqual(saved["simulator_screens"], ["myapp://settings"])
        self.assertEqual(saved["android"], {"package": "com.example.app", "avd": "Pixel_8", "screens": ["myapp://profile"]})  # blanks aren't saved
        self.assertEqual(saved["macos"], {"app": "build/My.app", "build_command": "xcodebuild build"})
        self.assertEqual(data["settings"]["android"]["package"], "com.example.app")
        with patch.object(ui, "git", return_value="README.md"):
            self.assertTrue(self.request("GET", "/api/ux-pass")[1]["has_interface"])  # a native app set up counts as something to review
        for body in ({"android_package": "nope"}, {"android_package": "com.example.app", "android_screens": "not a link"},
                     {"macos_app": "build/My"}, {"simulator_screens": "settings"}):
            self.assertEqual(self.post("/api/ui-review", body)[0].status, 400, body)
        res, data = self.post("/api/ui-review", {"url": "http://localhost:3000"})
        self.assertNotIn("android", json.loads((self.root / ".orchestrator" / "project.json").read_text())["ui_review"])  # clearing the fields removes them

    def test_a_jobs_check_comes_with_its_detail(self):
        jobs = self.root / ".orchestrator" / "jobs"
        job = json.loads((jobs / f"{self.JOB}.json").read_text())
        job["ux_review"] = {"at": "2026-10-04T10:00:00", "counts": {"findings": 1, "major": 1}, "files": ["web/app.js"], "screens": 1}
        (jobs / f"{self.JOB}.json").write_text(json.dumps(job))
        review = self.root / ".orchestrator" / "output" / self.JOB / "ux-review"
        (review / "screens").mkdir(parents=True)
        (review / "screens" / "home-390-light.png").write_bytes(self.PNG)
        (review / "result.json").write_text(json.dumps({"findings": [{"area": "ux", "severity": 3, "problem": "P"}], "checklist": [],
                                                        "screens": [{"file": "home-390-light.png", "route": "/", "width": 390, "dark": False}]}))
        _, detail = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual((detail["ux_review"]["screens"], detail["ux_review"]["findings"][0]["problem"]), (1, "P"))
        self.assertEqual(detail["ux_review"]["screen_list"][0]["file"], "home-390-light.png")
        res, _ = self.request("GET", f"/api/ux-screens/job/{self.JOB}/home-390-light.png")
        self.assertEqual(res.status, 200)

    def test_capture_gallery_includes_job_screens_without_a_completed_review(self):
        folder = self.root / ".orchestrator/output" / self.JOB / "ux-review"
        (folder / "screens").mkdir(parents=True)
        (folder / "screens/home.png").write_bytes(self.PNG)
        (folder / "screens.json").write_text(json.dumps({"at": "2026-10-09T12:00:00Z", "screens": [
            {"file": "home.png", "route": "/", "width": 390, "dark": False}], "limits": ["Reviewer unavailable"]}))
        res, data = self.request("GET", "/api/ux-pass")
        self.assertEqual(res.status, 200)
        capture = data["captures"][0]
        self.assertEqual((capture["kind"], capture["id"]), ("job", self.JOB))
        self.assertEqual(capture["screens"][0]["file"], "home.png")
        self.assertIn("Reviewer unavailable", capture["limits"])

    def test_both_reviews_are_runnable_actions(self):
        self.assertIn("ux_review_run.py", " ".join(ui.ACTIONS["ux_pass"].build({}, self.root)))
        argv = ui.ACTIONS["ux_review_job"].build({"job": self.JOB}, self.root)
        self.assertEqual(argv[-2:][0], "job")


class PageLoadBacklogTests(unittest.TestCase):
    def test_the_listen_backlog_takes_a_whole_page_load(self):
        # A first page load in Chrome reset connections for scripts (ERR_CONNECTION_RESET on messages.js, app.js…)
        # with socketserver's default backlog of 5, leaving the app blank in about 1 load in 4. A local socket burst
        # doesn't reproduce it, so this checks the setting itself.
        self.assertGreaterEqual(ui.UIServer.request_queue_size, 64)

class JobContextTests(ServerTestCase):
    """A job's attachments are grouped by what they are to the job (ticket, designs, what went wrong), not by source."""
    JOB = "20260922-bug-1"

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def set_job(self, **fields):
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job.update(fields)
        path.write_text(json.dumps(job))

    def test_items_are_grouped_by_role_whatever_their_source(self):
        uploads = self.root / ".orchestrator" / "ui" / "uploads"
        uploads.mkdir(parents=True)
        (uploads / "20260101-000000-abcdef-mock.png").write_bytes(b"\x89PNG")
        self.set_job(type="feature-plan", external_links=[
            {"provider": "jira", "ref": "ABC-1", "title": "Lobby seats", "url": "https://x.atlassian.net/browse/ABC-1"},
            {"provider": "figma", "ref": "f1", "title": "Lobby screen"},
            {"provider": "sentry", "ref": "S-9", "title": "Crash on rejoin"}],
            reference_artifacts=[{"path": ".orchestrator/ui/uploads/20260101-000000-abcdef-mock.png", "type": "image_reference"},
                                 {"url": "https://www.figma.com/file/x", "type": "figma_url"}])
        _, data = self.request("GET", f"/api/jobs/{self.JOB}")
        ctx = data["context"]
        self.assertEqual([t["ref"] for t in ctx["ticket"]], ["ABC-1"])
        self.assertEqual([(r["name"], r["kind"]) for r in data["references"]],  # and everything attached is one list
                         [("mock.png", "file"), ("https://www.figma.com/file/x", "link"), ("Lobby seats", "app"), ("Lobby screen", "app"), ("Crash on rejoin", "app")])

    def test_thumbnails_are_served_only_for_attached_images(self):
        uploads = self.root / ".orchestrator" / "ui" / "uploads"
        uploads.mkdir(parents=True)
        (uploads / "a.png").write_bytes(b"\x89PNG")
        (self.root / "secret.png").write_bytes(b"\x89PNG")
        self.assertEqual(self.request("GET", "/api/job-image?path=.orchestrator/ui/uploads/a.png")[0].status, 200)
        for bad in ("secret.png", ".orchestrator/project.json", ".orchestrator/ui/uploads/../../secret.png"):
            self.assertEqual(self.request("GET", f"/api/job-image?path={bad}")[0].status, 404, bad)


class BuildingMeansActiveTests(unittest.TestCase):
    """"Building" is said only while a worker is actually running; a stopped build is Paused, with Resume."""
    PLAN = {"tasks": [{"title": "a"}, {"title": "b"}, {"title": "c"}]}

    def state(self, **job):
        return ui.job_state({"status": "executing", "type": "feature-plan", "plan": self.PLAN, "completed_tasks": [0], **job})

    def test_a_stopped_build_is_paused_with_resume(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        st = self.state(worker_pid=dead.pid, worker_host=socket.gethostname())
        self.assertEqual((st["label"], st["group"], st["next"]["action"]), ("Interrupted", "needs_you", "resume"))
        self.assertIn("1 of 3 tasks done", st["reason"])

    def test_no_worker_recorded_is_not_building(self):
        self.assertEqual(self.state()["label"], "Interrupted")

    def test_a_running_worker_is_building(self):
        self.assertEqual(self.state(worker_pid=os.getpid(), worker_host=socket.gethostname())["label"], "Building")

    def test_a_worker_on_another_machine_is_trusted(self):
        self.assertEqual(self.state(worker_pid=1, worker_host="some-other-mac")["label"], "Building")


class TaskGrowthStateTests(unittest.TestCase):
    """A job the worker paused because a finished task outgrew its plan: keep going, or undo that task."""
    PLAN = {"tasks": [{"title": "a"}, {"title": "b"}, {"title": "c"}]}

    def state(self, **job):
        return ui.job_state({"status": "human-needed", "type": "feature-plan", "plan": self.PLAN, "completed_task_indices": [0],
                             "task_growth": {"task": 0, "text": "Task 1 added 950 lines (about 400 is typical)."}, **job})

    def test_the_pause_says_which_task_and_offers_keep_going(self):
        st = self.state()
        self.assertEqual((st["label"], st["group"], st["next"]["action"], st["next"]["label"]), ("Task 1 grew past its plan", "needs_you", "resume", "Keep going"))
        self.assertIn("added 950 lines", st["reason"])
        self.assertIn("undo the task", st["reason"])

    def test_undoing_that_task_ends_the_pause(self):
        st = self.state(completed_task_indices=[])  # the task was reverted, so the stored note no longer applies
        self.assertNotEqual(st["label"], "Task 1 grew past its plan")

    def test_a_note_on_a_job_that_is_not_waiting_is_ignored(self):
        self.assertNotEqual(self.state(status="executing")["label"], "Task 1 grew past its plan")

    def test_the_page_puts_undo_beside_keep_going(self):
        source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('data.undoable_task === job.task_growth.task', source)
        self.assertIn('data-undo-task="${job.task_growth.task}"', source)


class KeepAliveBodyTests(ServerTestCase):
    """A request body no route reads must not leak into the next request on the same connection."""

    def two_requests(self, first_method, first_path, first_body, first_headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        auth = {"Authorization": "Bearer test-token"}
        conn.request(first_method, first_path, body=first_body, headers={**auth, **first_headers})
        first = conn.getresponse()
        first.read()
        conn.request("GET", "/api/state", headers=auth)
        second = conn.getresponse()
        second.read()
        conn.close()
        return first.status, second.status

    def test_delete_with_a_json_body_does_not_break_the_next_request(self):
        self.request("POST", "/api/features", body={"name": "Lobby"}, headers=UI_HEADERS)
        first, second = self.two_requests("DELETE", "/api/features/lobby", json.dumps({}).encode(), UI_HEADERS)
        self.assertEqual((first, second), (200, 200))

    def test_a_rejected_post_with_a_body_does_not_break_the_next_request(self):
        first, second = self.two_requests("POST", "/api/features", json.dumps({"name": "x"}).encode(), {"Content-Type": "application/json"})
        self.assertEqual((first, second), (403, 200))

    def test_a_route_that_ignores_its_body_does_not_break_the_next_request(self):
        first, second = self.two_requests("POST", "/api/analytics/plan", json.dumps({"ignored": "x" * 50}).encode(), UI_HEADERS)
        self.assertEqual((first, second), (200, 200))


class UploadAndRecentLogsEndpointTests(ServerTestCase):
    def upload(self, name, data, headers=None, query_name=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        path = f"/api/uploads?name={name}" if query_name else "/api/uploads"
        conn.request("POST", path, body=data, headers={"Authorization": "Bearer test-token", "X-Orchestrator-UI": "1", "Content-Type": "application/octet-stream", **(headers or {})})
        res = conn.getresponse()
        body = json.loads(res.read() or b"{}")
        conn.close()
        return res.status, body

    def test_a_file_is_saved_under_the_projects_uploads_folder(self):
        status, data = self.upload("mock.png", b"\x89PNG\r\nimage")
        self.assertEqual((status, data["kind"], data["name"], data["size"]), (200, "image", "mock.png", 11))
        self.assertTrue(data["path"].startswith(".orchestrator/ui/uploads/"))
        self.assertEqual((self.root / data["path"]).read_bytes(), b"\x89PNG\r\nimage")

    def test_names_are_made_safe_and_types_and_sizes_are_enforced(self):
        status, data = self.upload("..%2F..%2Fevil.log", b"x")
        self.assertEqual(status, 200)
        self.assertTrue(data["path"].startswith(".orchestrator/ui/uploads/") and ".." not in data["name"])
        self.assertEqual(self.upload("run.exe", b"x")[0], 400)
        self.assertEqual(self.upload("empty.png", b"")[0], 400)
        self.assertEqual(self.upload("", b"x", query_name=False)[0], 400)

    def test_oversized_uploads_are_refused_and_the_connection_survives(self):
        with patch.object(ui.new_job_form, "UPLOAD_LIMIT", 10):
            status, data = self.upload("big.png", b"x" * 50)
        self.assertEqual(status, 413)
        self.assertIn("MB", data["error"])
        self.assertEqual(self.request("GET", "/api/state")[0].status, 200)

    def test_uploads_need_the_ui_header(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/api/uploads?name=a.png", body=b"x", headers={"Authorization": "Bearer test-token", "Content-Type": "application/octet-stream"})
        self.assertEqual(conn.getresponse().status, 403)
        conn.close()

    def test_recent_logs_lists_device_pulls_and_run_logs_newest_first_and_skips_noise(self):
        rt = self.root / ".orchestrator"
        (rt / "logs" / "ui").mkdir(parents=True)
        (rt / "logs" / "ui" / "20260922-101010-abcdef-test.log").write_text("test output")
        (rt / "logs" / "ui" / "20260922-101011-abcdef-console.log").write_text("noise")
        (rt / "logs" / "ui" / "20260922-101012-abcdef-fix.log").write_text("")
        pull = rt / "output" / "cloud_logs" / "20260922-090000-s1"
        pull.mkdir(parents=True)
        (pull / "cloud.log").write_text("device lines")
        (pull / "meta.json").write_text(json.dumps({"session": "s1"}))
        os.utime(rt / "logs" / "ui" / "20260922-101010-abcdef-test.log", (1_000, 1_000))
        _, data = self.request("GET", "/api/recent-logs")
        self.assertEqual([(l["kind"], l["label"]) for l in data["logs"]], [("device", "Device launch s1"), ("run", "Test run")])
        self.assertEqual(data["logs"][1]["path"], ".orchestrator/logs/ui/20260922-101010-abcdef-test.log")


class MarkdownRenderTests(unittest.TestCase):
    def render(self, text):
        module = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "markdown.js"
        script = "const m = require(process.argv[1]); process.stdout.write(m.render(JSON.parse(process.argv[2])));"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", script, str(module), json.dumps(text)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_common_constructs(self):
        out = self.render("# Title\n\nA **bold** and _soft_ and `code` line.\n\n- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n---\n")
        for needle in ("<h2>Title</h2>", "<strong>bold</strong>", "<em>soft</em>", "<code>code</code>", "<ul><li>one</li><li>two</li></ul>",
                       "<ol><li>first</li><li>second</li></ol>", "<blockquote>quoted</blockquote>", "<hr>"):
            self.assertIn(needle, out)

    def test_check_boxes_nesting_and_wrapped_lines_in_lists(self):
        out = self.render("- [x] **Done task**\n  Wrapped detail\n  - Done when: it works\n- [ ] Open task\n\nplain")
        self.assertIn('<span class="task done" role="img" aria-label="done">☑</span> <strong>Done task</strong>', out)
        self.assertIn("<br>Wrapped detail", out)
        self.assertIn("<ul><li>Done when: it works</li></ul>", out)
        self.assertIn('<span class="task" role="img" aria-label="not done">☐</span> Open task', out)
        self.assertEqual(out.count("<ul>"), 2)  # one list with one nested list, and the paragraph after it is not swallowed
        self.assertIn("<p>plain</p>", out)

    def test_nested_content_stays_inert(self):
        out = self.render("- a\n  - <script>alert(1)</script> [x](javascript:alert(1))")
        self.assertNotIn("<script", out)
        self.assertNotIn("javascript:", out)

    def test_headings_shift_down_because_the_page_has_its_own_h1(self):
        out = self.render("# A\n## B\n### C")
        self.assertIn("<h2>A</h2>", out)
        self.assertIn("<h3>B</h3>", out)
        self.assertNotIn("<h1>", out)

    def test_tables_and_code_blocks(self):
        out = self.render("| KPI | Event |\n| --- | --- |\n| Claims | `seat_claimed` |\n\n```\nlet x = 1 < 2\n```")
        self.assertIn("<th>KPI</th>", out)
        self.assertIn("<td><code>seat_claimed</code></td>", out)
        self.assertIn("<pre><code>let x = 1 &lt; 2</code></pre>", out)

    def test_markup_and_scripts_in_a_document_are_inert(self):
        out = self.render("<script>alert(1)</script> <img src=x onerror=alert(1)>\n\n[click](javascript:alert(1)) [ok](https://example.com) [bad](data:text/html,x)\n\n**<b>x</b>**")
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("javascript:", out)
        self.assertNotIn("data:text", out)
        self.assertIn('<a href="https://example.com" target="_blank" rel="noopener noreferrer">ok</a>', out)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", out)

    def test_link_text_with_quotes_cannot_break_out_of_the_tag(self):
        out = self.render('[a" onclick="x](https://e.com/"onmouseover="y)')
        self.assertNotIn('" onclick', out)
        self.assertNotIn('onmouseover="y', out.replace("&quot;onmouseover=&quot;y", ""))

    def test_empty_input(self):
        self.assertEqual(self.render(""), "")


class PaletteLogicTests(unittest.TestCase):
    ENTRIES = [{"label": "Delivery", "hint": "What's live", "order": 1}, {"label": "Deliver to testers", "hint": "", "order": 0},
               {"label": "Seat assignment", "hint": "Ready for review", "order": 2}, {"label": "Inbox", "hint": "Delivery alerts", "order": 1},
               {"label": "Check-up", "hint": "", "order": 1}]

    def ranked(self, query, entries=None):
        module = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "palette.js"
        script = "const p = require(process.argv[1]); const [e, q] = JSON.parse(process.argv[2]); process.stdout.write(JSON.stringify(p.rank(e, q).map((x) => x.label)));"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", script, str(module), json.dumps([entries or self.ENTRIES, query])], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_empty_query_lists_everything_actions_first(self):
        self.assertEqual(self.ranked("")[0], "Deliver to testers")
        self.assertEqual(len(self.ranked("")), 5)

    def test_prefix_beats_word_start_beats_contains_beats_hint(self):
        self.assertEqual(self.ranked("deliv"), ["Delivery", "Deliver to testers", "Inbox"])  # the shorter prefix match is the closer one; Inbox matches only through its hint
        self.assertEqual(self.ranked("testers"), ["Deliver to testers"])
        self.assertEqual(self.ranked("review"), ["Seat assignment"])

    def test_letters_in_order_still_find_it_and_no_match_is_empty(self):
        self.assertEqual(self.ranked("chk"), ["Check-up"])
        self.assertEqual(self.ranked("zzz"), [])

    def test_scattered_letters_must_start_at_a_word(self):
        entries = [{"label": "Turn on browser alerts", "hint": "", "order": 0}, {"label": "Seat assignment", "hint": "", "order": 2}]
        self.assertEqual(self.ranked("seat", entries), ["Seat assignment"])
        self.assertEqual(self.ranked("alrt", entries), ["Turn on browser alerts"])

    def test_matching_ignores_case_and_surrounding_space(self):
        self.assertEqual(self.ranked("  INBOX "), ["Inbox"])

    def test_results_are_capped(self):
        many = [{"label": f"Job {i}", "hint": "", "order": 2} for i in range(100)]
        self.assertEqual(len(self.ranked("job", many)), 40)


class ErrorHintTests(unittest.TestCase):
    def explain(self, message):
        module = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "errors.js"
        script = "const e = require(process.argv[1]); process.stdout.write(JSON.stringify(e.explain(JSON.parse(process.argv[2]))));"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", script, str(module), json.dumps(message)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_known_failures_say_what_to_do_next(self):
        self.assertEqual(self.explain("Failed to fetch"), "Can't reach Orchestrator. Check that it's running and that you're online.")  # the browser's own wording is replaced, not repeated
        self.assertEqual(self.explain("Couldn't save: Load failed"), "Can't reach Orchestrator. Check that it's running and that you're online.")
        self.assertIn("Archived jobs", self.explain("Job not found"))
        self.assertIn("Measure page", self.explain("Amplitude rejected the key (401)"))
        self.assertIn("incoming webhook", self.explain("The webhook answered 404"))
        self.assertIn("gh auth login", self.explain("Not signed in to GitHub yet."))
        self.assertIn("Configuration > Models", self.explain("No model is available. Check Configuration > Models."))

    def test_the_original_message_is_kept_and_punctuated(self):
        out = self.explain("The webhook answered 404")
        self.assertTrue(out.startswith("The webhook answered 404. "))
        self.assertEqual(self.explain("Something odd happened"), "Something odd happened")

    def test_empty_messages_get_a_fallback(self):
        self.assertEqual(self.explain(""), "Something went wrong. Try again.")

    def test_firebase_errors_are_said_in_plain_words(self):
        raw = ("Firebase: The given sign-in provider is disabled for this Firebase project. Enable it in the Firebase console, "
               "under the sign-in method tab of the Auth section. (auth/operation-not-allowed).")
        out = self.explain(raw)
        self.assertTrue(out.startswith("This sign-in method isn't turned on yet."), out)
        self.assertNotIn("Firebase:", out)
        self.assertNotIn("auth/", out)
        self.assertEqual(self.explain("Firebase: Error (auth/too-many-requests)."), "Too many attempts. Wait a few minutes and try again.")
        # an unlisted code keeps Firebase's sentence without the prefix or the code, or names the code in words
        self.assertEqual(self.explain("Firebase: Something new broke. (auth/brand-new)."), "Something new broke.")
        self.assertEqual(self.explain("Firebase: Error (auth/brand-new)."), "Sign-in didn't work (brand new). Try again.")

    def test_the_sign_in_screen_says_things_in_the_top_message_bar(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        gate = js[js.index("function showSignInGate"):js.index("function showSignInGate") + 1500]
        self.assertIn("signInMessage(message, kind)", gate)
        self.assertNotIn("signin-error", js)  # no second, inline place for sign-in errors
        helper = js[js.index("function signInMessage"):js.index("function showSignInGate")]
        self.assertIn('notify(kind, kind === "error" ? Errors.explain(message) : message, { id: "signin" })', helper)
        signout = js[js.index("async function signOut()"):js.index("// `titleHtml`", js.index("async function signOut()"))]
        self.assertIn("showSignInGate();", signout)


class VisualCheckTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def make_check(self, base, name, job=None, png=b"\x89PNG\r\n"):
        folder = self.root / ".orchestrator" / "output" / base / name if base else self.root / ".orchestrator" / "output" / name
        folder.mkdir(parents=True)
        (folder / "shot-1.png").write_bytes(png)
        (folder / "report.md").write_text("# report")
        if job:
            (folder / "meta.json").write_text(json.dumps({"job_id": job}))
        return folder

    def test_finds_the_folders_the_script_actually_writes_and_their_job(self):
        self.make_check("manual", "20260923-101500-visual-check", job=self.JOB)
        self.make_check(None, "visual-check-legacy")
        _, data = self.request("GET", "/api/visual-checks")
        by_id = {c["id"]: c for c in data["checks"]}
        self.assertEqual(by_id["20260923-101500-visual-check"]["job"], self.JOB)
        self.assertIsNone(by_id["visual-check-legacy"]["job"])
        self.assertEqual(by_id["20260923-101500-visual-check"]["screenshots"], ["shot-1.png"])

    def test_screenshots_are_served_from_either_location(self):
        self.make_check("manual", "20260923-101500-visual-check")
        self.make_check(None, "visual-check-legacy")
        for run in ("20260923-101500-visual-check", "visual-check-legacy"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", f"/api/visual-checks/{run}/screenshots/shot-1.png", headers={"Authorization": "Bearer test-token"})
            res = conn.getresponse()
            self.assertEqual((res.status, res.read()[:4], res.getheader("Content-Type")), (200, b"\x89PNG", "image/png"), run)
            conn.close()

    def test_urls_cannot_reach_other_files(self):
        (self.root / ".env").write_text("SECRET=1")
        (self.root / "notes.png").write_bytes(b"x")
        self.make_check("manual", "20260923-101500-visual-check")
        for run, name in (("..", ".env"), ("..", "notes.png"), ("20260923-101500-visual-check", "report.md"), (".hidden", "a.png"),
                          ("20260923-101500-visual-check", "..%2Fnotes.png"), ("20260923-101500-visual-check", "missing.png")):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", f"/api/visual-checks/{run}/screenshots/{name}", headers={"Authorization": "Bearer test-token"})
            res = conn.getresponse()
            body = res.read()
            self.assertEqual(res.status, 404, (run, name))
            self.assertNotIn(b"SECRET", body)
            conn.close()

    def test_a_visual_check_started_from_a_job_is_tagged_with_it(self):
        argv = ui.build_simulator_visual_check({"job": self.JOB}, self.root)
        self.assertEqual(argv[argv.index("--job") + 1], self.JOB)
        self.assertNotIn("--job", ui.build_simulator_visual_check({}, self.root))
        with self.assertRaises(ui.UIError):
            ui.build_simulator_visual_check({"job": "nope"}, self.root)

    def test_video_is_discovered_and_served_with_range_requests(self):
        folder = self.make_check("manual", "20260923-101500-visual-check", job=self.JOB)
        dummy_mp4 = b"\x00\x00\x00 ftypisom" + b"X" * 100
        (folder / "launch.mp4").write_bytes(dummy_mp4)

        _, data = self.request("GET", "/api/visual-checks")
        by_id = {c["id"]: c for c in data["checks"]}
        check = by_id["20260923-101500-visual-check"]
        self.assertEqual(check["video"], "launch.mp4")
        self.assertEqual(check["videos"], ["launch.mp4"])

        # Full video request
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/visual-checks/20260923-101500-visual-check/video/launch.mp4", headers={"Authorization": "Bearer test-token"})
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "video/mp4")
        self.assertEqual(res.getheader("Accept-Ranges"), "bytes")
        self.assertEqual(res.read(), dummy_mp4)
        conn.close()

        # Partial range request
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/visual-checks/20260923-101500-visual-check/video/launch.mp4", headers={
            "Authorization": "Bearer test-token",
            "Range": "bytes=0-11",
        })
        res = conn.getresponse()
        self.assertEqual(res.status, 206)
        self.assertEqual(res.getheader("Content-Type"), "video/mp4")
        self.assertEqual(res.getheader("Content-Range"), f"bytes 0-11/{len(dummy_mp4)}")
        self.assertEqual(res.read(), dummy_mp4[:12])
        conn.close()

        # Nonexistent video or traversal
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/visual-checks/20260923-101500-visual-check/video/missing.mp4", headers={"Authorization": "Bearer test-token"})
        res = conn.getresponse()
        self.assertEqual(res.status, 404)
        conn.close()

    def test_the_job_page_only_shows_its_own_checks(self):
        self.assertIn('.filter((c) => c.job === id)', (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text())


class PlanTaskEditEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def setUp(self):
        super().setUp()
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job["plan"] = {"tasks": [{"title": "Repro"}, {"title": "Fix"}, {"title": "Verify"}]}
        job["completed_task_indices"] = [0]
        path.write_text(json.dumps(job))

    def post(self, body):
        return self.request("POST", f"/api/jobs/{self.JOB}/plan-tasks", body=body, headers=UI_HEADERS)

    def saved(self):
        return json.loads((self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json").read_text())

    def test_edit_move_and_remove_are_saved_on_the_job(self):
        res, data = self.post({"op": "edit", "index": 1, "title": "Fix the seat bug", "likely_files": "src/seat.py"})
        self.assertEqual((res.status, data["tasks"][1]["title"]), (200, "Fix the seat bug"))
        self.post({"op": "move", "index": 2, "direction": "up"})
        self.assertEqual([t["title"] for t in self.saved()["plan"]["tasks"]], ["Repro", "Verify", "Fix the seat bug"])
        _, data = self.post({"op": "remove", "index": 2})
        self.assertEqual(len(data["tasks"]), 2)
        self.assertEqual(self.saved()["completed_task_indices"], [0])

    def test_finished_tasks_and_bad_input_are_rejected_without_changes(self):
        before = self.saved()
        for body in ({"op": "edit", "index": 0, "title": "x"}, {"op": "edit", "index": 1, "title": " "}, {"op": "remove", "index": 9},
                     {"op": "move", "index": 1, "direction": "up"}, {"op": "add", "title": "x"}, {"op": "explode"}):
            res, _ = self.post(body)
            self.assertEqual(res.status, 400, body)
        self.assertEqual(self.saved(), before)

    def test_a_running_job_cannot_be_edited(self):
        with patch.object(ui.SessionManager, "running_job_ids", return_value={self.JOB}):
            res, data = self.post({"op": "edit", "index": 1, "title": "x"})
        self.assertEqual(res.status, 409)
        self.assertIn("Pause it", data["error"])

    def test_requires_the_ui_header_and_a_real_job(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/plan-tasks", body={"op": "remove", "index": 1}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))
        res, _ = self.request("POST", "/api/jobs/nope/plan-tasks", body={"op": "remove", "index": 1}, headers=UI_HEADERS)
        self.assertEqual(res.status, 404)


class PlanTestCaseEditEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def setUp(self):
        super().setUp()
        path = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        job = json.loads(path.read_text())
        job["plan"] = {
            "tasks": [{"title": "Repro"}, {"title": "Fix"}],
            "test_cases": [
                {"id": "TC-1-01", "area": "Lobby", "title": "Seat kept", "type": "unit", "expected": "Seat stays", "tests": ["test_keeps_seat"]},
            ],
        }
        path.write_text(json.dumps(job))

    def post(self, body):
        return self.request("POST", f"/api/jobs/{self.JOB}/plan-test-cases", body=body, headers=UI_HEADERS)

    def saved_cases(self):
        job = json.loads((self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json").read_text())
        return job.get("plan", {}).get("test_cases", [])

    def test_add_edit_and_remove_test_cases_on_job(self):
        # Add
        res, data = self.post({
            "op": "add",
            "title": "Rejoin timeout",
            "area": "Network",
            "type": "integration",
            "priority": "high",
            "expected": "Reconnects within 5s",
            "task": "2",
        })
        self.assertEqual(res.status, 200)
        cases = self.saved_cases()
        self.assertEqual(len(cases), 2)
        added = next(c for c in cases if c["id"] == "TC-1-02")
        self.assertEqual(added["title"], "Rejoin timeout")
        self.assertEqual(added["task"], 2)
        self.assertEqual(added["area"], "Network")

        # Edit
        res, data = self.post({
            "op": "edit",
            "id": "TC-1-02",
            "title": "Rejoin timeout with retry",
            "expected": "Reconnects with exponential backoff",
        })
        self.assertEqual(res.status, 200)
        cases = self.saved_cases()
        edited = next(c for c in cases if c["id"] == "TC-1-02")
        self.assertEqual(edited["title"], "Rejoin timeout with retry")
        self.assertEqual(edited["expected"], "Reconnects with exponential backoff")

        # Remove
        res, data = self.post({"op": "remove", "id": "TC-1-02"})
        self.assertEqual(res.status, 200)
        cases = self.saved_cases()
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["id"], "TC-1-01")

    def test_plan_test_cases_validation_and_concurrency(self):
        res, data = self.post({"op": "add", "title": ""})
        self.assertEqual(res.status, 400)

        res, data = self.post({"op": "edit", "id": "TC-99-99", "title": "Nope"})
        self.assertEqual(res.status, 400)

        res, data = self.post({"op": "remove", "id": "TC-99-99"})
        self.assertEqual(res.status, 400)

        with patch.object(ui.SessionManager, "running_job_ids", return_value={self.JOB}):
            res, data = self.post({"op": "add", "title": "Cannot edit", "expected": "Fails"})
        self.assertEqual(res.status, 409)
        self.assertIn("Pause it", data["error"])

    def test_requires_the_ui_header_and_real_job(self):
        res, _ = self.request("POST", f"/api/jobs/{self.JOB}/plan-test-cases", body={"op": "add", "title": "x", "expected": "y"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))
        res, _ = self.request("POST", "/api/jobs/nope/plan-test-cases", body={"op": "add", "title": "x", "expected": "y"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 404)


class JobBriefTests(ServerTestCase):
    def test_full_brief_returns_complete_markdown(self):
        brief = self.root / ".orchestrator" / "output" / self.JOB / "brief.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        text = "# Scope\n" + ("A long supplemental note.\n" * 9_000) + "\nLast line.\n"
        brief.write_text(text, encoding="utf-8")
        response, preview = self.request("GET", f"/api/jobs/{self.JOB}/brief")
        self.assertEqual(response.status, 200)
        self.assertNotIn("Last line.", preview["text"])
        response, full = self.request("GET", f"/api/jobs/{self.JOB}/brief?full=1")
        self.assertEqual(response.status, 200)
        self.assertEqual(full["text"], text)

    JOB = "20260922-bug-1"

    def test_get_and_post_job_brief(self):
        res, data = self.request("GET", f"/api/jobs/{self.JOB}/brief")
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["text"], "# Brief\n")
        self.assertEqual(data["path"], f".orchestrator/output/{self.JOB}/brief.md")
        self.assertEqual(data["runtime_path"], f"output/{self.JOB}/brief.md")

        new_text = "# Updated Bug Brief\n\nFix the seat presence bug."
        res, data = self.request("POST", f"/api/jobs/{self.JOB}/brief", body={"text": new_text}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["text"], new_text)

        brief_on_disk = (self.root / ".orchestrator" / "output" / self.JOB / "brief.md").read_text()
        self.assertEqual(brief_on_disk, new_text)

        res, data = self.request("GET", f"/api/jobs/{self.JOB}/brief")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["text"], new_text)

        res, detail = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual(res.status, 200)
        brief_doc = next(d for d in detail["docs"] if d["name"] == "brief.md")
        self.assertEqual(brief_doc["text"], new_text)
        self.assertEqual(brief_doc["path"], f".orchestrator/output/{self.JOB}/brief.md")
        self.assertEqual(brief_doc["runtime_path"], f"output/{self.JOB}/brief.md")

    def test_post_brief_validations(self):
        res, data = self.request("POST", f"/api/jobs/{self.JOB}/brief", body={"text": "   "}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("Brief text cannot be empty", data["error"])

        with patch.object(ui.SessionManager, "running_job_ids", return_value={self.JOB}):
            res, data = self.request("POST", f"/api/jobs/{self.JOB}/brief", body={"text": "Hello"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 409)
        self.assertIn("Pause it before editing its brief", data["error"])

        res, _ = self.request("POST", "/api/jobs/missing-job-xyz/brief", body={"text": "Hello"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 404)


class ProductEndpointTests(ServerTestCase):
    """/api/product: the one product requirements document, its history, settings, designs, import and AI help."""
    PITCH = "A word game for two friends.\n\nBuilt for: iOS app"

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def raw_post(self, path, data, ctype="application/octet-stream", headers={"X-Orchestrator-UI": "1"}):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", path, body=data, headers={"Authorization": "Bearer test-token", "Content-Type": ctype, **headers})
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            return res, json.loads(raw)
        except json.JSONDecodeError:
            return res, raw

    def raw_get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path, headers={"Authorization": "Bearer test-token"})
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res, data

    def finish(self, started):
        """A model-backed request answers at once with a task; wait for it the way the page does. Returns (final task, task id)."""
        res, data = started
        self.assertEqual(res.status, 202, data)
        for _ in range(100):
            _, task = self.request("GET", f"/api/product/task/{data['task']}")
            if task["status"] != "running":
                return task
            time.sleep(0.05)
        self.fail("the task never finished")

    def doc(self):
        return prd_mod.Prd(self.root, self.root / ".orchestrator")

    def test_a_new_project_shows_the_template_with_five_empty_sections_and_updates_on(self):
        _, data = self.request("GET", "/api/product")
        self.assertEqual((data["exists"], data["auto_update"], data["notice"], data["history"], data["path"]), (False, True, None, [], "docs/product/prd.md"))
        self.assertEqual([s["id"] for s in data["sections"]], ["pitch", "who", "features", "look", "not", "success"])
        self.assertFalse(any(s["filled"] for s in data["sections"]))
        self.assertIn("## Pitch", data["text"])
        self.assertFalse((self.root / "docs" / "product" / "prd.md").exists())  # looking does not create files

    def test_editing_a_section_saves_it_and_records_a_version(self):
        res, data = self.post("/api/product", {"section": "pitch", "body": self.PITCH})
        self.assertEqual(res.status, 200)
        self.assertTrue(next(s for s in data["sections"] if s["id"] == "pitch")["filled"])
        self.assertIn("A word game", ui.prd_doc.read_text(self.root))
        self.assertEqual([(h["source"], h["summary"]) for h in data["history"]], [("you", "Edited Pitch")])

    def test_the_whole_document_can_be_saved_and_bad_input_is_refused(self):
        res, data = self.post("/api/product", {"text": prd_mod.replace_section(prd_mod.template(), "pitch", self.PITCH)})
        self.assertEqual(res.status, 200)
        for bad in ({"section": "nope", "body": "x"}, {"text": "x" * (prd_mod.MAX_DOC_CHARS + 1)}, {"section": "pitch", "body": "x", "source": "evil"}):
            self.assertEqual(self.post("/api/product", bad)[0].status, 400, bad)

    def test_an_accepted_draft_or_import_is_recorded_as_such_and_other_sources_are_refused(self):
        text = prd_mod.replace_section(prd_mod.template(), "pitch", self.PITCH)
        _, d = self.post("/api/product", {"text": text, "source": "draft", "summary": "Drafted"})
        self.assertEqual(d["history"][0]["source"], "draft")
        _, d = self.post("/api/product", {"text": text + "\nmore", "source": "import"})
        self.assertEqual(d["history"][0]["source"], "import")
        self.assertEqual(self.post("/api/product", {"text": text, "source": "ai"})[0].status, 400)  # that was "Help me with this", now gone

    def test_a_drafts_long_summary_does_not_stop_the_draft_being_saved(self):
        text = prd_mod.replace_section(prd_mod.template(), "pitch", self.PITCH)
        summary = "\n".join(f"- Inferred point {n}: it appears to do something specific from the project files" for n in range(8))
        self.assertGreater(len(summary), 300)
        res, d = self.post("/api/product", {"text": text, "source": "draft", "summary": summary})
        self.assertEqual(res.status, 200)
        self.assertIn("A word game", ui.prd_doc.read_text(self.root))
        self.assertLessEqual(len(d["history"][0]["summary"]), 300)

    def test_saving_requires_the_ui_header(self):
        res, _ = self.request("POST", "/api/product", body={"section": "pitch", "body": "x"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))
        self.assertFalse((self.root / "docs" / "product" / "prd.md").exists())

    def test_automatic_updates_can_be_switched_off_and_stay_off(self):
        _, data = self.post("/api/product/settings", {"auto_update": False})
        self.assertFalse(data["auto_update"])
        self.assertFalse(self.request("GET", "/api/product")[1]["auto_update"])
        self.assertTrue(self.post("/api/product/settings", {"auto_update": True})[1]["auto_update"])

    def test_history_shows_what_changed_and_any_version_can_be_restored(self):
        self.post("/api/product", {"section": "pitch", "body": "First idea"})
        self.post("/api/product", {"section": "pitch", "body": "Second idea"})
        _, data = self.request("GET", "/api/product")
        newest, oldest = data["history"][0], data["history"][1]
        _, v = self.request("GET", f"/api/product/history/{newest['id']}")
        self.assertIn("-First idea", v["diff"])
        self.assertIn("+Second idea", v["diff"])
        res, restored = self.post("/api/product/revert", {"id": oldest["id"]})
        self.assertEqual(res.status, 200)
        self.assertIn("First idea", ui.prd_doc.read_text(self.root))
        self.assertEqual(restored["history"][0]["source"], "revert")
        self.assertEqual(len(restored["history"]), 3)  # nothing was lost
        self.assertEqual(self.post("/api/product/revert", {"id": "ghost"})[0].status, 400)
        self.assertEqual(self.request("GET", "/api/product/history/ghost")[0].status, 400)

    def test_an_automatic_update_is_announced_in_state_until_dismissed_and_can_be_undone(self):
        self.post("/api/product", {"section": "pitch", "body": self.PITCH})
        doc = self.doc()
        changed = prd_mod.replace_section(doc.read(), "features", "- Rematch after any game")
        job = {"job_id": "j1", "title": "Add rematch", "type": "feature-plan"}
        out = prd_mod.run_update(doc, job, lambda prompt: json.dumps({"changed": True, "summary": "Added rematch", "markdown": changed}))
        self.assertEqual(out["status"], "updated")
        _, state = self.request("GET", "/api/state")
        self.assertEqual((state["product_notice"]["summary"], state["product_notice"]["job_title"]), ("Added rematch", "Add rematch"))
        _, data = self.request("GET", "/api/product")
        self.assertEqual((data["notice"]["id"], data["history"][0]["source"]), (state["product_notice"]["id"], "auto"))
        self.post("/api/product/revert", {"id": data["history"][1]["id"]})  # Undo
        self.assertNotIn("Rematch", ui.prd_doc.read_text(self.root))
        self.assertEqual(self.post("/api/product/dismiss", {})[1], {"ok": True})
        self.assertIsNone(self.request("GET", "/api/state")[1]["product_notice"])

    def test_a_model_list_change_is_in_state_until_dismissed(self):
        ids = {"value": ["a-model", "b-model"]}
        with patch("orchestrator.scripts.model_registry.usable_model_ids", side_effect=lambda: list(ids["value"])):
            self.assertIsNone(self.request("GET", "/api/state")[1]["models_notice"])  # the first look only records the list
            ids["value"] = ["b-model", "c-model"]
            note = self.request("GET", "/api/state")[1]["models_notice"]
            self.assertEqual((note["added"], note["removed"]), (["c-model"], ["a-model"]))
            self.assertEqual(self.request("GET", "/api/state")[1]["models_notice"]["id"], note["id"])
            self.assertEqual(self.post("/api/models/dismiss", {})[1], {"ok": True})
            self.assertIsNone(self.request("GET", "/api/state")[1]["models_notice"])

    def test_links_must_be_web_links(self):
        self.post("/api/product", {"section": "pitch", "body": self.PITCH})
        res, data = self.post("/api/product/reference", {"label": "Figma: home", "url": "https://figma.com/file/abc"})
        self.assertEqual(res.status, 200)
        self.assertIn("[Figma: home](https://figma.com/file/abc)", next(s for s in data["sections"] if s["id"] == "look")["body"])
        for bad in ("javascript:alert(1)", "/etc/passwd", ""):
            self.assertEqual(self.post("/api/product/reference", {"url": bad})[0].status, 400, bad)

    def test_a_design_is_saved_in_the_repo_listed_under_look_and_feel_and_shown_safely(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        res, data = self.raw_post("/api/product/design?name=Home%20sketch.png", png)
        self.assertEqual(res.status, 200, data)
        saved = [p.name for p in ui.prd_doc.asset_folder(self.root, "designs").iterdir()]
        self.assertEqual(len(saved), 1)
        self.assertIn(f"designs/{saved[0]}", next(s for s in data["sections"] if s["id"] == "look")["body"])
        res, body = self.raw_get(f"/api/product/design/{saved[0]}")
        self.assertEqual((res.status, res.getheader("Content-Type"), body), (200, "image/png", png))
        # Anything that is not a plain image is a download, never shown in the app's own origin.
        res, _ = self.raw_post("/api/product/design?name=page.html", b"<script>alert(1)</script>")
        html_name = next(p.name for p in ui.prd_doc.asset_folder(self.root, "designs").iterdir() if p.suffix == ".html")
        res, body = self.raw_get(f"/api/product/design/{html_name}")
        self.assertEqual(res.getheader("Content-Type"), "application/octet-stream")
        self.assertIn("attachment", res.getheader("Content-Disposition"))
        for name in ("..%2F..%2Fproject.json", "nope.png", "a%2Fb.png"):
            self.assertEqual(self.raw_get(f"/api/product/design/{name}")[0].status, 404, name)

    def test_design_uploads_refuse_logs_empty_files_and_a_missing_ui_header(self):
        self.assertEqual(self.raw_post("/api/product/design?name=out.log", b"text")[0].status, 400)
        self.assertEqual(self.raw_post("/api/product/design?name=a.png", b"")[0].status, 400)
        self.assertEqual(self.raw_post("/api/product/design?name=a.png", b"x", headers={})[0].status, 403)

    def test_there_is_no_help_me_endpoint_any_more(self):
        res, _ = self.post("/api/product/refine", {"mode": "propose", "instruction": "x"})
        self.assertEqual(res.status, 404)

    def test_a_slow_model_call_returns_at_once_and_is_followed_by_polling(self):
        # A quick tunnel closes any request held open for ~100 s, so the answer must not depend on one long request.
        release = threading.Event()
        before = prd_mod.template()

        def slow(self_, root, prompt, model="", timeout=150):
            release.wait(5)
            return json.dumps({"summary": "done", "markdown": prd_mod.replace_section(before, "pitch", "From the model")})

        with patch.object(ui.UIHandler, "_model_call", slow):
            started = time.time()
            res, data = self.post("/api/product/import", {"text": "my old prd"})
            self.assertEqual(res.status, 202)
            self.assertLess(time.time() - started, 2)  # it did not wait for the model
            _, running = self.request("GET", f"/api/product/task/{data['task']}")
            self.assertEqual(running, {"status": "running"})
            release.set()
            task = self.finish((res, data))
        self.assertEqual(task["status"], "done")
        self.assertIn("+From the model", task["result"]["diff"])

    def test_an_imported_document_is_summarised_into_the_fields_and_kept_whole(self):
        full = "# Big spec\n\n" + "Checkout rules: orders over $500 need a second approver. " * 30
        summary = prd_mod.replace_section(prd_mod.template(), "pitch", "A checkout tool with approvals")
        prompts = []

        def fake(self_, root, prompt, model="", timeout=150):
            prompts.append(prompt)
            return json.dumps({"summary": "- Pitch captured\n- Rules stay in the document", "markdown": summary})

        with patch.object(ui.UIHandler, "_model_call", fake):
            res, data = self.raw_post("/api/product/import?name=Big%20Spec.md", full.encode(), ctype="application/octet-stream")
            task = self.finish((res, data))
        self.assertEqual(task["status"], "done")
        self.assertIn("SHORT SUMMARY", prompts[0])
        self.assertEqual(task["result"]["attached"], ["Big Spec.md"])
        self.assertIn("(source/Big-Spec.md)", task["result"]["markdown"])
        self.assertEqual((ui.prd_doc.asset_folder(self.root, "source") / "Big-Spec.md").read_text(), full)
        # accepting the proposal saves the summary and the attachment together
        _, saved = self.post("/api/product", {"text": task["result"]["markdown"], "source": "import", "summary": "x"})
        self.assertEqual([i["target"] for i in saved["sources"]], ["source/Big-Spec.md"])
        self.assertEqual([s["body"] for s in saved["sections"] if s["id"] == "pitch"], ["A checkout tool with approvals"])
        res, body = self.raw_get("/api/product/source/Big-Spec.md")
        self.assertEqual((res.status, body.decode()), (200, full))
        self.assertIn("attachment", res.getheader("Content-Disposition"))
        self.assertEqual(self.raw_get("/api/product/source/..%2Fprd.md")[0].status, 404)

    def test_importing_a_second_document_keeps_the_first_attached(self):
        reply = lambda self_, root, prompt, model="", timeout=150: json.dumps({"summary": "- ok", "markdown": prd_mod.template()})
        with patch.object(ui.UIHandler, "_model_call", reply):
            for name in ("one.md", "two.md"):
                task = self.finish(self.raw_post(f"/api/product/import?name={name}", b"words " + name.encode()))
                self.post("/api/product", {"text": task["result"]["markdown"], "source": "import"})
        self.assertEqual([i["target"] for i in self.doc().overview()["sources"]], ["source/one.md", "source/two.md"])

    def test_a_reply_in_the_wrong_format_is_asked_for_again_once(self):
        calls = []

        def fake(self_, root, prompt, model="", timeout=150):
            calls.append(prompt)
            return "Sure! I wrote it to a file." if len(calls) == 1 else json.dumps({"summary": "ok", "markdown": prd_mod.replace_section(prd_mod.template(), "pitch", "Second try")})

        with patch.object(ui.UIHandler, "_model_call", fake):
            task = self.finish(self.post("/api/product/import", {"text": "my old prd"}))
        self.assertEqual(task["status"], "done")
        self.assertEqual(len(calls), 2)
        self.assertIn("FORMAT CORRECTION", calls[1])
        self.assertNotIn("FORMAT CORRECTION", calls[0])

    def test_a_model_that_keeps_getting_the_format_wrong_ends_in_a_clear_error_not_a_hang(self):
        with patch.object(ui.UIHandler, "_model_call", lambda self_, root, prompt, model="", timeout=150: "not json"):
            task = self.finish(self.post("/api/product/import", {"text": "my old prd"}))
        self.assertEqual(task["status"], "error")
        self.assertIn("expected form", task["error"])

    def test_a_model_that_cannot_run_reports_why(self):
        with patch.object(ui.UIHandler, "_model_call", side_effect=ui.UIError("No model is available.", 502)):
            task = self.finish(self.post("/api/product/import", {"text": "my old prd"}))
        self.assertEqual((task["status"], task["error"]), ("error", "No model is available."))

    def test_an_unknown_or_expired_task_says_so(self):
        res, data = self.request("GET", "/api/product/task/nope")
        self.assertEqual(res.status, 404)
        self.assertIn("Start it again", data["error"])

    def test_an_existing_project_can_be_read_and_drafted_without_saving_or_inventing_not_this(self):
        # The fixture project has files, so first make it a project with nothing to read.
        for child in list(self.root.iterdir()):
            if child.name != ".orchestrator" and child.name != ".git":
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        res, data = self.post("/api/product/draft", {})
        self.assertEqual(res.status, 400)
        self.assertIn("nothing in this project to read", data["error"])
        self.assertFalse(self.request("GET", "/api/product")[1]["can_draft"])
        (self.root / "README.md").write_text("# Word Duel\n\nA word game for two friends.")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "Add scoring"], cwd=self.root, check=True)
        self.assertTrue(self.request("GET", "/api/product")[1]["can_draft"])
        seen = []

        def fake(self_, root, prompt, model="", timeout=150):
            seen.append((prompt, timeout))
            return json.dumps({"summary": "Inferred from the README.", "markdown": prd_mod.replace_section(prd_mod.replace_section(
                prd_mod.template(), "pitch", "A word game for two friends."), "not", "- Not an IDE")})

        with patch.object(ui.UIHandler, "_model_call", fake):
            task = self.finish(self.post("/api/product/draft", {}))
        self.assertEqual(task["status"], "done", task)
        p = task["result"]
        self.assertIn("A word game for two friends.", seen[0][0])  # the README was read
        self.assertIn("Add scoring", seen[0][0])  # and the history
        self.assertGreaterEqual(seen[0][1], 240)  # reading a project takes a while
        self.assertIn("+A word game for two friends.", p["diff"])
        self.assertNotIn("Not an IDE", p["markdown"])  # guardrails are the person's
        self.assertIn("only you can say", p["summary"])
        self.assertFalse((self.root / "docs" / "product" / "prd.md").exists())  # nothing is saved until they accept

    def test_in_flight_draft_task_can_be_cancelled(self):
        (self.root / "README.md").write_text("# Word Duel\n\nA word game for two friends.")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=self.root, check=True)

        def slow_call(*a, **k):
            time.sleep(5)
            return "{}"

        with patch.object(ui.UIHandler, "_model_call", slow_call):
            res, data = self.post("/api/product/draft", {})
            self.assertEqual(res.status, 202)
            task_id = data["task"]

            # Cancel via DELETE with UI_HEADERS
            res_del, data_del = self.request("DELETE", f"/api/product/task/{task_id}", headers=UI_HEADERS)
            self.assertEqual(res_del.status, 200)
            self.assertEqual(data_del.get("status"), "canceled")

            # Polling task status returns canceled
            _, task = self.request("GET", f"/api/product/task/{task_id}")
            self.assertEqual(task["status"], "canceled")

            # POST /cancel route also works
            res_post, data_post = self.post(f"/api/product/task/{task_id}/cancel", {})
            self.assertEqual(res_post.status, 200)
            self.assertEqual(data_post.get("status"), "canceled")

    def test_reverse_engineering_endpoint_runs_rea_prompt(self):
        seen = []

        def fake(self_, root, prompt, model="", timeout=150):
            seen.append((prompt, timeout))
            return json.dumps({"summary": "Reconstructed from binary.", "markdown": prd_mod.replace_section(
                prd_mod.template(), "pitch", "Reverse-engineered application.")})

        with patch.object(ui.UIHandler, "_model_call", fake):
            task = self.finish(self.post("/api/product/reverse", {"target": "Sample target binary"}))
        self.assertEqual(task["status"], "done")
        self.assertIn("REA (Reverse Engineer Anything) MCP server", seen[0][0])
        self.assertIn("Sample target binary", seen[0][0])
        self.assertIn("+Reverse-engineered application.", task["result"]["diff"])

    def test_product_overview_returns_model_and_available_models(self):
        with patch("orchestrator.scripts.model_registry.runnable_here", return_value=True):  # every tool installed, whatever this machine has
            _, data = self.request("GET", "/api/product")
        self.assertEqual(data["model"], "auto")
        self.assertTrue(isinstance(data["available_models"], list))
        self.assertTrue(any(m["id"] == "claude-sonnet-4-6" for m in data["available_models"]))

    def test_switching_product_model_persists_and_updates_subsequent_reads(self):
        res, data = self.post("/api/product/model", {"model": "gemini-3.1-pro-preview"})
        self.assertEqual(res.status, 200)
        self.assertEqual(data, {"ok": True, "model": "gemini-3.1-pro-preview"})
        _, get_data = self.request("GET", "/api/product")
        self.assertEqual(get_data["model"], "gemini-3.1-pro-preview")
        self.assertNotIn("default_models", ui.read_settings(self.root))  # the job roles stay on Auto

        # Rejects empty or invalid model
        self.assertEqual(self.post("/api/product/model", {"model": ""})[0].status, 400)
        self.assertEqual(self.post("/api/product/model", {})[0].status, 400)

    def test_drafting_forwards_selected_model_to_model_call(self):
        (self.root / "README.md").write_text("# Word Duel\n\nA word game.")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=self.root, check=True)
        seen_models = []

        def fake_call(self_, root, prompt, model="", timeout=150):
            seen_models.append(model)
            return json.dumps({"summary": "Drafted", "markdown": prd_mod.template()})

        with patch.object(ui.UIHandler, "_model_call", fake_call):
            # 1. Draft with explicit model in body
            self.finish(self.post("/api/product/draft", {"model": "gpt-4o"}))
            self.assertEqual(seen_models[-1], "gpt-4o")

            # 2. Draft without model uses the persisted model
            self.post("/api/product/model", {"model": "claude-opus-4-8"})
            self.finish(self.post("/api/product/draft", {}))
            self.assertEqual(seen_models[-1], "claude-opus-4-8")

    def test_model_calls_get_an_empty_scratch_folder_never_the_project(self):
        calls = []
        real = ui.subprocess.run

        def fake(argv, *a, **k):
            if "job_chat_run.py" in " ".join(argv):
                scratch = Path(argv[argv.index("--cwd") + 1])
                calls.append((scratch, list(scratch.iterdir()), scratch.is_relative_to(self.root)))
                return subprocess.CompletedProcess(argv, 0, stdout="<<<ORCHESTRATOR-REPLY>>>\nhello", stderr="")
            return real(argv, *a, **k)

        handler = ui.UIHandler.__new__(ui.UIHandler)
        handler.server = self.server
        with patch.object(ui.subprocess, "run", side_effect=fake):
            self.assertEqual(handler._model_call(self.root, "hi").strip(), "hello")
        scratch, contents, inside = calls[0]
        self.assertEqual((contents, inside), ([], False))  # empty, and not inside the project
        self.assertFalse(scratch.exists())  # and cleaned up afterwards

    def test_importing_pasted_text_or_a_file_proposes_the_five_sections_and_saves_nothing(self):
        proposal = json.dumps({"summary": "Kept everything", "markdown": prd_mod.replace_section(prd_mod.template(), "pitch", "From my old PRD")})
        seen = []

        def fake(self_, root, prompt, model="", timeout=150):
            seen.append((prompt, timeout))
            return proposal

        with patch.object(ui.UIHandler, "_model_call", fake):
            p = self.finish(self.post("/api/product/import", {"text": "OLD PRD: a word game"}))["result"]
            self.assertEqual(p["summary"], "Kept everything")
            self.assertIn("OLD PRD: a word game", seen[0][0])
            self.assertIn("+From my old PRD", p["diff"])
            p = self.finish(self.raw_post("/api/product/import?name=prd.md", b"# My PRD\n\nA word game from a file"))["result"]
            self.assertIn("A word game from a file", seen[1][0])
        self.assertGreaterEqual(seen[0][1], 240)  # reading a long document takes a while
        self.assertFalse((self.root / "docs" / "product" / "prd.md").exists())

    def test_import_refuses_unsupported_files_empty_input_and_a_missing_ui_header(self):
        self.assertEqual(self.raw_post("/api/product/import?name=deck.pptx", b"x")[0].status, 400)
        self.assertEqual(self.post("/api/product/import", {"text": "   "})[0].status, 400)
        self.assertEqual(self.raw_post("/api/product/import?name=a.md", b"x", headers={})[0].status, 403)

    def test_an_older_projects_documents_become_the_prd_the_first_time_it_is_opened(self):
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "product-brief.md").write_text("# X\n\n## What it is\n\nA word game from the old brief.\n")
        _, data = self.request("GET", "/api/product")
        self.assertTrue(data["exists"])
        self.assertIn("A word game from the old brief.", next(s for s in data["sections"] if s["id"] == "pitch")["body"])
        self.assertEqual(data["history"][0]["source"], "migration")
        self.assertTrue((self.root / "docs" / "product-brief.md").exists())  # the old file stays

    def test_check_up_follows_what_is_written(self):
        def item():
            return next(i for i in self.request("GET", "/api/health")[1]["items"] if i["id"] == "prd")
        self.assertEqual((item()["status"], item()["route"]), ("todo", "#/product"))
        for section, body in (("pitch", self.PITCH), ("who", "Two friends"), ("features", "- Score a word")):
            self.post("/api/product", {"section": section, "body": body})
        self.assertEqual(item()["status"], "ok")
        self.post("/api/product/settings", {"auto_update": False})
        self.assertIn("Automatic updates are off", item()["detail"])


class DocsEndpointTests(ServerTestCase):
    """/api/docs: one place for the product requirements, every feature and job, and the project's own files."""

    def setUp(self):
        super().setUp()
        rt = self.root / ".orchestrator"
        (rt / "jobs" / "archive").mkdir(parents=True, exist_ok=True)
        ui.feature_store.create(rt, "Rematch", summary="Play again with the same person")
        live = {"job_id": "20261001-feature-7", "title": "Add rematch", "type": "feature-plan", "status": "review-needed", "feature": "rematch", "pr_number": 7, "issue_number": 7,
                "plan": {"summary": "Players can start another game", "tasks": [{"title": "Button", "acceptance_criteria": ["One tap"]}]}, "completed_task_indices": [0],
                "ai_modified_files": ["app/rematch.py"]}
        archived = {"job_id": "20260930-feature-5", "title": "Old finished job", "type": "feature-plan", "status": "completed", "feature": "rematch", "plan": {"summary": "Done long ago"}}
        (rt / "jobs" / "20261001-feature-7.json").write_text(json.dumps(live))
        (rt / "jobs" / "archive" / "20260930-feature-5.json").write_text(json.dumps(archived))
        (rt / "jobs" / "20261001-feature-7_task_1.json").write_text(json.dumps(live))  # the worker's scratch copy is not a job
        review = rt / "output" / "pr-7"
        review.mkdir(parents=True)
        (review / "review.md").write_text("Looks right to me. One nit about naming.")
        (self.root / "README.md").write_text("# Word Duel\n\nA game")
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "guide.md").write_text("# How to play\n\nTake turns.")
        (self.root / "secrets.md").write_text("TOKEN")

    def test_the_index_lists_product_features_jobs_including_finished_ones_and_files(self):
        _, d = self.request("GET", "/api/docs")
        self.assertEqual((d["product"]["exists"], d["product"]["total"]), (False, 6))
        self.assertEqual([(f["id"], f["jobs"], f["jobs_done"]) for f in d["features"]], [("rematch", 2, 1)])
        ids = [j["id"] for j in d["jobs"]]
        self.assertIn("20261001-feature-7", ids)
        self.assertIn("20260930-feature-5", ids)  # finished jobs are in the archive but still documented
        self.assertFalse([i for i in ids if "_task_" in i])
        archived = next(j for j in d["jobs"] if j["id"] == "20260930-feature-5")
        self.assertEqual((archived["archived"], archived["feature_name"], archived["blurb"]), (True, "Rematch", "Done long ago"))
        paths = [f["path"] for f in d["files"]]
        self.assertIn("README.md", paths)
        self.assertIn("docs/guide.md", paths)
        self.assertNotIn("secrets.md", paths)

    def test_the_product_requirements_show_when_written(self):
        self.request("POST", "/api/product", body={"section": "pitch", "body": "A quick word game for two friends."}, headers=UI_HEADERS)
        _, d = self.request("GET", "/api/docs")
        self.assertEqual((d["product"]["exists"], d["product"]["written"]), (True, 1))
        self.assertIn("quick word game", d["product"]["pitch"])

    def test_a_job_page_is_composed_from_the_job_its_review_and_its_feature(self):
        res, d = self.request("GET", "/api/docs/job/20261001-feature-7")
        self.assertEqual((res.status, d["title"]), (200, "Add rematch"))
        for needle in ("**Feature:** Rematch", "Players can start another game", "- [x] **Button**", "Done when: One tap", "`app/rematch.py`", "Looks right to me", "**Pull request:** #7"):
            self.assertIn(needle, d["markdown"], needle)
        _, old = self.request("GET", "/api/docs/job/20260930-feature-5")
        self.assertIn("Done long ago", old["markdown"])  # an archived job works too

    def test_a_feature_page_lists_every_job_that_went_into_it(self):
        _, d = self.request("GET", "/api/docs/feature/rematch")
        self.assertEqual(d["title"], "Rematch")
        for needle in ("Play again with the same person", "## Jobs (1 of 2 done)", "**Add rematch**", "**Old finished job**", "Done long ago"):
            self.assertIn(needle, d["markdown"], needle)

    def test_project_files_open_only_when_they_are_part_of_the_documentation(self):
        _, d = self.request("GET", "/api/docs/file?path=docs%2Fguide.md")
        self.assertEqual((d["title"], "Take turns." in d["markdown"]), ("How to play", True))
        for bad in ("secrets.md", "..%2Foutside.md", "%2Fetc%2Fpasswd", ".orchestrator%2Fjobs%2Fx.json", ""):
            self.assertEqual(self.request("GET", f"/api/docs/file?path={bad}")[0].status, 404, bad)

    def test_unknown_jobs_features_and_routes_are_404(self):
        for path in ("/api/docs/job/nope", "/api/docs/feature/nope", "/api/docs/job/..%2F..%2Fproject", "/api/docs/whatever"):
            self.assertEqual(self.request("GET", path)[0].status, 404, path)

    def test_the_export_is_one_document_with_everything_in_it(self):
        self.request("POST", "/api/product", body={"section": "pitch", "body": "A quick word game."}, headers=UI_HEADERS)
        _, d = self.request("GET", "/api/docs/export")
        md = d["markdown"]
        self.assertTrue(d["name"].endswith("-documentation.md"))
        for needle in ("project documentation", "A quick word game.", "Rematch", "Add rematch", "Old finished job", "File: `README.md`", "Take turns.", "Looks right to me"):
            self.assertIn(needle, md, needle)
        self.assertNotIn("TOKEN", md)
        self.assertEqual([l for l in md.splitlines() if l.startswith("# ")], [md.splitlines()[0]])  # one top-level title

    def test_documentation_is_read_only_and_needs_a_session(self):
        self.assertEqual(self.request("GET", "/api/docs", auth=False)[0].status, 401)
        self.assertIn(self.request("POST", "/api/docs", body={}, headers=UI_HEADERS)[0].status, (404, 405))


class PipelineTests(ServerTestCase):
    def test_job_detail_does_not_invent_pipeline_models(self):
        res, data = self.request("GET", "/api/jobs/20260922-bug-1")
        self.assertEqual(data["pipeline"], {"planner": None, "builder": None, "reviewer": None})


class FeatureEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def test_create_assign_and_roll_up(self):
        res, data = self.post("/api/features", {"name": "Lobby", "paths": "Sources/Lobby/"})
        self.assertEqual(res.status, 200)
        self.assertEqual(data["features"][0]["id"], "lobby")
        self.assertEqual(data["unassigned"], [self.JOB])
        res, _ = self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        self.assertEqual(res.status, 200)
        res, data = self.request("GET", "/api/features")
        feature = data["features"][0]
        self.assertEqual((feature["status"], feature["jobs_total"], feature["job_ids"]), ("in-progress", 1, [self.JOB]))
        self.assertEqual(data["unassigned"], [])
        res, jobs = self.request("GET", "/api/jobs")
        self.assertEqual(jobs["jobs"][0]["feature"], "lobby")
        self.assertEqual(jobs["jobs"][0]["feature_name"], "Lobby")
        _, detail = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual(detail["summary"]["feature"], "lobby")
        self.assertEqual(detail["summary"]["feature_name"], "Lobby")
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("featureChip(s, featureName)", app)

    def test_assigning_to_an_unknown_feature_fails_and_unassign_works(self):
        res, _ = self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "nope"})
        self.assertEqual(res.status, 404)
        self.post("/api/features", {"name": "Lobby"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": ""})
        _, jobs = self.request("GET", "/api/jobs")
        self.assertIsNone(jobs["jobs"][0]["feature"])

    def test_complete_then_new_work_reopens(self):
        self.post("/api/features", {"name": "Lobby"})
        _, data = self.post("/api/features/lobby", {"status": "complete"})
        self.assertEqual(data["features"][0]["status"], "complete")
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        _, data = self.request("GET", "/api/features")
        self.assertEqual((data["features"][0]["status"], data["features"][0]["reopened"]), ("in-progress", True))

    def test_overlapping_feature_paths_are_reported(self):
        self.post("/api/features", {"name": "Lobby", "paths": "Sources/Lobby/"})
        _, data = self.post("/api/features", {"name": "Seats", "paths": "Sources/Lobby/Seat.swift"})
        self.assertEqual(data["overlaps"][0]["features"], ["lobby", "seats"])

    def test_delete_unassigns_its_jobs(self):
        self.post("/api/features", {"name": "Lobby"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        res, data = self.request("DELETE", "/api/features/lobby", headers=UI_HEADERS)
        self.assertEqual((res.status, data["features"]), (200, []))
        _, jobs = self.request("GET", "/api/jobs")
        self.assertIsNone(jobs["jobs"][0]["feature"])

    def test_dependencies_through_the_api(self):
        self.post("/api/features", {"name": "Auth"})
        _, data = self.post("/api/features", {"name": "Lobby", "depends_on": ["auth"]})
        lobby = next(f for f in data["features"] if f["id"] == "lobby")
        self.assertEqual((lobby["layer"], lobby["waiting_on"]), (1, ["auth"]))
        res, err = self.post("/api/features/auth", {"depends_on": ["lobby"]})
        self.assertEqual(res.status, 400)
        self.assertIn("circle", err["error"])

    def test_finished_jobs_still_count_toward_their_feature(self):
        archive = self.root / ".orchestrator" / "jobs" / "archive"
        archive.mkdir()
        (archive / "20260901-feature-9.json").write_text(json.dumps(
            {"title": "Shipped", "type": "feature", "status": "completed", "feature": "lobby"}))
        (archive / "20260901-feature-8.json").write_text(json.dumps(
            {"title": "Thrown away", "type": "feature", "status": "discarded", "feature": "lobby"}))
        self.post("/api/features", {"name": "Lobby"})
        self.post(f"/api/jobs/{self.JOB}/settings", {"feature": "lobby"})
        _, data = self.request("GET", "/api/features")
        lobby = data["features"][0]
        self.assertEqual((lobby["jobs_total"], lobby["jobs_done"]), (2, 1))
        self.assertEqual([j["id"] for j in data["archived_jobs"]], ["20260901-feature-9"])

    def test_validation_and_ui_header(self):
        res, _ = self.post("/api/features", {"name": " "})
        self.assertEqual(res.status, 400)
        res, _ = self.post("/api/features/missing", {"status": "complete"})
        self.assertEqual(res.status, 404)
        res, _ = self.request("POST", "/api/features", body={"name": "x"}, headers={"Content-Type": "application/json"})
        self.assertIn(res.status, (400, 403))


class RunResultSessionTests(unittest.TestCase):
    """A finished run carries what it found, read from its output, so the page can say more than "exit 0"."""

    def finish(self, action, code, stop=False):
        sessions = ui.SessionManager()
        with tempfile.TemporaryDirectory() as tmp:
            session = sessions.start(action, "Run", [sys.executable, "-u", "-c", code], Path(tmp), dict(os.environ), None)
            if stop:
                time.sleep(0.3)
                session.stop()
            for _ in range(200):
                if not session.running:
                    break
                time.sleep(0.05)
            self.assertFalse(session.running)
            return session

    def test_a_fleet_sync_says_what_it_synced(self):
        code = ("print(\"Local state: branch='main', hash='5fe39fa0123456', dirty=False\")\n"
                "print('--- Machine: local (Local) ---')\nprint('      - Skipping synchronization for local machine.')\n"
                "print('Fleet Synchronization Summary:')\nprint('  local          : \u2705 OK')")
        result = self.finish("sync_fleet", code).summary()["result"]
        self.assertEqual(result["headline"], "No other machines to sync")
        self.assertIn("local: this computer, nothing to sync", result["details"])

    def test_a_planning_run_names_the_job_it_made(self):
        sessions = ui.SessionManager()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui.jobs_dir(root).mkdir(parents=True)
            (ui.jobs_dir(root) / "j-1.json").write_text(json.dumps({"title": "Nokia-style presentation", "status": "planned"}))
            code = "import time; time.sleep(0.4); print('- Created issue: #3'); print('[3/3] Skipping dispatch (--no-dispatch).')"
            session = sessions.start("plan_epic", "Plan epic", [sys.executable, "-u", "-c", code], root, dict(os.environ), None)
            session.result_job = "j-1"  # what the watcher records once the job file appears
            for _ in range(200):
                if not session.running:
                    break
                time.sleep(0.05)
            result = session.summary()["result"]
        self.assertEqual(result["headline"], "Plan ready to review")
        self.assertEqual(result["details"][0], "Job: Nokia-style presentation")

    def test_a_failed_run_leads_with_its_error_and_a_stopped_one_says_nothing(self):
        failed = self.finish("git_pull", "import sys; print('\u274c Error: branches have diverged'); sys.exit(1)").summary()
        self.assertEqual((failed["exit_code"], failed["result"]["headline"], failed["result"]["tone"]), (1, "branches have diverged", "bad"))
        stopped = self.finish("git_pull", "import time; print('working'); time.sleep(30)", stop=True).summary()
        self.assertTrue(stopped["stopped"])
        self.assertTrue(stopped["result"]["partial"])
        self.assertEqual(stopped["result"]["tone"], "attention")

    def test_the_run_page_shows_the_result_instead_of_a_bare_exit_code(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        status = app[app.index("function runStatus("):app.index("function wireKeychainUnlock(")]
        for needle in ("run-status-result", "r.result?.headline", '"Completed (exit 0)"'):  # the last is still the fallback when the output says nothing
            self.assertTrue(needle in status, needle)
        self.assertTrue("r.error_summary, r.last_line, r.result" in app, "a late result redraws the container")
        self.assertTrue("r.result.headline" in app[app.index("function runItem("):][:700], "and the Activity list says it too")


class PlanEpicRunPageTests(unittest.TestCase):
    def test_after_planning_an_epic_the_run_page_leads_to_the_plan_not_the_job_planning_replaced(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        status = app[app.index("function runStatus("):app.index("function wireKeychainUnlock(")]
        self.assertIn('r.action === "plan_epic" && r.result_job ? `<a class="btn small primary" href="#/jobs/${encodeURIComponent(r.result_job)}">Review plan</a>`', status)
        self.assertIn('r.action === "plan_epic" ? "Plan ready to review"', status)  # not the last step's "Skipping dispatch"
        self.assertEqual(status.count("planMade(r) && target"), 1)  # a stopped run that made its job offers the plan, not Resume
        self.assertIn('const replaced = state.runs.find((r) => r.replaced_job === id);', app)  # the waiting job's page follows

    def test_planning_that_made_its_job_offers_no_rerun(self):
        script = """
const code = require('fs').readFileSync(process.argv[1], 'utf8'), assert = require('assert');
const grab = (n) => code.slice(code.indexOf('function ' + n + '('), code.indexOf('\\n}', code.indexOf('function ' + n + '(')) + 2);
globalThis.esc = (s) => s; globalThis.act = (a) => `data-action="${a}"`;
globalThis.current = {page: 'run'}; globalThis.stoppingRuns = new Set(); globalThis.state = {};
eval(grab('planMade') + grab('splitJobTitle') + grab('runHeader'));
const run = (extra) => runHeader({id: 'r1', action: 'plan_epic', running: false, job: 'job-9', title: 'Plan epic', ...extra}).actions;
assert(!run({exit_code: 0, result_job: 'job-9'}).includes('data-action="plan_epic"'));
assert(!run({exit_code: 0}).includes('data-action="plan_epic"'), 'a saved run has no result_job');
assert(!run({exit_code: 1, result_job: 'job-9'}).includes('data-action="plan_epic"'));
assert(!run({exit_code: 1}).includes('data-action="plan_epic"'), 'a run of a job offers no generic rerun: the job says how to plan again');
const alone = runHeader({id: 'r2', action: 'plan_epic', running: false, exit_code: 1, title: 'Plan epic'}).actions;
assert(alone.includes('data-action="plan_epic"'), 'planning that belongs to no job and made nothing can be run again');
"""
        result = subprocess.run(["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_planning_only_does_not_promise_a_branch(self):
        script = (PACKAGE_ROOT / "orchestrator" / "scripts" / "new_job.py").read_text()
        self.assertIn("No branch is created while planning; one is made when the job starts building.", script)
        self.assertIn('if args.no_dispatch:', script[script.index('elif branch_mode == "new":'):][:300])


class HomeScreenGuideTests(unittest.TestCase):
    MODULE = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "home-screen.js"
    IPHONE_SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1"

    def guide(self, user_agent, platform="iPhone", touch=5):
        script = "const h = require(process.argv[1]); process.stdout.write(JSON.stringify(h.guide(JSON.parse(process.argv[2]))));"
        nav = {"userAgent": user_agent, "platform": platform, "maxTouchPoints": touch}
        result = subprocess.run(["node", "-e", script, str(self.MODULE), json.dumps(nav)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_iphone_safari_points_at_the_bottom_toolbar(self):
        g = self.guide(self.IPHONE_SAFARI)
        self.assertEqual(g["title"], "Add Orchestrator to your Home Screen")
        self.assertIn("iPhone only allows alerts", g["intro"])
        self.assertIn("toolbar at the bottom", g["steps"][0])
        self.assertEqual(g["note"], "")

    def test_ipad_reports_itself_as_a_mac_and_gets_the_top_toolbar(self):
        g = self.guide("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15", "MacIntel", 5)
        self.assertIn("iPad only allows alerts", g["intro"])
        self.assertIn("toolbar at the top of the screen, beside the address bar", g["steps"][0])

    def test_a_real_mac_gets_no_guide(self):
        self.assertIsNone(self.guide("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/17.2 Safari/605.1.15", "MacIntel", 0))
        self.assertIsNone(self.guide("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36", "Linux armv8l", 5))

    def test_other_browsers_say_where_their_own_controls_are(self):
        chrome = self.guide("Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 CriOS/120.0 Mobile/15E148 Safari/604.1")
        self.assertIn("right end of the address bar", chrome["steps"][0])
        firefox = self.guide("Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 FxiOS/121.0 Mobile/15E148 Safari/605.1.15")
        self.assertIn("**⋯** menu in Firefox", firefox["steps"][0])
        self.assertIn("open this page in Safari", firefox["steps"][0])
        self.assertNotIn("In Safari", " ".join(chrome["steps"]))

    def test_an_in_app_browser_is_told_to_open_safari_first(self):
        g = self.guide("Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Instagram 320.0")
        self.assertEqual(g["title"], "Open Orchestrator in Safari first")
        self.assertIn("**Open in Safari**", g["steps"][0])
        self.assertIn("toolbar at the bottom", g["steps"][1])

    def test_an_ios_too_old_for_web_push_is_told_to_update(self):
        g = self.guide("Mozilla/5.0 (iPhone; CPU iPhone OS 15_7 like Mac OS X) AppleWebKit/605.1.15 Version/15.6 Mobile/15E148 Safari/604.1")
        self.assertIn("16.4 or newer", g["note"])
        self.assertIn("15.7", g["note"])
        self.assertEqual(self.guide(self.IPHONE_SAFARI.replace("17_2", "16_4"))["note"], "")  # 16.4 is the first that works

    def test_the_app_renders_the_guide_from_the_module(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        self.assertIn('src="home-screen.js"', (static / "index.html").read_text())
        app = (static / "app.js").read_text()
        body = app[app.index("function showHomeScreenGuide()"):][:900]
        self.assertIn("HomeScreen.guide(navigator)", body)
        self.assertNotIn("In Safari, tap", body)  # no fixed iPhone-Safari wording left


class NotificationLogicTests(unittest.TestCase):
    def events(self, prev, nxt):
        module = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "notifications.js"
        script = "const n = require(process.argv[1]); const [p, x] = JSON.parse(process.argv[2]); process.stdout.write(JSON.stringify(n.events(p, x)));"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", script, str(module), json.dumps([prev, nxt])], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_first_poll_is_silent(self):
        self.assertEqual(self.events(None, [{"id": "r1", "running": False, "exit_code": 0}]), [])

    def test_finished_run_notifies_done_and_links_to_the_job(self):
        out = self.events([{"id": "r1", "running": True, "title": "Build", "job": "j1"}],
                          [{"id": "r1", "running": False, "exit_code": 0, "title": "Build", "job": "j1"}])
        self.assertEqual([(e["kind"], e["hash"]) for e in out], [("done", "#/jobs/j1")])

    def test_failed_run_notifies_a_problem(self):
        out = self.events([{"id": "r1", "running": True, "title": "Test"}],
                          [{"id": "r1", "running": False, "exit_code": 2, "title": "Test"}])
        self.assertEqual(out[0]["kind"], "problem")
        self.assertIn("exit 2", out[0]["body"])
        self.assertEqual(out[0]["hash"], "#/runs/r1")

    def test_waiting_runs_are_announced_through_the_inbox_not_the_run_list(self):
        running = {"id": "r1", "running": True, "waiting": False, "title": "Plan"}
        self.assertEqual(self.events([running], [{**running, "waiting": True}]), [])

    def inbox_events(self, prev, nxt):
        module = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "notifications.js"
        script = "const n = require(process.argv[1]); const [p, x] = JSON.parse(process.argv[2]); process.stdout.write(JSON.stringify(n.inboxEvents(p, x)));"
        result = subprocess.run(["node", "--require", HTML_JS, "-e", script, str(module), json.dumps([prev, nxt])], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_new_inbox_items_notify_once_and_first_poll_is_silent(self):
        a = {"id": "job:a", "title": "Login", "label": "Question for you", "reason": "Which provider?", "hash": "#/jobs/a"}
        b = {"id": "job:b", "title": "Chat", "label": "Tests failing", "reason": "Run a fix", "hash": "#/jobs/b"}
        self.assertEqual(self.inbox_events(None, [a]), [])
        out = self.inbox_events([a], [a, b])
        self.assertEqual([(e["title"], e["body"], e["hash"]) for e in out], [("Tests failing", "Chat: Run a fix", "#/jobs/b")])
        self.assertEqual(self.inbox_events([a, b], [a, b]), [])
        self.assertEqual(self.inbox_events([a, b], [a]), [])

    def test_unchanged_and_unknown_runs_are_silent(self):
        run = {"id": "r1", "running": True, "waiting": False}
        self.assertEqual(self.events([run], [run, {"id": "new", "running": False, "exit_code": 0}]), [])


class JobDetailPrinciplesTests(unittest.TestCase):
    """Job detail keeps one primary action and no terminal-style leftovers."""

    @classmethod
    def setUpClass(cls):
        cls.source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        start = cls.source.index("pages.job = async")
        cls.job_page = cls.source[start:cls.source.index("const JOB_TYPE_INFO", start)]

    def test_sign_in_action_initializes_problem_before_reading_it(self):
        # Execute the real declarations in page order, including the no-problem case.
        declarations = re.findall(
            r"  const (?:problem =[^\n]+|signIn =[^\n]+|signInAction =.*?;)",
            self.job_page, re.S,
        )
        self.assertEqual(len(declarations), 3)
        script = """
const assert = require('assert');
const activeRun = null;
const s = {state: {next: {action: 'debug'}}};
const esc = String;
const act = () => '';
for (const issue of [null, {sign_in: {provider: 'claude', name: 'Claude'}}]) {
  const data = {problem: issue};
  const action = (() => {
""" + "\n".join(declarations) + """
    return signInAction;
  })();
  assert.equal(action.includes('Sign in to Claude'), Boolean(issue));
}
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_job_page_renders_without_temporal_dead_zone_errors(self):
        script = r"""
const fs = require('fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
const current = { page: 'job', args: ['x'] };
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
const activityView = RunProgressView;
const runConnected = () => true;
const presentingRun = r => r;

require(process.argv[2]);
const esc = Html.escape, pages = {};
const state = { project: { dirty_files: 0, languages: [] }, you: { role: 'owner' }, runs: [] };
const SIDE_RUNS = new Set(['export_job', 'web_preview', 'dev_preview']);
const act = () => '';
const ago = () => 'just now';
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const clamped = t => esc(t);
const matchMedia = () => ({ matches: false });
const formatJobTests = () => '';
const jiraChip = () => '';
const featureChip = () => '';
const splitJobTitle = title => ({ title });
const jobPill = () => '';
const runPill = () => '';
const runItem = () => '';
const phaseProgressBarHtml = () => '';
const jobHeaderActions = () => '';
const jobLinkChips = () => [];
const jobSettingsHtml = () => '', builderNotesHtml = () => '';
const jobRunsCard = () => '';
const jobChangeSummary = () => '';
const overlapAdviceHtml = () => '';
const wholeJobPlacementHtml = () => '';
const partsSectionHtml = () => '';
const intakeRouteHtml = () => '';
const unplacedPartsHtml = () => '';
const partOfText = () => '';
const wipRestoreNote = () => '';
const strandedNote = () => '';
const backupNote = () => '';
const jobDocsOutlineHtml = () => '';
const uxReviewCard = () => '';
const outputPicturesCard = () => '';
const jobPlanNotes = () => '', jobAssumptionsHtml = () => '', workOrderHtml = () => '', jobPreviewOf = () => null, jobPreviewHtml = () => '';
const jobStartBlockers = () => '', stopsStart = (b) => b;
const testCaseSummaryHtml = () => '';
const testCaseRowsHtml = () => '';
const clarificationQuestionsHtml = () => '';
const jobStatusBanner = () => '';
const autoresponseNote = () => '';
const jobReferencesHtml = () => '';
const requirementsHtml = () => '', startNeeds = () => null, startNeedsActionsHtml = () => '';
const computersHtml = () => '', movedHereHtml = () => '';
const clarificationThread = () => '';
const runningMark = '';
const Markdown = { render: t => esc(t) };
const status = 'review-needed';
async function api(path) {
  if (path.startsWith('jobs/')) {
    return {
      summary: { id: 'j1', title: 'Quick change', status: 'review-needed', type: 'quick', state: { label: 'Ready to merge', group: 'needs_you', next: { action: 'merge', label: 'Merge' } } },
      job: { job_id: 'j1', title: 'Quick change', status: 'review-needed', base_branch: 'main', plan: { summary: 'Did the thing', tasks: [] } },
      outputs: [], runs: [], docs: [], changes: { files: ['a.swift'], base: 'main' }, links: [],
      test_summary: {}, pipeline: {}, tasks: [], completed_tasks: [],
    };
  }
  if (path === 'ai/abilities') return { highlights: [] };
  if (path === 'visual-checks') return { checks: [] };
  if (path === 'docs') return { features: [], jobs: [] };
  return {};
}
const block = source.slice(source.indexOf('let aiAbilities ='), source.indexOf('const JOB_TYPE_INFO'));
eval(block);
pages.job(['j1', 'plan']).then((plan) => pages.job(['j1']).then((res) => [plan.html, res])).then(([planHtml, res]) => {
  if (!planHtml.includes('Did the thing')) throw new Error('Missing plan summary');
  if (!planHtml.includes('<p class="plan-objective">Did the thing</p>') || res.html.includes('Did the thing')) throw new Error('The objective should appear only in the Plan');
  if (!res.html.includes('job-hero tone-done')) throw new Error('Merge status container should be green (tone-done)');
  if (!res.html.includes('id="job-steer" data-mode="iterate"') || !res.html.includes('>Request changes</button>')) throw new Error('Ready to merge should offer the Tell-the-AI box as Request changes');
  if (res.html.includes('>Progress<')) throw new Error('Redundant Progress card should be omitted during review without tasks');
}).catch(err => { console.error(err); process.exit(1); });
"""
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"),
             str(PACKAGE_ROOT / "orchestrator" / "web" / "static" / "html.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_job_after_hook_handles_absent_optional_forms(self):
        match = re.search(r"    after: \(\) => \{\n(.*?)\n    \},\n  \};\n\};", self.job_page, re.S)
        self.assertIsNotNone(match)
        script = """
const hydrateAuthImages = () => {};
const wireImagePreviews = () => {}, wireJobPreview = () => {}, jobPreview = null;
const view = { querySelector: () => null, querySelectorAll: () => [] };
const $ = () => null;
const diskBlocked = false, asRemote = false, section = "", steerNext = "", s = { id: "j1", state: {} }, next = null, activeRun = null, job = {}, state = {}, routeToken = 0;
const mountOptionalQuestion = () => {};
const HANDOFF_RUNS = new Set(["resume", "execute", "schedule", "debug"]);
const after = () => {
""" + match.group(1) + """
};
after();
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_hotkey_labels_or_terminal_hints(self):
        self.assertNotIn("data-key=", self.job_page)
        self.assertNotIn("Press '", self.job_page)
        self.assertNotIn("└─", self.job_page)

    def test_no_action_tile_grid(self):
        self.assertNotIn("action-tile", self.job_page)

    def test_references_are_one_list_with_one_way_to_add(self):
        self.assertNotIn("Linked tickets, errors", self.source)  # no by-source junk drawer
        self.assertIn('class="ticket-chip"', self.job_page)  # the ticket is in the header
        self.assertEqual(self.job_page.count("jobReferencesHtml(s.id, data.references"), 1)  # everything attached is one list, empty or not
        self.assertNotIn('act("link_logs"', self.source)  # attaching never starts a fix run
        self.assertNotIn('act("attach_mockup"', self.source)
        self.assertNotIn("attachToJob", self.source)
        start = self.source.index("// ---- References:")
        dialog = self.source[start:self.source.index("// ---------------------------------------------------------------- start a new project", start)]
        self.assertNotIn("What is it?", dialog)  # what it is gets worked out
        self.assertNotIn("runAction", dialog)
        self.assertEqual(self.source.count("await pickReferences("), 5)  # a new job, an existing one, the project, Replace, and Choose on this computer: one dialog

    def test_a_plan_waiting_for_approval_is_shown_under_the_decision(self):
        self.assertIn('id="plan-section"', self.source)
        self.assertIn('const planHere = reviewingPlan ||', self.job_page)
        self.assertIn('${planHere ? planCardHtml : ""}', self.job_page)
        self.assertIn("&& !s.question && !activeRun", self.job_page)
        self.assertIn('data-scroll-to="#plan-section">the plan below</button>', self.job_page)
        self.assertIn("!ctx.planShown &&", self.source)  # no second Revise plan in More while the card offers it
        self.assertNotIn('fold("Tasks"', self.job_page)

    def test_the_approval_card_is_one_decision_with_the_detail_a_tap_away(self):
        start = self.job_page.index("const approveBtn =")
        card = self.job_page[start:self.job_page.index("const architectConcerns", start)]
        self.assertIn("${planBriefHtml}", card)
        self.assertIn('class="plan-size"', card)  # tasks, files and how big
        self.assertIn('<details class="fold task-card"', self.job_page)  # description, done-when and files fold away
        # a plan past the budget leads with splitting it; approving it anyway is the quiet option
        self.assertIn('act("splinter_job", { job: s.id })', card)
        self.assertIn("${next.label} anyway", self.job_page)
        self.assertIn("Too big for one job", card)
        # the layered-plan warning is one line in the card while approving, not a second card above it
        self.assertIn("&& !reviewingPlan ? `<section", self.job_page)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_the_files_of_a_job_come_from_its_diff(self):
        start = self.source.index("function changedFiles(")
        script = self.source[start:self.source.index("function askHtml(", start)] + r"""
const assert = require('node:assert/strict');
const touched = ['.build/x', 'app/ui/Tests/A.swift', 'gone.txt'];
let r = changedFiles({ files: touched, diffstat: '.../ui/Tests/A.swift | 2 ++\n logo.png | Bin 0 -> 12 bytes\n src/{old => new}/b.js | 1 -\n x.md => y.md | 0\n 4 files changed, 2 insertions(+)', summary_line: '6 files changed', local_files: ['logo.png', 'draft.txt'] });
assert.deepEqual(r, { files: ['app/ui/Tests/A.swift', 'logo.png', 'src/new/b.js', 'y.md', 'draft.txt'], checked: true, total: 6 });
assert.deepEqual(changedFiles({ files: touched }), { files: touched, checked: false, total: 3 });   // no diff: only what was touched, and said so
assert.deepEqual(changedFiles({ files: [], diffstat: '.../far/B.swift | 1 +' }).files, ['.../far/B.swift']);
assert.deepEqual(changedFiles(null), { files: [], checked: false, total: 0 });
const diff = 'diff --git a/x b/x\n+1\ndiff --git a/p/far/B.swift b/p/far/B.swift\n+2\n';
assert.equal(diffOf(diff, '.../far/B.swift'), 'diff --git a/p/far/B.swift b/p/far/B.swift\n+2\n');
assert.equal(diffOf(diff, '.../none'), '');
"""
        subprocess.run(["node", "-e", script], check=True)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_ready_to_merge_shows_changes_summary_and_built_progress_when_no_tasks(self):
        start = self.source.index("function jobChangeSummary(")
        end = self.source.index("\n// Compact table of contents", start)
        fn = self.source[start:end]
        script = f"""
const esc = (s) => String(s ?? '');
{fn}
const fromHyp = jobChangeSummary([], {{ hypothesis: 'Updated vegetation rendering shader.' }});
const fromDoc = jobChangeSummary([{{ name: 'builder_summary.md', text: '# Summary\\n\\n- Added instanced grass shader and LOD culling.' }}], {{}});
const prose = 'Added gust-frequency modulation and per-tree position hash to TreeWind.shader (both ForwardLit and ShadowCaster passes) for natural, non-synchronized canopy sway. Exposed GustFrequency as a public field on TreeWind.cs and pushed it to the GPU via MaterialPropertyBlock. Added ZoneFoliagePlacement.SlopeAttenuation — a Clamp-based ramp from 0.7 normalY — for density falloff on steep terrain. Added Shape field to GrassPatch and wired it through BuildPatches and Update so each patch selects the correct billboard mesh from defs[0].Shape rather than hardcoding zero.';
const bullets = jobChangeSummaryBullets(prose);
const html = jobChangeSummaryHtml(prose);
console.log(JSON.stringify({{ fromHyp, fromDoc, bullets, html }}));
"""
        out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out["fromHyp"], "Updated vegetation rendering shader.")
        self.assertEqual(out["fromDoc"], "Added instanced grass shader and LOD culling.")
        self.assertEqual(len(out["bullets"]), 4)
        self.assertIn("TreeWind.shader", out["bullets"][0])
        self.assertNotIn("ForwardLit and ShadowCaster", out["bullets"][0])
        self.assertIn("ZoneFoliagePlacement.SlopeAttenuation", out["bullets"][2])
        self.assertNotIn("rather than hardcoding zero", out["bullets"][3])
        self.assertIn('<ul class="change-summary-list">', out["html"])
        self.assertIn("${reviewContextHtml}", self.job_page)
        # what the builder says it did is its own word, folded under the files; the status box keeps only the file count and PR link
        self.assertIn("What the AI says it did", self.job_page)
        self.assertIn("jobChangeSummaryHtml(changeSummaryFull)", self.job_page)
        self.assertNotIn('<p class="job-hero-reason muted">${esc(changeSummary', self.job_page)
        self.assertIn('activityView.toneFor(heroActivity) || s.state.tone || "neutral"', self.job_page)
        self.assertIn('const showTaskBar = tasksTotal > 0 && currentPhase === "build" && tasksDone > 0;', self.job_page)
        self.assertNotIn('<h2>Progress</h2>', self.job_page)  # the stepper and hero carry status; no separate card
        self.assertNotIn('<h2>Finalize</h2>', self.job_page)  # the hero holds the merge decision; Finalize links to it
        self.assertIn('"#document-section", "#job-hero"]', self.job_page)
        # One "Tell the AI what to change" box in the status box; ready to merge, it sends a change request through the fix
        # loop on the same branch. The old separate buttons and menu items are gone while it shows.
        app_js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('runAction("refine", { job: s.id, feedback: text }, { button: submitBtn });', app_js)
        self.assertIn('mode: "iterate", button: "Request changes"', self.job_page)
        self.assertNotIn("Keep iterating", app_js)
        self.assertIn("starts with `CHANGE REQUEST:`", (PACKAGE_ROOT / "orchestrator" / "prompts" / "debug_agent.md").read_text())
        # A Quick change can show its scope without empty task rows.
        self.assertIn('const quickNoPlan = job.type === "quick-fix" && !tasksTotal;', self.job_page)
        self.assertIn('const hasTasksBlock = Boolean(tasksTotal || (canEditPlan && !quickNoPlan));', self.job_page)

    def test_job_changes_offers_downloadable_full_patch_diff(self):
        self.assertIn('id="download-job-diff"', self.job_page)
        self.assertIn("jobs/${encodeURIComponent(id)}/diff?full=1", self.job_page)
        from orchestrator.web import server as srv
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "app.swift").write_text("let a = 1\n", encoding="utf-8")
            (root / ".orchestrator").mkdir()
            (root / ".orchestrator" / "state.json").write_text("{}\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "ai/job-1"], cwd=root, check=True, capture_output=True)
            (root / "app.swift").write_text("let a = 2\n", encoding="utf-8")
            (root / ".orchestrator" / "state.json").write_text('{"x":1}\n', encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "work"], cwd=root, check=True, capture_output=True)
            out = srv.job_full_diff(root, {"branch": "ai/job-1", "base_branch": "main"}, "job-1")
            self.assertEqual(out["name"], "job-1.patch")
            self.assertIn("+let a = 2", out["diff"])
            self.assertNotIn("state.json", out["diff"])

    def test_the_epics_page_keeps_technique_and_break_down_again_under_advanced_options(self):
        start = self.source.index("const breakdownCard = () =>")
        card = self.source[start:self.source.index("const jiraCard", start)]
        advanced = card[card.index('<details class="fold"><summary>Advanced options</summary>'):]
        self.assertIn("techniqueSelect(technique)", advanced)
        self.assertIn(">Break down again</button>", advanced)
        self.assertNotIn("techniqueSelect(technique)", card[:card.index("<details")])  # not beside the first button
        self.assertEqual(card.count('id="epic-break"'), 2)  # first run, or later: never both at once (see the ov.epics.length switch)

    def test_each_secondary_action_appears_once(self):
        for action in ("revise", "select_models", "ask_ai", "link_logs", "attach_mockup", "discard_job"):
            self.assertLessEqual(self.source.count(f'act("{action}", j)') + self.job_page.count(f'data-action="{action}"'), 1, action)

    def test_debug_layout_toggles_removed(self):
        self.assertNotIn("orchestrator_home_version", self.source)
        self.assertNotIn("(debug)", self.source)

    def test_job_hero_proportions_and_standardized_button(self):
        self.assertIn('Html.statusCard({ id: "job-hero"', self.job_page)
        self.assertNotIn('btn primary big', self.job_page)
        self.assertIn('btn small primary', self.job_page)

    def test_features_page_removed_from_nav_and_redirects_home(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        self.assertNotIn('data-route="features"', (static / "index.html").read_text())
        self.assertIn("pages.features = async", self.source)
        self.assertIn('location.hash = "#/"', self.source)
        self.assertEqual(self.source.count('<select name="feature"><option value="">None</option>'), 1)  # a job's feature is set in Job settings
        self.assertIn("drawFeatureLinks", self.source)
        self.assertIn("job.plan?.slice_warnings", self.job_page)
        self.assertIn('matchMedia("(max-width: 760px)")', self.job_page)
        self.assertIn('fold("Output files"', self.job_page)
        self.assertIn("pages.help = async", self.source)
        self.assertIn('id="help-menu-trigger"', (static / "index.html").read_text())
        self.assertIn('label: "Undo"', self.source)
        self.assertNotIn("dirty_files", self.job_page)  # the folder's, not this job's: the Git page has it
        self.assertNotIn('id="scope-section"', self.job_page)
        self.assertIn("pages.checkup = async", self.source)
        self.assertIn('query.get("summary")', self.source)
        self.assertIn('data-route="measure"', (static / "index.html").read_text())
        self.assertIn("testCaseRowsHtml(testCases.cases)", self.job_page)
        self.assertNotIn('view=map', self.source)

    def test_discard_is_a_confirmed_server_action(self):
        self.assertIn("discard", ui.ACTIONS)
        self.assertTrue(ui.ACTIONS["discard"].confirm)
        self.assertNotIn('runAction("console")', self.source[self.source.index("discard_job(params)"):][:120])

    def test_discard_job_option_removed_from_more_menu(self):
        start = self.source.index("function jobHeaderActions")
        end = self.source.index('document.addEventListener("click", async (e)', start)
        header_actions_fn = self.source[start:end]
        self.assertNotIn("Discard job and revert changes", header_actions_fn)
        self.assertNotIn('act("discard_job"', header_actions_fn)

    def test_delete_is_last_in_the_job_menu_after_archive_not_a_top_level_button(self):
        start = self.source.index("function jobHeaderActions")
        end = self.source.index('document.addEventListener("click", async (e)', start)
        header_actions_fn = self.source[start:end]
        self.assertIn('["Delete job…", act("delete_job", j), "Remove the job, and optionally its changes", "danger"]', header_actions_fn)
        self.assertLess(header_actions_fn.index('["Archive"'), header_actions_fn.index('["Delete job…"'))
        self.assertNotIn(">Delete</button>", header_actions_fn)

    def test_job_menu_is_one_plain_list_that_never_repeats_a_button_on_the_page(self):
        fn = self.source[self.source.index("function jobHeaderActions"):self.source.index('document.addEventListener("click", async (e)', self.source.index("function jobHeaderActions"))]
        self.assertNotIn('"header"', fn)  # dividers group it; headings over one or two items each didn't help
        self.assertNotIn("Still broken?", fn)  # one way to ask for a fix
        self.assertNotIn("Split into jobs", fn)
        self.assertNotIn('act("splinter_job"', fn)
        for recovery in ('act("debug"', 'act("resume"', 'act("execute"'):  # what to do next is the status card's
            self.assertNotIn(recovery, fn)
        self.assertNotIn("Check on simulator", fn)
        self.assertNotIn("Check visuals", fn)
        self.assertNotIn('act("run_visual_check"', fn)
        delivery_start = self.source.index("pages.delivery = async")
        delivery = self.source[delivery_start:self.source.index("\npages.", delivery_start + 1)]
        self.assertNotIn("Check on simulator", delivery)
        self.assertIn("Check visuals", delivery)
        self.assertIn('id="delivery-setup-btn"', delivery)
        self.assertNotIn("issue_number", fn)  # finishing a job is the status card's, after verification; its issue is a link beside the title
        self.assertIn('["Share & export…", act("export_job_bundle"', fn)
        self.assertNotIn('["Download ZIP"', fn)
        self.assertNotIn('["Export to…"', fn)
        self.assertNotIn('["Share snapshot (.md)"', fn)
        dialog = self.source[self.source.index("async export_job_bundle(params)"):self.source.index("async run_visual_check(params)")]
        self.assertEqual(dialog.count('type="radio"'), 2)
        for removed in ("How to export", "destination", "web_preview", "deliver", "location.hash"):
            self.assertNotIn(removed, dialog)
        for option in ("Job bundle (.zip)", "Shareable snapshot (.md)", '"Download"', "downloadApiFile(", "downloadText("):
            self.assertIn(option, dialog)
        self.assertNotIn("const recommendFixBtn", self.source)  # the status box's one Tell-the-AI box replaced the page's fix button
        self.assertIn("steerShown: Boolean(steer), diskBlocked, hasChanges: allFiles.length > 0", self.source)

    def test_job_settings_choose_models_from_the_list_and_can_go_back_to_automatic(self):
        dialog = self.source[self.source.index("async job_settings({ job: id })"):self.source.index("async review_changes(")]
        self.assertIn('api("config")', dialog)
        self.assertIn(">Automatic</option>", dialog)
        self.assertNotIn("Execution preferences", dialog)
        for part in ("Feature", "AI models", "Computers", "Reset to automatic", "Html.executionSwitches("):
            self.assertIn(part, dialog)
        self.assertNotIn('<input type="text"', dialog)  # no free-text model names

    def test_delete_job_dialog_flow_defined(self):
        start = self.source.index("async delete_job(params)")
        end = self.source.index("async splinter_job(params)", start)
        dialog_code = self.source[start:end]
        self.assertIn("Delete this job?", dialog_code)
        self.assertIn('<input type="radio" name="mode" value="keep" checked>', dialog_code)  # keeping the code is the default
        self.assertIn("Undo its code changes too", dialog_code)
        self.assertIn('"Delete job", { danger: true })', dialog_code)
        self.assertEqual(dialog_code.count("formDialog("), 1)  # one dialog; its button is the confirmation
        self.assertIn("api(`jobs/${encodeURIComponent(params.job)}/delete`", dialog_code)

    def test_test_cases_page_is_routed_and_in_nav_and_palette(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        html = (static / "index.html").read_text()
        css = (static / "style.css").read_text()
        self.assertNotIn('href="#/test-cases"', html)  # under Tests now, not its own sidebar entry
        self.assertIn('pages["test-cases"] = async', self.source)
        self.assertIn('parts[0] === "tests" && parts[1] === "cases") return { page: "test-cases"', self.source)
        self.assertIn('"test-cases": "tests/cases"', (static / "routes.js").read_text())  # old links still work
        self.assertIn('function testCaseForm(', self.source)
        self.assertIn('["Test cases", "#/tests/cases"', self.source)
        self.assertIn('data-job-tc-op="add"', self.job_page)
        self.assertIn('plan-test-cases', self.job_page)
        self.assertIn('.tc-actions { display: flex; gap: var(--space-2);', css)
        self.assertIn('href="#/tests/cases"', self.source)  # Linked from pages.tests

    def test_lifecycle_stepper_and_clarified_hero_in_job_page(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        css = (static / "style.css").read_text()
        self.assertNotIn('<nav class="job-stepper"', self.job_page)
        self.assertIn('class="job-oval"', self.job_page)
        self.assertIn('class="job-oval-center', self.job_page)
        self.assertIn('Iteration ${iterationNum}', self.job_page)
        self.assertIn('job-oval-arc is-return', self.job_page)
        self.assertIn('job-oval-arrow is-right', self.job_page)
        self.assertIn('job-oval-arrow is-left', self.job_page)
        self.assertNotIn('class="job-step-dot"', self.job_page)
        self.assertNotIn('class="job-step-sub"', self.job_page)
        self.assertNotIn('class="job-oval-iter-sub"', self.job_page)
        self.assertIn(".job-stepper {", css)
        self.assertIn(".job-oval {", css)
        self.assertIn(".job-oval-center {", css)
        self.assertIn(".job-step.done {\n  background: var(--ok-soft);\n  border-color: var(--ok);", css)
        self.assertIn(".job-step.active.working {\n  background: var(--accent-soft);\n  border-color: var(--accent);", css)
        # Amber means "needs you" only: not the current step of a running job, nor the last step of a finished one.
        self.assertNotIn('.job-step[aria-current="step"] {', css)
        for rule in re.findall(r"([^{}]*\.job-(?:step|oval)[^{}]*)\{([^}]*--warn[^}]*)\}", css):
            self.assertIn("attention", rule[0], rule[0].strip())
        self.assertIn('const tone = heroTone === "neutral" ? "idle" : heroTone;', self.job_page)  # the step has the card's colour
        self.assertIn(".job-step.failed,\n.job-step.active.failed {\n  background: var(--bad-soft);\n  border-color: var(--bad);", css)
        self.assertIn(".job-step-dot {", css)
        stepper_block = css[css.index(".job-stepper {"):css.index("}", css.index(".job-stepper {")) + 1]
        self.assertIn("flex-wrap: wrap", stepper_block)
        self.assertNotIn("overflow-x: auto", stepper_block)
        self.assertIn(".job-hero-next-preview {", css)
        self.assertIn('job-hero-next-preview', self.job_page)
        preview_block = css[css.index(".job-hero-next-preview {"):css.index("}", css.index(".job-hero-next-preview {")) + 1]
        self.assertIn("max-width: 100%;", preview_block)
        self.assertIn("overflow-wrap: anywhere;", preview_block)
        activity_block = css[css.index(".job-hero-activity {"):css.index("}", css.index(".job-hero-activity {")) + 1]
        self.assertIn("white-space: normal;", activity_block)
        self.assertIn("overflow-wrap: anywhere;", activity_block)
        self.assertNotIn("white-space: nowrap;", activity_block)
        # The stepper shows the stage and the hero's title and button say what's needed: no badge row repeating them.
        self.assertNotIn("job-hero-badge-row", self.job_page)
        self.assertIn("Raw job data (JSON)", self.job_page)

    def test_job_changes_filters_internal_ai_tool_dotfiles(self):
        from orchestrator.web import server as ui
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_git = {
                ("diff", "--stat", "--stat-width=100", "main...feat/veg", "--"): " src/veg.swift | 10 +++\n",
                ("diff", "--name-only", "main...feat/veg", "--"): ".claude/helpers/hook.cjs\nsrc/veg.swift\n",
                ("diff", "--shortstat", "main...feat/veg", "--", "src/veg.swift"): " 1 file changed, 10 insertions(+)\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): "feat/veg\n",
                ("diff", "--name-only", "HEAD", "--"): ".claude/helpers/.helpers-version\n.orchestrator/jobs/j1.json\n",
            }
            with patch.object(ui, "git", side_effect=lambda _r, *args: fake_git.get(args, "")):
                res = ui.job_changes(root, {
                    "branch": "feat/veg",
                    "base_branch": "main",
                    "ai_modified_files": [".claude/settings.json", "src/veg.swift"],
                })
        self.assertEqual(res["files"], ["src/veg.swift"])
        self.assertEqual(res["local_files"], [])
        self.assertEqual(res["local_summary"], "")
        self.assertIn("10 insertions(+)", res["summary_line"])

    def test_agile_stepper_partial_reset_iteration_badge_and_doc_autoskip(self):
        script = r"""
const fs = require('fs');
const assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
const activityView = RunProgressView;
const runConnected = () => true;
const presentingRun = r => r;

require(process.argv[2]);
const esc = Html.escape, pages = {};
const state = { project: { dirty_files: 0, languages: [] }, you: { role: 'owner' }, runs: [] };
const SIDE_RUNS = new Set(['export_job', 'web_preview']);
const stoppingRuns = new Set();
const isPreviewRun = () => false;
const isBackgroundRun = () => false;
const aiAbilities = { highlights: [], loaded: true };
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const ago = () => '1m ago';
const escAttr = esc;
const attrJSON = (v) => JSON.stringify(v);
const act = (a) => `data-action="${a}"`;
const matchMedia = () => ({ matches: false });
const featureChip = () => '';
const jiraChip = () => '';
const jobHeaderActions = () => '';
const jobLinkChips = () => [];
const jobSettingsHtml = () => '', builderNotesHtml = () => '';
const jobReferencesHtml = () => '';
const requirementsHtml = () => '', startNeeds = () => null, startNeedsActionsHtml = () => '';
const computersHtml = () => '', movedHereHtml = () => '';
const jobDocsOutlineHtml = () => '';
const jobRunsCard = () => '';
const uxReviewCard = () => '';
const outputPicturesCard = () => '';
const overlapAdviceHtml = () => '';
const autoresponseNote = () => '';
const wipRestoreNote = () => '';
const strandedNote = () => '';
const backupNote = () => '';
const testCaseSummaryHtml = () => '';
const testCaseRowsHtml = () => '';
const activeRunCard = () => '';
const liveRunCard = () => '';
const clarificationThread = () => '';
const jobChangeSummary = () => '';
const partsSectionHtml = () => '';
const intakeRouteHtml = () => '';
const unplacedPartsHtml = () => '';
const partOfText = () => '';
const outcomeButton = () => '';
const checkpointDecisionHtml = () => '';
const runRowStart = source.indexOf('function jobRunTableRow(');
eval(source.slice(source.indexOf('const RUN_STATUS ='), source.indexOf('\n}', runRowStart) + 2));
const Markdown = { render: (t) => t };
const runningMark = '';
const PROVIDER_LABEL = {};
const clamped = (t) => t;
const jobSizeAssessment = () => ({ too_large: false, reasons: [], deferred: [] });
const splitJobTitle = title => ({ title });
const jobPlanNotes = () => '', jobAssumptionsHtml = () => '', workOrderHtml = () => '', jobPreviewOf = () => null, jobPreviewHtml = () => '';
const jobStartBlockers = () => '', stopsStart = (b) => b;
let mockData = null;
const api = async () => mockData;

const start = source.indexOf('pages.job = async ([id');
const current = { page: 'job', args: ['x'] };
const pageEnd = source.indexOf('\npages.', start + 20);
eval(source.slice(source.indexOf('function planOverview('), pageEnd));

(async () => {
  // 1. Quick-fix with no doc files: auto-skips Document (4 steps: Plan, Build, Verify, Finalize)
  mockData = {
    summary: { id: 'q1', title: 'Quick tweak', type: 'quick-fix', status: 'review-needed', state: { label: 'Ready to merge', reason: 'PR #1', tone: 'attention', group: 'needs_you', next: { action: 'merge', label: 'Merge & complete' } } },
    job: { job_id: 'q1', type: 'quick-fix', status: 'review-needed', pr_number: 1, ai_modified_files: ['src/a.swift'] },
    outputs: [], runs: [], docs: [], links: [{ label: 'PR #1', url: 'https://example/pr/1' }],
    changes: { files: ['src/a.swift'], local_files: [], summary_line: '1 file changed, 5 insertions(+), 2 deletions(-)', base: 'main' },
    test_summary: { status: 'passed' }, pipeline: {}, tasks: [], completed_tasks: [],
  };
  const r1 = await pages.job(['q1']), hist1 = await pages.job(['q1', 'history']);
  assert(!hist1.html.includes('job-stepper'), 'omits Plan/Build/Verify stepper on History');
  assert.strictEqual(hist1.sub, '', 'omits redundant job title subline on History');
  assert(r1.html.includes('+5') && r1.html.includes('-2'), 'shows structured diffstat badges');
  assert(!r1.html.includes('Working tree clean.'), 'hides Working tree clean clutter');

  // 2. Active debug iteration: Plan renders each task once with task history link; History omits oval stepper
  mockData = {
    summary: { id: 'f1', title: 'Feature', type: 'feature-plan', status: 'debugging', state: { label: 'Building', reason: 'Fixing', tone: 'working', group: 'working', next: null } },
    job: { job_id: 'f1', type: 'feature-plan', status: 'debugging', iteration: 1, debug_phase: 'implement', ai_modified_files: ['src/b.swift', 'docs/guide.md'] },
    outputs: [], runs: [{ id: 'r2', action: 'debug', running: true }],
    job_runs: [{ id: 'r1', action: 'execute', side: false }, { id: 'r2', label: 'Fix', action: 'debug', side: false,
      task_attempts: { f1: { task1: { status: 'incomplete', detail: 'Missing <planned> test' } } } }],
    task_run_ids: [['r2']],
    docs: [], links: [],
    changes: { files: ['src/b.swift', 'docs/guide.md'], local_files: [], summary_line: '2 files changed, 12 insertions(+), 3 deletions(-)', base: 'main' },
    test_summary: {}, pipeline: {}, tasks: [{ title: 'T1', run_history_id: 'task1' }], completed_tasks: ['0'],
  };
  const r2 = await pages.job(['f1', 'plan']);
  assert.equal((r2.html.match(/class="item task-row/g) || []).length, 1, 'renders each task once');
  const tasksCard = r2.html.slice(r2.html.indexOf('id="tasks-section"')), hist2 = await pages.job(['f1', 'history']);
  assert(tasksCard.includes('data-task-history="task1"') && tasksCard.includes('>1 run</button>') && !tasksCard.includes('#/runs/'), 'a task counts its runs; Job history lists them');
  assert(tasksCard.includes('1 of 1 complete') && tasksCard.includes('Complete</span>') && !tasksCard.includes('Current task'), 'says where each task stands');
  assert(!hist2.html.includes('job-stepper'), 'does not render Plan/Build/Verify stepper on History');
  assert(!hist2.html.includes('job-loop-arc'), 'does not render Build -> Verify -> Finalize loop line');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js"), str(PACKAGE_ROOT / "orchestrator/web/static/html.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_consolidated_job_detail_simple_decomposed_approval_and_failed_states(self):
        script = r"""
const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
const activityView = RunProgressView;
const runConnected = () => true;
const presentingRun = r => r;

const htmlJs = fs.readFileSync(process.argv[2], 'utf8');
eval(htmlJs);
const pages = {};
const aiAbilities = { loaded: true };
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const state = { project: { root: '/repo', name: 'Repo', dirty_files: 0 }, runs: [], jobs: [], you: { role: 'owner' } };
const SIDE_RUNS = new Set(['preview']);
const act = (a) => `data-action="${a}"`;
const matchMedia = () => ({ matches: false });
const featureChip = () => '';
const jiraChip = () => '';
const jobHeaderActions = () => '';
const jobLinkChips = () => [];
const jobSettingsHtml = () => '', builderNotesHtml = () => '';
const jobReferencesHtml = () => '';
const requirementsHtml = () => '', startNeeds = () => null, startNeedsActionsHtml = () => '';
const computersHtml = () => '', movedHereHtml = () => '';
const jobDocsOutlineHtml = () => '';
const jobRunsCard = (runs) => `<section class="card mb-16" id="job-runs">${runs.length}</section>`;
const uxReviewCard = () => '';
const outputPicturesCard = () => '';
const overlapAdviceHtml = () => '';
const autoresponseNote = () => '';
const wipRestoreNote = () => '';
const strandedNote = () => '';
const backupNote = () => '';
const testCaseSummaryHtml = () => '';
const testCaseRowsHtml = () => '';
const activeRunCard = () => '';
const liveRunCard = () => '';
const clarificationThread = () => '';
const jobChangeSummary = () => '';
const partsSectionHtml = () => '';
const intakeRouteHtml = () => '';
const unplacedPartsHtml = () => '';
const partOfText = () => '';
const outcomeButton = () => '';
const checkpointDecisionHtml = () => '';
const runRowStart = source.indexOf('function jobRunTableRow(');
eval(source.slice(source.indexOf('const RUN_STATUS ='), source.indexOf('\n}', runRowStart) + 2));
const Markdown = { render: (t) => t };
const runningMark = '';
const PROVIDER_LABEL = {};
const clamped = (t) => t;
const jobSizeAssessment = () => ({ too_large: false, reasons: [], deferred: [] });
const splitJobTitle = (t) => ({ title: t || '' });
const jobPlanNotes = () => '', jobAssumptionsHtml = () => '', workOrderHtml = () => '', jobPreviewOf = () => null, jobPreviewHtml = () => '';
const jobStartBlockers = () => '', stopsStart = (b) => b;
let mockData = null;
const api = async () => mockData;
const esc = (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const start = source.indexOf('pages.job = async ([id');
const current = { page: 'job', args: ['x'] };
const pageEnd = source.indexOf('\npages.', start + 20);
eval(source.slice(source.indexOf('function planOverview('), pageEnd));

(async () => {
  mockData = {
    summary: { id: 's1', title: 'Simple', type: 'feature', status: 'executing', state: { label: 'Building', tone: 'working', group: 'working', next: null } },
    job: { job_id: 's1', type: 'feature', status: 'executing', plan: { summary: 'Do X', tasks: [{ title: 'T1' }] } },
    outputs: [], runs: [], job_runs: [], docs: [], links: [], changes: { files: [] }, test_summary: {}, pipeline: {},
    tasks: [{ title: 'T1' }], completed_tasks: [],
  };
  const simple = await pages.job(['s1']), simplePlan = await pages.job(['s1', 'plan']);
  assert(simplePlan.html.includes('id="plan-section"') && simplePlan.html.includes('id="tasks-section"'), 'simple job shows tasks inside Plan');
  assert(!simple.html.includes('id="plan-section"') && simple.html.includes('href="#/jobs/x/plan"') && simple.html.includes('0 of 1 task built'), 'the job page says where it stands and links to it');
  assert.equal(simplePlan.title, 'Plan'); assert.equal(simplePlan.sub, 'Simple'); assert.equal(simplePlan.actions, '');
  for (const empty of ['design', 'changes']) assert((await pages.job(['s1', empty])).html.trim(), `${empty}: never a blank page`);
  assert(!simple.html.includes('id="results-section"'), 'suppresses empty Results on simple job');
  assert(!(await pages.job(['s1', 'history'])).html.includes('id="job-history"'), 'suppresses empty Job history');

  mockData = {
    summary: { id: 'p1', title: 'Approve', type: 'feature', status: 'planned', state: { label: 'Ready', tone: 'attention', group: 'needs_you', next: { action: 'approve', label: 'Approve' } } },
    job: { job_id: 'p1', type: 'feature', status: 'planned', plan: { summary: 'Plan', tasks: [{ title: 'T1' }] } },
    outputs: [], runs: [], job_runs: [], docs: [], links: [], changes: { files: [] }, test_summary: {}, pipeline: {},
    tasks: [{ title: 'T1' }], completed_tasks: [], plan_size: { label: 'Small', files: 1, too_large: false, reasons: [], deferred: [] },
  };
  const approval = await pages.job(['p1']);
  assert(approval.html.includes('Awaiting approval') && !approval.html.includes('Ready to build') && approval.html.includes('data-action="approve"'), 'preserves plan approval controls');
  assert(approval.html.includes('id="plan-section"') && !approval.html.includes('/plan"'), 'a plan to decide on is on the job page itself, not behind a link');

  mockData = {
    summary: { id: 'd1', title: 'Parent', type: 'feature', status: 'failed', state: { label: 'Failed', tone: 'failed', group: 'needs_you', next: { action: 'debug', label: 'Run fix' } } },
    job: { job_id: 'd1', type: 'feature', status: 'failed', subtask_job_ids: ['d2'], plan: { summary: 'Parent plan', tasks: [{ title: 'Own T1' }] } },
    parts: { headline: 'In progress · 0 of 2 parts complete', parts: [{ id: 'd1', number: 1, title: 'Part one', own: true, state: 'building', label: 'Failed' }, { id: 'd2', number: 2, title: 'Part two', own: false, state: 'ready', label: 'Ready' }],
             requirements: [], gaps: 0, verification: { state: 'failed', build_ok: false } },
    outputs: [], runs: [], job_runs: [{ id: 'r1', action: 'execute', exit_code: 1, side: false }],
    docs: [], links: [], changes: { files: ['a.py'], base: 'main' }, test_summary: {}, pipeline: {},
    tasks: [{ title: 'Own T1' }], completed_tasks: [],
  };
  const decomposed = await pages.job(['d1']);
  assert(decomposed.html.includes('part-own-tasks') && decomposed.html.includes('Own T1'), 'nests parent tasks under Part 1');
  assert(!decomposed.html.includes("What's already built"), 'a part nothing was credited to has no fold');
  const unbuilt = mockData.parts.parts[1];
  mockData.parts.parts[1] = { ...unbuilt, state: 'complete', label: 'Already built in Part 1', already_built: { complete: true, done: 1, of: 1, label: 'Already built in Part 1', items: [{ text: 'Has a <HUD>', evidence: ['src/ui.ts:10'] }] } };
  const early = (await pages.job(['d1'])).html;
  assert(early.includes('Already built in Part 1') && early.includes("What's already built") && early.includes('Has a &lt;HUD&gt;') && early.includes('src/ui.ts:10'), 'says what an earlier part already built, and where');
  mockData.parts.parts[1] = unbuilt;
  mockData.parts.requirements = [{ id: 'R-1', text: 'Move', state: 'pending', built: true }, { id: 'R-2', text: 'Restart', state: 'pending' }];
  const reqs = (await pages.job(['d1'])).html;
  assert(reqs.includes('0 of 2 requirements met · 1 built, not verified yet') && reqs.includes('Awaiting implementation'), 'built work is not called unbuilt');
  mockData.parts.requirements = [];
  assert(!decomposed.html.includes('Part 1 · Tasks') && !decomposed.html.includes('Part 1 · Plan'), 'omits Part 1 prefix headings');
  assert(!decomposed.html.includes('Split into jobs'), 'removes duplicate Split into jobs card');
  assert(decomposed.html.includes('id="results-section"') && decomposed.html.includes('Final verification'), 'the parts and their final check are the job, so they stay on its page');
  assert(!decomposed.html.includes('id="job-history"') && (await pages.job(['d1', 'history'])).html.includes('id="job-history" open>'), 'runs are on History, open');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js"), str(PACKAGE_ROOT / "orchestrator/web/static/html.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_download_api_file_uses_backend_url_and_bearer_auth(self):
        script = r"""
const fs = require('fs');
const assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('async function downloadApiFile(');
const end = source.indexOf('\ndocument.addEventListener(', start);
let fetched = null, clicked = null, revoked = null;
const getBackendUrl = () => 'https://remote.example';
const getToken = () => 'tok-xyz';
global.fetch = async (url, opts) => {
  fetched = { url, opts };
  return {
    ok: true, status: 200,
    headers: { get: (k) => k.toLowerCase() === 'content-disposition' ? 'attachment; filename="job-9-export.zip"' : null },
    blob: async () => new Blob(['zipdata']),
  };
};
global.URL = { createObjectURL: () => 'blob:mock-1', revokeObjectURL: (u) => { revoked = u; } };
global.document = {
  createElement: () => ({ click() { clicked = { href: this.href, download: this.download }; }, remove() {} }),
  body: { appendChild() {} },
};
eval(source.slice(start, end));
(async () => {
  await downloadApiFile('/api/jobs/job-9/export-zip');
  assert.equal(fetched.url, 'https://remote.example/api/jobs/job-9/export-zip');
  assert.equal(fetched.opts.headers.Authorization, 'Bearer tok-xyz');
  assert.equal(fetched.opts.credentials, 'omit');
  assert.deepEqual(clicked, { href: 'blob:mock-1', download: 'job-9-export.zip' });
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    def test_icon_only_small_css_cascade_and_balanced_braces(self):
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text(encoding="utf-8")
        self.assertEqual(css.count("{"), css.count("}"))
        self.assertLess(css.index(".btn.small {"), css.index(".btn.icon-only {"))
        small_icon_rule = css[css.index(".btn.icon-only {"):css.index("}", css.index(".btn.icon-only {")) + 1]
        self.assertIn("padding: 0;", small_icon_rule)

    def test_waiting_epic_has_its_own_page(self):
        # Planning replaces the waiting job with a new one, so the page explains that and hands over to the new job.
        start = self.source.index("function waitingEpicPage")
        page = self.source[start:self.source.index("\n}", start) + 2]
        self.assertIn('if (s.status === "backlog") return waitingEpicPage(', self.job_page)
        self.assertIn("Ready to plan", page)
        self.assertIn("replaces this page", page)
        self.assertIn('act("plan_epic", { job: s.id })', page)
        self.assertIn("location.hash = `#/jobs/${encodeURIComponent(planning.result_job)}`", page)
        # none of the generic job page's progress furniture, and no Pause, on something nothing has started
        for generic in ("job-stepper", "Pause", "Changes", "Test cases"):
            self.assertNotIn(generic, page)
        # the run card points at the planned job, not the waiting one that planning removes
        self.assertIn('r.action === "plan_epic" && r.result_job ? r.result_job : r.job || r.result_job', self.source)

    def test_plan_contains_brief_bullets_with_access_to_full_markdown(self):
        self.assertNotIn('id="brief-section"', self.job_page)
        self.assertIn('${planOverviewHtml(briefDoc.text, job)}', self.job_page)
        self.assertIn('${planBriefHtml}', self.job_page)
        self.assertIn('data-brief-full aria-label="Full plan"', self.job_page)
        self.assertIn('#i-external', self.job_page)
        self.assertIn('data-brief-edit aria-label="Edit brief"', self.job_page)
        self.assertIn('#i-pencil', self.job_page)
        self.assertIn('${editBriefBtn}${fullPlanBtn}', self.job_page)
        self.assertIn('api(`${briefEndpoint}?full=1`)', self.job_page)
        self.assertIn('downloadText(`${s.id}-brief.md`, text)', self.job_page)
        self.assertIn('name="revise_plan"', self.job_page)
        self.assertIn('runAction("revise", { job: id, from_brief: true })', self.job_page)

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_plan_overview_prefers_plain_wording_and_an_edited_brief(self):
        source = self.source.split("function planOverview(", 1)[1].split("function planOverviewHtml(", 1)[0]
        script = "function planOverview(" + source + "\nprocess.stdout.write(JSON.stringify(planOverview(...JSON.parse(process.argv[1]))));"

        def overview(markdown, job):
            return json.loads(subprocess.run(["node", "-e", script, json.dumps([markdown, job])], capture_output=True, text=True, check=True).stdout)

        brief = "# Feature brief\n**Issue:** #1\n## Summary\nFail-closed slice.\n## Acceptance criteria\n- [AC-1] [asked for by the person] Check **both** views.\n- A second check."
        plan = {"summary": "Fail-closed slice."}
        self.assertEqual(overview(brief, {"plan": {**plan, "overview": {"objective": "Make the report honest.", "done_when": "It matches a fresh check."}}}),
                         {"objective": "Make the report honest.", "doneWhen": "It matches a fresh check.", "more": 0})
        self.assertEqual(overview(brief, {"plan": plan, "spec": {"intent": "Report only what was checked."}}),
                         {"objective": "Report only what was checked.", "doneWhen": "Check both views.", "more": 1})
        technical = brief.replace("Check **both** views.", "tests/a.py covers it.").replace("A second check.", "verify_zone passes.")
        self.assertEqual({k: v for k, v in overview(technical, {"plan": plan}).items() if k != "objective"}, {"doneWhen": "", "more": 2})
        edited = brief.replace("Fail-closed slice.", "Improve the grass.")
        self.assertEqual(overview(edited, {"plan": {**plan, "overview": {"objective": "Old", "done_when": "Old"}}, "spec": {"intent": "Old"}})["objective"],
                         "Improve the grass.")
        self.assertEqual(overview("", {"plan": {}}), {"objective": "", "doneWhen": "", "more": 0})

    def test_creating_buttons_say_what_they_create_and_folds_are_not_links(self):
        self.assertIn('${act("add_task", { job: s.id })}><svg class="icon icon-sm" aria-hidden="true"><use href="#i-plus"/></svg>Add task</button>', self.job_page)
        self.assertNotRegex(self.source, r'<summary class="[^"]*linklike')

    def test_task_runs_link_shows_the_active_task_filter_with_a_way_to_clear_it(self):
        self.assertIn('class="run-filter row gap-8 align-center" role="status"', self.source)
        self.assertIn("Filtered by task", self.source)
        self.assertIn("data-clear-runs-filter", self.source)
        self.assertIn('e.target.closest("[data-clear-runs-filter]")', self.source)

    def test_architect_checkpoint_is_not_in_the_parts_list_but_keeps_its_decisions(self):
        self.assertNotIn("checkpointRowHtml", self.source)
        self.assertIn("function checkpointDecisionHtml(c, jobId, ", self.source)
        self.assertIn('id="job-checkpoint"', self.source)
        self.assertIn('"checkpoint", "latest", "Skip")', self.source)
        self.assertIn('button("revise", "Revise", { change })', self.source)

    def test_task_undo_is_an_icon_button_beside_add_task_in_tasks_header(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        self.assertIn('id="i-undo"', (static / "index.html").read_text())
        self.assertIn('<div class="tasks-heading-actions">${undoTaskHtml}${addTaskHtml}</div>', self.job_page)
        self.assertIn('class="btn small ghost icon-only" data-undo-task="${undoTaskIndex}"', self.job_page)
        self.assertIn('<use href="#i-undo"/>', self.job_page)
        self.assertNotIn('${controls}${undo}', self.job_page)

    def test_add_existing_project_modal_is_tabbed_with_mobile_exit_controls(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        html = (static / "index.html").read_text()
        css = (static / "style.css").read_text()
        app_js = (static / "app.js").read_text()

        # HTML dialog structure
        self.assertIn('<dialog id="dialog">', html)
        self.assertIn('class="dialog-header"', html)
        self.assertIn('id="dialog-close"', html)
        self.assertIn('aria-label="Close dialog"', html)

        # Tabbed structure in app.js
        self.assertIn('$("#dialog-title").textContent = "Add existing project"', app_js)
        self.assertIn('class="dialog-tabs"', app_js)
        self.assertIn('data-project-tab="discovered"', app_js)
        self.assertIn('data-project-tab="custom"', app_js)
        self.assertIn('id="panel-discovered"', app_js)
        self.assertIn('id="panel-custom"', app_js)

        # Clear exit mechanisms
        self.assertIn('cancel.hidden = false', app_js)
        self.assertIn('cancel.textContent = "Close"', app_js)
        self.assertIn('cancel.textContent = "Cancel"', app_js)
        self.assertIn('$("#dialog-close")?.addEventListener("click"', app_js)
        self.assertIn('globalDialog?.addEventListener("click"', app_js)

        # Responsive and tabbed CSS styles
        self.assertIn(".dialog-header {", css)
        self.assertIn(".dialog-close-btn {", css)
        self.assertIn(".dialog-tabs {", css)
        self.assertIn(".dialog-tab-btn {", css)
        self.assertIn(".dialog-tab-panel {", css)
        self.assertIn("max-height: calc(100dvh - 24px);", css)
        self.assertIn("flex-direction: row;", css)
        self.assertIn("width: min(var(--dialog-width), calc(100% - 2 * var(--space-4))", css)
        self.assertNotIn("width: calc(100vw - 2 * var(--space-3));", css)

    def test_dialog_and_mobile_touch_highlight_prevention(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        css = (static / "style.css").read_text()
        app_js = (static / "app.js").read_text()

        # Mobile tap highlight is disabled globally
        self.assertIn("-webkit-tap-highlight-color: transparent", css)

        # Dialog container suppresses default focus outline and dims + locks the background with --backdrop
        self.assertIn("dialog:focus, dialog:focus-visible, #dialog:focus, #dialog:focus-visible { outline: none; }", css)
        self.assertIn("--backdrop: rgba(10, 12, 16, .6);", css)
        self.assertIn("dialog::backdrop { background: var(--backdrop); }", css)
        self.assertIn("html:has(dialog[open], #palette:not([hidden]))", css)
        self.assertIn("body:has(dialog[open], #palette:not([hidden])) > .app", css)
        self.assertIn("const blockModalBackgroundScroll =", app_js)
        self.assertNotIn("Open full size in new tab", app_js)
        self.assertNotIn("img-expand-btn", app_js)  # one tap opens the large view: nothing in it to expand again

        # Close button has no outline when not keyboard-focused, and only hovers on hover-capable pointers
        self.assertIn(".dialog-close-btn:focus:not(:focus-visible)", css)
        self.assertIn("@media (hover: hover) {\n  .dialog-close-btn:hover", css)

        # Touch devices avoid sticky hover highlights on buttons and options
        self.assertIn("@media (hover: none) and (pointer: coarse)", css)
        self.assertIn(".import-option:hover:not(:active)", css)
        self.assertIn(".dialog-close-btn:hover:not(:active)", css)

        # In app.js, dialog sets tabIndex = -1 and formDialog manages focus so close button is not highlighted
        self.assertIn("if (dlg) dlg.tabIndex = -1", app_js)
        self.assertIn('if (document.activeElement === $("#dialog-close"))', app_js)

    def test_yolo_autopilot_option_simplified(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app_js = (static / "app.js").read_text()
        composer_js = (static / "create-composer.js").read_text()
        self.assertIn('name="yolo"', composer_js + app_js)
        self.assertIn('aria-label="YOLO (Autopilot)"', composer_js + app_js)
        for gone in ("YOLO on —", "YOLO on:", "YOLO off:", "YOLO off for", "Free AI only is off"):  # the switch itself shows it; only a failure gets a message
            self.assertNotIn(gone, app_js)
        self.assertNotIn("Firebase releases to testers", app_js)

    def test_coverage_job_form_area_cases_and_logs(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app_js = (static / "app.js").read_text()
        # Non-redundant, descriptive area and scenarios fields
        self.assertIn("Choose area to test", app_js)
        self.assertIn('["details", "More detail"', app_js)   # what to cover goes in the request, or in More detail
        self.assertNotIn("What should be tested?", app_js)
        self.assertNotIn("Specific parts", app_js)
        # Specific test cases with import mechanism
        self.assertIn("Specific test cases", app_js)
        self.assertIn("Import test cases", app_js)
        self.assertIn("name=\"test_cases\"", app_js)
        # Logs enabled for coverage jobs
        self.assertIn('coverage: ["test_area", "test_cases", "logs"]', app_js)
        self.assertIn('if (ids.includes("logs") && st.recent === null)', app_js)
        self.assertIn('if (on.has("test_cases")) out.test_cases = v.test_cases;', app_js)


class JobDeleteEndpointTests(ServerTestCase):
    JOB = "20260922-bug-1"

    def test_delete_job_with_keep_changes_archives_job(self):
        job_file = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        archive_file = self.root / ".orchestrator" / "jobs" / "archive" / f"{self.JOB}.json"
        self.assertTrue(job_file.is_file())

        res, data = self.request("POST", f"/api/jobs/{self.JOB}/delete", body={"revert": False}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("ok"))
        self.assertEqual(data.get("deleted"), self.JOB)
        self.assertFalse(data.get("reverted"))
        self.assertFalse(job_file.exists())
        self.assertTrue(archive_file.is_file())
        saved = json.loads(archive_file.read_text())
        self.assertEqual(saved.get("status"), "discarded")

    def test_delete_job_with_revert_reverts_files_and_archives(self):
        job_file = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        archive_file = self.root / ".orchestrator" / "jobs" / "archive" / f"{self.JOB}.json"
        untracked = self.root / "tmp_job_file.txt"
        untracked.write_text("hello")
        job = json.loads(job_file.read_text())
        job["ai_untracked_files"] = ["tmp_job_file.txt"]
        job_file.write_text(json.dumps(job))

        res, data = self.request("POST", f"/api/jobs/{self.JOB}/delete", body={"revert": True}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("ok"))
        self.assertTrue(data.get("reverted"))
        self.assertFalse(untracked.exists())
        self.assertFalse(job_file.exists())
        self.assertTrue(archive_file.is_file())

    def test_delete_action_registered(self):
        self.assertIn("delete_job", ui.ACTIONS)
        self.assertIn("keep_changes", ui.ACTIONS["delete_job"].fields)


class StableUrlAndTunnelTests(unittest.TestCase):
    def setUp(self):
        isolate_state(self)  # cloudflared's output is copied to the state folder's logs

    def test_silent_tunnel_discovery_has_a_real_deadline(self):
        import sys
        real_popen = subprocess.Popen
        child = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.PIPE, text=True)
        try:
            with patch("shutil.which", return_value="fixture"), patch("subprocess.Popen", return_value=child):
                before = time.monotonic()
                proc, url = ui.start_tunnel(8765, discovery_timeout=.05)
                self.assertLess(time.monotonic() - before, 1)
                self.assertIs(proc, child)
                self.assertIsNone(url)
        finally:
            child.terminate()
            child.wait(timeout=3)
            child.stdout.close()

    @patch("shutil.which", return_value="/usr/local/bin/tailscale")
    @patch("subprocess.check_output")
    def test_get_tailscale_info_success(self, mock_subp, mock_which):
        mock_subp.return_value = json.dumps({
            "Self": {
                "DNSName": "leemos-macbook-pro.tail50c55a.ts.net.",
                "TailscaleIPs": ["100.94.186.73", "fd7a:115c:a1e0::49"]
            }
        }).encode("utf-8")
        ip, dns = ui.get_tailscale_info()
        self.assertEqual(ip, "100.94.186.73")
        self.assertEqual(dns, "leemos-macbook-pro.tail50c55a.ts.net")

    @patch("shutil.which", return_value=None)
    def test_get_tailscale_info_not_found(self, mock_which):
        ip, dns = ui.get_tailscale_info()
        self.assertIsNone(ip)
        self.assertIsNone(dns)

    @patch("shutil.which", return_value="/usr/local/bin/tailscale")
    @patch("subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "tailscale"))
    def test_get_tailscale_info_error(self, mock_subp, mock_which):
        ip, dns = ui.get_tailscale_info()
        self.assertIsNone(ip)
        self.assertIsNone(dns)

    @patch("shutil.which", return_value="/usr/local/bin/cloudflared")
    @patch("subprocess.Popen")
    def test_start_tunnel_named_token(self, mock_popen, mock_which):
        mock_proc = unittest.mock.MagicMock()
        mock_popen.return_value = mock_proc
        proc, url = ui.start_tunnel(8765, token="token-12345")
        self.assertEqual(proc, mock_proc)
        self.assertIsNone(url)
        mock_popen.assert_called_once_with(
            ["/usr/local/bin/cloudflared", "tunnel", "run", "--token", "token-12345"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    @patch("shutil.which", return_value="/usr/local/bin/cloudflared")
    @patch("subprocess.Popen")
    def test_start_tunnel_ephemeral(self, mock_popen, mock_which):
        mock_proc = unittest.mock.MagicMock()
        mock_proc.poll.return_value = None
        mock_proc.stdout.readline.side_effect = [
            "2026-10-02 INF Starting tunnel...\n",
            "2026-10-02 INF Your quick Tunnel has been created! Visit it at https://abc-def.trycloudflare.com\n",
        ]
        mock_popen.return_value = mock_proc
        proc, url = ui.start_tunnel(8765)
        self.assertEqual(proc, mock_proc)
        self.assertEqual(url, "https://abc-def.trycloudflare.com")

    def test_public_url_host_allowed(self):
        tmp = tempfile.TemporaryDirectory()
        base = Path(tmp.name)
        root = base / "project"
        make_project(root)
        server = ui.UIServer(("127.0.0.1", 0), root, token="test-token")
        from urllib.parse import urlparse
        parsed = urlparse("https://my-domain.example.com:8765")
        server.allowed_hosts.add(parsed.netloc)
        server.allowed_hosts.add(parsed.hostname)
        self.assertIn("my-domain.example.com:8765", server.allowed_hosts)
        self.assertIn("my-domain.example.com", server.allowed_hosts)
        server.server_close()
        tmp.cleanup()


class JobChangesTests(unittest.TestCase):
    """A job's Changes card shows its own work: uncommitted edits count only while its branch is checked out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.root, check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        (self.root / "app.py").write_text("print(1)\n")
        run("add", "app.py")
        run("commit", "-q", "-m", "start")
        run("branch", "ai/job-1")
        (self.root / "app.py").write_text("print(2)\n")  # someone's own uncommitted edit, on main

    def tearDown(self):
        self.tmp.cleanup()

    def test_uncommitted_edits_on_another_branch_are_not_the_jobs(self):
        changes = ui.job_changes(self.root, {"branch": "ai/job-1", "base_branch": "main"})
        self.assertEqual((changes["files"], changes["local_files"], changes["local_summary"]), ([], [], ""))

    def test_uncommitted_edits_on_the_jobs_branch_are_its_own(self):
        subprocess.run(["git", "checkout", "-q", "ai/job-1"], cwd=self.root, check=True)
        changes = ui.job_changes(self.root, {"branch": "ai/job-1", "base_branch": "main"})
        self.assertEqual(changes["local_files"], ["app.py"])
        self.assertIn("app.py", changes["files"])


class SetupActionEndpointTests(ServerTestCase):
    def test_apple_delivery_prerequisites_report_missing_signing_fields(self):
        (self.root / "Demo.xcodeproj").mkdir()
        path = self.root / ".orchestrator/project.json"
        path.write_text(json.dumps({"project_name": "Demo", "firebase_distribution": True}))
        with patch.object(ui, "setup_checklist", return_value={"items": []}):
            res, data = self.request("GET", "/api/setup")
        self.assertEqual(res.status, 200)
        signing = data["workflow_checks"][0]
        self.assertEqual(signing["status"], "todo")
        self.assertTrue(signing["selected"])
        self.assertIn("development_team", signing["detail"])
        self.assertIn("delivery_method", signing["detail"])

    def test_plain_project_has_no_apple_signing_requirement(self):
        with patch.object(ui, "setup_checklist", return_value={"items": []}):
            res, data = self.request("GET", "/api/setup")
        self.assertEqual(res.status, 200)
        self.assertEqual(data["workflow_checks"], [])

    def test_setup_git_init_endpoint(self):
        new_folder = Path(self.tmp.name) / "uninitialized_project"
        new_folder.mkdir()
        (new_folder / "file.txt").write_text("hello")
        self.server.set_root(new_folder)
        res, data = self.request("POST", "/api/setup/git-init", body={}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("ok"))
        self.assertTrue((new_folder / ".git").is_dir())

    def test_setup_configure_endpoint_writes_project_json(self):
        folder = Path(self.tmp.name) / "unconfigured_project"
        folder.mkdir()
        self.server.set_root(folder)
        with patch("orchestrator.cli.remember_project"):
            res, data = self.request("POST", "/api/setup/configure", body={}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("ok"))
        self.assertTrue((folder / ".orchestrator" / "project.json").is_file())

    def configure(self, folder: Path):
        self.server.set_root(folder)
        with patch("orchestrator.cli.remember_project"):
            return self.request("POST", "/api/setup/configure", body={}, headers=UI_HEADERS)

    def test_configure_leaves_an_existing_configuration_alone_and_says_so(self):
        """DAoC Mobile was already configured, and Configure reported "Project configured" after doing nothing."""
        folder = Path(self.tmp.name) / "already_configured"
        (folder / ".orchestrator").mkdir(parents=True)
        original = json.dumps({"project_name": "Mine", "build_command": "make", "base_branch": "develop"})
        (folder / ".orchestrator" / "project.json").write_text(original)
        (folder / ".orchestrator" / "config").mkdir()
        (folder / ".orchestrator" / "config" / "machines.json").write_text('{"machines": [{"name": "keep"}]}')
        res, data = self.configure(folder)
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["already"])
        self.assertEqual((folder / ".orchestrator" / "project.json").read_text(), original)  # not rewritten
        self.assertIn("keep", (folder / ".orchestrator" / "config" / "machines.json").read_text())

    def test_configure_writes_a_missing_configuration_and_says_it_did(self):
        folder = Path(self.tmp.name) / "fresh_for_configure"
        folder.mkdir()
        res, data = self.configure(folder)
        self.assertEqual((res.status, data["ok"], data["already"]), (200, True, False))
        self.assertTrue((folder / ".orchestrator" / "project.json").is_file())

    def test_configure_fills_in_an_empty_project_json_without_touching_the_rest(self):
        folder = Path(self.tmp.name) / "empty_project_json"
        (folder / ".orchestrator" / "config").mkdir(parents=True)
        (folder / ".orchestrator" / "project.json").write_text("{}")
        (folder / ".orchestrator" / "config" / "machines.json").write_text('{"machines": [{"name": "keep"}]}')
        res, data = self.configure(folder)
        self.assertEqual((res.status, data["already"]), (200, False))
        self.assertTrue(json.loads((folder / ".orchestrator" / "project.json").read_text()))  # now has settings
        self.assertIn("keep", (folder / ".orchestrator" / "config" / "machines.json").read_text())  # --force would have rewritten this

    def test_configure_refuses_to_overwrite_a_file_it_cannot_read(self):
        folder = Path(self.tmp.name) / "broken_project_json"
        (folder / ".orchestrator").mkdir(parents=True)
        (folder / ".orchestrator" / "project.json").write_text("{ not json, but somebody's work")
        res, data = self.configure(folder)
        self.assertEqual(res.status, 400)
        self.assertIn("isn't valid JSON", data["error"])
        self.assertEqual((folder / ".orchestrator" / "project.json").read_text(), "{ not json, but somebody's work")

    def test_the_setup_answer_says_which_project_it_is_for(self):
        with patch.object(ui, "setup_checklist", return_value={"items": []}):
            res, data = self.request("GET", "/api/setup")
        self.assertEqual(data["root"], str(self.root))

    def reject_alibaba(self):
        """Record what a failed Alibaba call leaves behind, in a state folder of its own and with an old sign-in file."""
        from orchestrator import project_chat
        state = Path(self.tmp.name) / "chat-state"
        state.mkdir(exist_ok=True)
        auth = state / "auth.json"
        auth.write_text("{}")
        os.utime(auth, (1.0, 1.0))
        for patcher in (patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(state)}), patch.object(project_chat, "credentials_file", return_value=auth)):
            patcher.start()
            self.addCleanup(patcher.stop)
        project_chat.record_check("alibaba-token-plan/glm-5.2", False, project_chat.KEY_REJECTED)
        return project_chat

    def test_the_chat_and_the_ai_tools_page_both_report_a_provider_with_a_rejected_key(self):
        self.reject_alibaba()
        with patch.object(ui.project_chat, "ready_models", return_value=[]):
            res, chat = self.request("GET", "/api/chat")
            res2, tools = self.request("GET", "/api/ai-providers")
        self.assertEqual((res.status, res2.status), (200, 200))
        for answer in (chat, tools):
            self.assertEqual([p["provider"] for p in answer["problems"]], ["alibaba-token-plan"])
            self.assertEqual(answer["problems"][0]["name"], "Alibaba Token Plan")
            self.assertIn("opencode auth login", answer["problems"][0]["fix"])

    def test_no_problems_when_nothing_was_rejected(self):
        with patch.object(ui.project_chat, "ready_models", return_value=[]), patch.object(ui.project_chat, "load_checks", return_value={}):
            res, chat = self.request("GET", "/api/chat")
        self.assertEqual(chat["problems"], [])

    def test_checking_again_forgets_the_failure_and_the_provider_is_asked_again(self):
        project_chat = self.reject_alibaba()
        res, data = self.request("POST", "/api/ai-providers/recheck", body={"provider": "alibaba-token-plan"}, headers=UI_HEADERS)
        self.assertEqual((res.status, data["ok"], data["forgotten"]), (200, True, 1))
        self.assertEqual(project_chat.load_checks(), {})
        self.assertEqual(project_chat.provider_problems([], checks=project_chat.load_checks()), [])

    def test_checking_again_needs_a_provider_name_that_is_one(self):
        for body in ({}, {"provider": ""}, {"provider": "../etc"}, {"provider": "a b"}):
            with self.subTest(body=body):
                res, data = self.request("POST", "/api/ai-providers/recheck", body=body, headers=UI_HEADERS)
                self.assertEqual(res.status, 400)

    def test_dismissing_a_provider_notice_hides_it_while_keeping_models_blocked(self):
        project_chat = self.reject_alibaba()
        res, data = self.request("POST", "/api/ai-providers/dismiss", body={"provider": "alibaba-token-plan"}, headers=UI_HEADERS)
        self.assertEqual((res.status, data["ok"], data["dismissed"]), (200, True, 1))
        self.assertEqual(project_chat.provider_problems([], checks=project_chat.load_checks()), [])
        self.assertTrue(project_chat.is_model_blocked("alibaba-token-plan/glm-5.2", checks=project_chat.load_checks()))
        bad_res, _ = self.request("POST", "/api/ai-providers/dismiss", body={"provider": "../bad"}, headers=UI_HEADERS)
        self.assertEqual(bad_res.status, 400)

    def test_job_models_endpoint_toggles_free_only_allowlist_and_clears_paid_picks(self):
        job_path = self.root / ".orchestrator" / "jobs" / "j-free.json"
        job_path.parent.mkdir(parents=True, exist_ok=True)
        job_path.write_text(json.dumps({
            "job_id": "j-free", "title": "Free toggle", "status": "debugging",
            "planner": "claude-sonnet-4-6", "builder": "opencode/big-pickle",
        }))
        free_model = type("M", (), {"id": "opencode/big-pickle", "cost_factor": 0.0})()
        paid_model = type("M", (), {"id": "claude-sonnet-4-6", "cost_factor": 5.0})()
        lookup = {"opencode/big-pickle": free_model, "claude-sonnet-4-6": paid_model}

        with patch("orchestrator.project_setup.models_ready_here", return_value=["opencode/big-pickle", "claude-sonnet-4-6"]), \
             patch("orchestrator.scripts.model_registry.get_free_models", return_value=[free_model]), \
             patch("orchestrator.scripts.model_registry.get_model", side_effect=lambda mid: lookup.get(mid)):
            res, data = self.request("POST", "/api/jobs/j-free/models",
                                     body={"planner": "claude-sonnet-4-6", "builder": "opencode/big-pickle", "free_only": True},
                                     headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data["free_only"])
            self.assertEqual(data["allowed_models"], ["opencode/big-pickle"])
            self.assertIsNone(data["planner"])  # paid override cleared when free_only enabled
            self.assertEqual(data["builder"], "opencode/big-pickle")

            res2, data2 = self.request("POST", "/api/jobs/j-free/models", body={"free_only": False}, headers=UI_HEADERS)
            self.assertEqual(res2.status, 200)
            self.assertFalse(data2["free_only"])
            self.assertIsNone(data2["allowed_models"])

        with patch("orchestrator.project_setup.models_ready_here", return_value=[]), \
             patch("orchestrator.scripts.model_registry.get_free_models", return_value=[free_model]):
            res3, _ = self.request("POST", "/api/jobs/j-free/models", body={"free_only": True}, headers=UI_HEADERS)
            self.assertEqual(res3.status, 400)

    def test_setup_github_create_endpoint(self):
        with patch("orchestrator.new_project.publish_to_github") as mock_pub:
            mock_pub.return_value = {"ok": True, "name": "Create the GitHub repository", "detail": "user/repo", "url": "https://github.com/user/repo"}
            res, data = self.request("POST", "/api/setup/github-create", body={"visibility": "private"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            mock_pub.assert_called_once()

    def test_ptysession_records_stopped(self):
        sess = ui.PtySession("test", "console", "Interactive console", [sys.executable, "-c", "import time; time.sleep(5)"], self.root, {})
        self.assertFalse(sess.stopped)
        sess.stop()
        self.assertTrue(sess.stopping or sess.stopped)  # a quick process can finish stopping before we look
        deadline = time.time() + 5
        while sess.running and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(sess.stopped)
        self.assertTrue(sess.summary()["stopped"])


if __name__ == "__main__":
    unittest.main()


class RouteAliasTests(unittest.TestCase):
    STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"

    def node(self, source: str):
        result = subprocess.run(["node", "-e", f"require(process.argv[1]);\n{source}", str(self.STATIC / "routes.js")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_an_old_address_goes_to_where_the_page_lives_now_keeping_its_query(self):
        out = self.node("""
const R = globalThis.RouteAliases, map = {"test-cases": "tests/cases", "config/chat": "connections?card=chat"};
process.stdout.write(JSON.stringify([
  R.redirect("#/test-cases?q=login&type=security", map), R.redirect("#/test-cases/", map),
  R.redirect("#/config/chat?card=x&y=1", map), R.redirect("#/tests", map), R.redirect("", map), R.redirect("#/nowhere"),
]));""")
        self.assertEqual(out, ["#/tests/cases?q=login&type=security", "#/tests/cases", "#/connections?card=chat&y=1", None, None, None])

    def test_aliases_load_before_the_app_and_route_applies_them_first(self):
        html = (self.STATIC / "index.html").read_text()
        self.assertLess(html.index('src="routes.js"'), html.index('src="app.js"'))
        app = (self.STATIC / "app.js").read_text()
        body = app[app.index("async function route() {"):]
        self.assertLess(body.index("RouteAliases.redirect(location.hash)"), body.index("resolveRoute()"))

    def test_every_settings_link_the_server_sends_opens_a_real_setting(self):
        import re as _re
        sources = (PACKAGE_ROOT / "orchestrator").rglob("*.py")
        routes = {m for p in sources for m in _re.findall(r'"#/config/([a-z0-9-]+)', p.read_text(encoding="utf-8"))}
        self.assertTrue(routes)
        out = subprocess.run(["node", "--require", HTML_JS, "-e",
                              f"require(process.argv[1]); process.stdout.write(JSON.stringify({json.dumps(sorted(routes))}"
                              ".filter((id) => !globalThis.ConfigurationPages.find(id))));",
                              str(self.STATIC / "configuration.js")], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [], "server links to settings that don't exist")


class MenuParityTests(unittest.TestCase):
    """The web Configuration menu and the terminal console's Configuration menu use the same groups and names."""
    STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"
    # Settings both menus have: registry id -> the console letter that opens it.
    SHARED = {"firebase": "D", "models": "M", "ai-instructions": "I",
              "fleet": "F", "updates": "U", "email": "E"}

    def registry(self):
        out = subprocess.run(["node", "--require", HTML_JS, "-e", "require(process.argv[1]); const P = globalThis.ConfigurationPages;"
                              "process.stdout.write(JSON.stringify(P.groups('owner')))", str(self.STATIC / "configuration.js")],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def console_menu(self):
        source = (PACKAGE_ROOT / "orchestrator" / "scripts" / "dev_console.py").read_text(encoding="utf-8")
        start = source.index("def handle_configuration_menu(")
        menu = source[start:source.index("get_choice_prompt(", start)]
        return re.sub(r"\\033\[[0-9;]*m", "", menu)

    def test_shared_settings_have_the_same_name_and_group_in_both_menus(self):
        menu = self.console_menu()
        headings = re.findall(r"--- (.+?) ---", menu)
        for group in self.registry():
            for entry in group["entries"]:
                letter = self.SHARED.get(entry["id"])
                if not letter:
                    continue
                self.assertIn(f"[{letter}] {entry['label']}", menu, entry["id"])
                # ...under the same heading: the last heading printed before the option
                before = menu[:menu.index(f"[{letter}] {entry['label']}")]
                self.assertEqual(re.findall(r"--- (.+?) ---", before)[-1], group["label"].replace("&amp;", "&"), entry["id"])
        shared_groups = {g["label"].replace("&amp;", "&") for g in self.registry() if any(e["id"] in self.SHARED for e in g["entries"])}
        self.assertTrue(shared_groups <= set(headings))

    def test_moved_settings_have_one_home_and_old_links_land_there(self):
        aliases = (self.STATIC / "routes.js").read_text()
        for old, new in (("setup-checklist", "checkup"), ("readiness", "checkup"), ("config/audit", "checkup"), ("config/self-tests", "checkup"),
                         ("config/setup-wizard", "checkup"), ("config/chat", "connections?card=chat"), ("config/api-keys", "config/ai"),
                         ("config/documentation", "help"), ("config/archived-jobs", "?filter=archived"), ("test-cases", "tests/cases")):
            self.assertIn(f'"{old}": "{new}"', aliases, old)
        html = (self.STATIC / "index.html").read_text()
        self.assertNotIn('id="nav-checkup"', html)
        self.assertIn('fab.hidden = true;', app := (self.STATIC / "app.js").read_text())
        app = (self.STATIC / "app.js").read_text()
        connections = app[app.index("pages.connections = async"):]
        self.assertIn('const config = owner ? await api("config").catch(() => null) : null;', connections)  # owners only
        self.assertIn("const hook = config?.webhook;", connections)
        self.assertIn("data-owner-only", (self.STATIC / "configuration.js").read_text().split("function chatCard")[1][:200])


class SidebarLayoutTests(unittest.TestCase):
    STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"

    def test_most_used_pages_lead_and_set_once_settings_sit_under_settings(self):
        html = (self.STATIC / "index.html").read_text()
        main = html[html.index('<nav class="nav" id="nav"'):html.index("</nav>", html.index('<nav class="nav" id="nav"'))]
        self.assertEqual(re.findall(r'data-route="([a-z-]+)"', main), ["home", "activity", "product"])  # epics are the second half of Product
        tabbar = html[html.index('<nav class="tabbar"'):]
        self.assertEqual(re.findall(r'data-route="([a-z-]+)"', tabbar[:tabbar.index("</nav>")]), ["home", "product", "new", "activity", "tests"])
        out = subprocess.run(["node", "--require", HTML_JS, "-e", "require(process.argv[1]);"
                              "process.stdout.write(JSON.stringify(globalThis.ConfigurationPages.groups('owner')[0]))",
                              str(self.STATIC / "configuration.js")], capture_output=True, text=True)
        first = json.loads(out.stdout)
        self.assertEqual((first["label"], [e["route"] for e in first["entries"]]), ("Project", ["#/checkup", "#/git", "#/connections", "#/config/verification"]))


class ConnectionsAndModalLayoutConsistencyTests(unittest.TestCase):
    STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"

    def test_container_padding_design_standard_enforces_consistency(self):
        css = (self.STATIC / "style.css").read_text()
        # Canonical 4-tier container vertical rhythm tokens declared in :root
        self.assertIn("--container-pad-x: var(--space-5);", css)
        self.assertIn("--container-pad-y: var(--space-4);", css)
        self.assertIn("--container-header-y: var(--space-3);", css)
        self.assertIn("--container-title-gap: var(--space-3);", css)
        self.assertIn("--container-sub-gap: var(--space-2);", css)
        self.assertIn("--container-section-gap: var(--space-4);", css)
        # Mobile responsive overrides for container vertical rhythm tokens
        self.assertIn("--container-pad-x: var(--space-4);", css)
        self.assertIn("--container-pad-y: var(--space-3);", css)
        self.assertIn("--container-title-gap: var(--space-2-5);", css)
        self.assertIn("--container-section-gap: var(--space-3);", css)
        # Cards, rows, and stacks use canonical container vertical rhythm tokens
        self.assertIn("padding: var(--container-header-y) var(--container-pad-x);", css)
        self.assertIn(".card-b { padding: var(--container-pad-y) var(--container-pad-x); }", css)
        self.assertIn(".card-b.stack { gap: var(--container-section-gap); }", css)
        self.assertIn("padding: var(--space-3) var(--container-pad-x);", css)
        # Hero, banners, run status, notices, project/account cards, dialogs, and stats use the standard
        self.assertIn(
            ".status-card {\n  display: flex;\n  flex-direction: column;\n  gap: var(--container-section-gap);\n  min-width: 0;\n  padding: var(--container-pad-y) var(--container-pad-x);",
            css,
        )
        self.assertIn(".job-steer { display: flex; flex-direction: column; gap: var(--container-sub-gap); }", css)
        self.assertIn("padding-top: var(--container-section-gap); border-top: 1px solid var(--divider);", css)
        self.assertIn("--dialog-padding: var(--container-pad-y) var(--container-pad-x);", css)
        self.assertIn("--dialog-gap: var(--container-title-gap);", css)
        # Connections cards explicitly enforce container padding consistency
        self.assertIn(".conn-card .card-b,", css)
        self.assertIn('body[data-page="connections"] .card-b,', css)
        # No newly introduced undefined CSS custom properties for container tokens
        defined = set(re.findall(r"(--container-[a-z0-9-]+):", css))
        used = set(re.findall(r"var\((--container-[a-z0-9-]+)", css))
        self.assertEqual(used - defined, set())

    def test_modal_on_mobile_is_contained_and_does_not_bleed_off_edges(self):
        css = (self.STATIC / "style.css").read_text()
        # Form inputs selector includes input[type=date] with min-width: 0 and box-sizing: border-box
        self.assertIn("input[type=date]", css)
        self.assertIn("min-width: 0;", css)
        # Mobile dialog does not use narrow 12px margins that bleed off screen
        self.assertNotIn("width: calc(100vw - 2 * var(--space-3));", css)
        # Dialog is bounded by safe viewport margins and safe area insets
        self.assertIn("calc(100vw - 2 * var(--space-5)", css)
        self.assertIn("overflow-x: hidden;", css)
        # Dialog body is constrained with box-sizing and overflow containment
        self.assertIn("#dialog-body {\n  overflow-y: auto;\n  overflow-x: hidden;\n  min-height: 0;\n  min-width: 0;\n  max-width: 100%;", css)

    def test_new_job_log_picker_label_is_attach_logs(self):
        js = (self.STATIC / "app.js").read_text()
        self.assertIn('<fieldset class="field nj-logs"><span>Attach logs</span>', js)
        self.assertNotIn('<fieldset class="field nj-logs"><span>Logs', js)

    def test_connections_page_includes_recommended_installs_section(self):
        js = (self.STATIC / "app.js").read_text()
        css = (self.STATIC / "style.css").read_text()
        self.assertIn('id="recommended-installs"', js)
        self.assertIn("Recommended installs", js)
        self.assertIn("Mobile portals", js)
        self.assertIn("Shellfish", js)
        self.assertIn("https://shellfish.app", js)
        self.assertIn("Shelldrop", js)
        self.assertIn("https://shelldrop.app", js)
        self.assertIn("Recommended MCP servers", js)
        for mcp in ("superpowers", "cruft-code-sweep", "context7", "openspec", "github", "xcodebuild", "xcodediagnostics", "swiftlens", "mcp-ssh-manager", "rea"):
            self.assertIn(mcp, js)
        self.assertIn("brew install node", js)
        self.assertIn(".rec-section-header", css)
        self.assertIn(".rec-callout", css)


class KeychainUnlockTests(ServerTestCase):
    def test_keychain_unlock_requires_owner(self):
        with patch.object(ui.UIHandler, "_is_owner", return_value=False):
            res, data = self.request("POST", "/api/keychain/unlock", body={"password": "secret"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 403)

    def test_keychain_unlock_requires_password(self):
        res, data = self.request("POST", "/api/keychain/unlock", body={"password": ""}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        self.assertIn("Password is required", data.get("error", ""))

    def test_keychain_unlock_success_saves_secrets_file(self):
        secrets_file = self.root / ".secrets" / "project-secrets.zsh"
        with patch("shutil.which", return_value=None):
            res, data = self.request("POST", "/api/keychain/unlock", body={"password": "MySuperSecret$123'\""}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertTrue(secrets_file.exists())
            content = secrets_file.read_text(encoding="utf-8")
            self.assertIn("KEYCHAIN_PASSWORD=", content)
            self.assertEqual(os.environ.get("KEYCHAIN_PASSWORD"), "MySuperSecret$123'\"")

    def test_keychain_unlock_failure_from_security_raises(self):
        with patch("shutil.which", return_value="/usr/bin/security"), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=1, stderr="Authentication failed")):
            res, data = self.request("POST", "/api/keychain/unlock", body={"password": "wrong"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 400)
            self.assertIn("Authentication failed", data.get("error", ""))

    def test_static_keychain_guidance_and_ui_present(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn("macOS Keychain is locked", js)
        self.assertIn("keychain-unlock-form", js)
        self.assertIn("keychain/unlock", js)
        self.assertIn("function runRecovery(", js)  # what a run of a job offers is the job's to say, not a replay of the run
        self.assertIn("Back to job", js)
        self.assertIn("wireKeychainUnlock", js)
        self.assertIn(".secrets/project-secrets.zsh", js)
        self.assertIn("Stored strictly locally", js)
        self.assertIn("security unlock-keychain", js)
        self.assertIn("security set-key-partition-list", js)
        self.assertIn(".term-wrap.term-empty", css)
        self.assertIn(".term-wrap.run-failed .term", css)

    def test_run_failure_guidance_evaluates_keychain_and_job_preservation(self):
        script = """
const fs = require('fs');
const assert = require('assert');
const code = fs.readFileSync(process.argv[1], 'utf8');
globalThis.act = (action, obj) => `data-action="${action}" data-params='${JSON.stringify(obj || {})}'`;
globalThis.esc = (s) => s;
globalThis.current = { page: 'run' };
globalThis.stoppingRuns = new Set();
eval(code.slice(code.indexOf('function splitJobTitle'), code.indexOf('\\n}', code.indexOf('function splitJobTitle')) + 2));
eval(code.slice(code.indexOf('function planMade'), code.indexOf('function openImageModal')));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
eval(code.slice(code.indexOf('function runFailureGuidance'), code.indexOf('function runStatus')));

const hdr1 = runHeader({ id: 'r1', running: false, job: 'job-123', action: 'execute', title: 'Build' });
assert(!hdr1.actions.includes('#i-refresh'), 'A run of a job has no generic rerun icon: the state of the job says what to do next');
assert(!hdr1.actions.includes('data-action="execute"'), 'it would replay an action the job may have moved past');
const hdr0 = runHeader({ id: 'r0', running: false, action: 'build', title: 'Build' });
assert(hdr0.actions.includes('aria-label="Rerun"') && hdr0.actions.includes('#i-refresh'), 'A build that belongs to no job can still be run again');

const res1 = runFailureGuidance({
  exit_code: 1,
  error_summary: "SecKeychainUnlock: User interaction is not allowed",
  job: "job-123",
  action: "execute"
});
assert.equal(res1.isKeychain, true);
assert.equal(res1.title, "macOS Keychain is locked");
assert(!res1.action.includes("Rerun job"), "Rerun job moved to header icon");
assert(res1.secondary.includes("#/jobs/job-123"), "Back link preserves job");
assert(res1.secondary.includes("Back to job"), "Back label specifies job");

const res2 = runFailureGuidance({
  exit_code: 1,
  error_summary: "fatal: compilation error in main.swift",
  job: "job-456",
  action: "execute"
});
assert.equal(res2.title, "The run couldn't finish");
assert.equal(res2.detail, "fatal: compilation error in main.swift", "words that already say it are kept");
const failedNew = runFailureGuidance({ id: "n1", exit_code: 1, action: "new_job", error_summary: "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)" });
assert.equal(failedNew.title, "Couldn't create the job");
assert(failedNew.action.includes("#/planning/n1") && !failedNew.secondary, "one way on, and no button to have the error explained");
for (const [raw, said] of [
  ["json.decoder.JSONDecodeError: settings.json is empty: line 1 column 1 (char 0)", /^settings\\.json is empty\\. Check/],
  ["json.decoder.JSONDecodeError: job-1.json isn't valid JSON: line 4 column 2 (char 80)", /^job-1\\.json is damaged/],
  ["json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)", /got nothing it could read/],
  ["PermissionError: [Errno 13] Permission denied: '/a/b/output'", /allowed to open or change output\\./],
  ["zsh:1: operation not permitted: /a/.orchestrator/output", /allowed to open or change output\\./],
  ["FileNotFoundError: [Errno 2] No such file or directory: 'git'", /^git wasn't found/],
  ["subprocess.CalledProcessError: Command '['git', 'fetch', 'origin']' returned non-zero exit status 1.", /failed: git fetch origin\\./],
  ["Traceback (most recent call last):\\n  File \\"x.py\\"\\nKeyError: 'plan'", /fault in its own code/],
  ["subprocess.TimeoutExpired: Command 'x' timed out", /took too long/],
  ["RuntimeError: No planner is available", /^No planner is available$/],
  ["RuntimeError: No eligible machines available for scheduling.\\nIneligible machines:\\n  - local: No compatible models found on machine local (machine models: codex; allowed models: pool).", /^None of the AI models this job may use/],
]) {
  assert.match(plainRunError(raw), said);
  assert.doesNotMatch(plainRunError(raw), /Error:|line \\d|run details/i);
}
assert(!res2.action.includes("Rerun job"), "Execution error omits full Rerun job button");
assert(!res2.secondary.includes("#/jobs/job-456"), "Execution error omits back to job link");
"""
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_historical_run_auto_recovers_terminal_and_status(self):
        js = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("attachSavedTerminal", js)
        self.assertIn("saved_log_text", js)
        self.assertIn("is_saved", js)
        self.assertIn("api(`file?path=${encodeURIComponent(saved.log)}`)", js)


class AutoRecoveryTests(ServerTestCase):
    def test_recovery_requires_owner(self):
        with patch.object(ui.UIHandler, "_is_owner", return_value=False):
            res, data = self.request("POST", "/api/recovery/clean-build-cache", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 403)

    def test_recovery_unknown_action(self):
        res, data = self.request("POST", "/api/recovery/invalid-action", body={}, headers=UI_HEADERS)
        self.assertEqual(res.status, 404)
        self.assertIn("Unknown recovery action", data.get("error", ""))

    def test_recovery_clean_build_cache(self):
        build_dir = self.root / ".build"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test.o").write_text("dummy")

        tmp_dd = Path(f"/tmp/{self.root.name.lower()}_orchestrator_dd")
        tmp_dd.mkdir(parents=True, exist_ok=True)
        (tmp_dd / "build.db").write_text("sqlite")

        with patch("shutil.which", return_value=None):
            res, data = self.request("POST", "/api/recovery/clean-build-cache", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertFalse(build_dir.exists())
            self.assertFalse(tmp_dd.exists())

    def test_recovery_resolve_packages(self):
        pkg_file = self.root / "Package.swift"
        pkg_file.write_text("// swift-tools-version: 5.9\n")
        with patch("shutil.which", return_value="/usr/bin/swift"), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="Resolved packages")):
            res, data = self.request("POST", "/api/recovery/resolve-packages", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))

    def test_recovery_reset_simulator(self):
        with patch("shutil.which", return_value="/usr/bin/xcrun"), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0)):
            res, data = self.request("POST", "/api/recovery/reset-simulator", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertIn("iOS Simulator", data.get("message", ""))

    def test_recovery_git_stash(self):
        with patch("shutil.which", return_value="/usr/bin/git"), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="Saved working directory and index state")):
            res, data = self.request("POST", "/api/recovery/git-stash", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertIn("Local changes stashed", data.get("message", ""))

    def test_recovery_git_prune_worktrees(self):
        wt_dir = self.root / ".git" / "worktrees" / "wt1"
        wt_dir.mkdir(parents=True, exist_ok=True)
        locked_file = wt_dir / "locked"
        locked_file.write_text("reason: busy")

        with patch("shutil.which", return_value="/usr/bin/git"), \
             patch("subprocess.run", return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="Pruning worktrees")):
            res, data = self.request("POST", "/api/recovery/git-prune-worktrees", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertFalse(locked_file.exists())

    def test_recovery_reclaim_space(self):
        fake_dd = self.root / "fake_dd"
        fake_dd.mkdir(parents=True, exist_ok=True)
        (fake_dd / f"{self.root.name}-xyz").mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {"XCODE_DERIVED_DATA_PATH": str(fake_dd), "ORCHESTRATOR_TESTING": "1"}):
            res, data = self.request("POST", "/api/recovery/reclaim-space", body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200)
            self.assertTrue(data.get("ok"))
            self.assertIn("Reclaimed disk space", data.get("message", ""))

    def test_disk_space_modal_inventory_and_cleanup_are_separate(self):
        cache = {"id": "cache-a", "name": "App", "bytes": 512}
        from orchestrator.disk_space import CacheBusyError

        with patch("orchestrator.disk_space.cache_candidates", return_value=[cache]) as inventory, \
             patch("orchestrator.disk_space.clear_caches", return_value=(["App"], [])) as clear:
            response, data = self.request("GET", "/api/recovery/disk-space")
            self.assertEqual(response.status, 200)
            self.assertEqual(data["caches"], [])
            inventory.assert_not_called()
            response, data = self.request("GET", "/api/recovery/disk-space?caches=1")
            self.assertEqual(response.status, 200)
            self.assertEqual(data["caches"], [cache])
            clear.assert_not_called()
            clear.side_effect = CacheBusyError("Close Xcode first.")
            response, _ = self.request("POST", "/api/recovery/disk-space", body={"caches": ["cache-a"]}, headers=UI_HEADERS)
            self.assertEqual(response.status, 409)
            clear.reset_mock(side_effect=True)
            response, data = self.request("POST", "/api/recovery/disk-space", body={"caches": ["cache-a"]}, headers=UI_HEADERS)
            self.assertEqual(response.status, 200)
            self.assertEqual(data["removed"], ["App"])
            self.assertIn("free_bytes", data)
            clear.assert_called_once_with(self.root, ["cache-a"])

    def test_disk_cleanup_points_to_the_assigned_ssh_machine(self):
        job_id = "20260922-bug-1"
        job_path = ui.resolve_job_path(self.root, job_id)
        ui.write_json_file(job_path, {**ui.read_json_file(job_path), "assigned_machine": "air"})
        ui.write_json_file(self.root / ".orchestrator" / "config" / "machines.json",
                           {"machines": [{"name": "air", "execution_mode": "ssh"}]})
        with patch("orchestrator.disk_space.clear_caches") as clear, \
             patch("orchestrator.disk_space.cache_candidates") as inventory:
            response, data = self.request("GET", f"/api/recovery/disk-space?job={job_id}&caches=1")
            self.assertEqual(response.status, 200)
            self.assertEqual(data["remote_machine"], "air")
            inventory.assert_not_called()
            response, _ = self.request("POST", "/api/recovery/disk-space",
                                       body={"job": job_id, "caches": ["cache-a"]}, headers=UI_HEADERS)
            self.assertEqual(response.status, 409)
            clear.assert_not_called()

    def test_api_key_update_and_child_env(self):
        res, data = self.request("POST", "/api/config/keys", body={"id": "anthropic_api_key", "value": "sk-ant-test1234"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("ok"))
        self.assertEqual(os.environ.get("ANTHROPIC_API_KEY"), "sk-ant-test1234")
        child_env = self.server.child_env()
        self.assertEqual(child_env.get("ANTHROPIC_API_KEY"), "sk-ant-test1234")

    def test_frontend_auto_recovery_guidance_and_buttons(self):
        script = """
const fs = require('fs');
const assert = require('assert');
const code = fs.readFileSync(process.argv[1], 'utf8');
globalThis.act = (action, obj) => `data-action="${action}" data-params='${JSON.stringify(obj || {})}'`;
globalThis.attrJSON = (o) => JSON.stringify(o);
globalThis.esc = (s) => s;
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
eval(code.slice(code.indexOf('function runFailureGuidance'), code.indexOf('function runStatus')));

// 1. Build cache lock
const g1 = runFailureGuidance({ exit_code: 1, error_summary: "fatal error: database is locked in build.db", job: "j1", action: "build" });
assert.equal(g1.recoveryAction, "clean-build-cache");
assert(g1.action.includes('data-recover="clean-build-cache"'));

// 2. Package resolution
const g2 = runFailureGuidance({ exit_code: 1, error_summary: "Package.resolved file is corrupted or out of date", job: "j1", action: "execute" });
assert.equal(g2.recoveryAction, "resolve-packages");
assert(g2.action.includes('data-recover="resolve-packages"'));

// 3. Simulator freeze
const g3 = runFailureGuidance({ exit_code: 1, error_summary: "CoreSimulator.bridge error: Unable to boot device in current state", job: "j1", action: "test" });
assert.equal(g3.recoveryAction, "reset-simulator");
assert(g3.action.includes('data-recover="reset-simulator"'));

// 4. Git dirty conflict
const g4 = runFailureGuidance({ exit_code: 1, error_summary: "error: Your local changes to the following files would be overwritten by checkout", job: "j1", action: "execute" });
assert.equal(g4.recoveryAction, "git-stash");
assert(g4.action.includes('data-recover="git-stash"'));

// 5. Worktree locked
const g5 = runFailureGuidance({ exit_code: 1, error_summary: "fatal: 'feature-branch' is already checked out at '/path/.git/worktrees/wt1'", job: "j1", action: "execute" });
assert.equal(g5.recoveryAction, "git-prune-worktrees");
assert(g5.action.includes('data-recover="git-prune-worktrees"'));

// 6. Disk space exhausted
globalThis.state = { disk_low: false }; // The console has room, but the retry computer has not been checked.
const g6 = runFailureGuidance({ exit_code: 1, error_summary: "fatal error: No space left on device while writing cache", job: "j1", action: "build" });
assert.equal(g6.recoveryAction, "disk-space");
assert(g6.action.includes('data-disk-space'));
assert(g6.action.includes('Check disk space'));
assert(!g6.action.includes('Rerun'));
const diskPackage = runFailureGuidance({ exit_code: 1, error_summary: "OSError: [Errno 28] Write failed", action: "package_update", job: "j1" });
assert.equal(diskPackage.recoveryAction, "disk-space");
assert(!diskPackage.action.includes('data-attempt-fix'));

// 7. Missing API key
const g7 = runFailureGuidance({ exit_code: 1, error_summary: "No model is available. Missing api key: anthropic_api_key", job: "j1", action: "execute" });
assert.equal(g7.isApiKey, true);

// 8. GitHub auth missing
const g8 = runFailureGuidance({ exit_code: 1, error_summary: "To authenticate, run: gh auth login", job: "j1", action: "execute" });
assert.equal(g8.isGhAuth, true);
assert(g8.secondary.includes("gh auth login --web"));
"""
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_free_space_counts_as_low_at_the_build_limit(self):
        script = r"""
const assert = require('node:assert/strict');
const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function runDiskSpaceHtml(');
const esc = String;
const limit = 15 * 1024 ** 3;
const state = {disk_required_bytes: limit};
const limitAt = source.indexOf('function diskAtLimit(');
eval(source.slice(limitAt, source.indexOf('\n}', limitAt) + 2).replace('function diskAtLimit', 'globalThis.diskAtLimit = function'));
const render = eval('(' + source.slice(start, source.indexOf('\n}', start) + 2) + ')');
for (const [free, low] of [[limit + 1, false], [limit, true], [limit - 1, true], [0, true], [null, false]]) {
  state.disk_free_bytes = free;
  const html = render();
  assert.match(html, /Space available/);
  assert.equal(html.includes('text-bad'), low);
  assert.equal(diskAtLimit(), low);  // what puts a live run's card, with Free space, above its steps
}
"""
        result = subprocess.run(
            ["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)





class DistributionReadinessTests(unittest.TestCase):
    """The Test Build card and the Tester build setup page show the same readiness, with what's missing."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_a_project_that_is_not_a_phone_app_says_so(self):
        gaps = ui.distribution_gaps(self.root, {})
        self.assertEqual(len(gaps), 1)
        self.assertIn("isn't a phone app", gaps[0])

    def test_a_phone_app_lists_what_is_missing_and_is_ready_when_nothing_is(self):
        (self.root / "App.xcodeproj").mkdir()
        with patch.object(ui.shutil, "which", return_value=None):
            gaps = ui.distribution_gaps(self.root, {})
        self.assertTrue(any("npm install -g firebase-tools" in g for g in gaps))
        self.assertTrue(any("orchestrator wizard" in g for g in gaps))
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "distribute_ios.sh").write_text("#!/bin/sh\n")
        with patch.object(ui.shutil, "which", return_value="/usr/local/bin/firebase"):
            self.assertEqual(ui.distribution_gaps(self.root, {"firebase_distribution": True}), [])
            # turned on in project.json but the script is gone: not ready
            (self.root / "scripts" / "distribute_ios.sh").unlink()
            self.assertEqual(len(ui.distribution_gaps(self.root, {"firebase_distribution": True})), 1)

    def test_both_screens_show_the_gaps(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        self.assertIn("testers.gaps", (static / "app.js").read_text())
        self.assertIn("fb.gaps.map(", (static / "configuration.js").read_text())
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn('firebase = {"configured": not gaps, "gaps": gaps,', server)
        self.assertIn('"gaps": distribution_gaps(root, read_json_file(runtime_dir(root) / "project.json")),', server)
