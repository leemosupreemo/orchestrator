"""When a finished task has outgrown its plan enough to stop and ask (orchestrator/task_growth.py)."""
from __future__ import annotations

import unittest

from orchestrator import scope_check, task_growth


def change(path, added=10, status="M"):
    return {"path": path, "status": status, "added": added, "deleted": 0}


TASK = {"title": "Collisions", "likely_files": ["app/game/Sources/GameEngine.swift", "app/game/Tests/CollisionTests.swift"]}


class TaskGrowthTests(unittest.TestCase):
    def test_size_alone_says_nothing_in_a_new_project(self):
        big, job = [change("app/game/Sources/GameEngine.swift", 5000, "A")], {"plan": {"tasks": [TASK]}}
        self.assertIsNone(task_growth.check(TASK, big, new_project=True))
        self.assertIsNone(task_growth.check_scope_expansion(job, big, new_project=True))
        self.assertIsNotNone(task_growth.check_scope_expansion(job, big))
        self.assertIsNotNone(task_growth.check(TASK, [*big, change("Package.swift", 3, "A")], new_project=True))

    def test_a_task_that_stayed_inside_its_plan_is_not_stopped(self):
        changed = [change("app/game/Sources/GameEngine.swift", 120), change("app/game/Tests/CollisionTests.swift", 90, "A")]
        self.assertIsNone(task_growth.check(TASK, changed))

    def test_running_a_little_over_is_allowed(self):
        limit = scope_check.LINES_PER_TASK * task_growth.GROWTH_FACTOR
        self.assertIsNone(task_growth.check(TASK, [change("app/game/Sources/GameEngine.swift", limit)]))
        grown = task_growth.check(TASK, [change("app/game/Sources/GameEngine.swift", limit + 1)])
        self.assertIn(f"added {limit + 1} lines", grown["reasons"][0])

    def test_a_few_unplanned_files_are_fine_more_than_that_is_not(self):
        few = [change(f"app/extra{i}.swift", 5, "A") for i in range(task_growth.MAX_UNPLANNED)]
        self.assertIsNone(task_growth.check(TASK, few))
        many = [change(f"app/extra{i}.swift", 5, "A") for i in range(task_growth.MAX_UNPLANNED + 1)]
        grown = task_growth.check(TASK, many)
        self.assertEqual(grown["reasons"], [f"touched {len(many)} files the plan didn't mention"])
        self.assertEqual(len(grown["files"]), len(many))

    def test_changing_dependencies_the_plan_didnt_mention_always_stops_it(self):
        grown = task_growth.check(TASK, [change("Package.swift", 3)])
        self.assertIn("changed dependencies or build settings (Package.swift)", grown["reasons"][0])

    def test_a_dependency_file_the_plan_names_is_planned(self):
        task = {"title": "Bootstrap", "likely_files": ["Package.swift"]}
        self.assertIsNone(task_growth.check(task, [change("Package.swift", 20, "A")]))

    def test_files_field_is_treated_as_planned_alongside_likely_files(self):
        task = {"title": "Setup", "files": ["package.json", "src/game.ts"]}
        job = {"plan": {"tasks": [task]}}
        changed = [change("package.json", 20, "A"), change("src/game.ts", 50, "A")]
        self.assertIsNone(task_growth.check(task, changed))
        self.assertIsNone(task_growth.check_scope_expansion(job, changed))

    def test_lockfiles_and_runtime_files_do_not_count(self):
        changed = [change("Package.resolved", 900, "A"), change(".orchestrator/output/x/brief.md", 500, "A")]
        self.assertIsNone(task_growth.check(TASK, changed))

    def test_a_task_that_lists_no_files_is_judged_on_size_and_dependencies_alone(self):
        self.assertIsNone(task_growth.check({"title": "t"}, [change("a.swift", 50), change("b.swift", 50)]))
        self.assertIsNotNone(task_growth.check({"title": "t"}, [change("a.swift", 900)]))

    def test_odd_input_never_raises(self):
        for task in (None, {}, {"likely_files": "a.py"}, {"likely_files": [None, ""]}):
            task_growth.check(task, [])

    def test_the_sentence_names_the_task_and_every_reason(self):
        one = task_growth.sentence(1, ["added 950 lines (about 400 is typical)"])
        self.assertEqual(one, "Task 2 added 950 lines (about 400 is typical).")
        three = task_growth.sentence(0, ["a", "b", "c"])
        self.assertEqual(three, "Task 1 a, b and c.")


