"""Home redraws on every refresh and starts its Servers card empty and hidden; the card must not blink out until its answer comes."""
import json
import subprocess
import unittest
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")


class HomeServerCardTests(unittest.TestCase):
    def run_node(self, body):
        start = APP.index("const homeServerViews = new Map();")
        src = APP[start:APP.index("// \"Send to my phone\" setup as a confirmation", start)]
        script = """
const esc = (t) => String(t);
globalThis.state = { project: { root: "/proj" } };
const pickDefaultServer = () => null;
const serverCardHtml = (view) => view.servers.length ? "card:" + view.servers.map((s) => s.id).join(",") : "";
let answer, calls = 0, release;
const api = () => { calls += 1; return new Promise((resolve, reject) => { release = () => (answer instanceof Error ? reject(answer) : resolve(answer)); }); };
const makeBox = () => ({ hidden: true, html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  querySelectorAll() { return []; }, querySelector() { return null; } });
""" + src + body
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_last_answer_is_drawn_at_once_on_a_redraw_and_nothing_blinks_while_the_new_one_loads(self):
        got = self.run_node("""
(async () => {
  answer = { servers: [{ id: "server" }] };
  const first = makeBox();
  const loading = loadServerCard(first, false, () => {}, { homeMode: true });
  const firstBefore = { hidden: first.hidden, html: first.html };  // nothing known yet: empty until the first answer
  release(); await loading;
  const second = makeBox();  // Home redrew: a fresh, hidden, empty card
  const reloading = loadServerCard(second, false, () => {}, { homeMode: true });
  const secondBefore = { hidden: second.hidden, html: second.html };  // before the new answer arrives
  release(); await reloading;
  console.log(JSON.stringify({ firstBefore, firstAfter: { hidden: first.hidden, html: first.html }, secondBefore, secondAfter: { hidden: second.hidden, html: second.html }, calls }));
})();""")
        self.assertEqual(got["firstBefore"], {"hidden": True, "html": ""})
        self.assertEqual(got["firstAfter"], {"hidden": False, "html": "card:server"})
        self.assertEqual(got["secondBefore"], {"hidden": False, "html": "card:server"}, "drawn from the last answer, not blank")
        self.assertEqual(got["secondAfter"], {"hidden": False, "html": "card:server"})
        self.assertEqual(got["calls"], 2, "it still asks again every time")

    def test_a_changed_answer_replaces_the_card_and_a_failure_hides_it_instead_of_showing_a_stale_one(self):
        got = self.run_node("""
(async () => {
  answer = { servers: [{ id: "a" }] };
  let box = makeBox(); let p = loadServerCard(box, false, () => {}, { homeMode: true }); release(); await p;
  answer = { servers: [{ id: "a" }, { id: "b" }] };
  box = makeBox(); p = loadServerCard(box, false, () => {}, { homeMode: true }); const early = box.html; release(); await p;
  const changed = { early, late: box.html };
  answer = new Error("unreachable");
  box = makeBox(); p = loadServerCard(box, false, () => {}, { homeMode: true }); release(); await p;
  const failed = { hidden: box.hidden };
  answer = { servers: [{ id: "a" }] };
  box = makeBox(); p = loadServerCard(box, false, () => {}, { homeMode: true }); const afterFailure = box.html; release(); await p;
  console.log(JSON.stringify({ changed, failed, afterFailure }));
})();""")
        self.assertEqual(got["changed"], {"early": "card:a", "late": "card:a,b"})
        self.assertEqual(got["failed"], {"hidden": True})
        self.assertEqual(got["afterFailure"], "", "after a failure the old answer is not drawn again")

    def test_the_servers_page_still_says_it_is_checking_and_is_not_cached(self):
        src = APP[APP.index("const load = async (machine) => {", APP.index("async function loadServerCard(")):][:900]
        self.assertIn("else if (!homeMode)", src)
        self.assertIn('const key = homeMode && !machine ?', src)


if __name__ == "__main__":
    unittest.main()
