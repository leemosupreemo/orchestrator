"""The Computers list says what each computer can offer and what would slow it down, from its inventory summary."""
import json
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
SCRIPT = r"""
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/account.js');
const A = globalThis.Account;
const inv = JSON.parse(process.argv[2]);
const machine = {id: 'm', name: 'Air', online: true, reachable: true, api_version: 4, connection: {state: 'connected'}, inventory: inv};
console.log(JSON.stringify({
  lines: A.offerLines(inv, 1000),
  stale: A.offerLines(inv, 1000 + 16 * 60),
  html: A.renderMachines([machine], {now: 1000}),
  offline: A.renderMachines([{...machine, online: false, reachable: false}], {now: 1000}),
}));
"""

HEALTHY = {"at": 990, "chip": "M1", "cores": 8, "memory_gb": 16.0, "memory_pressure": "normal", "swapping": False,
           "thermal": "nominal", "power": "ac", "battery": 80, "low_power": False, "disk_free_gb": 44.2,
           "busy": {"builds": 0, "simulators": 0, "unity_editors": 0},
           "tools": [{"id": "claude", "kind": "paid", "signed_in": True, "pool": "auto"},
                     {"id": "codex", "kind": "paid", "signed_in": True, "pool": "auto"},
                     {"id": "ollama", "kind": "local", "signed_in": True, "pool": "local"}],
           "local_models": {"installed": 6, "loaded_gb": 0.0}}


