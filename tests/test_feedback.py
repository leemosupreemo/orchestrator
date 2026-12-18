"""Tests for the feedback button, modal dialog, and backend submission endpoint."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from orchestrator.web import server as ui

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
FEEDBACK_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "feedback.js"
INDEX_HTML = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html"
STYLE_CSS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css"
APP_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"


class FeedbackFrontendFileTests(unittest.TestCase):
    """Verify frontend code conforms to the spot-the-difference design and requirements."""

    def test_constants_and_email_delivery(self):
        js = FEEDBACK_JS.read_text(encoding="utf-8")
        self.assertIn("support@thejauntcompany.com", js)
        self.assertIn("[Orchestrator Feedback]", js)
        # Background submission without launching local mail clients
        self.assertNotIn("mailto:", js)
        # Avoid autofocus that causes jumpy viewport behavior
        self.assertNotIn("autoFocus", js)

    def test_modal_ui_copy_and_layout(self):
        js = FEEDBACK_JS.read_text(encoding="utf-8")
        self.assertIn("How can we improve?", js)
        self.assertIn("Share an issue, suggestion or idea with our team.", js)
        self.assertNotIn("Write something above to send.", js)
        self.assertIn("Send feedback", js)
        self.assertNotIn("I improved Orchestrator itself, tag it to attach", js)
        self.assertIn("Selected improvements win a prize", js)
        self.assertNotIn("feedback-tab-improve", js)  # no separate Improve tab
        self.assertNotIn("Prize Challenge", js)
        self.assertIn("Suggest a feature", js)
        self.assertIn("We’ll only use this to follow up on your feedback.", js)
        self.assertIn("Couldn’t send your feedback. Please try again.", js)
        self.assertIn("Thanks for your feedback!", js)
        # Emoji satisfaction prompt choices
        self.assertIn("Enjoying Orchestrator?", js)
        self.assertIn("Could be better", js)
        self.assertIn("Enjoying it", js)
        self.assertIn("🙁", js)
        self.assertIn("😍", js)
        # Status / delivery views
        self.assertIn("Thank You!", js)
        self.assertIn("Couldn't Send", js)
        self.assertIn("Try Again", js)
        self.assertIn("Done", js)

    def test_index_html_integration(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertNotIn('id="feedback-btn"', html)
        self.assertNotIn('id="auto-improve-btn"', html)  # improving Orchestrator lives inside Feedback now
        self.assertIn('id="feedback-dialog"', html)
        self.assertIn('id="i-feedback"', html)
        self.assertIn('id="i-sparkle"', html)
        self.assertIn('src="feedback.js"', html)

    def test_style_css_integration(self):
        css = STYLE_CSS.read_text(encoding="utf-8")
        self.assertIn(".feedback-dialog", css)
        self.assertIn(".feedback-card", css)
        self.assertIn(".feedback-close-btn", css)
        self.assertIn(".feedback-title", css)
        self.assertIn(".feedback-textarea", css)
        self.assertIn(".feedback-submit-btn", css)
        self.assertIn(".feedback-improve-box", css)
        self.assertIn(".feedback-job-list", css)
        self.assertNotIn(".feedback-type-tab", css)
        self.assertIn(".feedback-fields-stack", css)
        self.assertIn(".prize-card", css)

    def test_app_js_integration(self):
        app = APP_JS.read_text(encoding="utf-8")
        self.assertIn("#help-feedback-btn", app)
        self.assertNotIn("#auto-improve-btn", app)
        self.assertIn("Auto-improve Orchestrator", app)  # the page is still there, reached from Help and the palette
        self.assertIn("Feedback.open", app)
        self.assertIn("Send feedback", app)
        self.assertIn("#help-feature-btn", app)
        self.assertIn("#help-create-improve-job-btn", app)
        self.assertIn("#help-submit-improvement-btn", app)
        self.assertIn("Suggest missing feature", app)
        self.assertIn("Improve Orchestrator (Win a Prize!)", app)


@unittest.skipUnless(shutil.which("node"), "node is needed to run frontend module tests")
class FeedbackNodeModuleTests(unittest.TestCase):
    """Test feedback.js logic under Node.js."""

    def run_js(self, body: str) -> dict:
        script = f"""
