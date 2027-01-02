"""A whole job by tapping through the web app on a phone: the real page, server, planner, builder, tests and git. Only the AI is scripted.

The other end-to-end tests cover one side each: the pipeline without the page, or pages showing prepared jobs. What went wrong most sat
between them (a finished step shown as failed, a job that never came back after a limit), so these tests do only what a person can do:
type, tap a button by the words on it, and read what the page says. Nothing is set up behind the page's back, except where it says so.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
import ui_gallery  # noqa: E402
from orchestrator import ux_review  # noqa: E402
from tests.e2e.harness import FreshInstall  # noqa: E402
from tests.e2e.test_fresh_install import SETUP_FIELDS, new_job_form  # noqa: E402

REQUEST = "Add a long-word bonus: a word with 7 or more letters scores 10 extra points"
# Never on a page a person reads: a program's own words, or a value the page failed to fill in.
NOT_FOR_PEOPLE = ("Traceback", "[run-event]", "[task-attempt]", "undefined", "[object Object]", "NaN")
ERRORS = """window.pageErrors = [];
addEventListener("error", (e) => { if (e.message) pageErrors.push(e.message); });
addEventListener("unhandledrejection", (e) => pageErrors.push(String(e.reason?.stack || e.reason)));"""


class BrowserJourneyTests(unittest.TestCase):
    def begin(self, behaviour: str = "") -> None:
        """A project set up on a computer whose one connected AI is free, and its Home open on a phone."""
        browser = ux_review.find_browser()
        if not browser:
            if os.environ.get("CI"):
                raise AssertionError("The pull request check needs a browser: without one it would pass without looking.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge available")
        self.app = FreshInstall(behaviour)
        self.addCleanup(self.app.stop)
        self.app.connect_opencode()
        self.app.start()
        root = str(self.app.project.root)
        found = self.app.api("setup/inspect", {"root": root})[1]["inferred"]
        self.assertEqual(self.app.api("setup/apply", {"root": root, "values": {k: found.get(k) or None for k in SETUP_FIELDS}})[0], 200)
        profile = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(profile.cleanup)
        self.chrome = ux_review.Browser(browser, profile.name, settle=0)
        self.chrome.__enter__()
        self.addCleanup(self.chrome.__exit__)
        self.call("Network.enable")
        self.call("Network.setBlockedURLs", urls=["https://*"])  # fonts, sign-in and terminal scripts: not what is looked at
        self.call("Emulation.setDeviceMetricsOverride", width=390, height=900, deviceScaleFactor=1, mobile=True)
        self.call("Page.addScriptToEvaluateOnNewDocument", source=ERRORS)
        self.call("Page.navigate", url=self.app.url.replace("/api/", f"/?token={self.app.TOKEN}"))
        self.see("No jobs yet")

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        return self.chrome.call(method, params, session=True)

    def js(self, expression: str) -> Any:
        return ui_gallery.run_js(self.chrome, expression)

    def text(self) -> str:
        """What the page says, in one line; an open dialog is all a person can use."""
        return " ".join(str(self.js("(document.querySelector('dialog[open]') || document.querySelector('#view'))?.innerText || ''")).split())

    def explain(self) -> str:
        picture = Path(tempfile.gettempdir()) / f"journey-{self._testMethodName}.png"
        picture.write_bytes(base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]))
        log = self.app.server_log.read_text()[-1500:]
        return f"The page ({self.js('location.hash')}, picture: {picture}) says: {self.text()[:1500]}\n--- job {json.dumps(self.app.project.job())[:1500]}\n--- server {log}"

    def see(self, *words: str, never: tuple[str, ...] = (), timeout: float = 60) -> str:
        """Wait until the page says one of `words`; failing at once if it says one of `never` on the way there."""
        deadline = time.monotonic() + timeout
        while True:
            said = self.text()
            for wrong in never:
                self.assertNotIn(wrong, said, self.explain())
            if any(word in said for word in words):
                return said
            if time.monotonic() > deadline:
                self.fail(f"the page never said {' or '.join(words)!r}. {self.explain()}")
            time.sleep(0.1)

    def tap(self, words: str, within: str = "body", timeout: float = 20) -> None:
        """Tap the button or link with exactly these words, once it is there, can be used and nothing lies over it."""
        deadline = time.monotonic() + timeout
        while True:
            at = self.js(f"""(() => {{
              const shown = [...document.querySelectorAll({json.dumps(within)})].flatMap((el) => [...el.querySelectorAll("button, a, summary, label")])
                .filter((b) => b.checkVisibility() && !b.disabled && (b.innerText.trim() || b.getAttribute("aria-label") || b.querySelector("input")?.getAttribute("aria-label")) === {json.dumps(words)});
              const b = shown[0]; if (!b) return null;
              b.scrollIntoView({{ block: "center", behavior: "instant" }});
              const r = b.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2, top = document.elementFromPoint(x, y);
              return top && (b.contains(top) || top.contains(b)) ? [x, y] : null; }})()""")
            if at:
                break
            if time.monotonic() > deadline:
                self.fail(f"no {words!r} button that can be tapped. {self.explain()}")
            time.sleep(0.1)
        for kind in ("mousePressed", "mouseReleased"):  # a real tap, not a call to click(): something over the button would take it
            self.call("Input.dispatchMouseEvent", type=kind, x=at[0], y=at[1], button="left", clickCount=1)

    def type(self, words: str, box: str) -> None:
        self.assertTrue(self.js(f"(() => {{ const b = [...document.querySelectorAll({json.dumps(box)})].find((b) => b.checkVisibility()); b?.focus(); return Boolean(b); }})()"),
                        f"no {box} to type in. {self.explain()}")
        self.call("Input.insertText", text=words)

    def ask_for_the_bonus(self, free: bool = True) -> None:
        """From Home to a started job, by the Create menu and the New job form."""
        self.tap("Create", ".tabbar")
        self.tap("New job", ".tabbar-create-pop")
        self.see("What would you like to do?")
        self.type(REQUEST, "#nj-request-box")
        if free:
            self.tap("Use free AI only", "#view")
        self.tap("Continue", "#view")
        self.see("clear enough to plan", never=("Couldn't read the request",))  # the AI read it, and has nothing to ask
        self.tap("Create job", "#view")
        self.see("Timeline")

    def finished(self) -> None:
        """What holds after every journey: the page had no errors, and only the connected AI was ever used."""
        self.assertEqual(self.js("pageErrors"), [], self.explain())
        self.assertEqual(self.app.real_cli_calls(), [], "a job ran an AI tool that isn't signed in")

    def for_people(self) -> None:
        said = self.text()
        self.assertEqual([w for w in NOT_FOR_PEOPLE if w in said], [], self.explain())

    def bonus_is_in(self) -> None:
        self.assertIn("LONG_WORD_BONUS", self.app.project.git("show", "main:wordgame/scoring.py"))
        done = self.app.project.run_tests()
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])

    # ---- the journeys

    def test_a_request_is_planned_approved_built_and_completed(self):
        self.begin("test_details")  # the plan's review leaves details open, so the plan waits for the person
        self.ask_for_the_bonus()
        self.see("Plan ready for approval", never=("Run failed", "didn't start"))
        self.for_people()
        self.assertEqual([c for c in self.app.project.llm_calls() if c["role"] == "builder"], [], "nothing is built before the approval")
        self.tap("Open job")
        self.see("Awaiting approval")
        self.tap("Approve & build")
        self.see("1 task built", "Ready for review", never=("Failed",))
        self.for_people()
        self.js("location.hash = '#/'")
        self.see("Ready for review")
        self.tap("Review changes")
        said = self.see("Mark complete")
        self.assertIn("Verified", said)
        self.assertNotIn("Error details", said, "nothing went wrong")
        self.for_people()
        self.bonus_is_in()
        self.tap("Mark complete")
        if self.js("Boolean(document.querySelector('dialog[open]'))"):
            self.js("document.querySelector('dialog[open] .btn.primary').click()")
        deadline = time.monotonic() + 40
        while self.app.jobs() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.app.jobs(), [], self.explain())
        self.js("location.hash = '#/'")
        self.see("Jobs 0", "No jobs")
        self.finished()

    def test_a_question_is_answered_on_the_job_and_the_job_finishes(self):
        self.begin("planner_asks")
        self.ask_for_the_bonus(free=False)  # any AI may read it, so the signed-out ones on this computer must be passed over
        self.see("Paused: needs answer", never=("Run failed",))
        self.js("location.hash = '#/'")
        self.see("Paused: needs answer")
        self.tap("Answer")
        self.see("Should punctuation count towards the seven letters?")
        self.type("No, letters only", "#view textarea, dialog[open] textarea")
        self.tap("Send answer")
        said = self.see("Approve & build", "Approve plan", "task built", "Ready for review", "Mark complete", never=("Run failed",))
        if "Approve" in said:
            self.tap("Approve & build" if "Approve & build" in said else "Approve plan")
        self.see("task built", "Ready for review", "Mark complete", never=("Failed",))
        self.for_people()
        planner = [c["prompt"] for c in self.app.project.llm_calls() if c["role"] == "planner"][-1]
        self.assertIn("No, letters only", planner)
        self.bonus_is_in()
        self.finished()

    def test_failing_tests_are_called_that_and_can_be_fixed_from_the_page(self):
        self.begin("two_tasks,break_integration")
        self.ask_for_the_bonus()
        self.see("tests still fail")
        self.js("location.hash = '#/'")
        said = self.see("Tests failing", "Build failing")
        self.assertIn("Tests failing", said, "the project builds: it is its tests that fail")
        self.tap("Review failure")
        self.see("tests didn't pass")
        self.for_people()
        before = len(self.app.project.llm_calls())
        self.tap("Run fix")
        deadline = time.monotonic() + 40
        while len(self.app.project.llm_calls()) == before and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertGreater(len(self.app.project.llm_calls()), before, "Run fix asked no AI. " + self.explain())
        self.finished()

    def test_a_job_stopped_by_a_usage_limit_says_when_it_is_back_and_comes_back_by_itself(self):
        self.begin("limit_lifts")
        self.ask_for_the_bonus()
        self.see("Waiting for an AI")
        self.js("location.hash = '#/'")
        said = self.see("Work resumes")
        self.assertRegex(said, r"Work resumes (?:shortly|(?:at|around) (?:[A-Z][a-z]{2} )?\d)")
        self.assertIn("Waiting for an AI", said)
        self.for_people()
        # Nobody taps anything from here on. The server looks every so often, and a limit's time is read to the minute.
        self.see("Ready for review", timeout=150)
        roles = [c["role"] for c in self.app.project.llm_calls()]
        self.assertEqual((roles.count("planner"), roles.count("builder")), (1, 1), "planned once, and built once it could be")
        self.assertIn("refused", roles)
        self.assertNotIn("Work resumes", self.text())
        self.bonus_is_in()
        self.finished()

    def test_a_job_on_its_own_branch_is_merged_from_the_page(self):
        self.begin()
        # The New job form always works on the current branch, so this one is started as other parts of the app do.
        self.app.run("new_job", new_job_form("freestyle", REQUEST, free=True, branch_mode="new"))
        self.assertNotIn("LONG_WORD_BONUS", self.app.project.git("show", "main:wordgame/scoring.py"))
        self.see("Ready to merge")
        self.tap("Review merge")
        self.tap("Merge & complete")
        if self.js("Boolean(document.querySelector('dialog[open]'))"):
            self.js("document.querySelector('dialog[open] .btn.primary').click()")
        deadline = time.monotonic() + 60
        while self.app.jobs() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.app.jobs(), [], self.explain())
        self.bonus_is_in()
        self.finished()


if __name__ == "__main__":
    unittest.main()
