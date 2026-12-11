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
        parent = {"job_id": "mp", "status": "completed", "subtask_job_ids": ["p1"],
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

    def test_evidence_from_before_the_setup_was_recorded_is_not_judged(self):
        self.assertEqual(self.gaps(self.single_job(None), self.new, head="c1"), [])
        self.assertEqual(self.gaps(self.parts_job(None), self.new), [])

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
