"""Computer cards: one status, one main action per state, and a poll that never disturbs what the person is doing."""
import json
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"

STATE_SCRIPT = r"""
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/account.js');
const A = globalThis.Account;
const base = {id: 'm', name: 'Mac', online: true, reachable: true, api_version: 4, connection: {state: 'connected', checked_at: 1000},
  has_snapshot: true, snapshot_synced_at: 400, last_seen: 990};
const cases = JSON.parse(process.argv[2]);
const out = {};
for (const [name, extra, opts] of cases) {
  const m = {...base, ...extra};
  const s = A.machineState(m, {now: 1000, ...(opts || {})});
  out[name] = {id: s.id, label: s.label, primary: s.primary && (s.primary.action || s.primary.href), access: s.access, note: s.note || '',
    primaries: (A.renderMachines([m], {now: 1000, ...(opts?.browserFailed ? {troubleshoot: {machine: m}} : {})}).match(/class="btn small primary"/g) || []).length};
}
console.log(JSON.stringify({out, timeout: A.CHECK_TIMEOUT}));
"""

CASES = [
    ["connected", {}],
    ["checking", {"reachable": False, "connection": {"state": "checking", "checked_at": 995}}],
    ["repairing", {"reachable": False, "connection": {"state": "repairing", "checked_at": 995}}],
    ["pending", {"reachable": False, "connection_command_pending": True, "connection": {"state": "failed", "checked_at": 900}}],
    ["setup", {"reachable": False, "connection": {"state": "needs_setup", "checked_at": 995}}],
    ["setup_url", {"reachable": False, "connection": {"state": "needs_setup", "setup_url": "https://login.tailscale.com/f/funnel?node=abc"}}],
    ["failed", {"reachable": False, "connection": {"state": "failed", "checked_at": 995, "detail": "No route"}}],
    ["stuck_check", {"reachable": False, "connection": {"state": "checking", "checked_at": 1}}],
    ["offline_saved", {"online": False, "reachable": False}],
    ["offline_nothing", {"online": False, "reachable": False, "has_snapshot": False}],
    ["browser_failed", {}, {"browserFailed": True}],
    ["old_runner", {"api_version": 2, "version": "0.0.9"}],
]


def states():
    out = subprocess.run(["node", "-e", STATE_SCRIPT, str(STATIC), json.dumps(CASES)], check=True, capture_output=True, text=True, timeout=10)
    return json.loads(out.stdout)


class MachineStateTests(unittest.TestCase):
    def test_every_state_has_at_most_one_main_action_and_the_right_one(self):
        result = states()["out"]
        expected = {
            "connected": ("connected", "open"), "checking": ("connecting", None), "repairing": ("repairing", None),
            "pending": ("repairing", None), "setup": ("setup", "setup-funnel"),
            "setup_url": ("setup", "https://login.tailscale.com/f/funnel?node=abc"), "failed": ("unavailable", "repair-connection"),
            "stuck_check": ("unavailable", "repair-connection"), "offline_saved": ("offline", "open"),
            "offline_nothing": ("offline", None), "browser_failed": ("unavailable", "repair-connection"), "old_runner": ("connected", "open"),
        }
        for name, (state, primary) in expected.items():
            with self.subTest(name=name):
                self.assertEqual((result[name]["id"], result[name]["primary"]), (state, primary))
                self.assertEqual(result[name]["primaries"], 1 if primary else 0)

    def test_a_check_in_progress_is_never_presented_as_a_failure(self):
        result = states()["out"]
        for name in ("checking", "repairing", "pending"):
            self.assertIn(result[name]["label"], ("Checking connection", "Repairing connection"))
            self.assertNotIn("unavailable", result[name]["label"].lower())
            self.assertIsNone(result[name]["primary"])  # nothing to repair while it is being checked or repaired

    def test_a_check_that_never_finishes_ends_as_unavailable_with_a_fix(self):
        result = states()
        self.assertGreater(1000 - 1, result["timeout"])
        self.assertEqual(result["out"]["stuck_check"]["label"], "Connection unavailable")
        self.assertIn("didn't finish", result["out"]["stuck_check"]["note"])
        # An old finished result is not a stuck check: a connected computer stays connected.
        self.assertEqual(result["out"]["connected"]["label"], "Connected")

    def test_saved_work_is_reachable_offline_and_marked_read_only_and_possibly_old(self):
        result = states()["out"]
        self.assertEqual(result["offline_saved"]["access"], "saved")
        self.assertIn("read-only and may be out of date", result["offline_saved"]["note"])
        self.assertEqual(result["offline_nothing"]["access"], "none")
        self.assertNotIn("read-only", result["offline_nothing"]["note"])
        self.assertEqual(result["connected"]["access"], "live")
        # While it is merely being checked, saved work is still there (menu: View saved work).
        self.assertEqual(result["checking"]["access"], "saved")

    def test_connection_workspace_sync_and_readiness_are_reported_separately(self):
        result = states()["out"]
        self.assertEqual(result["connected"]["label"], "Connected")
        self.assertEqual(result["old_runner"]["label"], "Connected")  # being behind on updates is a note, not a connection fault
        self.assertIn("older Orchestrator (0.0.9)", result["old_runner"]["note"])


