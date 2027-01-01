"""Runtime tests for Developer console states, terminal controls, and Settings integration."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
APP_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
CONFIG_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "configuration.js"


def _run_node(script: str) -> dict:
    if not shutil.which("node"):
        raise unittest.SkipTest("node is required")
    proc = subprocess.run(
        ["node", "-"],
        input=script,
        cwd=PACKAGE_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _extract_js_block(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


class ConsoleUxRuntimeTests(unittest.TestCase):
    def test_console_session_state_covers_all_lifecycle_states(self):
        app = APP_JS.read_text()
        fn = _extract_js_block(app, "function consoleSessionState(", "function runStatus(")
        result = _run_node(
            f"""
require({json.dumps(str(APP_JS.with_name("run-progress.js")))});
const stoppingRuns = new Set(["r-stopping-set"]);
const act = (action, params) => `data-action="${{action}}"${{params?.id ? ` data-id="${{params.id}}"` : ""}}`;
{fn}
console.log(JSON.stringify({{
  stopping: consoleSessionState({{ id: "r1", running: true, stopping: true }}),
  stoppingSet: consoleSessionState({{ id: "r-stopping-set", running: true }}),
  lost: consoleSessionState({{ id: "r2", running: true }}, {{ connected: false, connectionLost: true }}),
  reconnecting: consoleSessionState({{ id: "r3", running: true }}, {{ connected: false }}),
  connected: consoleSessionState({{ id: "r4", running: true }}, {{ connected: true }}),
  endedStopped: consoleSessionState({{ id: "r5", running: false, stopped: true, exit_code: 143 }}),
  endedZero: consoleSessionState({{ id: "r6", running: false, exit_code: 0 }}),
  failed: consoleSessionState({{ id: "r7", running: false, exit_code: 1 }}),
}}));
"""
        )
        self.assertEqual(result["stopping"]["label"], "Ending session…")
        self.assertEqual(result["stoppingSet"]["label"], "Ending session…")
        self.assertEqual(result["lost"]["label"], "Connection lost")
        self.assertIn("data-console-reconnect", result["lost"]["action"])
        self.assertEqual(result["reconnecting"]["label"], "Reconnecting…")
        self.assertIn("data-console-cancel", result["reconnecting"]["action"])
        self.assertEqual(result["connected"]["label"], "Connected")
        self.assertIn("End session", result["connected"]["action"])
        self.assertIn('data-action="stop"', result["connected"]["action"])
        self.assertEqual(result["endedStopped"]["label"], "Session ended")
        self.assertIn("Open console", result["endedStopped"]["action"])
        self.assertEqual(result["endedZero"]["label"], "Session ended")
        self.assertEqual(result["failed"]["label"], "Couldn’t start console")
        self.assertIn("Try again", result["failed"]["action"])

    def test_failure_export_separates_review_and_test_logs(self):
        app = APP_JS.read_text()
        report = _extract_js_block(app, "const buildReport = async", "const fetched = buildReport()")
        result = _run_node("""
const job = {reviewer: "pool", review_error: "Loading PR #3: Access denied", last_error: "review_ready.py failed"};
const stoppedRun = {id: "r3", exit_code: 1}, s = {id: "j", state: {label: "Verification incomplete"}};
const problem = null, rawHeroReason = "", plainLog = String;
const testLogFile = {path: "test.log"};
let canReadLogs = true, runLogPath = "run.log";
const markdown = false, withLogs = true;
const api = async url => ({text: url.includes("test.log") ? "11 passed" : "Bearer sensitiveToken"});
""" + report + """
(async () => {
  const both = await buildReport();
  runLogPath = "";
  const missing = await buildReport();
  canReadLogs = false;
  console.log(JSON.stringify({both, missing, restricted: await buildReport()}));
})();
""")
        self.assertIn("Loading PR #3: Access denied", result["both"])
        self.assertIn("Run log:", result["both"])
        self.assertIn("11 passed", result["both"])
        self.assertNotIn("sensitiveToken", result["both"])
        self.assertIn("Run log unavailable", result["missing"])
        self.assertIn("11 passed", result["missing"])
        self.assertNotRegex(result["restricted"], "Access denied|11 passed")

    def test_fullscreen_tween_reverses_and_respects_reduced_motion(self):
        app = APP_JS.read_text()
        fn = _extract_js_block(app, "function wireTerminalFullscreen(", "function attachTerminal(")
        result = _run_node(fn + r"""
