"""Verification through the real pipeline: a throwaway project, real test execution, scripted models.

A job that passed is judged again when the project's required checks change or cannot run, and verification-only recovery
reruns the checks without building, planning or fixing anything. Verification rules themselves are tested in
tests/test_verification_setup.py, tests/test_optional_skips.py and tests/test_requirement_mapping.py; these scenarios show
that the workflow applies them."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator import acceptance, test_commands, verification_status  # noqa: E402
from orchestrator.project_config import load_project_config  # noqa: E402
from tests.e2e.harness import DummyProject  # noqa: E402
from tests.e2e.test_pipeline_offline import FREE, action, plan_job  # noqa: E402

BUILDING_ROLES = ("planner", "verifier", "builder")


class VerificationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.project = DummyProject([FREE]).create().fake_models("concerns_once")
        self.addCleanup(self.project.cleanup)
        plan = plan_job(self.project)
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        for _ in range(2):  # the architect raises concerns once; the second approval builds, tests and reviews
            action(self.project, "approve")
        self.assertEqual(self.project.job()["status"], "review-needed", self.project.job())

    # ---- helpers
    def set_checks(self, entries):
        path = self.project.root / ".orchestrator" / "project.json"
        config = json.loads(path.read_text())
        config["test_commands"] = entries
        path.write_text(json.dumps(config, indent=2))

    def gaps(self):
        job = self.project.job()
        return acceptance.missing_completion_evidence(job, head=self.project.git("rev-parse", job["branch"]),
                                                      config=load_project_config(self.project.root))

    def verify_only(self):
        run = self.project.orchestrator("script", "worker_run.py", str(self.project.jobs()[-1]), "--resume", "--verify-only")
        return run.stdout + run.stderr

    def building_calls(self):
        return sum(1 for call in self.project.llm_calls() if call["role"] in BUILDING_ROLES)

    # ---- scenarios
    def test_the_job_that_passed_completes_under_the_setup_it_was_checked_with(self):
        job = self.project.job()
        self.assertEqual(job["test_status"], "passed")
        self.assertEqual(job["verification_setup"], test_commands.setup_fingerprint(load_project_config(self.project.root)))
        self.assertEqual(self.gaps(), [])

    def test_changed_verification_requirements_invalidate_old_evidence_until_the_checks_run_again(self):
        self.set_checks([{"name": "lint", "command": "true", "required": True}])
        self.assertIn("setup changed since this job was verified", " ".join(self.gaps()))
        found = verification_status.for_job(self.project.root, self.project.root / ".orchestrator", self.project.job())
        self.assertEqual((found["state"], found["action"]["action"]), ("outdated", "retry_verification"))
        before = self.building_calls()
        output = self.verify_only()
        job = self.project.job()
        self.assertEqual(self.building_calls(), before, "Retry verification must not plan, build or fix anything:\n" + output)
        results = json.loads((self.project.root / ".orchestrator" / "output" / job["job_id"] / "test_commands.json").read_text())
        self.assertEqual([(r["name"], r["status"], r["required"]) for r in results], [("lint", "passed", True)], "the new check ran")
        # Changing the project's checks mid-job is also held by the quality gate for a person to accept; once they do, the job
        # carries on from the gate and its evidence is recorded under the new setup, still without building anything.
        self.assertEqual((job["status"], job.get("clarification_asker")), ("human-needed", "quality_gate"), output)
        self.assertNotEqual(self.gaps(), [], "old evidence must not authorize completion while the hold stands")
        answer = action(self.project, "answer", "--answer", "The new required check is intended")
        job = self.project.job()
        self.assertEqual(job["status"], "review-needed", answer.stdout + answer.stderr)
        self.assertEqual(job["verification_setup"], test_commands.setup_fingerprint(load_project_config(self.project.root)))
        self.assertEqual(self.gaps(), [], answer.stdout + answer.stderr)
        self.assertEqual(self.building_calls(), before)

    def test_an_unavailable_required_environment_leaves_the_job_unverified_and_retry_completes_it_without_rebuilding(self):
        self.set_checks([{"name": "multiplayer_recovery", "command": "true", "required": True, "requires": ["command:orchestrator-e2e-no-such-tool"]}])
        before = self.building_calls()
        output = self.verify_only()
        job = self.project.job()
        self.assertEqual(self.building_calls(), before, "an unavailable environment is not a reason to ask a model to fix code:\n" + output)
        self.assertEqual(job["status"], "human-needed", output)
        self.assertEqual([b["name"] for b in job["verification_blocked"]], ["multiplayer_recovery"])
        self.assertIn("could not run", " ".join(self.gaps()))
        found = verification_status.for_job(self.project.root, self.project.root / ".orchestrator", job)
        self.assertEqual((found["state"], found["action"]["action"]), ("blocked", "retry_verification"))
        self.assertIn("Multiplayer recovery", found["why"])
        self.assertIn("implementation is saved", found["next"])
        # the environment comes back
        self.set_checks([{"name": "multiplayer_recovery", "command": "true", "required": True, "requires": ["command:python3"]}])
        output = self.verify_only()
        job = self.project.job()
        self.assertEqual(self.building_calls(), before, "the retry must reuse the finished work:\n" + output)
        self.assertNotIn("verification_blocked", job)
        self.assertEqual(job.get("clarification_asker"), "quality_gate", "the project's checks changed mid-job: a person accepts that")
        answer = action(self.project, "answer", "--answer", "The new required check is intended")
        job = self.project.job()
        self.assertEqual(job["status"], "review-needed", answer.stdout + answer.stderr)
        self.assertEqual(self.gaps(), [], answer.stdout + answer.stderr)
        self.assertEqual(self.building_calls(), before)

    def test_a_required_check_that_fails_when_it_runs_is_failed_not_blocked(self):
        self.set_checks([{"name": "contract", "command": "false", "required": True}])
        self.verify_only()
        job = self.project.job()
        self.assertNotIn("verification_blocked", job)
        self.assertNotEqual(self.gaps(), [])


class BugFixWorkflowTests(unittest.TestCase):
    """An application with a reproducible bug: the regression test fails before the fix, passes after it, stays in the
    repository, and the job records what was and was not shown. (The scripted reviewer's evidence for a bug report's own
    wording is not accepted by the review's evidence matcher, so the job stops at review; reviewing is tested elsewhere.)"""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create().fake_models("bug_fix")
        p = cls.project
        (p.root / "wordgame" / "compare.py").write_text(
            "from wordgame.scoring import score\n\n\ndef heavier(a: str, b: str) -> str:\n"
            "    # The word worth more points.\n    return a if score(a) < score(b) else b\n")
        (p.root / "tests" / "test_heavier.py").write_text(
            "import unittest\n\nfrom wordgame.compare import heavier\n\n\nclass SmokeTests(unittest.TestCase):\n"
            "    def test_equal_words_return_a_word(self):\n        self.assertEqual(heavier(\"tea\", \"tea\"), \"tea\")\n")
        p.git("add", "-A")
        p.git("commit", "-qm", "Add heavier()")
        p.git("push", "-q", "origin", "main")
        cls.plan = plan_job(p, kind="bug", summary="heavier() returns the lighter word")
        cls.runs = [action(p, "approve")]
        cls.job = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join((r.stdout + r.stderr)[-1500:] for r in [self.plan, *self.runs])

    def test_the_job_is_a_bug_with_a_regression_case_that_keeps_its_reproduction(self):
        self.assertEqual(self.plan.returncode, 0, self.explain())
        cases = self.job["plan"]["test_cases"]
        self.assertEqual([(c["purpose"], bool(c["steps"]), bool(c["expected"])) for c in cases], [("regression", True, True)])

    def test_the_regression_failed_on_the_unfixed_code_and_passes_on_the_fixed_branch(self):
        p = self.project
        before = (p.base / "pre-fix-run.txt").read_text()
        self.assertTrue(before.startswith("exit 1"), "the regression test must fail before the fix:\n" + before)
        self.assertIn("reviewer", {c["role"] for c in p.llm_calls()}, "the fixed code passed its tests and went to review\n" + self.explain())
        # independent of the job's own run: the unfixed code from main fails the test the branch added; the branch passes it
        branch = self.job["branch"]
        p.git("checkout", "-q", "main")
        p.git("checkout", branch, "--", "tests/test_heavier.py")
        self.assertNotEqual(p.run_tests().returncode, 0, "the retained test must fail against the unfixed code")
        p.git("checkout", "main", "--", "tests/")
        p.git("clean", "-fdq", "tests")
        p.git("checkout", "-q", branch)
        self.assertEqual(p.run_tests().returncode, 0, p.run_tests().stderr)
        self.assertIn("tests/test_heavier.py", p.git("diff", "--name-only", "main", branch), "the regression stays in the repository")

    def test_the_job_does_not_claim_a_reproduction_it_cannot_show(self):
        passing = {**self.job, "test_status": "passed"}
        found = acceptance.reproduction(passing)
        self.assertEqual(found["status"], "verified_after_fix", "the failing run was the builder's own, not recorded as job evidence")
        self.assertIn("not shown failing first", found["label"])
        self.assertNotIn("regression test case", " ".join(acceptance.missing_completion_evidence(
            passing, head=self.project.git("rev-parse", self.job["branch"]), config=load_project_config(self.project.root))),
            "the plan's regression case keeps the reproduction")


class InvariantRetrievalWorkflowTests(unittest.TestCase):
    """A later job that touches a rule an earlier job protected is told about the case that guards it, even when the
    library is larger than the planner's budget and newer cases have nothing to do with it."""

    def test_the_planner_is_shown_the_case_guarding_the_rule_the_request_touches_among_many_newer_ones(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "orchestrator" / "scripts"))
        import test_cases as tc
        project = DummyProject([FREE]).create().fake_models("")
        self.addCleanup(project.cleanup)
        guard = {"id": "TC-1-01", "area": "Scoring", "title": "A word is never scored twice", "type": "functionality", "scope": "unit",
                 "purpose": "regression", "method": "automated", "priority": "high", "preconditions": [], "steps": ["Score a word twice"],
                 "expected": "Its points are counted once", "covers": ["Scoring a word counts its points once"],
                 "invariant": "A word is never scored twice", "tests": ["ScoreTests.test_scoring_counts_points_once"], "source_job": None}
        noise = [{**guard, "id": f"TC-2-{n:02d}", "area": "Lobby", "title": f"Lobby banner {n}", "covers": [f"Banner {n} is shown"], "purpose": "functional",
                  "steps": [], "invariant": "", "tests": [f"BannerTests.test_{n}"]} for n in range(1, 60)]
        for case in noise:
            case.pop("invariant")
        tc.write_cases(project.root, [guard, *noise])
        project.git("add", "-A")
        project.git("commit", "-qm", "Seed the test library")
        project.git("push", "-q", "origin", "main")
        planned = plan_job(project, summary="Make score() count a word's points only once when it is scored again")
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        prompt = next(c["prompt"] for c in project.llm_calls() if c["role"] == "planner")
        self.assertIn("TC-1-01", prompt, "the case guarding the rule must reach the planner")
        self.assertIn("always holds: A word is never scored twice", prompt)
        self.assertIn("ScoreTests.test_scoring_counts_points_once", prompt, "so the plan reuses its test instead of writing another")
        self.assertIn("more library cases omitted", prompt, "the library was larger than the budget")


if __name__ == "__main__":
    unittest.main()
