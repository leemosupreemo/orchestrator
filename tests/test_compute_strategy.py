"""Speed vs AI usage: which models a plan's tasks may use, following each task's profile."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator/scripts"))
import model_router  # noqa: E402

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
PRIORITY = ["claude-opus-4-8", "qwen2.5-coder", "opencode/big-pickle"]  # a paid agent, a text-only local model, a free agent


def task(**fields):
    return {"title": "Tweak the list", "description": "", "acceptance_criteria": ["works"], "likely_files": ["app.py"], **fields}


def choose(task_fields, strategy=None, builder="claude-opus-4-8"):
    job = {"builder": builder, **({"compute_strategy": strategy} if strategy else {})}
    with patch.object(model_router, "get_prioritized_models", return_value=PRIORITY):
        return model_router.builder_for_task(task(**task_fields), job)


class StrategyRoutingTests(unittest.TestCase):
    def test_balanced_sends_small_tasks_to_a_free_agent_that_can_edit_files(self):
        self.assertEqual(choose({"complexity": "small"}), "opencode/big-pickle")  # default is Balanced
        self.assertEqual(choose({"complexity": "small"}, "balanced"), "opencode/big-pickle")

    def test_a_text_only_local_model_is_never_the_builder(self):
        with patch.object(model_router, "get_prioritized_models", return_value=["claude-opus-4-8", "qwen2.5-coder"]):
            self.assertEqual(model_router.builder_for_task(task(complexity="small"), {"builder": "claude-opus-4-8"}),
                             "claude-opus-4-8")

    def test_medium_tasks_stay_on_the_builder_unless_saving_ai_usage(self):
        self.assertEqual(choose({"complexity": "medium"}, "balanced"), "claude-opus-4-8")
        self.assertEqual(choose({"complexity": "medium"}, "conserve"), "opencode/big-pickle")
        self.assertEqual(choose({"complexity": "large"}, "conserve"), "claude-opus-4-8")

    def test_finish_fastest_always_uses_the_builder(self):
        self.assertEqual(choose({"complexity": "small"}, "fastest"), "claude-opus-4-8")

    def test_risky_or_hard_work_keeps_the_builder_whatever_the_setting(self):
        for fields in ({"complexity": "small", "title": "Change the payment flow"},
                       {"complexity": "small", "description": "Add a database migration"},
                       {"complexity": "small", "description": "Fix the race condition"}):
            for strategy in ("balanced", "conserve"):
                with self.subTest(fields=fields, strategy=strategy):
                    self.assertEqual(choose(fields, strategy), "claude-opus-4-8")

    def test_an_unknown_setting_counts_as_balanced(self):
        self.assertEqual(choose({"complexity": "medium"}, "turbo"), "claude-opus-4-8")
        self.assertEqual(choose({"complexity": "small"}, "turbo"), "opencode/big-pickle")


class StrategySettingTests(unittest.TestCase):
    def setUp(self):
        from orchestrator.web import server
        self.server = server
        self.root = Path(tempfile.mkdtemp())
        (self.root / ".orchestrator" / "config").mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def settings(self):
        return json.loads((self.root / ".orchestrator" / "config" / "settings.json").read_text())

    def test_the_setting_is_saved_beside_the_role_models_and_checked(self):
        self.server.config_update(self.root, "models", {"models": {"builder": "auto"}, "strategy": "conserve"})
        self.assertEqual(self.settings()["compute_strategy"], "conserve")
        with self.assertRaises(self.server.UIError):
            self.server.config_update(self.root, "models", {"models": {}, "strategy": "turbo"})
        self.assertEqual(self.settings()["compute_strategy"], "conserve")
        self.server.config_update(self.root, "models", {"models": {"builder": "auto"}})  # saving models alone keeps it
        self.assertEqual(self.settings()["compute_strategy"], "conserve")


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class StrategyPageTests(unittest.TestCase):
    def render(self, strategy):
        script = r"""
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/configuration.js');
const strategy = process.argv[2] === 'none' ? undefined : process.argv[2];
console.log(JSON.stringify(ConfigurationPages.render('ai', {viewer: {role: 'owner'}, keys: [], ai: {providers: []},
  models: {assignments: {}, available: [], strategy}}).html));
"""
        out = subprocess.run(["node", "-e", script, str(STATIC), strategy], capture_output=True, text=True, timeout=10, check=True)
        return json.loads(out.stdout)

    def test_the_ai_page_offers_the_three_settings_with_the_saved_one_chosen(self):
        html = self.render("conserve")
        self.assertIn('<select name="strategy" class="model-select" aria-label="Speed vs AI usage">', html)
        for label in ("Finish fastest", "Balanced", "Save AI usage"):
            self.assertIn(label, html)
        self.assertIn('<option value="conserve" selected>', html)
        self.assertIn("Risky work (sign-in, payments, privacy, data formats) always uses the Builder.", html)
        self.assertIn('<option value="balanced" selected>', self.render("none"))

    def test_saving_the_model_team_sends_the_setting(self):
        app = (STATIC / "app.js").read_text()
        self.assertIn('body: {models: modelsObj, strategy: fd.get("strategy") || "balanced"}', app)


if __name__ == "__main__":
    unittest.main()
