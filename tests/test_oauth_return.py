"""Coming back from a provider's OAuth page: the code is found, kept, exchanged, and the result is said in the app."""
import shutil
import subprocess
import unittest
from pathlib import Path

from orchestrator import opencode_providers

STATIC = Path(__file__).resolve().parents[1] / 'orchestrator/web/static'


class NormalizeReturnTests(unittest.TestCase):
    def test_clean_return_is_unchanged(self):
        self.assertEqual(opencode_providers.normalize_openrouter_return('c1', 's1'), ('c1', 's1'))

    def test_code_glued_onto_state_is_split_back_out(self):
        self.assertEqual(opencode_providers.normalize_openrouter_return('', 's1?code=c1'), ('c1', 's1'))
        self.assertEqual(opencode_providers.normalize_openrouter_return('', 's1&code=c1'), ('c1', 's1'))

    def test_a_real_code_wins_over_a_glued_one(self):
        self.assertEqual(opencode_providers.normalize_openrouter_return('real', 's1?code=other'), ('real', 's1'))

    def test_missing_values_stay_empty(self):
        self.assertEqual(opencode_providers.normalize_openrouter_return('', ''), ('', ''))
        self.assertEqual(opencode_providers.normalize_openrouter_return('', 's1?foo=bar'), ('', 's1'))

    def test_state_travels_as_its_own_parameter_and_the_callback_has_no_query(self):
        import urllib.parse
        started = opencode_providers.start_openrouter_oauth('https://app.example/openrouter-auth.html')
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(started['auth_url']).query)
        self.assertEqual(qs['callback_url'], ['https://app.example/openrouter-auth.html'])
        self.assertEqual(qs['state'], [started['state']])
        opencode_providers.pop_openrouter_oauth_context(started['state'])

    def test_a_python_with_no_certificate_authorities_uses_certifi_and_still_verifies(self):
        import ssl
        from unittest import mock
        empty = mock.Mock(spec=ssl.SSLContext)
        empty.cert_store_stats.return_value = {"x509_ca": 0}
        made = []
        real = ssl.create_default_context
        def fake(*a, **kw):
            made.append(kw)
            return empty if not kw else real(*a, **kw)
        with mock.patch("ssl.create_default_context", side_effect=fake):
            ctx = opencode_providers._tls_context()
        self.assertEqual(made[-1].get("cafile") is not None, True, "fell back to the certifi bundle")
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_the_system_certificates_are_used_when_python_has_them(self):
        import ssl
        from unittest import mock
        full = mock.Mock(spec=ssl.SSLContext)
        full.cert_store_stats.return_value = {"x509_ca": 120}
        with mock.patch("ssl.create_default_context", return_value=full) as make:
            self.assertIs(opencode_providers._tls_context(), full)
        make.assert_called_once_with()

    def test_glued_return_still_exchanges_against_the_stored_state(self):
        started = opencode_providers.start_openrouter_oauth('https://app.example/openrouter-auth.html', return_hash='/config/ai')
        code, state = opencode_providers.normalize_openrouter_return('', started['state'] + '?code=abc')
        self.assertEqual((code, state), ('abc', started['state']))
        self.assertIn(state, opencode_providers._PKCE_PENDING)
        opencode_providers.pop_openrouter_oauth_context(state)


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class OAuthReturnScriptTests(unittest.TestCase):
    def run_node(self, body: str):
        script = """
const assert = require('node:assert/strict');
globalThis.window = globalThis;
require(process.argv[1] + '/oauth-return.js');
const R = globalThis.OAuthReturn;
const store = () => { const m = new Map(); return { getItem: (k) => m.has(k) ? m.get(k) : null, setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) }; };
""" + body
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)

    def test_clean_return_is_read(self):
        self.run_node("""
assert.deepEqual(R.parse('?oc_oauth=openrouter&state=S&code=C', 'openrouter'),
  { provider: 'openrouter', code: 'C', state: 'S', error: '', error_description: '' });
""")

    def test_code_glued_onto_state_or_marker_is_still_read(self):
        self.run_node("""
assert.equal(R.parse('?oc_oauth=openrouter&state=S?code=C', 'openrouter').code, 'C');
assert.equal(R.parse('?oc_oauth=openrouter&state=S?code=C', 'openrouter').state, 'S');
const m = R.parse('?oc_oauth=openrouter?code=C&state=S', 'openrouter');
assert.equal(m.code, 'C'); assert.equal(m.state, 'S');
""")

    def test_cancel_and_other_pages_are_told_apart(self):
        self.run_node("""
const denied = R.parse('?oc_oauth=openrouter&state=S&error=access_denied&error_description=No', 'openrouter');
assert.equal(denied.error, 'access_denied'); assert.equal(denied.error_description, 'No'); assert.equal(denied.code, '');
assert.equal(R.parse('?machine=abc', 'openrouter'), null);
assert.equal(R.parse('', 'openrouter'), null);
assert.equal(R.parse('?oc_oauth=other&code=C', 'openrouter'), null);
// a return with no code at all is still a return, so the person is told it failed instead of landing on Home unexplained
assert.equal(R.parse('?oc_oauth=openrouter', 'openrouter').code, '');
""")

    def test_address_is_cleaned_but_unrelated_parameters_stay(self):
        self.run_node("""
assert.equal(R.cleanSearch('?oc_oauth=openrouter&state=S&code=C'), '');
assert.equal(R.cleanSearch('?oc_oauth=openrouter&state=S?code=C'), '');
assert.equal(R.cleanSearch('?machine=m1&oc_oauth=openrouter&state=S&code=C'), '?machine=m1');
""")

    def test_return_survives_a_reload_but_not_forever_and_only_once(self):
        self.run_node("""
const s = store();
const pending = R.parse('?oc_oauth=openrouter&state=S&code=C', 'openrouter');
assert.equal(R.load('openrouter', s), null);
R.save('openrouter', pending, s);
assert.deepEqual(R.load('openrouter', s), pending);
assert.equal(R.load('openrouter', s, Date.now() + 11 * 60 * 1000), null, 'stale returns are dropped');
R.clear('openrouter', s);
assert.equal(R.load('openrouter', s), null);
s.setItem(R.KEY + ':openrouter', '{not json');
assert.equal(R.load('openrouter', s), null, 'unreadable storage is ignored');
const blocked = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); }, removeItem() { throw new Error('blocked'); } };
R.save('openrouter', pending, blocked); R.clear('openrouter', blocked); assert.equal(R.load('openrouter', blocked), null);
assert.deepEqual(R.waiting(blocked), []);
""")

    def test_each_provider_keeps_its_own_waiting_return(self):
        self.run_node("""
const s = store();
assert.deepEqual(R.waiting(s), []);
R.save('slack', { code: 's' }, s); R.save('figma', { code: 'f' }, s);
assert.deepEqual(R.waiting(s).sort(), ['figma', 'slack']);
R.clear('slack', s);
assert.deepEqual(R.waiting(s), ['figma']);
assert.deepEqual(R.load('figma', s), { code: 'f' });
assert.deepEqual(R.waiting(s, Date.now() + 11 * 60 * 1000), []);
""")

    def test_where_a_person_set_off_from_is_remembered_until_finished(self):
        self.run_node("""
const s = store();
assert.deepEqual(R.started('trello', s), {});
R.begin('trello', { returnTo: 'new' }, s);
assert.deepEqual(R.started('trello', s), { returnTo: 'new' });
R.finished('trello', s);
assert.deepEqual(R.started('trello', s), {});
""")

    def test_every_ending_is_said_in_the_app(self):
        self.run_node("""
let o = R.outcome('OpenRouter', { ok: true, param: 'oc_notice', message: 'OpenRouter connected and ready', return_hash: '/config/ai' });
assert.deepEqual(o, { ok: true, message: 'OpenRouter connected and ready', hash: '/config/ai' });
o = R.outcome('OpenRouter', { ok: false, param: 'oc_error', message: 'OpenRouter authorization was cancelled.', return_hash: 'jobs/j1' });
assert.equal(o.ok, false); assert.equal(o.hash, '/jobs/j1'); assert.match(o.message, /cancelled/);
// connected, but the job it was started from did not resume: still shown as a problem
o = R.outcome('OpenRouter', { ok: true, param: 'oc_error', message: 'Connected OpenRouter, but the job did not resume: x' });
assert.equal(o.ok, false); assert.equal(o.hash, '/config/ai');
// the request itself failed (offline Mac, expired session)
o = R.outcome('OpenRouter', null, new Error('Computer is offline'));
assert.deepEqual(o, { ok: false, message: 'Computer is offline', hash: '/config/ai' });
o = R.outcome('OpenRouter', null, {});
assert.match(o.message, /Could not complete OpenRouter/);
// a reply with nothing in it still says something
assert.match(R.outcome('OpenRouter', {}).message, /connected/);
assert.match(R.outcome('OpenRouter', { ok: false }).message, /failed/);
// return address never carries a query that would replay a message
assert.equal(R.outcome('OpenRouter', { ok: true, return_hash: '/jobs/j1?oc_notice=x' }).hash, '/jobs/j1');
""")


