"""Compute placement settings from the app, so nothing needs a hand edit: where tasks run, split checks, what each
helper may do, and marking a check as one that can run elsewhere."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import test_commands
from orchestrator.web import server

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        config = self.root / ".orchestrator" / "config"
        config.mkdir(parents=True)
        (config / "machines.json").write_text(json.dumps({"machines": [
            {"name": "local", "execution_mode": "local", "enabled": True},
            {"name": "Mac", "execution_mode": "ssh", "enabled": True}]}))
        (self.root / ".orchestrator" / "project.json").write_text(json.dumps({"test_command": "make test"}))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def machines(self):
        return {m["name"]: m for m in json.loads((self.root / ".orchestrator/config/machines.json").read_text())["machines"]}

    def test_each_helper_setting_is_saved_on_the_worker_and_shown(self):
        server.config_update(self.root, "fleet", {"op": "helper", "name": "Mac", "setting": "task_helper", "value": True})
        server.config_update(self.root, "fleet", {"op": "helper", "name": "Mac", "setting": "takes_jobs", "value": False})
        self.assertEqual((self.machines()["Mac"]["task_helper"], self.machines()["Mac"]["takes_jobs"]), (True, False))
        shown = next(m for m in server.config_state(self.root)["machines"] if m["name"] == "Mac")
        self.assertEqual((shown["task_helper"], shown["takes_jobs"], shown["verification_helper"]), (True, False, False))

    def test_this_computer_bad_settings_and_non_booleans_are_refused(self):
        for body in ({"op": "helper", "name": "local", "setting": "task_helper", "value": True},
                     {"op": "helper", "name": "Mac", "setting": "priority", "value": True},
                     {"op": "helper", "name": "Mac", "setting": "task_helper", "value": "yes"}):
            with self.subTest(body), self.assertRaises(server.UIError):
                server.config_update(self.root, "fleet", body)

    def test_where_tasks_run_is_saved_and_defaults_to_explain(self):
        self.assertEqual(server.config_state(self.root)["placement"]["mode"], "act")
        server.config_update(self.root, "placement", {"mode": "act"})
        self.assertEqual(server.config_state(self.root)["placement"]["mode"], "act")
        server.config_update(self.root, "placement", {"mode": "trial"})
        self.assertEqual(server.config_state(self.root)["placement"]["mode"], "trial")
        with self.assertRaises(server.UIError):
            server.config_update(self.root, "placement", {"mode": "turbo"})

    def test_split_checks_need_marked_checks_and_a_refusal_changes_nothing(self):
        with self.assertRaisesRegex(server.UIError, "parallel_verify"):
            server.config_update(self.root, "verification", {"mode": "observe"})
        self.assertEqual(server.config_state(self.root)["placement"]["verification_mode"], "assist")
        for name in ("a", "b"):
            server.save_test_command(self.root, {"name": name, "command": f"run {name}", "parallel_verify": "on"})
        server.config_update(self.root, "verification", {"mode": "assist"})
        self.assertEqual(server.config_state(self.root)["placement"]["verification_mode"], "assist")
        server.config_update(self.root, "verification", {"mode": "off"})
        self.assertNotIn("verification_mode", json.loads((self.root / ".orchestrator/project.json").read_text()))


class SlowReportTests(SettingsTests):
    def test_saying_a_computer_felt_slow_is_kept_for_analytics(self):
        from orchestrator import placement_report, step_timings
        server.config_update(self.root, "fleet", {"op": "slow", "name": "Mac"})
        server.config_update(self.root, "fleet", {"op": "slow", "name": "local"})       # this computer: by its own name
        reports = placement_report.slow_reports(self.root / ".orchestrator")
        self.assertEqual([r["computer"] for r in reports], ["Mac", step_timings.computer()])
        with self.assertRaises(server.UIError):
            server.config_update(self.root, "fleet", {"op": "slow", "name": "Nowhere"})


class CheckEditorTests(unittest.TestCase):
    def test_editing_a_check_keeps_its_can_run_elsewhere_flag(self):
        self.assertTrue(test_commands.entry_from_form({"name": "a", "command": "x", "parallel_verify": "on"})["parallel_verify"])
        self.assertNotIn("parallel_verify", test_commands.entry_from_form({"name": "a", "command": "x"}))


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class SettingsPageTests(unittest.TestCase):
    def render(self, state):
        script = r"""
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/configuration.js');
console.log(JSON.stringify(ConfigurationPages.render('fleet', JSON.parse(process.argv[2])).html));
"""
        out = subprocess.run(["node", "-e", script, str(STATIC), json.dumps(state)], capture_output=True, text=True, timeout=10, check=True)
        return json.loads(out.stdout)

    def test_the_machines_page_offers_where_work_runs_and_each_helpers_settings(self):
        html = self.render({"placement": {"mode": "act", "verification_mode": "observe"},
                            "machines": [{"name": "local", "mode": "local", "enabled": True},
                                         {"name": "Mac", "mode": "ssh", "enabled": True, "task_helper": True, "takes_jobs": False}]})
        self.assertIn('<h2>Where work runs</h2>', html)
        self.assertIn('<option value="act" selected>Auto (use faster computers)</option>', html)
        self.assertIn('<option value="observe" selected>This computer only (measure)</option>', html)
        self.assertIn('data-helper-setting="task_helper" data-name="Mac" checked', html)
        self.assertIn('data-helper-setting="takes_jobs" data-name="Mac">', html)        # unticked
        self.assertNotIn('data-name="local" ', html.split("data-helper-setting")[0][-40:])
        self.assertEqual(html.count("data-helper-setting="), 3)                         # only the SSH worker has them
        self.assertEqual(html.count('data-config-action="machine-slow"'), 2)             # every computer, this one too
        self.assertEqual(html.count('data-disk-space'), 2)
        self.assertIn('data-disk-space data-machine="Mac"', html)

        local_only = self.render({"placement": {}, "machines": [{"name": "local", "mode": "local", "enabled": True}]})
        self.assertIn("Auto mode is on, and everything runs on this computer", local_only)
        self.assertNotIn("data-placement-mode", local_only)

    def test_the_check_editor_has_the_can_run_elsewhere_box(self):
        app = (STATIC / "app.js").read_text()
        self.assertIn('<input type="checkbox" name="parallel_verify"${c.parallel_verify ? " checked" : ""}>', app)


if __name__ == "__main__":
    unittest.main()
