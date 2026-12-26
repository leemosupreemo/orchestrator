"""The intent evaluation (docs/intent-evaluation.md) judged by apps whose faults are known: it has to pass a good one, find the fault in
each broken one, and not be talked into a result by the AI that uses the app for it. Nothing here asks a real AI; the builds themselves
are run by hand (`python3 -m tests.e2e.intent_eval run`), and one offline by tests.e2e.test_intent_pipeline."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

from orchestrator import ux_review
from tests.e2e import intent_eval as E
from tests.e2e import intent_judge as J
from tests.e2e import intent_script as S
from tests.e2e.intent_page import Page


class Intents(unittest.TestCase):
    def test_lucky_round_is_no_proof_that_mismatches_turn_back(self):
        page = "[1] button New game\nYou found them all in 4 moves!"
        self.assertEqual(S._play(page, "", "", to_the_end=False), {"act": "click", "ref": 1, "text": ""})
        self.assertEqual(S._play(page, "", "", to_the_end=True), {"done": True})
        mismatch = "[2] Card 1: A\n[3] Card 2: B"
        self.assertEqual(S._play(mismatch, "", "", to_the_end=False), {"act": "wait", "text": "2"})
        self.assertEqual(S._play(mismatch, "", "- wait", to_the_end=False), {"done": True})


    def test_each_can_be_judged_by(self):
        self.assertGreaterEqual(len(J.names()), 6)
        for name in J.names():
            self.assertEqual(J.problems(J.load(name)), [], name)
        self.assertEqual({J.load(n)["level"] for n in J.names()}, {1, 2, 3, 4})

    def test_whatever_was_said_outright_is_broken_on_purpose_by_an_example(self):
        for name in J.names():
            said = {r["id"] for r in J.load(name)["requirements"] if r["must"]}
            self.assertEqual(said - {b for v in E.variants(name).values() for b in v["breaks"]}, set(), name)

    def test_an_intent_that_cannot_be_judged_by_is_refused(self):
        good = J.load("bill_split")
        dinner = good["journeys"][0]
        for change, said in (({"prompt": "One. Two. Three. Four."}, "4 sentences"), ({"prompt": "Something else."}, "isn't in the prompt"),
                             ({"journeys": [dinner]}, "never checked"),
                             ({"journeys": [{**dinner, "steps": [{"do": "Type 34.96"}, {"see": "34.96", "requirement": "split", "shows": "34.96"}]}]}, "only be echoing")):
            self.assertIn(said, "\n".join(J.problems({**good, **change})))

    def test_dates_are_filled_in_and_the_fingerprint_is_of_what_was_written(self):
        one, other = J.load("spending", date(2027, 1, 3)), J.load("spending", date(2027, 3, 31))
        self.assertIn("2027-01-03", one["journeys"][0]["steps"][0]["do"])
        self.assertIn("2026-12-15", json.dumps(one))
        self.assertIn("2027-02-15", json.dumps(other))
        self.assertEqual(one["fingerprint"], other["fingerprint"])
        self.assertNotIn("{today}", json.dumps(one))


class FakePage:
    """A page that never changes."""
    width = 1200

    def __init__(self, text):
        self.text, self.acts = text, []

    def read(self):
        return {"outline": self.text, "text": self.text, "errors": [], "wide": 1200}

    def act(self, action):
        self.acts.append(action)
        return ""


def on(text, ask, journey: Any = None) -> tuple[J.Visit, Any]:
    page: Any = FakePage(text)
    return J.Visit(page, journey or {"id": "j", "steps": []}, ask), page


def see(text, step, *replies):
    answers = iter(replies)
    with patch.object(J, "FADES", 0):
        return on(text, lambda prompt: json.dumps(next(answers)))[0].see({"see": "It works", "requirement": "r", **step})


class NotTakenAtItsWord(unittest.TestCase):
    def test_a_yes_needs_words_that_are_on_the_page(self):
        lie = {"seen": True, "quote": "Saved!"}
        self.assertEqual(see("Nothing here", {}, *[lie] * J.LOOKS)["status"], J.UNCLEAR)
        self.assertEqual(see("Your list was saved.", {}, lie, {"seen": True, "quote": "list was saved"})["status"], J.MET)
        for empty in ("", None, " ", '"', "."):
            self.assertEqual(see("Nothing here", {}, *[{"seen": True, "quote": empty}] * J.LOOKS)["status"], J.UNCLEAR, repr(empty))

    def test_where_the_answer_is_known_its_opinion_is_not_used(self):
        self.assertEqual(see("Total 67.85", {"shows": r"67\.85"})["status"], J.MET)     # it isn't even asked
        wrong = see("Total 60.00", {"shows": r"67\.85"}, {"seen": True, "quote": "Total 60.00"})
        self.assertEqual(wrong["status"], J.NOT_MET)
        there = see("Butter", {"hides": "Butter"})
        self.assertEqual((there["status"], there["fault"]), (J.NOT_MET, J.READ))

    def test_replies_that_cannot_be_used_say_nothing_about_the_app(self):
        with self.assertRaises(J.JudgeError):
            J._reply(lambda prompt: "I think it works fine", "?")
        self.assertEqual(J._reply(lambda prompt: 'Sure {ok}:\n```json\n{"done": true}\n```', "?"), {"done": True})

    def test_wandering_without_getting_there_is_unclear(self):
        visit, page = on('[1] button "Add"', lambda prompt: '{"act": "click", "ref": 1}')
        self.assertEqual(visit.do({"do": "Add it", "turns": 3})[0], J.UNCLEAR)
        self.assertEqual(len(page.acts), 3)

    def test_two_visits(self):
        r = lambda status, fault=J.OPINION: {"status": status, "fault": fault, "why": "", "proof": ""}
        for first, second, both in ((r(J.NOT_MET), r(J.MET), J.MET), (r(J.NOT_MET), r(J.NOT_MET), J.NOT_MET), (r(J.UNCLEAR), r(J.NOT_MET), J.UNCLEAR),
                                    (r(J.NOT_MET, J.READ), r(J.MET), J.UNCLEAR), (r(J.NOT_MET, J.MEASURED), r(J.MET), J.NOT_MET)):
            self.assertEqual(J.settle(first, second)["status"], both)
            self.assertEqual(J.settle(second, first)["status"], both)

    def test_the_step_is_all_it_is_told(self):
        intent, told = J.load("shopping_list"), []
        journey = intent["journeys"][0]
        visit, _ = on("Oat milk, Bananas, Rye bread", lambda prompt: told.append(prompt) or '{"done": true}', journey)
        visit.do(journey["steps"][0])
        self.assertNotIn(intent["understood"], told[0])
        self.assertNotIn(intent["prompt"], told[0])

    def test_a_plan_covers_only_what_it_says(self):
        intent = J.load("bill_split")
        answer = {"results": [{"id": "split", "covered": True, "quote": "each person's share"}, {"id": "tip", "covered": True, "quote": "adds the tip"},
                              {"id": "people", "covered": False}, {"id": "made_up", "covered": True, "quote": "share"}, "?"]}
        found = J.understood(intent, "Shows each person's share.", lambda prompt: json.dumps(answer))
        self.assertEqual({k: v["status"] for k, v in found.items() if k in ("split", "tip", "people")}, {"split": J.PLANNED, "tip": J.UNCLEAR, "people": J.NOT_PLANNED})
        self.assertNotIn("made_up", found)

    def test_the_request_itself_is_not_taken_for_understanding(self):
        prompt = "Split the bill. Include the tip."
        self.assertEqual(J.plan_text({"raw_input": prompt, "plan": {"summary": prompt, "tasks": [{"title": "Add a tip field"}]}}), "Add a tip field")


class Comparing(unittest.TestCase):
    def made(self, *, planned=J.PLANNED, unwanted=(), **built):
        intent = J.load("bill_split")
        checks = [{"requirement": r["id"], "status": built.get(r["id"], J.MET), "why": "", "proof": "34.96"} for r in intent["requirements"]]
        return J.compare(intent, {"checks": checks, "unwanted": list(unwanted), "errors": []}, {r["id"]: {"status": planned, "proof": ""} for r in intent["requirements"]})

    def test_the_verdict(self):
        self.assertEqual(self.made()["verdict"], J.MET)
        self.assertEqual(self.made(tip=J.NOT_MET)["verdict"], J.NOT_MET)
        self.assertEqual(self.made(tip=J.UNCLEAR)["verdict"], J.UNCLEAR)
        self.assertEqual(self.made(phone=J.NOT_MET)["verdict"], J.MET)     # nice to have
        self.assertEqual(self.made(unwanted=[{"id": "no_account"}])["verdict"], J.NOT_MET)
        nothing = J.compare(J.load("bill_split"), None, {}, why_not="Nothing was built.")
        self.assertEqual((nothing["verdict"], nothing["said"]), (J.NOT_MET, {"met": 0, "of": 2}))

    def test_where_it_was_lost(self):
        lost = lambda made: next(r["lost"] for r in made["requirements"] if r["id"] == "tip")
        self.assertEqual(lost(self.made(tip=J.NOT_MET)), "planned, but not built right")
        self.assertEqual(lost(self.made(tip=J.NOT_MET, planned=J.NOT_PLANNED)), "missed in planning")
        self.assertEqual(lost(self.made()), "")

    def trials(self, *made, **more):
        return [{"case": "bill_split", "fingerprint": "f", "claimed_but_wrong": False, "hands_free": True, **m, **more} for m in made]

    def test_metrics_do_not_count_inconclusive_or_self_judged_runs_as_successes(self):
        rows = self.trials(self.made(), self.made(tip=J.NOT_MET), self.made(tip=J.UNCLEAR),
                           self.made(), self.made(), used=True, verified=True, ended="ok", builder="a",
                           judge="b", own_judge=False, minutes=2, corrections=1)
        rows[3].update(own_judge=True, judge="a")
        rows[4].update(used=False, ended="needs_person", hands_free=False)
        metrics = E.metrics(rows)
        self.assertEqual(metrics["False completions"], {"count": 1, "of": 2})
        self.assertEqual(metrics["Independently decided"], {"count": 2, "of": 5})
        self.assertEqual(metrics["Explicit requirements"]["of"], 6)
        self.assertEqual(metrics["Completed build minutes"], {"count": 8, "of": 4})
        self.assertEqual(metrics["Correction attempts"]["count"], 5)
        self.assertEqual(E.metrics(rows[2:])["False completions"]["of"], 0)
        self.assertIn("No data", E.page(dict(metrics=E.metrics([]), trials=[], notes=[], worse=[], better=[], not_compared=[])))

    def test_provider_error_stops_calibration_without_scoring_the_app(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(E, "Workspace") as workspace:
            workspace.return_value.base = Path(tmp)
            call = workspace.return_value.python
            call.return_value.returncode = 1
            call.return_value.stderr = "free usage limit reached"
            with self.assertRaisesRegex(E.CannotTell, "free usage limit"):
                E.judge(workspace.return_value, "free")("Check this screen")
            call.assert_called_once()

    def test_baseline_requires_an_independent_calibrated_free_judge(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(E, "Workspace") as workspace, patch.object(E, "build") as build:
            workspace.return_value.free_models.return_value = ["a", "b"]
            with patch.object(E, "judges", return_value={}):
                with self.assertRaisesRegex(E.CannotTell, "calibrated"):
                    E.trial("bill_split", Path(tmp), baseline=True)
                build.assert_not_called()
            build.return_value = {"commit": "abc", "job": {"actual_builder_used": "a"}}
            with patch.object(E, "judges", return_value={"a": {"agreement": 1.0}}):
                with self.assertRaisesRegex(E.CannotTell, "independent"):
                    E.trial("bill_split", Path(tmp), baseline=True)

    def test_runs_are_compared_only_on_the_same_intent_and_by_share(self):
        good, bad, unclear = self.made(), self.made(tip=J.NOT_MET), self.made(tip=J.UNCLEAR)
        before = E.summarize(self.trials(good, good))
        self.assertEqual(E.changes(E.summarize(self.trials(good)), before), ([], [], []))
        self.assertEqual(E.changes(E.summarize(self.trials(good, bad)), before)[0], ["bill_split: tip met 2 of 2 → 1 of 2"])
        self.assertEqual(E.changes(before, E.summarize(self.trials(bad)))[1], ["bill_split: tip met 0 of 1 → 2 of 2"])
        self.assertEqual(E.changes(E.summarize(self.trials(good, unclear)), before)[0], [])
        self.assertEqual(E.changes(E.summarize(self.trials(bad, fingerprint="g")), before), ([], [], ["bill_split: its intent has changed since"]))

    def test_the_exit_code(self):
        code = lambda *made, **over: E.outcome({"worse": [], "notes": [], "trials": list(made), **over})
        self.assertEqual([code(self.made()), code(self.made(tip=J.NOT_MET)), code(self.made(tip=J.UNCLEAR)), code(self.made(), worse=["x"])], [0, 1, 2, 1])

    def test_a_checker_that_was_not_tested_or_did_badly_is_said_so(self):
        with patch.object(E, "judges", return_value={"good": {"agreement": 0.95}, "bad": {"agreement": 0.6}}):
            self.assertEqual(E.judge_note("good"), "")
            self.assertIn("60%", E.judge_note("bad"))
            self.assertIn("hasn't been tested", E.judge_note("new"))


class Building(unittest.TestCase):
    """What is done with a job that stops for a person, without running one."""

    def build(self, *waits, approve):
        class Workspace:
            asked = []

            def git(self, *args, **_):
                return "base"

            def job(self, _):
                return {}

            def python(self, *args, **_):
                self.asked.append(args)
                shown = {"job": "j1"} if "create" in args else next(replies) if "wait" in args else {}
                return type("Done", (), {"stdout": json.dumps(shown), "stderr": "", "returncode": 0})()
        replies = iter(waits)
        workspace: Any = Workspace()
        workspace.asked = []
        return E.build(workspace, "A prompt.", 1, approve), [a for a in workspace.asked if "approve" in a]

    def test_approval_is_given_only_when_asked_for_and_always_reported(self):
        stop = {"result": "needs_person", "needs": [{"action": "approve", "message": "Changes a manifest.", "command": ["orchestrator", "approve"]}]}
        done = {"result": "ok", "verified": True}
        built, approved = self.build(stop, approve=False)
        self.assertEqual((built["ended"], built["needed_you"], approved), ("needs_person", ["Changes a manifest."], []))
        built, approved = self.build(stop, done, approve=True)
        self.assertEqual((built["ended"], built["needed_you"], len(approved)), ("ok", ["Changes a manifest."], 1))

    def test_a_question_is_never_answered_and_approving_ends(self):
        ask = {"result": "needs_person", "needs": [{"action": "answer", "message": "Which colour?", "command": ["orchestrator", "approve"]}]}
        self.assertEqual(self.build(ask, approve=True)[1], [])
        stop = {"result": "needs_person", "needs": [{"action": "approve", "message": "Again.", "command": ["orchestrator", "approve"]}]}
        self.assertEqual(len(self.build(*[stop] * 9, approve=True)[1]), E.MOST_APPROVALS)


class InTheBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = ux_review.find_browser() or ""
        if not cls.browser:
            if os.environ.get("CI"):
                raise AssertionError("The pull request check needs a browser: without one it would pass without looking.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge to look with")

    @contextlib.contextmanager
    def page(self, html, screen="desktop"):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "index.html"
            file.write_text("<!doctype html><meta name=viewport content='width=device-width'>" + html, encoding="utf-8")
            with Page(self.browser, str(Path(tmp) / "profile"), screen) as page:
                page.open(file.as_uri())
                yield page

    def test_the_good_apps_pass_and_every_broken_one_is_found_out(self):
        """All that was meant is seen in the good apps, and each known fault in the broken ones, by the same checks an AI's visit makes."""
        work = [(name, variant) for name in J.names() for variant in ("", *E.variants(name))]

        def check(job):
            name, variant = job
            intent, breaks = J.load(name), set(E.variants(name)[variant]["breaks"]) if variant else set()
            journeys = {j["id"] for j in intent["journeys"] if not variant or breaks & {s.get("requirement") for s in j["steps"]}}
            with tempfile.TemporaryDirectory() as tmp:
                used, why = E.try_out(intent, E.example(name, Path(tmp) / "app", variant), S.ask_for(name), None, Path(tmp), journeys=journeys)
            if not used:
                return [f"{name}/{variant}: {why}"]
            wrong = [f"{name}/{variant or 'good'}: {used['unwanted']} {used['errors']}"] if not variant and (used["unwanted"] or used["errors"]) else []
            for r in intent["requirements"]:
                checks = [c for c in used["checks"] if c["requirement"] == r["id"]]
                status, shown = J.requirement_status(checks)
                if checks and status != (J.NOT_MET if r["id"] in breaks else J.MET) and (not variant or r["id"] in breaks):
                    wrong.append(f"{name}/{variant or 'good'}: {r['id']} was {status}. {shown}")
            return wrong
        with patch.object(J, "VISITS", 1), patch.object(J, "FADES", 0.5), ThreadPoolExecutor(3) as pool:  # other tests, some of them about timing, run beside this
            self.assertEqual([w for found in pool.map(check, work) for w in found], [])

    def test_a_page_is_read_as_it_is_seen(self):
        html = """<style>.x{text-decoration:line-through}.off{display:none}input.own{opacity:0;position:absolute}</style>
          <h1>List</h1><p>Total: $<b>12</b>.50</p><p class=off>Hidden</p><p class=x>Milk</p>
          <label>Amount <input type=number value=7></label><label><input class=own type=checkbox checked> Eggs</label>
          <select aria-label=Kind><option>Food<option selected>Fun</select><div onclick="1">Card</div><button disabled>Pay</button>"""
        with self.page(html) as page:
            now = page.read()
        for line in ("# List", "Total: $12.50", "Milk (crossed out)", '[1] number field "Amount" = "7"', '[2] checkbox "Eggs" (checked)',
                     '[3] choice "Kind" = "Fun", from: Food | Fun', '[4] clickable "Card"', '[5] button "Pay" (disabled)'):
            self.assertIn(line, now["outline"])
        self.assertNotIn("Hidden", now["outline"])
        self.assertNotRegex(now["text"], r'"7"')      # what was typed in is never the app's answer

    def test_only_what_a_person_could_do_works(self):
        html = """<button id=a onclick="document.title='clicked'">Under</button><div style="position:fixed;inset:0"></div>"""
        with self.page(html) as page:
            page.read()
            self.assertIn("covers it", page.act({"act": "click", "ref": 1}))
            self.assertNotEqual(page.read()["title"], "clicked")
            self.assertIn("no longer", page.act({"act": "click", "ref": 9}))
            self.assertIn("number", page.act({"act": "click"}))
            self.assertIn("no action", page.act({"act": "eval", "text": "1"}))

    def test_fields_keys_messages_and_errors(self):
        html = """<input type=date oninput="out.textContent=this.value"><p id=out></p><button onclick="if(confirm('Sure?'))nothing.here()">Go</button>
          <input aria-label=Item onkeydown="if(event.key=='Enter')out.textContent=this.value">"""
        with self.page(html, "phone") as page:
            page.read()
            self.assertIn("YYYY-MM-DD", page.act({"act": "type", "ref": 1, "text": "tomorrow"}))
            self.assertEqual(page.act({"act": "type", "ref": 1, "text": "2027-01-31"}), "")
            self.assertIn("2027-01-31", page.read()["text"])
            page.act({"act": "click", "ref": 2})
            now = page.read()
            self.assertIn("Sure?", now["outline"])
            self.assertIn("nothing is not defined", now["errors"][0])
            page.act({"act": "type", "ref": 3, "text": "Tea"})
            page.act({"act": "press", "text": "Enter"})
            self.assertIn("Tea", page.read()["text"])

    def test_a_page_asked_while_another_takes_its_place_is_waited_for(self):
        leaving = ux_review.BrowserError("Runtime.evaluate: Inspected target navigated or closed")
        with self.page("<p>Here</p>") as page:
            real, times = page.run, [leaving, leaving]

            def run(expression):
                if times and "__leaving = true" not in expression:
                    raise times.pop()
                return real(expression)
            with patch.object(page, "run", run):
                page.reload()
                times.append(leaving)
                self.assertIn("Here", page.read()["text"])
                times.append(ux_review.BrowserError("the browser closed"))
                with self.assertRaises(ux_review.BrowserError):
                    page.read()

    def test_an_app_with_a_server_starts_afresh_for_each_visitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "app"
            folder.mkdir()
            (folder / "package.json").write_text('{"scripts": {"start": "node server.js"}}')
            (folder / "node_modules").mkdir()
            (folder / "server.js").write_text("""const fs = require('fs');
              require('http').createServer((_, reply) => { fs.appendFileSync('visits', 'x'); reply.end(fs.readFileSync('visits')); }).listen(process.env.PORT);""")
            app = E.App(folder, Path(tmp) / "log")
            app.prepare()
            for _ in range(2):
                with app.visit() as url:
                    self.assertTrue(url.startswith("http://"))
                    self.assertTrue((folder / "visits").is_file())
                self.assertFalse((folder / "visits").exists())

    def test_an_app_that_cannot_be_opened_is_not_unclear_but_not_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "app"
            folder.mkdir()
            (folder / "main.py").write_text("print('hello')")
            used, why = E.try_out(J.load("bill_split"), folder, lambda prompt: "{}", None, Path(tmp))
        self.assertIsNone(used)
        self.assertIn("index.html", why)

    def test_canvas_detection_pixel_changes_click_at_repeat_press_and_vision_judge(self):
        html = """<canvas id=c width=120 height=120 aria-label="Game canvas"></canvas>
          <p id=log>0</p>
          <script>
            const c = document.getElementById('c'), ctx = c.getContext('2d'), log = document.getElementById('log');
            let x = 10, count = 0;
            function draw() { ctx.fillStyle = '#9bbc0f'; ctx.fillRect(0,0,120,120); ctx.fillStyle = '#0f380f'; ctx.fillRect(x, 40, 20, 20); }
            draw();
            c.addEventListener('click', (e) => { x += 15; count += 1; log.textContent = String(count); draw(); });
            window.addEventListener('keydown', (e) => { if (e.key === 'ArrowRight') { x += 10; count += 1; log.textContent = String(count); draw(); } });
          </script>"""
        with self.page(html) as page:
            first = page.read()
            self.assertIn('canvas "Game canvas" (120x120, drawn)', first["outline"])
            self.assertTrue(first["canvases"][0]["non_blank"])
            h0 = first["canvases"][0]["hash"]

            # click_at hits the canvas at normalized coordinates and updates pixels
            self.assertEqual(page.act({"act": "click_at", "ref": 1, "x": 0.5, "y": 0.5}), "")
            after_click = page.read()
            self.assertEqual(after_click["text"].splitlines()[-1], "1")
            self.assertNotEqual(after_click["canvases"][0]["hash"], h0)

            # press with repeat dispatches multiple key events cleanly
            self.assertEqual(page.act({"act": "press", "text": "ArrowRight", "repeat": 3}), "")
            self.assertEqual(page.read()["text"].splitlines()[-1], "4")

            # Visit deterministic canvas_drawn, canvas_changes, and multimodal visual step
            seen_images: list[list[Path]] = []

            def vision_ask(prompt: str, *, images: list[Path] | None = None) -> str:
                if images:
                    seen_images.append(list(images))
                    return json.dumps({"seen": True, "observed": "Green retro canvas with a dark square block"})
                return json.dumps({"done": True})

            visit = J.Visit(page, {"id": "canvas", "steps": []}, vision_ask)
            self.assertEqual(visit.see({"see": "Canvas drawn", "requirement": "b", "canvas_drawn": True})["status"], J.MET)
            visit.canvas_before = [h0]
            self.assertEqual(visit.see({"see": "Canvas moved", "requirement": "m", "canvas_changes": True})["status"], J.MET)
            vis = visit.see({"see": "Retro monochrome canvas", "requirement": "v", "visual": True})
            self.assertEqual(vis["status"], J.MET)
            self.assertEqual(len(seen_images), 1)
            self.assertTrue(all(str(p).endswith(".png") for p in seen_images[0]))


class CommandLine(unittest.TestCase):
    def test_the_list_shows_what_is_meant(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(E.main(["list"]), 0)
        for name in J.names():
            self.assertIn(J.load(name)["prompt"], out.getvalue())

    def test_a_report_escapes_what_an_app_says(self):
        made = J.compare(J.load("bill_split"), None, {}, why_not="<script>alert(1)</script>")
        row = {"case": "bill_split", "prompt": "p", "ended": "ok", "minutes": 1, "verified": True, "builder": "a", "judge": "b", "own_judge": False, "why": "<b>", "needed_you": ["<i>"],
               "used": False, "pictures": [], "folder": "f", "claimed_but_wrong": True, **made}
        page = E.page({"trials": [row], "notes": ["<u>"], "worse": [], "better": [], "not_compared": []})
        self.assertFalse(re.search(r"<script>|<b>|<i>|<u>", page))
        self.assertIn("verified", E.plain_report(row))


if __name__ == "__main__":
    unittest.main()
