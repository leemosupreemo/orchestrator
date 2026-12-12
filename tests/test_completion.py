"""Adaptive product planning, slice 5: completion on evidence, up the hierarchy
(docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

Jobs passing alone never make an epic complete if their combination fails; an epic whose combination breaks later is open again,
and so is the milestone that needed it; a failure the person judges unrelated is recorded with why, for that check only; and once
a milestone's criteria are met, what could still be better is kept apart and never holds it open.
"""
import tempfile
import unittest
from pathlib import Path

from orchestrator import features, integration_check, milestones
from tests.test_web_ui import UI_HEADERS, ServerTestCase


def check(runtime, feature_id, status="pass", at=1000.0, **extra):
    integration_check.save_result(runtime, feature_id, {"at": at, "status": status, "conflicts": [], **extra})


class CompletionCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.lobby = features.create(self.rt, "Lobby")["id"]
        self.cards = features.create(self.rt, "Card play")["id"]

    def status(self, fid):
        return features.get(features.load(self.rt), fid)["status"]


class AnEpicNeedsItsJobsToWorkTogetherTests(CompletionCase):
    def test_a_failing_combined_check_keeps_the_epic_open(self):
        for failing in ("conflict", "build-failed", "test-failed"):
            check(self.rt, self.lobby, failing, conflicts=[{"branch": "job/a", "files": ["x"]}])
            with self.assertRaisesRegex(features.FeatureError, "combined check .* failed"):
                features.set_status(self.rt, self.lobby, "complete")
            self.assertEqual(self.status(self.lobby), "planned", failing)

    def test_the_message_says_what_failed(self):
        check(self.rt, self.lobby, "test-failed")
        with self.assertRaisesRegex(features.FeatureError, "fails its tests"):
            features.set_status(self.rt, self.lobby, "complete")
        check(self.rt, self.lobby, "conflict", conflicts=[{"branch": "job/a", "files": []}])
        with self.assertRaisesRegex(features.FeatureError, "job/a"):
            features.set_status(self.rt, self.lobby, "complete")

    def test_a_passing_missing_or_inconclusive_check_does_not_block(self):
        features.set_status(self.rt, self.lobby, "complete")                              # never run: nothing contradicts the jobs
        for ok in ("pass", "nothing", "error"):
            check(self.rt, self.cards, ok)
            features.set_status(self.rt, self.cards, "planned")
            features.set_status(self.rt, self.cards, "complete")
            self.assertEqual(self.status(self.cards), "complete", ok)

    def test_the_gate_guards_completing_not_reopening(self):
        features.set_status(self.rt, self.lobby, "complete")
        check(self.rt, self.lobby, "test-failed")
        self.assertEqual(features.set_status(self.rt, self.lobby, "in-progress")["status"], "in-progress")

    def test_the_epic_is_complete_again_once_a_later_check_passes(self):
        check(self.rt, self.lobby, "test-failed", at=1.0)
        check(self.rt, self.lobby, "pass", at=2.0)
        features.set_status(self.rt, self.lobby, "complete")
        self.assertEqual(self.status(self.lobby), "complete")


class ABrokenCombinationReopensTests(CompletionCase):
    def test_a_complete_epic_is_open_again_when_its_jobs_stop_working_together(self):
        features.set_status(self.rt, self.lobby, "complete")
        result = {"at": 5.0, "status": "test-failed"}
        self.assertTrue(features.reopen_if_broken(self.rt, self.lobby, result))
        feature = features.get(features.load(self.rt), self.lobby)
        self.assertEqual((feature["status"], feature["reopened"]), ("in-progress", True))

    def test_nothing_else_reopens_it(self):
        features.set_status(self.rt, self.lobby, "complete")
        for result in ({"at": 5.0, "status": "pass"}, {"at": 5.0, "status": "error"}, {"at": 5.0, "status": "nothing"}):
            self.assertFalse(features.reopen_if_broken(self.rt, self.lobby, result), result)
        self.assertEqual(self.status(self.lobby), "complete")
        self.assertFalse(features.reopen_if_broken(self.rt, self.cards, {"at": 5.0, "status": "test-failed"}))   # not complete: nothing to reopen
        self.assertEqual(self.status(self.cards), "planned")

    def test_a_milestone_that_needed_the_epic_is_no_longer_ready_or_complete(self):
        mid = milestones.create(self.rt, "Playable", "Two people play", ["A hand is played"], epics=[self.lobby])["id"]
        features.set_status(self.rt, self.lobby, "complete")
        milestones.record_demonstration(self.rt, mid, "Played a hand on the build")
        row = lambda: milestones.rollup(milestones.load(self.rt), features.load(self.rt))[0]
        self.assertEqual(row()["status"], "complete")
        features.reopen_if_broken(self.rt, self.lobby, {"at": 5.0, "status": "build-failed"})
        self.assertEqual((row()["status"], row()["demonstration_stale"], row()["stop"]), ("in-progress", True, False))


