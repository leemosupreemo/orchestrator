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
    def render(self, data):
        script = 'require(process.argv[1]); require(process.argv[2]); console.log(HomeStatus.render(JSON.parse(process.argv[3])));'
        result = subprocess.run(['node', '-e', script, str(STATIC/'html.js'), str(STATIC/'home-status.js'), json.dumps(data)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_one_job_is_said_once_with_its_status_and_links_to_the_filtered_list(self):
        html = self.render({'attention': 1, 'states': [{'label': 'Unity license required', 'count': 1}], 'running': 0})
        self.assertNotIn('need attention', html)
        self.assertNotIn('needs attention', html)
        self.assertEqual(html.count('Unity license required'), 1)
        for gone in ('Blocked', 'Last commit', 'Last job run', 'running'):
            self.assertNotIn(gone, html)

    def test_different_statuses_are_counted_and_each_links_to_its_own_jobs(self):
        html = self.render({'attention': 3, 'running': 2, 'states': [{'label': 'Needs review', 'count': 2}, {'label': 'Unity license required', 'count': 1}]})
        self.assertNotIn('jobs need attention', html)
        self.assertIn('href="#/?filter=needs_you&amp;state=Needs+review&amp;jump=jobs">2 · Needs review</a>', html)
        self.assertIn('state=Unity+license+required&amp;jump=jobs">1 · Unity license required</a>', html)
        self.assertIn('data-status-link="running" href="#/">2 running</a>', html)

    def test_nothing_needing_attention_hides_project_status_card(self):
        self.assertEqual(self.render({}).strip(), '')
        self.assertEqual(self.render({'running': 1}).strip(), '')

    def test_statuses_are_escaped(self):
        html = self.render({'attention': 1, 'states': [{'label': '<img src=x>', 'count': 1}]})
        self.assertNotIn('<img', html)

    def test_what_left_the_card_is_where_it_is_acted_on(self):
        app = (STATIC / 'app.js').read_text()
        job_page = app[app.index('pages.job = async'):]
        self.assertIn('s.state.blocker_kind === "git_lock"', job_page)   # Clear lock, once only on Home
        self.assertIn('data-clear-git-lock>Clear lock</button>', job_page)
        self.assertIn('jiraChip(s),', job_page)
        self.assertIn('<span>Last commit</span>', app)                   # the Git page

    def test_turning_yolo_on_for_every_job_redraws_home_through_its_own_code(self):
        app = (STATIC / 'app.js').read_text()
        yolo = app[app.index('async function yoloAll('):app.index('pages.home = async')]
        self.assertIn('await refreshState();\n    route();', yolo)
        self.assertNotIn('HOME_FILTERS', yolo)                           # not in scope here: the switch flipped back with an error

    def test_blocked_and_paused_groups_render_job_reason_and_action(self):
        blocked_html = self.render({
            'attention': 1,
            'pausedCount': 0,
            'groups': [{
                'key': 'blocked',
                'label': 'Blocked',
                'filter': 'needs_you',
                'stateLabel': 'Blocked',
                'items': [{
                    'id': 'j1',
                    'title': 'CamelotHills textures and NPCs',
                    'href': '#/jobs/j1',
                    'reason': 'Waiting for 2 required references',
                    'action': {'label': 'Resolve blockers', 'href': '#/jobs/j1', 'primary': True},
                }],
            }],
        })
        self.assertNotIn('job needs attention', blocked_html)
        self.assertIn('CamelotHills textures and NPCs', blocked_html)
        self.assertIn('Waiting for 2 required references', blocked_html)
        self.assertIn('Resolve blockers', blocked_html)
        self.assertIn('has-attention', blocked_html)

        paused_html = self.render({
            'attention': 0,
            'pausedCount': 1,
            'groups': [{
                'key': 'paused',
                'label': 'Paused',
                'filter': 'working',
                'stateLabel': 'Paused by you',
                'items': [{
                    'id': 'j2',
                    'title': 'CamelotHills textures and NPCs',
                    'href': '#/jobs/j2',
                    'reason': 'Paused by you',
                    'action': {'label': 'Resume job', 'command': 'resume', 'params': {'job': 'j2'}, 'primary': True},
                }],
            }],
        })
        self.assertIn('1 paused job', paused_html)
        self.assertNotIn('needs attention', paused_html)
        self.assertNotIn('has-attention', paused_html)
        self.assertIn('Paused by you', paused_html)
        self.assertIn('data-action="resume"', paused_html)
        self.assertIn('Resume job', paused_html)

    def test_multiple_states_are_grouped_and_unverified_paused_by_you_is_suppressed(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
        self.assertNotIn('jobs need attention', html)
        self.assertIn('<span class="count">1 issue</span>', html)
        self.assertIn('data-status-group="blocked"', html)
        self.assertIn('<span>Blocked</span>', html)
        self.assertIn('data-status-group="failed"', html)
        self.assertIn('<span>Failed</span>', html)
        self.assertIn('data-status-group="paused"', html)
        self.assertIn('<span>Paused</span>', html)
        self.assertIn('Blocked job', html)
        self.assertIn('Failed job', html)
        status_card = html[html.index('id="home-project-status"'):html.index('</section>', html.index('id="home-project-status"'))]
        self.assertNotIn('Paused by you', status_card)

    def test_adaptive_project_status_one_job_multi_job_collapsed_and_shared_dependency(self):
        one_html = self.render({
            'attention': 1,
            'pausedCount': 0,
            'groups': [{
                'key': 'blocked',
                'label': 'Blocked',
                'filter': 'needs_you',
                'items': [{
                    'id': 'j1',
                    'title': 'CamelotHills textures and NPCs',
                    'href': '#/jobs/j1',
                    'reason': '3 requirements missing',
                    'requirements': ['Unity license', 'Spawn dump', 'Client source'],
                    'action': {'label': 'Resolve requirements', 'href': '#/jobs/j1', 'primary': True},
                }],
            }],
        })
        self.assertNotIn('job needs attention', one_html)
        self.assertIn('3 requirements missing', one_html)
        self.assertIn('Unity license · Spawn dump · Client source', one_html)
        self.assertIn('Resolve requirements', one_html)
        self.assertNotIn('<details', one_html)

        multi_html = self.render({
            'attention': 5,
            'pausedCount': 1,
            'groups': [
                {
                    'key': 'blocked',
                    'label': 'Blocked',
                    'filter': 'needs_you',
                    'items': [
                        {'id': 'j1', 'title': 'Job 1', 'href': '#/jobs/j1', 'reason': 'Unity license required'},
                        {'id': 'j2', 'title': 'Job 2', 'href': '#/jobs/j2', 'reason': 'Unity license required'},
                        {'id': 'j3', 'title': 'Job 3', 'href': '#/jobs/j3', 'reason': 'Unity license required'},
                        {'id': 'j4', 'title': 'Job 4', 'href': '#/jobs/j4', 'reason': 'Unity license required'},
                    ],
                },
                {
                    'key': 'failed',
                    'label': 'Failed',
                    'filter': 'needs_you',
                    'items': [{'id': 'j5', 'title': 'Job 5', 'href': '#/jobs/j5', 'reason': 'Tests failed'}],
                },
                {
                    'key': 'paused',
                    'label': 'Paused',
                    'filter': 'working',
                    'items': [{'id': 'j6', 'title': 'Job 6', 'href': '#/jobs/j6', 'reason': 'Paused by you'}],
                },
            ],
            'sharedDependency': {
                'id': 'license:unity',
                'name': 'Unity license',
                'count': 4,
                'action': {'label': 'Resolve', 'href': '#/jobs/j1'},
            },
        })
        self.assertNotIn('jobs need attention', multi_html)
        self.assertIn('<span class="count">4 issues</span>', multi_html)
        self.assertIn('<span class="count">1 issue</span>', multi_html)
        css = (STATIC / 'style.css').read_text()
        self.assertIn('.home-status-cat-icon.is-blocked { color: var(--bad); }', css)
        self.assertIn('<details class="home-status-cat" data-status-group="blocked">', multi_html)
        self.assertNotIn('<details class="home-status-cat" data-status-group="blocked" open', multi_html)
        self.assertIn('Job 3', multi_html)
        self.assertNotIn('Job 4', multi_html)
        self.assertIn('View all 4 ›', multi_html)
        self.assertIn('category=blocked', multi_html)
        self.assertIn('<use href="#i-alert"/>', multi_html)
        self.assertIn('<use href="#i-stop"/>', multi_html)
        self.assertIn('<use href="#i-pause"/>', multi_html)
        self.assertIn('Blocking 4 jobs', multi_html)
        self.assertIn('data-shared-dep="license:unity"', multi_html)
        self.assertIn('data-status-group="paused"', multi_html)

        # Hide View all when every item is already visible (<= 3 items)
        small_multi_html = self.render({
            'attention': 2,
            'groups': [
                {'key': 'blocked', 'label': 'Blocked', 'filter': 'needs_you', 'items': [
                    {'id': 'j1', 'title': 'Job 1', 'href': '#/jobs/j1', 'reason': 'Unity license required'},
                ]},
                {'key': 'failed', 'label': 'Failed', 'filter': 'needs_you', 'items': [
                    {'id': 'j2', 'title': 'Job 2', 'href': '#/jobs/j2', 'reason': 'Tests failed'},
                ]},
            ],
        })
        self.assertNotIn('View all', small_multi_html)

    def test_mixed_dependency_states_and_shared_dependency_resolve_action(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
        self.assertIn('2 requirements need verification', html)
        self.assertIn('2 requirements need attention', html)
        self.assertIn('data-action="resolve-dependency"', html)
        self.assertIn('Blocking 2 jobs · MacBook Pro', html)


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class HomeIntegrationTests(unittest.TestCase):
    def test_home_renders_the_card_first_with_old_backend_and_removes_the_old_link(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={HomeStatus,URLSearchParams,esc:Html.escape,projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
const context={HomeStatus,URLSearchParams,esc:Html.escape,ago:()=>'1h ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
const context={HomeStatus,URLSearchParams,esc:Html.escape,plural:(n,w)=>`${n} ${w}${n===1?'':'s'}`,ago:()=>'2m ago',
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
        self.assertIn('id="home-project-status"', html)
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
const context={HomeStatus,URLSearchParams,esc:Html.escape,projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
    def test_two_or_fewer_blockers_render_inline_actions_and_three_plus_open_modal(self):
        script = r"""
const fs = require('fs'), vm = require('vm'), dir = process.argv[1];
require(dir + '/html.js');
require(dir + '/home-status.js');
const twoHtml = HomeStatus.render({
  attention: 1,
  groups: [{
    key: 'blocked',
    label: 'Blocked',
    filter: 'needs_you',
    items: [{
      id: 'j1',
      title: 'CamelotHills textures',
      href: '#/jobs/j1',
      reason: '2 requirements missing',
      blockers: [
        { id: 'unity', name: 'Unity license', reason: 'Activation required', action: { label: 'Set up license', command: 'setup-license-modal', params: { job: 'j1', dep: { id: 'unity', kind: 'license' } }, primary: true } },
        { id: 'client', name: 'Client source', reason: 'Missing reference', action: { label: 'Locate folder', command: 'locate-dep-folder', params: { job: 'j1', resourceId: 'client' }, primary: true } },
      ],
      action: { label: 'View job', href: '#/jobs/j1' },
    }],
  }],
});
const threeHtml = HomeStatus.render({
  attention: 1,
  groups: [{
    key: 'blocked',
    label: 'Blocked',
    filter: 'needs_you',
    items: [{
      id: 'j1',
      title: 'CamelotHills textures',
      href: '#/jobs/j1',
      reason: '3 requirements missing',
      requirements: ['Unity license', 'Client source', 'Spawn dump'],
      blockers: [
        { id: 'unity', name: 'Unity license', reason: 'Activation required', action: { label: 'Set up license', command: 'setup-license-modal', primary: true } },
        { id: 'client', name: 'Client source', reason: 'Missing reference', action: { label: 'Locate folder', command: 'locate-dep-folder', primary: true } },
        { id: 'spawn', name: 'Spawn dump', reason: 'Missing reference', action: { label: 'Locate folder', command: 'locate-dep-folder', primary: true } },
      ],
      action: { label: 'Resolve requirements', command: 'open-requirements-modal', params: { job: 'j1' }, primary: true },
    }],
  }],
});
console.log(JSON.stringify({ twoHtml, threeHtml }));
"""
        result = subprocess.run(['node', '-e', script, str(STATIC)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIn('Set up license', data['twoHtml'])
        self.assertIn('data-action="setup-license-modal"', data['twoHtml'])
        self.assertIn('Locate folder', data['twoHtml'])
        self.assertIn('data-action="locate-dep-folder"', data['twoHtml'])
        self.assertNotIn('Resolve requirements', data['twoHtml'])

        self.assertIn('Resolve requirements', data['threeHtml'])
        self.assertIn('data-action="open-requirements-modal"', data['threeHtml'])
        self.assertNotIn('home-status-blockers', data['threeHtml'])

    def test_home_handles_running_runs_without_isRunningNow_reference_error(self):
        script = r"""
const fs=require('fs'),vm=require('vm');
const dir=process.argv[1];require(dir+'/html.js');require(dir+'/home-status.js');
const source=fs.readFileSync(dir+'/app.js','utf8');
const context={HomeStatus,URLSearchParams,AbortSignal,esc:Html.escape,ago:()=>'2m ago',projectDownloads:{pending:()=>null},setupState:{complete:true},loadSetup:async()=>{},getBackendUrl:()=>'',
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