const assert = require("node:assert/strict");
const cleanup = [];
const cssToken = () => ".22s";
const makeClasses = () => {
  const names = new Set();
  return {add: n => names.add(n), remove: n => names.delete(n), contains: n => names.has(n)};
};
const inline = {left: 20, top: 170, width: 350, height: 600};
const full = {left: 0, top: 0, width: 390, height: 900};
let reduced = false, active = null, held = null, placeholder = null, fits = 0;
global.matchMedia = () => ({matches: reduced});
const listeners = {};
global.document = {
  body: {classList: makeClasses()},
  createElement: () => ({
    style: {}, setAttribute() {}, getBoundingClientRect: () => inline,
    remove() { placeholder = null; },
  }),
  addEventListener: (key, fn) => listeners[key] = fn,
  removeEventListener: key => delete listeners[key],
};
const panel = {
  classList: makeClasses(),
  before(p) { placeholder = p; },
  getBoundingClientRect() { return held || (this.classList.contains("term-fullscreen") ? full : inline); },
  animate(frames, options) {
    active = {frames, options, cancel() { held = null; active = null; }, onfinish: null};
    return active;
  }
};
const attrs = {};
let click, icon;
const button = {
  setAttribute: (k, v) => attrs[k] = v,
  querySelector: () => ({setAttribute(k, v) { icon = v; }}),
  addEventListener: (_, fn) => click = fn,
  removeEventListener: () => click = null,
};
wireTerminalFullscreen(panel, button, () => fits++);
click();
assert.equal(attrs["aria-expanded"], "true");
assert.equal(icon, "#i-collapse");
assert.equal(placeholder.style.height, "600px");
assert.equal(active.options.duration, 220);
assert.equal(active.frames[0].transform, "translate(20px, 170px) scale(0.8974358974358975, 0.6666666666666666)");
assert.equal(active.frames[1].transform, "translate(0px, 0px) scale(1, 1)");
active.onfinish();
assert(panel.classList.contains("term-fullscreen"));
assert.equal(active, null);
const escape = () => listeners.keydown({key: "Escape", preventDefault() {}});
escape();
assert.equal(attrs["aria-expanded"], "false");
assert.equal(active.frames[0].transform, "translate(0px, 0px) scale(1, 1)");
assert(active.frames[1].transform.includes("translate(20px, 170px)"));
assert(panel.classList.contains("term-fullscreen"), "stay fixed while shrinking");
held = {left: 10, top: 85, width: 370, height: 750};
click();
assert(active.frames[0].transform.includes("translate(10px, 85px)"), "reverse from current visible rect");
active.onfinish();
escape();
active.onfinish();
assert(!panel.classList.contains("term-fullscreen"));
assert.equal(placeholder, null);
reduced = true;
click();
assert(panel.classList.contains("term-fullscreen"));
assert.equal(active, null);
escape();
assert(!panel.classList.contains("term-fullscreen"));
assert.equal(active, null);
reduced = false;
click();
cleanup.forEach(fn => fn());
assert(!document.body.classList.contains("term-fullscreen-active"));
assert.equal(active, null);
assert.equal(placeholder, null);
assert.equal(click, null);
assert.equal(listeners.keydown, undefined);
console.log(JSON.stringify({fits}));
""")
        self.assertGreater(result["fits"], 0)

    def test_render_terminal_body_html_and_simplified_keys(self):
        app = APP_JS.read_text()
        keys_block = _extract_js_block(app, "const KEYS = [", "function wireRunTabs(")
        render_block = _extract_js_block(app, "function renderTerminalBodyHtml(", "pages.run = async")
        result = _run_node(
            f"""
