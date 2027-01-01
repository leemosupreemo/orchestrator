"""Stabilization, slices 2 and 3: checkpoint evidence and durable findings. Written before the fixes, against 7fc1c14.

- The job's own Part 1 counts as finished work for a checkpoint, and its code is shown.
- The architect sees what the parts actually changed (their commits' diffs, wherever their branch is), not only summaries.
- A checkpoint goes stale when the code, requirements or decisions it looked at change, not only the set of finished parts.
- A blocker stays open until it is resolved, by the person or by a later checkpoint that checked it: a newer checkpoint
  doesn't silently supersede it. A fix part puts it in "fixing", not "resolved".
- An unavailable checkpoint isn't a pass: it's tried again later (without holding anything meanwhile).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_lineage, job_parts, oversight
from tests.test_parts_integrity import NOW, family

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


def blocker(fid="ARCH-001", parts=("p3",), decision="correct_implementation"):
    return {"decision": decision, "summary": "Duplicated lobby state.",
            "findings": [{"id": fid, "severity": "blocker", "affected_parts": list(parts), "evidence": ["lobby.py:12"],
                          "recommendation": "Reuse LobbyStore.", "requirement_ids": ["R-2"]}]}


def record(jobs, *answers, unavailable=False, at="2026-12-01T10:00:00"):
    ids = job_parts.part_ids(jobs["mp"])
    jobs["mp"]["checkpoints"] = [
        {"completed": ["p2", "p4"], "at": at, **oversight.parse_checkpoint(a, ids), **({"unavailable": True} if unavailable else {})}
        for a in answers]
    return jobs


class Part1Tests(unittest.TestCase):
    def test_the_jobs_own_part_1_counts_as_finished_work(self):
        jobs = family()                                           # mp builds Part 1 itself and is completed
        self.assertIn("mp", oversight._done_parts(jobs["mp"], jobs.get))

    def test_the_evidence_shows_part_1_and_each_parts_diff_from_its_own_commits(self):
        import checkpoint
        jobs = family(mp={"task_commits": {"0": "aaa111"}}, p2={"task_commits": {"0": "bbb222"}})
        seen = []
        text = checkpoint.evidence(jobs["mp"], jobs.get, diff=lambda sha: seen.append(sha) or f"diff --git a/x b/x ({sha})")
        self.assertIn("### Part 1:", text)
        self.assertIn("diff --git a/x b/x (aaa111)", text)
        self.assertIn("diff --git a/x b/x (bbb222)", text)
        self.assertEqual(sorted(seen), ["aaa111", "bbb222"])


class StaleTests(unittest.TestCase):
    def test_a_checkpoint_is_due_again_when_what_it_looked_at_changes(self):
        jobs = family()
        jobs["mp"]["checkpoints"] = [{"completed": oversight._done_parts(jobs["mp"], jobs.get), "decision": "proceed", "findings": [],
                                      "basis": oversight.checkpoint_basis(jobs["mp"], jobs.get)}]
        self.assertFalse(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))
        jobs["p2"]["task_commits"] = {"0": "new-commit"}                       # a finished part's code changed
        self.assertTrue(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))
        jobs = family()
        jobs["mp"]["checkpoints"] = [{"completed": oversight._done_parts(jobs["mp"], jobs.get), "decision": "proceed", "findings": [],
                                      "basis": oversight.checkpoint_basis(jobs["mp"], jobs.get)}]
        jobs["mp"]["spec"] = {"functional_requirements": [{"id": "R-9", "text": "New"}]}   # requirements changed
        self.assertTrue(oversight.checkpoint_due(jobs["mp"], jobs.get, now=NOW))

    def test_an_unavailable_checkpoint_is_tried_again_later_and_holds_nothing(self):
        jobs = record(family(), {"decision": "proceed", "summary": "No model.", "findings": []}, unavailable=True)
        jobs["mp"]["checkpoints"][-1]["basis"] = oversight.checkpoint_basis(jobs["mp"], jobs.get)
        at = oversight._when(jobs["mp"]["checkpoints"][-1]["at"])
        self.assertFalse(oversight.checkpoint_due(jobs["mp"], jobs.get, now=at + 60))
        self.assertTrue(oversight.checkpoint_due(jobs["mp"], jobs.get, now=at + oversight.CHECKPOINT_RETRY + 1))
        self.assertEqual(oversight.held_parts(jobs["mp"]), set())


class DurableFindingTests(unittest.TestCase):
    def test_a_later_checkpoint_doesnt_silently_supersede_an_open_blocker(self):
        jobs = record(family(), blocker(), {"decision": "proceed", "summary": "Fine.", "findings": []})
        self.assertEqual(oversight.held_parts(jobs["mp"]), {"p3"})
        self.assertTrue(oversight.needs_person(jobs["mp"]))
        self.assertEqual([f["id"] for f in oversight.open_findings(jobs["mp"])], ["ARCH-001"])

    def test_a_later_checkpoint_that_checked_it_resolves_it(self):
        resolved = {"decision": "proceed", "summary": "Fixed now.", "findings": [], "resolved": ["ARCH-001"]}
        jobs = record(family(), blocker())
        oversight.add_checkpoint(jobs["mp"], {"completed": ["p2", "p4"], **oversight.parse_checkpoint(resolved, job_parts.part_ids(jobs["mp"]))})
        self.assertEqual(oversight.open_findings(jobs["mp"]), [])
        self.assertEqual(jobs["mp"]["checkpoints"][0]["findings"][0]["state"], "resolved")
        self.assertEqual(oversight.held_parts(jobs["mp"]), set())

    def test_a_fix_part_puts_it_in_fixing_and_only_a_later_check_resolves_it(self):
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            (runtime / "jobs").mkdir()
            jobs = record(family(), blocker())
            for jid, job in jobs.items():
                (runtime / "jobs" / f"{jid}.json").write_text(json.dumps(job))
            path = runtime / "jobs" / "mp.json"
            self.assertEqual(job_actions.fix_part(path), 0)
            parent = json.loads(path.read_text())
        finding = parent["checkpoints"][0]["findings"][0]
        self.assertEqual(finding["state"], "fixing")
        self.assertTrue(finding["fix_part"])
        self.assertFalse(oversight.needs_person(parent))                       # a fix is under way: nothing to decide
        self.assertEqual([f["id"] for f in oversight.open_findings(parent)], ["ARCH-001"])   # not resolved until checked

    def test_the_architect_is_told_the_open_findings_to_check(self):
        import checkpoint
        jobs = record(family(), blocker())
        text = checkpoint.evidence(jobs["mp"], jobs.get, diff=lambda sha: "")
        self.assertIn("## Findings still open", text)
        self.assertIn("ARCH-001", text)
        self.assertIn('"resolved"', (ROOT / "orchestrator" / "prompts" / "checkpoint.md").read_text())


if __name__ == "__main__":
    unittest.main()


class PageTests(unittest.TestCase):
    def test_earlier_open_blockers_are_shown_with_their_state(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node.js required")
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
const ctx = { Html: globalThis.Html, esc: (s) => String(s), act: (a) => `data-action="${a}"` }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('const OUTCOME_REASONS ='), src.indexOf('function unplacedPartsHtml(')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], ctx)));"""
        c = {"decision": "proceed", "summary": "Fine.", "findings": [], "needs_person": True,
             "open_findings": [{"id": "ARCH-001", "severity": "blocker", "state": "fixing", "recommendation": "Reuse LobbyStore.", "evidence": []}]}
        out = subprocess.run(["node", "-e", harness, str(ROOT / "orchestrator" / "web" / "static" / "app.js"), f"checkpointDecisionHtml({json.dumps(c)}, 'mp')"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        html = json.loads(out.stdout)
        self.assertIn("<summary>Why?</summary>", html)
        self.assertIn("Being fixed</span> Reuse LobbyStore.", html)
