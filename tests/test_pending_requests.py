"""A New job request is kept until its job exists, so planning that dies (a restart, no model with usage left) doesn't
take what was asked along with it: Home offers to start it again exactly as asked (orchestrator/pending_requests.py)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import pending_requests

PACKAGE = Path(__file__).resolve().parents[1] / "orchestrator"
STATIC = PACKAGE / "web" / "static"
NOW = 1_800_000_000.0


class PendingRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_request_is_kept_as_asked_until_its_job_exists(self):
        params = {"type": "feature", "summary": "Complete Albion zones", "yolo": True, "no_dispatch": False, "branch_mode": "current",
                  "_linked": [{"x": 1}], "allow_duplicate": True}
        pending_requests.save(self.runtime, "20261130-144933-135e5b", params, "New job", now=NOW)
        record = pending_requests.get(self.runtime, "20261130-144933-135e5b")
        self.assertEqual(record["params"], {"type": "feature", "summary": "Complete Albion zones", "yolo": True,
                                            "no_dispatch": False, "branch_mode": "current"})   # the server's own keys left out
        self.assertEqual(pending_requests.unfinished(self.runtime, {"20261130-144933-135e5b"}, now=NOW), [])   # still planning
        [left] = pending_requests.unfinished(self.runtime, set(), now=NOW)                    # its run died
        self.assertEqual((left["summary"], left["type"], left["yolo"], left["start"]), ("Complete Albion zones", "feature", True, True))
        pending_requests.done(self.runtime, "20261130-144933-135e5b")                         # the job was made
        self.assertEqual(pending_requests.unfinished(self.runtime, set(), now=NOW), [])

    def test_retry_preserves_lineage_without_keeping_private_parameters(self):
        pending_requests.save(self.runtime, "r1", {"summary": "example", "files": ["private"]})
        pending_requests.save(self.runtime, "r2", {"_retry_root": "r1", "summary": "example"})
        pending_requests.archive_attempt(self.runtime, "r1", "failed")
        [retry] = pending_requests.unfinished(self.runtime, set())
        [receipt] = pending_requests.history(self.runtime)
        self.assertEqual(retry["request_id"], receipt["id"])
        self.assertNotIn("private", str(receipt))
        pending_requests.done(self.runtime, "r2")
        self.assertFalse(pending_requests.unfinished(self.runtime, set()))
        self.assertEqual(pending_requests.history(self.runtime), [receipt])

    def test_old_requests_are_dropped_and_odd_ids_refused(self):
        pending_requests.save(self.runtime, "old", {"summary": "x"}, now=NOW - (pending_requests.KEEP_DAYS + 1) * 86400)
        self.assertEqual(pending_requests.unfinished(self.runtime, set(), now=NOW), [])
        self.assertFalse((self.runtime / pending_requests.FOLDER / "old.json").exists())
        pending_requests.save(self.runtime, "../escape", {"summary": "x"})
        self.assertIsNone(pending_requests.get(self.runtime, "../escape"))
        self.assertFalse((self.runtime / "escape.json").exists())


class WiringTests(unittest.TestCase):
    def test_the_server_keeps_the_request_and_clears_it_when_the_job_exists(self):
        from orchestrator.web import server
        import inspect
        launch = inspect.getsource(server.UIHandler._launch_run)
        self.assertIn('request = dict(params) if key == "new_job" else None', launch)
        self.assertIn("pending_requests.save(runtime_dir(root), session.id, request, title)", launch)
        self.assertIn("pending_requests.done(runtime_dir(root), session.id)", inspect.getsource(server.UIHandler._watch_for_created_job))

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_home_offers_one_resume_action_for_each_unfinished_plan(self):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s), document: { addEventListener: () => {} } };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function unfinishedPlansHtml('), src.indexOf('function jobHeaderActions(')), ctx);
console.log(JSON.stringify([ctx.unfinishedPlansHtml(JSON.parse(process.argv[2])), ctx.unfinishedPlansHtml([])]));
"""
        reqs = [{"id": "r1", "summary": "Complete Albion zones", "type": "feature", "yolo": True, "start": True}]
        reqs.append({"id": "r2", "summary": "Check NPC placement", "error": "Architect review failed: invalid status"})
        html, empty = json.loads(subprocess.run(["node", "-e", script, str(STATIC / "app.js"), json.dumps(reqs)], capture_output=True,
                                                text=True, check=True).stdout)
        self.assertIn("Planning couldn’t finish", html)
        self.assertIn("Complete Albion zones", html)
        self.assertIn("feature · YOLO · starts by itself", html)
        self.assertIn('data-unfinished-plan="r1" data-op="restart">Retry planning</button>', html)
        self.assertNotIn('data-op="dismiss"', html)
        self.assertIn("Architect review failed: invalid status", html)
        self.assertIn('data-unfinished-plan="r2" data-op="restart">Retry planning</button>', html)
        self.assertEqual(empty, "")


if __name__ == "__main__":
    unittest.main()
