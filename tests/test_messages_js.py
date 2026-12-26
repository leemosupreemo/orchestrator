"""The message queue behind the in-app overlay (orchestrator/web/static/messages.js), run under node with a fake clock."""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "messages.js"


@unittest.skipUnless(shutil.which("node"), "node is needed to test the front-end modules")
class MessageQueueTests(unittest.TestCase):
    def run_js(self, body: str):
        script = f"""
const M = require(process.argv[1]);
let t = 1000;
const store = M.createStore({{ now: () => t }});
const ids = (s = store) => s.list().map((m) => m.id);
const texts = () => store.list().map((m) => m.text);
const tick = (ms) => {{ t += ms; return store.expire().map((m) => m.text); }};
{body}
"""
        res = subprocess.run(["node", "-e", script, str(MODULE)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_each_kind_goes_away_by_itself_after_its_own_time_and_errors_last_longest(self):
        out = self.run_js("""
const a = store.push({ kind: "success", text: "A" });
const early = tick(3999); const late = tick(1);
store.push({ kind: "info", text: "B" }); const b1 = tick(5999); const b2 = tick(1);
store.push({ kind: "warning", text: "C" }); const c1 = tick(9999); const c2 = tick(1);
store.push({ kind: "error", text: "D" }); const d1 = tick(9999); const d2 = tick(1);
console.log(JSON.stringify({ early, late, b1, b2, c1, c2, d1, d2 }));
""")
        self.assertEqual(out, {"early": [], "late": ["A"], "b1": [], "b2": ["B"], "c1": [], "c2": ["C"], "d1": [], "d2": ["D"]})

    def test_a_sticky_message_stays_until_it_is_dismissed(self):
        out = self.run_js("""
store.push({ id: "connection", kind: "warning", text: "Can't reach Orchestrator.", sticky: true });
const after = tick(10 * 60 * 1000);
const removed = store.dismiss("connection");
console.log(JSON.stringify({ after, still: after.length === 0, removed: removed && removed.id, left: ids() }));
""")
        self.assertEqual((out["still"], out["removed"], out["left"]), (True, "connection", []))

    def test_a_message_with_actions_stays_long_enough_to_use_them(self):
        out = self.run_js("""
store.push({ kind: "success", text: "Deleted", actions: [{ label: "Undo", run() {} }] });
console.log(JSON.stringify({ at5s: tick(5000), at9s: tick(4999), at10s: tick(1) }));
""")
        self.assertEqual(out, {"at5s": [], "at9s": [], "at10s": ["Deleted"]})

    def test_models_updated_expires_without_being_restored_by_polling(self):
        out = self.run_js("""
const fs = require("fs"), path = require("path");
const source = fs.readFileSync(path.join(path.dirname(process.argv[1]), "app.js"), "utf8");
const notify = (kind, text, options) => store.push({ kind, text, ...options });
const clearMessage = id => store.dismiss(id);
const apiCalls = [];
const api = (path) => { apiCalls.push(path); return Promise.resolve({}); };
const Notifications = { show() {} };
eval(source.slice(source.indexOf("let lastModelsNotice;"), source.indexOf("async function undoPrdUpdate")) + `
const note = { id: "refresh-1", summary: "New models available", added: ["new-model"] };
showModelsUpdate(note);
const action = store.list()[0].actions[0];
const early = tick(9999), late = tick(1);
showModelsUpdate(note);
console.log(JSON.stringify({ early, late, remaining: ids(), action: action.label, href: action.href, dismissed: apiCalls }));
`);
""")
        self.assertEqual(out, {
            "early": [], "late": ["AI models updated: New models available"],
            "remaining": [], "action": "See models", "href": "#/config/ai",
            "dismissed": ["models/dismiss"],
        })

    def test_the_same_id_updates_in_place_and_restarts_its_clock(self):
        out = self.run_js("""
store.push({ id: "up", kind: "info", text: "Uploading 1 of 3" }); tick(3000);
store.push({ id: "up", kind: "success", text: "Uploaded" });
const first = ids(); const after5 = tick(3999); const after6 = tick(1);
console.log(JSON.stringify({ first, kinds: [], after5, after6, count: first.length }));
""")
        self.assertEqual((out["first"], out["count"]), (["up"], 1))
        self.assertEqual(out["after5"], [])  # the clock restarted when it was updated (success lasts 4 s)
        self.assertEqual(out["after6"], ["Uploaded"])

    def test_a_repeated_message_refreshes_the_one_on_screen_instead_of_stacking(self):
        out = self.run_js("""
store.push({ kind: "error", text: "Can't reach Orchestrator." }); tick(8000);
store.push({ kind: "error", text: "Can't reach Orchestrator." });
console.log(JSON.stringify({ n: store.list().length, gone: tick(3000), left: texts() }));
""")
        self.assertEqual((out["n"], out["gone"], out["left"]), (1, [], ["Can't reach Orchestrator."]))

    def test_at_most_three_are_shown_and_the_oldest_makes_room_but_a_sticky_one_never_does(self):
        out = self.run_js("""
store.push({ id: "conn", kind: "warning", text: "Offline", sticky: true });
for (const n of ["one", "two", "three", "four"]) store.push({ kind: "success", text: n });
console.log(JSON.stringify({ texts: texts() }));
""")
        self.assertEqual(out["texts"], ["Offline", "three", "four"])

    def test_hovering_holds_a_message_open_and_leaving_gives_it_a_moment(self):
        out = self.run_js("""
const id = store.push({ kind: "success", text: "Saved" });
tick(3000); store.pause(id);
const held = tick(60000);
store.resume(id);
const soon = tick(1499); const later = tick(1);
console.log(JSON.stringify({ held, soon, later }));
""")
        self.assertEqual(out, {"held": [], "soon": [], "later": ["Saved"]})  # about a second left, but never less than 1.5 s to read the rest

    def test_empty_or_unknown_input_is_handled(self):
        out = self.run_js("""
const none = store.push({ kind: "success", text: "   " });
const odd = store.push({ kind: "nonsense", text: "Hello" });
console.log(JSON.stringify({ none, kind: store.list()[0].kind, n: store.list().length }));
""")
        self.assertEqual((out["none"], out["kind"], out["n"]), (None, "info", 1))

    def test_dismissing_hands_back_the_message_so_the_caller_can_react(self):
        out = self.run_js("""
let closed = 0;
store.push({ id: "p", kind: "info", text: "Updated", sticky: true, onDismiss: () => { closed++; } });
const m = store.dismiss("p"); m.onDismiss();
console.log(JSON.stringify({ closed, none: store.dismiss("p") }));
""")
        self.assertEqual(out, {"closed": 1, "none": None})

    def test_cancel_kind_has_cross_icon_and_expires_after_four_seconds(self):
        out = self.run_js("""
const id = store.push({ kind: "cancel", text: "Draft cancelled" });
const item = store.list()[0];
const early = tick(3999);
const late = tick(1);
console.log(JSON.stringify({
  icon: item.icon,
  kindIcon: M.KINDS.cancel.icon,
  role: M.KINDS.cancel.role,
  early,
  late,
}));
""")
        self.assertEqual(out["icon"], "✕")
        self.assertEqual(out["kindIcon"], "✕")
        self.assertEqual(out["role"], "status")
        self.assertEqual(out["early"], [])
        self.assertEqual(out["late"], ["Draft cancelled"])

    def test_mounted_href_and_run_actions_navigate_and_handle_same_hash_clicks(self):
        out = self.run_js("""
function makeEl(tag) {
  const classes = new Set();
  const listeners = {};
  const el = {
    tagName: tag.toUpperCase(),
    dataset: {},
    children: [],
    parentNode: null,
    hidden: false,
    href: "",
    textContent: "",
    className: "",
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
    },
    setAttribute() {},
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
    remove() {
      if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    },
    append(...kids) {
      for (const k of kids) { k.parentNode = el; el.children.push(k); }
    },
    insertBefore(node) { if (!el.children.includes(node)) { node.parentNode = el; el.children.push(node); } },
    contains(target) { return target === el || el.children.some((c) => c.contains(target)); },
    querySelector(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : "";
      for (const c of el.children) {
        if (cls && (c.className.split(/\\s+/).includes(cls) || c.classList.contains(cls))) return c;
        const found = c.querySelector(sel);
        if (found) return found;
      }
      return null;
    },
    activeAction() {
      const active = el.children.find((c) => !c.classList.contains("msg-out"));
      return active ? active.querySelector(".msg-action") : null;
    },
    async click(ev = {}) {
      const e = { button: 0, prevented: false, preventDefault() { this.prevented = true; }, ...ev };
      for (const fn of listeners.click || []) await fn(e);
      return e;
    },
  };
  return el;
}
global.document = {
  createElement: makeEl,
  addEventListener() {},
  removeEventListener() {},
};
global.location = { hash: "#/runs/run-1" };
const navEvents = [];
const container = makeEl("div");
const ui = M.mount(container, store, { onNavigate: (href, meta) => navEvents.push({ href, ...meta }) });

let ran = 0, afterCount = 0, onClickCount = 0;
store.push({
  id: "q1", kind: "warning", text: "Paused: needs answer", sticky: true,
  actions: [{ label: "Answer question", href: "#/jobs/j-19", run: () => { ran++; location.hash = "#/jobs/j-19"; }, after: () => { afterCount++; } }],
});
ui.render();
const link = container.activeAction();
(async () => {
  const e1 = await link.click();
  // Pure hash link while already on the same hash still notifies onNavigate({ sameHash: true }).
  store.push({ id: "h1", kind: "info", text: "Open job", actions: [{ label: "Open", href: "#/jobs/j-19" }] });
  ui.render();
  const sameLink = container.activeAction();
  const e2 = await sameLink.click();
  // Button with legacy onClick callback still runs.
  store.push({ id: "b1", kind: "info", text: "Updating", actions: [{ label: "View progress", onClick: () => { onClickCount++; } }] });
  ui.render();
  const btn = container.activeAction();
  await btn.click();
  ui.stop();
  console.log(JSON.stringify({
    tag: link.tagName,
    href: link.href,
    prevented1: e1.prevented,
    prevented2: e2.prevented,
    hash: location.hash,
    ran,
    afterCount,
    onClickCount,
    navEvents,
    remaining: store.list().length,
  }));
})();
""")
        self.assertEqual(out["tag"], "A")
        self.assertEqual(out["href"], "#/jobs/j-19")
        self.assertTrue(out["prevented1"])
        self.assertTrue(out["prevented2"])
        self.assertEqual(out["hash"], "#/jobs/j-19")
        self.assertEqual(out["ran"], 1)
        self.assertEqual(out["afterCount"], 1)
        self.assertEqual(out["onClickCount"], 1)
        self.assertEqual(out["navEvents"], [
            {"href": "#/jobs/j-19", "sameHash": False},
            {"href": "#/jobs/j-19", "sameHash": True},
        ])
        self.assertEqual(out["remaining"], 0)

    def test_question_toast_wires_answer_button_to_open_question_target(self):
        app = (MODULE.parent / "app.js").read_text(encoding="utf-8")
        self.assertIn("async function openQuestionTarget(targetHash, jobId = \"\")", app)
        self.assertIn('actions: [{ label: "Answer question", href: targetHash, run: () => openQuestionTarget(targetHash, jobId), after: onSeen }]', app)


if __name__ == "__main__":
    unittest.main()
