"""Source-backed Home status, cached suggestions and prefilled job links."""
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import home_status
from tests.test_web_ui import ServerTestCase, UI_HEADERS

STATIC = Path(__file__).resolve().parents[1] / 'orchestrator/web/static'


class SuggestionTests(unittest.TestCase):
    def test_revision_ignores_job_order_and_tracks_requirements_and_job_progress(self):
        jobs = [{'id': 'a', 'status': 'planned', 'updated': '1'}, {'id': 'b', 'status': 'completed', 'updated': '2'}]
        first = home_status.revision('A snake game', jobs)
        self.assertEqual(first, home_status.revision('A snake game', jobs[::-1]))
        self.assertNotEqual(first, home_status.revision('A chess game', jobs))
        self.assertNotEqual(first, home_status.revision('A snake game', [dict(jobs[0], status='completed'), jobs[1]]))

    def test_three_fallbacks_are_available_before_a_model_answers(self):
        with tempfile.TemporaryDirectory() as d:
            result = home_status.view(Path(d), '', [])
            self.assertTrue(result['stale'])
            self.assertEqual(len(result['suggestions']), 3)
            self.assertTrue(all(s['summary'] and s['spec'] for s in result['suggestions']))

    def test_model_result_is_saved_and_reused_until_inputs_change(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            answer = json.dumps({'suggestions': [dict(title=t, summary=t + ' for the snake game', type='feature', spec='Keep the scope small.')
                                                 for t in ('Add a score display', 'Add pause controls', 'Add game over')]})
            result = home_status.generate(root, 'A snake game', [], lambda _: answer)
            self.assertEqual(result['source'], 'ai')
            self.assertFalse(result['stale'])
            self.assertEqual(home_status.view(root, 'A snake game', []), result)
            self.assertTrue(home_status.view(root, 'New requirements', [])['stale'])
            self.assertEqual(result['suggestions'][0]['title'], 'Add a score display')

    def test_bad_model_results_and_offline_models_keep_three_suggestions_without_retrying(self):
        def offline(_):
            raise RuntimeError('private provider diagnostic')
        for ask in (offline, lambda _: 'not json', lambda _: '{"suggestions": []}',
                    lambda _: json.dumps({'suggestions': [{'title': 'same', 'summary': 'same', 'spec': 'same', 'type': 'feature'}] * 3})):
            with self.subTest(ask=ask), tempfile.TemporaryDirectory() as d:
                result = home_status.generate(Path(d), 'A snake game', [], ask)
                self.assertEqual(len(result['suggestions']), 3)
                self.assertFalse(result['stale'])
                self.assertEqual(result['source'], 'project')
                self.assertNotIn('private provider diagnostic', json.dumps(result))

    def test_full_disk_keeps_suggestions_in_memory_without_repeating_the_model_call(self):
        with tempfile.TemporaryDirectory() as d:
            with patch('orchestrator.home_status.os.replace', side_effect=OSError('No space left on device')):
                calls = []
                def offline(prompt):
                    calls.append(prompt)
                    raise RuntimeError('offline')
                first = home_status.generate(Path(d), 'A game', [], offline)
                second = home_status.generate(Path(d), 'A game', [], offline)
            self.assertEqual(first, second)
            self.assertFalse(second['stale'])
            self.assertEqual(len(calls), 1)

    def test_unknown_job_types_cannot_be_returned_by_the_model(self):
        with self.assertRaises(ValueError):
            home_status.parse_reply(json.dumps({'suggestions': [dict(title=str(i), summary=str(i), spec='x', type='shell') for i in range(3)]}))


class HomeStatusApiTests(ServerTestCase):
    def test_get_returns_suggestions_without_calling_a_model(self):
        with patch('orchestrator.web.server.UIHandler._model_call', side_effect=AssertionError('GET invoked a model')):
            res, result = self.request('GET', '/api/home-status')
        self.assertEqual(res.status, 200)
        self.assertEqual(len(result['suggestions']), 3)

    def test_generation_reuses_the_cache_instead_of_spending_again_on_reload(self):
        with patch('orchestrator.web.server.UIHandler._model_call', side_effect=RuntimeError('offline')) as ask:
            res, result = self.request('POST', '/api/home-status/suggestions', body={}, headers=UI_HEADERS)
            self.assertEqual(res.status, 202)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                _, view = self.request('GET', '/api/home-status')
                if not view['stale']:
                    break
                time.sleep(.02)
            self.assertFalse(view['stale'])
            _, again = self.request('POST', '/api/home-status/suggestions', body={}, headers=UI_HEADERS)
            self.assertIsNone(again['task'])
            self.assertEqual(ask.call_count, 1)

    def test_member_cannot_trigger_model_generation(self):
        from tests.test_web_ui import SignInTests
        token = SignInTests.sign_in(self, source="settings")
        with patch('orchestrator.web.server.UIHandler._model_call', side_effect=AssertionError('member invoked model')):
            res, _ = SignInTests.as_user(self, token, 'POST', '/api/home-status/suggestions', body={},
                                        sources={'tester@example.com': 'settings'})
        self.assertEqual(res.status, 403)

    def test_concurrent_page_visits_share_one_background_call(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        def answer(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise RuntimeError('offline')
        with patch('orchestrator.web.server.UIHandler._model_call', side_effect=answer) as ask:
            try:
                _, first = self.request('POST', '/api/home-status/suggestions', body={}, headers=UI_HEADERS)
                self.assertTrue(entered.wait(2))
                _, second = self.request('POST', '/api/home-status/suggestions', body={}, headers=UI_HEADERS)
                self.assertEqual(first['task'], second['task'])
                self.assertEqual(ask.call_count, 1)
            finally:
                release.set()
                for _ in range(100):
                    if self.server.tasks.get(first['task'])['status'] != 'running':
                        break
                    time.sleep(.02)

    def test_late_edits_in_long_requirements_invalidate_suggestions(self):
        from orchestrator import prd
        path = self.root / prd.PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Product requirements\n\n## Core features\n" + "A" * 6000 + " old requirement\n")
        _, first = self.request('GET', '/api/home-status')
        shared = prd.document_path(self.root)
        shared.write_text(shared.read_text().replace('old requirement', 'new requirement'))
        _, second = self.request('GET', '/api/home-status')
        self.assertNotEqual(first['revision'], second['revision'])

    def test_unauthenticated_request_is_denied(self):
        res, _ = self.request('POST', '/api/home-status/suggestions', body={}, headers=UI_HEADERS, auth=False)
        self.assertEqual(res.status, 401)

    def test_archived_jobs_endpoint_includes_updated_timestamp_and_archived_flag(self):
        from orchestrator.web import server as ui
        archive_dir = ui.jobs_dir(self.root) / 'archive'
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / '20261127-feature-20.json').write_text(json.dumps({
            'job_id': '20261127-feature-20',
            'title': 'Vegetation pass',
            'status': 'completed',
            'completed_at': '2026-11-27T21:03:06',
        }))
        (archive_dir / '20261126-slice-backlog.json').write_text(json.dumps({
            'job_id': '20261126-slice-backlog',
            'title': 'Deferred slice',
            'type': 'epic',
            'status': 'archived',
            'restore_status': 'backlog',
            'updated_at': '2026-11-26T13:51:04',
            'archived_at': 1795824416.0,
        }))
        res, data = self.request('GET', '/api/jobs/archived')
        self.assertEqual(res.status, 200)
        by_id = {j['id']: j for j in data['archived']}
        done_item = by_id['20261127-feature-20']
        self.assertTrue(done_item['archived'])
        self.assertTrue(done_item['has_run'])
        self.assertEqual(done_item['outcome'], 'Completed')
        self.assertGreater(done_item['updated'], 0)
        slice_item = by_id['20261126-slice-backlog']
        self.assertFalse(slice_item['has_run'])
        self.assertEqual(slice_item['outcome'], 'Not started')
        self.assertLess(slice_item['updated'], done_item['updated'])

        # Archived/completed job is directly viewable via GET /api/jobs/<id>
        detail_res, detail = self.request('GET', '/api/jobs/20261127-feature-20')
        self.assertEqual(detail_res.status, 200)
        self.assertTrue(detail['summary']['archived'])
        self.assertEqual(detail['summary']['state']['label'], 'Completed')
        self.assertIsNone(detail['summary']['state']['next'])

    def test_a_restore_or_sync_does_not_make_old_work_the_newest(self):
        from orchestrator.web import server as ui
        archive_dir = ui.jobs_dir(self.root) / 'archive'
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / '20261127-feature-20.json').write_text(json.dumps({
            'job_id': '20261127-feature-20', 'status': 'completed', 'completed_at': '2026-11-27T21:03:06',
        }))
        # Brought back just now, so its file is brand new, but nothing has happened to it since it was made.
        (ui.jobs_dir(self.root) / '20261127-grounding.json').write_text(json.dumps({
            'job_id': '20261127-grounding', 'status': 'completed', 'updated_at': '2026-11-27T15:40:30',
            'restored_at': 1795917345.0,
        }))
        _, active = self.request('GET', '/api/jobs')
        _, archived = self.request('GET', '/api/jobs/archived')
        restored = next(j for j in active['jobs'] if j['id'] == '20261127-grounding')
        done = next(j for j in archived['archived'] if j['id'] == '20261127-feature-20')
        self.assertLess(restored['worked'], done['updated'])
        self.assertGreater(restored['updated'], restored['worked'])  # "Last modified" still follows the file


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class HomeStatusRenderTests(unittest.TestCase):
    def test_a_question_state_is_named_for_what_it_means_wherever_it_is(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/home-status.js');
const asked = () => ({label: 'Question for you', next: {action: 'answer'}});
const data = HomeStatus.reword({jobs: [{title: 'Question for you', state: asked()}, {state: {label: 'Paused by you'}}], inbox: [asked()], none: null});
assert.deepEqual([data.jobs[0].state.label, data.inbox[0].label, data.jobs[1].state.label], ['Paused: needs answer', 'Paused: needs answer', 'Paused by you']);
assert.equal(data.jobs[0].title, 'Question for you', 'only a state, never what someone wrote');
assert.deepEqual([HomeStatus.reword(null), HomeStatus.reword('x')], [null, 'x']);
"""
        subprocess.run(["node", "-e", script, str(STATIC)], check=True, timeout=10)

    def test_merged_home_state_and_recovery(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/html.js');
require(process.argv[1]+'/home-status.js');
const filters = {needs_you: ['', j => j.state.group === 'needs_you'], working: ['', () => false]};
const derive = (jobs=[], requests=[], runs=[]) => HomeStatus.derive(jobs, [], runs, {requests}, {sections:[{filled:false}]}, filters);
const remote = {id:'machine', name:'<Mac>', online:false};
const jobs = [1,2,3].map(id => ({id,title:'Plan '+id,remote_machine:remote,
    state:{group:'needs_you',label:'Pending approval'}}));
const home = derive(jobs);
assert(home.hasWork && home.collapsed);
const html = HomeStatus.render(home);
assert(html.includes('3 plans awaiting approval'));
assert(html.includes('id="review-plans"'));
assert(html.includes('Review plans before building begins.'));
assert(html.includes('Approved jobs will start when a suitable computer is available.'));
assert(!html.includes('Check computer'));
assert(!html.includes('View options'));
assert(!html.includes('Plan 1'));
assert.equal(html.split('is offline').length,2);
assert(!html.includes('<Mac>'));
assert(!html.includes('Last reported state'));
assert.equal(HomeStatus.render(derive()),'');
assert(derive([],[],[{action:'new_job'}]).hasWork);
const requests = ['one','two','three'].map((id,at)=>({id,at,summary:'same'}));
assert.equal(derive([],requests).recovery.length,3);   // consolidating and lineage are the server's: Home shows what it is given
assert.equal(HomeStatus.category({state:{label:'Needs review'}}),'other');
assert.equal(HomeStatus.category({status:'designing',state:{next:{action:'approve'}}}),'other');
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_action_center_uses_live_requirements_and_specific_actions(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/html.js');
require(process.argv[1]+'/home-status.js');
const filters = {needs_you: ['', j => j.state.group === 'needs_you'], working: ['', j => j.state.group === 'working']};
const derive = jobs => HomeStatus.derive(jobs, [], [], null, null, filters);
const make = (label, action, extra={}) => ({id:'one',title:'CamelotHills',state:{
  group:'needs_you',label,next:action && {action,label:action},saved:true},...extra});
const license = {id:'license:unity',kind:'license',name:'Unity license',scope:'computer',scope_id:'Mac',status:'missing',action:'check_license',blocker_kind:'license'};
const job = make('Prerequisites needed',null,{dependencies:[license,
  {id:'folder:client',resource_id:'client',name:'Client source',action:'locate_files',status:'missing'},
  {id:'folder:spawn',resource_id:'spawn',name:'Spawn dump',action:'locate_files',status:'missing'},
  {id:'ready',name:'Ready resource',status:'ready'}]});
job.state.blocker_kind='license';
job.state.prerequisites=[{id:'blocker',name:'Unity license'},{id:'client',name:'Client source'}];
let home=derive([job]), row=HomeStatus.row(home,job);
assert.equal(HomeStatus.render(home),'');
assert.equal(row.label,'Needs setup');
assert.equal(row.note,'Unity license, Client source, Spawn dump');
// Duplicate verbose prerequisite strings are cleaned, deduplicated, and capped at 80 chars.
const verbosePrereq = 'No game source, package manifest, or test tooling exists in the repo (verified by repo listing/git files); coverage cannot be measured or improved until the parallel “[Web] Nokia Snake Style game” job lands index.html/package.json. Blocks the measurable-coverage part of R-1';
const dupJob = make('Prerequisite needed', null, {dependencies:[
  {id:'r1',name:verbosePrereq,status:'missing'},
  {id:'r2',name:verbosePrereq + '.',status:'missing'},
]});
const dupRow = HomeStatus.row(derive([dupJob]), dupJob);
assert.equal(dupRow.label, 'Needs setup');
assert.equal(dupRow.note, 'No game source, package manifest, or test tooling exists in the repo');
assert(dupRow.note.length <= 80);
const ultraLong = make('Prerequisite needed', null, {dependencies:[
  {id:'l1',name:'Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma',status:'missing'},
  {id:'l2',name:'Second missing dependency item for this job',status:'missing'},
]});
const longRow = HomeStatus.row(derive([ultraLong]), ultraLong);
assert(longRow.note.endsWith('…'));
assert(longRow.note.length <= 80);
assert(row.action.includes('>Set up</button>'));
assert(row.action.includes('data-action="open-requirements-modal"'));
assert(!HomeStatus.row(home,job,{canAct:false}).action.includes('data-action='));
const remote={...job,remote_machine:{id:'mac',name:'Mac',online:false},synced_at:1};
home=derive([remote]);
assert.equal(HomeStatus.render(home),''); // a single remote job says where it is in its own row
assert(!HomeStatus.row(home,remote).action.includes('data-action='));
for(const [label,action,expected] of [
  ['Paused: needs answer','answer','Answer'], ['Uncovered requirements','revise','revise'],
  ['Pending approval','approve','Review'], ['AI usage limit reached','connect_ai',''],
  ['Low disk space',null,'>Open<'], ['Build failing','debug','Review failure'],
  ['Tests failing','debug','Review failure'], ['Verification incomplete','retry_verification','retry_verification'],
  ['Interrupted','resume','resume'], ['Ready for review','complete','Review changes'],
  ['Ready to merge','merge','Review merge']
]) {
  const j=make(label,action);
  home=derive([j]);
  assert.equal(HomeStatus.render(home),'');
  const actionHtml=HomeStatus.row(home,j).action;
  assert(actionHtml.includes(expected),expected);
}
assert.equal(HomeStatus.render(derive([{id:'r',state:{group:'working',label:'Building'}}])),'');
const sentBack=(over={})=>{const j=make('Plan sent back','revise');Object.assign(j.state,{review_findings:{suggestions:['Add a test','Name the file'],risks:[]}},over);return j;};
for(const [j,note,shows] of [
  [sentBack(),"Plan needs 2 fixes.",'See fixes'],
  [sentBack({review_findings:{suggestions:[],risks:[]}}),"Plan needs fixes.",'See fixes'],
  [sentBack({review_stop:'resource'}),undefined,'data-action="revise"'],          // it only waited for an AI: nothing to read first
]) {
  home=derive([j]);
  const r=HomeStatus.row(home,j);
  assert.equal(r.note,note);
  assert(r.action.includes(shows) && r.action.includes('data-action=')===(shows!=='See fixes'),shows);
}
// The architect stopped between parts: the row says why and what the choice is, and its button is one word.
const summary="Part 1 already implements title screen, game-over, restart, and the score/lives/level HUD — all of Part 3's R-4/R-5 scope (verified in src/ui.ts, src/game.ts, tests…";
const decide=HomeStatus.reword(make('Architect checkpoint',null));
decide.state.reason=summary;
home=derive([decide]);
assert.equal(HomeStatus.row(home,decide).label,'Decision needed');
assert.equal(decide.state.label,'Architect checkpoint');                      // the job page's card goes by it
assert.equal(HomeStatus.row(home,decide).note,"Part 1 already implements title screen, game-over, restart, and the score/lives/level HUD. Revise the plan, or skip this check?");
assert(HomeStatus.row(home,decide).action.includes('>Decide<'));
const viewer=HomeStatus.row(home,decide,{canAct:false});                     // someone who can't decide isn't asked to
assert(viewer.action.includes('>Open<')&&!viewer.note.includes('Revise'));
decide.state.reason='word '.repeat(80);
assert(HomeStatus.row(home,decide).note.split('…')[0].length<90);
decide.state.reason='';
assert.equal(HomeStatus.row(home,decide).note,'Revise the plan, or skip this check?');
// A reason saved before it named the problem says what to do instead.
assert.equal(HomeStatus.reword({yolo_stop_reason:'The task breakdown or proposed tests need review.'}).yolo_stop_reason,'Check its tasks and tests, then approve it or ask for changes.');
const duplicate={...job,id:'two',dependencies:[license],state:{...job.state,prerequisites:[]}};
home=derive([job,duplicate]);
assert.equal(HomeStatus.render(home).match(/data-action="setup-license-modal"/g).length,1);
assert(HomeStatus.row(home,duplicate).action.includes('View requirement'));   // the notice settles it for both; each still has its own way in
const approvals=[make('Pending approval','approve'),{...make('Pending approval','approve'),id:'two'}];
home=derive(approvals);
assert(HomeStatus.render(home).includes('2 plans awaiting approval'));
assert(HomeStatus.row(home,approvals[0]).action.includes('>Review<'));
const failures=Array.from({length:4},(_,i)=>({...make('Tests failing','debug'),id:String(i),status:'failed'}));
assert.equal(HomeStatus.render(derive(failures)),'');
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_single_requirement_and_recovery_links_are_honest(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const dir = process.argv[1];
require(dir+'/html.js');
require(dir+'/home-status.js');
const filters = {needs_you: ['', () => true], working: ['', () => false]};
const render = job => HomeStatus.row(HomeStatus.derive([job], [], [], null, null, filters),job);
const make = (state, dependencies=[]) => ({id:'j1', title:'CamelotHills', dependencies, state:{group:'needs_you',...state}});
const license = {id:'license:unity',kind:'license',key:'unity',name:'Unity license',status:'missing',action:'check_license',reason:'Activate a license.'};
let row = render(make({label:'Blocked',saved:true},[license]));
assert.equal(row.label,'Unity license required');
assert(row.action.includes('data-action="setup-license-modal"'));
const tool = {id:'tool:xcode',kind:'tool',name:'Xcode',status:'missing',action:'install_tool',action_label:'Install Xcode',detected_by:['preflight']};
let html = render(make({label:'Blocked'},[tool])).action;
const target = html.match(/href="([^"]+)"[^>]*>Review setup<\/a>/)?.[1];
assert.equal(target,'#/jobs/j1?dep=tool%3Axcode');
const source = fs.readFileSync(dir+'/app.js','utf8');
const ctx = {esc:Html.escape,URLSearchParams,location:{hash:target},state:{you:{role:'owner'}},
  DEPENDENCY_STATE_LABELS:{},act:()=>'',requirementIcon:()=>'',openResource:()=>true};
vm.createContext(ctx);
const start = source.indexOf('function prerequisitesLeft(');
vm.runInContext(source.slice(start,source.indexOf('\n// Everything the job needs',start)),ctx);
const card = ctx.unifiedDependenciesHtml({dependencies:[tool],references:[],required_resources:[]},
  {environment:{actions:'<button data-setup-env="1">Install Xcode</button>'}}, {jobId:'j1'});
assert(card.html.includes('data-dep-id="tool:xcode" open>'));
for(const label of ['Build failing','Tests failing']) {
  html=render(make({label,tone:'failed',next:{action:'debug',label:'Run fix'}})).action;
  assert(html.includes('href="#/jobs/j1">Review failure</a>'));
}
html=render(make({label:'Run interrupted',primary_cta:'connect_ai',next:{action:'resume',label:'Resume'}})).action;
assert(!html.includes('Review AI options') && !html.includes('<a '));
assert(!html.includes('data-action="resume"'));
const usageDep={id:'usage_limit:usage',kind:'usage_limit',blocker_kind:'usage_limit',name:'AI usage limit reached',status:'missing',action:'check_again'};
const usageRow=render(make({label:'Waiting for an AI',free_ai_exhausted:true,primary_cta:'connect_ai',next:{action:'resume',label:'Resume'}},[usageDep]));
assert.equal(usageRow.label,undefined);
assert(!usageRow.action.includes('Check again'));
assert.equal(usageRow.action, '', 'waiting for an AI has no button');
const capabilityDep={id:'capability:start',kind:'capability',name:'No computer could take the job',status:'missing',action:'start_failed'};
assert(render(make({label:'Blocked'},[capabilityDep])).action.includes('See why'), 'a capability problem is not an AI usage limit');
const genericCheckDep={id:'env:custom',kind:'env',name:'Custom SDK',status:'missing',action:'check_again'};
assert(!render(make({label:'Blocked'},[genericCheckDep])).action.includes('Check again'));
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_only_shared_actions_are_in_one_compact_banner(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/html.js');
require(process.argv[1]+'/home-status.js');
const filters = {needs_you: ['', () => true], working: ['', () => false]};
const make = (id,label,action) => ({id,title:id,state:{group:'needs_you',label,next:action && {action,label:action}}});
const dependency = (name,id) => ({id,kind:'tool',name,scope:'computer',scope_id:'Mac',status:'missing',action:'install_tool'});
const needs = (name,id,n) => Array.from({length:n},(_,i)=>({...make(name+i,'Blocked',null),dependencies:[dependency(name,id)]}));
const jobs = [make('pause','Paused by you','resume'),make('approval1','Pending approval','approve'),make('approval2','Pending approval','approve'),
  make('single failure','Build failing','debug'),...needs('Small blocker','tool:small',2),make('question','Paused: needs answer','answer'),...needs('Large blocker','tool:large',3)];
const home=HomeStatus.derive(jobs,[],[],null,null,filters);
const html=HomeStatus.render(home);
const positions=['Large blocker required','More actions (2)','Small blocker required','2 plans awaiting approval'].map(text=>html.indexOf(text));
assert(positions.every((n,i)=>n>=0 && (!i || n>positions[i-1])),positions);
for(const text of ['single failure','Build failing','Paused by you','Paused: needs answer','approval1','Large blocker0']) assert(!html.includes(text),text);
assert.equal(html.match(/id="home-project-status"/g).length,1);
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_planning_recovery_uses_only_the_servers_reconciliation_and_never_matches_every_job(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/html.js');
require(process.argv[1]+'/home-status.js');
const filters={needs_you:['',()=>false],working:['',()=>false]};
const jobs=[{id:'snake-engine',title:'Snake game engine',feature:'engine',state:{group:'backlog'}},
  {id:'snake-ui',title:'Retro visual design',feature:'ui',remote_machine:{id:'mac',name:'Mac',online:false},state:{group:'backlog'}}];
const requests=[{id:'a',summary:'Build Snake',candidate_job_ids:['snake-engine'],attempts:[{id:'a'},{id:'b'}]},
  {id:'d',summary:'New leaderboard',candidate_job_ids:[]},
  {id:'e',summary:'Gone',candidate_job_ids:['not-loaded']}];
const home=HomeStatus.derive(jobs,[],[],{requests},null,filters);
const by=id=>home.recovery.find(r=>r.id===id);
assert.deepEqual(by('a').candidates.map(j=>j.id),['snake-engine']);   // only what the server named
assert.equal(by('a').attempts.length,2);
assert(by('a').needsReview);
assert.equal(by('d').needsReview,false);                               // nothing relates: an independent retry
assert.deepEqual(by('d').candidates,[]);
assert.deepEqual(by('e').unavailable,['not-loaded']);
assert(by('e').needsReview);
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_what_left_the_card_is_where_it_is_acted_on(self):
        app = (STATIC / 'app.js').read_text()
        job_page = app[app.index('pages.job = async'):]
        self.assertIn('s.state.blocker_kind === "git_lock"', job_page)   # Clear lock, once only on Home
        self.assertIn('data-clear-git-lock>Clear lock</button>', job_page)
        self.assertIn('jiraChip(s),', job_page)
        self.assertIn('<span>Last commit</span>', app)                   # the Git page

    def test_home_has_no_project_wide_execution_switches(self):
        """YOLO and Free AI only are chosen per job (New job), so Home carries no switch, no Update existing jobs and no handlers for them."""
        app = (STATIC / 'app.js').read_text()
        home = app[app.index('pages.home = async'):app.index('if (typeof document !== "undefined") {\n  document.addEventListener("click", async (e) => {')]
        for gone in ('id="yolo-all"', 'id="free-all"', 'execution-settings', 'apply-existing-yolo', 'Update existing jobs'):
            self.assertNotIn(gone, home)
        for gone in ('async function yoloAll(', 'async function freeAll(', 'async function applyExistingYolo('):
            self.assertNotIn(gone, app)

    def test_multiple_states_are_grouped_and_unverified_paused_by_you_is_suppressed(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/sample',name:'DAoC',branch:'main',branches:[],machine_count:1,model_count:1},runs:[],you:{role:'owner'}},pages:{},
 api:async path=>{
   if(path==='jobs')return {jobs:[
     {id:'j-blk',job_id:'j-blk',title:'Blocked job',type:'feature',status:'blocked',updated:100,state:{group:'needs_you',tone:'attention',label:'Blocked',reason:'Waiting for 2 required references'}},
     {id:'j-fail',job_id:'j-fail',title:'Failed job',type:'feature',status:'failed',updated:90,state:{group:'needs_you',tone:'failed',label:'Failed',reason:'Tests failed',next:{action:'debug',label:'Fix'}}},
     {id:'j-pause',job_id:'j-pause',title:'Paused job',type:'feature',status:'planned',updated:80,state:{group:'working',tone:'neutral',label:'Paused by you',reason:'Paused',next:{action:'resume',label:'Resume run'}}},
   ]};
   if(path==='inbox')return {elsewhere:[]};
   if(path==='product')return {sections:[]};
   if(path==='jobs/archived')return {archived:[]};
   return {};
 },
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',
 jobSwipeRow:j=>`<div class="row-item">${j.title}</div>`,productStripHtml:()=>'',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>{const page=await context.pages.home([],new URLSearchParams());console.log(page.html);})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = result.stdout
        self.assertNotIn('id="home-project-status"', html)
        self.assertEqual(html.count('Blocked job'), 1)
        self.assertEqual(html.count('Failed job'), 1)
        self.assertEqual(html.count('Paused job'), 1)
        self.assertNotIn('Review plans', html)

    def test_mixed_dependency_states_and_shared_dependency_resolve_action(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/sample',name:'DAoC',branch:'main',branches:[],machine_count:1,model_count:1},runs:[],you:{role:'owner'}},pages:{},
 api:async path=>{
   if(path==='jobs')return {jobs:[
     {id:'j-unv',job_id:'j-unv',title:'Unverified job',type:'feature',status:'blocked',updated:100,
      dependencies:[{id:'license:unity',kind:'license',key:'unity',name:'Unity license',scope:'computer',scope_id:'MacBook Pro',status:'unverified',action:'check_license',action_label:'Check license'},
                    {id:'external:vpn',kind:'external',key:'vpn',name:'VPN',scope:'project',scope_id:'DAoC',status:'unverified',action:'confirm_prerequisite',action_label:'Confirm'}],
      state:{group:'needs_you',tone:'attention',label:'Blocked',reason:'Blocked'}},
     {id:'j-mix',job_id:'j-mix',title:'Mixed job',type:'feature',status:'blocked',updated:95,
      dependencies:[{id:'license:unity',kind:'license',key:'unity',name:'Unity license',scope:'computer',scope_id:'MacBook Pro',status:'missing',action:'check_license',action_label:'Check license'},
                    {id:'folder:client',kind:'folder',key:'client',name:'Client source',scope:'project',scope_id:'DAoC',status:'resolving',action:'locate_files',action_label:'Locate'}],
      state:{group:'needs_you',tone:'attention',label:'Blocked',reason:'Blocked'}},
   ]};
   if(path==='inbox')return {elsewhere:[]};
   if(path==='product')return {sections:[]};
   if(path==='jobs/archived')return {archived:[]};
   return {};
 },
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',
 jobSwipeRow:j=>`<div class="row-item">${j.title}</div>`,productStripHtml:()=>'',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>{const page=await context.pages.home([],new URLSearchParams());console.log(page.html);})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = result.stdout
        self.assertIn('2 jobs waiting', html)
        self.assertIn('data-action="setup-license-modal"', html)
        self.assertEqual(html.count('Unity license required'), 1)


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class HomeIntegrationTests(unittest.TestCase):
    def test_home_renders_the_card_first_with_old_backend_and_removes_the_old_link(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,esc:Html.escape,projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/sample',name:'Snake',branch:'main',branches:[],dirty_files:42,machine_count:1,model_count:1},runs:[],you:{role:'owner'}},pages:{},
 api:async path=>{if(path==='jobs')return {jobs:[]};if(path==='inbox')return {elsewhere:[]};if(path==='product')return {sections:[]};if(path==='jobs/archived')return {archived:[]};throw Error('older backend');},
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',setupState:{complete:true},
 productStripHtml:()=>'<section id="product-strip"></section>',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>{const page=await context.pages.home([],new URLSearchParams());console.log(JSON.stringify({html:page.html,sub:page.sub}));})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)
        self.assertNotIn('id="home-project-status"', page['html'])
        self.assertNotIn('uncommitted', page['sub'])
        self.assertNotIn('No jobs need attention', page['html'])
        self.assertNotIn('href="#/new?', page['html'])  # no suggestions any more

    def test_home_lists_archived_jobs(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,esc:Html.escape,ago:()=>'1h ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/sample',name:'DAoC',branch:'main',branches:[],machine_count:1,model_count:1},runs:[],you:{role:'owner'}},pages:{},
 api:async path=>{
   if(path==='jobs')return {jobs:[]};
   if(path==='inbox')return {elsewhere:[]};
   if(path==='product')return {sections:[]};
   if(path==='jobs/archived')return {archived:[{id:'feature-20',job_id:'feature-20',title:'Denser grass in Camelot Hills',status:'completed',updated:Date.now()/1000-3600,archived:true}]};
   return {};
 },
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',
 productStripHtml:()=>'',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>{const page=await context.pages.home([],new URLSearchParams());console.log(JSON.stringify({html:page.html}));})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = json.loads(result.stdout)['html']
        self.assertIn('Denser grass in Camelot Hills', html)
        self.assertIn('href="#/jobs/feature-20"', html)
        self.assertIn('Reopen', html)

    def test_home_shares_job_status_and_state_across_computers_without_account_active(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const movedCalls=[];
const context={Html,HomeStatus,URLSearchParams,esc:Html.escape,plural:(n,w)=>`${n} ${w}${n===1?'':'s'}`,ago:()=>'2m ago',
 projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/sample',name:'DAoC-Mobile',repo:'leemo/daoc-mobile',branch:'main',branches:[],machine_count:2,model_count:1,computer:{name:'Leemos MacBook Pro'}},runs:[],you:{role:'owner'}},pages:{},
 api:async(path,opts)=>{
   if(path==='jobs')return {jobs:[
     {id:'local-stale',job_id:'local-stale',title:'Habitat grounding',type:'feature',status:'planned',owner_epoch:1,updated:1795800000,updated_at:'2026-11-27T10:00:00',state:{group:'needs_you',tone:'attention',label:'Planned'}},
   ]};
   if(path.endsWith('/moved')){movedCalls.push(path);return {moved:true};}
   if(path==='inbox')return {elsewhere:[]};
   if(path==='product')return {sections:[]};
   if(path==='jobs/archived')return {archived:[]};
   if(path==='shared-jobs')return {synced_at:1795920000,jobs:[
     {job_id:'local-stale',title:'Habitat grounding',type:'feature',repo:'leemo/daoc-mobile',machine:'Mac',owner_epoch:2,status:'review-needed',updated_at:'2026-11-28T20:00:00',state:{group:'needs_you',tone:'attention',label:'Needs review',reason:'Ready to merge.'}},
     {job_id:'mac-epic',title:'Run Unity batch probe',type:'epic',repo:'leemo/daoc-mobile',machine:'Mac',owner_epoch:1,status:'backlog',updated_at:'2026-11-26T13:51:04',state:{group:'backlog',tone:'neutral',label:'Deferred slice · no plan yet'}},
     {job_id:'mac-arch-done',title:'Denser grass',type:'feature',repo:'leemo/daoc-mobile',machine:'Mac',owner_epoch:1,status:'completed',archived:true,completed_at:'2026-11-27T21:03:06',updated_at:'2026-11-27T21:03:06',state:{group:'done',tone:'done',label:'Completed'}},
     {job_id:'mac-arch-shelved',title:'Old stopped experiment',type:'quick-fix',repo:'leemo/daoc-mobile',machine:'Mac',owner_epoch:1,status:'archived',archived:true,updated_at:'2026-11-20T01:00:00',state:{group:'done',tone:'done',label:'Archived'}},
   ]};
   return {};
 },
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',
 jobSwipeRow:j=>`<div class="row-item" data-id="${j.id}" data-status="${j.status}" data-label="${j.state?.label||''}" data-machine="${j.remote_machine?.name||''}">${j.title} · ${j.state?.label||''}</div>`,
 productStripHtml:()=>'',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>{const page=await context.pages.home([],new URLSearchParams());const one=await context.pages.home([],new URLSearchParams('filter=needs_you&state=Needs+review')),gone=await context.pages.home([],new URLSearchParams('filter=needs_you&state=Fixed+since'));console.log(JSON.stringify({html:page.html,movedCalls:movedCalls.slice(0,1),one:one.html,gone:gone.html}));})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        html = payload['html']
        # Stale local Planned copy is replaced by Mac's live Needs review state and notified moved
        self.assertIn('data-id="local-stale" data-status="review-needed" data-label="Needs review" data-machine="Mac"', html)
        self.assertNotIn('data-label="Planned"', html)
        self.assertEqual(payload['movedCalls'], ['jobs/local-stale/moved'])
        # Mac's active backlog job appears on MacBook Pro even without Account.active()
        self.assertIn('data-id="mac-epic" data-status="backlog"', html)
        # Archived shared jobs land in #home-archived-section (never #home-finished Completed) and feed Project status
        self.assertNotIn('id="home-finished"', html)
        self.assertIn('id="home-archived-section"', html)
        self.assertIn('Denser grass', html)
        self.assertIn('Old stopped experiment', html)
        self.assertIn('on Mac', html)
        self.assertNotIn('job needs attention', html)
        # A count on the card opens just those jobs, and says so; a status no job has any more shows the whole filter instead of nothing
        self.assertIn('aria-label="Stop showing only Needs review"', payload['one'])
        self.assertIn('data-id="local-stale"', payload['one'])
        self.assertNotIn('Stop showing only', payload['gone'])
        self.assertIn('data-id="local-stale"', payload['gone'])


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class HomeProjectSwitchTests(unittest.TestCase):
    def test_switching_projects_discards_in_flight_home_results(self):
        script = r"""
const fs=require('fs'),vm=require('vm'),dir=process.argv[1];
require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,esc:Html.escape,projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 state:{project:{root:'/A',name:'A',branches:[]},runs:[],you:{role:'owner'}},pages:{},
 api:async path=>{if(path==='jobs'){context.state.project={root:'/B',name:'B',branches:[]};return {jobs:[]};}if(path==='inbox')return {elsewhere:[]};if(path==='product')return {sections:[]};if(path==='jobs/archived')return {archived:[]};return {};},
 sortJobs:x=>x,sortArrow:()=>'',homeRemoteSnaps:{key:null,at:0,snaps:[],machines:[],selfName:''},remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,homeHealthIndicator:()=>'',statusLine:()=>'',
 productStripHtml:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
const start=source.indexOf('pages.home = async'),end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
(async()=>console.log(JSON.stringify(await context.pages.home([],new URLSearchParams()))))().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(['node','-e',script,str(STATIC)],capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout), {'stale': True})


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class HomeProjectStatusResolutionTests(unittest.TestCase):
    def test_group_review_rechecks_changed_plans_and_respects_selection(self):
        script = r"""
const fs=require('fs'), vm=require('vm'), assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1]+'/app.js','utf8');
const approved=[], calls={}, fake={querySelectorAll:()=>[]};
const ctx={current:{page:'home'},state:{you:{role:'owner'}},$:()=>fake,esc:String,
  api:async path=>{
    calls[path]=(calls[path]||0)+1;
    return {summary:{state:{next:{action:'approve'}},status:'planned'},runs:[],
      job:{plan:{tasks:[{title:path==='jobs/c'?String(calls[path]):'unchanged'}]}}};
  },
  formDialog:async(title,html)=>{
    assert(html.includes('Inspect plan'));
    assert(!html.includes('name="plan3"'));
    assert(html.includes('The plan uses: Email link.'), 'the saved reason names the decision');
    return {plan0:'on',plan2:'on'};
  },
  runAction:async(action,params)=>approved.push(params.job),toast:()=>{},refreshState:async()=>{},route:async()=>{}};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('async function reviewHomePlans'),src.indexOf('function jobHeaderActions')),ctx);
const jobs=['a','b','c','d'].map(id=>({id,state:{},moved_to:id==='d'?'mac':null}));
Object.assign(jobs[0],{yolo:true,yolo_stop_reason:'Approve this decision: How do people log in? The plan uses: Email link.'});
ctx.reviewHomePlans(jobs,()=>true).then(()=>assert.deepEqual(approved,['a'])).catch(e=>{console.error(e);process.exit(1)});
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_home_handles_running_runs_without_isRunningNow_reference_error(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={Html,HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
 isBackgroundRun:()=>false,homeHealthIndicator:()=>'',newJobButtonHtml:()=>'',jobTitle:j=>j.title,jobActivityLabel:()=>'Working',icon:()=>'',
 sortJobs:x=>x,sortArrow:()=>'',remoteArchivePending:{has:()=>false,add:()=>{},delete:()=>{}},homeProjectTitle:p=>p.name,
 jobSwipeRow:j=>`<div class="row-item">${j.title}</div>`,productStripHtml:()=>'',previewCard:()=>'',elsewhereLine:()=>'',HOME_JOBS_SHOWN:10,
 normRepo:x=>String(x||'').toLowerCase(),
 state:{project:{root:'/sample',name:'DAoC',branch:'main',branches:[],machine_count:1,model_count:1},runs:[{id:'run-1',job_id:'j-run',running:true}],you:{role:'owner'}},pages:{},
 Account:{active:()=>true},cpApi:async()=>({snapshots:[]}),
 homeRemoteSnaps:{key:'/sample',at:Date.now(),selfName:'Local',machines:[{id:'m2',name:'Mac2',online:true}],snaps:[{m:{name:'Mac2'},snap:{recent_jobs:[{id:'j-run',job_id:'j-run',project:'DAoC',status:'completed',updated_at:'2026-12-18T10:00:00Z'}]}}]},
 api:async path=>{
   if(path==='jobs')return {jobs:[{id:'j-run',job_id:'j-run',title:'Running job',type:'feature',status:'executing',updated:100,state:{group:'working',tone:'active',label:'Running'}}]};
   if(path==='inbox')return {elsewhere:[]};
   if(path==='product')return {sections:[]};
   if(path==='jobs/archived')return {archived:[]};
   if(path==='git')return {branches:[]};
   if(path==='setup')return {complete:true};
   return {};
 },
 localStorage:{getItem:()=>null,setItem:()=>{}},
 location:{hash:'#/?filter=needs_you'},
 sessionStorage:{getItem:()=>null,setItem:()=>{}},
 document:{querySelector:()=>null,querySelectorAll:()=>[],addEventListener:()=>{}},
};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('// ---- Home grouping'),source.indexOf('// ---- end Home grouping')),context);
vm.runInContext(source.slice(source.indexOf('function homeGroupHtml('),source.indexOf('// Opening or closing a group')),context);
vm.runInContext('function homeGroupsSaved(){return {};}',context);
let start=source.indexOf('function statusLine('),end=source.indexOf('\n}\n',start)+3;
vm.runInContext(source.slice(start,end),context);
start=source.indexOf('pages.home = async');end=source.indexOf('function jobHeaderActions(',start);
vm.runInContext(source.slice(start,end),context);
context.pages.home([],new URLSearchParams('filter=needs_you')).then(res=>{
  if (!res || typeof res.html !== 'string') throw new Error('Expected rendered Home html');
  console.log('OK');
}).catch(err=>{ console.error(err); process.exit(1); });
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'OK')

    @unittest.skipUnless(shutil.which('node'), 'Node.js required')
    def test_a_job_typed_without_a_type_is_named_by_what_it_is(self):
        """Reported: "What's freestyle status?" The word said only that no type had been picked."""
        script = r"""
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/home-status.js');
const src = require('fs').readFileSync(process.argv[1] + '/app.js', 'utf8');
const jobKind = new Function('return ' + src.match(/const jobKind = ([^\n]*);/)[1])();
const typed = (title, tag) => jobKind({ kind: 'Freestyle', type: 'feature-plan', title, tag });
console.log(JSON.stringify([
  ['Fix the login crash', '[Web] App closes: broken save button', 'Add tests for sign-in', 'Fix failing tests', 'Redesign the home screen', '[Web] Nokia Snake Style game',
   'Make a Nokia snake style game', 'Add an error message to the form', 'The lobby', ''].map((t) => typed(t)),
  typed('Make the lobby faster', 'kind:bug'), typed('Fix it', 'kind:nonsense'), typed('Add a map', 'improve_orchestrator'),
  jobKind({ kind: 'Bug fix', title: 'Add a map' }), jobKind({ epic: 'e1', kind: 'Freestyle', title: 'Fix it' })]));"""
        got = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=30)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(json.loads(got.stdout), [
            ["Bug fix", "Bug fix", "Tests", "Bug fix", "Design", "", "Feature", "Feature", "", ""], "Bug fix", "Bug fix", "Feature", "Bug fix", "Epic"])

    @unittest.skipUnless(shutil.which('node'), 'Node.js required')
    def test_active_planning_run_without_job_shows_as_a_job_row(self):
        script = r"""
const assert = require('node:assert/strict');
require(process.argv[1] + '/html.js');
require(process.argv[1] + '/home-status.js');
const filters = {
  all: ['All', () => true],
  needs_you: ['Needs you', () => false],
  working: ['In progress', () => false],
  backlog: ['Backlog', () => false],
};
const run = {id: 'run-42', action: 'new_job', title: 'Build · Retro Snake', running: true, progress: {label: 'Reading project'}};
const home = HomeStatus.derive([], [], [run], {requests: []}, null, filters);
assert.equal(home.planningRuns.length, 1);
const html = HomeStatus.planningRunRow(home.planningRuns[0]);
assert(html.includes('href="#/runs/run-42"'));
assert(html.includes('Retro Snake'));
assert(html.includes('Reading project'));
assert(html.includes('Planning'));
// Once the job record exists and matches run.job, it is not duplicated as a planningRun row.
const withJob = HomeStatus.derive([{id: 'job-1', state: {group: 'working'}}], [], [{...run, job: 'job-1'}], {requests: []}, null, filters);
assert.equal(withJob.planningRuns.length, 0);
// A new request records the job it made as result_job: still one row, the job's.
const made = HomeStatus.derive([{id: 'job-1', state: {group: 'working'}}], [], [{...run, job: null, result_job: 'job-1'}], {requests: []}, null, filters);
assert.equal(made.planningRuns.length, 0);
console.log('OK');
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'OK')