const Feedback = require(process.argv[1]);
{body}
"""
        res = subprocess.run(["node", "-e", script, str(FEEDBACK_JS)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_module_exports(self):
        out = self.run_js("""
console.log(JSON.stringify({
  email: Feedback.SUPPORT_EMAIL,
  prefix: Feedback.FEEDBACK_SUBJECT_PREFIX,
  hasSubmit: typeof Feedback.submitFeedback === 'function',
  hasFlush: typeof Feedback.flushQueuedFeedback === 'function',
  hasOpen: typeof Feedback.open === 'function',
  hasClose: typeof Feedback.close === 'function'
}));
""")
        self.assertEqual(out["email"], "support@thejauntcompany.com")
        self.assertEqual(out["prefix"], "[Orchestrator Feedback]")
        self.assertTrue(out["hasSubmit"])
        self.assertTrue(out["hasFlush"])
        self.assertTrue(out["hasOpen"])
        self.assertTrue(out["hasClose"])

    def test_submit_feedback_validation_and_reporting(self):
        out = self.run_js("""
(async () => {
  let emptyError = false;
  try {
    await Feedback.submitFeedback({ feedbackText: '   ' });
  } catch (err) {
    emptyError = true;
  }

  // Simulated client success
  const mockApi = async (path, opts) => ({ ok: true, delivered: true, id: '123' });
  const successReport = await Feedback.submitFeedback({
    userName: 'Tester',
    feedbackText: 'Great app!',
    apiClient: mockApi
  });

  // Simulated client queued
  const mockQueued = async (path, opts) => ({ ok: true, delivered: false, id: '456' });
  const queuedReport = await Feedback.submitFeedback({
    userName: 'Tester',
    feedbackText: 'Saved for later',
    apiClient: mockQueued
  });

  console.log(JSON.stringify({ emptyError, successReport, queuedReport }));
})();
""")
        self.assertTrue(out["emptyError"])
        self.assertTrue(out["successReport"]["success"])
        self.assertTrue(out["successReport"]["sent"])
        self.assertFalse(out["successReport"]["queued"])
        self.assertTrue(out["queuedReport"]["success"])
        self.assertFalse(out["queuedReport"]["sent"])
        self.assertTrue(out["queuedReport"]["queued"])

    def test_submit_improvement_payload(self):
        out = self.run_js("""
(async () => {
  let capturedOpts = null;
  const mockApi = async (path, opts) => {
    capturedOpts = opts;
    return { ok: true, delivered: true, id: 'imp-789' };
  };
  const report = await Feedback.submitFeedback({
    userName: 'Contributron',
    contactEmail: 'prize_winner@example.com',
    category: 'improve_orchestrator',
    title: 'Parallel Runner Caching',
    jobId: 'job-999',
    explanation: 'Added memory cache for faster replans',
    apiClient: mockApi
  });

  const parsedBody = typeof capturedOpts.body === "string" ? JSON.parse(capturedOpts.body) : capturedOpts.body;
  console.log(JSON.stringify({ report, parsedBody }));
})();
""")
        self.assertTrue(out["report"]["success"])
        self.assertEqual(out["parsedBody"]["category"], "improve_orchestrator")
        self.assertEqual(out["parsedBody"]["contactEmail"], "prize_winner@example.com")
        self.assertEqual(out["parsedBody"]["title"], "Parallel Runner Caching")
        self.assertEqual(out["parsedBody"]["jobId"], "job-999")
        self.assertEqual(out["parsedBody"]["explanation"], "Added memory cache for faster replans")

    def test_attached_jobs_travel_with_the_submission(self):
        out = self.run_js("""