POLL_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/account.js');
const A = globalThis.Account;
const m = {id: 'mac', name: 'Mac', online: true, reachable: true, api_version: 4, connection: {state: 'connected'}, has_snapshot: true};
const NOW = Date.now() / 1000;
const renders = [], timers = [], calls = [], focused = [], entered = [];
const open = new Set(['mac:more']);
const details = [{dataset: {accountExpansion: 'mac:more'}, set open(v) { this._open = v; }, get open() { return this._open; }},
                 {dataset: {accountExpansion: 'add'}, set open(v) { this._open = v; }, get open() { return this._open; }}];
const summary = {matches: s => s === 'summary', parentElement: {dataset: {accountExpansion: 'mac:more'}}, focus: o => focused.push(o)};
const other = {matches: s => s === 'summary', parentElement: {dataset: {accountExpansion: 'add'}}, focus() { focused.push('wrong'); }};
let active = summary;
const view = {
  contains: () => false,
  querySelector: () => null,
  querySelectorAll: (sel) => sel === 'details[data-account-expansion][open]' ? details.filter(d => open.has(d.dataset.accountExpansion)).map(d => ({dataset: d.dataset}))
    : sel === 'details[data-account-expansion]' ? details : sel === 'summary, [data-account-action]' ? [other, summary] : [],
  set innerHTML(v) { renders.push(v); }, get innerHTML() { return renders.at(-1); }};
const context = {Account: A, view, accountScreenGeneration: 0, state: {project: {name: 'x'}, inbox_count: 0},
  stopAccountPoll() {}, signingIn: false, setHeader() {}, Notifications: {tabTitle: x => x},
  document: {title: '', get activeElement() { return active; }, body: {classList: {add() {}}, removeAttribute() {}},
    querySelector: q => q === '.account-card' ? {} : {classList: {add() {}}}},
  $: () => null, window: {}, getToken: () => 't', getBackendUrl: () => 'b', fetch: async () => ({ok: false}),
  setInterval: cb => { timers.push(cb); return 1; }, location: {hash: '#/computers'}, localStorage: {getItem: () => 'mac'},
  cpApi: async (path) => { calls.push(path); return {machines: [{...m, connection: {state: 'repairing', checked_at: NOW}, reachable: false}]}; },
  toast() {}, openAccount: async () => {}, enterMachine: async (machine) => entered.push(machine.id),
};
vm.createContext(context);
const source = fs.readFileSync(process.argv[1] + '/app.js', 'utf8');
vm.runInContext(source.slice(source.indexOf('function showAccountScreen('), source.indexOf('// The token is shown once')), context);
(async () => {
  context.showAccountScreen([m], '', null, {chosen: true});
  const before = renders.length;
  focused.length = 0;
  await timers[0]();
  const afterPoll = {redrawn: renders.length > before, menuOpen: details[0]._open, addOpen: details[1]._open, focused: [...focused], html: view.innerHTML};
  // The same machines again change nothing on screen.
  const again = renders.length;
  await timers[0]();
  const button = {disabled: false, dataset: {accountAction: 'open', id: 'mac', name: 'Mac'}, closest: () => null};
  await view.onclick({target: {closest: () => button}});
  console.log(JSON.stringify({afterPoll, secondPollRedraws: renders.length - again, entered}));
})().catch(e => { console.error(e); process.exitCode = 1; });
"""


class PollingTests(unittest.TestCase):
    def test_a_poll_redraw_keeps_open_menus_and_focus_and_unchanged_polls_redraw_nothing(self):
        out = subprocess.run(["node", "-e", POLL_SCRIPT, str(STATIC)], check=True, capture_output=True, text=True, timeout=10)
        result = json.loads(out.stdout)
        poll = result["afterPoll"]
        self.assertTrue(poll["redrawn"])
        self.assertIn("Repairing connection", poll["html"])  # the card followed the new state
        self.assertTrue(poll["menuOpen"])  # the open menu stayed open
        self.assertFalse(poll["addOpen"])
        self.assertEqual(poll["focused"], [{"preventScroll": True}])  # focus went back to the same control, not another
        self.assertEqual(result["secondPollRedraws"], 0)
        self.assertEqual(result["entered"], ["mac"])  # a computer can still be opened after polls

    def test_settings_details_and_help_are_dialogs_the_poll_does_not_redraw(self):
        js = (STATIC / "app.js").read_text()
        body = js[js.index("function showAccountScreen("):js.index("// The token is shown once")]
        for action in ("show-settings", "show-details", "show-help", "show-readiness"):
            self.assertIn(f'action === "{action}"', body)
        self.assertNotIn("data-account-role", body)  # nothing on the redrawn cards holds a selection


if __name__ == "__main__":
    unittest.main()
