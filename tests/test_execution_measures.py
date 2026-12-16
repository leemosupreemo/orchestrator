"""Persistent execution, slice 4: how jobs are running toward their outcomes, from what they already record
(orchestrator/execution_measures.py; shown under How jobs are running on the Activity page)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import execution_measures as em
from orchestrator import model_attempts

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
            "median_hours_to_verified": 6.0, "median_interventions_per_verified": 3.0,   # mp: an answer and an approval; p2: one answer
            "verified_first_pass": 1, "corrections_per_verified": 0.0,
            "capability_failures": None, "avoidable_attempts": None, "model_attempts": None, "median_tokens_per_verified": None, "jobs_needing_rework": 0, "lessons": 0, "solutions_kept": 0, "lessons_recovered": 0, "lessons_with_remedy": 0,
            "problems_that_came_back": 0, "fixes_that_did_not_hold": 0, "trend": None})

    def verified(self, n, corrections, hour):
        return {"job_id": f"v{n}", "created_at": f"2026-12-{n:02d}T08:00:00", "correction_budget": {"total_attempts": corrections},
                "outcome_verification": {"result": "passed", "finished_at": f"2026-12-{n:02d}T{hour:02d}:00:00"}}

    def test_first_pass_corrections_and_rework_are_counted_from_what_jobs_recorded(self):
        jobs = [self.verified(1, 0, 9), self.verified(2, 3, 9),
                {**self.verified(3, 1, 9), "experience_versions": [{"feedback_type": "undo", "regressed": True}]}]
        got = em.measures(jobs)
        self.assertEqual((got["outcomes_verified"], got["verified_first_pass"], got["corrections_per_verified"]), (3, 1, 1.33))
        self.assertEqual(got["jobs_needing_rework"], 1)
        self.assertIsNone(got["trend"])                                              # too few outcomes to compare halves

    def test_what_choosing_models_cost_comes_from_the_attempts_kept_here(self):
        row = lambda job, result, **usage: json.dumps({"kind": "attempt", "job_id": job, "result": result, "usage": usage})  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "model-attempts.jsonl"
            log.write_text("\n".join([
                row("mp", "incapable", calls=1, est_input_tokens=100, est_output_tokens=0),
                row("mp_task_1", "response_accepted", calls=1, provider_calls=1, provider_tokens=900, est_input_tokens=5, est_output_tokens=5),
                row("p2", "auth", calls=1, est_input_tokens=50), row("other", "timeout", calls=1, est_input_tokens=7),
                json.dumps({"kind": "shadow"}), "{broken"]) + "\n")
            attempts = model_attempts.summary(log)
        self.assertEqual((attempts["attempts"], attempts["incapable"], attempts["avoidable"]), (4, 1, 2))
        got = em.measures(JOBS, attempts=attempts)
        self.assertEqual((got["capability_failures"], got["avoidable_attempts"]), (1, 2))
        self.assertEqual(got["median_tokens_per_verified"], 1050.0)      # every attempt of the job and its part, not "other"
        self.assertEqual(model_attempts.summary(Path("/nowhere"))["attempts"], 0)

    def test_a_correction_that_introduced_a_new_problem_counts_as_rework(self):
        history = [{"is_baseline": True, "blocking_ids": ["a"]}, {"is_baseline": False, "blocking_ids": ["a", "b"]}]
        self.assertTrue(em.needed_rework({"correction_budget": {"history": history}}))
        self.assertFalse(em.needed_rework({"correction_budget": {"history": history[:1]}}))

    def test_the_trend_compares_earlier_and_later_outcomes_without_claiming_a_cause(self):
        jobs = [self.verified(n, 2 if n <= 3 else 0, 9) for n in range(1, 7)]
        got = em.measures(jobs)["trend"]
        self.assertEqual((got["earlier"]["first_pass_rate"], got["later"]["first_pass_rate"]), (0.0, 1.0))
        self.assertEqual((got["earlier"]["corrections_per_outcome"], got["later"]["corrections_per_outcome"]), (2.0, 0.0))
        self.assertIn("not shown to be caused by the lessons", got["note"])

    def test_lessons_that_came_back_and_fixes_that_did_not_hold_are_reported(self):
        lessons = [{"jobs": ["a", "b", "c"], "resolution": {"status": "remedied"}}, {"jobs": ["g"], "resolution": {"status": "recovered"}},
                   {"jobs": ["d"], "resolution": {"status": "recurred"}}, {"jobs": ["e", "f"]}]
        got = em.measures([], lessons)
        self.assertEqual((got["lessons"], got["lessons_with_remedy"], got["lessons_recovered"], got["problems_that_came_back"], got["fixes_that_did_not_hold"]), (4, 1, 1, 3, 1))

    def test_times_may_be_numbers_text_or_garbage_and_a_looping_family_is_read_once(self):
        self.assertEqual((em._when(5), em._when("2026-12-01T08:00:00") is not None, em._when("garbage"), em._when(None)), (5.0, True, None, None))
        jobs = [{"job_id": "a", "parent_job_id": "b"}, {"job_id": "b", "parent_job_id": "a"},
                {**self.verified(1, 0, 9), "job_id": "a", "parent_job_id": "b"}]
        self.assertEqual(em.measures(jobs)["outcomes_verified"], 1)                    # no endless walk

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
        self.assertIn("<span>Verified without any correction</span><strong>1 of 1</strong>", html)
        self.assertIn("<span>Problems that came back</span><strong>0</strong>", html)
        self.assertIn("No jobs yet", empty)
        self.assertIn('api("activity/measures")', APP.read_text())


if __name__ == "__main__":
    unittest.main()