(async () => {
  let body = null;
  const mockApi = async (path, opts) => { body = opts.body; return { ok: true, delivered: true }; };
  await Feedback.submitFeedback({ userName: 'A', feedbackText: 'x', category: 'improve_orchestrator', contactEmail: 'a@b.co',
    jobId: 'job-1', jobIds: ['job-1', ' job-2 ', '', 'job-3'], apiClient: mockApi });
  const parsed = typeof body === 'string' ? JSON.parse(body) : body;
  let plain = null;
  await Feedback.submitFeedback({ userName: 'A', feedbackText: 'x', apiClient: async (p, o) => { plain = o.body; return { ok: true }; } });
  console.log(JSON.stringify({ ids: parsed.jobIds, plain: (typeof plain === 'string' ? JSON.parse(plain) : plain).jobIds }));
})();
""")
        self.assertEqual(out["ids"], ["job-1", "job-2", "job-3"])
        self.assertEqual(out["plain"], [])

    def test_flush_queued_feedback(self):
        out = self.run_js("""
(async () => {
  const fakeStorage = {
    _data: {},
    getItem(k) { return this._data[k] || null; },
    setItem(k, v) { this._data[k] = String(v); },
    removeItem(k) { delete this._data[k]; }
  };
  global.localStorage = fakeStorage;
  fakeStorage.setItem('orchestrator_queued_feedback', JSON.stringify([
    { feedbackText: 'Queue item 1', userName: 'User 1' },
    { feedbackText: 'Queue item 2', userName: 'User 2' }
  ]));

  let sentCount = 0;
  const mockApi = async (path, opts) => {
    sentCount++;
    return { ok: true, delivered: true };
  };

  const result = await Feedback.flushQueuedFeedback(mockApi);
  const remaining = fakeStorage.getItem('orchestrator_queued_feedback');
  console.log(JSON.stringify({ result, sentCount, remaining }));
})();
""")
        self.assertEqual(out["sentCount"], 2)
        self.assertEqual(out["result"]["flushed"], 2)
        self.assertEqual(out["result"]["remaining"], 0)
        self.assertIsNone(out["remaining"])


class FeedbackBackendTests(unittest.TestCase):
    """Test backend dispatch_feedback helper and persistence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "project"
        self.root.mkdir(parents=True)
        (self.root / ".orchestrator").mkdir(parents=True)
        (self.root / ".orchestrator" / "project.json").write_text(json.dumps({"project_name": "Demo"}))
        self.env_patcher = patch.dict(os.environ, {"RESEND_API_KEY": ""}, clear=False)
        self.env_patcher.start()
        self.urlopen_patcher = patch("urllib.request.urlopen")
        self.mock_urlopen = self.urlopen_patcher.start()

    def tearDown(self):
        self.urlopen_patcher.stop()
        self.env_patcher.stop()
        self.tmp.cleanup()

    def test_dispatch_feedback_requires_text(self):
        with self.assertRaises(ui.UIError) as ctx:
            ui.dispatch_feedback(self.root, {"feedbackText": "   "})
        self.assertIn("Feedback text is required", str(ctx.exception))

    def test_dispatch_feedback_writes_locally_and_tracks_analytics(self):
        with patch("orchestrator.analytics.track_event") as mock_track:
            res = ui.dispatch_feedback(self.root, {
                "userName": "Alice",
                "feedbackText": "Loved the prompt diffing",
                "platform": "macOS Web",
                "appVersion": "2.1.0"
            })
            self.assertTrue(res["ok"])
            self.assertTrue(res["success"])
            self.assertTrue(res["queued"] or res["delivered"])

            # Verify local persistence in .orchestrator/feedback/feedback.jsonl
            fb_log = self.root / ".orchestrator" / "feedback" / "feedback.jsonl"
            self.assertTrue(fb_log.is_file())
            lines = fb_log.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["userName"], "Alice")
            self.assertEqual(record["feedbackText"], "Loved the prompt diffing")
            self.assertEqual(record["targetEmail"], "support@thejauntcompany.com")

            # Verify analytics event
            mock_track.assert_called()
            event_name, event_props = mock_track.call_args[0][:2]
            self.assertEqual(event_name, "feedback_submitted")
            self.assertEqual(event_props["chars"], len("Loved the prompt diffing"))
            self.assertEqual(event_props["platform"], "macOS Web")

    def test_dispatch_feedback_resend_mocked_success(self):
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen, \
             patch.dict(os.environ, {"RESEND_API_KEY": "re_test_dummy_key"}):
            res = ui.dispatch_feedback(self.root, {
                "userName": "Bob",
                "feedbackText": "Super fast response!"
            })
            self.assertTrue(res["delivered"])
            self.assertFalse(res["queued"])
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args[0][0]
            self.assertEqual(req.full_url, "https://api.resend.com/emails")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["to"], ["support@thejauntcompany.com"])
            self.assertIn("[Orchestrator Feedback]", body["subject"])
            self.assertIn("Bob", body["subject"])

    def test_dispatch_feedback_orchestrator_improvement_mode(self):
        with patch("orchestrator.analytics.track_event") as mock_track:
            res = ui.dispatch_feedback(self.root, {
                "userName": "Dave",
                "category": "improve_orchestrator",
                "title": "Parallel Job Streaming",
                "contactEmail": "dave@example.com",
                "jobId": "job-101",
                "explanation": "Implemented parallel SSE chunks"
            })
            self.assertTrue(res["ok"])
            fb_log = self.root / ".orchestrator" / "feedback" / "feedback.jsonl"
            self.assertTrue(fb_log.is_file())
            record = json.loads(fb_log.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(record["userName"], "Dave")
            self.assertEqual(record["category"], "improve_orchestrator")
            self.assertEqual(record["title"], "Parallel Job Streaming")
            self.assertEqual(record["contactEmail"], "dave@example.com")
            self.assertEqual(record["jobId"], "job-101")
            self.assertEqual(record["explanation"], "Implemented parallel SSE chunks")

    def test_dispatch_feedback_resend_improvement_email_format(self):
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen, \
             patch.dict(os.environ, {"RESEND_API_KEY": "re_test_dummy_key"}):
            res = ui.dispatch_feedback(self.root, {
                "userName": "Dave",
                "category": "improve_orchestrator",
                "title": "Parallel Job Streaming",
                "contactEmail": "dave@example.com",
                "jobId": "job-101",
                "explanation": "Implemented parallel SSE chunks"
            })
            self.assertTrue(res["delivered"])
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args[0][0]
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["to"], ["support@thejauntcompany.com"])
            self.assertIn("[Orchestrator Improvement Submission]", body["subject"])
            self.assertIn("Parallel Job Streaming", body["subject"])
            self.assertIn("Dave", body["subject"])
            self.assertIn("Contact Email: dave@example.com", body["text"])
            self.assertIn("Prize Eligible: YES", body["text"])
            self.assertIn("Local Job ID / Reference: job-101", body["text"])
            self.assertIn("Implemented parallel SSE chunks", body["text"])

    def test_dispatch_feedback_feature_request_mode(self):
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen, \
             patch.dict(os.environ, {"RESEND_API_KEY": "re_test_dummy_key"}):
            res = ui.dispatch_feedback(self.root, {
                "userName": "Eve",
                "category": "feature_request",
                "title": "Dark Mode Support",
                "contactEmail": "eve@example.com",
                "feedbackText": "Please add a dark/light toggle in settings"
            })
            self.assertTrue(res["delivered"])
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args[0][0]
            body = json.loads(req.data.decode("utf-8"))
            self.assertIn("[Orchestrator Feature Request]", body["subject"])
            self.assertIn("Dark Mode Support", body["subject"])
            self.assertIn("Eve", body["subject"])

    def test_dispatch_feedback_enriches_local_job_metadata(self):
        job_id = "job-review-123"
        jobs_dir = ui.jobs_dir(self.root)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / f"{job_id}.json").write_text(json.dumps({
            "title": "Streamline Worker Loop",
            "branch": "ai/job-review-123-streamline",
            "kind": "feature",
            "state": {"label": "Running"}
        }))

        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp

        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen, \
             patch.dict(os.environ, {"RESEND_API_KEY": "re_test_dummy_key"}):
            res = ui.dispatch_feedback(self.root, {
                "userName": "Contributor",
                "category": "improve_orchestrator",
                "jobId": job_id,
                "contactEmail": "contributor@example.com",
                "explanation": "Refactored worker loop"
            })
            self.assertTrue(res["ok"])
            req = mock_urlopen.call_args[0][0]
            body = json.loads(req.data.decode("utf-8"))
            self.assertIn("[Orchestrator Improvement Submission] Streamline Worker Loop - Contributor", body["subject"])
            self.assertIn("Local Job Title: Streamline Worker Loop", body["text"])
            self.assertIn("Local Job Branch: ai/job-review-123-streamline", body["text"])
            self.assertIn("Local Job Kind: feature", body["text"])
            self.assertIn("Local Job State: Running", body["text"])

            # Verify that the local job file is marked as submitted for inclusion
            job_data = json.loads((jobs_dir / f"{job_id}.json").read_text(encoding="utf-8"))
            self.assertTrue(job_data.get("submitted_for_inclusion"))
            self.assertTrue(bool(job_data.get("inclusion_submission_date")))

    def test_an_improvement_can_attach_several_jobs_and_marks_each_submitted(self):
        jobs_dir = ui.jobs_dir(self.root)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        for jid, title in (("job-a", "Faster replans"), ("job-b", "Cache fix")):
            (jobs_dir / f"{jid}.json").write_text(json.dumps({"title": title, "branch": f"ai/{jid}"}))
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.__enter__.return_value = fake_resp
        with patch("urllib.request.urlopen", return_value=fake_resp) as mock_urlopen, \
             patch.dict(os.environ, {"RESEND_API_KEY": "re_test_dummy_key"}):
            res = ui.dispatch_feedback(self.root, {
                "userName": "Dave", "category": "improve_orchestrator", "contactEmail": "dave@example.com",
                "jobId": "job-a", "jobIds": ["job-a", "job-b", "job-a", "", "job-missing"], "explanation": "Two related changes"})
            text = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))["text"]
        self.assertTrue(res["ok"])
        for expected in ("Local Job Title: Faster replans", "Local Job Title: Cache fix", "Local Job ID / Reference: job-missing"):
            self.assertIn(expected, text)
        self.assertEqual(text.count("Local Job ID / Reference: job-a"), 1)  # listed once
        for jid in ("job-a", "job-b"):
            self.assertTrue(json.loads((jobs_dir / f"{jid}.json").read_text())["submitted_for_inclusion"], jid)
        record = json.loads((self.root / ".orchestrator" / "feedback" / "feedback.jsonl").read_text().strip().splitlines()[-1])
        self.assertEqual(record["jobIds"], ["job-a", "job-b", "job-missing"])
        self.assertEqual(record["jobId"], "job-a")

    def test_general_feedback_does_not_mark_jobs_as_submitted_for_a_prize(self):
        jobs_dir = ui.jobs_dir(self.root)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        (jobs_dir / "job-c.json").write_text(json.dumps({"title": "Something"}))
        ui.dispatch_feedback(self.root, {"userName": "Eve", "category": "general", "jobId": "job-c", "explanation": "Slow page"})
        self.assertNotIn("submitted_for_inclusion", json.loads((jobs_dir / "job-c.json").read_text()))

    def test_job_summary_tags_orchestrator_improvement(self):
        job_id = "job-improve-42"
        jobs_dir = ui.jobs_dir(self.root)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        job_file = jobs_dir / f"{job_id}.json"
        job_file.write_text(json.dumps({
            "title": "Add Auto-improve page",
            "branch": "ai/job-improve-42",
            "kind": "feature",
            "tag": "improve_orchestrator",
            "is_orchestrator_improvement": True,
            "submitted_for_inclusion": True
        }))
        summary = ui.job_summary(job_file, json.loads(job_file.read_text()))
        self.assertEqual(summary["tag"], "improve_orchestrator")
        self.assertTrue(summary["is_orchestrator_improvement"])
        self.assertTrue(summary["submitted_for_inclusion"])

    def test_watch_for_created_job_records_tag(self):
        jobs_dir = ui.jobs_dir(self.root)
        jobs_dir.mkdir(parents=True, exist_ok=True)
        job_file = jobs_dir / "job-tag-test.json"
        job_file.write_text(json.dumps({"title": "Initial job without tag"}))
        ui.UIHandler._record_tag(job_file, "improve_orchestrator")
        data = json.loads(job_file.read_text())
        self.assertEqual(data.get("tag"), "improve_orchestrator")
        self.assertTrue(data.get("is_orchestrator_improvement"))


