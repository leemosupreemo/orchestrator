"""Adaptive product planning, slice 4: decision records (docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

One record per decision with a stable id, a category, a recommendation and reasons, and what it affects. A decision that blocks
holds only the work it affects; an accepted one reaches the planners it concerns by id; changing one makes only the plans made
under it stale.
"""
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import decisions, oversight, plan_run, risk_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))

PRODUCT = "Should players pay a subscription price to join a ranked match?"
TECHNICAL = "Which database schema migration approach should store match history?"
DESIGN = "What colour should the ready button be?"
DETAIL = "What should the helper function be named?"


class DecisionCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def d(self, n):
        """The id of the nth decision recorded (ids are random)."""
        return decisions.load(self.rt)[n - 1]["id"]

    def open(self, question=PRODUCT, **kw):
        kw.setdefault("recommended", "Free to play")
        return decisions.open_decision(self.rt, question, **kw)


class CategoryAndPolicyTests(DecisionCase):
    def test_each_question_falls_in_one_of_the_four_categories(self):
        self.assertEqual(decisions.category(PRODUCT), "product-defining")
        self.assertEqual(decisions.category(TECHNICAL), "high-impact technical")
        self.assertEqual(decisions.category(DESIGN), "reversible design")
        self.assertEqual(decisions.category(DETAIL), "implementation detail")
        self.assertEqual(decisions.category(DETAIL, kind="product"), "product-defining")        # the asker knows
        self.assertEqual(decisions.category(DETAIL, kind="technical"), "high-impact technical")

    def test_it_agrees_with_the_router_the_agents_questions_already_go_through(self):
        import common
        for question, kind, expected in ((PRODUCT, "product", "product-defining"), (TECHNICAL, "architecture", "high-impact technical")):
            self.assertEqual(common.route_question(question)["kind"], kind)
            self.assertEqual(decisions.category(question), expected)
        self.assertEqual(common.route_question(DETAIL)["action"], "ask")        # unrouted questions still ask; this module does not change that
        self.assertIn(decisions.category(DETAIL), ("reversible design", "implementation detail"))

    def test_what_each_category_needs_from_the_person(self):
        P, T, D, I = decisions.CATEGORIES
        self.assertEqual([decisions.policy(c) for c in (P, T, D, I)], ["ask", "recommend", "default", "decide"])
        self.assertEqual([decisions.policy(c, delegated=True) for c in (P, T, D, I)], ["decide", "decide", "default", "decide"])

    def test_a_scope_expansion_is_always_asked_even_when_delegated(self):
        for c in decisions.CATEGORIES:
            self.assertEqual(decisions.policy(c, delegated=True, expands_scope=True), "ask")


class RecordTests(DecisionCase):
    def test_a_product_defining_decision_waits_for_the_person_with_its_recommendation(self):
        d = self.open(rationale="Lowest barrier to a first match", options=["Free to play", "Subscription"],
                      trade_offs=["Free: slower revenue", "Subscription: fewer players"])
        self.assertEqual((d["id"], d["status"], d["category"]), (self.d(1), "open", "product-defining"))
        self.assertEqual((d["recommended"], d["rationale"]), ("Free to play", "Lowest barrier to a first match"))
        self.assertEqual(len(d["trade_offs"]), 2)

    def test_delegation_answers_it_with_the_recommendation_and_says_so(self):
        d = self.open(delegated=True)
        self.assertEqual((d["status"], d["answer"], d["decided_by"]), ("accepted", "Free to play", "delegated"))

    def test_delegation_never_answers_a_scope_expansion_or_one_with_no_recommendation(self):
        self.assertEqual(self.open(delegated=True, expands_scope=True)["status"], "open")
        self.assertEqual(self.open(delegated=True, recommended="")["status"], "open")

    def test_lesser_decisions_are_resolved_and_recorded_without_asking(self):
        design = self.open(DESIGN, recommended="Green")
        detail = self.open(DETAIL, recommended="load_rows")
        self.assertEqual((design["status"], design["decided_by"]), ("accepted", "default"))
        self.assertEqual((detail["status"], detail["decided_by"]), ("accepted", "autonomous"))

    def test_ids_are_stable_and_never_reused(self):
        a, b = self.open(), self.open(DESIGN, recommended="Green")
        self.assertNotEqual(a["id"], b["id"])
        self.assertRegex(a["id"], r"^D-[0-9a-f]{6}$")
        decisions.accept(self.rt, self.d(1), "Subscription")
        new = decisions.supersede(self.rt, self.d(1), "Free to play")
        self.assertEqual([d["id"] for d in decisions.load(self.rt)], [a["id"], b["id"], new["id"]])
        self.assertEqual(len({a["id"], b["id"], new["id"]}), 3)

    def test_accepting_needs_an_open_decision_an_answer_and_a_known_decider(self):
        self.open()
        with self.assertRaisesRegex(decisions.DecisionError, "answer"):
            decisions.accept(self.rt, self.d(1), " ")
        with self.assertRaisesRegex(decisions.DecisionError, "person or by delegation"):
            decisions.accept(self.rt, self.d(1), "Free", by="a model")
        d = decisions.accept(self.rt, self.d(1), "Free to play", rationale="Matches the pitch")
        self.assertEqual((d["status"], d["decided_by"], d["rationale"]), ("accepted", "person", "Matches the pitch"))
        with self.assertRaisesRegex(decisions.DecisionError, "supersede"):
            decisions.accept(self.rt, self.d(1), "Something else")

    def test_changing_a_decision_keeps_the_old_answer_and_why(self):
        self.open(rationale="Barrier to entry", affects={"features": ["matches"]})
        decisions.accept(self.rt, self.d(1), "Free to play", by="person")
        new = decisions.supersede(self.rt, self.d(1), "Subscription", rationale="Servers cost money")
        old = decisions.get(decisions.load(self.rt), self.d(1))
        self.assertEqual(old["status"], "superseded")
        self.assertEqual((new["supersedes"], new["revision"], new["affects"]["features"]), (self.d(1), 2, ["matches"]))
        self.assertEqual(new["history"][0]["answer"], "Free to play")
        self.assertEqual(new["history"][0]["rationale"], "Barrier to entry")
        with self.assertRaisesRegex(decisions.DecisionError, "accepted"):
            decisions.supersede(self.rt, self.d(1), "Again")                      # D-1 is superseded now

    def test_a_decision_needs_a_question(self):
        with self.assertRaises(decisions.DecisionError):
            decisions.open_decision(self.rt, "  ")


