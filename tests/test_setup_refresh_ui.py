import subprocess
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


class SetupRefreshUiTests(unittest.TestCase):
    def test_configure_refreshes_the_project_without_a_missing_function_error(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8');
const start=source.indexOf('document.addEventListener("click", async (e) => {',source.indexOf('function renderSetupPanel'));
const end=source.indexOf('const HOME_JOBS_SHOWN',start);
let click,refreshed=0,setup=0,routed=0;const errors=[],go={dataset:{setupGo:'project'}};
const context={document:{addEventListener:(type,fn)=>{click=fn;}},
 setupState:{items:[{id:'project',action:{type:'configure_project'}}]},
 $:()=>({hidden:true}),api:async()=>({ok:true}),toast:(message,error)=>{if(error)errors.push(message);},
 refreshState:async()=>{refreshed++;},loadSetup:async()=>{setup++;},route:()=>{routed++;}};
vm.createContext(context);vm.runInContext(source.slice(start,end),context);
(async()=>{
 await click({target:{closest:s=>s==='[data-setup-go]'?go:null}});
 assert.deepEqual(errors,[]);assert.equal(refreshed,1);assert.equal(setup,1);assert.equal(routed,1);assert.equal(go.disabled,false);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run(["node", "-e", script, str(PACKAGE_ROOT / "orchestrator/web/static/app.js")],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_orphaned_download_markup_does_not_stop_home_refresh(self):
        self.run_refresh_scenario('orphaned')

    def run_refresh_scenario(self, scenario):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
let rendered = null, release, completed = 0;
const listeners = {};
const context = vm.createContext({
  Date, document: {
    hidden: false, activeElement: null,
    documentElement: { toggleAttribute: () => {} },
    querySelector: () => null,
    addEventListener: (name, handler) => { listeners[name] = handler; },
  },
  window: { addEventListener: () => {} },
  $: () => ({ open: false }),
  view: { contains: () => false, querySelector: selector => process.argv[2] === 'orphaned' && selector === '[data-project-download]' ? {} : null },
  projectDownloads: { pending: () => null }, projectSwitch: null, routeToken: 0,
  current: { page: 'home', args: [], query: {}, rendered: '' },
  LIVE: new Set(['home']), state: { runs: [], project: { root: '/project' } },
  refreshState: async () => {}, renderSetupFab: () => {}, route: () => {},
  api: async () => {
    if (process.argv[2] === 'pending') await new Promise(resolve => { release = resolve; });
    return { complete: false, seen: false, required_done: completed };
  },
  pages: { home: async () => ({ html: vm.runInContext('setupState.required_done', context) }) },
  signatureOf: result => String(result.html),
  apply: result => { rendered = result.html; },
});
vm.runInContext(source.slice(source.indexOf('let setupState ='), source.indexOf('function setupItem(')), context);
// Analytics calls (trackWebEvent, trackFirstUseAndSession, ...) sit at the top level of this stretch; they are not under test.
vm.runInContext(source.slice(source.indexOf('function homeDropdownInUse()'), source.indexOf('const connBtn =')).replace(/^track\w*\(.*\);?$/gm, ''), context);
(async () => {
  if (process.argv[2] === 'pending') {
    const pending = vm.runInContext('tick()', context);
    await new Promise(setImmediate);
    assert.equal(rendered, null, 'must wait for fresh checklist before rendering');
    completed = 1;
    release();
    await pending;
    assert.equal(rendered, 1, 'completed step appears in the same refresh');
  } else {
    await vm.runInContext('loadSetup(true)', context);
    await vm.runInContext('tick()', context);
    assert.equal(rendered, 0);
    completed = 1;
    if (process.argv[2] === 'typing') {
      context.document.activeElement = { matches: () => true };
      context.view.contains = () => true;
    }
    context.document.hidden = true;
    listeners.visibilitychange?.();
    await new Promise(setImmediate);
    assert.equal(rendered, 0, 'hidden tab does not refresh');
    context.document.hidden = false;
    listeners.visibilitychange?.();
    await new Promise(setImmediate);
    if (process.argv[2] === 'typing') {
      assert.equal(rendered, 0, 'refresh must not interrupt typing');
      context.document.activeElement = null;
      context.view.contains = () => false;
      await vm.runInContext('tick()', context);
    }
    assert.equal(rendered, 1, 'returning to tab refreshes even inside cache lifetime');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app), scenario], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_poll_waits_for_updated_checklist(self):
        self.run_refresh_scenario("pending")

    def test_returning_to_tab_refreshes_checklist(self):
        self.run_refresh_scenario("visible")

    def test_refresh_does_not_interrupt_typing(self):
        self.run_refresh_scenario("typing")

    def test_transient_setup_failure_preserves_previous_readiness_and_retries_automatically(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
let mode = 'fail', calls = 0;
const context = vm.createContext({
  Date,
  document: { hidden: false, addEventListener: () => {}, querySelectorAll: () => [] },
  state: { project: { root: '/project' } },
  renderSetupFab: () => {},
  api: async () => {
    calls++;
    if (mode === 'fail') throw new Error('server restarting');
    return { root: '/project', complete: true, seen: true, items: [{ id: 'git', required: true, done: true }] };
  },
});
vm.runInContext(source.slice(source.indexOf('let setupState ='), source.indexOf('function setupItem(')), context);
(async () => {
  // 1. Initial failure leaves setupState null and clears setupFetched so the next non-forced call retries immediately.
  const first = await vm.runInContext('loadSetup()', context);
  assert.equal(first, null);
  assert.equal(calls, 1);
  mode = 'ok';
  const recovered = await vm.runInContext('loadSetup()', context);
  assert.equal(calls, 2, 'must auto-retry without waiting 15s after a failure');
  assert.equal(recovered.items.length, 1);

  // 2. A later transient restart error must keep the already-loaded readiness checks instead of blanking them out.
  mode = 'fail';
  const duringRestart = await vm.runInContext('loadSetup(true)', context);
  assert.equal(calls, 3);
  assert.equal(duringRestart.items.length, 1, 'existing readiness state must survive a transient failure');

  // 3. And the next non-forced call still retries once the server is back.
  mode = 'ok';
  await vm.runInContext('loadSetup()', context);
  assert.equal(calls, 4);
})().catch((e) => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class SetupPanelUiTests(unittest.TestCase):
    def run_panel_scenario(self, close_during_refresh):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const panel = { hidden: true, innerHTML: '' };
let finishRefresh;
const clicks = [];
const context = vm.createContext({
  $: () => panel,
  setupState: { required_done: 1 },
  document: { addEventListener: (name, handler) => { clicks.push(handler); }, querySelectorAll: () => [] },
  trackWebEvent: () => {},
  loadSetup: () => new Promise(resolve => { finishRefresh = () => {
    context.setupState = { required_done: 2 }; resolve();
  }; }),
  renderSetupPanel: () => { panel.innerHTML = String(context.setupState.required_done); },
  toast: () => {},
});
vm.runInContext(source.slice(source.indexOf('async function openSetupPanel()'), source.indexOf('pages.home =')), context);
const tap = () => clicks.forEach(click => click({ target: { closest: selector => selector.includes('#setup-fab') } }));
(async () => {
  tap();
  assert.equal(panel.hidden, false, 'first tap opens panel without waiting for server');
  assert.equal(panel.innerHTML, '1', 'cached checklist is immediately available');
  if (process.argv[2] === 'close') {
    tap();
    assert.equal(panel.hidden, true, 'second tap closes panel during refresh');
  }
  finishRefresh();
  await new Promise(setImmediate);
  if (process.argv[2] === 'close') {
    assert.equal(panel.hidden, true, 'late server response must not reopen panel');
  } else {
    assert.equal(panel.innerHTML, '2', 'open panel receives refreshed checklist');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        scenario = "close" if close_during_refresh else "open"
        result = subprocess.run(["node", "-e", script, str(app), scenario], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_first_tap_opens_cached_checklist_then_refreshes(self):
        self.run_panel_scenario(False)

    def test_closing_during_refresh_keeps_panel_closed(self):
        self.run_panel_scenario(True)


class SetupDismissUiTests(unittest.TestCase):
    def test_skip_dismisses_setup_before_save_finishes(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
let handler, finishSave;
const context = vm.createContext({
  state: { project: { root: '/project' } },
  Date,
  document: {
    addEventListener: (name, fn) => { if (name === 'click') handler = fn; },
    querySelectorAll: () => [],
  },
  refreshReadinessDom: () => {},
  renderSetupFab: () => {},
  api: () => new Promise(resolve => { finishSave = resolve; }),
});
vm.runInContext(source.slice(source.indexOf('let setupState ='), source.indexOf('function setupItem(')), context);
vm.runInContext('setupState = { required_done: 1, required_total: 7, seen: false, items: [] };', context);
handler = vm.runInContext('(async (e) => {\n' + source.slice(source.indexOf('const dismiss = e.target.closest("[data-setup-dismiss]")'), source.indexOf('const go = e.target.closest("[data-setup-go]")')) + '\n})', context);
handler({ target: { closest: sel => sel === '[data-setup-dismiss]' ? {} : null } });
assert.equal(vm.runInContext('setupState.seen', context), true, 'dismiss takes effect before server save');
assert.equal(vm.runInContext('setupDismissedRoots.has("/project")', context), true, 'dismissal recorded for active project');
finishSave({});
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refresh_during_save_preserves_dismissal(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
let handler;
const context = vm.createContext({
  state: { project: { root: '/project' } }, Date,
  document: {
    addEventListener: (name, fn) => { if (name === 'click') handler = fn; },
    querySelectorAll: () => [],
  },
  refreshReadinessDom: () => {},
  renderSetupFab: () => {},
  api: path => path === 'config/setup-seen' ? new Promise(() => {}) : Promise.resolve({seen: false, complete: false, items: []}),
});
vm.runInContext(source.slice(source.indexOf('let setupState ='), source.indexOf('function setupItem(')), context);
handler = vm.runInContext('(async (e) => {\n' + source.slice(source.indexOf('const dismiss = e.target.closest("[data-setup-dismiss]")'), source.indexOf('const go = e.target.closest("[data-setup-go]")')) + '\n})', context);
(async () => {
  await vm.runInContext('loadSetup(true)', context);
  handler({ target: { closest: sel => sel === '[data-setup-dismiss]' ? {} : null } });
  await vm.runInContext('loadSetup(true)', context);
  assert.equal(vm.runInContext('setupState.seen', context), true, 'pending save must not let refresh reopen setup');
  context.state.project.root = '/another-project';
  await vm.runInContext('loadSetup(true)', context);
  assert.equal(vm.runInContext('setupState.seen', context), false, 'another project retains its own setup state');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_overlapping_load_setup_calls_are_deduplicated(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
let apiCalls = 0, resolveFetch;
const context = vm.createContext({
  state: { project: { root: '/project' } },
  Date,
  refreshReadinessDom: () => {},
  renderSetupFab: () => {},
  loadSetupSources: () => {},
  api: () => { apiCalls++; return new Promise(r => { resolveFetch = r; }); },
});
vm.runInContext(source.slice(source.indexOf('let setupState ='), source.indexOf('function setupItem(')), context);
const p1 = vm.runInContext('loadSetup(true)', context);
const p2 = vm.runInContext('loadSetup(true)', context);
assert.equal(apiCalls, 1, 'overlapping force refreshes share one request');
resolveFetch({ seen: false, complete: false, items: [], root: '/project' });
Promise.all([p1, p2]).then(([r1, r2]) => {
  assert.equal(r1, r2);
}).catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_setup_item_uses_square_pencil_icon_and_action_dismisses_checklist_menu(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        index_html = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html"
        self.assertIn('id="i-square-pencil"', index_html.read_text(encoding="utf-8"))
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function setupActionLabel(');
const end = source.indexOf('function setupListHtml(', start);
const ctx = vm.createContext({
  esc: s => String(s ?? ''),
  ConfigurationPages: { canRunAction: () => true },
  state: {},
});
vm.runInContext(source.slice(start, end), ctx);
const html = ctx.setupItem({
  id: 'architecture',
  title: 'Architecture',
  detail: 'Pick one',
  done: false,
  required: true,
  action: { type: 'route', to: '#/product' },
});
assert.ok(html.includes('#i-square-pencil'), 'should render square-and-pencil icon');
assert.ok(html.includes('icon-only'), 'should be an icon-only button');
assert.ok(html.includes('aria-label="Choose architecture"'), 'should keep accessible label');
assert.ok(!html.includes('>Choose architecture<'), 'should not render text label inside button');

const clickStart = source.indexOf('document.addEventListener("click", async (e) => {', source.indexOf('function renderSetupPanel'));
const clickEnd = source.indexOf('const HOME_JOBS_SHOWN', clickStart);
let clickHandler;
const popover = { open: true };
const panel = { hidden: false };
const clickCtx = vm.createContext({
  document: {
    addEventListener: (type, fn) => { if (type === 'click') clickHandler = fn; },
    querySelectorAll: (sel) => sel.includes('.home-health-inline[open]') ? [popover] : [],
  },
  $: (sel) => sel === '#setup-panel' ? panel : null,
  setupState: { items: [{ id: 'architecture', action: { type: 'route', to: '#/product' } }] },
  location: { hash: '#/new' },
});
vm.runInContext(source.slice(clickStart, clickEnd), clickCtx);
(async () => {
  await clickHandler({ target: { closest: s => s === '[data-setup-go]' ? { dataset: { setupGo: 'architecture' } } : null } });
  assert.equal(popover.open, false, 'checklist popover should dismiss on action tap');
  assert.equal(clickCtx.location.hash, '#/product');
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_create_job_project_switch_stays_on_page_without_switchProject(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        source = app.read_text(encoding="utf-8")
        start = source.index('$("#nj-project-switch")?.addEventListener("change"')
        end = source.index("const requestBox =", start)
        block = source[start:end]
        self.assertIn("projectDownloads.select(destRoot)", block)
        self.assertNotIn("switchProject(", block)
        self.assertNotIn("route()", block)
        self.assertNotIn("location.hash", block)

    def test_role_prompts_use_upper_right_edit_icons_instead_of_customize_buttons(self):
        cfg = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "configuration.js"
        css = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css"
        css_text = css.read_text(encoding="utf-8")
        self.assertIn(".configuration-role-head { display: flex; align-items: center; justify-content: space-between;", css_text)
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function renderAiInstructions(');
const end = source.indexOf('function render', start + 10);
const ctx = vm.createContext({
  escapeHtml: s => String(s ?? ''),
  root: { state: { project: { name: 'App' } } },
});
vm.runInContext(source.slice(start, end), ctx);
const page = ctx.renderAiInstructions({
  role_prompts: [
    { id: 'architect', name: 'Architect', description: 'Reviews proposals', file: 'verifier.md', custom: false },
    { id: 'planner', name: 'Planner', description: 'Breaks down requirements', file: 'planner_feature.md', custom: false },
    { id: 'builder', name: 'Builder', description: 'Implements code changes', file: 'builder_feature_task.md', custom: true },
  ],
});
assert.ok(!page.html.includes('>Customize<'), 'should not render Customize text button');
assert.ok(!page.html.includes('>Edit<'), 'should not render Edit text button');
assert.equal((page.html.match(/#i-square-pencil/g) || []).length, 3, 'all 3 role cards should have edit icon');
assert.equal((page.html.match(/class="configuration-role-head"/g) || []).length, 3, 'all 3 role cards should place edit icon in upper-right header');
"""
        result = subprocess.run(["node", "-e", script, str(cfg)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_job_requirements_modal_uses_dialog_and_square_pencil_icons(self):
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('async function openJobRequirementsModal(');
const end = source.indexOf('\nif (typeof document !== "undefined")', start);
const dlg = {
  attributes: {},
  children: [],
  innerHTML: '',
  setAttribute(k, v) { this.attributes[k] = v; },
  addEventListener() {},
  showModal() { this.shown = true; },
  close() { this.shown = false; },
  remove() {},
};
const ctx = vm.createContext({
  document: {
    createElement: (tag) => { assert.equal(tag, 'dialog'); return dlg; },
    body: { appendChild: (el) => { dlg.appended = el === dlg; } },
  },
  api: async () => ({
    summary: { title: '[World] CamelotHills source-level texture asset and NPC spawn gate' },
    required_resources: [
      { id: 'spawn-dump', addable: true },
      { id: 'client-source', addable: true },
    ],
    dependencies: [
      { id: 'unity-license', kind: 'license', key: 'unity', name: 'Unity license required', reason: 'An active Unity license is required to build this project.', status: 'missing' },
      { id: 'spawn-dump', resource_id: 'spawn-dump', name: 'Spawn dump', reason: 'Needed for CamelotHills NPC verification.', action: 'locate_files', action_label: 'Locate folder', status: 'missing' },
      { id: 'client-source', resource_id: 'client-source', name: 'Client source', reason: 'Needed to regenerate missing CamelotHills converted lod000/tex000 textures.', action: 'locate_files', action_label: 'Locate folder', status: 'missing' },
    ],
  }),
  prerequisitesLeft: (d) => d.dependencies,
  esc: s => String(s ?? ''),
  act: (name) => `data-action="${name}"`,
  state: { you: { role: 'owner' } },
  toast: () => {},
  route: async () => {},
});
vm.runInContext(source.slice(start, end), ctx);
ctx.openJobRequirementsModal('job-1').then(() => {
  assert.equal(dlg.shown, true, 'should open native <dialog> via showModal()');
  assert.ok(dlg.innerHTML.includes('class="dialog-header"'), 'should use dialog-header');
  assert.ok(dlg.innerHTML.includes('id="dialog-body"'), 'should use dialog-body');
  assert.ok(dlg.innerHTML.includes('class="dialog-actions"'), 'should use dialog-actions');
  assert.ok(dlg.innerHTML.includes('class="list requirements"'), 'should style rows with .requirements');
  assert.equal((dlg.innerHTML.match(/#i-square-pencil/g) || []).length, 3, 'all 3 requirement rows should use box-and-pencil icon');
  assert.ok(!dlg.innerHTML.includes('>Set up license<'), 'should not render Set up license text button');
  assert.ok(!dlg.innerHTML.includes('>Locate folder<'), 'should not render Locate folder text button');
}).catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)