def render(inventory):
    out = subprocess.run(["node", "-e", SCRIPT, str(STATIC), json.dumps(inventory)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


class ComputerOfferTests(unittest.TestCase):
    def test_a_healthy_computer_says_what_it_offers_and_nothing_else(self):
        r = render(HEALTHY)
        self.assertEqual(r["lines"]["offer"], "M1 · 8 cores · 16 GB memory · Claude, Codex · Ollama (6 local models) · 44 GB free")
        self.assertEqual(r["lines"]["problems"], [])
        self.assertIn('<p class="muted account-machine-offer">M1 · 8 cores', r["html"])
        self.assertNotIn("account-machine-problems", r["html"])

    def test_what_would_slow_it_down_or_stop_it_is_said_plainly(self):
        r = render({**HEALTHY, "memory_pressure": "warning", "swapping": True, "thermal": "throttled", "power": "battery",
                    "battery": 27, "low_power": True, "disk_free_gb": 9.6, "busy": {"builds": 2, "unity_editors": 1},
                    "tools": HEALTHY["tools"] + [{"id": "gemini", "kind": "paid", "signed_in": False, "pool": None}]})
        self.assertEqual(r["lines"]["problems"], [
            "Memory is under pressure", "Swapping to disk", "Slowed down by heat", "On battery (27%)", "Low Power Mode is on",
            "Only 10 GB of disk free", "2 builds running", "Unity is open", "Gemini CLI isn't signed in"])
        self.assertIn('<p class="account-machine-problems">Memory is under pressure · Swapping to disk', r["html"])

    def test_old_or_missing_summaries_and_offline_computers_show_nothing(self):
        r = render(HEALTHY)
        self.assertEqual(r["stale"], {"offer": "", "problems": []})
        self.assertNotIn("account-machine-offer", r["offline"])
        self.assertEqual(render({})["lines"], {"offer": "", "problems": []})

    def test_no_signed_in_tool_is_said(self):
        r = render({**HEALTHY, "tools": []})
        self.assertIn("No AI tool signed in", r["lines"]["offer"])

    def test_names_from_the_computer_are_escaped(self):
        r = render({**HEALTHY, "chip": "<img src=x onerror=evil()>"})
        self.assertNotIn("<img src=x", r["html"])


if __name__ == "__main__":
    unittest.main()


GROUP_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/account.js');
const A = globalThis.Account;
const tools = (pool) => [{id: 'agy', kind: 'free_capped', signed_in: true, pool},
                         {id: 'claude', kind: 'paid', signed_in: true, pool: 'auto'},
                         {id: 'ollama', kind: 'local', signed_in: true, pool: 'local'}];
const inv = (pool) => ({at: 990, tools: tools(pool)});
const pro = {id: 'p', name: 'Pro', online: true, reachable: true, api_version: 4, connection: {state: 'connected'}, inventory: inv('unknown')};
const air = {...pro, id: 'a', name: 'Air', inventory: inv('unknown')};
const mini = {...pro, id: 'm', name: 'Mini', online: false};
const grouped = [{...pro, inventory: inv('manual'), pool_groups: {agy: 'g1'}}, {...air, inventory: inv('manual'), pool_groups: {agy: 'g1'}}];
if (process.argv[2] === 'render') {
  console.log(JSON.stringify({
    rows: A.subscriptionRows([pro, air, mini], 1000),
    grouped: A.subscriptionRows(grouped, 1000),
    single: A.subscriptionRows([pro], 1000),
    stale: A.subscriptionRows([pro, air], 1000 + 16 * 60),
    html: A.renderMachines([pro, air], {now: 1000}),
    groupedHtml: A.renderMachines(grouped, {now: 1000}),
  }));
} else {
  const calls = [], opened = [], toasts = [], renders = [];
  const view = {contains: () => false, querySelector: () => null, querySelectorAll: () => [],
    set innerHTML(value) {renders.push(value);}, get innerHTML() {return renders.at(-1);}};
  const context = {Account: A, view, accountScreenGeneration: 0, state: {project: {name: 'x'}, inbox_count: 0},
    stopAccountPoll() {}, signingIn: false, setHeader() {}, Notifications: {tabTitle: x => x},
    document: {title: '', activeElement: null, body: {classList: {add() {}}, removeAttribute() {}},
      querySelector: q => q === '.account-card' ? {} : {classList: {add() {}}}},
    $: () => null, window: {}, getToken: () => 't', getBackendUrl: () => 'b', fetch: async () => ({ok: false}),
    setInterval: () => 1, location: {hash: '#/computers'}, localStorage: {getItem: () => 'p'},
    cpApi: async (path, options) => { calls.push({path, body: options.body}); return {ok: true}; },
    toast: (text) => toasts.push(text), openAccount: async (o) => { opened.push(o); }, enterMachine: async () => {},
  };
  vm.createContext(context);
  const source = fs.readFileSync(process.argv[1] + '/app.js', 'utf8');
  vm.runInContext(source.slice(source.indexOf('function showAccountScreen('), source.indexOf('// The token is shown once')), context);
  (async () => {
    context.showAccountScreen([pro, air], '', null, {chosen: true});
    const button = {disabled: false, dataset: {accountAction: process.argv[2], tool: 'agy', ids: 'p,a'}};
    await view.onclick({target: {closest: () => button}});
    console.log(JSON.stringify({calls, opened, toasts}));
  })().catch(error => { console.error(error); process.exitCode = 1; });
}
"""


def group_ui(scenario):
    out = subprocess.run(["node", "-e", GROUP_SCRIPT, str(STATIC), scenario], capture_output=True, text=True, check=True, timeout=10)
    return json.loads(out.stdout)


class SubscriptionGroupTests(unittest.TestCase):
    def test_an_unrecognised_tool_on_two_online_computers_asks_whether_they_share_it(self):
        r = group_ui("render")
        self.assertEqual(r["rows"], [{"tool": "agy", "label": "Antigravity", "shared": False,
                                      "machines": [{"id": "p", "name": "Pro"}, {"id": "a", "name": "Air"}]}])
        self.assertIn("Antigravity on Pro and Air: <strong>not shared</strong>", r["html"])
        self.assertIn('data-account-action="pool-link" data-tool="agy" data-ids="p,a">Same subscription', r["html"])
        self.assertIn('data-account-expansion="subscriptions" open', r["html"])  # open while something isn't shared

    def test_grouped_computers_say_so_and_offer_to_separate(self):
        r = group_ui("render")
        self.assertTrue(r["grouped"][0]["shared"])
        self.assertIn("<strong>same subscription</strong>", r["groupedHtml"])
        self.assertIn('data-account-action="pool-unlink"', r["groupedHtml"])
        self.assertNotIn('data-account-expansion="subscriptions" open', r["groupedHtml"])

    def test_detected_and_local_tools_one_computer_or_old_reports_ask_nothing(self):
        r = group_ui("render")
        self.assertEqual([row["tool"] for row in r["rows"]], ["agy"])  # not Claude (detected) or Ollama (local)
        self.assertEqual((r["single"], r["stale"]), ([], []))

    def test_the_buttons_link_and_unlink_through_the_account(self):
        for action, path in (("pool-link", "pools/link"), ("pool-unlink", "pools/unlink")):
            with self.subTest(action=action):
                r = group_ui(action)
                self.assertEqual(r["calls"], [{"path": path, "body": {"tool": "agy", "machine_ids": ["p", "a"]}}])
                self.assertEqual(r["opened"], [{"list": True}])
                self.assertEqual(len(r["toasts"]), 1)


ROLE_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
require(process.argv[1] + '/html.js'); require(process.argv[1] + '/account.js');
const A = globalThis.Account;
const air = {id: 'a', name: 'Air', online: true, reachable: true, api_version: 4, connection: {state: 'connected'}};
if (process.argv[2] === 'render') {
  console.log(JSON.stringify({unset: A.roleControl(air), background: A.roleControl({...air, role: 'background'}),
    card: A.renderMachines([air], {now: 1})}));
} else {
  const calls = [], toasts = [], renders = [];
  const view = {contains: () => false, querySelector: () => null, querySelectorAll: () => [], set innerHTML(v) { renders.push(v); }, get innerHTML() { return renders.at(-1); }};
  const context = {Account: A, view, accountScreenGeneration: 0, state: {project: {name: 'x'}, inbox_count: 0},
    stopAccountPoll() {}, signingIn: false, setHeader() {}, Notifications: {tabTitle: x => x},
    document: {title: '', activeElement: null, body: {classList: {add() {}}, removeAttribute() {}}, querySelector: q => q === '.account-card' ? {} : {classList: {add() {}}}},
    $: () => null, window: {}, getToken: () => 't', getBackendUrl: () => 'b', fetch: async () => ({ok: false}),
    setInterval: () => 1, location: {hash: '#/computers'}, localStorage: {getItem: () => 'a'},
    cpApi: async (path, options) => { calls.push({path, body: options.body}); if (process.argv[2] === 'fail') throw new Error('No'); return {ok: true}; },
    toast: (text) => toasts.push(text), openAccount: async () => {}, enterMachine: async () => {},
  };
  vm.createContext(context);
  const source = fs.readFileSync(process.argv[1] + '/app.js', 'utf8');
  vm.runInContext(source.slice(source.indexOf('function showAccountScreen('), source.indexOf('// The token is shown once')), context);
  (async () => {
    context.showAccountScreen([air], '', null, {chosen: true});
    const select = {value: 'dedicated', disabled: false, dataset: {id: 'a', name: 'Air', current: 'personal'},
      selectedIndex: 0, options: [{text: 'Dedicated helper'}], closest: (selector) => selector === "[data-account-role]" ? select : null};
    await view.onchange({target: select});
    console.log(JSON.stringify({calls, toasts, value: select.value, current: select.dataset.current, disabled: select.disabled}));
  })().catch(error => { console.error(error); process.exitCode = 1; });
}
"""


def role_ui(scenario):
    out = subprocess.run(["node", "-e", ROLE_SCRIPT, str(STATIC), scenario], capture_output=True, text=True, check=True, timeout=10)
    return json.loads(out.stdout)


class RoleControlTests(unittest.TestCase):
    def test_each_computer_shows_how_it_helps_with_personal_as_the_default(self):
        r = role_ui("render")
        self.assertIn('<option value="personal" selected', r["unset"])
        self.assertIn("Helps only when plugged in.", r["unset"])
        self.assertIn('<option value="background" selected', r["background"])
        self.assertIn("Helps only after 10 minutes without use.", r["background"])
        for label in ("Dedicated helper", "Personal computer", "Background only", "Disabled"):
            self.assertIn(label, r["unset"])
        self.assertIn("data-account-role", r["card"])

    def test_choosing_a_role_saves_it_and_a_failure_puts_the_old_one_back(self):
        saved = role_ui("save")
        self.assertEqual(saved["calls"], [{"path": "machines/role", "body": {"machine_id": "a", "role": "dedicated"}}])
        self.assertEqual((saved["current"], saved["disabled"]), ("dedicated", False))
        self.assertEqual(saved["toasts"], ["Air: Dedicated helper"])
        failed = role_ui("fail")
        self.assertEqual((failed["value"], failed["current"]), ("personal", "personal"))
