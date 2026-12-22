"""A job limited to free AI is checked for a free model before its plan is approved (orchestrator/free_ai.py)."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator/scripts"))
import job_actions
import schedule_job
from orchestrator import dependencies, free_ai

FREE, OTHER_FREE = "opencode/nemotron-3.5-lightning-free", "opencode/hy4-flash-free"


class FreeAiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = self.root / ".orchestrator/config"
        self.config.mkdir(parents=True)
        self.machines([{"name": "local", "execution_mode": "local", "models": ["gemini", "codex", "claude", "gpt-6.2-astra"]}])
        self.job = {"job_id": "j", "status": "planned", "free_only": True, "allowed_models": ["deepseek", FREE], "builder": FREE}
        self.ready = self.enterContext(patch("orchestrator.project_setup.models_ready_here", return_value=["codex"]))
        self.enterContext(patch("orchestrator.scripts.model_router.get_prioritized_models",
                                side_effect=lambda role, allowed=None, **k: [m for m in (FREE, OTHER_FREE) if not allowed or m in allowed]))

    def machines(self, machines):
        (self.config / "machines.json").write_text(json.dumps({"machines": machines}))

    def test_no_free_model_is_a_requirement_before_approval(self):
        found = [d for d in dependencies.collect_dependencies(self.job, self.root) if d["action"] == "free_ai"]
        self.assertEqual(len(found), 1)
        self.assertRegex(found[0]["reason"], r"^This job is set to free AI only, and .+ has no free model ready to build with\.$")
        self.assertEqual((found[0]["status"], found[0]["params"]), ("missing", {"project": False}))

    def test_an_installed_free_model_counts_though_the_saved_list_lacks_it(self):
        self.ready.return_value = ["codex", FREE]
        self.assertIsNone(free_ai.missing(self.job, self.root))
        saved = json.loads((self.config / "machines.json").read_text())["machines"]
        machine = free_ai.with_installed(self.job, self.root, saved)[0]
        self.assertEqual(schedule_job.choose_model({"resource_profile": "implementation"}, machine, self.job), FREE)

    def test_one_the_job_may_not_use_or_only_listed_does_not(self):
        self.ready.return_value = [OTHER_FREE]
        self.assertIsNotNone(free_ai.missing(self.job, self.root))
        self.ready.return_value = []
        self.machines([{"name": "local", "execution_mode": "local", "models": [FREE]}])
        self.assertIsNotNone(free_ai.missing(self.job, self.root), "listed but not installed or signed in")

    def test_what_it_leaves_alone(self):
        for change in ({"free_only": False}, {"status": "running"}, {"status": "completed"}, {"status": "backlog"}, {"moved_to": "x"}):
            self.assertIsNone(free_ai.missing({**self.job, **change}, self.root), change)
        paid = [{"name": "local", "models": ["codex"]}]
        self.ready.return_value = [FREE]
        self.assertIs(free_ai.with_installed({**self.job, "free_only": False}, self.root, paid), paid)
        self.ready.side_effect = OSError("can't look")
        self.assertIsNone(free_ai.missing(self.job, self.root), "a check that can't be made holds nothing up")

    def test_another_computer_with_one_is_enough(self):
        self.machines([{"name": "local", "execution_mode": "local", "models": ["codex"]}, {"name": "mini", "execution_mode": "ssh", "models": [FREE]}])
        self.assertIsNone(free_ai.missing(self.job, self.root))
        self.assertIsNotNone(free_ai.missing({**self.job, "allowed_machines": ["local"]}, self.root))

    def test_a_free_only_project_is_named_as_the_reason(self):
        (self.config / "settings.json").write_text('{"free_only": true}')
        lacks = free_ai.missing(self.job, self.root)
        self.assertTrue(lacks["project"])
        self.assertIn("This project is set to free AI only", lacks["reason"])

    def test_approving_stops_first_and_records_no_approval(self):
        path = self.root / "j.json"
        path.write_text(json.dumps(self.job))
        out = io.StringIO()
        with patch.object(job_actions, "ROOT", self.root), patch.object(job_actions, "run_script") as run, contextlib.redirect_stdout(out):
            self.assertEqual(job_actions.approve(path), 1)
        run.assert_not_called()
        self.assertEqual(json.loads(path.read_text()), self.job)
        self.assertIn("Not started: This job is set to free AI only", out.getvalue())


if __name__ == "__main__":
    unittest.main()
