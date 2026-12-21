"""Use free AI only: the project-wide switch (Configuration › AI) and the places a free-only request could still reach a paid
model (the final check's review, report-only requests sent to Ask AI, the architecture alignment check, job chat)."""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.web import server
from tests import test_web_ui as web_tests

ROOT = Path(__file__).resolve().parents[1]
UI = web_tests.UI_HEADERS
FREE = ["opencode/deepseek-v4-flash-free"]


class SwitchTests(web_tests.ServerTestCase):
    def test_the_switch_is_saved_and_shown(self):
        _, config = self.request("GET", "/api/config")
        self.assertFalse(config["free_only"])
        res, _ = self.request("POST", "/api/config/free-only", body={"enabled": True}, headers=UI)
        self.assertEqual(res.status, 200)
        self.assertTrue(server.project_free_only(self.root))
        self.assertTrue(self.request("GET", "/api/config")[1]["free_only"])
        self.request("POST", "/api/config/free-only", body={"enabled": False}, headers=UI)
        self.assertFalse(server.project_free_only(self.root))

    def test_ask_ai_offers_free_only_and_refuses_the_rest(self):
        self.request("POST", "/api/config/free-only", body={"enabled": True}, headers=UI)
        _, chat = self.request("GET", "/api/chat")
        for tier in ("balanced", "complex"):
            self.assertFalse(chat["tiers"][tier]["available"])
            self.assertIn("free AI only", chat["tiers"][tier]["reason"])
        res, data = self.request("POST", "/api/chat", body={"message": "What is this?", "tier": "balanced"}, headers=UI)
        self.assertEqual(res.status, 400, data)

    def test_a_job_cant_be_switched_off_free_in_a_free_only_project(self):
        (self.root / ".orchestrator" / "jobs" / "j.json").write_text(json.dumps({"job_id": "j", "title": "T", "status": "planned"}))
        self.request("POST", "/api/config/free-only", body={"enabled": True}, headers=UI)
        with mock.patch("orchestrator.project_setup.models_ready_here", return_value=FREE):
            res, data = self.request("POST", "/api/jobs/j/models", body={"free_only": False}, headers=UI)
        self.assertEqual(res.status, 200, data)
        self.assertTrue(data["free_only"])

    def test_job_chat_refuses_rather_than_use_a_paid_model(self):
        (self.root / ".orchestrator" / "jobs" / "j.json").write_text(json.dumps({"job_id": "j", "title": "T", "allowed_models": FREE}))
        with mock.patch.object(server, "free_models_allowed", return_value=[]):
            res, data = self.request("POST", "/api/jobs/j/chat", body={"message": "Why?"}, headers=UI)
        self.assertEqual(res.status, 400, data)
        self.assertIn("free AI only", str(data))


class HelperTests(unittest.TestCase):
    def test_when_free_models_are_required(self):
        with mock.patch.object(server, "project_free_only", return_value=False):
            self.assertIsNone(server.free_models_allowed(Path("."), {"allowed_models": ["claude-opus-4-8"]}))
            with mock.patch("orchestrator.project_setup.models_ready_here", return_value=FREE):
                self.assertEqual(server.free_models_allowed(Path("."), {"allowed_models": FREE}), FREE)   # a free-only job
        with mock.patch.object(server, "project_free_only", return_value=True), \
             mock.patch("orchestrator.project_setup.models_ready_here", return_value=[]):
            self.assertEqual(server.free_models_allowed(Path(".")), [])                                  # applies, none ready

    def test_every_new_job_is_free_only_in_a_free_only_project(self):
        import inspect
        from orchestrator.web import routes_planning, routes_projects
        source = inspect.getsource(server.build_new_job)
        self.assertIn('if params.get("free") or project_free_only(root):', source)
        self.assertIn("allow = srv.free_models_allowed(root)", inspect.getsource(routes_planning._architecture_audit))
        self.assertIn('if body.get("free") or srv.project_free_only(root):', inspect.getsource(routes_projects._new_job_interpret))


class FreshProcessTests(unittest.TestCase):
    def test_the_free_only_check_works_in_a_freshly_started_server(self):
        # orchestrator.scripts.llm needs the scripts folder on sys.path, which a fresh server doesn't have; the check reads the
        # model registry instead (the job's Choose models… free-only toggle used llm and could fail the same way)
        code = ("from orchestrator.web import server as s; "
                "print(s.only_free_models(['opencode/deepseek-v4-flash-free']), s.only_free_models(['claude-opus-4-8']), s.only_free_models([]))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["True", "False", "False"])


class FinalReviewTests(unittest.TestCase):
    def test_the_final_review_keeps_the_jobs_model_limits(self):
        sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
        import final_check
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(final_check, "OUTPUT_DIR", Path(tmp)):
            final_check.review({"job_id": "mp", "title": "M", "outcome_base": "main", "allowed_models": FREE, "reviewer": FREE[0]},
                               "abc123", run=lambda *a, **k: None)
            written = json.loads((Path(tmp) / "mp" / "final_review_job.json").read_text())
        self.assertEqual(written["allowed_models"], FREE)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_the_configuration_card_and_the_new_job_box(self):
        cfg = (ROOT / "orchestrator" / "web" / "static" / "configuration.js").read_text()
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {}; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('  function freeOnlyCard('), src.indexOf('  function desktopCard(')), ctx);
console.log(JSON.stringify([vm.runInContext('freeOnlyCard({ free_only: true })', ctx), vm.runInContext('freeOnlyCard({})', ctx)]));"""
        out = subprocess.run(["node", "-e", harness, str(ROOT / "orchestrator" / "web" / "static" / "configuration.js")], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        on, off = json.loads(out.stdout)
        self.assertIn('role="switch" data-free-only-toggle checked><span>On</span>', on)
        self.assertIn('role="switch" data-free-only-toggle><span>Off</span>', off)
        self.assertIn("${owner ? freeOnlyCard(state) : \"\"}", cfg)
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        composer = (ROOT / "orchestrator" / "web" / "static" / "create-composer.js").read_text()
        self.assertIn('name="free"${(projectFreeOnly || free) ? " checked" : ""}${projectFreeOnly ? " disabled" : ""}', composer)
        self.assertIn('free: f.has("free") || projectFreeOnly', app)
        self.assertIn('...(f.has("free") || projectFreeOnly ? { tier: "free" } : {})', app)
        self.assertIn("let saved = opts.tier || \"\";", app)
        self.assertIn('{part: "free-only", body: {enabled}}', app)


if __name__ == "__main__":
    unittest.main()