class ServerEndpointFeedbackTests(unittest.TestCase):
    """Test the HTTP API endpoint /api/feedback over live socket."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "project"
        self.root.mkdir(parents=True)
        (self.root / ".orchestrator").mkdir(parents=True)
        (self.root / ".orchestrator" / "project.json").write_text(json.dumps({"project_name": "Demo"}))

        import http.client
        import threading
        self.http_client = http.client
        self.env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(base / "state"), "RESEND_API_KEY": ""}, clear=False)
        self.env.start()
        self.urlopen_patcher = patch("urllib.request.urlopen")
        self.mock_urlopen = self.urlopen_patcher.start()
        self.server = ui.UIServer(("127.0.0.1", 0), self.root, token="test-token")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.sessions.stop_all()
        self.server.shutdown()
        self.server.server_close()
        self.urlopen_patcher.stop()
        self.env.stop()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None, auth=True):
        conn = self.http_client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if auth:
            hdrs["Authorization"] = "Bearer test-token"
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        try:
            data = json.loads(raw) if raw else None
        except Exception:
            data = raw
        return res, data

    def test_feedback_static_file_served(self):
        res, data = self.request("GET", "/feedback.js", auth=False)
        self.assertEqual(res.status, 200)
        self.assertIn(b"support@thejauntcompany.com", data)

    def test_feedback_endpoint_refuses_without_ui_header(self):
        res, data = self.request("POST", "/api/feedback", body={"feedbackText": "Nice work"})
        self.assertEqual(res.status, 403)
        self.assertEqual(data["error"], "Missing UI headers")

    def test_feedback_endpoint_validates_empty_text(self):
        res, data = self.request(
            "POST",
            "/api/feedback",
            body={"feedbackText": "   "},
            headers={"Content-Type": "application/json", "X-Orchestrator-UI": "1"}
        )
        self.assertEqual(res.status, 400)
        self.assertIn("Feedback text is required", data["error"])

    def test_feedback_endpoint_accepts_valid_submission(self):
        res, data = self.request(
            "POST",
            "/api/feedback",
            body={"userName": "Charlie", "feedbackText": "Everything works seamlessly"},
            headers={"Content-Type": "application/json", "X-Orchestrator-UI": "1"}
        )
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["success"])
        self.assertTrue(data["queued"] or data["delivered"])

        # Check file was created
        log_file = self.root / ".orchestrator" / "feedback" / "feedback.jsonl"
        self.assertTrue(log_file.is_file())
        entry = json.loads(log_file.read_text().strip())
        self.assertEqual(entry["userName"], "Charlie")
        self.assertEqual(entry["feedbackText"], "Everything works seamlessly")

    def test_feedback_endpoint_accepts_improvement_submission(self):
        res, data = self.request(
            "POST",
            "/api/feedback",
            body={
                "userName": "Grace",
                "contactEmail": "grace@example.com",
                "category": "improve_orchestrator",
                "title": "Model benchmark",
                "jobId": "job-555",
                "explanation": "Benchmarked Anthropic vs OpenAI prompt times"
            },
            headers={"Content-Type": "application/json", "X-Orchestrator-UI": "1"}
        )
        self.assertEqual(res.status, 200)
        self.assertTrue(data["ok"])
        log_file = self.root / ".orchestrator" / "feedback" / "feedback.jsonl"
        lines = [json.loads(line) for line in log_file.read_text().strip().splitlines()]
        entry = lines[-1]
        self.assertEqual(entry["userName"], "Grace")
        self.assertEqual(entry["category"], "improve_orchestrator")
        self.assertEqual(entry["title"], "Model benchmark")
        self.assertEqual(entry["jobId"], "job-555")
        self.assertEqual(entry["explanation"], "Benchmarked Anthropic vs OpenAI prompt times")


if __name__ == "__main__":
    unittest.main()

