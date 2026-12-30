"""The strong model that plans a task writes the exact steps for the lighter one that may build it."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

from orchestrator import oversight, plan_edit, work_order

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
run_builder = importlib.import_module("run_builder")
worker_run = importlib.import_module("worker_run")

ORDER = {"steps": ["In index.html, add a Pause button to the footer", "Call togglePause() from its click handler"], "follow": ["index.html: the Restart button"],
         "avoid": ["Starting a second timer"], "check": ["npm test: all pass"]}


def task(title: str = "Pause", **more) -> dict:
    return {"title": title, "description": f"{title} the game.", "acceptance_criteria": ["It pauses"], "likely_files": ["index.html"], "complexity": "small", **more}


def job(kind: str, plan: dict) -> dict:
    return {"job_id": "j", "title": "Pause the game", "type": kind, "plan": {"summary": "Pause the game.", "acceptance_criteria": ["It pauses"], **plan}}


class FormatTests(unittest.TestCase):
    def test_what_a_model_writes_is_put_in_one_format(self):
        self.assertEqual(work_order.clean(ORDER), ORDER)
        self.assertEqual(work_order.clean({"steps": "Do a\n\n  Do   b ", "avoid": None, "extra": 1}), {"steps": ["Do a", "Do b"]})
        self.assertEqual(work_order.clean(["Do a", 3, "", "Do a"]), {"steps": ["Do a"]})
        self.assertEqual(len(work_order.clean({"steps": [f"Step {n}" for n in range(30)]})["steps"]), work_order.MOST)
        self.assertEqual(len(work_order.clean({"steps": ["x" * 900]})["steps"][0]), work_order.LONGEST)
        for nothing in (None, "", {}, {"follow": ["x"]}, {"steps": []}, 7):
            self.assertEqual(work_order.clean(nothing), {}, nothing)

    def test_a_plan_keeps_only_orders_that_say_something(self):
        plan = work_order.normalize({"tasks": [task(work_order=ORDER), task(work_order={"steps": []}), task(), "old style"]})
        self.assertEqual([("work_order" in t) for t in plan["tasks"][:3]], [True, False, False])
        self.assertEqual(work_order.normalize({}), {})

    def test_tasks_built_together_share_one_order_or_none(self):
        both = work_order.merged([task(work_order=ORDER), task(work_order={"steps": ["Add a key"], "check": ["npm test: all pass"]})])
        self.assertEqual(both["steps"], [*ORDER["steps"], "Add a key"])
        self.assertEqual(both["check"], ["npm test: all pass"])
        self.assertEqual(work_order.merged([task(work_order=ORDER), task()]), {}, "half the steps would read as all of the work")
        self.assertEqual(work_order.merged([]), {})


class BuilderTests(unittest.TestCase):
    def test_the_builders_brief_has_the_steps_in_order_and_the_criteria_stay_the_test(self):
        brief = run_builder.make_brief(job("feature-plan", {"work_order": ORDER, "tasks": [task(work_order=ORDER)]}), for_model=True)
        self.assertIn("## Work order", brief)
        self.assertIn("1. In index.html, add a Pause button to the footer\n2. Call togglePause()", brief)
        self.assertIn("**Avoid**\n- Starting a second timer", brief)
        self.assertIn("do what the acceptance criteria need instead", brief)
        self.assertLess(brief.index("## Work order"), brief.index("## Acceptance criteria"))

    def test_a_person_and_a_reviewer_read_the_brief_without_them(self):
        self.assertNotIn("Work order", run_builder.make_brief(job("feature-plan", {"work_order": ORDER})))

    def test_a_task_without_steps_never_gets_another_tasks(self):
        plan = {"work_order": {}, "tasks": [task(work_order=ORDER), task("Resume")]}
        self.assertNotIn("Work order", run_builder.make_brief(job("feature-plan", plan), for_model=True))
        self.assertNotIn("Work order", run_builder.make_brief(job("feature-plan", {"tasks": plan["tasks"]}), for_model=True))

    def test_a_quick_change_builds_all_its_tasks_steps_at_once(self):
        brief = run_builder.make_brief(job("quick-fix", {"tasks": [task(work_order=ORDER), task("Resume", work_order={"steps": ["Resume on Space"]})]}), for_model=True)
        self.assertIn("3. Resume on Space", brief)

    def test_a_batch_carries_the_steps_of_its_tasks(self):
        batch = worker_run.merge_batched_tasks([task(work_order=ORDER), task("Resume", work_order={"steps": ["Resume on Space"]})], [0, 1])
        self.assertEqual(batch["work_order"]["steps"][-1], "Resume on Space")


class PlanTests(unittest.TestCase):
    def test_editing_what_a_task_is_drops_the_steps_written_for_it(self):
        for fields, kept in (({"description": "Something else"}, False), ({"likely_files": "other.html"}, False), ({"title": "Pause"}, True), ({"tests": "a"}, True)):
            with self.subTest(fields):
                planned = {"job_id": "j", "status": "planned", "plan": {"tasks": [task(work_order=ORDER)]}}
                self.assertEqual("work_order" in plan_edit.edit(planned, 0, fields), kept)

    def test_an_approval_covers_the_outcome_not_the_steps(self):
        prints = {oversight.fingerprint({"tasks": [t]}, None) for t in (task(), task(work_order=ORDER))}
        self.assertEqual(len(prints), 1)

    def test_every_planner_that_writes_tasks_is_asked_for_them_and_the_verifier_checks_them(self):
        for name in ("planner_feature.md", "planner_spec.md", "planner_quick.md"):
            text = (ROOT / "orchestrator" / "prompts" / name).read_text(encoding="utf-8")
            self.assertEqual(text.count('"work_order": {"steps": ['), 1, name)
            self.assertIn("**Work order (`work_order`)**", text, name)
        self.assertIn("`work_order`", (ROOT / "orchestrator" / "prompts" / "verifier.md").read_text(encoding="utf-8"))

    def test_the_plan_page_folds_them_under_the_task(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        source = app[app.index("function workOrderHtml("):app.index("// The plan's notes (plan_notes.for_page)")]
        script = "const esc = (s) => String(s).replace(/</g, '&lt;');\n" + source + f"""
const assert = require("node:assert"), html = workOrderHtml({json.dumps({**ORDER, "avoid": ["<b>"]})});
assert(workOrderHtml({{steps: ["a"]}}, "k", true).startsWith('<details class="fold" data-work-order="k" open>'), "it stays open through a live redraw");
assert(html.startsWith('<details class="fold" data-work-order=""><summary>Steps for the AI</summary>') && !html.includes(" open"));
assert(html.includes("<ol><li>In index.html") && html.includes("&lt;b>") && html.includes("Copy from"));
for (const none of [undefined, null, {{}}, {{steps: []}}, {{steps: "text"}}, {{follow: ["x"]}}]) assert.equal(workOrderHtml(none), "");"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("${workOrderHtml(t?.work_order, historyKey, expandedOrders.has(historyKey))}</div></details>", app)


if __name__ == "__main__":
    unittest.main()
