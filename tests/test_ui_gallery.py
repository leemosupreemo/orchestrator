"""Every state of a job and a run, looked at in a real browser on a phone and a desktop, light and dark (tests/ui_gallery.py): the right
colour, a reason, no button that would only fail again, one main action and last, nothing cut off, too small to tap or hard to read."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import ui_gallery  # noqa: E402
from orchestrator import ux_review  # noqa: E402

# What is wrong today. (state, place, rule): why it isn't right. Only ever gets shorter: fix one and remove its line. Never add one to
# get a change through; a change that makes a state worse is what this test is for.
KNOWN = {
    ("start-failed", "home", "true and useful"): "still \"Planned\" after its build failed to start: only the run's page says so",
    ("start-failed", "job", "true and useful"): "\"Ready to build\" with Start, which fails the same way again",
    ("start-failed", "job", "gives the reason"): "doesn't say that no computer could take the job",
    ("crashed", "job", "gives the reason"): "says the run failed, not why",
    ("crashed", "run", "gives the reason"): "\"cause is unknown\", though the run recorded the cause",
    ("interrupted", "job", "gives the reason"): "what happened is folded under Error details",
    ("waiting-answer", "job", "right colour"): "blue, as if it were working, while it waits for you",
    ("waiting-answer", "job", "true and useful"): "the main button is View progress, not Respond as on Home",
    ("stopping", "job", "right colour"): "blue, as if it were working",
    ("paused", "job", "main action last"): "Resume run, then View stopped run",
    ("tests-failed", "run", "main action last"): "Fix tests with AI, then View test suites",
    ("build-failed", "run", "main action last"): "Fix build with AI, then Retry build",
}


class GalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        browser = ux_review.find_browser()
        if not browser:
            if os.environ.get("CI"):
                raise AssertionError("The pull request check needs a browser: without one it would pass without looking.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge to look with")
        cls.data = ui_gallery.collect()
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "gallery.html"
            page.write_text(ui_gallery.page(cls.data), encoding="utf-8")
            cls.looks = ui_gallery.look(page, browser)

    def test_every_state_follows_the_rules_but_for_the_known_ones(self):
        found = {}
        for (size, theme), problems in self.looks.items():
            for state, place, rule, what in problems:
                found.setdefault((state, place, rule), f"{what} ({size}, {theme})")
        new = {k: v for k, v in found.items() if k not in KNOWN}
        self.assertEqual(new, {}, "\nThese states break docs/web-ui-conventions.md. To see them: python3 tests/ui_gallery.py\n"
                         + "\n".join(f"  {s} on the {p} card, {r}: {v}" for (s, p, r), v in new.items()))
        self.assertEqual(sorted(set(KNOWN) - set(found)), [], "Fixed: remove these from KNOWN.")

    def test_the_browser_opens_when_many_files_are(self):
        held = [open(os.devnull) for _ in range(12)]
        try:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile, ux_review.Browser(ux_review.find_browser(), profile) as chrome:
                self.assertTrue(chrome.call("Browser.getVersion")["product"])
        finally:
            for f in held:
                f.close()

    def test_it_looked_in_all_four_ways(self):
        self.assertEqual(sorted(self.looks), [("desktop", "dark"), ("desktop", "light"), ("phone", "dark"), ("phone", "light")])

    def test_the_words_come_from_the_server(self):
        """The records are real enough for the server to tell them apart; a state it can't read would show as some other one."""
        labels = {key: s["job"]["summary"]["state"]["label"] for key, s in self.data["states"].items()}
        self.assertEqual({k: labels[k] for k in ("planning", "approve", "building", "paused", "review", "completed")},
                         {"planning": "Planning", "approve": "Pending approval", "building": "Building", "paused": "Paused by you",
                          "review": "Ready for review", "completed": "Completed"})


if __name__ == "__main__":
    unittest.main()