class ReturnPageTests(unittest.TestCase):
    """Every page a provider sends people back to must hand the result to the shared store, errors included."""

    def test_return_pages_load_the_module_and_have_no_inline_script(self):
        for page in ('figma-auth.html', 'trello-auth.html', 'email-auth.html', 'slack-auth.html', 'openrouter-auth.html'):
            html = (STATIC / page).read_text()
            self.assertLess(html.index('oauth-return.js'), html.index('-auth.js'), page)
            self.assertNotRegex(html, r'<script(?![^>]*\bsrc=)', page)  # the server's policy blocks inline scripts

    def test_return_scripts_save_to_the_shared_store_and_not_old_keys(self):
        for name, provider in (('figma-auth.js', 'figma'), ('trello-auth.js', 'trello'), ('email-auth.js', 'provider')):
            js = (STATIC / name).read_text()
            self.assertIn('OAuthReturn.save(', js, name)
            self.assertNotIn('orchestrator_figma_auth', js)
            self.assertNotIn('orchestrator_trello_token', js)
            self.assertNotIn('_result`', js)

    def test_a_cancelled_or_empty_return_is_still_handed_to_the_app(self):
        # Previously these stopped on a dead-end page; now the app is told so it can say what happened.
        figma = (STATIC / 'figma-auth.js').read_text()
        self.assertIn('error:', figma)
        self.assertNotIn('Go back and try again', figma)
        trello = (STATIC / 'trello-auth.js').read_text()
        self.assertIn('token: token', trello)


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class OpenRouterReturnTests(unittest.TestCase):
    """OpenRouter comes back to an address with no query string. Whatever it adds (or doesn't) must still finish the connection."""

    PAGE = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const dir = process.argv[1];
