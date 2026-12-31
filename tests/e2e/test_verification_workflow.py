"""Verification through the real pipeline: a throwaway project, real test execution, scripted models.

A job that passed is judged again when the project's required checks change or cannot run, and verification-only recovery
reruns the checks without building, planning or fixing anything. Verification rules themselves are tested in
tests/test_verification_setup.py, tests/test_optional_skips.py and tests/test_requirement_mapping.py; these scenarios show
that the workflow applies them."""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orchestrator import acceptance, job_problem, plan_edit, test_commands, verification_status  # noqa: E402
from orchestrator.project_config import load_project_config  # noqa: E402
from tests.e2e.harness import DummyProject  # noqa: E402
from tests.e2e.test_pipeline_offline import FREE, SUMMARY, action, plan_job  # noqa: E402

BUILDING_ROLES = ("planner", "verifier", "builder")


class CheckNamesInPlansTests(unittest.TestCase):
    """A planner that names a check the project doesn't have, through planning and through a first build."""

    def planned(self):
        project = DummyProject([FREE]).create().fake_models("unknown_check")
        self.addCleanup(project.cleanup)
        done = plan_job(project)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return project, done.stdout

    def test_the_planner_is_told_the_names_and_a_wrong_one_is_removed_and_said(self):
        project, output = self.planned()
        prompts = [c["prompt"] for c in project.llm_calls() if c["role"] == "planner"]
        self.assertTrue(any("leave `checks` out of every case" in p for p in prompts))
        plan = project.job()["plan"]
        self.assertFalse([c for c in plan["test_cases"] if c.get("checks")])
        self.assertIn('Removed "npm test"', plan["test_case_notes"][0])
        self.assertIn('Removed "npm test"', output)

    def build_with_a_wrong_name(self, **fields):
        """An older plan that still has the name: its work is built once, passes its tests, then waits for a person."""
        project, _ = self.planned()
        path = project.jobs()[-1]
        job = {**project.job(), **fields}
        next(c for c in job["plan"]["test_cases"] if c.get("tests"))["checks"] = ["npm test"]
        path.write_text(json.dumps(job))
        run = action(project, "approve")
        job, output = project.job(), run.stdout + run.stderr
        self.assertEqual(sum(1 for c in project.llm_calls() if c["role"] == "builder"), 1, output)
        self.assertEqual(job["status"], "human-needed", output)
        self.assertEqual([(b["name"], b["kind"]) for b in job.get("verification_blocked") or []], [("npm test", "setup")], output)
        self.assertFalse(job.get("debug_history"), output)

    def test_a_feature_job_waits_after_its_build(self):
        self.build_with_a_wrong_name()

    def test_a_quick_job_waits_after_its_build(self):
        self.build_with_a_wrong_name(type="quick-fix")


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
        self.assertEqual(self.building_calls(), before, "Verify must not plan, build or fix anything:\n" + output)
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

    def test_a_check_name_the_project_does_not_have_waits_for_the_person_and_is_fixed_in_the_plan(self):
        path = self.project.jobs()[-1]
        job = self.project.job()
        case = next(c for c in job["plan"]["test_cases"] if c.get("tests"))
        case["checks"] = ["npm test"]
        path.write_text(json.dumps(job))
        before = len(self.project.llm_calls())
        output = self.verify_only()
        job = self.project.job()
        self.assertEqual(len(self.project.llm_calls()), before, "no AI can fix a name in the plan:\n" + output)
        self.assertEqual((job["status"], [b["name"] for b in job["verification_blocked"]]), ("human-needed", ["npm test"]), output)
        self.assertIn(case["id"], job["last_error"])
        self.assertIn("Edit those test cases", " ".join(self.gaps()))
        plan_edit.edit_case(job, case["id"], {"checks": ""}, allowed_checks=[])
        path.write_text(json.dumps(job))
        output = self.verify_only()
        job = self.project.job()
        self.assertNotIn("verification_blocked", job, output)
        self.assertEqual(self.building_calls(), sum(1 for c in self.project.llm_calls()[:before] if c["role"] in BUILDING_ROLES))
        self.assertEqual(self.gaps(), [], output)

    def test_a_required_check_that_fails_when_it_runs_is_failed_not_blocked(self):
        self.set_checks([{"name": "contract", "command": "false", "required": True}])
        self.verify_only()
        job = self.project.job()
        self.assertNotIn("verification_blocked", job)
        self.assertNotEqual(self.gaps(), [])


