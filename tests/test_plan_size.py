"""How big a plan is allowed to be before it has to be split (orchestrator/plan_size.py)."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from orchestrator import plan_size


def task(*files):
    return {"title": "t", "likely_files": list(files)}


class PlanSizeTests(unittest.TestCase):
    def test_finished_tasks_are_not_work_left(self):
        # Galaga, 2027-01-01: 3 of 5 tasks built, 13 files in all and 7 of them still to touch
        plan = {"tasks": [task(*[f"built{i}" for i in range(7)]), task("engine"), task("test"), task("smoke"), task(*[f"left{i}" for i in range(6)])]}
        self.assertTrue(plan_size.measure(plan)["too_large"])
        left = plan_size.measure(plan, {0, 1, 2})
        self.assertEqual((left["tasks"], left["files"], left["too_large"], left["label"]), (2, 7, False, "Medium"))

    def test_the_finished_tasks_are_found_in_a_replan_by_id_or_by_title(self):
        from orchestrator import plan_edit
        before = [{"title": "Set up", "run_history_id": "a"}, {"title": "Engine", "run_history_id": "b"}]
        raw = {"tasks": [{"title": "Smoke test"}, {"title": "set up"}]}
        self.assertEqual(plan_edit.finished_in(raw, before, {0}), {1})
        self.assertEqual(plan_edit.finished_in({"tasks": [{"title": "Renamed", "run_history_id": "b"}]}, before, {0, 1}), {0})
        self.assertEqual(plan_edit.finished_in({"tasks": [{"title": "Set up", "run_history_id": "new"}]}, before, {0}), set())
        self.assertEqual(plan_edit.finished_in(raw, None, set()), set())

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_the_job_page_measures_what_is_left_the_same_way(self):
        app = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        source = app[app.index("const PLAN_LIMITS = "):app.index("\n}\n", app.index("function planSizeLeft(")) + 3]
        wide = lambda n: {"tasks": [task("built"), task(*[f"f{i}" for i in range(n)])]}  # noqa: E731
        plans = [wide(n) for n in (1, plan_size.SMALL_FILES, plan_size.SMALL_FILES + 1, plan_size.MAX_FILES, plan_size.MAX_FILES + 1)]
        plans += [{"tasks": [task("a")] * (n + 1)} for n in (plan_size.SMALL_TASKS, plan_size.SMALL_TASKS + 1, plan_size.MAX_TASKS, plan_size.MAX_TASKS + 1)]
        script = source + "console.log(JSON.stringify(JSON.parse(process.argv[1]).map((p) => planSizeLeft({}, p.tasks, [0]))));"
        out = subprocess.run(["node", "-e", script, json.dumps(plans)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        for plan, page in zip(plans, json.loads(out.stdout)):
            here = plan_size.measure(plan, {0})
            self.assertEqual([page[k] for k in ("label", "files", "too_large")], [here[k] for k in ("label", "files", "too_large")])

    def test_a_few_tasks_on_a_few_files_is_small(self):
        size = plan_size.measure({"tasks": [task("a.swift", "b.swift"), task("b.swift"), task("c.swift")]})
        self.assertEqual((size["label"], size["tasks"], size["files"], size["too_large"]), ("Small", 3, 3, False))

    def test_files_are_counted_once_however_many_tasks_touch_them(self):
        self.assertEqual(plan_size.measure({"tasks": [task("a"), task("a"), task("a")]})["files"], 1)

    def test_up_to_the_budget_is_medium_and_past_it_is_too_large(self):
        medium = plan_size.measure({"tasks": [task("a")] * plan_size.MAX_TASKS})
        self.assertEqual((medium["label"], medium["too_large"]), ("Medium", False))
        many_tasks = plan_size.measure({"tasks": [task("a")] * (plan_size.MAX_TASKS + 1)})
        self.assertTrue(many_tasks["too_large"])
        self.assertEqual(many_tasks["label"], "Too large")
        self.assertIn(f"at most {plan_size.MAX_TASKS}", many_tasks["reasons"][0])
        many_files = plan_size.measure({"tasks": [task(*[f"f{i}.py" for i in range(plan_size.MAX_FILES + 1)])]})
        self.assertTrue(many_files["too_large"])
        self.assertIn(f"at most {plan_size.MAX_FILES}", many_files["reasons"][0])

    def test_both_limits_give_both_reasons(self):
        size = plan_size.measure({"tasks": [task(*[f"f{i}" for i in range(20)])] * 7})
        self.assertEqual(len(size["reasons"]), 2)

    def test_a_plan_that_lists_no_files_is_judged_on_its_tasks_alone(self):
        size = plan_size.measure({"tasks": [{"title": "t"}, {"title": "u"}]})
        self.assertEqual((size["label"], size["files"]), ("Small", 0))

    def test_odd_input_never_raises(self):
        for plan in (None, {}, {"tasks": "nope"}, {"tasks": [None, "x", {"likely_files": "a.py"}]}, {"deferred": "x"}):
            plan_size.measure(plan)

    def test_whatever_the_planner_left_out_is_carried_for_the_page(self):
        size = plan_size.measure({"tasks": [task("a")], "deferred": [" Add a high-score table ", "", "Sound effects"]})
        self.assertEqual(size["deferred"], ["Add a high-score table", "Sound effects"])

    def test_the_replan_request_states_the_budget_and_the_reasons(self):
        text = plan_size.replan_request(["It has 7 tasks; one job should have at most 5."])
        self.assertIn(f"at most {plan_size.MAX_TASKS} tasks", text)
        self.assertIn("`deferred`", text)
        self.assertIn("It has 7 tasks", text)


if __name__ == "__main__":
    unittest.main()
