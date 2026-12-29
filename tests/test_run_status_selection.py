"""A live refresh must not redraw the run status card while text in it is selected: that clears the selection and dismisses
the Copy menu, so nothing in the card could be copied."""
import json
import subprocess
import unittest
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")


class RunStatusSelectionTests(unittest.TestCase):
    def run_node(self, body):
        start = APP.index("function keepLoopsSmooth(")
        src = APP[start:APP.index("function updateRunStatus(", start)]
        script = src + """
class Node { constructor() { this.html = "first"; this.inner = {}; } contains(n) { return n === this || n === this.inner; }
  querySelectorAll() { return []; } set innerHTML(v) { this.html = v; } get innerHTML() { return this.html; } }
const container = new Node(); const outside = {};
function select(node) { globalThis.window = { getSelection: () => ({ isCollapsed: false, rangeCount: 1, anchorNode: node, focusNode: node }) }; }
function clear() { globalThis.window = { getSelection: () => ({ isCollapsed: true, rangeCount: 0 }) }; }
""" + body
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_a_redraw_waits_while_text_inside_is_selected_and_happens_once_it_is_not(self):
        got = self.run_node("""
select(container.inner);
const held = setRunStatusHtml(container, "second", { keepSelection: true });
const afterHeld = container.html;
clear();
const released = setRunStatusHtml(container, "third", { keepSelection: true });
console.log(JSON.stringify({ held, afterHeld, released, afterRelease: container.html }));""")
        self.assertEqual(got, {"held": False, "afterHeld": "first", "released": True, "afterRelease": "third"})

    def test_a_selection_elsewhere_or_a_finished_run_never_blocks_a_redraw(self):
        got = self.run_node("""
select(outside);
const elsewhere = setRunStatusHtml(container, "second", { keepSelection: true });
select(container.inner);
const finished = setRunStatusHtml(container, "final");  // no keepSelection: a finished run always shows its result
console.log(JSON.stringify({ elsewhere, finished, html: container.html }));""")
        self.assertEqual(got, {"elsewhere": True, "finished": True, "html": "final"})

    def test_only_the_running_redraw_defers_and_the_clock_leaves_selected_text_alone(self):
        running = APP[APP.index("function updateRunStatus("):].split("\n}\n", 1)[0]
        self.assertIn("setRunStatusHtml(container, runStatus(r), { keepSelection: true })", running)
        self.assertEqual(running.count("keepSelection: true"), 1, "finished-run redraws always show the result")
        self.assertIn("!selectionInside(clock)", running)


if __name__ == "__main__":
    unittest.main()
