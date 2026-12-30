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
    def test_short_swipe_moves_one_surface_and_vertical_scroll_leaves_archive_closed(self):
        js = r"""
const assert = require('assert'), listeners = {}, classes = new Set();
const surface = {style:{}, setPointerCapture(){}};
const wrap = {classList:{contains:k=>classes.has(k),add:k=>classes.add(k),remove:k=>classes.delete(k),
  toggle:(k,on)=>on?classes.add(k):classes.delete(k)},
  querySelector:sel=>sel.includes('.home-job-main') ? surface : null};
const target = {closest:sel=>sel==='.job-swipe-wrap' ? wrap : null};
const document = {addEventListener:(key,fn)=>listeners[key]=fn,querySelectorAll:()=>[]};
"""
        js += APP[APP.index("// Gmail-style swipe-left"):APP.index("// Home's title: the project's name")]
        js += r"""
function swipe(dx,dy) {
  const down={pointerType:'touch', pointerId:1,target, clientX:120,clientY:50,timeStamp:0};
  listeners.pointerdown(down);
  listeners.pointermove({...down,clientX:120+dx,clientY:50+dy,timeStamp:300});
  listeners.pointerup(down);
}
swipe(-5,60);
assert(!classes.has('is-open'));
swipe(-32,9);
assert(classes.has('is-open'));
assert.equal(surface.style.transform,'');
swipe(90,2);
assert(!classes.has('is-open'));
"""
        subprocess.run(["node", "-e", js], check=True)

    def test_archiving_from_home_doesnt_reload_it(self):
        handler = APP[APP.index('const button = e.target.closest("[data-archive-jobs]");'):APP.index("function removeJobRows(")]
        self.assertIn('const removed = current.page === "job" ? [] : removeJobRows(archived);', handler)
        self.assertIn("else if (!removed.length) route();", handler)       # only when there was nothing to remove in place
        self.assertIn("if (!restoreJobRows(removed)) route();", handler)

    def test_home_doesnt_redraw_under_an_open_or_moving_row(self):
        self.assertIn('".job-swipe-wrap.is-open, .job-swipe-wrap.is-swiping, .job-swipe-wrap.is-leaving"', APP)

    def test_a_flick_a_trackpad_swipe_and_a_mouse_click_all_reach_archive(self):
        block = APP[APP.index("const SWIPE_WIDTH = 96;"):APP.index("// Home's title: the project's name")]
        self.assertIn("velocity < -FLICK ? true : velocity > FLICK ? false : offset <= -OPEN_AT", block)
        self.assertIn('document.addEventListener("wheel"', block)
        self.assertIn("{ passive: false }", block)                           # so a sideways trackpad swipe doesn't scroll
        self.assertIn('document.addEventListener("pointercancel", endDrag);', block)
        self.assertIn("settle(wrap, row, offset, velocity);  // a cancelled gesture", block)
        self.assertNotIn('class="job-overflow">${moreMenu([["Archive job"', APP)
        self.assertIn('<symbol id="i-archive"', (STATIC / "index.html").read_text())
        css = (STATIC / "style.css").read_text()
        self.assertIn(".job-swipe-wrap .job-overflow", css)


if __name__ == "__main__":
    unittest.main()


class RemoteArchiveTests(unittest.TestCase):
    """A job that lives on another computer, archived from here: the event goes out with this computer's archive events,
    and the computer that has the job archives its copy (apply_job_archives); Undo restores it the same way."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.here = Path(self.tmp.name) / "pro"
        self.there = Path(self.tmp.name) / "air"
        for root in (self.here, self.there):
            (root / ".orchestrator" / "jobs").mkdir(parents=True)
        (self.there / ".orchestrator/jobs/probe.json").write_text(json.dumps({"job_id": "probe", "title": "Unity probes", "status": "backlog"}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_archiving_here_archives_it_where_it_lives_and_undo_brings_it_back(self):
        from orchestrator import account
        from orchestrator.web import server
        account.record_remote_archives(self.here, ["probe"], archived=True, now=1_000.0)
        events = account.job_archive_events([self.here], now=1_100.0)
        self.assertEqual(events, {"probe": {"archived": True, "at": 1000.0}})
        self.assertEqual(server.apply_job_archives(events, roots=[self.there]), ["probe"])
        self.assertTrue((self.there / ".orchestrator/jobs/archive/probe.json").is_file())
        account.record_remote_archives(self.here, ["probe"], archived=False, now=1_050.0)   # Undo
        events = account.job_archive_events([self.here], now=1_100.0)
        self.assertEqual(events["probe"]["archived"], False)
        server.apply_job_archives(events, roots=[self.there])
        self.assertTrue((self.there / ".orchestrator/jobs/probe.json").is_file())

    def test_old_events_are_dropped(self):
        from orchestrator import account
        account.record_remote_archives(self.here, ["old"], archived=True, now=1_000.0)
        account.record_remote_archives(self.here, ["new"], archived=True, now=1_000.0 + account.ARCHIVE_WINDOW + 10)
        self.assertEqual(sorted(account.load_remote_archives(self.here)), ["new"])


class RemoteArchiveWiringTests(unittest.TestCase):
    def test_rows_from_another_computer_can_be_swiped_and_stay_hidden_until_it_syncs(self):
        row = APP[APP.index("function jobSwipeRow("):APP.index("// Archive keeps the branch and files")]
        self.assertIn("return jobTableRow(j, { hidden, note, index, href: runHref });", row)   # only a running job can't be swiped
        self.assertIn("data-archive-remote=", row)
        handler = APP[APP.index('const button = e.target.closest("[data-archive-jobs]");'):APP.index("const remoteArchivePending")]
        self.assertIn('await api("jobs/archive-remote", { method: "POST", body: { ids } });', handler)
        self.assertIn('await api("jobs/archive-remote", { method: "POST", body: { ids, archived: false } });', handler)
        self.assertIn("else if (remoteArchivePending.has(jid)) continue;", APP)
        self.assertIn("if (rArchived) remoteArchivePending.delete(jid);", APP)

    def test_parent_job_can_be_swiped_confirms_subjobs_and_cascades(self):
        import tempfile
        from orchestrator.web import server
        handler = APP[APP.index("function subjobIdsFor("):APP.index("const remoteArchivePending")]
        self.assertIn("Archive job and subjobs?", handler)
        self.assertIn("Archiving this job will also archive", handler)
        group_fn = APP[APP.index("function homeGroupHtml("):APP.index("function homeGroupHtml(") + 600]
        self.assertIn("return jobSwipeRow(root", group_fn)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            (jobs / "parent.json").write_text(json.dumps({"job_id": "parent", "status": "completed", "deferred_job_ids": ["c1"]}))
            (jobs / "c1.json").write_text(json.dumps({"job_id": "c1", "parent_job_id": "parent", "status": "completed", "subtask_job_ids": ["c2"]}))
            (jobs / "c2.json").write_text(json.dumps({"job_id": "c2", "parent_job_id": "c1", "status": "completed"}))
            archived = server.archive_jobs(root, ["parent"], set())
            self.assertEqual(archived, ["parent", "c1", "c2"])
            for jid in ("parent", "c1", "c2"):
                self.assertTrue((jobs / "archive" / f"{jid}.json").is_file())
                self.assertFalse((jobs / f"{jid}.json").exists())
