"""The job page says whether the job is in YOLO mode and lets the owner change it (POST jobs/<id>/yolo)."""
import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")


class JobYoloSwitchTests(unittest.TestCase):
    def switch_source(self):
        start = APP.index("const jobYoloOn =")
        return APP[start:APP.index("const machineDiskFreeGb", start)] + self.component_source()

    def component_source(self):
        start = APP.index("function jobSettingsHtml(")
        return APP[start:APP.index("function wireKeychainUnlock(", start)]

    def test_the_switch_shows_the_state_for_any_job_that_can_still_run(self):
        src = self.switch_source()
        self.assertIn("s.yolo || job.yolo || job.is_yolo", src)  # both spellings, as the worker reads them
        self.assertIn('status === "completed" || status === "archived"', src)  # hidden when finished
        self.assertIn('role="switch"', src)
        self.assertNotIn("job-yolo-note", src, "the switch carries no note beside it; its tooltip explains both states")
        self.assertIn("On: this job builds on without stopping for review or confirmations.", src)  # the tooltip
        self.assertIn("${jobYoloHtml}", APP)  # placed at the top of the job page

    def test_it_is_greyed_out_with_a_reason_when_this_computer_cannot_change_it(self):
        src = self.switch_source()
        self.assertIn("data.remote", src)
        self.assertIn('state.you?.role === "member"', src)
        self.assertIn("why: jobYoloWhy", src)  # the page's reason goes to the shared component
        self.assertRegex(src, r'disabled data-why="\$\{esc\(reason\)\}"')

    def test_changing_it_posts_to_the_job_and_puts_the_switch_back_if_that_fails(self):
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("jobs/${encodeURIComponent(id)}/yolo", handler)
        self.assertIn('method: "POST", body: { on }', handler)
        self.assertRegex(handler, r"catch \(err\) \{ input\.checked = !on; toast\(err\.message, true\); \}")
        self.assertIn("input.disabled = true", handler)  # no double-clicks while it saves
        self.assertIn('"[data-job-yolo], [data-job-free]"', APP)  # one listener serves the job page and the run card
        self.assertNotIn('querySelectorAll("[data-job-yolo]")', APP)

    def test_the_run_card_has_yolo_and_free_switches_that_grey_out_while_it_runs(self):
        src = self.component_source()
        self.assertIn('r.running ? "Available when this run finishes"', src)
        self.assertIn("data-job-yolo=", src)
        self.assertIn("data-job-free=", src)
        self.assertIn("state?.free_only === true", src)  # a free-only project keeps every job free-only: shown on, can't change here
        self.assertIn('["completed", "archived"].includes(job.status)', src)  # same rule as the job page
        self.assertIn("${runJobSwitches(r,", APP)

    def test_the_run_cards_switches_survive_a_refresh_that_has_no_job_data(self):
        """The first draw has the job's data; live refreshes call runStatus(run) without it, and the switches used to vanish."""
        import json
        import subprocess
        start = APP.index("function runCardJob(")
        src = APP[start:APP.index("// A job's persistent settings", start)]
        script = src + """
globalThis.state = { jobs: [] };
globalThis.runStatus = { _jobCache: new Map([["job-1", { summary: { id: "job-1", yolo: true } }]]) };
const run = { job: "job-1" };
const out = {
  fresh: runCardJob(run, { summary: { id: "job-1", yolo: false } }),
  cached: runCardJob(run, null),
  listed: (state.jobs = [{ id: "job-1", yolo: false }], runCardJob(run, null)),
  none: (state.jobs = [], runStatus._jobCache.clear(), runCardJob(run, null)),
  noJob: runCardJob({}, null),
};
console.log(JSON.stringify(out));
"""
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual(got["fresh"]["yolo"], False, "the data the page just fetched wins")
        self.assertEqual(got["cached"], {"id": "job-1", "yolo": True}, "a refresh without data keeps the switches from the first draw")
        self.assertEqual(got["listed"], {"id": "job-1", "yolo": False}, "the job list is fresher than the first draw")
        self.assertIsNone(got["none"])
        self.assertIsNone(got["noJob"])
        self.assertIn("runCardJob(r, jobData)", APP)
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("runStatus._jobCache?.get(id)?.summary", handler, "a toggle must not be undone by the next refresh")

    def test_one_component_serves_the_job_page_and_the_run_card_and_names_the_switches_the_same(self):
        component = APP[APP.index("function jobSettingsHtml("):APP.index("// The run card's settings:")]
        self.assertIn('aria-label="Job settings"', component)
        self.assertIn('<span class="job-settings-label">Job settings</span>', component)
        self.assertIn("<span>YOLO</span>", component)
        self.assertIn("<span>Free AI only</span>", component)
        self.assertNotIn("<span>Free</span>", APP, "one name for the switch, everywhere")
        self.assertLess(component.index("<span>YOLO</span>"), component.index("<span>Free AI only</span>"))
        self.assertEqual(APP.count("data-job-free="), 1, "one place draws the switch")
        self.assertEqual(APP.count("data-job-yolo=\""), 1)
        self.assertIn("jobSettingsHtml({ ...s, yolo: jobYoloOn }", APP)  # the job page
        self.assertIn("return jobSettingsHtml(job, { why, freeWhy });", APP)  # the run card

    def test_a_run_the_job_has_moved_past_offers_no_settings(self):
        import json
        import subprocess
        start = APP.index("function jobSettingsHtml(")
        src = APP[start:APP.index("function wireKeychainUnlock(", start)]
        script = "globalThis.esc = (v) => String(v); globalThis.state = { you: { role: 'owner' } };\n" + src + """
const job = { id: "job-1", status: "human-needed", yolo: true };
const html = (running, kind) => runJobSwitches({ running }, job, kind ? { kind } : null);
console.log(JSON.stringify({
  current: html(false, "next"), none: html(false, "none"), going: html(true, null),
  superseded: html(false, "superseded"), active: html(false, "active"), moved: html(false, "moved"), completed: html(false, "completed"),
  unknown: html(false, "unknown"), noRecovery: html(false, null),
  done: runJobSwitches({ running: false }, { ...job, status: "completed" }, { kind: "next" }),
}));
""";
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        for name in ("current", "none", "going"):
            self.assertIn("Job settings", got[name], name)
        self.assertIn('disabled data-why="Available when this run finishes"', got["going"])
        for name in ("superseded", "active", "moved", "completed", "unknown", "noRecovery", "done"):
            self.assertEqual(got[name], "", f"{name}: the switches change the job, so a record of an earlier attempt doesn't offer them")

    def test_free_saves_through_the_job_models_route_and_the_summary_reports_it(self):
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("jobs/${encodeURIComponent(id)}/models", handler)
        self.assertIn("{ free_only: on }", handler)
        self.assertIn('"free_only": only_free_models(job.get("allowed_models"))', (STATIC.parent / "server.py").read_text(encoding="utf-8"))

    def test_the_run_card_shows_one_progress_bar_while_running(self):
        self.assertIn("const stageListHasBar = Boolean(progressView && r.running)", APP)  # its bar and percentage are already at the top
        self.assertIn("${numbered && !stageListHasBar ?", APP)  # so the bottom bar only shows when nothing above has one

    def test_the_row_has_styles_and_reuses_the_existing_switch(self):
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.job-yolo \{")
        self.assertRegex(css, r"\.job-settings \{")
        self.assertIn("yolo-switch", self.switch_source())


if __name__ == "__main__":
    unittest.main()