def reproducible_bug_project():
    """A project whose heavier() returns the lighter word, planned as a bug and approved: (project, plan run, approval runs)."""
    p = DummyProject([FREE]).create().fake_models("bug_fix")
    (p.root / "wordgame" / "compare.py").write_text(
        "from wordgame.scoring import score\n\n\ndef heavier(a: str, b: str) -> str:\n"
        "    # The word worth more points.\n    return a if score(a) < score(b) else b\n")
    (p.root / "tests" / "test_heavier.py").write_text(
        "import unittest\n\nfrom wordgame.compare import heavier\n\n\nclass SmokeTests(unittest.TestCase):\n"
        "    def test_equal_words_return_a_word(self):\n        self.assertEqual(heavier(\"tea\", \"tea\"), \"tea\")\n")
    p.git("add", "-A")
    p.git("commit", "-qm", "Add heavier()")
    p.git("push", "-q", "origin", "main")
    plan = plan_job(p, kind="bug", summary="heavier() returns the lighter word")
    return p, plan, [action(p, "approve")]


class BugFixWorkflowTests(unittest.TestCase):
    """An application with a reproducible bug: the regression test fails before the fix, passes after it, stays in the
    repository, and the job records what was and was not shown. It is then completed through the real merge action."""

    @classmethod
    def setUpClass(cls):
        cls.project, cls.plan, cls.runs = reproducible_bug_project()
        cls.job = cls.project.job()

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


    def test_the_job_is_reviewed_with_nothing_missing_and_the_card_says_verified_without_a_reproduction_claim(self):
        job = self.job
        self.assertEqual(job["status"], "review-needed", self.explain())
        config = load_project_config(self.project.root)
        head = self.project.git("rev-parse", job["branch"])
        self.assertEqual(acceptance.missing_completion_evidence(job, head=head, config=config), [])
        summary = verification_status.summarize(job, root=self.project.root, head=head, config=config)
        self.assertEqual(summary["state"], "verified")
        self.assertTrue(any("not shown failing first" in line for line in summary["details"]), summary["details"])


class BugFixCompletionTests(unittest.TestCase):
    def test_the_job_completes_through_the_real_merge_action_and_keeps_its_regression_test(self):
        p, _, _ = reproducible_bug_project()
        self.addCleanup(p.cleanup)
        self.assertEqual(p.job()["status"], "review-needed")
        merged = p.orchestrator("script", "job_actions.py", "merge", str(p.jobs()[-1]), input="\n")
        self.assertEqual(merged.returncode, 0, (merged.stdout + merged.stderr)[-1500:])
        self.assertEqual(p.jobs(), [], "the job is archived once it is complete")
        self.assertIn("tests/test_heavier.py", p.git("ls-tree", "-r", "--name-only", "main"))
        self.assertEqual(p.run_tests().returncode, 0, "main passes its tests with the fix merged")


