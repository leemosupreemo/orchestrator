"""The job page says whether the job is in YOLO mode and lets the owner change it (POST jobs/<id>/yolo)."""
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")


class JobYoloSwitchTests(unittest.TestCase):
    def run_js(self, test):
        source = APP[APP.index("function jobSettingsHtml("):APP.index("function wireKeychainUnlock(")]
        source += APP[APP.index("function selectedMode("):APP.index("function runDiskSpaceHtml(")]
        source += APP[APP.index("async function applyExistingYolo("):APP.index("// Home's title:", APP.index("async function freeAll("))]
        script = """
const assert = require("node:assert/strict");
require(process.cwd() + "/orchestrator/web/static/html.js");
const esc = String, state = {project:{yolo:true, free_only:true}, jobs:[]}, runStatus = {};
const toast = () => {}, refreshState = async () => {};
""" + source + "(async () => {" + test + "})().catch(e=>{ console.error(e); process.exit(1); });"
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_new_job_composer_has_one_named_switch_for_each_mode(self):
        modes = APP[APP.index("          showModeToggles: false,\n          modeSettings:"):APP.index("          canAddContext: true,", APP.index("          modeSettings:"))]
        self.run_js("""
require(process.cwd() + "/orchestrator/web/static/create-composer.js");
const initialYolo = false, projectYolo = true, initialFree = true, projectFreeOnly = true;
const html = CreateComposer.renderHeroShell({""" + modes + r"""});
assert.equal((html.match(/name="yolo"/g)||[]).length,1);
assert.equal((html.match(/name="free"/g)||[]).length,1);
assert.match(html, /role="switch" name="yolo" data-saved="false">/);
assert.match(html, /role="switch" name="free" data-saved="true" checked disabled/);
assert.doesNotMatch(html, /These choices apply|YOLO continues through routine reviews/);
assert.ok(html.indexOf("name=\"free\"") < html.indexOf("</form>"));
""")

    def test_project_limits_and_overrides(self):
        self.run_js("""
const job = {id:"a", yolo:false};
const html = jobSettingsHtml(job);
assert.match(html, /data-job-yolo="a" data-saved="false">/);
assert.match(html, /data-job-free="a" data-saved="true" checked disabled/);
assert.match(html, /Required by this project/);
state.project.free_only = false;
assert.equal((jobSettingsHtml(job,{why:"Read only"}).match(/ disabled/g)||[]).length,2);
assert.match(jobSettingsHtml(job,{busy:true}), /Change after this run finishes/);
assert.doesNotMatch(jobSettingsHtml(job), / disabled/);
assert.equal(selectedMode({checked:true}),true);
assert.equal(selectedMode({checked:false}),false);
""")

    def test_change_saves_and_failed_change_restores_the_saved_selection(self):
        self.run_js("""
const calls = [];
globalThis.api = async (url,{body}) => {calls.push([url,body]); return {}};
const input = {checked:true,dataset:{jobYolo:"a",saved:"false"}};
await changeJobSwitch(input);
assert.deepEqual(calls,[["jobs/a/yolo",{on:true}]]);
assert.equal(input.dataset.saved,"true");
input.checked=false;
globalThis.api = async () => {throw Error("failed")};
await changeJobSwitch(input);
assert.equal(input.checked,true);
assert.equal(input.disabled,false);
""")

    def test_run_snapshot_is_independent_of_current_job_and_access(self):
        self.run_js("""
const run = {running:true,launch_settings:{yolo:false,free_only:true}};
const job = {id:"a", yolo:true};
const html = runLaunchSettings(run,job);
assert.match(html,/At launch · YOLO off · Free AI only on/);
assert.ok(html.includes("#/jobs/a/settings"));
assert.doesNotMatch(html, /input|select/);
assert.doesNotMatch(runLaunchSettings({running:true},job), /At launch/);
for (const j of [null,{...job,remote:true},{...job,status:"completed"}]) {
  assert.match(runLaunchSettings(run,j),/At launch/);
  assert.doesNotMatch(runLaunchSettings(run,j),/Edit job/);
}
state.you={role:"member"};
assert.doesNotMatch(runLaunchSettings(run,job),/Edit job/);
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

    def test_the_run_cards_job_survives_a_refresh_that_has_no_job_data(self):
        """The first draw has the job's data; live refreshes call runStatus(run) without it, and the settings link needs the job identity."""
        import json
        start = APP.index("function runCardJob(")
        src = APP[start:APP.index("function jobSettingsHtml(", start)]
        script = src + """
globalThis.state = { jobs: [] };
globalThis.runStatus = { _jobCache: new Map([["job-1", { summary: { id: "job-1", yolo: true } }]]) };
const run = { job: "job-1" };
const out = {
  fresh: runCardJob(run, { summary: { id: "job-1", yolo: false } }),
  cached: runCardJob(run, null),
  listed: (state.jobs = [{ id: "job-1", yolo: false }], runCardJob(run, null)),
  none: (state.jobs = [], runStatus._jobCache.clear(), runCardJob(run, null)),
  noJob: runCardJob({}, null),
};
console.log(JSON.stringify(out));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual(got["fresh"]["yolo"], False, "the data the page just fetched wins")
        self.assertEqual(got["cached"], {"id": "job-1", "yolo": True}, "a refresh without data keeps the job from the first draw")
        self.assertEqual(got["listed"], {"id": "job-1", "yolo": False}, "the job list is fresher than the first draw")
        self.assertIsNone(got["none"])
        self.assertIsNone(got["noJob"])
        self.assertIn("runCardJob(r, jobData)", APP)
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("runStatus._jobCache?.get(id)?.summary", handler, "a toggle must not be undone by the next refresh")

if __name__ == "__main__":
    unittest.main()
