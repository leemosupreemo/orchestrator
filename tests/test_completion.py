"""Adaptive product planning, slice 5: completion on evidence, up the hierarchy
(docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

Jobs passing alone never make an epic complete if their combination fails; an epic whose combination breaks later is open again,
and so is the milestone that needed it; a failure the person judges unrelated is recorded with why, for that check only; and once
a milestone's criteria are met, what could still be better is kept apart and never holds it open.
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import features, integration_check, milestones
from tests.milestone_helpers import show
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


PROOF = {"test": {"ran": True, "ok": True}, "build": {"ran": False}}


class AnEpicOfSeveralJobsNeedsPositiveEvidenceTests(CompletionCase):
    """Not failing is not enough: with two or more jobs, completing needs a check that passed, really ran, and is still current."""

    def complete(self, jobs=3, stale=False):
        return features.set_status(self.rt, self.lobby, "complete", evidence={"jobs": jobs, "stale": stale})

    def test_no_check_at_all_keeps_an_epic_of_several_jobs_open(self):
        with self.assertRaisesRegex(features.FeatureError, "Nothing shows that this epic's 3 jobs work together.*Check together"):
            self.complete()
        self.assertEqual(self.status(self.lobby), "planned")

    def test_a_check_that_could_not_run_or_ran_nothing_proves_nothing(self):
        for result, reason in (({"status": "error", "error": "The base branch main wasn't found."}, "base branch main"),
                               ({"status": "nothing", "error": "Fewer than two of this feature's jobs have a branch"}, "Fewer than two"),
                               ({"status": "pass", "build": {"ran": False}, "test": {"ran": False}}, "neither a build nor tests")):
            check(self.rt, self.lobby, **result)
            with self.assertRaisesRegex(features.FeatureError, f"proved nothing.*{reason}"):
                self.complete()

    def test_a_current_check_that_passed_and_ran_tests_is_the_proof(self):
        check(self.rt, self.lobby, "pass", **PROOF)
        self.complete()
        self.assertEqual(self.status(self.lobby), "complete")

    def test_a_build_alone_counts_as_running_something(self):
        check(self.rt, self.lobby, "pass", build={"ran": True, "ok": True}, test={"ran": False})
        self.assertEqual(self.complete()["status"], "complete")

    def test_an_out_of_date_check_is_not_evidence_about_the_code_as_it_is(self):
        check(self.rt, self.lobby, "pass", **PROOF)
        with self.assertRaisesRegex(features.FeatureError, "out of date"):
            self.complete(stale=True)

    def test_one_job_has_nothing_to_combine_and_callers_that_cannot_say_get_only_the_failure_rule(self):
        self.assertEqual(self.complete(jobs=1)["status"], "complete")
        features.set_status(self.rt, self.lobby, "planned")
        self.assertEqual(features.set_status(self.rt, self.lobby, "complete")["status"], "complete")      # no evidence given: failure rule only

    def test_a_failure_still_blocks_whatever_else_is_known(self):
        check(self.rt, self.lobby, "test-failed")
        with self.assertRaisesRegex(features.FeatureError, "failed"):
            self.complete(jobs=1)

    def test_an_inconclusive_check_can_be_set_aside_with_a_reason_for_that_check_only(self):
        check(self.rt, self.lobby, "pass", at=5.0, build={"ran": False}, test={"ran": False})           # a project with no test command
        with self.assertRaises(features.FeatureError):
            self.complete()
        features.waive_integration(self.rt, self.lobby, "This project has no build or test command yet")
        self.complete()
        features.set_status(self.rt, self.lobby, "planned")
        check(self.rt, self.lobby, "pass", at=6.0, build={"ran": False}, test={"ran": False})           # the next check, same again
        with self.assertRaises(features.FeatureError):
            self.complete()

    def test_having_no_check_cannot_be_waived(self):
        with self.assertRaisesRegex(features.FeatureError, "no failed or inconclusive"):
            features.waive_integration(self.rt, self.lobby, "Trust me")


class TheCombinationOfMergedJobsIsCheckedOnTheBaseTests(unittest.TestCase):
    """Two jobs already merged leave no branches to combine; the check then builds and tests the base as it stands."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "app.txt").write_text("ok")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "start"], cwd=self.repo, check=True, capture_output=True)

    def verify(self, jobs, test="test -f app.txt", branches=()):
        return integration_check.verify(self.repo, "main", list(branches), None, test, jobs=jobs)

    def test_with_merged_jobs_the_base_is_built_and_tested_and_that_is_evidence(self):
        result = self.verify(jobs=2)
        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["test"]["ran"])
        self.assertTrue(integration_check.proves(result))

    def test_a_base_that_fails_its_tests_is_a_failure_not_a_pass(self):
        result = self.verify(jobs=2, test="test -f missing.txt")
        self.assertEqual(result["status"], "test-failed")
        self.assertTrue(integration_check.blocking(result))

    def test_one_job_still_has_nothing_to_combine(self):
        result = self.verify(jobs=1)
        self.assertEqual(result["status"], "nothing")
        self.assertFalse(integration_check.proves(result))

    def test_a_project_with_no_commands_passes_but_proves_nothing(self):
        result = integration_check.verify(self.repo, "main", [], None, None, jobs=2)
        self.assertEqual(result["status"], "pass")
        self.assertFalse(integration_check.proves(result))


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
        show(self.rt, mid, "Played a hand on the build")
        row = lambda: milestones.rollup(milestones.load(self.rt), features.load(self.rt))[0]
        self.assertEqual(row()["status"], "complete")
        features.reopen_if_broken(self.rt, self.lobby, {"at": 5.0, "status": "build-failed"})
        self.assertEqual((row()["status"], row()["demonstration_stale"], row()["stop"]), ("in-progress", True, False))


