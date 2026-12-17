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