class AnUnrelatedFailureIsRecordedNotIgnoredTests(CompletionCase):
    def test_setting_a_failure_aside_needs_a_reason_and_a_failed_check(self):
        with self.assertRaisesRegex(features.FeatureError, "no failed combined check"):
            features.waive_integration(self.rt, self.lobby, "Unrelated")
        check(self.rt, self.lobby, "test-failed")
        with self.assertRaisesRegex(features.FeatureError, "Say why"):
            features.waive_integration(self.rt, self.lobby, "  ")
        check(self.rt, self.lobby, "pass", at=2.0)
        with self.assertRaisesRegex(features.FeatureError, "no failed combined check"):
            features.waive_integration(self.rt, self.lobby, "Unrelated")

    def test_it_lets_the_epic_complete_and_keeps_who_said_why(self):
        check(self.rt, self.lobby, "test-failed", at=7.0)
        features.waive_integration(self.rt, self.lobby, "The audio test was already failing before this epic", by="you")
        features.set_status(self.rt, self.lobby, "complete")
        waiver = features.get(features.load(self.rt), self.lobby)["integration_waiver"]
        self.assertEqual((waiver["result_at"], waiver["by"], waiver["reason"]), (7.0, "you", "The audio test was already failing before this epic"))

    def test_it_covers_that_check_only(self):
        check(self.rt, self.lobby, "test-failed", at=7.0)
        features.waive_integration(self.rt, self.lobby, "Unrelated")
        features.set_status(self.rt, self.lobby, "complete")
        self.assertFalse(features.reopen_if_broken(self.rt, self.lobby, {"at": 7.0, "status": "test-failed"}))    # the same failure again
        check(self.rt, self.lobby, "test-failed", at=8.0)                                                            # a new check, failing
        self.assertTrue(features.reopen_if_broken(self.rt, self.lobby, {"at": 8.0, "status": "test-failed"}))
        with self.assertRaises(features.FeatureError):
            features.set_status(self.rt, self.lobby, "complete")


class OptionalImprovementsNeverHoldBackTests(CompletionCase):
    def setUp(self):
        super().setUp()
        self.mid = milestones.create(self.rt, "Playable", "Two people play", ["A hand is played"], epics=[self.lobby])["id"]
        features.set_status(self.rt, self.lobby, "complete")

    def row(self):
        return milestones.rollup(milestones.load(self.rt), features.load(self.rt))[0]

    def test_a_demonstrated_milestone_says_stop_and_keeps_the_improvements_apart(self):
        milestones.record_demonstration(self.rt, self.mid, "Played a hand", improvements=["Animate the dealing", "Animate the dealing", " "])
        self.assertEqual((self.row()["status"], self.row()["stop"], self.row()["improvements"]), ("complete", True, ["Animate the dealing"]))

    def test_improvements_noted_later_change_nothing_about_its_state(self):
        milestones.record_demonstration(self.rt, self.mid, "Played a hand")
        milestones.add_improvements(self.rt, self.mid, "Show scores larger")
        milestones.add_improvements(self.rt, self.mid, ["Sound effects", "Show scores larger"])
        self.assertEqual((self.row()["status"], self.row()["improvements"]), ("complete", ["Show scores larger", "Sound effects"]))
        self.assertEqual(self.row()["acceptance_criteria"], ["A hand is played"])      # the criteria are not touched

    def test_improvements_on_an_unfinished_milestone_do_not_make_it_ready(self):
        other = features.create(self.rt, "Chat")["id"]
        milestones.update(self.rt, self.mid, epics=[self.lobby, other])
        milestones.add_improvements(self.rt, self.mid, "Nicer lobby art")
        self.assertEqual((self.row()["status"], self.row()["stop"]), ("in-progress", False))

    def test_an_improvement_has_to_say_something_and_the_list_is_bounded(self):
        with self.assertRaises(milestones.MilestoneError):
            milestones.add_improvements(self.rt, self.mid, [" ", ""])
        for i in range(30):
            milestones.add_improvements(self.rt, self.mid, f"Idea {i}")
        self.assertEqual(len(self.row()["improvements"]), milestones.MAX_IMPROVEMENTS)
        self.assertEqual(self.row()["improvements"][-1], "Idea 29")

    def test_editing_the_definition_does_not_lose_them(self):
        milestones.add_improvements(self.rt, self.mid, "Idea")
        milestones.update(self.rt, self.mid, name="Playable table")
        self.assertEqual(self.row()["improvements"], ["Idea"])