class BlockingAndSurfacingTests(DecisionCase):
    def test_a_blocking_decision_holds_only_the_work_it_affects(self):
        self.open(affects={"features": ["payments"]}, blocking=True)
        self.open(DESIGN, recommended="", affects={"features": ["lobby"]}, blocking=False)
        held = decisions.holds(decisions.load(self.rt), ["payments", "lobby", "chat"])
        self.assertEqual(list(held), ["payments"])
        self.assertIn(self.d(1), held["payments"][0])

    def test_a_decision_about_the_whole_product_holds_every_feature_until_answered(self):
        self.open(affects={"product": True})
        self.assertEqual(sorted(decisions.holds(decisions.load(self.rt), ["a", "b"])), ["a", "b"])
        decisions.accept(self.rt, self.d(1), "Free to play")
        self.assertEqual(decisions.holds(decisions.load(self.rt), ["a", "b"]), {})

    def test_the_plan_run_starts_independent_work_while_the_blocked_work_waits(self):
        from orchestrator import features
        pay = features.create(self.rt, "Payments")["id"]
        lobby = features.create(self.rt, "Lobby")["id"]
        self.open(affects={"features": [pay]})
        run = {"id": "r", "features": [pay, lobby], "auto_approve": False, "paused": False, "finished": False, "starting": {}}
        held = decisions.holds(decisions.load(self.rt), [pay, lobby])
        out = plan_run.decide(run, features.load(self.rt), [], 5, holds=held)
        self.assertEqual(out["start"], [lobby])
        row = next(r for r in out["rows"] if r["feature"] == pay)
        self.assertEqual(row["state"], "waiting")
        self.assertIn("Waiting for a decision: " + self.d(1), row["detail"])
        decisions.accept(self.rt, self.d(1), "Free to play")
        again = plan_run.decide(run, features.load(self.rt), [], 5, holds=decisions.holds(decisions.load(self.rt), [pay, lobby]))
        self.assertEqual(sorted(again["start"]), sorted([pay, lobby]))

    def test_no_more_than_three_are_asked_at_once_blocking_and_product_defining_first(self):
        for q, kw in ((DESIGN, {"recommended": ""}), (TECHNICAL, {}), (PRODUCT, {}), ("Which privacy policy applies to chat logs?", {}),
                      ("Which payment provider do we use?", {"blocking": False})):
            self.open(q, **kw)
        batch = decisions.batch(decisions.load(self.rt))
        self.assertEqual(len(batch["ask"]), 3)
        self.assertEqual(batch["later"], 2)
        self.assertTrue(all(d["blocking"] for d in batch["ask"]))
        self.assertEqual(batch["ask"][0]["category"], "product-defining")

    def test_a_decision_is_raised_only_when_its_work_is_relevant(self):
        self.open(affects={"features": ["endgame"]})
        self.open("Which privacy rules apply to accounts?", affects={"features": ["accounts"]})
        self.open("Who is the product for?", kind="product", affects={"product": True})
        now = decisions.batch(decisions.load(self.rt), relevant_features={"accounts"})
        self.assertEqual(sorted(d["id"] for d in now["ask"]), sorted([self.d(2), self.d(3)]))
        self.assertEqual(now["later"], 1)                                      # the endgame one is not asked yet
        self.assertEqual(len(decisions.batch(decisions.load(self.rt))["ask"]), 3)


