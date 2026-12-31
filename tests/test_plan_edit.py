from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import plan_edit as P  # noqa: E402


def job(done=(), status="planned"):
    return {"status": status, "completed_task_indices": list(done), "plan": {
        "tasks": [{"title": "A"}, {"title": "B"}, {"title": "C"}, {"title": "D"}],
        "test_cases": [{"id": "1", "task": 1}, {"id": "2", "task": 2}, {"id": "3", "task": 3}, {"id": "4", "task": 4}, {"id": "5", "task": None}]}}


def titles(j):
    return [t["title"] for t in j["plan"]["tasks"]]


def case_tasks(j):
    return {c["id"]: c["task"] for c in j["plan"]["test_cases"]}


class EditTests(unittest.TestCase):
    def test_edit_changes_only_the_given_fields_and_cleans_lists(self):
        j = job()
        P.edit(j, 1, {"title": "  B2 ", "likely_files": "src/a.py\n\n src/b.py ", "acceptance_criteria": ["x", " "]})
        task = j["plan"]["tasks"][1]
        self.assertEqual((task["title"], task["likely_files"], task["acceptance_criteria"]), ("B2", ["src/a.py", "src/b.py"], ["x"]))
        P.edit(j, 1, {"description": "why"})
        self.assertEqual(j["plan"]["tasks"][1]["title"], "B2")

    def test_validation(self):
        j = job()
        for fields in ({"title": " "}, {"title": "x" * 201}, {"description": "x" * 2001}):
            with self.assertRaises(P.PlanEditError):
                P.edit(j, 0, fields)
        for bad in (9, -1, "0", None, True):
            with self.assertRaises(P.PlanEditError):
                P.edit(j, bad, {"title": "x"})

    def test_finished_tasks_and_finished_jobs_are_locked(self):
        j = job(done=[0])
        with self.assertRaises(P.PlanEditError):
            P.edit(j, 0, {"title": "x"})
        for status in P.LOCKED_STATUSES:
            with self.assertRaises(P.PlanEditError):
                P.edit(job(status=status), 1, {"title": "x"})

    def test_lists_are_capped(self):
        j = job()
        P.edit(j, 0, {"likely_files": [f"f{i}" for i in range(50)]})
        self.assertEqual(len(j["plan"]["tasks"][0]["likely_files"]), P.MAX_LIST)


class RemoveMoveTests(unittest.TestCase):
    def test_removing_keeps_completed_indices_and_test_cases_consistent(self):
        j = job(done=[0, 3])
        P.remove(j, 1)  # B
        self.assertEqual(titles(j), ["A", "C", "D"])
        self.assertEqual(j["completed_task_indices"], [0, 2])  # D is still the finished one
        self.assertEqual(case_tasks(j), {"1": 1, "2": None, "3": 2, "4": 3, "5": None})

    def test_move_swaps_tasks_and_their_test_cases(self):
        j = job(done=[0])
        P.move(j, 2, "up")
        self.assertEqual(titles(j), ["A", "C", "B", "D"])
        self.assertEqual(case_tasks(j), {"1": 1, "2": 3, "3": 2, "4": 4, "5": None})
        self.assertEqual(j["completed_task_indices"], [0])

    def test_move_refuses_to_pass_finished_work_or_the_ends(self):
        j = job(done=[0])
        with self.assertRaises(P.PlanEditError):
            P.move(j, 1, "up")
        with self.assertRaises(P.PlanEditError):
            P.move(j, 3, "down")
        with self.assertRaises(P.PlanEditError):
            P.move(j, 1, "sideways")

    def test_completion_recorded_as_digit_strings_is_respected_and_shifted(self):
        j = {"status": "planned", "completed_tasks": ["0", "2"], "plan": {"tasks": [{"title": "A"}, {"title": "B"}, {"title": "C"}]}}
        with self.assertRaises(P.PlanEditError):
            P.edit(j, 0, {"title": "x"})
        P.remove(j, 1)
        self.assertEqual(j["completed_tasks"], ["0", "1"])
        with self.assertRaises(P.PlanEditError):
            P.edit(j, 1, {"title": "x"})

    def test_plain_string_tasks_from_older_plans_can_be_edited(self):
        j = {"status": "planned", "plan": {"tasks": ["Repro", "Fix"]}}
        P.edit(j, 1, {"title": "Fix it", "description": "details"})
        self.assertEqual(j["plan"]["tasks"], [{"title": "Repro"}, {"title": "Fix it", "description": "details"}])


