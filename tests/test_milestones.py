"""Adaptive product planning, slice 2: optional milestones with a derived status
(docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

An epic is the existing feature. A milestone adds a measurable outcome above epics; its status is worked out from the epics and
from a recorded demonstration, never set by hand, and no epic of a milestone that waits on another is started early.
"""
import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import features, milestones, plan_run


def done(runtime, *ids):
    for fid in ids:
        features.set_status(runtime, fid, "complete")


class MilestoneCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.lobby = features.create(self.rt, "Lobby")["id"]
        self.cards = features.create(self.rt, "Card play", depends_on=[self.lobby])["id"]
        self.chat = features.create(self.rt, "Chat")["id"]

    def make(self, name, epics=(), depends_on=(), criteria=("It works end to end",)):
        return milestones.create(self.rt, name, f"{name} outcome", list(criteria), epics=list(epics), depends_on=list(depends_on))["id"]

    def state(self, mid, jobs=None):
        rows = milestones.rollup(milestones.load(self.rt), features.load(self.rt), jobs)
        return next(r for r in rows if r["id"] == mid)


class DefinitionTests(MilestoneCase):
    def test_a_milestone_needs_a_name_an_outcome_and_a_criterion(self):
        for args in (("", "Outcome", ["c"]), ("Name", "", ["c"]), ("Name", "Outcome", []), ("Name", "Outcome", ["", "  "])):
            with self.assertRaises(milestones.MilestoneError, msg=args):
                milestones.create(self.rt, *args)
        self.assertEqual(milestones.load(self.rt), [])

    def test_it_has_a_stable_unique_id_that_survives_a_rename(self):
        a = self.make("Playable table")
        b = self.make("Playable table")
        self.assertNotEqual(a, b)
        milestones.update(self.rt, a, name="First playable")
        self.assertEqual([m["id"] for m in milestones.load(self.rt)], [a, b])
        self.assertEqual(milestones.get(milestones.load(self.rt), a)["name"], "First playable")

    def test_epics_and_dependencies_must_exist(self):
        with self.assertRaisesRegex(milestones.MilestoneError, "Unknown epic"):
            self.make("M", epics=["nope"])
        with self.assertRaisesRegex(milestones.MilestoneError, "Unknown milestone"):
            self.make("M", depends_on=["nope"])

    def test_circles_and_self_dependencies_are_refused(self):
        a, b = self.make("A"), self.make("B", depends_on=[])
        milestones.update(self.rt, b, depends_on=[a])
        with self.assertRaisesRegex(milestones.MilestoneError, "circle"):
            milestones.update(self.rt, a, depends_on=[b])
        with self.assertRaisesRegex(milestones.MilestoneError, "itself"):
            milestones.update(self.rt, a, depends_on=[a])

    def test_deleting_one_frees_the_milestones_that_waited_on_it(self):
        a = self.make("A", epics=[self.lobby])
        b = self.make("B", epics=[self.cards], depends_on=[a])
        self.assertEqual(self.state(b)["status"], "waiting")
        milestones.delete(self.rt, a)
        self.assertEqual(self.state(b)["waiting_on"], [])
        self.assertTrue(features.load(self.rt))           # the epics are untouched
        with self.assertRaises(milestones.MilestoneError):
            milestones.delete(self.rt, a)

    def test_the_file_is_written_whole_and_stays_valid_json(self):
        self.make("A")
        data = json.loads(milestones.store_path(self.rt).read_text(encoding="utf-8"))
        self.assertEqual(len(data["milestones"]), 1)
        self.assertEqual(list(self.rt.glob(".milestones.json-*")), [])        # no half-written temporary file left behind


