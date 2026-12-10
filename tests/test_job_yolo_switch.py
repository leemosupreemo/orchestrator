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
        handler = APP[APP.index('querySelectorAll("[data-job-yolo]")'):][:1100]
        self.assertIn("jobs/${encodeURIComponent(input.dataset.jobYolo)}/yolo", handler)
        self.assertIn('method: "POST", body: { on }', handler)
        self.assertRegex(handler, r"catch \(err\) \{ input\.checked = !on; toast\(err\.message, true\); \}")
        self.assertIn("input.disabled = true", handler)  # no double-clicks while it saves

    def test_the_row_has_styles_and_reuses_the_existing_switch(self):
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.job-yolo \{")
        self.assertIn("yolo-switch", self.switch_source())


if __name__ == "__main__":
    unittest.main()
