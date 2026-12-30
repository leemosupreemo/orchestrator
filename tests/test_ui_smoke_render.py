"""Smoke-render every major Web UI page with minimal/empty/inferred payloads in Node VM.

Catches TypeError/ReferenceError crashes and literal 'undefined' / 'NaN' leaks
when optional settings or inferred configurations are missing.
"""
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"


@unittest.skipUnless(shutil.which("node"), "node is required for UI smoke rendering")
class UiSmokeRenderTests(unittest.TestCase):
    def test_all_major_pages_render_without_crashing_on_minimal_or_inferred_payloads(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const staticDir = process.argv[1];
const preScripts = [
  'html.js', 'disabled-reasons.js', 'project-picker.js', 'navigation.js', 'routes.js',
  'update-recovery.js', 'ai-icons.js', 'configuration.js', 'feature-plan.js', 'notifications.js',
  'home-screen.js', 'markdown.js', 'palette.js', 'errors.js', 'messages.js',
  'disclosure.js', 'account.js', 'reset-password.js', 'setup.js', 'feedback.js',
  'home-status.js', 'tool-connect.js', 'oauth-return.js', 'opencode-connect.js', 'create-composer.js',
  'run-progress.js', 'remote-job.js', 'workflows.js', 'learning.js', 'page-version.js', 'help-wiki.js',
];
const appJs = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');

function makeEl(tag = 'div') {
  return {
    tagName: tag.toUpperCase(),
    dataset: {},
    style: { setProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    attributes: {},
    setAttribute(k, v) { this.attributes[k] = v; },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    toggleAttribute() {},
    addEventListener() {},
    removeEventListener() {},
    querySelector() { return makeEl(); },
    querySelectorAll() { return []; },
    closest() { return null; },
    append() {},
    appendChild() {},
    prepend() {},
    before() {},
    replaceWith() {},
    focus() {},
    blur() {},
    scrollIntoView() {},
    remove() {},
    contains() { return false; },
    innerHTML: '',
    textContent: '',
    hidden: false,
    open: false,
    disabled: false,
    value: '',
  };
}

const mockView = makeEl('main');
const mockStore = {};
const sandbox = {
  console,
  URLSearchParams,
  URL,
  Date,
  Math,
  JSON,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Set,
  Map,
  RegExp,
  Error,
  Promise,
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  clearInterval: () => {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  addEventListener() {},
  removeEventListener() {},
  navigator: { userAgent: 'Mozilla/5.0', platform: 'MacIntel', maxTouchPoints: 0 },
  localStorage: {
    getItem: (k) => mockStore[k] ?? null,
    setItem: (k, v) => { mockStore[k] = String(v); },
    removeItem: (k) => { delete mockStore[k]; },
  },
  sessionStorage: {
    getItem: () => null,
    setItem() {},
    removeItem() {},
  },
  location: { hostname: 'localhost', pathname: '/', search: '', hash: '#/' },
  history: { replaceState() {} },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}), text: async () => '' }),
  document: {
    documentElement: { dataset: {} },
    body: makeEl('body'),
    activeElement: null,
    querySelector: (sel) => (sel === '#mobile-title' ? null : makeEl()),
    querySelectorAll: () => [],
    getElementById: (id) => (id === 'mobile-title' ? null : makeEl()),
    createElement: (tag) => makeEl(tag),
    addEventListener() {},
  },
  window: null,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
for (const file of preScripts) {
  vm.runInContext(fs.readFileSync(path.join(staticDir, file), 'utf8'), sandbox);
}

// Evaluate app.js without its final live polling bootstrap.
const bootstrapIdx = appJs.indexOf('if (signingIn) showSigningIn();');
vm.runInContext(appJs.slice(0, bootstrapIdx), sandbox);

const pages = vm.runInContext('pages', sandbox);
vm.runInContext(`
  state = {
    you: { kind: 'sign_in', email: 'owner@example.com', role: 'owner' },
    project: { id: 'proj-1', name: 'SampleApp', branch: 'main', mobile_app: true, languages: [{ name: 'Swift' }], remote_logs: false },
    projects: [{ id: 'proj-1', name: 'SampleApp', path: '/tmp/sample' }],
    jobs: [],
    runs: [],
    actions: {},
    features: [],
    alerts: {},
    packages_suggested: 0,
  };
`, sandbox);

