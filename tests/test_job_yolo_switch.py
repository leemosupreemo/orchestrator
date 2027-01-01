"""YOLO and Free AI only are chosen per job, on New job. A job page has no Settings page of its own, Home has no project-wide switch, and a run only reports what it launched with."""
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")


class JobYoloSwitchTests(unittest.TestCase):
    def run_js(self, test):
        source = APP[APP.index("function selectedMode("):APP.index("function runDiskSpaceHtml(")]
        source += APP[APP.index("function runLaunchSettings("):APP.index("function wireKeychainUnlock(")]
        script = """
const assert = require("node:assert/strict");
require(process.cwd() + "/orchestrator/web/static/html.js");
const esc = String, state = {project:{yolo:true, free_only:true}, jobs:[]}, runStatus = {};
const toast = () => {}, refreshState = async () => {};
""" + source + "(async () => {" + test + "})().catch(e=>{ console.error(e); process.exit(1); });"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_job_composer_has_one_named_toggle_for_each_mode(self):
        start = APP.index("          showModeToggles: true,", APP.index("pages.new = async"))
        modes = APP[start:APP.index("          canAddContext: true,", start)]
        self.run_js("""
require(process.cwd() + "/orchestrator/web/static/create-composer.js");
const initialYolo = false, projectYolo = true, initialFree = true, projectFreeOnly = true;
const html = CreateComposer.renderHeroShell({""" + modes + r"""});
assert.equal((html.match(/name="yolo"/g)||[]).length,1);
assert.equal((html.match(/name="free"/g)||[]).length,1);
assert.match(html, /aria-label="YOLO \(Autopilot\)" name="yolo">/);
assert.match(html, /aria-label="Use free AI only" name="free" checked disabled data-why="This project uses free AI only/);
assert.doesNotMatch(html, /These choices apply|YOLO continues through routine reviews/);
assert.ok(html.indexOf("name=\"free\"") < html.indexOf("</form>"));
""")

    def test_a_switch_that_cannot_change_says_why(self):
        self.run_js("""
const locked = Html.executionSwitches({ yolo: false, free: false, locked: true });
assert.match(locked, /data-saved="true" checked disabled/);
assert.match(locked, /Required by this project/);
assert.doesNotMatch(Html.executionSwitches({ yolo: false, free: true }), / disabled/);
assert.equal(selectedMode({checked:true}),true);
assert.equal(selectedMode({checked:false}),false);
""")

    def test_a_run_only_reports_what_it_launched_with(self):
        self.run_js("""
const run = {running:true,launch_settings:{yolo:false,free_only:true}};
const html = runLaunchSettings(run);
assert.match(html,/At launch · YOLO off · Free AI only on/);
assert.doesNotMatch(html, /input|select|<a /);
assert.equal(runLaunchSettings({running:true}), "");
""")

    def test_a_job_has_no_settings_page_or_per_job_switches(self):
        """Those two modes are chosen on New job; the job page's Settings section and Home's switches are gone."""
        for gone in ('settings: ["Settings", "i-settings"]', "function jobSettingsHtml(", "async function changeJobSwitch(", "function computersHtml(",
                     "Edit job settings", "data-job-yolo=", "data-job-free=", "function runCardJob("):
            self.assertNotIn(gone, APP)
        self.assertIn('"Job settings…", act("job_settings"', APP, "the menu keeps the feature, models and computers dialog")
        route = APP[APP.index("function resolveRoute()"):][:900]
        self.assertIn("Object.hasOwn(JOB_SECTIONS", route)

    def test_an_old_settings_link_opens_the_job_page(self):
        import json  # an old #/jobs/<id>/settings link goes through the real route table
        script = APP[APP.index("function parseHash()"):APP.index("function resolveRoute()")]
        route = APP[APP.index("function resolveRoute()"):APP.index("  if (parts[0] === \"runs\" && parts[1])")]
        out = subprocess.run(["node", "-e", """
const JOB_SECTIONS = """ + APP[APP.index("const JOB_SECTIONS = ") + len("const JOB_SECTIONS = "):APP.index("};", APP.index("const JOB_SECTIONS = ")) + 1] + """;
globalThis.location = {hash: "#/jobs/j1/settings"};
""" + script + route + """  return null; }
console.log(JSON.stringify([resolveRoute(), (location.hash = "#/jobs/j1/history", resolveRoute())]));
"""], capture_output=True, text=True, timeout=15)
        self.assertEqual(out.returncode, 0, out.stderr)
        old, history = json.loads(out.stdout)
        self.assertEqual((old["page"], old["args"]), ("job", ["j1"]))
        self.assertEqual(history["args"], ["j1", "history"])


if __name__ == "__main__":
    unittest.main()
