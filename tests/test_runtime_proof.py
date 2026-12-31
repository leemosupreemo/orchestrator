"""Review must use observations from the build of the revision under review."""
import importlib
import json
import subprocess
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from orchestrator import app_quality, model_stats, test_commands, test_setup
from tests.e2e import intent_eval

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator/scripts"))
review_ready = importlib.import_module("review_ready")
runner = importlib.import_module("run_build_and_tests")


class RuntimeProof(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "index.html").touch()

    def test_import_requires_explicit_selection(self):
        choices = test_setup.suggest(self.root, {}, offer_defaults=True)["commands"]
        self.assertIn("app-playwright", [c["id"] for c in choices])
        changes, errors = test_setup.apply(self.root, {}, ["app-playwright"])
        self.assertFalse(errors)
        check, = changes["test_commands"]
        self.assertTrue(check["required"])
        self.assertIn(check["results"], check["command"])
        self.assertFalse(test_setup.apply(self.root, {}, ["all"])[0].get("test_commands"))
        self.assertFalse((self.root / app_quality.POLICY).exists())
        self.assertNotIn("app-playwright", [c["id"] for c in test_setup.suggest(self.root, changes, offer_defaults=True)["commands"]])

    def test_fresh_report_reaches_review_and_expires(self):
        root = self.root
        app_quality.seed(root, root)
        config = SimpleNamespace(root=root)
        commands, errors = test_commands.from_config(config)
        self.assertFalse(errors)
        check = next(c for c in commands if c.name == "app-playwright")
        tool = root / "node_modules/.bin/playwright"
        tool.parent.mkdir(parents=True)
        tool.touch()
        report = root / check.results
        report.parent.mkdir(parents=True)
        def produce(*args):
            report.write_text('<testsuite><testcase classname="cart.spec.ts" name="save cart"/></testsuite>')
            return 0, "", False
        result = test_commands.run_one(check, root, run=produce)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(test_commands.run_one(check, root, run=lambda *args: (0, "", False))["status"], "failed")
        job = dict(job_id="parent", plan={"acceptance_criteria": ["Save cart"]},
                   _extra_test_results=[result] + [dict(name=c.name, status="passed") for c in commands if c != check])
        with patch.multiple(runner, PROJECT_CONFIG=config, OUTPUT_DIR=root), patch.multiple(review_ready, ROOT=root, OUTPUT_DIR=root), \
                patch.object(runner, "verified_code", return_value=dict(head="abc", changes=review_ready_clean())):
            runner.record_verified("parent", root, job)
            self.assertEqual(review_ready.reported_tests(job, "abc"), (True, {"cart.spec.ts.save cart"}))
            self.assertEqual(review_ready.reported_tests(job, "def"), (True, set()))
            final = dict(integrated_review=True, job_id="parent_final", verification_source=dict(owner="parent", plan=job["plan"]))
            self.assertTrue(review_ready.reported_tests(final, "abc")[1])
            job["plan"] = {}
            self.assertFalse(review_ready.reported_tests(job, "abc")[1])

    def test_precommit_snapshot_matches_only_the_tested_tree(self):
        from orchestrator.verification_candidate import local_tree
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.root, text=True).strip()
        git("init", "-q")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")
        git("commit", "--allow-empty", "-qm", "start")
        tested = local_tree(self.root)
        self.assertEqual(git("diff", "--cached", "--name-only"), "")
        git("add", "index.html")
        git("commit", "-qm", "tested")
        self.assertEqual(tested, git("rev-parse", "HEAD^{tree}"))
        settings = self.root / ".orchestrator" / "config" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("{}")
        self.assertEqual(tested, local_tree(self.root), "Orchestrator writing its own files isn't a change to the tested code")
        (self.root / "index.html").write_text("new behavior")
        self.assertNotEqual(tested, local_tree(self.root))

    def test_behavior_cannot_pass_on_file_or_unrelated_test(self):
        for citation, expected in [("cart.html", False), ("[passed: login]", False), ("[passed: save]", False),
                                   ("[passed: save cart]", True), ("[passed: save cart] [passed: login]", False)]:
            reply = f"## Blockers\nNone\n\n## Acceptance criteria\n- FR-1: Save cart — MET {citation}\n\n## Verdict\nApprove\n"
            result = review_ready.parse_review_outcome(reply, [{"id": "FR-1", "text": "Save cart"}],
                        require_report=True, verified_tests={"save cart", "login"}, test_passed=True, observed_artifacts={"cart.html"})
            self.assertEqual(not result["missing_evidence"], expected, citation)

    def test_weekly_skips_fresh_baseline_and_speed_only_rewards_matches(self):
        data = dict(intent_met=5, samples=5, cases=2, false_completions=0)
        with patch("orchestrator.project_config.user_state_dir", return_value=self.root):
            path = self.root / "builder-benchmark.json"
            path.write_text(json.dumps({"fast": dict(data, successful_minutes=1), "slow": dict(data, successful_minutes=20),
                                        "failed": dict(data, intent_met=0, successful_minutes=1)}))
            scores = model_stats.builder_preferences()
            self.assertGreater(scores["fast"], scores["slow"])
            self.assertEqual(scores["failed"], -1)
            self.assertEqual(intent_eval.main(["run", "--weekly"]), 0)


def review_ready_clean():
    return importlib.import_module("final_check").CLEAN
