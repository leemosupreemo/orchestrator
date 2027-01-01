"""A service that has shut down never says so: its calls just keep failing. After enough failures in a row, over long enough,
the model is called unreachable, left out for a week, and shown on the AI tools page; one answer brings it back."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(PACKAGE_ROOT / "orchestrator" / "scripts"))

import llm  # noqa: E402
from model_router import ModelRole  # noqa: E402
from orchestrator import project_chat as pc  # noqa: E402

STATIC = PACKAGE_ROOT / "orchestrator" / "web" / "static"
DAY = 24 * 3600
T0 = 1_800_000_000.0
MODEL = "acme/shut-down-1"


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [patch.object(pc, "checks_path", return_value=root / "checks.json"),
                        patch.object(pc, "credentials_file", return_value=root / "no-auth.json")]
        for p in self.patches:
            p.start()
        pc._CHECKS_MEMO = None

    def tearDown(self):
        for p in self.patches:
            p.stop()
        pc._CHECKS_MEMO = None
        self.tmp.cleanup()

    def fail(self, reason, at, model=MODEL):
        pc.record_check(model, False, reason, now=at)


class StreakTests(Isolated):
    def test_three_failures_over_a_day_make_it_unreachable_and_leave_it_out_for_a_week(self):
        self.fail("didn't answer in time", T0)
        self.fail("didn't answer in time", T0 + DAY / 2)
        self.assertFalse(pc.is_unreachable(pc.load_checks()[MODEL]), "two failures are not enough")
        self.fail("didn't answer in time", T0 + DAY + 60)
        entry = pc.load_checks()[MODEL]
        self.assertEqual((entry["fails"], entry["first_failed"]), (3, T0))
        self.assertTrue(pc.is_unreachable(entry))
        last = entry["at"]
        # A timeout alone is brought back after 30 minutes, so this is what the streak adds.
        self.assertTrue(pc.is_model_blocked(MODEL, now=last + 3 * DAY))
        self.assertTrue(pc.is_model_blocked(MODEL, now=last + pc.DOWN_HOLD - 60))
        self.assertFalse(pc.is_model_blocked(MODEL, now=last + pc.DOWN_HOLD + 1), "asked once more after the hold")

    def test_failures_packed_into_one_day_are_a_bad_afternoon_not_a_shutdown(self):
        for hours in (0, 2, 4, 6):
            self.fail("didn't answer in time", T0 + hours * 3600)
        entry = pc.load_checks()[MODEL]
        self.assertEqual(entry["fails"], 4)
        self.assertFalse(pc.is_unreachable(entry))
        self.assertFalse(pc.is_model_blocked(MODEL, now=T0 + 7 * 3600 + pc.FAIL_HOLD + 1))

    def test_one_answer_clears_the_streak(self):
        for days in (0, 1, 2):
            self.fail("Could not resolve host", T0 + days * DAY + 60)
        self.assertTrue(pc.is_unreachable(pc.load_checks()[MODEL]))
        pc.record_check(MODEL, True, now=T0 + 3 * DAY)
        self.assertNotIn("fails", pc.load_checks()[MODEL])
        self.assertFalse(pc.is_model_blocked(MODEL, now=T0 + 3 * DAY + 1))
        self.fail("Could not resolve host", T0 + 4 * DAY)
        self.assertEqual(pc.load_checks()[MODEL]["fails"], 1, "counting starts over")

    def test_busy_and_out_of_allowance_are_not_counted_and_do_not_reset_the_count(self):
        self.fail("didn't answer in time", T0)
        self.fail("rate limit exceeded", T0 + DAY)
        self.fail("out of quota", T0 + 2 * DAY)
        entry = pc.load_checks()[MODEL]
        self.assertEqual((entry["fails"], entry["first_failed"]), (1, T0), "the service answered, so it is not down")
        self.assertFalse(pc.is_unreachable(entry))

    def test_rate_limits_alone_never_start_a_streak(self):
        self.fail("rate limit exceeded", T0)
        self.assertNotIn("fails", pc.load_checks()[MODEL])

    def test_the_streak_is_per_model(self):
        for days in (0, 1, 2):
            self.fail("Could not resolve host", T0 + days * DAY + 60)
        self.fail("Could not resolve host", T0 + 2 * DAY, model="other/model")
        self.assertFalse(pc.is_model_blocked("other/model", now=T0 + 2 * DAY + pc.FAIL_HOLD + 1))


class ReportingTests(Isolated):
    def down(self):
        for days in (0, 1, 2):
            self.fail("400 Bad Request: Model version abc is deactivated", T0 + days * DAY + 60)

    def test_it_is_listed_with_since_when_and_until_when(self):
        self.down()
        now = T0 + 2 * DAY + 3600
        listed = pc.unreachable_models(now=now)
        self.assertEqual([x["model"] for x in listed], [MODEL])
        self.assertEqual((listed[0]["fails"], listed[0]["since"]), (3, T0 + 60))
        self.assertEqual(listed[0]["until"], T0 + 2 * DAY + 60 + pc.DOWN_HOLD)
        self.assertEqual(pc.unreachable_models(now=T0 + 2 * DAY + 60 + pc.DOWN_HOLD + 1), [], "listed only while it is left out")

    def test_the_ai_tools_page_gets_it_as_a_problem_of_its_own_kind(self):
        self.down()
        problems = pc.provider_problems([], now=T0 + 2 * DAY + 3600)
        self.assertEqual([(p["provider"], p["kind"], p["fails"]) for p in problems], [(MODEL, "unreachable", 3)])
        self.assertIn("reason", problems[0])

    def test_check_again_forgets_it_by_model_id(self):
        self.down()
        self.assertEqual(pc.forget_provider(MODEL), 1)
        self.assertEqual(pc.unreachable_models(now=T0 + 2 * DAY + 3600), [])
        self.assertFalse(pc.is_model_blocked(MODEL, now=T0 + 2 * DAY + 3600))

    def test_a_key_rejection_is_still_its_own_thing(self):
        pc.record_model_failure("acme/m", "bad key", key_rejected=True, now=T0)
        self.assertEqual(pc.unreachable_models(now=T0 + 1), [])


class RealRunTests(Isolated):
    """What run_llm records, so the count grows from real jobs and not only from probes."""

    RUN_MODEL = "opencode/nemotron-3-ultra-free"

    def run_failing(self, message):
        with patch.object(llm, "get_prioritized_models", return_value=[self.RUN_MODEL]), \
             patch.object(llm, "_run_llm_single", side_effect=RuntimeError(message)), \
             patch.object(llm, "_auth_fallback_models", return_value=[]):
            with self.assertRaises(RuntimeError):
                llm.run_llm(self.RUN_MODEL, "PLAN IT", allowed_models=[self.RUN_MODEL], role=ModelRole.PLANNER)

    def test_a_connection_failure_is_counted(self):
        self.run_failing("curl: (6) Could not resolve host: api.acme.example")
        self.assertEqual(pc.load_checks()[self.RUN_MODEL]["fails"], 1)

    def test_a_gateway_error_is_counted(self):
        self.run_failing("502 Bad Gateway")
        self.assertEqual(pc.load_checks()[self.RUN_MODEL]["fails"], 1)

    def test_an_ordinary_failure_is_not_taken_for_an_outage(self):
        self.run_failing("the model wrote something that was not a plan")
        self.assertNotIn(self.RUN_MODEL, pc.load_checks())

    def test_what_reads_as_no_answer(self):
        for text in ("Could not resolve host", "connection refused", "503 Service Unavailable", "provider returned no output"):
            with self.subTest(text=text):
                self.assertTrue(pc.looks_unreachable(text))
        for text in ("401 unauthorized", "model not found", "rate limit exceeded", "invalid JSON", ""):
            with self.subTest(text=text):
                self.assertFalse(pc.looks_unreachable(text))


class PageTests(unittest.TestCase):
    def render(self, problems, role="owner"):
        script = ("const path=require('path'),dir=process.argv[1];require(path.join(dir,'html.js'));require(path.join(dir,'configuration.js'));"
                  "const problems=JSON.parse(process.argv[2]);"
                  "console.log(globalThis.ConfigurationPages.render('ai',{viewer:{role:process.argv[3]},keys:[],ai:{providers:[],problems}}).html);")
        done = subprocess.run(["node", "-e", script, str(STATIC), json.dumps(problems), role], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    DOWN = {"provider": "acme/shut-down-1", "name": "acme/shut-down-1", "kind": "unreachable", "reason": "502 Bad Gateway",
            "models": 1, "since": T0, "last": T0 + 2 * DAY, "fails": 3, "until": T0 + 9 * DAY, "fix": "Asked again by itself."}

    def test_the_page_says_it_is_not_answering_and_offers_check_again_to_the_owner(self):
        html = self.render([self.DOWN])
        self.assertIn("not answering", html)
        self.assertIn("failed 3 times in a row", html)
        self.assertIn("502 Bad Gateway", html)
        self.assertIn('data-ai-recheck="acme/shut-down-1"', html)
        self.assertNotIn("API key was rejected", html)

    def test_a_model_of_a_provider_whose_key_was_refused_is_not_said_twice(self):
        key = {"provider": "acme", "name": "Acme", "models": 2, "reason": "x", "since": T0, "fix": "Run it."}
        html = self.render([key, self.DOWN])
        self.assertNotIn("not answering", html)
        self.assertIn('<span class="count">1</span>', html)

    def test_a_member_sees_it_but_cannot_press_check_again(self):
        html = self.render([self.DOWN], role="member")
        self.assertIn("not answering", html)
        self.assertNotIn("data-ai-recheck", html)

    def test_a_rejected_key_still_reads_as_before(self):
        key = {"provider": "other", "name": "Other", "models": 2, "reason": "x", "since": T0, "fix": "Run it."}
        html = self.render([key, self.DOWN])
        self.assertIn("its API key was rejected", html)
        self.assertIn("not answering", html)

    def test_ask_ai_and_the_recheck_message_know_the_difference(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        self.assertIn('x.kind === "unreachable" ? "it has stopped answering" : "its API key was rejected"', app)
        self.assertIn('left.kind === "unreachable" ? "It still isn\'t answering."', app)
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text(encoding="utf-8")
        self.assertIn('re.fullmatch(r"(?!.*\\.\\.)[A-Za-z0-9._:/-]+", provider or "")', server)


if __name__ == "__main__":
    unittest.main()
