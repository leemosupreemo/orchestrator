"""Adaptive product planning, slice 1: the scope of a request chooses how much planning it gets
(docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

Five levels come out of the intake's one reading (no extra model call); the level decides what the planner is told to
produce; risk is separate from scope; and a job with no reading, or one made before this, is planned exactly as before.
"""
import json
import unittest
from types import SimpleNamespace

from orchestrator import intake, living_spec, risk_engine, scope_level

HIERARCHY_WORDS = ("roadmap", "milestone", "epic", "vision", "architecture")


def reading(scope, complexity="medium", risk="medium", **extra):
    return {"intent": ["create"], "deliverable": "code", "scope": scope, "complexity": complexity, "risk": risk, **extra}


def reply(scope, **extra):
    c = {"intent": ["create"], "disciplines": ["engineering"], "deliverable": "working product", "scope": scope,
         "complexity": "medium", "risk": "medium", "ambiguity": "clear", **extra}
    return json.dumps({"summary": "x", "classification": c, "execution_scope": "production", "questions": []})


class LevelsTests(unittest.TestCase):
    def test_the_five_scopes_are_s1_to_s5(self):
        self.assertEqual([scope_level.level({"scope": s}) for s in scope_level.SCOPES], ["S1", "S2", "S3", "S4", "S5"])

    def test_an_older_reading_is_mapped_not_dropped(self):
        self.assertEqual(scope_level.level({"scope": "epic"}), "S4")
        self.assertEqual(scope_level.level({"scope": "product"}), "S3")

    def test_no_reading_has_no_level(self):
        for c in (None, {}, {"intent": ["fix"]}, {"scope": "galaxy"}, "x"):
            self.assertEqual(scope_level.level(c), "", c)

    def test_a_highly_complex_change_is_not_planned_as_a_quick_change(self):
        self.assertEqual(scope_level.level(reading("atomic change", complexity="high")), "S2")
        self.assertEqual(scope_level.level(reading("atomic change", complexity="low")), "S1")

    def test_the_intake_reading_and_the_stored_one_use_the_five_levels(self):
        for scope in scope_level.SCOPES:
            self.assertEqual(intake.parse_interpretation(reply(scope))["classification"]["scope"], scope)
        self.assertEqual(intake.parse_interpretation(reply("epic"))["classification"]["scope"], "complex product")
        self.assertEqual(intake.parse_interpretation(reply("galaxy"))["classification"]["scope"], "feature")
        kept = intake.clean_intake({"classification": {"scope": "product", "intent": ["create"]}})["classification"]
        self.assertEqual(kept["scope"], "small product")
        self.assertNotIn("scope", intake.clean_intake({"classification": {"scope": "galaxy"}})["classification"])

    def test_the_prompt_explains_each_level_and_asks_for_no_extra_call(self):
        prompt = intake.interpret_prompt("Build tic-tac-toe")
        for text in ("atomic change:", "small product:", "complex product:", "large product:", "not by how long the request is"):
            self.assertIn(text, prompt)
        self.assertEqual(prompt.count("Reply with ONE valid JSON object"), 1)          # still the one reading


class WhatEachLevelPlansTests(unittest.TestCase):
    """The brief's scenarios, each through the real classification path to the planner's instruction."""

    def planned(self, scope, **kw):
        seen = intake.clean_intake({"classification": intake.parse_interpretation(reply(scope, **kw))["classification"]})
        return intake.answers_block(seen)

    def test_change_a_button_colour_is_a_lightweight_standalone_change(self):
        text = self.planned("atomic change", complexity="low", risk="low")
        self.assertIn("PLANNING DEPTH (S1, quick change)", text)
        self.assertIn("verified", text)
        self.assertIn("no extra stories", text)
        for word in HIERARCHY_WORDS:
            self.assertNotIn(word, text.split("PLANNING DEPTH", 1)[1].lower())

    def test_add_a_leaderboard_gets_requirements_acceptance_criteria_and_a_bounded_plan(self):
        text = self.planned("feature")
        self.assertIn("(S2, feature)", text)
        for part in ("requirements", "acceptance criteria", "a plan of jobs and tasks"):
            self.assertIn(part, text)
        self.assertIn("one coherent feature", text)

    def test_build_tic_tac_toe_gets_a_lightweight_specification_and_single_job_tasks(self):
        text = self.planned("small product")
        self.assertIn("(S3, small product)", text)
        self.assertIn("lightweight product specification", text)
        self.assertIn("single job with coordinated tasks", text)
        self.assertIn("<=5 assumptions", text)
        self.assertIn("optional enhancements", text.lower())
        self.assertNotIn("roadmap", text.lower())
        self.assertEqual(scope_level.PLANNING_BUDGETS["S3"]["assumptions"], 5)
        self.assertEqual(scope_level.PLANNING_BUDGETS["S4"]["assumptions"], 10)
        self.assertIn("<=10 assumptions", self.planned("complex product"))
        self.assertIn("<=2 assumptions", self.planned("atomic change"))

    def test_corrections_and_time_follow_the_size_of_the_request(self):
        limits = lambda scope, **kw: tuple(scope_level.planning_limits({"scope": scope, "risk": kw.pop("risk", "low")}, **kw).values())
        self.assertEqual([limits(s) for s in scope_level.SCOPES], [("S1", 1, 5), ("S2", 2, 10), ("S3", 2, 10), ("S4", 3, 20), ("S5", 3, 30)])
        self.assertEqual(limits("atomic change", risk="high"), ("S1", 3, 20))
        self.assertEqual(limits("atomic change", stories=2), ("S2", 2, 10), "the plan came out bigger than the reading")
        self.assertEqual(tuple(scope_level.planning_limits(None).values()), ("", 3, 20))

    def test_the_review_is_told_how_much_the_request_said(self):
        self.assertIn("builder's to choose", scope_level.review_block("sparse"))
        self.assertIn("covers each thing", scope_level.review_block("detailed"))
        self.assertEqual(scope_level.review_block("partial") + scope_level.review_block(""), "")

    def test_a_multiplayer_card_game_gets_architecture_and_capabilities_with_only_the_first_increment_planned(self):
        text = self.planned("complex product")
        self.assertIn("(S4, complex product)", text)
        for part in ("a product specification", "the architecture and its constraints", "what depends on what"):
            self.assertIn(part, text)
        self.assertIn("first increment only", text)
        self.assertIn("one-line headline", text)

    def test_an_mmorpg_gets_a_phased_roadmap_and_foundational_decisions_not_hundreds_of_jobs(self):
        text = self.planned("large product")
        self.assertIn("(S5, large product)", text)
        for part in ("the product vision", "a phased roadmap", "the foundational decisions", "first bounded increment only"):
            self.assertIn(part, text)
        self.assertIn("do not decompose work that depends on something not yet built or decided", text)
        self.assertIn("recommendation", text)

    def test_a_request_with_no_reading_is_planned_exactly_as_before(self):
        self.assertEqual(scope_level.block({}), "")
        self.assertEqual(scope_level.block({"intent": ["fix"], "deliverable": "code"}), "")
        old = intake.answers_block({"classification": {"intent": ["fix"], "deliverable": "code"}})
        self.assertIn("FIRST READING", old)
        self.assertNotIn("PLANNING DEPTH", old)
        self.assertEqual(intake.answers_block({}), "")


