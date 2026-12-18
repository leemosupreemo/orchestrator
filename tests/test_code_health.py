from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from orchestrator import code_health


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def parse(self, output, status="failed", cwd=".", exit_code=1):
        return code_health.diagnostics({"status": status, "output": output, "exit_code": exit_code},
                                       self.root, cwd, {"src/a.py", "src/a.ts", "src/A.swift"})

    def test_ruff_uses_relative_path_and_native_location(self):
        output = [{"filename": str(self.root / "src/a.py"), "code": "F401", "message": "Unused import",
                   "location": {"row": 12, "column": 4}, "severity": "error"}]
        finding, = self.parse(json.dumps(output))
        self.assertEqual((finding.path, finding.rule, finding.line, finding.column, finding.severity),
                         ("src/a.py", "F401", 12, 4, "error"))

    def test_eslint_reports_parse_errors_without_a_rule_id(self):
        output = [{"filePath": "a.ts", "messages": [{"fatal": True, "ruleId": None, "severity": 2,
                                                    "message": "Parsing error", "line": 5, "column": 2}]}]
        finding, = self.parse(json.dumps(output), cwd="src")
        self.assertEqual((finding.path, finding.rule, finding.line, finding.severity),
                         ("src/a.ts", "", 5, "error"))

    def test_swiftlint_warnings_report_even_with_successful_exit(self):
        output = [{"file": "src/A.swift", "line": 6, "character": None, "rule_id": "line_length",
                   "reason": "Line is too long", "severity": "Warning"}]
        finding, = self.parse(json.dumps(output), status="passed", exit_code=0)
        self.assertEqual((finding.path, finding.rule, finding.line, finding.column, finding.severity),
                         ("src/A.swift", "line_length", 6, None, "warning"))

    def test_legacy_text_reports_line_column_and_message(self):
        finding, = self.parse("[lint] Running checks\na.py:8:3: F401 unused import\n", cwd="src")
        self.assertEqual((finding.path, finding.line, finding.column, finding.message),
                         ("src/a.py", 8, 3, "F401 unused import"))

    def test_invalid_or_unavailable_output_is_not_treated_as_empty(self):
        self.assertIsNone(self.parse('[{"filename": "src/a.py"}]', status="passed", exit_code=0))
        self.assertIsNone(self.parse('[{"filePath": "src/a.ts", "messages": [{}]}]'))
        self.assertIsNone(self.parse("[]", status="timeout"))
        self.assertIsNone(self.parse("[]", exit_code=2))
        self.assertEqual(self.parse("[]", status="passed", exit_code=0), [])

    def test_external_and_untracked_diagnostics_are_not_attached_to_source(self):
        output = [{"filename": path, "code": "F401", "message": "Unused import"}
                  for path in ("../outside.py", "src/untracked.py")]
        self.assertEqual(self.parse(json.dumps(output), status="passed", exit_code=0), [])