let apiMode = 'minimal';
sandbox.api = async (endpoint) => {
  const clean = endpoint.split('?')[0];
  if (clean === 'packages') return { installed: [], packages: [], review: null, features: [], running: false, ecosystems: { unity: 'Unity' } };
  if (clean === 'jobs') return { jobs: [] };
  if (clean === 'delivery') {
    return {
      testers: { configured: false, groups: [], builds: [], cli_installed: true },
      branches: ['main'],
      current_branch: 'main',
      selected_branch: 'main',
      latest_job: null,
      user_email: 'owner@example.com',
      target: { delivery_platform: 'ios' },
      web: apiMode === 'web-delivery' ? { gaps: [], previews: [], auto: false } : null,
    };
  }
  if (clean === 'devlogs') return { pulls: [], sessions: { configured: false, items: [] } };
  if (clean === 'ux-pass') {
    return {
      captures: [],
      passes: [],
      settings: {},
      saved: {},
      browser: true,
      has_interface: true,
      preview: null,
      inferred: apiMode === 'inferred-all' ? { mac: { why: 'macOS' }, android: { why: 'Gradle' }, web: { why: 'Vite' }, ios: { why: 'Xcode' } } : { mac: { why: 'macOS' } },
    };
  }
  if (clean === 'tests') return { suites: [], plans: [], groups: [], frameworks: {}, commands: [], coverage: null, platforms: { platforms: [] } };
  if (clean === 'test-cases') return { cases: [], summary: { by_type: {}, covered: 0, automated: 0, covered_pct: null } };
  if (clean === 'test-setup') return null;
  if (clean === 'code-quality') return { files: [], summary: {}, counts: {}, thresholds: {}, scan: {} };
  if (clean === 'integrations') return { integrations: [] };
  if (clean === 'config') return { viewer: { role: 'owner' }, xcode_cloud: { configured: false } };
  if (clean === 'checkup') return { items: [], checks: [] };
  if (clean === 'git') return { branch: 'main', branches: ['main'], status: {}, remote: '' };
  if (clean === 'measure') {
    if (apiMode === 'measure-disconnected') {
      return {
        provider: '', key_set: false, features: [{ id: 'f1', name: 'Core', kpis: [{ id: 'k1', name: '7-day retention', direction: 'up', target: 30, unit: '%', status: {} }] }],
      };
    }
    if (apiMode === 'measure-connected') {
      return {
        provider: 'mixpanel', provider_name: 'Mixpanel', key_set: true, dashboard_url: 'https://mixpanel.com',
        monitoring: [{ id: 'sentry', name: 'Sentry', connected: true }],
        features: [{
          id: 'f1', name: 'Core',
          kpis: [
            { id: 'k1', name: '7-day retention', direction: 'up', target: 30, unit: '%', status: { state: 'on_track', trend: 'better', latest: { value: 26.4, t: 1700000000 } } },
            { id: 'k2', name: 'Crash-free sessions', direction: 'up', target: 99.5, unit: '%', status: { state: 'on_track', latest: { value: 99.8, t: 1700000000 } } },
          ],
        }],
      };
    }
    return { kpis: [], events: [], features: [] };
  }
  if (clean === 'analytics') return sandbox.api('measure');
  if (clean === 'docs') {
    if (apiMode === 'docs-gaps') {
      return {
        files: [], features: [], jobs: [],
        gaps: [
          { id: 'architecture', text: 'Missing architecture', fix: { route: '#/architecture' } },
          { id: 'commands', text: 'Missing build and test instructions' },
          { id: 'prd', text: 'Missing product requirements' },
          { id: 'readme_stale', text: 'Stale README' },
        ],
      };
    }
    return { files: [], features: [], jobs: [], gaps: [] };
  }
  if (clean === 'features') return { features: [], epics: [] };
  if (clean === 'server') return { servers: [], app: [] };
  if (clean === 'setup') return { items: [], ready: true };
  if (clean === 'signing') return { items: [] };
  return {};
};