class RequiredCheckNamesTests(unittest.TestCase):
    def case_job(self):
        return {"status": "human-needed", "plan": {"test_cases": [
            {"id": "TC-1-01", "title": "Saves", "expected": "ok", "type": "unit", "method": "automated", "tests": ["t"], "checks": ["npm test"]}]}}

    def test_a_wrong_name_is_refused_and_clearing_it_is_not(self):
        j = self.case_job()
        with self.assertRaisesRegex(P.PlanEditError, "npm test can't be a required check here. Use safety"):
            P.edit_case(j, "TC-1-01", {"checks": "npm test"}, allowed_checks=["safety"])
        P.edit_case(j, "TC-1-01", {"title": "Still saves"}, allowed_checks=["safety"])
        P.edit_case(j, "TC-1-01", {"checks": "safety"}, allowed_checks=["safety"])
        self.assertEqual(j["plan"]["test_cases"][0]["checks"], ["safety"])
        P.edit_case(j, "TC-1-01", {"checks": ""}, allowed_checks=["safety"])
        self.assertEqual(j["plan"]["test_cases"][0]["checks"], [])


if __name__ == "__main__":
    unittest.main()


class RevisionSummaryTests(unittest.TestCase):
    def test_reordering_and_new_ids_do_not_count_as_changes(self):
        before = [{"title": "Keep", "run_history_id": "a"}, "Other"]
        after = ["Other", {"title": "Keep", "run_history_id": "b"}]
        self.assertEqual(P.revision_tasks(before, after), {"added": [], "modified": [], "removed": []})

    def test_identifies_renames_edits_and_replacements(self):
        before = [{"title": "Old", "run_history_id": "1"}, {"title": "Score", "limit": 5}, "Drop"]
        after = [{"title": "New", "run_history_id": "1"}, {"title": "Score", "limit": 10}, "Add"]
        self.assertEqual(P.revision_tasks(before, after), {"added": ["Add"], "modified": ["New", "Score"], "removed": ["Drop"]})

    def test_revise_form_and_summary(self):
        import subprocess
        source = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text()
        handler = source[source.index("  async revise(params)"):source.index("  async git_new_branch()")]
        summary = source[source.index("function revisionSummaryHtml"):source.index("function renderRunPlanReviewHtml")]
        script = "const actions = {" + handler + "};\n" + summary + """
const assert = require('node:assert/strict'), esc = text => text.replaceAll('<','&lt;');
let yolo = true, response = null, calls = [];
const api = async () => ({job:{yolo}}), runAction = (...args) => calls.push(args);
const formDialog = async (title, html, submit) => {
  assert.equal(submit, 'Update plan');
  assert.equal((html.match(/<textarea|<input/g)||[]).length, 1);
  assert(html.includes(yolo ? 'YOLO' : 'review the updated plan'));
  return response;
};
(async () => {
  await actions.revise({job:'a'});
  yolo = false;
  response = {change:'  Improve scoring  '};
  await actions.revise({job:'a'});
  assert.deepEqual(calls, [['revise',{job:'a',change:'Improve scoring'}]]);
  const html = revisionSummaryHtml({added:['<Score>'], modified:['Move'], removed:[]});
  assert(html.includes('1 added · 1 modified') && html.includes('&lt;Score>'));
  assert(revisionSummaryHtml({}).includes('No task changes'));
})();
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True)