class CodeHealthSupervisionTests(unittest.TestCase):
    def _finding(self, fid, *, status="new", dimension="complexity", kind="complex_function", file="app/foo.py"):
        return {"id": fid, "status": status, "dimension": dimension, "kind": kind, "files": [file]}

    def test_clean_or_preexisting_gate_makes_no_trigger(self):
        job = {"type": "feature-plan", "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]}}
        self.assertIsNone(task_growth.check_quality(job, {"result": "passed", "findings": []}))
        self.assertIsNone(task_growth.check_quality(job, {"result": "error", "findings": [self._finding("f1")]}))
        preexisting = {"result": "passed", "blocking": ["f1"], "findings": [self._finding("f1", status="preexisting")]}
        self.assertIsNone(task_growth.check_quality(job, preexisting))

    def test_repeated_findings_do_not_retrigger_and_cap_holds_at_two(self):
        job = {"type": "feature-plan", "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}, {"title": "T3"}]}}
        gate1 = {"result": "blocked", "blocking": ["f1"], "findings": [self._finding("f1")]}
        trig1 = task_growth.check_quality(job, gate1)
        self.assertIsNotNone(trig1)
        self.assertEqual(trig1["ids"], ["f1"])

        # Same finding already supervised -> no retrigger
        job["quality_supervised_ids"] = ["f1"]
        task_growth.record_supervision_event(job, "code_health", trig1["reasons"], "continue")
        self.assertIsNone(task_growth.check_quality(job, gate1))

        # Second distinct finding -> triggers
        gate2 = {"result": "blocked", "blocking": ["f1", "f2"], "findings": [self._finding("f1"), self._finding("f2")]}
        trig2 = task_growth.check_quality(job, gate2)
        self.assertIsNotNone(trig2)
        self.assertEqual(trig2["ids"], ["f1", "f2"])
        job["quality_supervised_ids"] = ["f1", "f2"]
        task_growth.record_supervision_event(job, "code_health", trig2["reasons"], "continue")

        # Third distinct finding -> blocked by MAX_QUALITY_INTERVENTIONS (2)
        gate3 = {"result": "blocked", "blocking": ["f3"], "findings": [self._finding("f3")]}
        self.assertIsNone(task_growth.check_quality(job, gate3))

    def test_parse_quality_decision_requires_concrete_alternative_for_simplify_and_refactor(self):
        self.assertIsNone(task_growth.parse_quality_decision("not a dict"))
        self.assertIsNone(task_growth.parse_quality_decision({"decision": "unknown"}))
        self.assertIsNone(task_growth.parse_quality_decision({"decision": "simplify", "alternative": "too short"}))
        self.assertIsNone(task_growth.parse_quality_decision({"decision": "refactor", "alternative": "   "}))
        ok = task_growth.parse_quality_decision({
            "decision": "simplify",
            "why": "21 branches in one function",
            "alternative": "Extract the three validation rules into a lookup table keyed by state.",
        })
        self.assertEqual(ok["decision"], "simplify")
        self.assertEqual(task_growth.parse_quality_decision({"decision": "continue", "why": "ok"})["decision"], "continue")
        self.assertEqual(task_growth.parse_quality_decision({"decision": "stop", "why": "wrong direction"})["decision"], "stop")


if __name__ == "__main__":
    unittest.main()