require({json.dumps(str(APP_JS.with_name("html.js")))});
const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
{keys_block}
{render_block}
const activeHtml = renderTerminalBodyHtml({{
  run: {{ id: "c1", running: true }},
  isConsole: true,
  machineName: "MacBook Pro",
  consoleState: {{ dot: "var(--ok)", label: "Connected" }},
}});
const endedHtml = renderTerminalBodyHtml({{
  run: {{ id: "c2", running: false }},
  isConsole: true,
  machineName: "MacBook Pro",
  consoleState: {{ dot: "var(--muted)", label: "Session ended" }},
}});
console.log(JSON.stringify({{
  primaryLabels: KEYS.filter((k) => k[2] !== "more").map((k) => k[0]),
  overflowLabels: KEYS.filter((k) => k[2] === "more").map((k) => k[0]),
  activeHtml,
  endedHtml,
}}));
"""
        )
        self.assertEqual(result["primaryLabels"], ["Esc", "Tab", "↑", "↓", "Enter"])
        self.assertEqual(result["overflowLabels"], ["←", "→", "Ctrl-C", "Ctrl-D"])
        self.assertIn("MacBook Pro", result["activeHtml"])
        self.assertIn("Connected", result["activeHtml"])
        self.assertIn('id="term-fullscreen-btn"', result["activeHtml"])
        self.assertIn('id="term-more-btn"', result["activeHtml"])
        self.assertIn('id="term-find-bar" hidden', result["activeHtml"])
        self.assertNotIn('id="keybar" aria-label="Terminal keys" hidden', result["activeHtml"])
        self.assertIn('id="keybar" aria-label="Terminal keys" hidden', result["endedHtml"])
        self.assertIn('id="term-input" hidden', result["endedHtml"])
        self.assertIn('id="term-end-menu-item" hidden', result["endedHtml"])

    def test_wire_run_tabs_defaults_console_to_terminal_without_touching_saved_tab(self):
        app = APP_JS.read_text()
        fn = _extract_js_block(app, "function wireRunTabs(", "function wireConsoleHeaderControls(")
        result = _run_node(
            f"""
const makeEl = () => ({{
  hidden: false,
  classList: {{ toggle() {{}} }},
  attributes: {{}},
  setAttribute(k, v) {{ this.attributes[k] = v; }},
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
}});
const els = {{
  "#run-tabs": makeEl(),
  "#run-timeline": makeEl(),
  "#term-wrap": makeEl(),
}};
const $ = (sel) => els[sel] || null;
const cleanup = [];
const state = {{ runs: [] }};
const storage = {{ orchestrator_run_tab: "timeline" }};
global.localStorage = {{
  getItem: (k) => storage[k] ?? null,
  setItem: (k, v) => {{ storage[k] = v; }},
}};
{fn}
wireRunTabs("console-1", true);
const consoleState = {{
  tabsHidden: els["#run-tabs"].hidden,
  timelineHidden: els["#run-timeline"].hidden,
  termHidden: els["#term-wrap"].hidden,
  savedTab: storage.orchestrator_run_tab,
}};
wireRunTabs("job-1", false);
for (const fnClean of cleanup) fnClean();
console.log(JSON.stringify({{
  consoleState,
  jobTimelineHidden: els["#run-timeline"].hidden,
  jobTermHidden: els["#term-wrap"].hidden,
}}));
"""
        )
        self.assertTrue(result["consoleState"]["tabsHidden"])
        self.assertTrue(result["consoleState"]["timelineHidden"])
        self.assertFalse(result["consoleState"]["termHidden"])
        self.assertEqual(result["consoleState"]["savedTab"], "timeline")
        self.assertFalse(result["jobTimelineHidden"])
        self.assertTrue(result["jobTermHidden"])

    def test_settings_console_entry_respects_owner_role(self):
        result = _run_node(
            f"""
