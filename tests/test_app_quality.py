import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from orchestrator import app_quality, quality_gate, test_commands, test_setup


class AppQualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = SimpleNamespace(root=self.root)
        self.policy = self.root / app_quality.POLICY

    def names(self):
        checks, errors = test_commands.from_config(self.config)
        self.assertEqual(errors, [])
        self.assertTrue(all(test_commands.is_mandatory(check) for check in checks))
        return {check.name for check in checks}

    def test_policy_is_dynamic_and_enforced_for_each_stack(self):
        app_quality.seed(self.root, self.root)
        self.assertFalse(self.names())
        for marker, names in [
            ("tsconfig.json", "eslint prettier tsc"),
            ("index.html", "eslint prettier playwright"),
            ("Cargo.toml", "clippy rustfmt cargo-test"),
            ("pyproject.toml", "ruff ruff-format pyright pytest"),
            ("App.xcodeproj", "swiftlint swiftformat xctest"),
            ("Package.swift", "swiftlint swiftformat swift-test"),
            ("app/build.gradle.kts", "detekt ktlint android-lint junit"),
            ("ProjectSettings/ProjectVersion.txt", "analyzers editmode"),
        ]:
            with self.subTest(marker=marker):
                path = self.root / marker
                path.parent.mkdir(exist_ok=True)
                before = test_commands.setup_fingerprint(self.config)
                path.touch()
                self.assertEqual(self.names(), {"app-" + name for name in names.split()})
                self.assertNotEqual(before, test_commands.setup_fingerprint(self.config))
                path.unlink()

    def test_import_only_suggests(self):
        (self.root / "Cargo.toml").touch()
        self.assertFalse(self.names())
        self.assertIn("clippy", str(test_setup.suggest(self.root, {})["notes"]))
        self.assertFalse(self.policy.exists())

    def test_settings_are_copied_and_validated(self):
        state = self.root / "state"
        state.mkdir()
        (state / app_quality.POLICY).write_text('{"disabled":["pytest"]}')
        app_quality.seed(self.root, state)
        (self.root / "app.py").touch()
        self.assertNotIn("app-pytest", self.names())
        self.policy.write_text('{"disabled":[]}')
        self.assertIn("app-pytest", self.names())
        self.assertTrue(quality_gate.protected(self.policy.name, []))
        self.policy.write_text('{"disabled":["bogus"]}')
        self.assertTrue(test_commands.from_config(self.config)[1])

    def test_second_fix_requires_progress(self):
        job = dict(app_failure=["app-eslint", "app-tsc"])
        after: dict = dict(status="debugging", debug_history=[dict(result=dict(tests_ok=False))])
        for failures, expected in [(["app-tsc"], True), ([], False), (job["app_failure"], False),
                                   (["app-pytest"], False)]:
            after["app_failure"] = failures
            self.assertEqual(app_quality.retry_changed(job, after), expected)
        after.update(status="human-needed", app_failure=["app-tsc"])
        self.assertFalse(app_quality.retry_changed(job, after))
