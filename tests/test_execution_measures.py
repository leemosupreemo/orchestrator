"""Persistent execution, slice 4: how jobs are running toward their outcomes, from what they already record
(orchestrator/execution_measures.py; shown under How jobs are running on the Activity page)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from orchestrator import execution_measures as em

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"

JOBS = [
    {"job_id": "mp", "created_at": "2026-12-01T08:00:00", "deferred_job_ids": ["p2"], "plan_approval": {"by": "person"},
     "verification": {"status": "approved", "round": 2},
     "outcome_verification": {"result": "passed", "finished_at": "2026-12-01T14:00:00"},
     "clarification_history": [
         {"question": "Which scope?", "answer": "Lobby only", "asker": "intake"},                  # at intake: not an intervention
         {"question": "Should I proceed?", "answer": "Yes", "auto": True, "routed": "permission", "asker": "builder"},
         {"question": "One rematch or many?", "answer": "One", "asker": "planner"}]},              # the person
    {"job_id": "p2", "parent_job_id": "mp", "continuations": 2,
     "clarification_history": [{"question": "Colour?", "answer": "Decide", "auto": True, "asker": "builder"},   # YOLO
                               {"question": "Delete the table?", "answer": "No", "asker": "builder"}]},        # the person
    {"job_id": "other", "outcome_verification": {"result": "failed"}, "continuations": 1},
    "not a job",
]


class MeasureTests(unittest.TestCase):
    def test_the_summary(self):
        got = em.measures(JOBS)
        self.assertEqual(got, {
            "jobs": 3, "pauses_avoided": 1, "yolo_answers": 1, "person_interventions": 3, "continuations": 3,
            "architect_second_rounds": 1, "outcomes_verified": 1, "final_checks_failed": 1,
            "median_hours_to_verified": 6.0, "median_interventions_per_verified": 3.0})   # mp: an answer and an approval; p2: one answer

    def test_nothing_yet(self):
        got = em.measures([])
        self.assertEqual((got["jobs"], got["median_hours_to_verified"], got["median_interventions_per_verified"]), (0, None, None))

    def test_the_server_serves_it(self):
        import inspect
        from orchestrator.web import server
        self.assertIn('parts == ["activity", "measures"]', inspect.getsource(server))


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_the_activity_page_shows_it(self):
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s) }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function executionMeasuresHtml('), src.indexOf('pages.activity = async')), ctx);
console.log(JSON.stringify([vm.runInContext(process.argv[2], ctx), vm.runInContext('executionMeasuresHtml({ jobs: 0 })', ctx)]));"""
        body = "executionMeasuresHtml(" + json.dumps(em.measures(JOBS)) + ")"
        out = subprocess.run(["node", "-e", harness, str(APP), body], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        html, empty = json.loads(out.stdout)
        self.assertIn("<span>Questions answered without stopping</span><strong>1</strong>", html)
        self.assertIn("<span>Typical time to a verified outcome</span><strong>6 h</strong>", html)
        self.assertIn("No jobs yet", empty)
        self.assertIn('api("activity/measures")', APP.read_text())


if __name__ == "__main__":
    unittest.main()
