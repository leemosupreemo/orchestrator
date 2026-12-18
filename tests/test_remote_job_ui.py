"""A job kept on another computer is the same job page, read-only until it is brought here (orchestrator/web/static/remote-job.js).

Three facts stay separate and are worded separately: the job's own state (worked out by the job page's one set of rules),
the computer that holds it (online, offline, unreachable, was it running the job), and how fresh this copy is (is sharing
working, when the record and the unfinished files were last saved). Nothing here promises that the copy is current or that
nothing can be lost."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "orchestrator" / "web" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
MODULE = (STATIC / "remote-job.js").read_text(encoding="utf-8")


def run_node(body: str):
    script = f"""
require({json.dumps(str(STATIC / "remote-job.js"))});
const R = globalThis.RemoteJob;
const NOW = 1_000_000_000_000;
const ago = (t) => `${{Math.round((NOW / 1000 - t) / 3600)}}h ago`;
const base = (over = {{}}) => R.describe({{ machineName: "Mac", machine: {{ online: false, reachable: false }}, wasRunning: false,
  syncedAt: NOW / 1000 - 7200, wipAt: NOW / 1000 - 57600, sharing: true, syncFailing: false, ago, now: NOW, ...over }});
{body}
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    if res.returncode:
        raise AssertionError(res.stderr)
    return json.loads(res.stdout)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class WhatTheOtherComputerIsDoingTests(unittest.TestCase):
    def test_each_situation_has_its_own_plain_wording(self):
        out = run_node("""
console.log(JSON.stringify({
  idleOffline: base().connection,
  interrupted: base({ wasRunning: true }).connection,
  unreachable: base({ machine: { online: true, reachable: false } }).connection,
  running: base({ machine: { online: true, reachable: true }, wasRunning: true }).connection,
  online: base({ machine: { online: true, reachable: true } }).connection,
}));""")
        self.assertEqual(out["idleOffline"]["text"], "Mac, which was handling this job, is offline.")
        self.assertEqual(out["interrupted"]["text"], "Work was interrupted when Mac went offline.")
        self.assertEqual(out["unreachable"]["text"], "Can't connect to Mac.")
        self.assertEqual(out["running"]["text"], "Mac is running this job now.")
        self.assertEqual(out["online"]["text"], "Mac is online.")
        # going offline is not blamed for a blocker the job already had: an idle job is not "interrupted"
        self.assertNotIn("interrupted", out["idleOffline"]["text"])

    def test_sync_is_described_apart_from_whether_the_computer_is_online(self):
        out = run_node("""
const on = { online: true, reachable: true };
console.log(JSON.stringify({
  off: base({ sharing: false }).sync,
  failing: base({ syncFailing: true }).sync,
  unknown: base({ syncedAt: 0 }).sync,
  currentOnline: base({ machine: on, syncedAt: NOW / 1000 - 60 }).sync,
  oldButOnline: base({ machine: on, syncedAt: NOW / 1000 - 7200 }).sync,
  offlineJustSynced: base({ syncedAt: NOW / 1000 - 60 }).sync,
  runningNow: base({ machine: on, wasRunning: true, syncedAt: NOW / 1000 - 60 }).sync,
}));""")
        self.assertEqual(out["off"], {"state": "off", "text": "Sync is off. Changes on Mac may not be available here."})
        self.assertEqual(out["failing"]["text"], "Sync failed. You're viewing the last saved version.")
        self.assertEqual(out["unknown"]["text"], "Unable to confirm whether all changes are available.")
        self.assertEqual((out["currentOnline"]["state"], out["currentOnline"]["text"]), ("current", "All saved work is up to date."))
        # online does not mean synchronized, and offline does not mean out of sync: only what can be confirmed is said
        self.assertEqual(out["oldButOnline"]["state"], "delayed")
        self.assertEqual(out["offlineJustSynced"]["state"], "delayed")  # an offline computer can never confirm it
        self.assertEqual(out["runningNow"]["state"], "delayed")          # it is changing the job as we look
        self.assertEqual(out["oldButOnline"]["text"], "Some recent work may be missing.")

    def test_the_age_of_the_record_and_of_the_unfinished_files_are_given_separately(self):
        out = run_node("""
console.log(JSON.stringify({ both: base().freshness, noBackup: base({ wipAt: 0 }).freshness,
  failed: base({ wipAt: 0, wipError: "push failed" }).freshness, unknownAge: base({ syncedAt: 0, wipAt: 0 }).freshness }));""")
        self.assertEqual(out["both"], ["Job information synced 2h ago", "Unfinished files backed up 16h ago"])
        self.assertEqual(out["noBackup"], ["Job information synced 2h ago"])
        self.assertEqual(out["failed"][1], "Unfinished files could not be backed up")
        self.assertEqual(out["unknownAge"], ["Job information age unknown"])


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class ContinuingOnThisComputerTests(unittest.TestCase):
    def test_an_offline_copy_asks_first_and_says_how_old_each_part_is(self):
        out = run_node("""
const v = base();
console.log(JSON.stringify({ ask: v.confirmFirst, confirm: v.confirm, html: R.confirmHtml(v.confirm),
  unreachable: base({ machine: { online: true, reachable: false } }).confirm.lead,
  noWip: base({ wipAt: 0 }).confirm.facts }));""")
        self.assertTrue(out["ask"])
        self.assertEqual(out["confirm"]["title"], "Continue on this computer?")
        self.assertEqual(out["confirm"]["lead"], "Mac is offline. Orchestrator will use the latest available copies.")
        self.assertEqual(out["confirm"]["facts"], ["Job information · synced 2h ago", "Unfinished files · backed up 16h ago"])
        self.assertEqual(out["noWip"][1], "No backup of unfinished files")
        self.assertTrue(out["unreachable"].startswith("Can't connect to Mac."))
        self.assertIn("More recent changes may still be on Mac", out["html"])

    def test_a_computer_that_can_be_reached_needs_no_warning(self):
        out = run_node("""
console.log(JSON.stringify({ v: base({ machine: { online: true, reachable: true } }).confirmFirst,
  c: base({ machine: { online: true, reachable: true } }).confirm }));""")
        self.assertEqual((out["v"], out["c"]), (False, None))

    def test_nothing_is_promised_that_cannot_be_checked(self):
        # keep_stranded saves newer work to a side branch only when the branch exists and the push works (it records an
        # error otherwise), so the wording is "will try", and the page on the other computer says when it could not
        out = run_node("console.log(JSON.stringify(base().confirm.note));")
        self.assertIn("will try to save it separately", out)
        self.assertIn("says if it couldn't", out)
        remote_page = OneJobPageTests.page(None)
        for text in (MODULE, remote_page):
            for promise in ("Everything stays completely synced", "nothing is lost", "Nothing is lost", "Work on it here"):
                self.assertNotIn(promise, text)

    def test_the_notice_leads_with_one_way_forward(self):
        out = run_node("""
const v = base();
console.log(JSON.stringify({ idle: R.bannerHtml(v, { machineName: "Mac" }),
  busy: R.bannerHtml(base({ machine: { online: true, reachable: true }, wasRunning: true }), { busy: true, canReach: true, machineName: "Mac" }),
  cut: R.bannerHtml(base({ machine: { online: true, reachable: true }, wasRunning: true }), { busy: true, canReach: false, machineName: "Mac" }) }));""")
        idle = out["idle"]
        self.assertEqual(idle.count("data-remote-continue"), 1)
        self.assertIn("Continue on this computer</button>", idle)
        self.assertIn("Mac, which was handling this job, is offline.", idle)
        self.assertIn("Some recent work may be missing.", idle)
        self.assertIn("Job information synced 2h ago · Unfinished files backed up 16h ago", idle)
        self.assertIn("data-switch-machine", out["busy"])
        self.assertIn("data-stop-and-take-over", out["busy"])
        self.assertNotIn("data-remote-continue", out["busy"])
        self.assertIn("disabled", out["cut"])

    def test_text_from_the_other_computer_is_escaped(self):
        out = run_node("""
const v = base({ machineName: '<img src=x onerror=alert(1)>' });
console.log(JSON.stringify(R.bannerHtml(v, { machineName: '<img src=x onerror=alert(1)>' }) + R.confirmHtml(v.confirm)));""")
        self.assertNotIn("<img", out)