class TheAppCanShowAndCheckTests(ServerTestCase):
    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def setUp(self):
        super().setUp()
        self.rt = self.root / ".orchestrator"
        self.lobby = features.create(self.rt, "Lobby")["id"]
        self.mid = milestones.create(self.rt, "Playable", "Two people play", ["A hand is played"], epics=[self.lobby])["id"]

    def test_the_milestones_are_listed_with_their_state(self):
        res, data = self.request("GET", "/api/milestones")
        self.assertEqual(res.status, 200)
        self.assertEqual([(m["name"], m["status"], m["epics_total"]) for m in data["milestones"]], [("Playable", "planned", 1)])

    def test_a_milestone_can_be_demonstrated_from_the_app_only_with_evidence_and_complete_epics(self):
        res, data = self.post(f"/api/milestones/{self.mid}/demonstrate", {"evidence": "Played a hand"})
        self.assertEqual(res.status, 400)
        self.assertIn("Not every epic is complete", data["error"])
        features.set_status(self.rt, self.lobby, "complete")
        res, _ = self.post(f"/api/milestones/{self.mid}/demonstrate", {"evidence": ""})
        self.assertEqual(res.status, 400)
        res, data = self.post(f"/api/milestones/{self.mid}/demonstrate", {"evidence": "Played a hand", "improvements": ["Sound"]})
        self.assertEqual(res.status, 200)
        self.assertEqual([(m["status"], m["stop"], m["improvements"]) for m in data["milestones"]], [("complete", True, ["Sound"])])

    def test_improvements_can_be_added_and_unknown_milestones_are_not_found(self):
        res, data = self.post(f"/api/milestones/{self.mid}/improvements", {"text": "Nicer art"})
        self.assertEqual((res.status, data["milestones"][0]["improvements"]), (200, ["Nicer art"]))
        self.assertEqual(self.post("/api/milestones/nope/improvements", {"text": "x"})[0].status, 404)
        self.assertEqual(self.post("/api/milestones/nope/demonstrate", {"evidence": "x"})[0].status, 404)

    def test_a_failed_check_blocks_completing_through_the_app_until_set_aside_with_a_reason(self):
        check(self.rt, self.lobby, "test-failed", at=3.0)
        res, data = self.post(f"/api/features/{self.lobby}", {"status": "complete"})
        self.assertEqual(res.status, 400)
        self.assertIn("combined check", data["error"])
        self.assertEqual(self.post(f"/api/features/{self.lobby}/integration-waiver", {"reason": ""})[0].status, 400)
        res, _ = self.post(f"/api/features/{self.lobby}/integration-waiver", {"reason": "An older test of audio"})
        self.assertEqual(res.status, 200)
        self.assertEqual(self.post(f"/api/features/{self.lobby}", {"status": "complete"})[0].status, 200)
        self.assertEqual(self.post("/api/features/nope/integration-waiver", {"reason": "x"})[0].status, 404)


if __name__ == "__main__":
    unittest.main()
