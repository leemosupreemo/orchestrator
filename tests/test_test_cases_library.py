from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.scripts import test_cases as tc


class TestCaseLibraryTests(unittest.TestCase):
    def test_library_edit_preserves_existing_dimensions_and_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            case = tc.normalize_cases([{"title": "Keyboard", "type": "usability", "method": "automated",
                                        "scope": "end-to-end", "purpose": "accessibility", "checks": ["a11y"],
                                        "tests": ["KeyboardTests/test_tab"], "expected": "Usable", "task": 1}], 7)[0]
            tc.write_cases(root, [case])
            updated = tc.create_or_update_library_case(root, {"id": case["id"], "title": "Keyboard updated", "expected": "Works"})
            self.assertEqual((updated["type"], updated["method"], updated["scope"], updated["purpose"]),
                             ("usability", "automated", "end-to-end", "accessibility"))
            self.assertEqual((updated["checks"], updated["tests"], updated["task"]), (["a11y"], ["KeyboardTests/test_tab"], 1))

    def test_plan_problems_enforces_automated_tests(self):
        # Functionality case lacking tests
        plan_bad = {
            "test_cases": [
                {
                    "title": "Log in to system",
                    "type": "functionality",
                    "expected": "Dashboard visible",
                    "tests": [],
                }
            ]
        }
        problems = tc.plan_problems(plan_bad)
        self.assertTrue(any("automated test cases have no `tests` assigned" in p for p in problems))

        # Usability case permitted to have no tests, but if ALL are manual, requires automated case
        plan_all_manual = {
            "test_cases": [
                {
                    "title": "Review UX layout",
                    "type": "usability",
                    "expected": "Layout looks clean",
                    "tests": [],
                }
            ]
        }
        problems_manual = tc.plan_problems(plan_all_manual)
        self.assertTrue(any("Every test case is manual" in p for p in problems_manual))

        # Valid mix with automated tests
        plan_good = {
            "test_cases": [
                {
                    "title": "Log in to system",
                    "type": "functionality",
                    "expected": "Dashboard visible",
                    "tests": ["AuthTests/test_login"],
                    "covers": ["User can log in"],
                },
                {
                    "title": "Review UX layout",
                    "type": "usability",
                    "expected": "Layout looks clean",
                    "tests": [],
                    "covers": ["Layout is intuitive"],
                },
            ],
            "acceptance_criteria": [
                "User can log in",
                "Layout is intuitive",
            ],
        }
        self.assertEqual(tc.plan_problems(plan_good), [])
        for c in plan_good["test_cases"]:
            c.update(method="automated", type="functionality", checks=["app-playwright"], tests=["npm run test:e2e"])
        self.assertIn("list only commands", " ".join(tc.plan_problems(plan_good)))

    def test_library_disk_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = tc.normalize_cases([
                {
                    "id": "TC-101-01",
                    "area": "Authentication",
                    "title": "Valid login",
                    "type": "functionality",
                    "expected": "Token issued",
                    "tests": ["AuthTests/test_login"],
                }
            ], 101)

            # Write cases
            written = tc.write_cases(root, cases)
            self.assertTrue(len(written) >= 2)  # case file + README.md
            self.assertTrue((tc.library_dir(root) / "README.md").exists())

            # Load cases
            loaded = tc.load_library(root)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["id"], "TC-101-01")
            self.assertEqual(loaded[0]["area"], "Authentication")

            # Create or update case
            updated = tc.create_or_update_library_case(root, {
                "id": "TC-101-01",
                "title": "Updated login",
                "expected": "Token and profile issued",
            })
            self.assertEqual(updated["title"], "Updated login")

            # Delete case
            deleted = tc.delete_library_case(root, "TC-101-01")
            self.assertTrue(deleted)
            self.assertEqual(tc.load_library(root), [])
            self.assertFalse(tc.delete_library_case(root, "TC-999-99"))

    def test_scan_tests_and_resolve_test_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()

            test_file = tests_dir / "test_auth.py"
            test_file.write_text(
                "import unittest\n\n"
                "class AuthTests(unittest.TestCase):\n"
                "    # TC-101-01\n"
                "    def test_login_success(self):\n"
                "        pass\n"
            )

            # Add test plan
            plan_file = tests_dir / "Multiplayer.xctestplan"
            plan_file.write_text("{}")

            index = tc.scan_tests(root)
            self.assertIn("TC-101-01", index["markers"])
            self.assertEqual(len(index["markers"]["TC-101-01"]), 1)
            self.assertIn("AuthTests", index["suites"])
            self.assertIn("test_login_success", index["methods"])
            self.assertIn("Multiplayer", index["plans"])

            # Test resolve_test_ref
            self.assertEqual(tc.resolve_test_ref("Multiplayer", index), "test plan Multiplayer")
            self.assertIsNotNone(tc.resolve_test_ref("AuthTests/test_login_success", index))
            self.assertIsNotNone(tc.resolve_test_ref("AuthTests", index))
            self.assertIsNone(tc.resolve_test_ref("NonExistentSuite", index))
            self.assertIsNone(tc.resolve_test_ref("", index))

    def test_coverage_and_missing_tests_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()

            (tests_dir / "test_app.py").write_text(
                "class AppTests:\n"
                "    # TC-200-01\n"
                "    def test_feature(self):\n"
                "        pass\n"
            )

            job = {
                "type": "bug",
                "plan": {
                    "test_cases": [
                        {
                            "id": "TC-200-01",
                            "type": "functionality",
                            "title": "Covered Case",
                            "expected": "Passes",
                            "tests": ["AppTests/test_feature"],
                        },
                        {
                            "id": "TC-200-02",
                            "type": "functionality",
                            "title": "Missing Case",
                            "expected": "Fails if missing",
                            "tests": ["AppTests/test_missing"],
                        },
                        {
                            "id": "TC-200-03",
                            "type": "usability",
                            "title": "Manual Case",
                            "expected": "Checked by human",
                            "tests": [],
                        },
                    ]
                }
            }

            missing = tc.missing_tests(root, job)
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["id"], "TC-200-02")

            feedback = tc.missing_tests_feedback(missing)
            self.assertIn("TC-200-02", feedback)

            # Test CLI check
            job_file = root / "job.json"
            job_file.write_text(json.dumps(job))

            with patch("orchestrator.scripts.test_cases._root", return_value=root):
                code = tc.main(["check", str(job_file)])
                self.assertEqual(code, 1)

                # Fix missing test
                (tests_dir / "test_app.py").write_text(
                    "class AppTests:\n"
                    "    # TC-200-01\n"
                    "    # TC-200-02\n"
                    "    def test_feature(self):\n"
                    "        pass\n"
                )
                code_fixed = tc.main(["check", str(job_file)])
                self.assertEqual(code_fixed, 0)

    def test_sync_job_cases_writes_job_test_cases_to_compendium(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {
                "job_id": "20261122-feature-42",
                "type": "feature-plan",
                "plan": {
                    "test_cases": tc.normalize_cases([
                        {
                            "area": "Leaderboard",
                            "title": "Rank updates on new high score",
                            "type": "functionality",
                            "expected": "Player moves up in leaderboard",
                            "tests": ["LeaderboardTests/test_rank_updates"],
                        }
                    ], 42, "20261122-feature-42")
                },
            }
            written = tc.sync_job_cases(root, job)
            self.assertTrue(any(p.name == "TC-42-01.json" for p in written))
            loaded = tc.load_library(root)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["id"], "TC-42-01")
            self.assertEqual(loaded[0]["source_job"], "20261122-feature-42")

    def test_write_cases_runs_local_prettier_when_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prettier = root / "node_modules" / ".bin" / "prettier"
            prettier.parent.mkdir(parents=True)
            prettier.write_text("#!/bin/sh\n", encoding="utf-8")
            ignore = root / ".prettierignore"
            ignore.write_text("dist/\n", encoding="utf-8")

            cases = tc.normalize_cases([
                {"area": "Setup", "title": "Runs build", "type": "functionality", "expected": "Build succeeds"}
            ], 7)
            with patch.object(tc.subprocess, "run") as mock_run:
                written = tc.write_cases(root, cases)
            mock_run.assert_called_once()
            argv = mock_run.call_args.args[0]
            self.assertEqual(argv[0], str(prettier))
            self.assertIn("--write", argv)
            self.assertIn("--ignore-path", argv)
            self.assertIn(str(ignore), argv)
            for p in written:
                self.assertIn(str(p), argv)


if __name__ == "__main__":
    unittest.main()
