"""Home's job rows: archiving in place without reloading Home, Undo putting rows back, and the swipe staying put while
Home refreshes (orchestrator/web/static/app.js)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text()


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class ArchiveInPlaceTests(unittest.TestCase):
    """removeJobRows / restoreJobRows over a small stand-in DOM: a list of rows, some hidden past the first ten."""

    SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const code = src.slice(src.indexOf('function removeJobRows('), src.indexOf('// Gmail-style swipe-left'));
function makeList(ids, hiddenFrom) {
  const parent = { children: [], isConnected: true,
    insertBefore(node, ref) { const i = ref ? this.children.indexOf(ref) : -1; node.parentNode = this; node.isConnected = true;
                              if (i < 0) this.children.push(node); else this.children.splice(i, 0, node); },
    querySelector(sel) { return this.children.find((c) => c.hidden) || null; } };
  for (const [n, id] of ids.entries()) {
    const classes = new Set();
    const node = { id, hidden: n >= hiddenFrom, style: {}, offsetHeight: 40, isConnected: true, parentNode: parent,
      classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) },
      get nextSibling() { const i = parent.children.indexOf(this); return parent.children[i + 1] || null; },
      remove() { parent.children.splice(parent.children.indexOf(this), 1); this.isConnected = false; } };
    parent.children.push(node);
  }
  return parent;
}
const list = makeList(['a', 'b', 'c'], 2);
const timers = [];
const ctx = { CSS: { escape: (s) => s }, setTimeout: (f) => timers.push(f),
  document: { querySelectorAll: (sel) => list.children.filter((c) => sel.includes(`"${c.id}"`)) } };
vm.createContext(ctx);
vm.runInContext(code, ctx);
const ids = () => list.children.map((c) => c.id + (c.hidden ? '(hidden)' : ''));
const out = {};
const removed = ctx.removeJobRows(['a']);
out.leaving = removed[0].wrap.classList.contains('is-leaving') && removed[0].wrap.style.height === '0px';
timers.splice(0).forEach((f) => f());
out.afterArchive = ids();
out.restored = ctx.restoreJobRows(removed);
out.afterUndo = ids();
const quick = ctx.removeJobRows(['b']);
ctx.restoreJobRows(quick);              // Undo before the row finished leaving
timers.splice(0).forEach((f) => f());
out.afterQuickUndo = ids();
out.nothingToRestore = ctx.restoreJobRows([]);
console.log(JSON.stringify(out));
"""

    def test_an_archived_row_leaves_in_place_and_undo_puts_it_back(self):
        out = json.loads(subprocess.run(["node", "-e", self.SCRIPT, str(STATIC / "app.js")], capture_output=True, text=True,
                                        check=True).stdout)
        self.assertTrue(out["leaving"])                                   # it collapses rather than vanishing
        self.assertEqual(out["afterArchive"], ["b", "c"])                 # gone, and the next hidden row moved up
        self.assertTrue(out["restored"])
        self.assertEqual(out["afterUndo"], ["a", "b", "c(hidden)"])       # back where it was, and the list as long as before
        self.assertEqual(out["afterQuickUndo"], ["a", "b", "c(hidden)"])  # an Undo mid-collapse keeps the row
        self.assertFalse(out["nothingToRestore"])                         # nothing removed here: Home reloads instead


class SwipeWiringTests(unittest.TestCase):
    def test_archiving_from_home_doesnt_reload_it(self):
        handler = APP[APP.index('const button = e.target.closest("[data-archive-jobs]");'):APP.index("function removeJobRows(")]
        self.assertIn('const removed = current.page === "job" ? [] : removeJobRows(archived);', handler)
        self.assertIn("else if (!removed.length) route();", handler)       # only when there was nothing to remove in place
        self.assertIn("if (!restoreJobRows(removed)) route();", handler)

    def test_home_doesnt_redraw_under_an_open_or_moving_row(self):
        self.assertIn('".job-swipe-wrap.is-open, .job-swipe-wrap.is-swiping, .job-swipe-wrap.is-leaving"', APP)

    def test_a_flick_a_trackpad_swipe_and_a_mouse_click_all_reach_archive(self):
        block = APP[APP.index("const SWIPE_WIDTH = 96;"):APP.index("// The YOLO all switch.")]
        self.assertIn("velocity < -FLICK ? true : velocity > FLICK ? false : offset <= -OPEN_AT", block)
        self.assertIn('document.addEventListener("wheel"', block)
        self.assertIn("{ passive: false }", block)                           # so a sideways trackpad swipe doesn't scroll
        self.assertIn('document.addEventListener("pointercancel", endDrag);', block)
        self.assertIn("settle(wrap, row, offset, velocity);  // a cancelled gesture", block)
        self.assertIn('class="btn small ghost icon-only job-hover-archive"', APP)
        self.assertIn('<symbol id="i-archive"', (STATIC / "index.html").read_text())
        css = (STATIC / "style.css").read_text()
        self.assertIn("@media (hover: hover) and (pointer: fine)", css)    # the hover button only where there is hover


if __name__ == "__main__":
    unittest.main()
