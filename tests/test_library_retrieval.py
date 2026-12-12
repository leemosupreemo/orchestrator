"""The planner's view of the test library puts the cases that bear on the request first and never lets newer, unrelated
cases push them out when the budget is reached; the taxonomy accepts what the planner may record."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import test_cases as tc


def case(n, area="General", title=None, **more):
    return {"id": f"TC-1-{n:02d}", "area": area, "title": title or f"Unrelated screen {n}", "type": "functionality",
            "scope": "unit", "purpose": "functional", "method": "automated", "priority": "medium", "preconditions": [],
            "steps": [], "expected": "It works.", "covers": [], "tests": [f"Screen{n}Tests"], "source_job": None, **more}


class LibraryRetrievalTests(unittest.TestCase):
    def library(self, cases):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        tc.write_cases(root, cases)
        return root

    def shown(self, root, **kw):
        return [line.split()[1] for line in tc.library_index(root, limit=5, **kw).splitlines()[1:] if line.startswith("- TC-")]

    def test_a_small_library_is_listed_whole(self):
        root = self.library([case(n) for n in range(1, 4)])
        self.assertEqual(len(self.shown(root, query="anything at all")), 3)

    def test_more_matches_than_the_budget_never_let_unrelated_recent_cases_in(self):
        """The old selection kept every unrelated case once the matches filled the budget."""
        matches = [case(n, area="Inventory", title=f"Inventory transfer {n}") for n in range(1, 9)]
        recent = [case(n, title=f"Unrelated screen {n}") for n in range(20, 30)]
        shown = self.shown(self.library(matches + recent), query="inventory transfer between players")
        self.assertEqual(len(shown), 5)
        self.assertTrue(all(i in {c["id"] for c in matches} for i in shown), shown)

    def test_a_case_covering_the_requirement_beats_a_closer_title_match_that_covers_nothing(self):
        pad = [case(n) for n in range(3, 12)]
        direct = case(1, title="Totals", covers=["Cart total includes shipping"])
        titled = case(2, title="Cart shipping total page")
        shown = self.shown(self.library(pad + [titled, direct]), query="cart total includes shipping")
        self.assertEqual(shown[0], direct["id"])
        self.assertIn(titled["id"], shown)

    def test_order_follows_how_directly_each_case_bears_on_the_request(self):
        pad = [case(n) for n in range(10, 30)]
        covering = case(1, title="A", covers=["Players can trade"])
        guarding = case(2, title="B", invariant="A trade is never applied twice")
        regression = case(3, title="Trading regression", purpose="regression", tests=["TradeTests"])
        component = case(4, area="Trading", title="Trade ledger", tests=["LedgerTests"])
        functional = case(5, title="Trade history list")
        library = self.library(pad + [functional, component, regression, guarding, covering])
        shown = self.shown(library, query="players can trade", likely_files=["game/ledger.py"],
                           invariants=["A trade is never applied twice"])
        self.assertEqual(shown[:3], [covering["id"], guarding["id"], regression["id"]])

    def test_an_enduring_rule_is_shown_with_the_case_that_guards_it_and_its_test(self):
        guard = case(1, title="No double charge", invariant="A transaction is never charged twice", tests=["ChargeTests.test_once"])
        text = tc.library_index(self.library([guard]), limit=5)
        self.assertIn("always holds: A transaction is never charged twice", text)
        self.assertIn("test: ChargeTests.test_once", text)

    def test_an_invariant_the_request_does_not_touch_does_not_promote_cases(self):
        pad = [case(n) for n in range(10, 30)]
        payments = case(1, title="Charging", covers=["Payments settle once"], invariant="A transaction is never charged twice")
        shown = self.shown(self.library(pad + [payments]), query="rename the lobby banner", invariants=["A transaction is never charged twice"])
        self.assertNotEqual(shown[0], payments["id"])

    def test_with_nothing_to_match_the_newest_cases_are_listed_as_before(self):
        cases = [case(n) for n in range(1, 11)]
        self.assertEqual(self.shown(self.library(cases)), [c["id"] for c in reversed(cases[-5:])])

    def test_the_omitted_count_is_still_stated(self):
        text = tc.library_index(self.library([case(n) for n in range(1, 9)]), limit=5)
        self.assertIn("3 more library cases omitted", text)

    def test_the_planned_invariant_is_kept_when_a_case_is_normalized(self):
        raw = [{"title": "Once", "expected": "One charge.", "invariant": "  A transaction is never charged twice  ", "tests": ["T"]}]
        self.assertEqual(tc.normalize_cases(raw, 9)[0]["invariant"], "A transaction is never charged twice")
        self.assertNotIn("invariant", tc.normalize_cases([{"title": "x", "expected": "y", "tests": ["T"]}], 9)[0])


class TaxonomyTests(unittest.TestCase):
    def test_the_full_scope_and_purpose_lists_are_accepted(self):
        for scope in ("unit", "component", "integration", "end-to-end", "system"):
            self.assertEqual(tc.case_dimensions({"scope": scope})["scope"], scope)
        for purpose in ("functional", "regression", "contract", "recovery", "concurrency", "security", "accessibility",
                        "performance", "acceptance", "negative", "boundary", "ai-evaluation"):
            self.assertEqual(tc.case_dimensions({"purpose": purpose})["purpose"], purpose)

    def test_spellings_of_ai_evaluation_and_the_manual_method_read_correctly(self):
        for spelled in ("AI evaluation", "ai_evaluation", "ai-evaluation"):
            self.assertEqual(tc.case_dimensions({"purpose": spelled})["purpose"], "ai-evaluation")
        self.assertEqual(tc.case_dimensions({"method": "manual"})["method"], "manual")

    def test_legacy_cases_without_dimensions_read_as_before(self):
        self.assertEqual(tc.case_dimensions({"type": "unit"}), {"scope": "unit", "purpose": "functional", "method": "automated"})
        self.assertEqual(tc.case_dimensions({"type": "security"})["purpose"], "security")
        self.assertEqual(tc.case_dimensions({"type": "user-acceptance"})["method"], "manual")

    def test_an_unknown_value_is_still_refused(self):
        with self.assertRaises(tc.TestCaseError):
            tc.case_dimensions({"purpose": "mutation"})

    def test_no_category_is_required_of_a_plan(self):
        cases = tc.normalize_cases([{"title": "Only one", "expected": "Fine.", "purpose": "boundary", "tests": ["T"]}], 3)
        self.assertEqual([c["purpose"] for c in cases], ["boundary"])


if __name__ == "__main__":
    unittest.main()