const norm = (v) => JSON.parse(JSON.stringify(v));
function visit(search, begun, blocked) {
  const m = new Map();
  const storage = { getItem: (k) => m.has(k) ? m.get(k) : null, setItem: (k, v) => { if (blocked) throw new Error('blocked'); m.set(k, String(v)); }, removeItem: (k) => m.delete(k) };
  const status = { textContent: '' };
  let replaced = null;
  const sb = { location: { search, replace: (u) => { replaced = u; } }, sessionStorage: storage, document: { getElementById: () => status }, URLSearchParams, console };
  sb.window = sb;
  vm.createContext(sb);
  vm.runInContext(fs.readFileSync(dir + '/oauth-return.js', 'utf8'), sb);
  if (begun) sb.OAuthReturn.begin('openrouter', { state: begun });
  vm.runInContext(fs.readFileSync(dir + '/openrouter-auth.js', 'utf8'), sb);
  return { saved: norm(sb.OAuthReturn.load('openrouter')), replaced, status: status.textContent, startedAfter: norm(sb.OAuthReturn.started('openrouter')) };
}
"""

    def run_node(self, body: str):
        subprocess.run(['node', '-e', self.PAGE + body, str(STATIC)], check=True, timeout=10)

    def test_a_normal_return_is_handed_to_the_app_and_goes_back_to_it(self):
        self.run_node("""