const fs = require("fs");
global.window = global;
global.Html = {{ escape: (s) => String(s ?? "") }};
eval(fs.readFileSync({json.dumps(str(CONFIG_JS))}, "utf8"));
const ownerSystem = window.ConfigurationPages.groups("owner").find((g) => g.id === "system")?.entries || [];
const memberSystem = window.ConfigurationPages.groups("member").find((g) => g.id === "system")?.entries || [];
console.log(JSON.stringify({{
  ownerHasConsole: ownerSystem.some((e) => e.id === "console" && e.route === "#/console"),
  memberHasConsole: memberSystem.some((e) => e.id === "console"),
}}));
"""
        )
        self.assertTrue(result["ownerHasConsole"])
        self.assertFalse(result["memberHasConsole"])

    def test_standalone_console_page_has_no_run_clutter_and_auto_closes(self):
        app = APP_JS.read_text()
        console_fn = _extract_js_block(app, "pages.console = async", "function renderTerminalBodyHtml")
        self.assertIn("console/start", console_fn)
        self.assertIn("console-close-btn" if False else "handleCloseClick", console_fn)
        self.assertIn("foreground_busy", console_fn)
        self.assertIn("pagehide", console_fn)
        self.assertIn("beforeunload", console_fn)
        self.assertIn("closeSession(true)", console_fn)
        self.assertNotIn("run-tabs", console_fn)
        self.assertNotIn("run-timeline", console_fn)
        self.assertNotIn("next-step", console_fn)


class EphemeralConsoleBackendTests(unittest.TestCase):
    def test_ephemeral_console_excluded_from_run_lists_history_and_notifications(self):
        import tempfile
        import time
        from orchestrator.web import server as web_server

        self.assertIn("console", web_server.EPHEMERAL_ACTIONS)

        class FakeSession:
            def __init__(self, sid, action, running=True, job_id=None):
                self.id = sid
                self.action = action
                self.ephemeral = action in web_server.EPHEMERAL_ACTIONS
                self.title = "Console" if self.ephemeral else "Job"
                self.argv = []
                self.cwd = Path(".")
                self.job_id = job_id
                self.result_job = None
                self.started = time.time()
                self.last_output = self.started
                self.last_client_seen = self.started
                self.client_disconnected_at = None
                self.exit_code = None if running else 0
                self.stopped = False
                self.stop_reason = None
                self.stopping = False

            @property
            def running(self):
                return self.exit_code is None

            def reconcile(self):
                pass

            def stop(self, *, reason="user"):
                self.stopped = True
                self.stop_reason = reason
                self.exit_code = -15

            def summary(self):
                return {"id": self.id, "action": self.action, "ephemeral": self.ephemeral, "running": self.running}

        mgr = web_server.SessionManager()
        job_sess = FakeSession("job-run-1", "execute", running=True, job_id="job-1")
        console_sess = FakeSession("console-1", "console", running=True)
        mgr._sessions = {"job-run-1": job_sess, "console-1": console_sess}

        # User-facing listings exclude ephemeral console sessions
        listed_ids = [s["id"] for s in mgr.list()]
        self.assertEqual(listed_ids, ["job-run-1"])
        self.assertEqual({s["id"] for s in mgr.list(include_ephemeral=True)}, {"job-run-1", "console-1"})
        self.assertIs(mgr.active_console(), console_sess)

        # Disconnecting preserves session during grace period, expires after grace period
        console_sess.client_disconnected_at = time.time() - 5.0
        self.assertEqual(mgr.expire_abandoned_consoles(grace_seconds=45.0), 0)
        self.assertTrue(console_sess.running)

        console_sess.client_disconnected_at = time.time() - 60.0
        self.assertEqual(mgr.expire_abandoned_consoles(grace_seconds=45.0), 1)
        self.assertFalse(console_sess.running)
        self.assertEqual(console_sess.stop_reason, "abandoned")

        # Closing console never stops unrelated job sessions
        console_2 = FakeSession("console-2", "console", running=True)
        mgr._sessions["console-2"] = console_2
        self.assertTrue(mgr.close_session("console-2"))
        self.assertFalse(console_2.running)
        self.assertNotIn("console-2", mgr._sessions)
        self.assertTrue(job_sess.running)

        # run_history excludes console logs
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_logs = root / ".orchestrator" / "logs" / "ui"
            ui_logs.mkdir(parents=True)
            (ui_logs / "20261218-000000-aaaaaa-console.log").write_text("hi")
            (ui_logs / "20261218-000001-bbbbbb-execute.log").write_text("hi")
            hist = web_server.run_history(root)
            self.assertEqual([r["action"] for r in hist], ["execute"])

    def test_ephemeral_pty_session_after_exit_skips_job_recording_and_finish_hook(self):
        from orchestrator.web import server as web_server

        finish_calls = []
        sess = web_server.PtySession.__new__(web_server.PtySession)
        sess.id = "console-ephemeral-1"
        sess.action = "console"
        sess.ephemeral = True
        sess.stopped = False
        sess.job_id = "job-1"
        sess.result_job = "job-1"
        sess._on_finish = lambda s: finish_calls.append(s.id)
        sess._after_exit(0)
        self.assertEqual(finish_calls, [])


if __name__ == "__main__":
    unittest.main()
