"""The job page says whether the job is in YOLO mode and lets the owner change it (POST jobs/<id>/yolo)."""
import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")


class JobYoloSwitchTests(unittest.TestCase):
    def switch_source(self):
        start = APP.index("const jobYoloOn =")
        return APP[start:APP.index("const machineDiskFreeGb", start)]

    def test_the_switch_shows_the_state_for_any_job_that_can_still_run(self):
        src = self.switch_source()
        self.assertIn("s.yolo || job.yolo || job.is_yolo", src)  # both spellings, as the worker reads them
        self.assertIn('status === "completed" || status === "archived"', src)  # hidden when finished
        self.assertIn('role="switch"', src)
        self.assertIn("On: this job doesn't stop for review or confirmations.", src)
        self.assertIn("Off: this job stops for your review and decisions.", src)
        self.assertIn("${jobYoloHtml}", APP)  # placed at the top of the job page

    def test_it_is_greyed_out_with_a_reason_when_this_computer_cannot_change_it(self):
        src = self.switch_source()
        self.assertIn("data.remote", src)
        self.assertIn('state.you?.role === "member"', src)
        self.assertRegex(src, r'disabled data-why="\$\{esc\(jobYoloWhy\)\}"')

    def test_changing_it_posts_to_the_job_and_puts_the_switch_back_if_that_fails(self):
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("jobs/${encodeURIComponent(id)}/yolo", handler)
        self.assertIn('method: "POST", body: { on }', handler)
        self.assertRegex(handler, r"catch \(err\) \{ input\.checked = !on; toast\(err\.message, true\); \}")
        self.assertIn("input.disabled = true", handler)  # no double-clicks while it saves
        self.assertIn('"[data-job-yolo], [data-job-free]"', APP)  # one listener serves the job page and the run card
        self.assertNotIn('querySelectorAll("[data-job-yolo]")', APP)

    def test_the_run_card_has_yolo_and_free_switches_that_grey_out_while_it_runs(self):
        src = APP[APP.index("function runJobSwitches("):][:2200]
        self.assertIn('r.running ? "Available when this run finishes"', src)
        self.assertIn("data-job-yolo=", src)
        self.assertIn("data-job-free=", src)
        self.assertIn("state?.free_only === true", src)  # a free-only project keeps every job free-only: shown on, can't change here
        self.assertIn('["completed", "archived"].includes(job.status)', src)  # same rule as the job page
        self.assertIn("${runJobSwitches(r,", APP)

    def test_free_saves_through_the_job_models_route_and_the_summary_reports_it(self):
        handler = APP[APP.index("async function changeJobSwitch(input)"):][:1900]
        self.assertIn("jobs/${encodeURIComponent(id)}/models", handler)
        self.assertIn("{ free_only: on }", handler)
        self.assertIn('"free_only": only_free_models(job.get("allowed_models"))', (STATIC.parent / "server.py").read_text(encoding="utf-8"))

    def test_the_run_card_shows_one_progress_bar_while_running(self):
        self.assertIn("const stageListHasBar = typeof RunProgressView", APP)  # its bar and percentage are already at the top
        self.assertIn("${numbered && !stageListHasBar ?", APP)  # so the bottom bar only shows when nothing above has one

    def test_the_row_has_styles_and_reuses_the_existing_switch(self):
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.job-yolo \{")
        self.assertIn("yolo-switch", self.switch_source())


if __name__ == "__main__":
    unittest.main()
