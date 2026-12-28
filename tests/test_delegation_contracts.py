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
        self.assertIn("- Define a manual clock.", builder)
        self.assertIn("Don't change what the app does, or loosen a check", builder)
        self.assertIn("one that is not settled is a blocking issue", reviewer)
        self.assertEqual(job_lineage.delegation_block(self.runtime, {**job, "verification": {"status": "concerns", "builder_notes": ["x"]}}), "")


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
