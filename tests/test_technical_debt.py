from __future__ import annotations

import unittest

from orchestrator import technical_debt
from tests.test_quality_gate import GitRepo, branchy


class TechnicalDebtTests(unittest.TestCase):
    def setUp(self):
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)

    def test_ranks_current_debt_using_recent_commits_and_excludes_tests_and_generated_code(self):
        source = branchy("lookup", 20)
        self.repo.commit({
            ".quality-gate.json": '{"oversized_file_lines": 15}',
            "app/orders.py": source + "\nimport app.inventory\n",
            "app/inventory.py": "import app.orders\n",
            "app/autogen.py": "# @generated\n" + source,
            "tests/test_rules.py": source,
            "ui.ts": "const data = 1;\n" * 16,
        })
        head = self.repo.commit({"app/orders.py": source + "\nimport app.inventory\n# changed\n"})
        report = technical_debt.scan(self.repo.root, "main")
        self.assertEqual(report["commit"], head)
        self.assertEqual(report["status"], "checked")
        top = report["hotspots"][0]
        self.assertEqual(top["path"], "app/orders.py")
        self.assertEqual(top["recent_commits"], 2)
        self.assertEqual(top["complexity"]["decisions"], 21)
        self.assertEqual(top["cycle"], ["app.inventory", "app.orders"])
        by_path = {row["path"]: row for row in report["hotspots"]}
        self.assertTrue(by_path["ui.ts"]["oversized"])
        self.assertNotIn("app/autogen.py", by_path)
        self.assertNotIn("tests/test_rules.py", by_path)

    def test_reads_only_the_selected_committed_branch_and_updates_after_a_fix(self):
        head = self.repo.commit({"app/rules.py": branchy("lookup", 20)})
        self.repo.git("checkout", "-qb", "agent")
        improved = self.repo.commit({"app/rules.py": "def lookup(value):\n    return value\n"})
        self.assertEqual(technical_debt.scan(self.repo.root, "main")["commit"], head)
        self.assertTrue(technical_debt.scan(self.repo.root, "main")["hotspots"])
        self.assertEqual(technical_debt.scan(self.repo.root, "agent")["commit"], improved)
        self.assertEqual(technical_debt.scan(self.repo.root, "agent")["hotspots"], [])
        self.repo.git("branch", "-f", "main", improved)
        self.assertEqual(technical_debt.scan(self.repo.root, "main")["hotspots"], [])

    def test_scan_limit_reports_a_partial_result(self):
        from unittest.mock import patch

        self.repo.commit({"app/large.py": branchy("lookup", 20), "app/small.py": "x = 1"})
        with patch.object(technical_debt, "MAX_FILE_BYTES", 50):
            report = technical_debt.scan(self.repo.root, "main")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["coverage"]["skipped_files"], 1)
        self.assertEqual(report["coverage"]["source_files"], 1)

    def test_reports_missing_git_history_and_partial_coverage(self):
        self.assertEqual(technical_debt.scan(self.repo.root, "main")["status"], "unavailable")
        self.repo.commit({"app/bad.py": "def broken(:\n", "app/good.py": "x = 1\n"})
        report = technical_debt.scan(self.repo.root, "main")
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["coverage"]["python_parse_failures"], 1)

    def test_ranks_higher_magnitude_complexity_above_minor_churn_and_paginates(self):
        self.repo.commit({
            ".quality-gate.json": '{"complexity_max": 15}',
            "app/high.py": branchy("extract_zone", 75),
            "app/low.py": branchy("build_effects", 16),
        })
        for n in range(3):
            self.repo.commit({"app/low.py": branchy("build_effects", 16) + f"\n# edit {n}\n"})
        report = technical_debt.scan(self.repo.root, "main", offset=0, limit=1, category="complexity")
        self.assertEqual(report["filtered_count"], 2)
        self.assertEqual([h["path"] for h in report["hotspots"]], ["app/high.py"])
        page2 = technical_debt.scan(self.repo.root, "main", offset=1, limit=1, category="complexity")
        self.assertEqual([h["path"] for h in page2["hotspots"]], ["app/low.py"])

    def test_remediation_target_blocks_completion_until_target_met_and_cannot_be_waived(self):
        from types import SimpleNamespace
        from orchestrator import quality_gate

        self.repo.commit({
            ".quality-gate.json": '{"complexity_max": 15}',
            "app/calc.py": branchy("compute", 20),
        })
        self.repo.git("checkout", "-qb", "ai/remediate-calc")
        self.repo.commit({"app/calc.py": branchy("compute", 17)})  # improved from 21 -> 18, still > 15
        job = {
            "job_id": "job-rem-1",
            "branch": "ai/remediate-calc",
            "remediation_target": {
                "path": "app/calc.py",
                "category": "complexity",
                "symbol": "compute",
                "baseline_value": 21,
                "target_value": 15,
            },
        }
        cfg = SimpleNamespace(runtime_dir=self.repo.root / ".orchestrator")
        quality_gate.pin(self.repo.root, job, "main", cfg)
        record = quality_gate.runtime_result(self.repo.root, job, "main", cfg, final=True)
        job["quality_gate"] = record
        self.assertTrue(record["blocking"])
        self.assertTrue(quality_gate.completion_blocked(self.repo.root, job))
        # Cannot be waived via accept
        self.assertEqual(quality_gate.accept(job, "looks good enough", "2026-12-17T09:00:00", root=self.repo.root), [])
        self.assertTrue(quality_gate.completion_blocked(self.repo.root, job))

        # Now actually meet the target (<= 15)
        self.repo.commit({"app/calc.py": branchy("compute", 10)})
        passed = quality_gate.runtime_result(self.repo.root, job, "main", cfg, final=True)
        job["quality_gate"] = passed
        self.assertFalse(passed["blocking"])
        self.assertFalse(quality_gate.completion_blocked(self.repo.root, job))

    def test_size_and_dependency_remediation_targets_are_enforced(self):
        from types import SimpleNamespace
        from orchestrator import quality_gate

        self.repo.commit({
            ".quality-gate.json": '{"oversized_file_lines": 10}',
            "app/big.py": "\n".join(f"X_{i} = {i}" for i in range(12)) + "\n",
            "app/a.py": "import app.b\n",
            "app/b.py": "import app.a\n",
        })
        cfg = SimpleNamespace(runtime_dir=self.repo.root / ".orchestrator")

        # Size remediation: still 10 lines (>= 10) -> blocked; 8 lines (< 10) -> passes
        self.repo.git("checkout", "-qb", "ai/rem-size")
        self.repo.commit({"app/big.py": "\n".join(f"X_{i} = {i}" for i in range(10)) + "\n"})
        size_job = {"job_id": "j-size", "branch": "ai/rem-size",
                    "remediation_target": {"path": "app/big.py", "category": "size", "baseline_value": 12, "target_value": 10}}
        quality_gate.pin(self.repo.root, size_job, "main", cfg)
        self.assertTrue(quality_gate.runtime_result(self.repo.root, size_job, "main", cfg, final=True)["blocking"])
        self.repo.commit({"app/big.py": "\n".join(f"X_{i} = {i}" for i in range(8)) + "\n"})
        self.assertFalse(quality_gate.runtime_result(self.repo.root, size_job, "main", cfg, final=True)["blocking"])

        # Dependency remediation: cycle still present -> blocked; cycle broken -> passes
        self.repo.git("checkout", "-qb", "ai/rem-dep", "main")
        dep_job = {"job_id": "j-dep", "branch": "ai/rem-dep",
                   "remediation_target": {"path": "app/a.py", "category": "dependencies", "cycle": ["app.a", "app.b"]}}
        quality_gate.pin(self.repo.root, dep_job, "main", cfg)
        self.assertTrue(quality_gate.runtime_result(self.repo.root, dep_job, "main", cfg, final=True)["blocking"])
        self.repo.commit({"app/b.py": "VALUE = 1\n"})
        self.assertFalse(quality_gate.runtime_result(self.repo.root, dep_job, "main", cfg, final=True)["blocking"])

    def test_scan_detects_csharp_and_multilang_complexity_js_cycles_and_exclusions(self) -> None:
        branches = "\n".join(f"        if (x == {i}) {{ y += {i}; }}" for i in range(18))
        self.repo.commit({
            "Assets/Scripts/PlayerController.cs": f"public class PlayerController {{\n    public int Move(int x) {{\n        int y = 0;\n{branches}\n        return y;\n    }}\n}}\n",
            "Library/PackageCache/Cached.cs": f"public class Cached {{\n    public int Run(int x) {{\n        int y = 0;\n{branches}\n        return y;\n    }}\n}}\n",
            "web/a.ts": "import { b } from './b';\nexport const a = () => b;\n",
            "web/b.ts": "import { a } from './a';\nexport const b = () => a;\n",
        })
        report = technical_debt.scan(self.repo.root, "main", refresh=True)
        cov = report["coverage"]
        self.assertEqual(cov["languages"].get("C#"), 1)
        self.assertEqual(cov["languages"].get("TypeScript"), 2)
        self.assertGreaterEqual(cov["complexity_supported_files"], 3)
        self.assertGreaterEqual(cov["cycle_supported_files"], 2)
        paths = {h["path"]: h for h in report["hotspots"]}
        self.assertIn("Assets/Scripts/PlayerController.cs", paths)
        self.assertNotIn("Library/PackageCache/Cached.cs", paths)
        self.assertGreater(paths["Assets/Scripts/PlayerController.cs"]["complexity"]["decisions"], 15)
        self.assertTrue(paths["web/a.ts"]["cycle"])
        self.assertTrue(paths["web/b.ts"]["cycle"])

    def test_qualifying_banner_filters_incomplete_and_minor_findings_and_fingerprints_files(self) -> None:
        self.assertIsNone(technical_debt.qualifying_banner({"status": "partial", "hotspots": [{"path": "a.py", "severity": "high"}]}))
        self.assertIsNone(technical_debt.qualifying_banner({"status": "checked", "hotspots": [{"path": "a.py", "severity": "medium", "complexity": {"decisions": 16}}]}))
        b1 = technical_debt.qualifying_banner({
            "status": "checked",
            "hotspots": [
                {"path": "a.py", "severity": "high", "complexity": {"decisions": 78}},
                {"path": "b.py", "severity": "medium", "complexity": {"decisions": 16}},
                {"path": "c.ts", "severity": "high", "cycle": ["c.ts", "d.ts"]},
            ],
        })
        assert b1 is not None
        self.assertEqual(b1["count"], 2)
        self.assertEqual(b1["category"], "all")
        b2 = technical_debt.qualifying_banner({
            "status": "checked",
            "hotspots": [
                {"path": "c.ts", "severity": "high", "cycle": ["c.ts", "d.ts"]},
                {"path": "a.py", "severity": "high", "complexity": {"decisions": 80}},
            ],
        })
        assert b2 is not None
        self.assertEqual(b1["fingerprint"], b2["fingerprint"])
