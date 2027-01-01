"""Work an earlier part already built (built_early.py): credited by criterion at the architect's checkpoint, so a part with
nothing left is complete without a run, and one with some left is planned for the rest."""
import json

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import built_early, job_lineage, job_parts, oversight
from tests.test_checkpoints import ScriptTests as CheckpointScript
from tests.test_new_endpoints_http import UI
from tests import test_new_endpoints_http as http_tests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
HUD, RESTART = "Score and lives are on screen.", "Game over offers a restart."
REVIEWED = {"verdict": "approve", "met_criteria": ["Ship moves"]}


def game(**p3):
    """Part 1 is built and reviewed; Part 3 waits, and Part 4 waits for it."""
    return {
        "mp": {"job_id": "mp", "title": "Arcade", "status": "completed", "review_outcome": REVIEWED, "task_commits": {"0": "abc"},
               "story": {"id": "story-1", "title": "Core", "covers": ["R-1"]}, "deferred_job_ids": ["p2", "p3", "p4"],
               "spec": {"functional_requirements": [{"id": "R-1", "text": "Move"}, {"id": "R-5", "text": "Restart"}]}},
        "p2": {"job_id": "p2", "parent_job_id": "mp", "title": "Dives", "status": "completed", "review_outcome": REVIEWED, "story": {}},
        "p3": {"job_id": "p3", "parent_job_id": "mp", "title": "Screens", "status": "backlog",
               "story": {"covers": ["R-5"], "acceptance_criteria": [HUD, RESTART]}, **p3},
        "p4": {"job_id": "p4", "parent_job_id": "mp", "title": "Sound", "status": "backlog", "depends_on": ["p3"],
               "story": {"acceptance_criteria": ["Shots make a sound."]}},
    }


def claim(n, **over):
    return {"part": "p3", "criterion": n, "built_by": "mp", "evidence": ["src/ui.ts:10"], **over}


def credit(jobs, *claims, gone=()):
    return built_early.apply(jobs["mp"], {"already_built": list(claims), "no_longer_built": list(gone)}, jobs.get, ["mp"],
                             lambda path: path == "src/ui.ts")


def rows(jobs):
    return {r["id"]: r for r in job_parts.outcome(jobs["mp"], jobs.get)["parts"]}


class CreditTests(unittest.TestCase):
    def test_a_part_with_everything_built_is_complete_and_unlocks_what_waits_for_it(self):
        jobs = game()
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get), ["p3"])
        self.assertEqual(credit(jobs, claim(1), claim(2)), ["p3"])
        self.assertEqual((rows(jobs)["p3"]["state"], rows(jobs)["p3"]["label"]), ("complete", "Already built in Part 1"))
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get), ["p4"])
        self.assertTrue(job_parts.outcome_done(jobs["p3"], jobs.get))                # also when the caller has no parent at hand
        owned = {r["id"]: r["state"] for r in job_parts.fulfilment(jobs["mp"], jobs.get)}
        self.assertEqual(owned["R-5"], "fulfilled")

    def test_a_part_partly_built_is_planned_for_what_is_left(self):
        jobs = game()
        credit(jobs, claim(1))
        self.assertEqual((rows(jobs)["p3"]["state"], rows(jobs)["p3"]["already_built"]["label"]), ("ready", "1 of 2 already built in Part 1"))
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get), ["p3"])
        self.assertEqual(built_early.planner_lines(jobs["mp"], jobs["p3"]), [f"{HUD} (src/ui.ts:10)"])
        self.assertEqual(built_early.planner_lines(jobs["mp"], {**jobs["p3"], "job_id": "new", "replaces": "p3"}), [f"{HUD} (src/ui.ts:10)"])

    def test_a_claim_that_cant_be_shown_counts_for_nothing(self):
        for bad in (claim(1, evidence=["made/up.ts"]), claim(1, evidence=[]), claim(1, built_by="p4"), claim(0), claim(9),
                    claim("x"), claim(1, part="other"), claim(1, part="p2"), "junk"):
            with self.subTest(claim=bad):
                jobs = game()
                self.assertEqual(credit(jobs, bad), [])
                self.assertNotIn("already_built", jobs["mp"])
        planned = game(status="planned")
        self.assertEqual(credit(planned, claim(1), claim(2)), [])
        vague = game(story={"covers": ["R-5"]})                                       # no "done when": nothing to check it against
        self.assertEqual(credit(vague, claim(1)), [])

    def test_changed_criteria_and_later_code_reopen_the_part(self):
        jobs = game()
        credit(jobs, claim(1), claim(2))
        credit(jobs, gone=[{"part": "p3", "criterion": 2}])
        self.assertEqual(rows(jobs)["p3"]["state"], "ready")
        credit(jobs, claim(2))
        jobs["p3"]["story"]["acceptance_criteria"].append("Pause works.")
        self.assertEqual(rows(jobs)["p3"]["state"], "ready")

    def test_a_requirement_whose_tasks_are_done_is_built_though_not_verified(self):
        jobs = game()
        jobs["mp"].update(status="human-needed", plan={"tasks": [{"title": "a"}, {"title": "b"}]}, completed_task_indices=[0])
        def built():
            return {r["id"]: (r["state"], r.get("built", False)) for r in job_parts.fulfilment(jobs["mp"], jobs.get)}
        self.assertEqual(built(), {"R-1": ("pending", False), "R-5": ("pending", False)})   # Part 3 has no tasks at all yet
        jobs["mp"]["completed_task_indices"] = [0, 1]
        self.assertEqual(built(), {"R-1": ("pending", True), "R-5": ("pending", False)})

    def test_build_it_anyway_sticks(self):
        jobs = game()
        credit(jobs, claim(1), claim(2))
        job_parts.set_aside(jobs["mp"], "p3", "", undo=True)
        self.assertEqual(rows(jobs)["p3"]["state"], "ready")
        self.assertEqual(built_early.planner_lines(jobs["mp"], jobs["p3"]), [])
        self.assertEqual(credit(jobs, claim(1), claim(2)), [])

    def test_it_costs_no_second_checkpoint_and_final_verification_judges_it(self):
        import final_check
        jobs = game()
        before = oversight.checkpoint_basis(jobs["mp"], jobs.get)
        credit(jobs, claim(1), claim(2))
        self.assertEqual(oversight.checkpoint_basis(jobs["mp"], jobs.get), before)
        self.assertTrue({f"EARLY-1: {HUD}", f"EARLY-2: {RESTART}"} <= set(final_check.criteria(jobs["mp"])))

    def test_the_final_review_can_pass_and_fail_a_credited_criterion(self):
        import final_check
        import review_ready
        jobs = game()
        credit(jobs, claim(1), claim(2))
        found = final_check._structured_criteria(jobs["mp"])

        def failures(early_2):
            lines = "".join(f"- [{c['id']}] {c['text']} — {early_2 if c['id'] == 'EARLY-2' else 'Met (src/ui.ts:10)'}\n" for c in found)
            verdict = review_ready.parse_review_outcome(f"## Blockers\nNone\n## Acceptance criteria\n{lines}## Verdict\nApprove.",
                                                        [{"id": c["id"], "text": c["text"]} for c in found])
            return final_check.review_failures(verdict, [], [c["id"] for c in found])
        self.assertEqual(failures("Met (src/ui.ts:12)"), [])
        self.assertTrue(failures("Not met: nothing restarts the game (src/game.ts:31)"))