class MultiTaskFeatureTests(unittest.TestCase):
    """A feature planned as two tasks, each built and checked on its own, is verified as a whole before it can complete."""

    def build(self, behaviour):
        project = DummyProject([FREE]).create().fake_models(behaviour)
        self.addCleanup(project.cleanup)
        if "break_integration" in behaviour:  # a plan may only name files the project has
            (project.root / "tests" / "test_docs.py").write_text("import unittest  # the docs tests go here\n")
            project.git("add", "-A")
            project.git("commit", "-qm", "Add a place for the docs tests")
            project.git("push", "-q", "origin", "main")
        planned = plan_job(project)
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        run = action(project, "approve")
        return project, run

    def test_both_tasks_are_built_the_whole_is_verified_and_the_job_completes(self):
        project, run = self.build("two_tasks")
        job = project.job()
        self.assertEqual(job["completed_task_indices"], [0, 1], run.stdout + run.stderr)
        self.assertEqual(job["status"], "review-needed", run.stdout + run.stderr)
        head = project.git("rev-parse", job["branch"])
        config = load_project_config(project.root)
        self.assertEqual(acceptance.missing_completion_evidence(job, head=head, config=config), [])
        self.assertEqual(verification_status.summarize(job, root=project.root, head=head, config=config)["state"], "verified")
        merged = project.orchestrator("script", "job_actions.py", "merge", str(project.jobs()[-1]), input="\n")
        self.assertEqual(merged.returncode, 0, (merged.stdout + merged.stderr)[-1500:])
        self.assertEqual(project.jobs(), [])

    def test_tasks_that_each_pass_do_not_make_a_whole_that_fails_complete(self):
        project, run = self.build("two_tasks,break_integration")
        job = project.job()
        output = run.stdout + run.stderr
        self.assertEqual(job["completed_task_indices"], [0, 1], "each task passed its own check:\n" + output[-1500:])
        self.assertIn("the tasks passed one by one but not together", output)
        self.assertNotEqual(job["status"], "review-needed")
        self.assertFalse([c for c in project.llm_calls() if c["role"] == "reviewer"], "a failing whole is never sent to review")
        self.assertEqual(job["status"], "debugging", "the fix was made and the whole still fails")
        self.assertIn("eight or more", (project.root / "README.md").read_text())
        head = project.git("rev-parse", job["branch"])
        config = load_project_config(project.root)
        self.assertTrue(acceptance.missing_completion_evidence(job, head=head, config=config), "the gate refuses it")
        self.assertNotEqual((verification_status.summarize(job, root=project.root, head=head, config=config) or {}).get("state"), "verified")


class FixingTheWholeTests(MultiTaskFeatureTests):
    """When the tasks pass one by one but not together, the fix is made on the whole job: no task is left to make it in."""
    test_both_tasks_are_built_the_whole_is_verified_and_the_job_completes = None
    test_tasks_that_each_pass_do_not_make_a_whole_that_fails_complete = None

    def test_the_fix_is_written_checked_as_a_whole_and_the_job_completes(self):
        project, run = self.build("two_tasks,break_integration,fix_works")
        job = project.job()
        self.assertTrue(job_problem.last_fix_passed(job), (run.stdout + run.stderr)[-3000:])
        self.assertIn(job["final_verification"]["result"], ("passed", "reused"))
        self.assertEqual(sum("### DEBUG CONTEXT" in c["prompt"] for c in project.llm_calls()), 1, "one fix, for the whole")
        self.assertIn("seven or more", project.git("show", f"{job['branch']}:README.md"), "the fix is committed")
        self.assertEqual(verification_status.summarize(job, root=project.root, head=project.git("rev-parse", job["branch"]),
                                                       config=load_project_config(project.root))["state"], "verified")


class SteppingUpTests(unittest.TestCase):
    """A light model builds; when its work fails, the strong one finds the cause; when that fix fails, the strong one builds it."""

    def test_the_strong_model_diagnoses_then_takes_over_without_a_person(self):
        strong, light = "opencode/nemotron-3.5-super-vl-free", FREE
        project = DummyProject([light, strong]).create().fake_models("two_planners,two_tasks,break_integration,strong_fixes")
        self.addCleanup(project.cleanup)
        (project.root / "tests" / "test_docs.py").write_text("import unittest  # the docs tests go here\n")
        project.git("add", "-A")
        project.git("commit", "-qm", "Add a place for the docs tests")
        project.git("push", "-q", "origin", "main")
        planned = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new", "--no-dispatch", "--planner", strong,
                                       "--builder", light, "--reviewer", light, "--allowed-models", f"{light},{strong}", "--allowed-machines", "local")
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        run = action(project, "approve")
        job, output = project.job(), run.stdout + run.stderr
        calls = project.llm_calls()
        builds = [c["model"] for c in calls if c["role"] == "builder"]
        fixes = [c["model"] for c in calls if "### DEBUG CONTEXT" in c["prompt"]]
        thinkers = [c["model"] for c in calls if "You are the debugging agent" in c["prompt"]]
        self.assertEqual((builds[:2], fixes, thinkers), ([light, light], [light, strong], [strong, strong]), output[-3000:])
        self.assertIn(f"{strong} takes over and builds it.", output)
        self.assertTrue(job_problem.last_fix_passed(job), output[-3000:])
        self.assertIn("seven or more", project.git("show", f"{job['branch']}:README.md"), "the fix is committed")
        self.assertNotIn("build_failures", job)


