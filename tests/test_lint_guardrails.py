import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from orchestrator import code_health, lint_cleanup, mcp_status, quality_gate, test_setup, verification_status


class Guardrails(unittest.TestCase):
    def test_module_thresholds(self):
        cfg = quality_gate.DEFAULTS
        for start, end, blocked in [(0, 800, False), (0, 801, True), (1600, 1649, False), (1600, 1650, True)]:
            hit = quality_gate.growth_finding("app/main.py", start, end, cfg)
            self.assertEqual(bool(quality_gate._verdict([hit] if hit else [], [])["blocking"]), blocked)

    def test_pyright(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "pyrightconfig.json").write_text("{}")
            self.assertIn("pyright", [c["id"] for c in test_setup.quality_candidates(root, "", set())])
            row = dict(file=str(root / "a.py"), message="Unknown name", severity="error",
                       rule="reportUndefinedVariable", range=dict(start=dict(line=2, character=3)))
            result = dict(status="failed", output=json.dumps(dict(generalDiagnostics=[row])))
            findings = code_health.diagnostics(result, root, ".", {"a.py"})
            self.assertIsNotNone(findings)
            assert findings is not None
            self.assertEqual((findings[0].line, findings[0].column), (3, 4))

    def test_mcp_is_opt_in(self):
        from orchestrator import agent_servers
        self.assertNotIn("playwright", agent_servers.SERVERS)
        self.assertTrue(mcp_status.has_server("playwright", {"browser": "npx @playwright/mcp --isolated"}))

    def test_evidence_requires_current_revision(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(verification_status, "current_head", return_value="a"), \
                patch.object(verification_status, "summarize", side_effect=lambda *a, **k: {"state": "pending"}), \
                patch("orchestrator.project_config.load_project_config", return_value={}):
            for head in ("a", "old"):
                job = {"quality_gate": {"head": head, "result": "blocked", "findings": [{"title": "Module grew"}]}}
                result = verification_status.for_job(Path(tmp), Path(tmp), job)
                assert result
                self.assertEqual("Module grew" in str(result["details"]), head == "a")

    @unittest.skipUnless(shutil.which("ruff"), "Ruff installed in quality CI")
    def test_cleanup_preserves_user_changes_and_strings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (root / "ruff.toml").touch()
            user = root / "user.py"
            user.write_text("x = 1  ")
            before = lint_cleanup.snapshot(root)
            new = root / "new.py"
            new.write_text("value = 'text  '   ")
            new.chmod(0o755)
            lint_cleanup.clean(root, before)
            self.assertEqual(user.read_text(), "x = 1  ")
            self.assertEqual(new.read_text(), "value = 'text  '\n")
            self.assertEqual(new.stat().st_mode & 0o777, 0o755)