const r = visit('?code=C1&state=S1', 'S1');
assert.deepEqual(r.saved, { provider: 'openrouter', code: 'C1', state: 'S1', error: '', error_description: '' });
assert.equal(r.replaced, './#/config/ai');
assert.deepEqual(r.startedAfter, {}, 'the remembered start is used up');
""")

    def test_a_bare_code_is_matched_to_the_request_remembered_before_leaving(self):
        # The case that left people on Home: nothing but `?code=` came back, so no marker and no state to read.
        self.run_node("""
const r = visit('?code=C1', 'S1');
assert.equal(r.saved.code, 'C1');
assert.equal(r.saved.state, 'S1');
assert.equal(r.replaced, './#/config/ai');
""")

    def test_a_code_glued_onto_the_state_is_still_read(self):
        self.run_node("""
const r = visit('?state=S1?code=C1');
assert.equal(r.saved.code, 'C1');
assert.equal(r.saved.state, 'S1');
""")

    def test_saying_no_or_returning_with_nothing_is_still_reported_for_the_right_request(self):
        self.run_node("""
for (const search of ['', '?error=access_denied&error_description=Nope']) {
  const r = visit(search, 'S1');
  assert.equal(r.saved.code, '');
  assert.equal(r.saved.state, 'S1');
  assert.equal(r.replaced, './#/config/ai', 'the app is told, not a dead end page');
}
assert.equal(visit('?error=access_denied&error_description=Nope', 'S1').saved.error_description, 'Nope');
""")

    def test_blocked_storage_is_said_plainly_instead_of_returning_to_a_silent_home(self):
        self.run_node("""
const r = visit('?code=C1&state=S1', 'S1', true);
assert.equal(r.saved, null);
assert.equal(r.replaced, null);
assert.match(r.status, /Allow browser storage/);
""")

    def test_the_hosted_app_sends_a_clean_address_and_state_whichever_form_the_mac_used(self):
        self.run_node("""
const sb = { URL, console, Account: { isHosted: () => true }, location: { origin: 'https://app.example' } };
sb.window = sb;
vm.createContext(sb);
vm.runInContext(fs.readFileSync(dir + '/opencode-connect.js', 'utf8'), sb);
const back = (url, answer, hosted = true) => { sb.Account.isHosted = () => hosted; const r = sb.OpenCodeConnect.hostedReturn(url, answer); const u = new URL(r.url); return { cb: u.searchParams.get('callback_url'), state: u.searchParams.get('state'), returned: r.state, whole: r.url }; };
const enc = encodeURIComponent;
// An up to date Mac: state is its own parameter.
let r = back('https://openrouter.ai/auth?callback_url=' + enc('https://mac.example/api/opencode/openrouter/callback') + '&code_challenge=x&state=S1', 'S1');
assert.deepEqual([r.cb, r.state, r.returned], ['https://app.example/openrouter-auth.html', 'S1', 'S1']);
// A Mac that hasn't updated yet: state folded into the callback address, which the hosted app replaces.
r = back('https://openrouter.ai/auth?callback_url=' + enc('https://app.example/?oc_oauth=openrouter&state=S2') + '&code_challenge=x');
assert.deepEqual([r.cb, r.state, r.returned], ['https://app.example/openrouter-auth.html', 'S2', 'S2']);
assert.ok(!r.cb.includes('?'));
// The Mac saw no Origin and named itself: the app still comes back to itself, never to the Mac's address.
r = back('https://openrouter.ai/auth?callback_url=' + enc('http://127.0.0.1:8765/api/opencode/openrouter/callback?state=S3'));
assert.equal(r.cb, 'https://app.example/openrouter-auth.html');
// Not the hosted app: the address is left as the Mac gave it.
r = back('https://openrouter.ai/auth?callback_url=' + enc('http://127.0.0.1:8765/api/opencode/openrouter/callback') + '&state=S4', '', false);
assert.equal(r.cb, 'http://127.0.0.1:8765/api/opencode/openrouter/callback');
assert.equal(r.returned, 'S4');
""")


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class CompletionRunnerTests(unittest.TestCase):
    """Run app.js's real return handlers against a fake backend and storage."""

    def run_node(self, body: str):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const dir = process.argv[1];