(async () => {
  const q = new URLSearchParams();
  const checks = [
    ['home', () => pages.home([], q)],
    ['activity', () => pages.activity([], q)],
    ['packages', () => pages.packages([], q)],
    ['delivery-mobile', () => pages.delivery([], q)],
    ['delivery-web', async () => { apiMode = 'web-delivery'; try { return await pages.delivery([], q); } finally { apiMode = 'minimal'; } }],
    ['delivery-setup', () => pages['delivery-setup']([], q)],
    ['devlogs', () => pages.devlogs([], q)],
    ['ux-review-mac', () => pages['ux-review']([], q)],
    ['ux-review-mixed', async () => { apiMode = 'inferred-all'; try { return await pages['ux-review']([], q); } finally { apiMode = 'minimal'; } }],
    ['tests', () => pages.tests([], q)],
    ['code-quality', () => pages['code-quality']([], q)],
    ['connections', () => pages.connections([], q)],
    ['checkup', () => pages.checkup([], q)],
    ['measure-empty', () => pages.measure([], q)],
    ['measure-disconnected', async () => { apiMode = 'measure-disconnected'; try { return await pages.measure([], q); } finally { apiMode = 'minimal'; } }],
    ['measure-connected', async () => { apiMode = 'measure-connected'; try { return await pages.measure([], q); } finally { apiMode = 'minimal'; } }],
    ['project-docs-empty', () => pages['project-docs']([], q)],
    ['project-docs-gaps', async () => { apiMode = 'docs-gaps'; try { const r = await pages['project-docs']([], q); const rows = r.html.split('<div class="item action-row">').slice(1);
      for (const [index, level] of ['Medium', 'High', 'High', 'Low'].entries()) {
        assert(rows[index].includes('Severity </span>' + level + '</span>'));
        assert(rows[index].includes('class="side"'));
      }
      assert(r.html.includes('Documentation gaps') && r.html.includes('Set up ›') && r.html.includes('Resolve ▾') && r.html.includes('✦ Draft with AI') && !r.html.includes('Resolve with AI')); return r; } finally { apiMode = 'minimal'; } }],
    ['help', () => pages.help([], q)],
    ['help-article', () => pages.help([], new URLSearchParams('article=why-wont-job-start'))],
    ['git', () => pages.git([], q)],
    ['config-verification', () => pages.config(['verification'], q)],
  ];
  for (const [name, fn] of checks) {
    const res = await fn();
    assert(res && typeof res.html === 'string', `${name} did not return html`);
    assert(!/>\s*undefined\s*</i.test(res.html), `${name} leaked >undefined<`);
    assert(!/\b(Web|Mac|Android|iOS)\s+undefined\b/.test(res.html), `${name} leaked platform undefined`);
    assert(!/>\s*NaN\s*</.test(res.html), `${name} leaked >NaN<`);
  }
  const deliveryPage = await pages.delivery([], q);
  assert.equal(deliveryPage.title, 'Delivery');
  const checkupPage = await pages.checkup([], q);
  assert.equal(checkupPage.title, 'Project health');
  const gitPage = await pages.git([], q);
  assert.equal(gitPage.title, 'Repository');
  const measurePage = await pages.measure([], q);
  assert.equal(measurePage.title, 'Success metrics');
  const devlogsPage = await pages.devlogs([], q);
  assert.equal(devlogsPage.title, 'App logs');
  const helpPage = await pages.help([], q);
  assert.equal(helpPage.title, 'Help Center');
  const wikiArt = await pages.help([], new URLSearchParams('article=resolve-unity-license'));
  assert(wikiArt.html.includes('wiki-layout') && wikiArt.html.includes('On this page') && wikiArt.html.includes('Was this helpful?'));
  const searchRes = sandbox.HelpWiki.search('my job is stuck');
  assert(searchRes.articles.some((a) => a.id === 'why-wont-job-start'));
  const topbar = { renderedActions: '', innerHTML: '', querySelector() { return null; } };
  const mobileEnd = { innerHTML: '', toggleAttribute() {} };
  const prevGetById = sandbox.document.getElementById;
  const prevQuerySel = sandbox.document.querySelector;
  sandbox.document.getElementById = (id) => id === 'topbar-actions' ? topbar : id === 'mobile-header-end' ? mobileEnd : prevGetById(id);
  sandbox.document.querySelector = (sel) => sel === '#topbar-actions' ? topbar : sel === '#mobile-header-end' ? mobileEnd : prevQuerySel(sel);
  vm.runInContext('setHeader({ title: "Settings", actions: "" })', sandbox);
  assert(topbar.innerHTML.includes('home-health-inline'), 'topbar missing persistent shield');
  assert(mobileEnd.innerHTML.includes('home-health-inline'), 'mobile header missing persistent shield');
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script, str(STATIC)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, f"Smoke render failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}")


@unittest.skipUnless(shutil.which("node"), "node is required for Activity rendering")
class ActivityArchiveTests(unittest.TestCase):
    def test_archive_is_per_run_reversible_and_survives_reload(self):
        app = (STATIC / "app.js").read_text()
        activity = app[app.index("pages.activity = async"):app.index("pages.file = async")]
        script = """
const assert = require('node:assert/strict'), pages = {}, store = new Map();
const state = {project:{root:'project'}, runs:[{id:'live',running:true},{id:'a',title:'Job'},{id:'b',title:'Job'}]};
const localStorage = {getItem:k=>store.get(k), setItem:(k,v)=>store.set(k,v)};
const api = async () => ({runs:[{id:'past', title:'Log'}]});
const getBackendUrl=()=>'', isBackgroundRun=()=>false, esc=String, runKindLabel=()=>'', ago=()=>'';
const liveRunCard=()=>'<div>Live</div>', runItem=r=>'<a>'+r.id+'</a>';
let click, undo;
const toast=(msg,err,action)=>{if(action) undo=action.run};
const panel={isConnected:true, querySelector:()=>null, addEventListener:(_,fn)=>click=fn};
const $=()=>panel;
const press=id=>click({target:{closest:()=>({dataset:{activityRun:id}})}});
const load=async()=>{const page=await pages.activity(); panel.innerHTML=page.html; page.after()};
""" + activity + """
(async()=>{
  await load();
  assert(!panel.innerHTML.includes('data-activity-run="live"'));
  press('a');
  assert(panel.innerHTML.includes('aria-label="Restore Job"'));
  assert(panel.innerHTML.includes('aria-label="Archive Job"'));
  undo();
  assert(!panel.innerHTML.includes('Archived'));
  press('past');
  await load();
  assert(panel.innerHTML.includes('aria-label="Restore Log"'));
  assert(panel.innerHTML.includes('href="#/runs/past"'));
  press('past');
  assert(!panel.innerHTML.includes('Archived'));
  assert.equal(state.runs.length,3);
})().catch(e=>{console.error(e);process.exit(1)});
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
