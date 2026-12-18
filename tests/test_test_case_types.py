from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import plan_edit  # noqa: E402
from orchestrator.scripts import test_cases as tc  # noqa: E402

EIGHT = ("functionality", "user-interface", "performance", "integration", "usability", "database", "security", "user-acceptance")


class CategoryTests(unittest.TestCase):
    def test_there_are_the_eight_standard_categories(self):
        self.assertEqual(tc.CASE_TYPES, EIGHT)
        self.assertEqual(set(tc.CASE_TYPE_LABELS), set(EIGHT))

    def test_older_and_loose_names_map_onto_them(self):
        cases = {"unit": "functionality", "UI": "user-interface", "manual": "user-acceptance", "e2e": "integration",
                 "Security Test Cases": "security", "user interface": "user-interface", "user_acceptance": "user-acceptance",
                 "db": "database", "": "functionality", "nonsense": "functionality", None: "functionality"}
        for raw, expected in cases.items():
            self.assertEqual(tc.normalize_type(raw), expected, raw)

    def test_only_usability_and_user_acceptance_are_checked_by_hand(self):
        self.assertEqual({t for t in EIGHT if tc.is_manual({"type": t})}, {"usability", "user-acceptance"})
        self.assertTrue(tc.is_manual({"type": "manual"}))
        self.assertFalse(tc.is_manual({"type": "unit"}))

    def test_planner_output_is_normalized_and_manual_cases_carry_no_tests(self):
        cases = tc.normalize_cases([
            {"title": "Log in", "type": "Functionality", "expected": "Dashboard loads", "tests": ["test_login"]},
            {"title": "Signs off", "type": "user-acceptance", "expected": "ok", "tests": ["x"]},
            {"title": "Odd", "type": "weird", "expected": "ok"},
        ], 7)
        self.assertEqual([c["type"] for c in cases], ["functionality", "user-acceptance", "functionality"])
        self.assertEqual(cases[1]["tests"], [])

    def test_plan_needs_an_automated_case_not_just_hand_checked_ones(self):
        plan = {"test_cases": [{"title": "t", "type": "usability", "expected": "e"}]}
        self.assertTrue(any("automated" in p for p in tc.plan_problems(plan)))

    def test_the_planner_is_told_the_categories_and_the_four_fields(self):
        for text in (tc.PLANNER_INSTRUCTIONS, tc.TEST_CASE_SCHEMA):
            for category in EIGHT:
                self.assertIn(category, text)
        for field in ("title", "preconditions", "steps", "expected"):
            self.assertIn(f'"{field}"', tc.TEST_CASE_SCHEMA)

    def test_plan_editor_accepts_the_categories(self):
        job = {"status": "planned", "plan": {"tasks": [{"title": "A"}], "test_cases": []}}
        added = plan_edit.add_case(job, {"title": "Reject weak password", "type": "security", "expected": "Rejected",
                                         "preconditions": "Signup open", "steps": "Enter 'abc'\nSubmit"}, issue_number=3)
        self.assertEqual(added["type"], "security")
        self.assertEqual(added["steps"], ["Enter 'abc'", "Submit"])
        edited = plan_edit.edit_case(job, added["id"], {"type": "usability"})
        self.assertEqual((edited["type"], edited["tests"]), ("usability", []))

    def test_scope_purpose_and_method_survive_legacy_category_normalization(self):
        cases = tc.normalize_cases([
            {"title": "Retry", "type": "regression", "expected": "Saved", "tests": ["test_retry"]},
            {"title": "Keyboard", "type": "accessibility", "method": "automated", "scope": "end-to-end",
             "purpose": "accessibility", "expected": "Usable", "tests": ["keyboard"]},
            {"title": "Review", "type": "integration", "method": "manual", "expected": "Works"},
        ], 7)
        self.assertEqual((cases[0]["type"], cases[0]["purpose"]), ("functionality", "regression"))
        self.assertEqual((cases[1]["type"], cases[1]["method"], cases[1]["tests"]), ("usability", "automated", ["keyboard"]))
        self.assertEqual((cases[2]["type"], cases[2]["method"]), ("integration", "manual"))
        self.assertFalse(tc.is_manual(cases[1]))
        self.assertTrue(tc.is_manual(cases[2]))

    def test_bad_explicit_dimensions_are_rejected_and_cannot_turn_a_case_manual(self):
        case = {"title": "T", "type": "usability", "method": "unknown", "expected": "Works"}
        self.assertFalse(tc.is_manual(case))
        self.assertIn("method must be", tc.plan_problems({"test_cases": [case]})[0])

    def test_plan_editor_keeps_explicit_automated_usability(self):
        job = {"status": "planned", "plan": {"tasks": [{"title": "A"}], "test_cases": []}}
        case = plan_edit.add_case(job, {"title": "Keyboard", "type": "usability", "method": "automated",
                                        "purpose": "accessibility", "expected": "Works", "tests": ["test_keyboard"]})
        self.assertEqual(case["tests"], ["test_keyboard"])
        edited = plan_edit.edit_case(job, case["id"], {"scope": "end-to-end"})
        self.assertEqual((edited["scope"], edited["method"], edited["tests"]), ("end-to-end", "automated", ["test_keyboard"]))

    def test_case_view_preserves_the_dimensions_and_named_checks(self):
        import tempfile
        from orchestrator.web import server
        case = {"id": "TC-1-01", "title": "Keyboard", "type": "usability", "method": "automated",
                "scope": "end-to-end", "purpose": "accessibility", "checks": ["accessibility"],
                "expected": "Usable", "tests": ["test_keyboard"]}
        with tempfile.TemporaryDirectory() as tmp:
            row = server.test_case_view(Path(tmp), [case])["cases"][0]
        self.assertEqual((row["scope"], row["purpose"], row["method"], row["checks"]),
                         ("end-to-end", "accessibility", "automated", ["accessibility"]))
        self.assertNotEqual(row["status"], "manual")


if __name__ == "__main__":
    unittest.main()