class AnUnrelatedFailureIsRecordedNotIgnoredTests(CompletionCase):
    def test_setting_a_failure_aside_needs_a_reason_and_a_failed_check(self):
        with self.assertRaisesRegex(features.FeatureError, "no failed or inconclusive combined check"):
            features.waive_integration(self.rt, self.lobby, "Unrelated")
        check(self.rt, self.lobby, "test-failed")
        with self.assertRaisesRegex(features.FeatureError, "Say why"):
            features.waive_integration(self.rt, self.lobby, "  ")
        check(self.rt, self.lobby, "pass", at=2.0, test={"ran": True, "ok": True}, build={"ran": False})
        with self.assertRaisesRegex(features.FeatureError, "no failed or inconclusive combined check"):   # a check that proved it needs no excuse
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
        show(self.rt, self.mid, "Played a hand", improvements=["Animate the dealing", "Animate the dealing", " "])
        self.assertEqual((self.row()["status"], self.row()["stop"], self.row()["improvements"]), ("complete", True, ["Animate the dealing"]))

    def test_improvements_noted_later_change_nothing_about_its_state(self):
        show(self.rt, self.mid, "Played a hand")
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
        res, data = self.post(f"/api/milestones/{self.mid}/demonstrate", {"criteria": ["Played a hand"]})
        self.assertEqual(res.status, 400)
        self.assertIn("Not every epic is complete", data["error"])
        features.set_status(self.rt, self.lobby, "complete")
        for body in ({"criteria": [""]}, {"criteria": []}, {"evidence": "Played a hand"}, {}):          # a general remark covers no criterion
            res, data = self.post(f"/api/milestones/{self.mid}/demonstrate", body)
            self.assertEqual(res.status, 400, body)
            self.assertIn("Say how this was met: A hand is played", data["error"])
        res, data = self.post(f"/api/milestones/{self.mid}/demonstrate", {"criteria": ["Played a hand on the test build"], "improvements": ["Sound"]})
        self.assertEqual(res.status, 200)
        self.assertEqual([(m["status"], m["stop"], m["improvements"]) for m in data["milestones"]], [("complete", True, ["Sound"])])
        self.assertEqual(data["milestones"][0]["demonstrated"]["criteria"], [{"criterion": "A hand is played", "evidence": "Played a hand on the test build"}])

    def test_improvements_can_be_added_and_unknown_milestones_are_not_found(self):
        res, data = self.post(f"/api/milestones/{self.mid}/improvements", {"text": "Nicer art"})
        self.assertEqual((res.status, data["milestones"][0]["improvements"]), (200, ["Nicer art"]))
        self.assertEqual(self.post("/api/milestones/nope/improvements", {"text": "x"})[0].status, 404)
        self.assertEqual(self.post("/api/milestones/nope/demonstrate", {"criteria": ["x"]})[0].status, 404)

    def test_completing_an_epic_of_several_jobs_through_the_app_needs_a_current_passing_check(self):
        from orchestrator.web import server as ui
        jobs = ui.jobs_dir(self.root)
        seeded = next(p for p in jobs.glob("*.json") if "_task_" not in p.stem)
        for n in (1, 2):                                       # two jobs on the epic, one of them a copy of the seeded job
            (jobs / f"copy-{n}.json").write_text(json.dumps({**json.loads(seeded.read_text()), "job_id": f"copy-{n}", "feature": self.lobby, "status": "completed"}))
        evidence = ui.completion_evidence(self.root, self.lobby)
        self.assertEqual((evidence["jobs"], evidence["stale"]), (2, False))
        res, data = self.post(f"/api/features/{self.lobby}", {"status": "complete"})
        self.assertEqual(res.status, 400)
        self.assertIn("Nothing shows that this epic's 2 jobs work together", data["error"])
        head = ui.git(self.root, "rev-parse", "refs/heads/main")
        integration_check.save_result(self.rt, self.lobby, {"at": 1.0, "status": "pass", "base_head": head, "heads": {}, "conflicts": [],
                                                            "build": {"ran": False}, "test": {"ran": True, "ok": True}})
        self.assertEqual(self.post(f"/api/features/{self.lobby}", {"status": "complete"})[0].status, 200)
        self.post(f"/api/features/{self.lobby}", {"status": "planned"})
        integration_check.save_result(self.rt, self.lobby, {"at": 2.0, "status": "pass", "base_head": "an-older-commit", "heads": {}, "conflicts": [],
                                                            "build": {"ran": False}, "test": {"ran": True, "ok": True}})      # the base moved since
        res, data = self.post(f"/api/features/{self.lobby}", {"status": "complete"})
        self.assertEqual(res.status, 400)
        self.assertIn("out of date", data["error"])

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