class CheckpointTests(CheckpointScript):
    """One checkpoint call, in a folder of jobs."""
    def setUp(self):
        super().setUp()
        for jid, job in game().items():
            (self.runtime / "jobs" / f"{jid}.json").write_text(json.dumps(job))
        patcher = mock.patch.object(self.cp, "in_finished_work", return_value=lambda path: path == "src/ui.ts")
        patcher.start()
        self.addCleanup(patcher.stop)

    def reply(self, severity="major", **more):
        return json.dumps({"decision": "revise_remaining_plan", "summary": "Part 1 already has the screens.", "findings": [
            {"id": "ARCH-1", "severity": severity, "affected_parts": ["p3"], "recommendation": "Don't rebuild it."}], **more})

    def test_overlap_alone_needs_nobody(self):
        for severity in ("major", "blocker"):
            with self.subTest(severity=severity):
                self.path.write_text(json.dumps(game()["mp"]))
                self.run_with([self.reply(severity, already_built=[claim(1), claim(2)])])
                saved = json.loads(self.path.read_text())
                self.assertFalse(oversight.needs_person(saved))
                self.assertEqual(oversight.held_parts(saved), set())
                self.assertNotIn("auto_replans", saved)

    def test_an_unproven_overlap_still_asks(self):
        self.run_with([self.reply(already_built=[claim(1, evidence=["nope.ts"])])])
        self.assertTrue(oversight.needs_person(json.loads(self.path.read_text())))

    def test_a_finding_about_a_partly_built_part_still_asks(self):
        self.run_with([self.reply(already_built=[claim(1)])])
        saved = json.loads(self.path.read_text())
        self.assertIn(HUD, built_early.credits(saved, "p3"))
        self.assertTrue(oversight.needs_person(saved))

    def test_the_criteria_are_numbered_and_the_planner_is_told(self):
        find = job_lineage.finder(self.runtime)
        self.assertIn(f"  2. {RESTART}\n", self.cp.evidence(find("mp"), find))
        self.run_with([self.reply(already_built=[claim(1)])])
        block, _ = job_lineage.context(self.runtime, job_lineage.find(self.runtime, "p3"))
        self.assertIn(f"- {HUD} (src/ui.ts:10)", block)
        self.assertNotIn(RESTART, block)

    # the inherited checks are for the other fixture, and run in test_checkpoints
    test_it_records_the_architects_answer_and_what_it_looked_at = None
    test_no_architect_or_an_unreadable_answer_never_holds_the_job = None
    test_the_evidence_names_finished_and_remaining_parts = None


class EvidenceTests(unittest.TestCase):
    def test_files_are_looked_up_in_the_finished_commits(self):
        import checkpoint
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        exists = checkpoint.in_finished_work({"job_id": "mp", "task_commits": {"0": head}}, {}.get, ["mp"])
        with mock.patch.object(checkpoint, "ROOT", ROOT):
            self.assertTrue(exists("orchestrator/job_parts.py"))
            self.assertFalse(exists("orchestrator/nope.py"))
            self.assertFalse(exists(""))


_HttpBase = next(c for c in vars(http_tests).values() if isinstance(c, type) and hasattr(c, "test_a_required_part_is_added_over_http_and_a_finished_job_refuses_one"))


class BuildAnywayHttpTests(unittest.TestCase):
    def test_the_button_has_the_part_built(self):
        case = _HttpBase("test_a_required_part_is_added_over_http_and_a_finished_job_refuses_one")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        jobs = game()
        credit(jobs, claim(1), claim(2))
        for job in jobs.values():
            case.save(job)
        res, data = case.request("POST", "/api/jobs/mp/outcome", body={"op": "set_aside", "target": "p3", "undo": True}, headers=UI)
        self.assertEqual(res.status, 200, data)
        self.assertEqual(case.job("mp")["already_built"]["p3"], {"declined": True})


del CheckpointScript  # imported to extend, not to run again here


if __name__ == "__main__":
    unittest.main()