const app = fs.readFileSync(dir + '/app.js', 'utf8');
const start = app.indexOf('const RETURN_LABEL');
const end = app.indexOf('if (signingIn) showSigningIn();');
assert.ok(start > 0 && end > start, 'return handlers not found in app.js');
const store = new Map();
const sessionStorage = { getItem: (k) => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };
const ctx = { console, sessionStorage, location: { hash: '#/', search: '' }, window: null, calls: [], toasts: [], replies: {}, failWith: {} };
ctx.window = ctx; ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(dir + '/oauth-return.js', 'utf8'), ctx);
ctx.api = async (path, opts) => {
  ctx.calls.push({ path, body: opts && opts.body });
  if (ctx.failWith[path]) throw Object.assign(new Error(ctx.failWith[path].message), { status: ctx.failWith[path].status });
  return ctx.replies[path] || {};
};
ctx.toast = (message, bad) => ctx.toasts.push({ message, bad: Boolean(bad) });
vm.runInContext(app.slice(start, end), ctx);
const run = (code) => vm.runInContext(code, ctx);
const same = (actual, expected) => assert.deepEqual(JSON.parse(JSON.stringify(actual)), expected); // sandbox objects have another prototype
(async () => {
""" + body + "\n})().catch((e) => { console.error(e); process.exit(1); });"
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=15)

    def test_openrouter_success_goes_back_and_says_so(self):
        self.run_node("""
ctx.replies['ai-providers/opencode/connect'] = { ok: true, param: 'oc_notice', message: 'OpenRouter connected and ready', return_hash: '/config/ai' };
run("OAuthReturn.save('openrouter', { code: 'C', state: 'S', error: '', error_description: '' })");
assert.equal(await run('completePendingReturns()'), true);
assert.equal(ctx.location.hash, '#/config/ai');
same(ctx.toasts, [{ message: 'OpenRouter connected and ready', bad: false }]);
assert.equal(ctx.calls[0].body.code, 'C'); assert.equal(ctx.calls[0].body.state, 'S');
assert.equal(run('OAuthReturn.waiting().length'), 0, 'finished returns are not replayed');
assert.equal(await run('completePendingReturns()'), false);
""")

    def test_openrouter_cancel_and_backend_failure_are_errors(self):
        self.run_node("""
ctx.replies['ai-providers/opencode/connect'] = { ok: false, param: 'oc_error', message: 'OpenRouter authorization was cancelled.', return_hash: '/jobs/j1' };
run("OAuthReturn.save('openrouter', { code: '', state: 'S', error: 'access_denied', error_description: '' })");
await run('completePendingReturns()');
assert.equal(ctx.location.hash, '#/jobs/j1');
same(ctx.toasts.pop(), { message: 'OpenRouter authorization was cancelled.', bad: true });
ctx.failWith['ai-providers/opencode/connect'] = { message: 'Computer is offline' };
run("OAuthReturn.save('openrouter', { code: 'C', state: 'S' })");
await run('completePendingReturns()');
assert.equal(ctx.location.hash, '#/config/ai');
same(ctx.toasts.pop(), { message: 'Computer is offline', bad: true });
""")

    def test_signed_out_return_waits_for_sign_in_instead_of_being_lost(self):
        self.run_node("""
ctx.failWith['ai-providers/opencode/connect'] = { message: 'Locked', status: 401 };
run("OAuthReturn.save('openrouter', { code: 'C', state: 'S' })");
ctx.location.hash = '#/';
assert.equal(await run('completePendingReturns()'), false);
assert.equal(ctx.location.hash, '#/', 'no navigation while locked');
same(ctx.toasts, []);
same(run('OAuthReturn.waiting()'), ['openrouter']);
delete ctx.failWith['ai-providers/opencode/connect'];
ctx.replies['ai-providers/opencode/connect'] = { ok: true, message: 'OpenRouter connected and ready', return_hash: '/config/ai' };
assert.equal(await run('completePendingReturns()'), true);
assert.equal(ctx.toasts[0].bad, false);
""")

    def test_figma_exchanges_code_with_the_saved_verifier_and_reports(self):
        self.run_node("""
run("sessionStorage.setItem('orchestrator_figma_pkce', JSON.stringify({ verifier: 'V', state: 'S', clientId: 'cid', returnTo: '' }))");
ctx.replies['integrations'] = { integrations: [{ id: 'figma', authorize_key: 'cid' }] };
ctx.replies['integrations/figma/connect'] = { who: 'Ada' };
run("OAuthReturn.save('figma', { code: 'C', state: 'S', error: '', redirectUri: 'https://app/figma-auth.html' })");
await run('completePendingReturns()');
const connect = ctx.calls.find((c) => c.path === 'integrations/figma/connect');
same(connect.body.values, { code: 'C', code_verifier: 'V', redirect_uri: 'https://app/figma-auth.html', client_id: 'cid' });
assert.equal(ctx.location.hash, '#/connections');
same(ctx.toasts, [{ message: 'Figma connected as Ada', bad: false }]);
assert.equal(run("sessionStorage.getItem('orchestrator_figma_pkce')"), null);
""")

    def test_figma_resumes_the_new_job_draft_it_started_from(self):
        self.run_node("""
run("sessionStorage.setItem('orchestrator_figma_pkce', JSON.stringify({ verifier: 'V', state: 'S', clientId: 'cid', returnTo: 'new' }))");
ctx.replies['integrations'] = { integrations: [] };
run("OAuthReturn.save('figma', { code: 'C', state: 'S', redirectUri: 'r' })");
await run('completePendingReturns()');
assert.equal(ctx.location.hash, '#/new?resume_draft=1');
""")

    def test_figma_denied_missing_code_and_state_mismatch_never_call_the_backend(self):
        self.run_node("""
run("sessionStorage.setItem('orchestrator_figma_pkce', JSON.stringify({ verifier: 'V', state: 'S', clientId: 'cid' }))");
run("OAuthReturn.save('figma', { code: '', state: '', error: 'access_denied', redirectUri: 'r' })");
await run('completePendingReturns()');
assert.match(ctx.toasts.pop().message, /canceled or failed: access_denied/);
run("OAuthReturn.save('figma', { code: '', state: 'S', error: '', redirectUri: 'r' })");
await run('completePendingReturns()');
assert.match(ctx.toasts.pop().message, /didn't send an authorization code/);
run("sessionStorage.setItem('orchestrator_figma_pkce', JSON.stringify({ verifier: 'V', state: 'S' }))");
run("OAuthReturn.save('figma', { code: 'C', state: 'OTHER', redirectUri: 'r' })");
await run('completePendingReturns()');
const last = ctx.toasts.pop();
assert.equal(last.bad, true); assert.match(last.message, /did not match/);
same(ctx.calls, []);
assert.equal(ctx.location.hash, '#/connections');
""")

    def test_trello_saves_the_token_and_returns_where_it_started(self):
        self.run_node("""
run("OAuthReturn.begin('trello', { returnTo: 'new' })");
ctx.replies['integrations'] = { integrations: [{ id: 'trello', authorize_key: 'KEY' }] };
ctx.replies['integrations/trello/connect'] = { who: 'Ada' };
run("OAuthReturn.save('trello', { token: 'TOK' })");
await run('completePendingReturns()');
same(ctx.calls.find((c) => c.path === 'integrations/trello/connect').body, { values: { key: 'KEY', token: 'TOK' } });
assert.equal(ctx.location.hash, '#/new?resume_draft=1');
same(ctx.toasts, [{ message: 'Trello connected as Ada', bad: false }]);
same(run("OAuthReturn.started('trello')"), {});
""")

    def test_trello_without_a_token_or_app_key_is_said_plainly(self):
        self.run_node("""
run("OAuthReturn.save('trello', { token: '' })");
await run('completePendingReturns()');
same(ctx.toasts.pop(), { message: "Trello didn't send a token. Try connecting again.", bad: true });
ctx.replies['integrations'] = { integrations: [{ id: 'trello' }] };
run("OAuthReturn.save('trello', { token: 'TOK' })");
await run('completePendingReturns()');
assert.equal(ctx.toasts.pop().bad, true);
assert.equal(ctx.calls.some((c) => c.path === 'integrations/trello/connect'), false);
""")

    def test_slack_and_email_complete_on_the_alerts_pages_they_started_from(self):
        self.run_node("""
run("OAuthReturn.save('slack', { state: 'S', code: 'C', canceled: false, page: 'alerts' })");
await run('completePendingReturns()');
same(ctx.calls[0], { path: 'config/webhook/complete', body: { state: 'S', code: 'C', canceled: false } });
assert.equal(ctx.location.hash, '#/config/alerts');
same(ctx.toasts.pop(), { message: 'Slack connected.', bad: false });
run("OAuthReturn.save('email', { state: 'S', code: 'C', canceled: false, page: 'email' })");
await run('completePendingReturns()');
assert.equal(ctx.calls[1].path, 'config/email/complete');
assert.equal(ctx.location.hash, '#/config/email');
same(ctx.toasts.pop(), { message: 'Email connected.', bad: false });
""")

    def test_slack_cancel_and_server_rejection_are_errors(self):
        self.run_node("""
run("OAuthReturn.save('slack', { state: 'S', code: null, canceled: true, page: 'alerts' })");
await run('completePendingReturns()');
same(ctx.toasts.pop(), { message: 'Slack connection was canceled. Try connecting again.', bad: true });
same(ctx.calls, []);
ctx.failWith['config/webhook/complete'] = { message: 'State expired' };
run("OAuthReturn.save('slack', { state: 'S', code: 'C', canceled: false, page: 'alerts' })");
await run('completePendingReturns()');
same(ctx.toasts.pop(), { message: 'State expired', bad: true });
assert.equal(ctx.location.hash, '#/config/alerts');
""")

    def test_several_returns_at_once_are_each_reported(self):
        self.run_node("""
ctx.replies['config/webhook/complete'] = {}; ctx.replies['config/email/complete'] = {};
run("OAuthReturn.save('slack', { state: 'S', code: 'C', canceled: false, page: 'alerts' })");
run("OAuthReturn.save('email', { state: 'S', code: 'C', canceled: false, page: 'alerts' })");
await run('completePendingReturns()');
same(ctx.toasts.map((t) => t.message).sort(), ['Email connected.', 'Slack connected.']);
""")


class AppWiringTests(unittest.TestCase):
    """app.js must use the shared module rather than re-parsing addresses, and load it before the app."""

    def test_page_loads_the_module_before_app_js(self):
        html = (STATIC / 'index.html').read_text()
        self.assertIn('oauth-return.js', html)
        self.assertLess(html.index('oauth-return.js'), html.index('src="app.js"'))

    def test_app_finishes_every_return_in_one_place(self):
        app = (STATIC / 'app.js').read_text()
        self.assertIn('OAuthReturn.parse(location.search, "openrouter")', app)
        self.assertIn('OAuthReturn.waiting().length', app)  # a return waiting keeps the app off Home on load
        self.assertEqual(app.count('await completePendingReturns();'), 2)  # after sign-in, and on load
        self.assertNotIn('orchestrator_figma_auth', app)
        self.assertNotIn('orchestrator_trello_token', app)
        self.assertNotIn('_result`', app)  # the old per-page Slack/email pickup


if __name__ == '__main__':
    unittest.main()