class KeepMovingTests(unittest.TestCase):
    """The strong model ran out: a light one builds the small task, and the large one is saved for the strong model's return."""
    STRONG = "opencode/nemotron-3.5-super-vl-free"

    def hold(self, project, seconds):
        path = project.user_state / "model_checks.json"
        checks = json.loads(path.read_text()) if path.exists() else {}
        checks[f"limit:{self.STRONG}"] = {"ok": False, "family": "opencode-zen", "model": self.STRONG, "kind": "rate", "one_model": True,
                                          "at": time.time(), "until": time.time() + seconds, "reason": "out of requests for now"}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(checks))

    def paused(self, behaviour="two_planners,two_tasks,big_second", out=True):
        project = DummyProject([FREE, self.STRONG]).create().fake_models(behaviour)
        self.addCleanup(project.cleanup)
        planned = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new", "--no-dispatch", "--planner", self.STRONG,
                                       "--builder", self.STRONG, "--reviewer", FREE, "--allowed-models", f"{FREE},{self.STRONG}", "--allowed-machines", "local")
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        if out:
            self.hold(project, 3600)
        run = action(project, "approve")
        job, output = project.job(), run.stdout + run.stderr
        self.assertEqual((job["status"], job["completed_task_indices"]), ("human-needed", [0]), output[-3000:])
        self.assertEqual((job["blocker"]["kind"], job["blocker"]["title"], job["blocker"]["waits_for"]), ("usage_limit", "Waiting for OpenCode", [self.STRONG]))
        self.assertIn("1 of 2 tasks are built. Task 2 needs a stronger AI", job["blocker"]["detail"])
        return project

    def builders(self, project):
        return [c["model"] for c in project.llm_calls() if c["role"] == "builder"]

    def resume(self, project, by_itself):
        if by_itself:
            path = project.jobs()[-1]
            job = json.loads(path.read_text())
            job["blocker"]["auto_resumed_at"] = time.time()
            path.write_text(json.dumps(job))
        run = project.orchestrator("script", "worker_run.py", str(project.jobs()[-1]), "--resume")
        return project.job(), run.stdout + run.stderr

    def test_the_large_task_goes_to_the_strong_model_when_it_is_back(self):
        project = self.paused()
        self.assertEqual(self.builders(project), [FREE])
        job, output = self.resume(project, by_itself=True)
        self.assertEqual((job["status"], job["completed_task_indices"]), ("human-needed", [0]), "it is still out:\n" + output[-1500:])
        self.hold(project, -5)
        job, output = self.resume(project, by_itself=True)
        self.assertEqual((job["status"], job["completed_task_indices"]), ("review-needed", [0, 1]), output[-3000:])
        self.assertEqual(self.builders(project), [FREE, self.STRONG])

    def test_a_model_that_runs_out_during_the_job_is_waited_for_from_the_next_task_on(self):
        project = self.paused("two_planners,two_tasks,big_first,big_second,strong_runs_out", out=False)
        self.assertEqual([c["model"] for c in project.llm_calls() if c["role"] in ("builder", "refused")], [self.STRONG, FREE], "the task in hand is finished")

    def test_a_person_who_resumes_it_gets_the_ai_there_is(self):
        project = self.paused()
        job, output = self.resume(project, by_itself=False)
        self.assertEqual((job["status"], job["completed_task_indices"]), ("review-needed", [0, 1]), output[-3000:])
        self.assertEqual(self.builders(project), [FREE, FREE])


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