class RiskIsNotScopeTests(unittest.TestCase):
    SPEC = living_spec.normalize({"pass": "combined", "title": "[Db] Add an index", "intent": "Add an index",
                                  "stories": [{"id": "story-1", "title": "Index", "summary": "Add an index"}]}, raw_input="Add an index")
    GROUNDED = {"tasks": [{"title": "Add the index", "description": "x", "acceptance_criteria": ["Queries use it"],
                           "likely_files": ["db/schema.py", "tests/test_schema.py"], "tests": ["test_index"], "complexity": "small"}]}
    CAPABLE = SimpleNamespace(tier=2, cost_factor=5.0)

    def test_a_small_but_risky_change_gets_oversight_without_a_bigger_plan(self):
        risky = reading("atomic change", complexity="low", risk="high")
        text = scope_level.block(risky)
        self.assertEqual(scope_level.level(risky), "S1")                      # still a quick change
        self.assertIn("high risk", text)
        for word in HIERARCHY_WORDS:
            self.assertNotIn(word, text.split("PLANNING DEPTH", 1)[1].lower())
        risk = risk_engine.evaluate(self.SPEC)
        plain = scope_level.require_review({"classification": reading("atomic change", risk="low")}, "bug")
        careful = scope_level.require_review({"classification": risky}, "bug")
        self.assertFalse(risk_engine.should_run_architect_verifier(self.SPEC, risk, self.GROUNDED, self.CAPABLE, require_intent_review=plain))
        self.assertTrue(risk_engine.should_run_architect_verifier(self.SPEC, risk, self.GROUNDED, self.CAPABLE, require_intent_review=careful))

    def test_review_rules_for_existing_jobs_do_not_change(self):
        self.assertTrue(scope_level.require_review({}, "feature"))
        self.assertTrue(scope_level.require_review(None, "feature"))
        self.assertFalse(scope_level.require_review({}, "bug"))
        self.assertFalse(scope_level.require_review(None, "quick"))
        self.assertFalse(scope_level.needs_oversight({"risk": "medium"}))

    def test_a_large_but_low_risk_product_is_not_given_extra_oversight_text(self):
        self.assertNotIn("high risk", scope_level.block(reading("large product", risk="low")))


class ReassessmentTests(unittest.TestCase):
    def test_a_quick_change_whose_plan_grows_is_raised_once_with_the_reason(self):
        grown = scope_level.reassess("S1", stories=1, tasks=5)
        self.assertEqual((grown["level"], grown["from"]), ("S2", "S1"))
        self.assertIn("5 tasks", grown["reason"])
        self.assertIn("2 outcomes", scope_level.reassess("S1", stories=2, tasks=1)["reason"])

    def test_nothing_is_raised_that_fits_and_nothing_is_lowered(self):
        self.assertIsNone(scope_level.reassess("S1", stories=1, tasks=3))
        self.assertIsNone(scope_level.reassess("S2", stories=3, tasks=5))
        for lv in ("", "S3", "S4", "S5"):
            self.assertIsNone(scope_level.reassess(lv, stories=9, tasks=40), lv)

    def test_a_plan_of_many_outcomes_is_a_product_whether_it_was_read_as_a_change_or_a_feature(self):
        for current in ("S1", "S2"):
            grown = scope_level.reassess(current, stories=4, tasks=2)
            self.assertEqual((grown["level"], grown["from"]), ("S3", current))
            self.assertIn("4 outcomes", grown["reason"])

    def test_a_plan_never_makes_a_request_a_complex_or_large_product_by_its_size(self):
        for current in ("S1", "S2", "S3"):
            grown = scope_level.reassess(current, stories=30, tasks=60)
            self.assertNotIn(grown and grown["level"], ("S4", "S5"))


class WiringTests(unittest.TestCase):
    def test_new_job_uses_the_one_review_rule_and_records_a_reassessment(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1] / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn("require_intent_review=scope_level.require_review(intake_seen, args.job_type)", src)
        self.assertIn('job["scope_level"] = grown', src)
        self.assertNotIn('require_intent_review=args.job_type == "feature"', src)


if __name__ == "__main__":
    unittest.main()
