"""Decision records are written by the questions and answers the product really has, not only by tests (review finding: nothing
outside decisions.py ever opened a decision). Every path that asks or answers a question leaves it in the job, so the store is
reconciled from the job (decisions.reconcile_jobs); these feed it through the real functions that write that record."""
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
for path in (PACKAGE_ROOT, PACKAGE_ROOT / "orchestrator" / "scripts"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import common  # noqa: E402
from orchestrator import decisions, intake  # noqa: E402
from tests.test_web_ui import ServerTestCase  # noqa: E402

PRICING = "Should players pay a subscription price to join a ranked match?"
TECHNICAL = "Which helper should the date parsing use?"      # routed by kind: the agent decides from the code


def job(job_id="job-a", feature="lobby", **extra):
    return {"job_id": job_id, "feature": feature, "clarification_history": [], **extra}


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def reconcile(self, *jobs, ids=None):
        return decisions.reconcile_jobs(self.rt, list(jobs), existing_ids=ids)

    def all(self):
        return decisions.load(self.rt)


class EveryPathThatAnswersLeavesADecisionTests(LifecycleCase):
    def test_the_persons_answer_is_an_accepted_decision_by_the_person(self):
        j = job()
        common.record_clarification(j, PRICING, "Free to play, cosmetics only")
        self.assertEqual(self.reconcile(j)["recorded"], 1)
        [d] = self.all()
        self.assertEqual((d["status"], d["decided_by"], d["answer"], d["category"]), ("accepted", "person", "Free to play, cosmetics only", "product-defining"))

    def test_a_yolo_autoresponse_is_a_delegated_decision(self):
        j = job(yolo=True)
        common.autorespond(j, "Which colour should the lobby use?", "planner")
        self.reconcile(j)
        self.assertEqual([d["decided_by"] for d in self.all()], ["delegated"])

    def test_a_question_the_router_settled_is_a_default_and_the_architects_is_autonomous(self):
        j = job()
        self.assertTrue(common.answer_without_person(j, TECHNICAL, "builder", root=None))      # settled without a person
        common.record_clarification(j, "How should the schema be migrated?", "Additive column first")
        j["clarification_history"][-1].update(auto=True, routed="architect")
        self.reconcile(j)
        self.assertEqual(sorted(d["decided_by"] for d in self.all()), ["autonomous", "default"])

    def test_the_intake_pages_answers_count_and_let_ai_decide_is_a_delegation(self):
        answers = [{"id": "q1", "question": "Who is it for?", "answer": "Casual players", "chosen": "option"},
                   {"id": "q2", "question": "Which platforms first?", "answer": "AI decides", "chosen": "ai"}]
        j = job(clarification_history=intake.clarification_entries({"answers": answers}, "2026-12-12T10:00:00"))
        self.reconcile(j)
        self.assertEqual({d["question"]: d["decided_by"] for d in self.all()}, {"Who is it for?": "person", "Which platforms first?": "delegated"})

    def test_running_it_again_changes_nothing(self):
        j = job()
        common.record_clarification(j, PRICING, "Free to play")
        self.reconcile(j)
        again = self.reconcile(j)
        self.assertEqual((again, len(self.all())), ({"recorded": 0, "opened": 0, "closed": 0, "withdrawn": 0}, 1))

    def test_two_answers_to_the_same_question_at_different_times_are_two_records(self):
        j = job()
        common.record_clarification(j, PRICING, "Free")
        j["clarification_history"][-1]["timestamp"] = "2026-12-12T10:00:00"
        common.record_clarification(j, PRICING, "Subscription")
        j["clarification_history"][-1]["timestamp"] = "2026-12-12T11:00:00"
        self.reconcile(j)
        self.assertEqual(sorted(d["answer"] for d in self.all()), ["Free", "Subscription"])


class AQuestionStillWaitingIsOpenUntilItIsAnsweredTests(LifecycleCase):
    def test_a_waiting_question_is_open_and_the_answer_closes_the_same_record(self):
        j = job(human_clarification_question=PRICING)
        self.assertEqual(self.reconcile(j)["opened"], 1)
        [opened] = self.all()
        self.assertEqual((opened["status"], opened["blocking"], opened["affects"]["jobs"]), ("open", True, ["job-a"]))
        common.record_clarification(j, PRICING, "Free to play")                 # what answering does: records it and clears the question
        self.assertEqual(self.reconcile(j)["closed"], 1)
        [closed] = self.all()
        self.assertEqual((closed["id"], closed["status"], closed["answer"], closed["decided_by"], closed["blocking"]),
                         (opened["id"], "accepted", "Free to play", "person", False))

    def test_a_question_that_stops_being_asked_without_an_answer_is_withdrawn_not_left_open(self):
        j = job(human_clarification_question=PRICING)
        self.reconcile(j)
        j["human_clarification_question"] = None
        self.assertEqual(self.reconcile(j)["withdrawn"], 1)
        self.assertEqual([d["status"] for d in self.all()], ["withdrawn"])
        self.assertEqual(decisions.holds(self.all(), ["lobby"]), {})

    def test_a_question_whose_job_is_gone_is_withdrawn(self):
        self.reconcile(job(human_clarification_question=PRICING))
        self.assertEqual(self.reconcile(ids={"some-other-job"})["withdrawn"], 1)
        self.assertEqual(self.reconcile(job(job_id="job-b"), ids={"job-b"})["withdrawn"], 0)

    def test_a_changed_question_replaces_the_one_before(self):
        j = job(human_clarification_question=PRICING)
        self.reconcile(j)
        j["human_clarification_question"] = "Should ranked matches have a ladder reset every season?"
        done = self.reconcile(j)
        self.assertEqual((done["opened"], done["withdrawn"]), (1, 1))
        self.assertEqual(sorted(d["status"] for d in self.all()), ["open", "withdrawn"])

    def test_a_question_waiting_on_a_job_does_not_hold_the_epics_other_work(self):
        self.reconcile(job(human_clarification_question=PRICING))
        self.assertEqual(decisions.holds(self.all(), ["lobby", "chat"]), {})      # the job already shows as needing the person


class WhatTheRestOfTheProductSeesTests(LifecycleCase):
    def test_a_high_impact_answer_informs_every_later_plan_and_a_detail_stays_with_its_job(self):
        a = job("job-a")
        common.record_clarification(a, PRICING, "Free to play, cosmetics only")
        common.record_clarification(a, "What should the lobby button say?", "Play")
        self.reconcile(a)
        by_q = {d["question"]: d for d in self.all()}
        self.assertTrue(by_q[PRICING]["affects"]["product"])
        self.assertFalse(by_q["What should the lobby button say?"]["affects"]["product"])
        other = {"job_id": "job-b", "feature": "chat"}
        block = decisions.context_block(self.all(), other)
        self.assertIn("Free to play, cosmetics only", block)
        self.assertNotIn("What should the lobby button say?", block)

    def test_a_job_s_own_answers_do_not_change_what_its_own_plan_was_made_under(self):
        a = job("job-a")
        before = decisions.digest(self.all(), a)
        common.record_clarification(a, PRICING, "Free to play")
        self.reconcile(a)
        self.assertEqual(decisions.digest(self.all(), a), before)                  # its own history, not a change of decisions
        self.assertEqual(decisions.context_block(self.all(), a), "")

    def test_but_it_does_change_the_plans_of_other_jobs_made_without_it(self):
        other = {"job_id": "job-b", "feature": "chat"}
        before = decisions.digest(self.all(), other)
        a = job("job-a")
        common.record_clarification(a, PRICING, "Free to play")
        self.reconcile(a)
        self.assertNotEqual(decisions.digest(self.all(), other), before)

    def test_a_detail_answered_on_one_job_leaves_other_jobs_plans_alone(self):
        other = {"job_id": "job-b", "feature": "lobby"}                              # even on the same epic
        before = decisions.digest(self.all(), other)
        a = job("job-a")
        common.record_clarification(a, "What should the lobby button say?", "Play")
        self.reconcile(a)
        self.assertEqual(decisions.digest(self.all(), other), before)


class TheServerKeepsTheStoreInStepTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        from orchestrator.web import server as ui
        self.ui = ui
        self.jobs = ui.jobs_dir(self.root)
        self.rt = decisions.runtime_for(self.root)

    def write(self, name, **fields):
        import json
        (self.jobs / f"{name}.json").write_text(json.dumps({"job_id": name, **fields}))

    def test_a_tick_records_what_the_jobs_asked_and_were_answered(self):
        self.write("job-q", human_clarification_question=PRICING, feature="lobby")
        self.write("job-a", clarification_history=[{"question": "Who is it for?", "answer": "Casual players", "timestamp": "2026-12-12T10:00:00"}])
        done = self.server.decisions_tick()
        self.assertEqual((done["opened"], done["recorded"]), (1, 1))
        self.assertEqual(sorted(d["status"] for d in decisions.load(self.rt)), ["accepted", "open"])

    def test_it_reads_only_what_changed_and_does_nothing_when_nothing_did(self):
        self.write("job-a", clarification_history=[{"question": "Who is it for?", "answer": "Casual players", "timestamp": "t1"}])
        self.assertIsNotNone(self.server.decisions_tick())
        self.assertIsNone(self.server.decisions_tick())
        self.write("job-a", clarification_history=[{"question": "Who is it for?", "answer": "Casual players", "timestamp": "t1"},
                                                    {"question": "Which platforms first?", "answer": "Web", "timestamp": "t2"}])
        self.assertEqual(self.server.decisions_tick()["recorded"], 1)
        self.assertEqual(len(decisions.load(self.rt)), 2)

    def test_a_discarded_job_s_waiting_question_is_withdrawn(self):
        self.write("job-q", human_clarification_question=PRICING)
        self.server.decisions_tick()
        (self.jobs / "job-q.json").unlink()
        self.assertEqual(self.server.decisions_tick()["withdrawn"], 1)

    def test_the_notifier_runs_the_tick(self):
        src = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text(encoding="utf-8")
        self.assertIn("self.decisions_tick()", src)


if __name__ == "__main__":
    unittest.main()