class DerivedStatusTests(MilestoneCase):
    def test_progress_follows_the_epics(self):
        m = self.make("Playable table", epics=[self.lobby, self.cards])
        self.assertEqual(self.state(m)["status"], "planned")
        features.set_status(self.rt, self.lobby, "in-progress")
        self.assertEqual(self.state(m)["status"], "in-progress")
        done(self.rt, self.lobby)
        row = self.state(m)
        self.assertEqual((row["status"], row["epics_done"], row["epics_total"]), ("in-progress", 1, 2))

    def test_an_epic_with_a_job_counts_as_under_way(self):
        m = self.make("M", epics=[self.lobby])
        jobs = [{"id": "j1", "feature": self.lobby, "state": {"group": "working"}}]
        self.assertEqual(self.state(m, jobs)["status"], "in-progress")

    def test_every_epic_complete_is_not_complete_without_a_demonstration(self):
        m = self.make("Playable table", epics=[self.lobby, self.cards])
        done(self.rt, self.lobby, self.cards)
        self.assertEqual(self.state(m)["status"], "ready-to-demonstrate")
        milestones.record_demonstration(self.rt, m, "Two people played a hand; recording in the job's run")
        self.assertEqual(self.state(m)["status"], "complete")

    def test_a_demonstration_needs_evidence_and_finished_epics(self):
        m = self.make("M", epics=[self.lobby, self.cards])
        with self.assertRaisesRegex(milestones.MilestoneError, "evidence"):
            milestones.record_demonstration(self.rt, m, "  ")
        with self.assertRaisesRegex(milestones.MilestoneError, "Not every epic"):
            milestones.record_demonstration(self.rt, m, "It looked fine")
        empty = self.make("Empty")
        with self.assertRaisesRegex(milestones.MilestoneError, "no epics"):
            milestones.record_demonstration(self.rt, empty, "It looked fine")
        self.assertIsNone(milestones.get(milestones.load(self.rt), m)["demonstrated"])

    def test_a_milestone_with_no_epics_is_never_ready_or_complete(self):
        self.assertEqual(self.state(self.make("Empty"))["status"], "planned")

    def test_reopening_an_epic_takes_the_outcome_back(self):
        m = self.make("M", epics=[self.lobby])
        done(self.rt, self.lobby)
        milestones.record_demonstration(self.rt, m, "Shown")
        features.note_work_attached(self.rt, self.lobby, "working")     # new work reopens a complete epic
        row = self.state(m)
        self.assertEqual(row["status"], "in-progress")
        self.assertTrue(row["demonstration_stale"])

    def test_changing_what_was_agreed_takes_the_demonstration_back(self):
        m = self.make("M", epics=[self.lobby])
        done(self.rt, self.lobby)
        milestones.record_demonstration(self.rt, m, "Shown")
        milestones.update(self.rt, m, name="Renamed")                     # a name is not the agreement
        self.assertEqual(self.state(m)["status"], "complete")
        milestones.update(self.rt, m, acceptance_criteria=["It also handles a dropped connection"])
        self.assertEqual(self.state(m)["status"], "ready-to-demonstrate")

    def test_a_milestone_waits_until_the_one_it_needs_is_complete(self):
        first = self.make("First playable", epics=[self.lobby])
        second = self.make("Multiplayer", epics=[self.chat], depends_on=[first])
        self.assertEqual(self.state(second)["status"], "waiting")
        done(self.rt, self.lobby)
        self.assertEqual(self.state(second)["status"], "waiting")          # its epics are done, not yet shown
        milestones.record_demonstration(self.rt, first, "Shown")
        self.assertEqual(self.state(second)["status"], "planned")

    def test_a_hand_edited_circle_does_not_hang_and_standalone_work_is_ignored(self):
        a, b = self.make("A", epics=[self.lobby]), self.make("B")
        path = milestones.store_path(self.rt)
        data = json.loads(path.read_text())
        data["milestones"][0]["depends_on"], data["milestones"][1]["depends_on"] = [b], [a]
        path.write_text(json.dumps(data))
        standalone = [{"id": "solo", "feature": None, "state": {"group": "working"}}]
        rows = milestones.rollup(milestones.load(self.rt), features.load(self.rt), standalone)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["epics_total"] for r in rows], [1, 0])


class DependencyEnforcementTests(MilestoneCase):
    """The plan run starts no epic whose milestone waits on an incomplete one, and carries on with everything else."""

    def decide(self, run_features, *, ms=None, jobs=()):
        run = {"id": "r1", "features": list(run_features), "auto_approve": False, "paused": False, "finished": False, "starting": {}}
        return plan_run.decide(run, features.load(self.rt), list(jobs), 5, can_start=True, milestones=ms)

    def test_nothing_in_a_waiting_milestone_starts_while_independent_work_does(self):
        first = self.make("First playable", epics=[self.lobby])
        self.make("Multiplayer", epics=[self.chat], depends_on=[first])
        out = self.decide([self.lobby, self.chat], ms=milestones.load(self.rt))
        self.assertEqual(out["start"], [self.lobby])                         # chat waits for the first milestone; lobby goes on
        chat = next(r for r in out["rows"] if r["feature"] == self.chat)
        self.assertEqual(chat["state"], "waiting")
        self.assertIn("milestone First playable", chat["detail"])

    def test_it_starts_once_the_milestone_before_it_is_demonstrated(self):
        first = self.make("First playable", epics=[self.lobby])
        self.make("Multiplayer", epics=[self.chat], depends_on=[first])
        done(self.rt, self.lobby)
        self.assertEqual(self.decide([self.chat], ms=milestones.load(self.rt))["start"], [])
        milestones.record_demonstration(self.rt, first, "Shown")
        self.assertEqual(self.decide([self.chat], ms=milestones.load(self.rt))["start"], [self.chat])

    def test_products_without_milestones_and_epics_in_none_are_unchanged(self):
        base = self.decide([self.lobby, self.cards, self.chat])
        self.assertEqual(base["start"], [self.lobby, self.chat])             # cards waits on lobby, as before
        self.assertEqual(self.decide([self.lobby, self.cards, self.chat], ms=[])["start"], base["start"])
        self.make("Only lobby", epics=[self.lobby])                          # a milestone elsewhere gates nothing here
        self.assertEqual(self.decide([self.chat], ms=milestones.load(self.rt))["start"], [self.chat])

    def test_gates_name_the_milestone_a_feature_waits_for(self):
        first = self.make("First playable", epics=[self.lobby])
        self.make("Multiplayer", epics=[self.chat, self.cards], depends_on=[first])
        gates = milestones.gates(milestones.load(self.rt), features.load(self.rt))
        self.assertEqual(gates, {self.chat: ["First playable"], self.cards: ["First playable"]})

    def test_the_server_gives_both_plan_views_the_milestones(self):
        src = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "server.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("milestones=milestone_store.load("), 2)


if __name__ == "__main__":
    unittest.main()
