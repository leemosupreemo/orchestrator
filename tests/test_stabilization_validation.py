"""Stabilization, slice 7: end-to-end validation across nested parts, branches, replanning,
unavailable/free-only models, repeated findings, premature termination, genuine blockers,
and execution measures (interruptions, verified completion, escaped defects, rework, cost, latency).
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import execution_measures as em
from orchestrator import job_parts, oversight, risk_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import model_router  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("init\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    return repo


def _commit_on_branch(repo: Path, branch: str, filename: str, content: str, msg: str) -> str:
    _git(repo, "checkout", "-B", branch, "main")
    (repo / filename).write_text(content)
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", msg)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    return sha


class NestedPartsAndBranchesTests(unittest.TestCase):
    def test_nested_parts_part1_and_different_branches_in_evidence_and_measures(self):
        import checkpoint

        with tempfile.TemporaryDirectory() as td:
            repo = _init_repo(Path(td))
            sha_p1 = _commit_on_branch(repo, "feat/part-1", "part1.py", "def p1(): return 1\n", "Part 1")
            sha_p2 = _commit_on_branch(repo, "feat/part-2", "part2.py", "def p2(): return 2\n", "Part 2")
            _commit_on_branch(repo, "feat/part-2a", "part2a.py", "def p2a(): return 3\n", "Part 2a")

            jobs = {
                "mp": {
                    "job_id": "mp",
                    "title": "Parent",
                    "status": "completed",
                    "branch": "feat/part-1",
                    "created_at": "2026-12-01T08:00:00",
                    "story": {"title": "Part 1", "acceptance_criteria": ["P1 works"]},
                    "task_commits": {"0": sha_p1},
                    "deferred_job_ids": ["p2"],
                    "plan_approval": {"by": "person"},
                    "outcome_verification": {"result": "passed", "finished_at": "2026-12-01T11:00:00"},
                },
                "p2": {
                    "job_id": "p2",
                    "parent_job_id": "mp",
                    "title": "Part 2",
                    "status": "completed",
                    "branch": "feat/part-2",
                    "story": {"title": "Part 2", "acceptance_criteria": ["P2 works"]},
                    "task_commits": {"0": sha_p2},
                    "subtask_job_ids": ["p2a"],
                    "outcome_verification": {"result": "passed", "finished_at": "2026-12-01T10:30:00"},
                },
                "p2a": {
                    "job_id": "p2a",
                    "parent_job_id": "p2",
                    "title": "Part 2a (nested)",
                    "status": "completed",
                    "branch": "feat/part-2a",
                    "clarification_history": [
                        {"question": "Confirm billing tier?", "answer": "Pro", "asker": "builder"},
                        {"question": "Which helper?", "answer": "Reuse existing", "auto": True, "routed": "repo", "asker": "builder"},
                    ],
                },
            }

            def git_diff(sha: str) -> str:
                return _git(repo, "show", "--stat", "--patch", sha)

            text = checkpoint.evidence(jobs["mp"], jobs.get, diff=git_diff)
            self.assertIn("### Part 1:", text)
            self.assertIn("part1.py", text)
            self.assertIn("part2.py", text)

            out = job_parts.outcome(jobs["mp"], jobs.get)
            self.assertTrue(out["complete"])

            metrics = em.measures(jobs.values())
            self.assertEqual(metrics["outcomes_verified"], 2)
            self.assertEqual(metrics["pauses_avoided"], 1)
            # mp's person approval (1) + nested p2a's person answer (1) = 2 for mp; p2a's person answer (1) = 1 for p2
            self.assertEqual(metrics["median_interventions_per_verified"], 1.5)
            self.assertEqual(metrics["median_hours_to_verified"], 3.0)


class MidRunReplanTests(unittest.TestCase):
    def test_mid_run_replan_invalidates_approval_and_checkpoint_until_reapproved(self):
        job = {
            "job_id": "mp",
            "status": "executing",
            "verification_required": True,
            "story": {"title": "Part 1", "acceptance_criteria": ["A"]},
            "spec": {"functional_requirements": [{"id": "R-1", "text": "Initial"}]},
            "plan": {"tasks": [{"title": "Build A", "description": "do A", "likely_files": ["a.py"], "acceptance_criteria": ["A"]}]},
            "completed_tasks": [0],
            "deferred_job_ids": ["p2", "p3", "p4"],
        }
        oversight.approve(job, "person")
        self.assertEqual(oversight.dispatch_block(job, resuming=True), "")

        p2 = {"job_id": "p2", "parent_job_id": "mp", "status": "completed", "task_commits": {"0": "aaa111"}}
        p3 = {"job_id": "p3", "parent_job_id": "mp", "status": "backlog", "depends_on": ["p2"],
              "story": {"title": "Part 3", "slice": "Next"}}
        p4 = {"job_id": "p4", "parent_job_id": "mp", "status": "backlog", "depends_on": ["p3"],
              "story": {"title": "Part 4", "slice": "Later"}}
        jobs = {"mp": job, "p2": p2, "p3": p3, "p4": p4}
        job["checkpoints"] = [{
            "completed": oversight._done_parts(job, jobs.get),
            "decision": "proceed",
            "findings": [],
            "basis": oversight.checkpoint_basis(job, jobs.get),
        }]
        self.assertFalse(oversight.checkpoint_due(job, jobs.get))

        # Mid-run replan adds a requirement and task -> approval & checkpoint both go stale
        job["spec"]["functional_requirements"].append({"id": "R-2", "text": "Added mid-run"})
        job["plan"]["tasks"].append({"title": "Build B", "description": "do B"})
        self.assertIn("changed after it was approved", oversight.dispatch_block(job, resuming=True))
        self.assertTrue(oversight.checkpoint_due(job, jobs.get))

        # Re-approve mid-run restores approval integrity
        oversight.approve(job, "person")
        self.assertEqual(oversight.dispatch_block(job, resuming=True), "")


class UnavailableModelsAndFreeOnlyTests(unittest.TestCase):
    def test_free_only_excludes_paid_models_and_has_zero_cost_factor(self):
        import llm
        import worker_run

        models = json.loads((ROOT / "orchestrator" / "config" / "models.json").read_text())["models"]
        free_ids = sorted(m["id"] for m in models if float(m.get("cost_factor", 0.0)) == 0.0)
        paid_ids = sorted(m["id"] for m in models if float(m.get("cost_factor", 0.0)) > 0.0)
        self.assertTrue(free_ids)
        self.assertTrue(paid_ids)

        picked = []
        with mock.patch.object(llm, "run_llm", side_effect=lambda m, p, **kw: picked.append(m) or ('{"decide": true, "answer": "ok"}', m, None)):
            ask = worker_run.architect_for({"job_id": "j1", "allowed_models": free_ids})
            res = ask("Should we use JSON?")
        self.assertTrue(res["decide"])
        self.assertTrue(picked)
        for m in picked:
            self.assertIn(m, free_ids)
            self.assertNotIn(m, paid_ids)

    def test_unavailable_checkpoint_holds_nothing_and_retries_later(self):
        job = {"job_id": "mp", "status": "completed", "story": {"title": "P1"}, "deferred_job_ids": ["p2", "p3", "p4"]}
        p2 = {"job_id": "p2", "parent_job_id": "mp", "status": "completed"}
        p3 = {"job_id": "p3", "parent_job_id": "mp", "status": "backlog", "depends_on": ["p2"],
              "story": {"title": "P3", "slice": "Next"}}
        p4 = {"job_id": "p4", "parent_job_id": "mp", "status": "backlog", "depends_on": ["p3"],
              "story": {"title": "P4", "slice": "Later"}}
        jobs = {"mp": job, "p2": p2, "p3": p3, "p4": p4}
        job["checkpoints"] = [{
            "at": "2026-12-01T10:00:00",
            "completed": ["mp", "p2"],
            "decision": "proceed",
            "findings": [],
            "unavailable": True,
            "basis": oversight.checkpoint_basis(job, jobs.get),
        }]
        at = oversight._when("2026-12-01T10:00:00")
        self.assertEqual(oversight.held_parts(job), set())
        self.assertFalse(oversight.checkpoint_due(job, jobs.get, now=at + 60))
        self.assertTrue(oversight.checkpoint_due(job, jobs.get, now=at + oversight.CHECKPOINT_RETRY + 1))


class RepeatedFindingsTests(unittest.TestCase):
    def test_repeated_finding_after_auto_fix_escalates_to_person(self):
        import checkpoint

        with tempfile.TemporaryDirectory() as td:
            runtime = Path(td)
            (runtime / "jobs").mkdir()
            mp = {
                "job_id": "mp",
                "title": "Parent",
                "status": "completed",
                "story": {"title": "P1"},
                "spec": {"functional_requirements": [{"id": "R-2", "text": "Shared state"}]},
                "deferred_job_ids": ["p2", "p3"],
            }
            p2 = {"job_id": "p2", "parent_job_id": "mp", "status": "completed"}
            p3 = {"job_id": "p3", "parent_job_id": "mp", "status": "pending", "depends_on": ["p2"]}
            for jid, data in (("mp", mp), ("p2", p2), ("p3", p3)):
                (runtime / "jobs" / f"{jid}.json").write_text(json.dumps(data))

            reply = json.dumps({
                "decision": "correct_implementation",
                "summary": "Duplicated state.",
                "findings": [{
                    "id": "ARCH-001",
                    "severity": "blocker",
                    "affected_parts": ["p3"],
                    "evidence": ["state.py:10"],
                    "recommendation": "Use shared store.",
                    "requirement_ids": ["R-2"],
                }],
            })
            with mock.patch.object(checkpoint, "PROJECT_CONFIG", SimpleNamespace(runtime_dir=runtime)), \
                 mock.patch("model_router.get_prioritized_models", return_value=["gpt-5.5"]):
                checkpoint.run(runtime / "jobs" / "mp.json", llm=lambda p: (reply, "gpt-5.5"))
                after_first = json.loads((runtime / "jobs" / "mp.json").read_text())
                f1 = after_first["checkpoints"][-1]["findings"][0]
                self.assertEqual(f1["state"], "fixing")
                self.assertTrue(f1.get("auto_fixed"))

                # Mark fix part completed, then run checkpoint again with the same finding -> escalates to person
                fix_path = runtime / "jobs" / f"{f1['fix_part']}.json"
                fix_job = json.loads(fix_path.read_text())
                fix_job["status"] = "completed"
                fix_path.write_text(json.dumps(fix_job))

                checkpoint.run(runtime / "jobs" / "mp.json", llm=lambda p: (reply, "gpt-5.5"))
                after_second = json.loads((runtime / "jobs" / "mp.json").read_text())
                self.assertTrue(oversight.needs_person(after_second))
                self.assertIn("p3", oversight.held_parts(after_second))


class PrematureTerminationTests(unittest.TestCase):
    def test_partial_implementation_detection(self):
        import worker_run

        partial = {
            "files_modified": ["part1.py"],
            "unmet_criteria": ["Persist state to disk", "Add unit tests"],
        }
        reason = worker_run.remaining_work(partial)
        self.assertIn("Persist state to disk", reason)
        self.assertEqual(worker_run.remaining_work({"files_modified": ["part1.py"], "unmet_criteria": []}), "")


class GenuineHumanBlockersTests(unittest.TestCase):
    def test_product_and_authorization_questions_always_go_to_person(self):
        import common

        architect = mock.MagicMock(side_effect=AssertionError("Architect must not be called for product/auth"))
        for q in (
            "Should rematches be part of the paid subscription?",
            "Should guests be allowed to delete other players' saves (permission)?",
        ):
            res = common.answer_without_person(
                {"job_id": "j1", "yolo": True},
                q,
                "builder",
                architect=architect,
            )
            self.assertIsNone(res)


class ValidationMeasuresTests(unittest.TestCase):
    def test_measures_capture_interruptions_completion_escaped_defects_rework_and_latency(self):
        jobs = [
            {
                "job_id": "root",
                "created_at": "2026-12-01T08:00:00",
                "deferred_job_ids": ["child"],
                "plan_approval": {"by": "person"},
                "verification": {"status": "approved", "round": 2},
                "continuations": 2,
                "outcome_verification": {"result": "passed", "finished_at": "2026-12-01T10:00:00"},
                "clarification_history": [
                    {"question": "Which file?", "answer": "app.py", "auto": True, "routed": "repo", "asker": "builder"},
                    {"question": "Store format?", "answer": "JSON", "auto": True, "routed": "architect", "asker": "builder"},
                ],
            },
            {
                "job_id": "child",
                "parent_job_id": "root",
                "subtask_job_ids": ["grandchild"],
            },
            {
                "job_id": "grandchild",
                "parent_job_id": "child",
                "clarification_history": [
                    {"question": "Approve paid tier pricing?", "answer": "$10", "asker": "builder"},
                ],
            },
            {
                "job_id": "escaped",
                "outcome_verification": {"result": "failed"},
            },
        ]
        got = em.measures(jobs)
        self.assertEqual(got["pauses_avoided"], 2)
        self.assertEqual(got["outcomes_verified"], 1)
        self.assertEqual(got["final_checks_failed"], 1)
        self.assertEqual(got["continuations"], 2)
        self.assertEqual(got["architect_second_rounds"], 1)
        self.assertEqual(got["median_hours_to_verified"], 2.0)
        self.assertEqual(got["median_interventions_per_verified"], 2.0)


if __name__ == "__main__":
    unittest.main()
