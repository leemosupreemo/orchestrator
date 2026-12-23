"""Every state of a job and a run, looked at in a real browser on a phone and a desktop, light and dark (tests/ui_gallery.py): the right
colour, a reason, no button that would only fail again, one main action and last, nothing cut off, too small to tap or hard to read."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import test_web_ui  # noqa: E402
import ui_gallery  # noqa: E402
from orchestrator import ux_review  # noqa: E402

# What is wrong today. (state, place, rule): why it isn't right. Only ever gets shorter: fix one and remove its line. Never add one to
# get a change through; a change that makes a state worse is what this test is for.
KNOWN: dict[tuple[str, str, str], str] = {}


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


class ColourTests(unittest.TestCase):
    def test_a_jobs_colour_for_every_kind_of_state(self):
        """The one place a job's colour is decided (RunProgressView.jobTone)."""
        cases = {
            "failed": [{"state": {"tone": "attention", "group": "needs_you", "next": {"action": "debug"}}}, {"status": "failed"}],
            "attention": [{"state": {"group": "needs_you", "next": {"action": "approve"}}}, {"status": "human-needed"},
                          {"state": {"blocker_kind": "license", "tone": "failed", "next": {"action": "debug"}}},  # to set up, not broken
                          {"state": {"free_ai_exhausted": True, "tone": "failed"}}],
            "neutral": [{"state": {"paused_by_user": {"run_id": "r"}, "next": {"action": "resume"}}}, {"state": {"stopping": True}}, {"status": "queued"}, {}],
            "done": [{"status": "completed"}, {"state": {"group": "needs_you", "tone": "attention", "next": {"action": "merge"}}}],
        }
        script = f"require({json.dumps(str(ui_gallery.STATIC / 'run-progress.js'))}); const c = {json.dumps(cases)};" \
                 "console.log(JSON.stringify(Object.fromEntries(Object.entries(c).map(([k, v]) => [k, v.map((j) => globalThis.RunProgressView.jobTone(j, null))]))))"
        got = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(got, {tone: [tone] * len(jobs) for tone, jobs in cases.items()})


class TryAgainTests(test_web_ui.ServerTestCase):
    def test_the_server_starts_a_job_whose_last_start_failed(self):
        """"Try again" on a job that is marked blocked must reach the scheduler, which looks at every computer afresh."""
        jobs = self.root / ".orchestrator/jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        for key in ("start-failed", "start-crashed"):
            (jobs / f"{key}.json").write_text(json.dumps({"job_id": key, **ui_gallery.STATES[key]["job"]}))
            with patch.object(self.server.sessions, "start", side_effect=RuntimeError("it got there")) as start:
                _, data = self.request("POST", "/api/runs", {"action": "schedule", "params": {"job": key}}, headers=test_web_ui.UI_HEADERS)
            self.assertTrue(start.called, (key, data))


if __name__ == "__main__":
    unittest.main()