class WhatReachesPlansTests(DecisionCase):
    def jobs(self):
        return {"a": {"job_id": "a", "feature": "matches"}, "b": {"job_id": "b", "feature": "chat"},
                "c": {"job_id": "c", "feature": None, "spec": {"functional_requirements": [{"id": "R-4", "text": "Ranked"}]}}}

    def test_a_planner_gets_only_the_decisions_that_concern_its_job_by_id(self):
        self.open(affects={"features": ["matches"]}, rationale="Fair play")
        decisions.accept(self.rt, self.d(1), "Free to play")
        self.open("Which privacy rules apply to chat?", recommended="", kind="product", affects={"features": ["chat"]})
        decisions.accept(self.rt, self.d(2), "Keep logs 30 days")
        self.open("Whole product audience?", kind="product", affects={"product": True})
        decisions.accept(self.rt, self.d(3), "Casual players")
        everything = decisions.load(self.rt)
        block = decisions.context_block(everything, self.jobs()["a"])
        self.assertIn(self.d(1) + " (product-defining): " + PRODUCT, block)
        self.assertIn("Why: Fair play", block)
        self.assertIn(self.d(3), block)                                             # the whole product's
        self.assertNotIn(self.d(2), block)                                          # chat's, not this job's
        self.assertEqual(decisions.context_block([], self.jobs()["a"]), "")
        self.assertEqual(decisions.context_block(everything, {"job_id": "z", "feature": "other"}).count("D-"), 1)   # only D-3

    def test_a_requirement_level_decision_reaches_the_job_that_owns_the_requirement(self):
        self.open("Is ranked play free?", kind="product", affects={"requirements": ["R-4"]})
        decisions.accept(self.rt, self.d(1), "Yes")
        self.assertEqual([d["id"] for d in decisions.for_job(decisions.load(self.rt), self.jobs()["c"])], [self.d(1)])
        self.assertEqual(decisions.for_job(decisions.load(self.rt), self.jobs()["a"]), [])

    def test_the_context_is_bounded(self):
        for i in range(40):
            self.open(f"Decision {i} about pricing?", kind="product", affects={"product": True})
            decisions.accept(self.rt, self.d(i + 1), "Yes " * 30)
        block = decisions.context_block(decisions.load(self.rt), {"job_id": "x"})
        self.assertLessEqual(len(block), decisions.CONTEXT_CHARS + 200)
        self.assertIn("more (ask for them by id)", block)

    def test_the_planner_prompt_is_given_them(self):
        src = (ROOT / "orchestrator" / "scripts" / "new_job.py").read_text(encoding="utf-8")
        self.assertIn("decisions.context_block(decisions.load(decisions.runtime_for(ROOT))", src)


class RevisionStalenessTests(DecisionCase):
    """A requirement or decision changes mid-development: only the plans made under it are revised."""

    def make_job(self, feature):
        job = {"job_id": f"job-{feature}", "feature": feature, "verification_required": True, "status": "planned",
               "plan": {"tasks": [{"title": "T", "description": "d", "likely_files": ["a.py"], "acceptance_criteria": ["x"], "tests": ["t"]}]},
               "spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}], "acceptance_criteria": ["x"]}}
        return job

    def setUp(self):
        super().setUp()
        self.root = Path(self._tmp.name) / "project"
        (self.root / ".orchestrator").mkdir(parents=True)
        self.rt = self.root / ".orchestrator"

    def block(self, job):
        return oversight.dispatch_block(job, self.root)

    def approved(self, feature):
        job = self.make_job(feature)
        job["plan_approval"] = {"by": "architect", "fingerprint": oversight.job_fingerprint(job, self.root),
                                "fingerprint_version": oversight.FINGERPRINT_VERSION}
        return job

    def test_changing_a_decision_makes_only_the_jobs_it_affects_need_approval_again(self):
        self.open(affects={"features": ["matches"]})
        decisions.accept(self.rt, self.d(1), "Free to play")
        affected, other = self.approved("matches"), self.approved("chat")
        self.assertEqual((self.block(affected), self.block(other)), ("", ""))
        decisions.supersede(self.rt, self.d(1), "Subscription")
        self.assertIn("changed after it was approved", self.block(affected))
        self.assertEqual(self.block(other), "")                                 # unrelated work is not discarded or re-approved

    def test_a_new_decision_after_the_plan_also_makes_it_stale_but_a_job_no_decision_touches_never_is(self):
        job = self.approved("matches")
        self.open(affects={"features": ["matches"]})
        decisions.accept(self.rt, self.d(1), "Free to play")
        self.assertIn("changed after it was approved", self.block(job))
        untouched = self.approved("chat")
        self.open("Whole product?", kind="product", affects={"features": ["elsewhere"]})
        decisions.accept(self.rt, self.d(2), "Yes")
        self.assertEqual(self.block(untouched), "")

    def test_approvals_made_before_this_keep_working_and_a_job_with_no_decisions_has_the_old_shape(self):
        job = self.make_job("matches")
        legacy = oversight.job_fingerprint(job, self.root, version=2)
        job["plan_approval"] = {"by": "architect", "fingerprint": legacy, "fingerprint_version": 2}
        self.open(affects={"features": ["matches"]})
        decisions.accept(self.rt, self.d(1), "Free to play")
        self.assertEqual(self.block(job), "")                                   # a version-2 approval is checked as version 2
        self.assertEqual(decisions.digest(decisions.load(self.rt), {"job_id": "x", "feature": "none"}), "")


if __name__ == "__main__":
    unittest.main()
