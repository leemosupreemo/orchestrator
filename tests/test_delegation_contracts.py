"""Architectural oversight, slice 2: delegation contracts (docs/superpowers/specs/2026-12-01-architectural-oversight-design.md).
A part's builder, reviewer and architect are told what the job above owns, rules out and constrains; open architect concerns
the person approved over reach the builder and reviewer; the verifier checks decomposition, ownership, interfaces and
needless complexity; and a part's missing contract is shown."""
import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import job_lineage, job_parts

ROOT = Path(__file__).resolve().parents[1]


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "jobs").mkdir()
        self.save({"job_id": "mp", "title": "Multiplayer", "story": {"id": "s1"}, "deferred_job_ids": ["p2"],
                   "spec": {"functional_requirements": [{"id": "R-2", "text": "Invite a friend"}], "non_goals": ["No voice chat"],
                            "constraints": ["Free servers only"]}})

    def save(self, job):
        (self.runtime / "jobs" / f"{job['job_id']}.json").write_text(json.dumps(job))


class DelegationBlockTests(Folder):
    PART = {"job_id": "p2", "parent_job_id": "mp", "title": "Invite", "story": {"covers": ["R-2"]}}

    def test_a_parts_builder_and_reviewer_are_told_what_the_job_above_asks(self):
        builder = job_lineage.delegation_block(self.runtime, self.PART, "builder")
        for text in ("FROM THE JOB THIS IS PART OF", "No voice chat", "Free servers only", "R-2: Invite a friend"):
            self.assertIn(text, builder)
        self.assertNotIn("Check the change keeps to this", builder)
        self.assertIn("Check the change keeps to this", job_lineage.delegation_block(self.runtime, self.PART, "reviewer"))

    def test_open_architect_concerns_reach_them_only_when_the_person_approved_over_them(self):
        overruled = {"job_id": "solo", "verification": {"status": "concerns", "comments": "Duplicates the lobby state",
                                                         "suggested_additions": ["Reuse LobbyStore"]}, "plan_approval": {"by": "person"}}
        self.assertEqual(job_lineage.architect_notes(overruled), ["Duplicates the lobby state", "Reuse LobbyStore"])
        block = job_lineage.delegation_block(self.runtime, overruled, "builder")
        self.assertIn("THE SENIOR ARCHITECT'S OPEN CONCERNS", block)
        self.assertIn("Don't make them worse", block)
        self.assertIn("Say whether the change makes any of them worse", job_lineage.delegation_block(self.runtime, overruled, "reviewer"))
        self.assertEqual(job_lineage.architect_notes({**overruled, "verification": {"status": "approved", "comments": "Fine"}}), [])
        self.assertEqual(job_lineage.architect_notes({**overruled, "plan_approval": {"by": "architect"}}), [])
        self.assertEqual(job_lineage.delegation_block(self.runtime, {"job_id": "plain"}), "")

    def test_the_test_details_a_plan_was_approved_with_reach_its_builder_and_its_review(self):
        job = {"job_id": "solo", "verification": {"status": "approved", "builder_notes": ["Define a manual clock."]}, "plan_approval": {"by": "architect"}}
        builder, reviewer = (job_lineage.delegation_block(self.runtime, job, role) for role in ("builder", "reviewer"))
        self.assertIn("- D-1: Define a manual clock.", builder)
        self.assertIn("Don't change what was asked for, or loosen a check", builder)
        self.assertIn("One that is not settled is a blocking issue", reviewer)
        self.assertEqual(job_lineage.delegation_block(self.runtime, {**job, "verification": {"status": "concerns", "builder_notes": ["x"]}}), "")

    def test_the_reviews_answer_to_each_detail_is_kept_and_an_open_one_needs_changes(self):
        import sys
        sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))   # it imports its neighbours by name
        from orchestrator.scripts import review_ready
        def check(said, details=("Manual clock", "Start position")):
            outcome = {"verdict": "approve", "needs_changes": False, "has_blockers": False, "feedback": "", "non_blocking_findings": [], "completion_status": "complete_verified"}
            review_ready.check_delegated_details(outcome, list(details), said)
            return outcome
        done = check("- **D-1**: SETTLED (tests/test_a.py:3)\n- D-2: SETTLED (game.py:9)")
        self.assertEqual([(d["id"], d["status"]) for d in done["delegated_details"]], [("D-1", "settled"), ("D-2", "settled")])
        self.assertEqual((done["needs_changes"], done["non_blocking_findings"]), (False, []))
        still = check("D-1: SETTLED (a.py:3)\nD-2: NOT SETTLED (no test starts there)")
        self.assertEqual((still["needs_changes"], still["blocker_ids"], still["completion_status"]), (True, ["D-2"], "unable_to_complete"))
        self.assertIn("Start position (no test starts there)", still["feedback"])
        sections = check("D-1: CAN'T TELL\nD-2: SETTLED (a.py:1)\nD-1: SETTLED (b.py:2)\nD-2: NOT SETTLED (c.py)")
        self.assertEqual([d["status"] for d in sections["delegated_details"]], ["settled", "open"])
        silent = check("## Verdict\nApprove")
        self.assertFalse(silent["needs_changes"])
        self.assertEqual(len(silent["non_blocking_findings"]), 2, "said, not taken as settled")
        self.assertNotIn("delegated_details", check("Approve", ()))


class ContractTests(Folder):
    def test_a_parts_missing_contract_is_named(self):
        find = job_lineage.finder(self.runtime)
        self.assertEqual(job_parts.contract_gaps({"status": "backlog", "story": {}}, find), ["no done-when yet"])
        self.assertEqual(job_parts.contract_gaps({"status": "backlog", "story": {"acceptance_criteria": ["Sent"]}, "depends_on": ["gone"]}, find),
                         ["waits for a job that can't be found (gone)"])
        self.assertEqual(job_parts.contract_gaps({"status": "completed", "story": {}}, find), [])    # built: its plan has criteria


class WiringTests(unittest.TestCase):
    def test_builder_reviewer_and_verifier_get_it(self):
        self.assertIn('job_lineage.delegation_block(PROJECT_CONFIG.runtime_dir, job, "builder")',
                      (ROOT / "orchestrator" / "scripts" / "run_builder.py").read_text())
        self.assertIn('job_lineage.delegation_block(PROJECT_CONFIG.runtime_dir, job, "reviewer")',
                      (ROOT / "orchestrator" / "scripts" / "review_ready.py").read_text())
        self.assertIn('{intent_block}{lineage_block}', (ROOT / "orchestrator" / "scripts" / "new_job.py").read_text())
        verifier = (ROOT / "orchestrator" / "prompts" / "verifier.md").read_text()
        for text in ("Decomposition and delegation", "owned by exactly one part", "interfaces between parts", "Unnecessary complexity"):
            self.assertIn(text, verifier)
        self.assertIn("- delegation: when a \"FROM THE JOB THIS IS PART OF\" section is given", (ROOT / "orchestrator" / "prompts" / "reviewer.md").read_text())


if __name__ == "__main__":
    unittest.main()
