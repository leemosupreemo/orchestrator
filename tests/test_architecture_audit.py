"""Architectural oversight, slice 5: Implementation alignment, a read-only check that the code still follows the approved
architecture (docs/superpowers/specs/2026-12-01-architectural-oversight-design.md). It never edits the decision and never
makes jobs; drift becomes a job only if the person chooses."""
import inspect
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import architecture
from orchestrator.web import server

ROOT = Path(__file__).resolve().parents[1]
RECORD = {"chosen": "SwiftUI app", "version": "1.3", "layers": [{"name": "Network", "responsibility": "All server calls"}],
          "structure": ["Sources/App", "Sources/Network"], "packages": [{"name": "Alamofire"}],
          "decisions": [{"topic": "State", "choice": "One LobbyStore"}]}
REPLY = json.dumps({"summary": "Mostly aligned; networking leaked into views.", "findings": [
    {"area": "Layers", "status": "drift", "detail": "Views call the server directly.", "evidence": ["Sources/App/LobbyView.swift"]},
    {"area": "Packages", "status": "aligned", "detail": "Only Alamofire is used for networking."},
    {"area": "Weird", "status": "maybe", "detail": "Can't tell."},
    {"area": "Empty"}]})


class AuditTests(unittest.TestCase):
    def test_the_prompt_reports_alignment_and_changes_nothing(self):
        text = architecture.audit_prompt(RECORD, {"stack": "Swift", "files": 40, "folders": {"Sources/App": 30}},
                                         [{"title": "Rematch", "files": ["Sources/App/LobbyView.swift"]}])
        for part in ("You do not propose a new\narchitecture and you change nothing", "(version 1.3)", "Layer Network: All server calls",
                     "State: One LobbyStore", "Sources/App: 30", "- Rematch: Sources/App/LobbyView.swift"):
            self.assertIn(part, text)

    def test_the_answer_is_checked(self):
        got = architecture.parse_audit(REPLY, "1.3", "2026-12-01T12:00:00")
        self.assertEqual([(f["area"], f["status"]) for f in got["findings"]], [("Layers", "drift"), ("Packages", "aligned"), ("Weird", "unclear")])
        self.assertEqual((got["version"], got["at"]), ("1.3", "2026-12-01T12:00:00"))
        with self.assertRaises(ValueError):
            architecture.parse_audit("{}", "1.3")
        with self.assertRaises(ValueError):
            architecture.parse_audit("no json here", "1.3")

    def test_it_is_kept_apart_from_the_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            self.assertIsNone(architecture.load_audit(runtime))
            architecture.save_audit(runtime, architecture.parse_audit(REPLY, "1.3"))
            self.assertEqual(architecture.load_audit(runtime)["findings"][0]["status"], "drift")
            self.assertEqual(architecture.audit_path(runtime), runtime / "ui" / "architecture-audit.json")

    def test_the_server_never_edits_the_decision_or_makes_jobs(self):
        source = inspect.getsource(server)
        block = source[source.index('parts == ["architecture", "audit"]'):source.index('parts == ["architecture", "edit"]')]
        self.assertIn("architecture.save_audit(runtime_dir(root), found)", block)
        for forbidden in ("_save_record", "approve(", "new_job", "write_json_file(jobs_dir"):
            self.assertNotIn(forbidden, block)
        self.assertIn('"audit": architecture.load_audit(rt)', inspect.getsource(server.architecture_view))

    def test_recent_jobs_and_what_they_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = server.jobs_dir(root)
            (jobs / "archive").mkdir(parents=True)
            (jobs / "a.json").write_text(json.dumps({"title": "Old", "status": "completed", "updated_at": "2026-11-01", "ai_modified_files": ["a.py"]}))
            (jobs / "archive" / "b.json").write_text(json.dumps({"title": "New", "status": "completed", "updated_at": "2026-12-01", "ai_untracked_files": ["b.py"]}))
            (jobs / "c.json").write_text(json.dumps({"title": "Planning", "status": "planned"}))
            (jobs / "a_task_1.json").write_text(json.dumps({"title": "Task", "status": "completed"}))
            self.assertEqual(server.recent_job_changes(root), [{"title": "New", "files": ["b.py"]}, {"title": "Old", "files": ["a.py"]}])


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_the_architecture_page_shows_alignment(self):
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s), ago: () => 'just now', URLSearchParams }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function archAuditHtml('), src.indexOf('function archSectionHtml(')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], ctx)));"""
        audit = json.dumps(architecture.parse_audit(REPLY, "1.2", "2026-12-01T12:00:00"))
        body = (f"[archAuditHtml({audit}, {{ version: '1.3' }}, true), archAuditHtml(null, {{ version: '1.3' }}, true), "
                f"archAuditHtml({audit}, {{ version: '1.2' }}, false), archAuditHtml(null, null, true)]")
        out = subprocess.run(["node", "-e", harness, str(ROOT / "orchestrator" / "web" / "static" / "app.js"), body], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        owner, first, member, none = json.loads(out.stdout)
        self.assertIn("<h3>Implementation alignment</h3>", owner)
        self.assertIn('<span class="pill attention">Drift</span>', owner)
        self.assertIn("Make a job…", owner)
        self.assertIn("against version 1.2, before the current one", owner)
        self.assertIn("Check again", owner)
        self.assertIn("Review implementation alignment", first)
        self.assertNotIn("Make a job", member)
        self.assertNotIn("<button", member)
        self.assertEqual(none, "")


if __name__ == "__main__":
    unittest.main()
