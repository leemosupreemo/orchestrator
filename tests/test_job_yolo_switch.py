"""YOLO and Free AI only are set on Home and on New job. A job page has no Settings page of its own, and a run only reports what it launched with."""
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")


class JobYoloSwitchTests(unittest.TestCase):
    def run_js(self, test):
        source = APP[APP.index("function executionSelect("):APP.index("function wireKeychainUnlock(")]
        source += APP[APP.index("function selectedMode("):APP.index("function runDiskSpaceHtml(")]
        source += APP[APP.index("async function applyExistingYolo("):APP.index("// Home's title:", APP.index("async function freeAll("))]
        script = """
const assert = require("node:assert/strict");
const esc = String, state = {project:{yolo:true, free_only:true}, jobs:[]}, runStatus = {};
const toast = () => {}, refreshState = async () => {};
""" + source + "(async () => {" + test + "})().catch(e=>{ console.error(e); process.exit(1); });"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_job_composer_has_one_named_select_for_each_mode(self):
        modes = APP[APP.index("          showModeToggles: false,\n          modeSettings:"):APP.index("          canAddContext: true,", APP.index("          modeSettings:"))]
        self.run_js("""
require(process.cwd() + "/orchestrator/web/static/create-composer.js");
const initialYolo = false, projectYolo = true, initialFree = true, projectFreeOnly = true;
const html = CreateComposer.renderHeroShell({""" + modes + r"""});
assert.equal((html.match(/name="yolo"/g)||[]).length,1);
assert.equal((html.match(/name="free"/g)||[]).length,1);
assert.match(html, /select name="yolo" data-default="on" data-saved="off">/);
assert.match(html, /select name="free" data-default="on" data-saved="default" disabled>/);
assert.ok(html.indexOf("name=\"free\"") < html.indexOf("</form>"));
""")

    def test_a_mode_select_follows_the_project_default_and_its_limit(self):
        self.run_js("""
const html = executionSelect("Free AI only", 'name="free"', true, true, "Required by this project.");
assert.match(html, /data-default="on" data-saved="default" disabled>/);
assert.match(html, /Required by this project/);
assert.doesNotMatch(executionSelect("YOLO", 'name="yolo"', false, true), / disabled/);
assert.equal(selectedMode({value:"default", dataset:{default:"on"}}),true);
assert.equal(selectedMode({value:"off", dataset:{default:"on"}}),false);
""")

    def test_a_run_only_reports_what_it_launched_with(self):
        self.run_js("""
const run = {running:true,launch_settings:{yolo:false,free_only:true}};
const html = runLaunchSettings(run);
assert.match(html,/At launch · YOLO off · Free AI only on/);
assert.doesNotMatch(html, /input|select|<a /);
assert.equal(runLaunchSettings({running:true}), "");
""")

    def test_home_failed_saves_restore_switches_and_never_apply_to_jobs(self):
        self.run_js("""
const apply = {hidden:false}, calls = [];
globalThis.$ = () => apply;
globalThis.api = async (url, opts) => { calls.push([url,opts.body]); throw Error("offline"); };
for (const save of [yoloAll, freeAll]) {
  const input = {checked:false, setAttribute(k,v){this[k]=v}, removeAttribute(k){delete this[k]}};
  await save(input);
  assert.equal(input.checked,true);
  assert.equal(input.disabled,false);
  assert.equal(input["aria-busy"],undefined);
}
assert.deepEqual(calls,[["config/yolo-default",{enabled:false}],["config/free-only",{enabled:false}]]);
assert.deepEqual(state.project,{yolo:true,free_only:true});
assert.equal(apply.hidden,false);
""")

    def test_blocked_preview_explains_why_without_sending_a_mutation(self):
        self.run_js("""
const calls = [], dialogs = [];
globalThis.api = async url => {
  calls.push(url);
  return {starting:[],switching:[],won_start:[{title:"Build",why:"Needs a license"}]};
};
globalThis.formDialog = async (...args) => { dialogs.push(args); return {}; };
await applyExistingYolo();
assert.deepEqual(calls,["jobs/yolo-preview"]);
assert.equal(dialogs[0][0],"No eligible jobs");
assert.match(dialogs[0][1],/Build · Needs a license/);
assert.equal(dialogs[0][2],"Close");
""")

    def test_bulk_apply_requires_confirmation_and_only_sends_previewed_eligible_ids(self):
        self.run_js("""
const calls = [];
globalThis.api = async (url,opts) => {
  if(url==="jobs/yolo-preview") return {starting:[{id:"a"}], switching:[{id:"b"}],won_start:[{id:"c"}]};
  calls.push(opts.body);
  return {started:[],switched:[]};
};
globalThis.formDialog = async () => null;
await applyExistingYolo();
assert.deepEqual(calls,[]);
globalThis.formDialog = async () => ({});
await applyExistingYolo();
assert.deepEqual(calls,[{on:true,ids:["a","b"],starting:["a"]}]);
""")

    def test_a_job_has_no_settings_page_or_per_job_switches(self):
        """Those two modes are chosen on Home (project default) and on New job; the job page's Settings section is gone."""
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
