"""Finishing a job has one gate, whoever asks; the job menu holds only secondary actions; and Job settings saves everything that controls
how a job runs, checked by the server."""
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from orchestrator import machine_fit, product_sync
from orchestrator.web import server as ui
from tests.test_web_ui import ServerTestCase, UI_HEADERS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import dev_console  # noqa: E402
import job_actions  # noqa: E402

APP = ROOT / "orchestrator" / "web" / "static" / "app.js"
GAP = ["Outcome R-1 is unverified."]


class CompletionGateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.jobs = Path(tmp.name) / "jobs"
        self.archive = self.jobs / "archive"
        self.archive.mkdir(parents=True)
        self.path = self.jobs / "j1.json"
        self.path.write_text(json.dumps({"job_id": "j1", "title": "Gate", "status": "human-needed", "issue_number": 27}))
        self.gaps, self.ran = list(GAP), []

        def run(cmd, **_):
            self.ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        for patch in (mock.patch.object(dev_console, "ARCHIVE_DIR", self.archive), mock.patch("orchestrator.acceptance.missing_completion_evidence", lambda *a, **k: self.gaps),
                      mock.patch.object(job_actions, "_current_git_head", return_value="c1"), mock.patch.object(job_actions.quality_gate, "completion_blocked", return_value=False),
                      mock.patch.object(job_actions.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(job_actions.subprocess, "run", side_effect=run)):
            patch.start()
            self.addCleanup(patch.stop)

    def quiet(self, fn, *args, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            result = fn(*args, **kwargs)
        return result, out.getvalue()

    def closed(self):
        return [cmd[-1] for cmd in self.ran if cmd[:3] == ["gh", "issue", "close"]]

    def test_unverified_work_is_not_completed_and_its_issue_stays_open(self):
        before = self.path.read_text()
        for finish in (job_actions.complete, job_actions.merge):
            code, said = self.quiet(finish, self.path)
            self.assertEqual((code, self.path.read_text(), self.closed()), (1, before, []))
            self.assertIn(GAP[0], said)

    def test_verified_work_is_completed_and_closes_its_issue(self):
        self.gaps = []
        self.assertEqual(self.quiet(job_actions.complete, self.path)[0], 0)
        self.assertEqual((json.loads((self.archive / "j1.json").read_text())["status"], self.closed()), ("completed", ["completed"]))

    def test_an_issue_closed_on_github_does_not_finish_its_job(self):
        with mock.patch.object(dev_console, "list_jobs", side_effect=lambda: [job_actions.load_job(self.path)]), \
             mock.patch.object(dev_console.subprocess, "check_output", return_value=b'[{"number": 27}]'):
            _, said = self.quiet(dev_console.handle_cleanup_closed, silent=True)
            self.assertTrue(self.path.exists())
            self.assertIn("isn't finished", said)
            self.gaps = []
            self.quiet(dev_console.handle_cleanup_closed, silent=True)
        self.assertEqual(json.loads((self.archive / "j1.json").read_text())["status"], "completed")

    def test_an_abandoned_job_is_never_completed_and_can_be_restored(self):
        self.assertEqual(self.quiet(job_actions.abandon, self.path)[0], 0)
        job = json.loads((self.archive / "j1.json").read_text())
        self.assertEqual((job["status"], job["restore_status"], self.closed()), ("archived", "human-needed", ["not planned"]))
        self.assertNotIn("completed_at", job)
        self.assertEqual(ui.job_state(job, archived=True)["label"], "Abandoned")
        self.assertEqual(ui.job_state({**job, "restore_status": "review-needed"}, archived=True)["label"], "Archived")


class SettingsTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.path = ui.jobs_dir(self.root) / "j-set.json"
        ui.write_json_file(self.path, {"job_id": "j-set", "status": "planned", "allowed_machines": ["local"]})
        for patch in (mock.patch.object(product_sync, "computer_name", return_value="Pro"),
                      mock.patch.object(machine_fit, "_others", return_value=[{"name": "Air", "online": True}, {"name": "Mini"}])):
            patch.start()
            self.addCleanup(patch.stop)

    def save(self, body, status=200):
        res, data = self.request("POST", "/api/jobs/j-set/settings", body=body, headers=UI_HEADERS)
        self.assertEqual(res.status, status, data)
        return ui.read_json_file(self.path)

    def test_everything_is_saved_together_or_not_at_all(self):
        job = self.save({"yolo": True, "reviewer": "m1", "computers": ["Pro", "Air"]})
        self.assertEqual((job["yolo"], job["is_yolo"], job["reviewer"]), (True, True, "m1"))
        before = self.path.read_text()
        self.save({"yolo": False, "computers": ["Somebody else's"]}, status=400)
        self.save({"yolo": False, "feature": "nope"}, status=404)
        self.assertEqual(self.path.read_text(), before)

    def test_the_computers_chosen_are_the_ones_that_may_take_the_job(self):
        job = self.save({"computers": ["Air"]})
        self.assertEqual([machine_fit.may_run_on(job, n) for n in ("Air", "Pro", "Mini")], [True, True, False])  # the one that has it always may
        _, shown = self.request("GET", "/api/jobs/j-set/settings")
        self.assertEqual([c.get("online") for c in shown["computers"]], [None, True, None])
        with mock.patch.object(ui, "project_free_only", return_value=True):
            _, locked = self.request("GET", "/api/jobs/j-set/settings")
            self.assertTrue(locked["project_free_only"] and locked["free_only"])
        self.assertEqual([(c["name"], c["allowed"]) for c in shown["computers"]], [("Pro", True), ("Air", True), ("Mini", False)])
        self.assertFalse(machine_fit.may_run_on(self.save({"computers": []}), "Air"))
        job = self.save({"computers": ["Pro", "Air", "Mini"]})
        self.assertTrue(machine_fit.may_run_on(job, "A new one"))

    def test_a_job_whose_computers_nobody_chose_may_move(self):
        self.assertTrue(machine_fit.may_run_on({"allowed_machines": ["local"]}, "Air"))  # what every new job is saved with
        self.assertFalse(machine_fit.may_run_on({"allowed_machines": ["local", "Mini"]}, "Air"))

    def test_not_while_it_runs_or_once_it_is_finished_and_only_by_an_owner(self):
        with mock.patch.object(self.server.sessions, "running_job_ids", return_value={"j-set"}):
            self.save({"yolo": True}, status=409)
        with mock.patch.object(ui.UIHandler, "_is_owner", return_value=False):
            self.save({"yolo": True}, status=403)
            res, _ = self.request("POST", "/api/jobs/j-set/models", body={"planner": "m1"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 403)
        ui.write_json_file(self.path, {"job_id": "j-set", "status": "completed"})
        self.save({"yolo": True}, status=409)

    def test_closing_the_issue_is_no_longer_a_way_to_complete_a_job(self):
        res, _ = self.request("POST", "/api/jobs/j-set/close_issue", body={}, headers=UI_HEADERS)
        self.assertEqual((res.status, ui.read_json_file(self.path)["status"]), (404, "planned"))

    def test_changing_a_freestyle_jobs_type_label(self):
        res, _ = self.request("POST", "/api/jobs/j-set/kind", body={"kind": "bug"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)  # non-freestyle job rejected
        ui.write_json_file(self.path, {"job_id": "j-set", "status": "planned", "freestyle": True})
        res, body = self.request("POST", "/api/jobs/j-set/kind", body={"kind": "invalid"}, headers=UI_HEADERS)
        self.assertEqual(res.status, 400)
        res, body = self.request("POST", "/api/jobs/j-set/kind", body={"kind": "bug"}, headers=UI_HEADERS)
        self.assertEqual((res.status, body["tag"], body["kind_manual"]), (200, "kind:bug", True))
        self.assertEqual(ui.read_json_file(self.path)["tag"], "kind:bug")
        res, body = self.request("POST", "/api/jobs/j-set/kind", body={"kind": ""}, headers=UI_HEADERS)
        self.assertEqual((res.status, body["tag"], body["kind_manual"]), (200, None, False))
        self.assertNotIn("kind_manual", ui.read_json_file(self.path))
        with mock.patch.object(ui.UIHandler, "_is_owner", return_value=False):
            res, _ = self.request("POST", "/api/jobs/j-set/kind", body={"kind": "design"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 403)


MENU = r"""
const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const esc = String, attrJSON = JSON.stringify, act = (a) => a, state = { you: { role: 'owner' } };
const moreMenu = (items) => items.map((i) => (i === '---' ? i : i[0]));
const start = source.indexOf("function jobHeaderActions("); eval(source.slice(start, source.indexOf("document.addEventListener(", start)));
const menu = (status, more = {}, ctx = {}) => jobHeaderActions({ id: 'j', status, state: {}, issue_number: 27, ...more }, ctx).join(' | ');
const abilities = [{ id: 'a', label: 'Code review', billed: true }];
assert.equal(menu('planned'), 'Revise plan… | Share & export… | --- | Job settings… | --- | Archive | --- | Delete job…');
assert.equal(menu('human-needed', { state: { next: { action: 'revise' } } }), menu('executing'), 'never the status card\'s own next step');
assert.equal(menu('executing', { active_run: true }), 'Share & export…');
assert.equal(menu('review-needed', {}, { hasChanges: true, abilities }), 'Revise plan… | Run tests again | Review changes… | Save as workflow… | Share & export… | --- | Job settings… | --- | Archive | --- | Delete job…');
assert.equal(menu('completed'), 'Save as workflow… | Share & export… | --- | Archive | --- | Delete job…');
assert.equal(menu('completed', { archived: true }), 'Save as workflow… | Share & export… | --- | Reopen');
assert(!menu('planned', {}, { remote: true }).includes('settings'));
assert(menu('planned', { kind: 'Freestyle', tag: 'kind:bug' }).includes('Change type…'));
assert(!menu('planned', { kind: 'Freestyle', tag: 'improve_orchestrator' }).includes('Change type…'));
assert(!menu('planned', { kind: 'Freestyle', epic: 'e1' }).includes('Change type…'));
assert(!menu('planned', { kind: 'Freestyle' }, { remote: true }).includes('Change type…'));
state.you.role = 'member';
assert(!/settings|workflow|Review|Change type/.test(menu('review-needed', { kind: 'Freestyle' }, { hasChanges: true, abilities })));
const link = { label: 'Issue #27', url: 'https://github.com/a/b/issues/27' };
assert(jobLinkChips([link])[0].includes('Issue #27 ↗</a>') && jobLinkChips([link], [{ url: link.url }]).length === 0, 'a link beside the title, once');
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class MenuTests(unittest.TestCase):
    def test_settings_only_posts_changes(self):
        script = r"""
const assert = require('assert');
const src = require('fs').readFileSync(process.argv[1], 'utf8');
const now = {yolo:false, free_only:true, project_free_only:true, planner:'old', builder:'', reviewer:'',
             computers:[{name:'Mac', here:true, allowed:true}]};
let posted, finish, markup;
const api = async (key, opts) => {
  if (opts) { posted = opts.body; return {}; }
  if (key === 'config') return {models:{available:[{id:'old', free:false}]}};
  return key === 'features' ? {features:[]} : now;
};
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
const esc = String, toast = ()=>{}, route = ()=>{}, refreshState = ()=>{};
const fields = {free_only:{type:'checkbox', checked:true, disabled:true}, yolo:{type:'checkbox', checked:false},
                planner:{}, builder:{}, reviewer:{}};
const ok = {}, reset = {addEventListener(_, fn){this.click = fn;}}, warning = {};
const box = {
  addEventListener(_, fn){this.change = fn;},
  querySelector(key){
    if (key.startsWith('[name=')) return fields[key.split('"')[1]];
    if (key === '[data-reset-models]') return reset;
    return key === '[data-start-warning]' ? warning : {};
  }
};
const $ = key => key === '#dialog-ok' ? ok : box;
const formDialog = (_, html) => {markup = html; return new Promise(resolve => finish = resolve);};
const start = src.indexOf('  async job_settings(');
const action = eval('({' + src.slice(start, src.indexOf('  // The AI tools', start)) + '})');
(async () => {
  const pending = action.job_settings({job:'test'});
  await new Promise(setImmediate);
  assert(!markup.includes('Computers') && !markup.includes('Organization'));
  assert(ok.disabled && fields.planner.value === 'old');
  const toggle = checked => { fields.yolo.checked = checked; box.change({target:{name:'yolo'}}); };
  toggle(true);
  assert(!ok.disabled && !warning.hidden);
  toggle(false);
  assert(ok.disabled && warning.hidden);
  reset.click();
  assert(!ok.disabled && reset.hidden);
  finish({});
  await pending;
  assert.deepStrictEqual(posted, {planner:''});
})();
"""
        result = subprocess.run(["node", "-e", script, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_each_stage_offers_only_its_secondary_actions(self):
        result = subprocess.run(["node", "-e", MENU, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
