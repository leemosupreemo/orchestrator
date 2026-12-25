"""A New job request is kept until its job exists, so planning that dies (a restart, no model with usage left) doesn't
take what was asked along with it: Home offers to start it again exactly as asked (orchestrator/pending_requests.py)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import pending_requests

PACKAGE = Path(__file__).resolve().parents[1] / "orchestrator"
STATIC = PACKAGE / "web" / "static"
NOW = 1_800_000_000.0


class PendingRequestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_request_is_kept_as_asked_until_its_job_exists(self):
        params = {"type": "feature", "summary": "Complete Albion zones", "yolo": True, "no_dispatch": False, "branch_mode": "current",
                  "_linked": [{"x": 1}], "allow_duplicate": True}
        pending_requests.save(self.runtime, "20261130-144933-135e5b", params, "New job", now=NOW)
        record = pending_requests.get(self.runtime, "20261130-144933-135e5b")
        self.assertEqual(record["params"], {"type": "feature", "summary": "Complete Albion zones", "yolo": True,
                                            "no_dispatch": False, "branch_mode": "current"})   # the server's own keys left out
        self.assertEqual(pending_requests.unfinished(self.runtime, {"20261130-144933-135e5b"}, now=NOW), [])   # still planning
        [left] = pending_requests.unfinished(self.runtime, set(), now=NOW)                    # its run died
        self.assertEqual((left["summary"], left["type"], left["yolo"], left["start"]), ("Complete Albion zones", "feature", True, True))
        pending_requests.done(self.runtime, "20261130-144933-135e5b")                         # the job was made
        self.assertEqual(pending_requests.unfinished(self.runtime, set(), now=NOW), [])

    def test_retry_preserves_lineage_without_keeping_private_parameters(self):
        pending_requests.save(self.runtime, "r1", {"summary": "example", "files": ["private"]})
        pending_requests.save(self.runtime, "r2", {"_retry_root": "r1", "summary": "example"})
        pending_requests.archive_attempt(self.runtime, "r1", "failed")
        [retry] = pending_requests.unfinished(self.runtime, set())
        [receipt] = pending_requests.history(self.runtime)
        self.assertEqual(retry["request_id"], receipt["id"])
        self.assertNotIn("private", str(receipt))
        pending_requests.done(self.runtime, "r2")
        self.assertFalse(pending_requests.unfinished(self.runtime, set()))
        self.assertEqual(pending_requests.history(self.runtime), [receipt])

    def test_pending_request_checks_scope_lineage_and_full_launch_options(self):
        folder = self.runtime / "jobs"
        folder.mkdir()
        (folder / "existing.json").write_text(json.dumps({"title":"Snake engine", "feature":"engine", "planning_request_id":"old"}))
        pending_requests.save(self.runtime, "a", {"summary":"Build Snake", "type":"freestyle", "yolo":True, "feature":"engine"})
        pending_requests.save(self.runtime, "b", {"summary":"Build Snake", "type":"freestyle", "yolo":True, "feature":"engine"})
        pending_requests.save(self.runtime, "different", {"summary":"Build Snake", "type":"freestyle", "yolo":False, "feature":"engine"})
        pending_requests.save(self.runtime, "independent", {"summary":"Build leaderboard", "feature":"scores"})
        pending_requests.save(self.runtime, "old", {"summary":"Snake engine", "feature":"engine"})
        records = {r["id"]:r for r in pending_requests.unfinished(self.runtime, set())}
        self.assertEqual(records["a"]["candidate_job_ids"], ["existing"])
        self.assertEqual(records["a"]["fingerprint"], records["b"]["fingerprint"])
        self.assertNotEqual(records["a"]["fingerprint"], records["different"]["fingerprint"])
        self.assertEqual(records["independent"]["candidate_job_ids"], [])
        self.assertTrue(records["old"]["represented"])
        self.assertFalse(records["a"]["represented"])

    def test_old_requests_are_dropped_and_odd_ids_refused(self):
        pending_requests.save(self.runtime, "old", {"summary": "x"}, now=NOW - (pending_requests.KEEP_DAYS + 1) * 86400)
        self.assertEqual(pending_requests.unfinished(self.runtime, set(), now=NOW), [])
        self.assertFalse((self.runtime / pending_requests.FOLDER / "old.json").exists())
        pending_requests.save(self.runtime, "../escape", {"summary": "x"})
        self.assertIsNone(pending_requests.get(self.runtime, "../escape"))
        self.assertFalse((self.runtime / "escape.json").exists())


class WiringTests(unittest.TestCase):
    def test_the_server_keeps_the_request_and_clears_it_when_the_job_exists(self):
        from orchestrator.web import server
        import inspect
        launch = inspect.getsource(server.UIHandler._launch_run)
        self.assertIn('request = dict(params) if key == "new_job" else None', launch)
        self.assertIn("pending_requests.save(runtime_dir(root), session.id, request, title)", launch)
        self.assertIn("pending_requests.done(runtime_dir(root), session.id)", inspect.getsource(server.UIHandler._watch_for_created_job))

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_home_offers_one_resume_action_for_each_unfinished_plan(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1] + '/html.js');
require(process.argv[1] + '/home-status.js');
const filters = {needs_you: ['', () => false], working: ['', () => false]};
const requests = [{id: 'r1', summary: 'Complete Albion zones', type: 'feature', yolo: true, start: true, at: 2},
  {id: 'r2', summary: 'Check NPC placement', error: 'Architect review failed: invalid status', at: 1, fingerprint: 'x'}];
const home = HomeStatus.derive([], [], [], {requests}, null, filters);
assert.equal(HomeStatus.render(home), '');   // a request is a row of its own, not a notice above other jobs
const rows = (options) => home.recovery.map(r => HomeStatus.planningRow(r, options)).join('');
const html = rows();
assert(html.includes('Planning couldn') && html.includes('Your request is saved.'));
assert(html.includes('data-unfinished-plan="r1" data-op="restart">Retry planning</button>'));
assert(html.includes('data-unfinished-plan="r2" data-op="restart">Retry planning</button>'));
assert(!html.includes('Architect review failed'));
assert(HomeStatus.planningDetails(home.recovery.find(r => r.id === 'r2')).includes('Architect review failed: invalid status'));
assert.equal(HomeStatus.render(HomeStatus.derive([], [], [], {requests: []}, null, filters)), '');
assert(!rows({canAct: false}).includes('data-op="restart"'));
"""
        subprocess.run(["node", "-e", script, str(STATIC)], check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_ambiguous_planning_requires_an_explicit_decision(self):
        script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const calls=[], ok={disabled:false}, body={querySelectorAll:()=>[]};
let choice=null, dialogCalls=0;
const ctx={esc:String,$:s=>s==='#dialog-ok'?ok:body,
 formDialog:async(title,html,label)=>{dialogCalls++;assert(html.includes('Snake engine'));assert.equal(label,'Retry separately');return choice;},
 api:async(path,opts)=>{calls.push([path,opts.body]);return path.endsWith('/restart')?{run:{id:'new-run'}}:{};},
 location:{hash:''},toast:()=>{},route:async()=>{}};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('async function actOnPlanningRequest('),src.indexOf('async function reviewHomePlans(')),ctx);
const request={id:'newest',summary:'Build Snake',needsReview:true,candidates:[{id:'snake',title:'Snake engine'}],attempts:[{id:'newest'},{id:'earlier'}]};
(async()=>{
 await ctx.actOnPlanningRequest(request,'review',()=>true);
 assert.equal(dialogCalls,1);assert.equal(calls.length,0);
 choice={};
 await ctx.actOnPlanningRequest(request,'review',()=>true);
 assert.equal(calls[0][0],'new-job/unfinished/newest/restart');
 assert.equal(calls[0][1].reviewed,true);
 assert.equal(calls.length,1);   // the server settles the earlier attempts with it
 assert.equal(ctx.location.hash,'#/runs/new-run');
 calls.length=0;choice={skip:true};
 await ctx.actOnPlanningRequest(request,'review',()=>true);
 assert.deepEqual(calls.map(c=>c[0]),['new-job/unfinished/newest/dismiss']);
})().catch(error=>{console.error(error);process.exit(1)});
"""
        subprocess.run(["node", "-e", script, str(STATIC / "app.js")], check=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
