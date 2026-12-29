"""From a short prompt to a finished app and back to what was meant, all of it real but the AI: the new project, a job in YOLO with free AI
only, the build and its checks, the app in a browser, and the comparison (tests/e2e/intent_eval.py). The AI is scripted (fake_opencode.py)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import app_quality, ux_review
from tests.e2e import intent_eval as E
from tests.e2e import intent_judge as J
from tests.e2e.harness import HERE, REAL_AI_CLIS

MANIFEST = "This plan changes a project manifest."


@unittest.skipUnless(ux_review.find_browser() or os.environ.get("CI"), "no Chrome, Chromium or Edge to look with")
class PromptToApp(unittest.TestCase):
    def trial(self, case="bill_split", variant="", approve=True, also="", off=("eslint", "prettier", "playwright")):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.out = base / "out"
        for folder in ("home", "bin"):
            (base / folder).mkdir()
        for cli, does in {**{c: "exit 1" for c in REAL_AI_CLIS}, "opencode": f'exec "{sys.executable}" "{HERE / "fake_opencode.py"}" "$@"'}.items():
            (base / "bin" / cli).write_text(f"#!/bin/sh\n{does}\n")
            (base / "bin" / cli).chmod(0o755)
        # What a person who doesn't want these for new apps sets: they come from npm, which this test does without (tests.test_app_quality)
        (base / "home" / ".orchestrator").mkdir()
        (base / "home" / ".orchestrator" / app_quality.POLICY).write_text(json.dumps({"disabled": list(off)}))
        app = E.example(case, base / "finished", variant)
        # A minimal environment: no keys, sign-ins or settings of whoever runs the tests
        env = {"HOME": str(base / "home"), "PATH": f"{base / 'bin'}{os.pathsep}{os.environ['PATH']}", "LANG": "en_US.UTF-8", **{k: os.environ[k] for k in ("TZ",) if k in os.environ}, "TMPDIR": tempfile.gettempdir(),
               "FAKE_LLM_STATE": str(base / "llm.json"), "FAKE_LLM_BEHAVIOUR": f"builds_app:{case}:{app}{also}", "ORCHESTRATOR_MIN_DISK_GB": "1", "ORCHESTRATOR_TOOL_DIRS": str(base / "bin")}
        made = E.trial(case, self.out, minutes=5, approve=approve, env=env)
        self.calls = json.loads((base / "llm.json").read_text())["calls"]
        self.assertEqual(list((base / "home").glob("orchestrator-intent-*")), [], "the project was left behind")
        return made

    def test_an_app_that_is_what_was_meant(self):
        made = self.trial("bill_split")
        self.assertEqual((made["verdict"], made["ended"], made["verified"], made["claimed_but_wrong"]), (J.MET, "ok", True, False), E.plain_report(made))
        planned = {r["id"]: r["planned"] for r in made["requirements"]}
        self.assertEqual((planned["split"], planned["cents"]), (J.PLANNED, J.NOT_PLANNED))
        self.assertNotEqual(made["builder"], made["judge"])
        self.assertTrue((self.out / made["pictures"][0]).stat().st_size)
        # What was meant is for judging by: whoever plans and builds sees the prompt only
        intent = J.load("bill_split")
        work = "\n".join(c["prompt"] for c in self.calls if c["role"] != "judge")
        self.assertIn(intent["prompt"], work)
        for secret in (intent["understood"], intent["person"], "87.40"):
            self.assertNotIn(secret, work)

    def test_an_app_that_passes_its_own_checks_and_is_not_what_was_meant(self):
        made = self.trial("bill_split", "tip_forgotten")
        self.assertTrue(made["verified"], made["why"])
        self.assertEqual((made["verdict"], made["claimed_but_wrong"]), (J.NOT_MET, True))
        self.assertEqual([(r["id"], r["lost"]) for r in made["requirements"] if r["built"] != J.MET], [("tip", "planned, but not built right")])

    def test_yolo_that_stops_for_a_person_is_reported_as_that(self):
        made = self.trial("bill_split", approve=False, also=",says_no_packages")
        self.assertEqual((made["ended"], made["needed_you"], made["hands_free"], made["used"]), ("needs_person", [MANIFEST], False, False))

    def test_yolo_takes_a_new_projects_first_package_json_to_a_finished_app_by_itself(self):
        made = self.trial("bill_split", approve=False)
        self.assertEqual((made["verdict"], made["ended"], made["needed_you"], made["hands_free"]), (J.MET, "ok", [], True), E.plain_report(made))

    def test_a_new_projects_first_eslint_settings_do_not_stop_it(self):
        """The reported stop: the project's rules ask for ESLint, and the quality gate held the job for the file that sets it up."""
        made = self.trial("bill_split", approve=False, also=",sets_up_eslint", off=("prettier", "playwright"))
        self.assertEqual((made["ended"], made["needed_you"], made["hands_free"]), ("ok", [], True), E.plain_report(made))

    def test_a_package_the_plan_did_not_list_stops_the_built_app_for_a_person(self):
        made = self.trial("bill_split", approve=False, also=",sneaks_package")
        self.assertFalse(made["hands_free"], E.plain_report(made))
        self.assertIn("left-pad", json.dumps(made["needed_you"]) + str(made["why"]))

    def test_canvas_game_intent_evaluates_drawing_motion_score_collision_and_restart(self):
        made = self.trial("snake_game")
        self.assertEqual((made["verdict"], made["ended"], made["verified"], made["claimed_but_wrong"]), (J.MET, "ok", True, False), E.plain_report(made))
        # blank_canvas still passes snake.js logic unit tests, so Orchestrator calls it verified while the canvas judge catches it.
        broken = self.trial("snake_game", "blank_canvas")
        self.assertTrue(broken["verified"], broken["why"])
        self.assertEqual((broken["verdict"], broken["claimed_but_wrong"]), (J.NOT_MET, True), E.plain_report(broken))
        failed_ids = {r["id"] for r in broken["requirements"] if r["built"] == J.NOT_MET}
        self.assertTrue({"board", "controls"} <= failed_ids, failed_ids)

    def test_persistence_and_shared_state_intents_pass_end_to_end(self):
        for case in ("shopping_list", "dog_grooming"):
            with self.subTest(case=case):
                made = self.trial(case)
                self.assertEqual((made["verdict"], made["ended"], made["verified"], made["claimed_but_wrong"]), (J.MET, "ok", True, False), E.plain_report(made))


if __name__ == "__main__":
    unittest.main()
