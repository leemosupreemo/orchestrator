"""A job verified under one build, test and check setup cannot be completed once that setup has changed, and a
required check cannot pass by being absent from the results."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator import acceptance, job_parts, living_spec, oversight, test_commands

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import run_build_and_tests as runner
import test_cases as tc


def setup(checks=(), **fields):
    values = {"build_command": "make", "test_command": "make test", "verification_mode": "off",
              "test_commands": [{"name": name, "command": f"echo {name}", **extra} for name, extra in checks]}
    return SimpleNamespace(**{**values, **fields})


class SetupFingerprintTests(unittest.TestCase):
    def test_it_changes_with_anything_a_check_had_to_satisfy(self):
        base = test_commands.setup_fingerprint(setup([("lint", {})]))
        for label, changed in (
            ("a check added", setup([("lint", {}), ("ui", {})])),
            ("a check made required", setup([("lint", {"required": True})])),
            ("a check's command edited", setup([("lint", {"timeout": 5})])),
            ("the build command", setup([("lint", {})], build_command="make all")),
            ("the test command", setup([("lint", {})], test_command="make check")),
            ("the verification mode", setup([("lint", {})], verification_mode="observe")),
            ("a configuration that no longer parses", setup([("lint", {"required": "yes"})])),
        ):
            with self.subTest(label):
                self.assertNotEqual(test_commands.setup_fingerprint(changed), base)

    def test_it_ignores_what_has_nothing_to_do_with_verification(self):
        base = test_commands.setup_fingerprint(setup([("lint", {})]))
        self.assertEqual(test_commands.setup_fingerprint(setup([("lint", {})], project_name="renamed", yolo=True)), base)

    def test_a_check_outside_the_per_job_tier_is_not_part_of_it(self):
        base = test_commands.setup_fingerprint(setup([("lint", {})]))
        self.assertEqual(test_commands.setup_fingerprint(setup([("lint", {}), ("nightly", {"tier": "nightly"})])), base)


class CompletionAfterTheSetupChangedTests(unittest.TestCase):
    old, new = setup([("lint", {})]), setup([("lint", {"required": True})])

    def single_job(self, config):
        job = {"job_id": "j", "status": "review-needed", "test_status": "passed", "raw_input": "Encrypt tokens.",
               "spec": {"functional_requirements": [{"id": "FR-1", "text": "Encrypt tokens", "provenance": "explicit"}]}}
        living_spec.ensure_intent_baseline(job)
        job["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "c1"}
        job["outcome_verification"] = [{"id": "FR-1", "text": "Encrypt tokens", "status": "met", "evidence": "test_enc.py:10",
                                        "evidence_kind": "observed", "reviewed_commit": "c1"}]
        if config is not None:
            job["verification_setup"] = test_commands.setup_fingerprint(config)
        return job

    def parts_job(self, config):
        parent = {"job_id": "mp", "status": "review-needed", "subtask_job_ids": ["p1"],
                  "spec": {"functional_requirements": [{"id": "FR-1", "text": "Export CSV", "provenance": "explicit"}]}}
        fp = job_parts.fingerprint(parent)
        parent["outcome_verification"] = {"result": "passed", "requirements": fp, "fingerprint": fp,
                                          "review": {"verdict": "approve", "met_criteria": ["FR-1: Met"]},
                                          **({"setup": test_commands.setup_fingerprint(config)} if config is not None else {})}
        return parent

    def gaps(self, job, config, **more):
        return acceptance.missing_completion_evidence(job, config=config, **more)

    def test_a_job_verified_under_the_current_setup_completes(self):
        self.assertEqual(self.gaps(self.single_job(self.old), self.old, head="c1"), [])
        self.assertEqual(self.gaps(self.parts_job(self.old), self.old), [])

    def test_a_job_verified_before_a_check_became_required_does_not_complete(self):
        for label, job, more in (("one job", self.single_job(self.old), {"head": "c1"}), ("with parts", self.parts_job(self.old), {})):
            with self.subTest(label):
                gaps = self.gaps(job, self.new, **more)
                self.assertEqual(len(gaps), 1)
                self.assertIn("setup changed since this job was verified", gaps[0])

    # Legacy evidence: recorded before fingerprints existed.
    def test_active_legacy_evidence_is_refused_when_mandatory_checks_apply(self):
        for label, job, more in (("one job", self.single_job(None), {"head": "c1"}), ("with parts", self.parts_job(None), {})):
            with self.subTest(label):
                gaps = self.gaps(job, self.new, **more)
                self.assertEqual(len(gaps), 1)
                self.assertIn("recorded before required checks were tracked (lint)", gaps[0])

    def test_active_legacy_evidence_follows_the_ordinary_rules_when_no_check_is_mandatory(self):
        self.assertEqual(self.gaps(self.single_job(None), self.old, head="c1"), [])
        self.assertEqual(self.gaps(self.parts_job(None), self.old), [])

    def test_assist_mode_makes_its_split_checks_mandatory_for_legacy_evidence_too(self):
        assisted = setup([("a", {"parallel_verify": True}), ("b", {"parallel_verify": True})], verification_mode="assist")
        self.assertIn("recorded before required checks were tracked", self.gaps(self.single_job(None), assisted, head="c1")[0])

    def test_a_job_already_completed_is_history_and_is_not_judged(self):
        for job, more in ((self.single_job(None), {"head": "c1"}), (self.parts_job(None), {})):
            self.assertEqual(self.gaps({**job, "status": "completed"}, self.new, **more), [])
            self.assertEqual(self.gaps({**job, "status": "archived"}, self.new, **more), [])

    def test_evidence_is_never_given_a_current_fingerprint_by_the_check_itself(self):
        job = self.single_job(None)
        self.gaps(job, self.new, head="c1")
        self.assertNotIn("verification_setup", job)

    def test_a_configuration_that_cannot_be_read_authorizes_nothing(self):
        broken = setup([("lint", {"required": "yes"})])  # required must be true or false
        job = self.single_job(broken)  # even evidence recorded under that same broken setup
        gaps = self.gaps(job, broken, head="c1")
        self.assertEqual(len(gaps), 1)
        self.assertIn("verification configuration can't be read", gaps[0])
        self.assertEqual(self.gaps({**job, "status": "completed"}, broken, head="c1"), [], "history is left alone")

    def test_a_caller_without_a_config_judges_nothing_about_it(self):
        self.assertEqual(acceptance.missing_completion_evidence(self.single_job(self.old), head="c1"), [])

    def test_the_manual_completion_action_refuses_and_changes_nothing(self):
        from orchestrator.scripts import job_actions
        job = self.single_job(self.old)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "j.json"
            path.write_text(json.dumps(job), encoding="utf-8")
            before = path.read_bytes()
            with patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
                 patch.object(job_actions, "_current_git_head", return_value="c1"), \
                 patch.object(job_actions, "drop_worktree") as drop, \
                 patch("orchestrator.project_config.PROJECT_CONFIG", setup([("lint", {"required": True})], runtime_dir=Path(folder))), \
                 patch("builtins.print") as said:
                self.assertEqual(job_actions.complete(path), 1)
            drop.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
            self.assertIn("setup changed", " ".join(str(call.args[0]) for call in said.call_args_list))


class RequiredChecksCannotDisappearTests(unittest.TestCase):
    def run_checks(self, entries, *, drop=None, override=False):
        """The extra checks of a job with `entries` configured; `drop` names a check the runner loses on the way."""
        config = setup([(name, extra) for name, extra in entries], runtime_dir=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config.runtime_dir = root
            real = test_commands.run_all

            def run_all(commands, *args, **kwargs):
                return real([c for c in commands if c.name != drop], *args, **kwargs)

            with patch.multiple(runner, ROOT=root, OUTPUT_DIR=root, PROJECT_CONFIG=config), \
                 patch.object(test_commands, "run_all", run_all):
                ok = runner.run_extra_test_commands({"job_id": "job"}, required_only=override)
            log = root / "job" / "test.log"
            return ok, log.read_text() if log.exists() else ""

    def test_required_checks_that_run_pass_the_job(self):
        self.assertEqual(self.run_checks([("lint", {"required": True}), ("docs", {})]), (True, ""))

    def test_a_required_check_dropped_before_it_ran_fails_the_job_and_names_it(self):
        ok, log = self.run_checks([("lint", {"required": True}), ("docs", {})], drop="lint")
        self.assertFalse(ok)
        self.assertIn("Required checks did not run: lint", log)

    def test_an_optional_check_that_did_not_run_is_not_a_failure(self):
        self.assertEqual(self.run_checks([("lint", {"required": True}), ("docs", {})], drop="docs")[0], True)

    def test_a_job_that_selects_no_tests_still_runs_every_required_check(self):
        ok, _ = self.run_checks([("lint", {"required": True}), ("docs", {})], override=True)
        self.assertTrue(ok)
        ok, log = self.run_checks([("lint", {"required": True}), ("docs", {})], override=True, drop="lint")
        self.assertFalse(ok)
        self.assertIn("lint", log)

    def test_the_helper_names_only_required_per_job_checks_without_a_result(self):
        commands, _ = test_commands.from_config(setup([("a", {"required": True}), ("b", {"required": True}), ("c", {})]))
        self.assertEqual(test_commands.missing_required(commands, [{"name": "a"}]), ["b"])
        self.assertEqual(test_commands.missing_required(commands, [{"name": "a"}, {"name": "b"}]), [])


if __name__ == "__main__":
    unittest.main()


class OneMandatoryRuleTests(unittest.TestCase):
    """`test_commands.is_mandatory` is the only place that decides which checks must pass."""

    def test_required_checks_and_split_checks_in_assist_mode_are_mandatory(self):
        commands, errors = test_commands.from_config(setup([("a", {"required": True}), ("b", {}), ("c", {"parallel_verify": True}),
                                                           ("d", {"parallel_verify": True}), ("n", {"tier": "nightly"})],
                                                          verification_mode="assist"))
        self.assertEqual(errors, [])
        self.assertEqual(test_commands.mandatory_names(commands, "assist"), {"a", "c", "d"})
        self.assertEqual(test_commands.mandatory_names(commands, "off"), {"a"})

    def test_recorded_requirements_and_live_commands_agree(self):
        config = setup([("a", {"required": True}), ("b", {})])
        commands, _ = test_commands.from_config(config)
        recorded = [{"name": c.name, "tier": c.tier, "required": c.required, "parallel_verify": c.parallel_verify} for c in commands]
        self.assertEqual(test_commands.mandatory_names(recorded), test_commands.mandatory_names(commands))

    def test_mandatory_for_names_the_checks_and_reports_what_cannot_be_read(self):
        self.assertEqual(test_commands.mandatory_for(setup([("a", {"required": True})])), (["a"], []))
        names, problems = test_commands.mandatory_for(setup([("a", {"required": "yes"})]))
        self.assertTrue(problems)

    def test_a_split_check_that_vanished_in_assist_mode_is_missing_too(self):
        commands, _ = test_commands.from_config(setup([("a", {"parallel_verify": True}), ("b", {"parallel_verify": True})], verification_mode="assist"))
        self.assertEqual(test_commands.missing_required(commands, [{"name": "a"}], "assist"), ["b"])
        self.assertEqual(test_commands.missing_required(commands, [{"name": "a"}], "off"), [])


class CheckNamesACaseMayUseTests(unittest.TestCase):
    CONFIG = [("safety", {"required": True, "results": "r.xml"}), ("lint", {"required": True}),
              ("extra", {"results": "e.xml"}), ("night", {"tier": "nightly", "results": "n.xml"})]

    def test_only_a_required_per_job_check_with_a_report_can_be_named(self):
        self.assertEqual(test_commands.case_check_names(setup(self.CONFIG)), (["safety"], []))

    def test_the_planner_is_given_exactly_those_names_and_told_the_test_command_is_not_one(self):
        block = tc.allowed_checks_block(setup(self.CONFIG))
        self.assertIn("The only names allowed in `checks`: `safety`.", block)
        self.assertIn("(`make test`) always runs and is not a check name", block)
        self.assertIn("leave `checks` out", tc.allowed_checks_block(setup()))

    def test_saving_a_plan_removes_only_the_names_that_cannot_be_used(self):
        cases = [{"title": "Saves", "checks": ["safety", "npm test"]}, {"title": "Loads", "checks": ["npm test"]}, {"title": "Odd", "checks": "x"}]
        notes = tc.drop_unknown_checks(cases, setup(self.CONFIG))
        self.assertEqual(cases, [{"title": "Saves", "checks": ["safety"]}, {"title": "Loads"}, {"title": "Odd", "checks": "x"}])
        self.assertEqual(len(notes), 1)
        self.assertIn('"npm test" from the required checks of: Saves; Loads', notes[0])

    def test_nothing_is_removed_when_the_checks_cannot_be_read(self):
        cases = [{"title": "Saves", "checks": ["npm test"]}]
        self.assertEqual(tc.drop_unknown_checks(cases, setup([("a", {"required": "yes"})])), [])
        self.assertEqual(cases[0]["checks"], ["npm test"])


class MainSuiteSkipTests(unittest.TestCase):
    def counts(self, passed=0, failed=0, skipped=0):
        return {"passed_count": passed, "failed_count": failed, "skipped_count": skipped, "total_run": passed + failed + skipped}

    def test_a_run_that_only_skipped_verified_nothing(self):
        self.assertIn("skipped every test", test_commands.main_suite_problem(self.counts(skipped=4), False))

    def test_skips_beside_passing_tests_are_allowed_when_no_planned_case_depends_on_the_run(self):
        self.assertIsNone(test_commands.main_suite_problem(self.counts(passed=9, skipped=2), False))

    def test_any_skip_fails_when_planned_automated_cases_depend_on_the_run_and_says_why_it_cannot_tell(self):
        message = test_commands.main_suite_problem(self.counts(passed=9, skipped=1), True)
        self.assertIn("Planned automated cases are not verified", message)
        self.assertIn("doesn't name them", message)
        self.assertIn("optional_skips", message)

    def test_an_unreadable_summary_is_not_judged_here(self):
        self.assertIsNone(test_commands.main_suite_problem(None, True))


class BlockedEnvironmentIsUnverifiedNotFixedTests(unittest.TestCase):
    """A required check whose environment is unavailable leaves the job unverified; it is not an implementation failure."""

    def run_job(self, entries):
        config = setup(entries)
        job = {"job_id": "job"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config.runtime_dir = root
            with patch.multiple(runner, ROOT=root, OUTPUT_DIR=root, PROJECT_CONFIG=config):
                ok = runner.run_extra_test_commands(job)
        return ok, job

    def test_a_required_check_that_cannot_run_is_recorded_as_blocked_and_fails_verification(self):
        ok, job = self.run_job([("server", {"required": True, "requires": ["command:no-such-tool-for-orchestrator-tests"]}), ("docs", {})])
        self.assertFalse(ok)
        self.assertEqual([b["name"] for b in job["_verification_blocked"]], ["server"])
        self.assertIn("no-such-tool", job["_verification_blocked"][0]["reason"])

    def test_it_is_not_called_blocked_when_something_also_failed(self):
        ok, job = self.run_job([("server", {"required": True, "requires": ["command:no-such-tool-for-orchestrator-tests"]}),
                                ("lint", {"required": True, "command": "false"})])
        self.assertFalse(ok)
        self.assertEqual(job["_verification_blocked"], [])

    def run_cases(self, entries, cases):
        job = {"job_id": "job", "plan": {"test_cases": cases}}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.multiple(runner, ROOT=root, OUTPUT_DIR=root, PROJECT_CONFIG=setup(entries, runtime_dir=root)):
                ok = runner.run_extra_test_commands(job)
            return ok, job, (root / "job" / "test.log").read_text()

    def test_only_a_wrong_check_name_in_the_plan_waits_for_a_person(self):
        wrong = {"id": "TC-1-01", "checks": ["npm test"], "tests": ["t"]}
        ok, job, log = self.run_cases([], [wrong, {**wrong, "id": "TC-1-02"}])
        self.assertFalse(ok)
        self.assertIn("not a required per-job check", log)
        self.assertEqual([(b["name"], b["kind"]) for b in job["_verification_blocked"]], [("npm test", "setup")])
        self.assertIn("TC-1-01, TC-1-02 require it", job["_verification_blocked"][0]["reason"])
        for label, entries, cases in (
            ("a case without tests", [], [wrong, {"id": "TC-1-02", "checks": ["npm test"], "tests": []}]),
            ("a malformed case", [], [wrong, "nonsense"]),
            ("a setup that can't be read", [("a", {"required": "yes"})], [wrong])):
            with self.subTest(label):
                ok, job, _ = self.run_cases(entries, cases)
                self.assertFalse(ok)
                self.assertEqual(job["_verification_blocked"], [])

    def test_a_build_that_fails_later_does_not_keep_the_earlier_finding(self):
        job = {"job_id": "job", "_verification_blocked": [{"name": "npm test", "kind": "setup", "reason": "x"}]}
        with patch.object(runner, "run_main_build_and_tests", return_value=(False, False)):
            self.assertEqual(runner._build_and_tests(job, Path("summary.md")), (False, False))
        self.assertNotIn("_verification_blocked", job)

    def test_an_optional_check_that_cannot_run_blocks_nothing(self):
        ok, job = self.run_job([("server", {"requires": ["command:no-such-tool-for-orchestrator-tests"]})])
        self.assertTrue(ok)
        self.assertEqual(job["_verification_blocked"], [])

    def test_the_completion_gate_refuses_while_checks_could_not_run_and_the_summary_says_blocked(self):
        from orchestrator import verification_status
        job = {"job_id": "j", "status": "human-needed", "test_status": "passed",
               "verification_blocked": [{"name": "server", "reason": "docker is not running"}]}
        gaps = acceptance.missing_completion_evidence(job)
        self.assertEqual(len(gaps), 1)
        self.assertIn("server", gaps[0])
        found = verification_status.summarize(job)
        self.assertEqual((found["state"], found["action"]["action"]), ("blocked", "retry_verification"))
        self.assertIn("docker is not running", found["why"])
