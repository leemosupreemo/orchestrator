"""Stabilization, slice 5: bounded automatic correction within the approved scope. Written before the fixes.

- A checkpoint that says "fix a finished part first", whose blockers all cite requirements the job already has, makes the fix
  part itself (the same corrective part the person's button makes); the findings are "being fixed", and only a later
  checkpoint can resolve them.
- "Revise the remaining plan" within scope re-plans by itself, once per job.
- Outside the approved scope (no requirement cited, or one the job doesn't have), or a finding already auto-fixed once that
  came back: the person decides.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import job_parts, oversight
from tests.test_parts_integrity import family

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


def answer(decision="correct_implementation", reqs=("R-2",), fid="ARCH-001"):
    return json.dumps({"decision": decision, "summary": "Part 2 duplicates the lobby state.",
                       "findings": [{"id": fid, "severity": "blocker", "affected_parts": ["p3"], "evidence": ["lobby.py:12"],
                                     "recommendation": "Reuse LobbyStore in Part 2.", "requirement_ids": list(reqs)}]})


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "jobs").mkdir()
        jobs = family(mp={"spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}, {"id": "R-2", "text": "Rejoin"}]}})
        for jid, job in jobs.items():
            (self.runtime / "jobs" / f"{jid}.json").write_text(json.dumps(job))
        self.path = self.runtime / "jobs" / "mp.json"
        import checkpoint
        self.cp = checkpoint
        for target, value in ((checkpoint, "PROJECT_CONFIG"),):
            patcher = mock.patch.object(target, value, SimpleNamespace(runtime_dir=self.runtime))
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_with(self, reply):
        with mock.patch("model_router.get_prioritized_models", return_value=["gpt-5.5"]):
            return self.cp.run(self.path, llm=lambda prompt: (reply, "gpt-5.5"))

    def job(self):
        return json.loads(self.path.read_text())


class AutoFixTests(Folder):
    def test_an_in_scope_fix_is_made_by_itself_and_left_for_a_later_check_to_resolve(self):
        self.run_with(answer())
        parent = self.job()
        finding = parent["checkpoints"][-1]["findings"][0]
        self.assertEqual(finding["state"], "fixing")
        self.assertTrue(finding.get("auto_fixed"))
        fix = json.loads((self.runtime / "jobs" / f"{finding['fix_part']}.json").read_text())
        self.assertEqual(fix["story"]["acceptance_criteria"], ["Reuse LobbyStore in Part 2."])
        self.assertIn(finding["fix_part"], json.loads((self.runtime / "jobs" / "p3.json").read_text())["depends_on"])
        self.assertFalse(oversight.needs_person(parent))

    def test_out_of_scope_goes_to_the_person(self):
        for reqs in ((), ("R-9",)):
            self.setUp()
            self.run_with(answer(reqs=reqs))
            parent = self.job()
            self.assertEqual(parent["checkpoints"][-1]["findings"][0]["state"], "open", reqs)
            self.assertTrue(oversight.needs_person(parent))

    def test_a_finding_that_came_back_after_an_automatic_fix_goes_to_the_person(self):
        parent = self.job()
        parent["checkpoints"] = [{"completed": ["p2"], "decision": "correct_implementation", "summary": "x", "resolved": {"by": "fix part"},
                                  "findings": [{"id": "ARCH-001", "severity": "blocker", "state": "open", "auto_fixed": True,
                                                "affected_parts": ["p3"], "recommendation": "Reuse LobbyStore.", "requirement_ids": ["R-2"]}]}]
        self.path.write_text(json.dumps(parent))
        self.run_with(answer())
        self.assertTrue(oversight.needs_person(self.job()))
        self.assertEqual(len(job_parts.part_ids(self.job())), len(job_parts.part_ids(parent)))   # no second fix part


class AutoReviseTests(Folder):
    def test_revising_the_remaining_plan_within_scope_happens_once(self):
        import job_actions
        with mock.patch.object(job_actions, "revise", return_value=0) as revise:
            self.run_with(answer("revise_remaining_plan"))
            self.assertEqual(revise.call_count, 1)
            self.assertIn("Reuse LobbyStore in Part 2.", revise.call_args.args[1])
            self.assertFalse(oversight.needs_person(self.job()))
            parent = self.job()
            parent["checkpoints"][-1]["basis"] = "older"      # a later checkpoint asks again
            self.path.write_text(json.dumps(parent))
            self.run_with(answer("revise_remaining_plan", fid="ARCH-002"))
            self.assertEqual(revise.call_count, 1)                                 # once per job
            self.assertTrue(oversight.needs_person(self.job()))
            reopened = [f for f in oversight.open_findings(self.job()) if f["id"] == "ARCH-001"]
            self.assertEqual(reopened[0]["state"], "open")   # the re-plan wasn't confirmed by the next checkpoint: back to open


if __name__ == "__main__":
    unittest.main()