class OneJobPageTests(unittest.TestCase):
    """pages["remote-job"] is the job page plus a notice, not a second, smaller page."""

    def page(self) -> str:
        start = APP.index('pages["remote-job"] = async')
        return APP[start:APP.index("// A job and its runs (orchestrator/job_runs.py)", start)]

    def test_it_renders_the_job_page_and_adds_the_notice_to_it(self):
        page = self.page()
        self.assertIn("pages.job([jobId], null, { asRemote: true, remoteReachable:", page)
        self.assertIn("RemoteJob.bannerHtml(", page)
        self.assertIn("jobPage.html", page)
        self.assertIn("jobPage.after?.()", page)
        # the job page reports where the job lives; it does not redirect a remote job back to this route
        self.assertIn("remote: data.remote || null", APP)
        self.assertIn("!asRemote", APP)

    def test_what_the_page_says_comes_from_the_job_page_not_the_snapshot_label(self):
        page = self.page()
        unified = page[:page.index("No shared copy of the job's record")]
        self.assertNotIn("rj.state?.label", unified)
        self.assertNotIn("rj.state?.reason", unified)
        # the summary that is left for a job with no shared copy says it is the last known state
        self.assertIn("Last known state:", page)
        self.assertIn("Only a summary of this job is available here.", page)

    def test_acting_brings_the_job_here_first_then_does_it(self):
        page = self.page()
        self.assertIn("remoteJobPage = {", page)
        self.assertIn("await continueHere(remote)", page)
        self.assertIn("runAction(action, { ...params, job: id })", page)
        self.assertIn("dialogs[action]", page)
        self.assertIn("if (remoteJobPage && params.job && params.job === remoteJobPage.jobId) return remoteJobPage.run(action, params);", APP)
        self.assertIn("cleanup.push(() => { remoteJobPage = null; });", page)

    def test_a_form_cannot_change_a_job_that_is_not_here(self):
        page = self.page()
        self.assertIn("#job-hero form, .job-layout form", page)
        self.assertIn("c.disabled = true;", page)
        self.assertIn("Continue on this computer to change this job", page)

    def test_the_warning_is_shown_only_when_there_is_a_risk(self):
        page = self.page()
        self.assertIn("if (view.confirmFirst)", page)
        self.assertIn("RemoteJob.confirmHtml(view.confirm)", page)

    def test_a_job_running_elsewhere_is_opened_there_instead_of_being_described(self):
        page = self.page()
        switch = "if (busy && accountActive && machine?.reachable && await goToRunOn(machine, jobId)) return { stale: true };"
        self.assertIn(switch, page)
        self.assertLess(page.index(switch), page.index("RemoteJob.bannerHtml("))

    def test_the_script_is_loaded_before_the_app(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertLess(html.index('src="remote-job.js"'), html.index('src="app.js"'))


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class GoingToTheComputerRunningTheJobTests(unittest.TestCase):
    """goToRunOn: the real function, with the browser and the other computer stood in for."""

    def go(self, *, current="here", runs=(), unreachable=False, wandered=False):
        start = APP.index('let goingToRunOf = "";')
        source = APP[start:APP.index("// Set while the page for a job kept on another computer is open", start)]
        script = f"""
const moves = [];
const Account = {{ MACHINE_KEY: "m" }};
const localStorage = {{ getItem: () => {json.dumps(current)} }};
const location = {{ hash: "#/remote-job/there/j1", replace: (h) => moves.push(["replace", h]) }};
const history = {{ replaceState: (_s, _t, h) => {{ location.hash = h; moves.push(["history", h]); }} }};
const openPeerSession = async () => {{ if ({json.dumps(unreachable)}) throw new Error("blocked"); if ({json.dumps(wandered)}) location.hash = "#/activity"; return {{}}; }};
const peerApi = async () => ({{ runs: {json.dumps(list(runs))} }});
const enterMachine = async (machine, options) => moves.push(["enter", machine.id, options.hash]);
{source}
(async () => {{
  const handled = await goToRunOn({{ id: "there" }}, "j1");
  console.log(JSON.stringify({{ handled, moves }}));
}})();
"""
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_it_switches_to_that_computer_and_opens_the_run(self):
        out = self.go(runs=[{"id": "old", "job": "j1", "running": False}, {"id": "r2", "job": "j1", "running": True}])
        self.assertEqual(out, {"handled": True, "moves": [["history", "#/runs/r2"], ["enter", "there", "#/runs/r2"]]})

    def test_a_run_that_just_finished_opens_the_job_there(self):
        out = self.go(runs=[{"id": "r1", "job": "other", "running": True}])
        self.assertEqual(out["moves"][-1], ["enter", "there", "#/jobs/j1"])

    def test_a_computer_this_browser_cannot_reach_leaves_you_where_you_are(self):
        self.assertEqual(self.go(unreachable=True), {"handled": False, "moves": []})

    def test_nothing_moves_if_you_are_already_there_or_have_gone_elsewhere(self):
        self.assertEqual(self.go(current="there")["moves"], [["replace", "#/jobs/j1"]])
        self.assertEqual(self.go(wandered=True), {"handled": True, "moves": []})


if __name__ == "__main__":
    unittest.main()
