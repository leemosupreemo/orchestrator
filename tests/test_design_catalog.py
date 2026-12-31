"""Which design system a project is built with (design_catalog.py): the match, the choice in the architecture step, and what jobs are told."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import architecture as arch
from orchestrator import design_catalog as dc
from orchestrator import design_system


def reply(**option) -> str:
    base = {"name": "React + Vite", "best_for": "A web app for planning trips", "fit": 80}
    return json.dumps({"summary": "A web app.", "candidates": [{**base, **option}, {"name": "SwiftUI app", "best_for": "iPhone", "fit": 60}],
                       "chosen": base["name"], "stack": {"language": "typescript", "framework": "React"}})


class MatchTests(unittest.TestCase):
    def best(self, text, **stack):
        return dc.fits(text, **stack)[0]["id"]

    def test_the_best_fit_follows_platform_size_and_kind_of_app(self):
        react = {"language": "typescript", "framework": "React"}
        for text, stack, want in (
            ("Track expenses on iPhone", {"language": "swift", "framework": "SwiftUI"}, "apple"),
            ("Voice memos", {"language": "kotlin", "framework": "Jetpack Compose"}, "material_android"),
            ("Voice memos", {"platforms": ["Android app"]}, "material_android"),
            ("Log runs on both phones", {"language": "dart", "framework": "Flutter"}, "material_flutter"),
            ("Friends plan trips together", react, "shadcn"),
            ("Admin dashboard with inventory tables, filters and roles", react, "antd"),
            ("Shows inventory inside the Shopify admin", react, "polaris"),
            ("A Microsoft Teams tab for standups", react, "fluent_web"),
            ("Landing page for my bakery", {"language": "javascript", "framework": "Astro"}, "pico"),
            ("Reports for the team, with roles", {"language": "python", "framework": "Django"}, "bootstrap"),
            ("Trip planner, use Material UI", react, "mui"),
        ):
            with self.subTest(text=text, stack=stack):
                self.assertEqual(self.best(text, **stack), want)

    def test_none_is_an_answer(self):
        self.assertEqual(self.best("A Nokia-style Snake game for iPhone", language="swift", framework="SwiftUI"), "game")
        self.assertEqual([o["id"] for o in dc.fits("Rename photos", platforms=["Command-line tool or library"])], ["none"])
        self.assertEqual(self.best("A REST API backend for payments"), "none")
        self.assertNotEqual(self.best("Board game collection tracker", language="typescript", framework="Vue"), "game")

    def test_only_systems_that_run_on_the_stack_are_offered(self):
        for framework, family in (("React", "react"), ("Vue", "vue"), ("Django", "server"), ("SwiftUI", "apple"), ("Flutter", "flutter")):
            for option in dc.fits("An app", framework=framework):
                with self.subTest(framework=framework, option=option["id"]):
                    self.assertTrue(option["id"] == "custom" or family in dc.SYSTEMS[option["id"]]["stacks"])

    def test_every_entry_is_complete_and_can_be_found_by_id_and_name(self):
        for sid, s in dc.SYSTEMS.items():
            with self.subTest(sid):
                for key in ("name", "plain", "best_for", "watch", "use"):
                    self.assertTrue(s[key])
                self.assertTrue(s["url"].startswith("https://") or sid in ("custom", "game", "none"))
                self.assertEqual((dc.find(sid), dc.find(s["name"])), (sid, sid))
        self.assertEqual(dc.find("something else"), "")

    def test_game_design_system_specifies_tokens_overlays_and_mobile_touch_ergonomics(self):
        game = dc.SYSTEMS["game"]
        self.assertIn("spacing scale", game["use"])
        self.assertIn("centered overlay", game["use"])
        self.assertIn("@media (hover: hover) and (pointer: fine)", game["use"])
        self.assertIn("touch-action: manipulation", game["use"])
        self.assertIn(":active", game["use"])

    def test_the_model_is_shown_only_what_suits_the_chosen_platforms(self):
        def shown(*platforms):
            return {line.split(":")[0].strip("- ") for line in dc.catalog_text(list(platforms)).splitlines()}
        self.assertEqual(shown(), set(dc.SYSTEMS))
        self.assertEqual(shown("iOS app"), {"apple", "expo_ui", "paper", "rn_reusables", "material_flutter", "custom", "game", "none"})
        self.assertFalse({"apple", "material_android", "expo_ui"} & shown("Web app"))
        self.assertTrue({"shadcn", "bootstrap"} <= shown("Web app", "iOS app"))

    def test_unreadable_manifests_count_as_nothing_in_use(self):
        with tempfile.TemporaryDirectory() as tmp, patch("orchestrator.packages.detect", side_effect=OSError("unreadable")):
            self.assertEqual(dc.detect(Path(tmp)), "")
            (Path(tmp) / "components.json").write_text("{}")
            self.assertEqual(dc.detect(Path(tmp)), "shadcn")

    def test_a_project_shows_what_it_already_uses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(dc.detect(root), "")
            (root / "package.json").write_text(json.dumps({"dependencies": {"react": "19", "@mantine/core": "8"}}))
            self.assertEqual(dc.detect(root), "mantine")


class ProjectTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rt = self.root / ".orchestrator"
        self.rt.mkdir()


class ArchitectureTests(ProjectTestCase):
    def test_the_models_choice_is_kept_when_it_runs_on_the_stack(self):
        p = arch.parse_proposal(reply(design_system={"id": "Mantine", "why": "Dates and forms are the whole app."}))
        self.assertEqual(p["design_system"], {"id": "mantine", "name": "Mantine", "why": "Dates and forms are the whole app."})

    def test_a_missing_or_impossible_choice_becomes_the_best_fit(self):
        for said in (None, {"id": "vuetify"}, {"id": "made up"}, "nonsense", 7):
            with self.subTest(said=said):
                self.assertEqual(arch.parse_proposal(reply(design_system=said))["design_system"]["id"], "shadcn")
        self.assertEqual(arch.parse_proposal(reply())["candidates"][1]["design_system"]["id"], "apple")  # each option gets its own

    def test_describing_or_tweaking_never_makes_one_up(self):
        for mode in ("describe", "tweak"):
            self.assertIsNone(arch.parse_proposal(reply(), mode)["design_system"])

    def test_switching_picks_only_from_what_was_offered(self):
        p = arch.parse_proposal(reply())
        switched = arch.edit_proposal(p, {"chosen": {"option": "React + Vite", "design_system": "mantine"}})
        self.assertEqual(switched["design_system"]["id"], "mantine")
        self.assertEqual(arch.edit_proposal(p, {"chosen": "SwiftUI app"})["design_system"]["id"], "apple")
        with self.assertRaises(arch.ArchitectureError):
            arch.edit_proposal(p, {"chosen": {"option": "React + Vite", "design_system": "apple"}})

    def test_the_decision_keeps_it_and_a_tweak_that_says_nothing_does_too(self):
        record = arch.approve(self.root, self.rt, arch.parse_proposal(reply(design_system={"id": "mantine", "why": "Forms."})))
        self.assertEqual(record["design_system"]["id"], "mantine")
        self.assertNotIn("options", record["candidates"][0]["design_system"])
        self.assertIn("## Design system", (self.root / arch.DOC_PATH).read_text())
        self.assertEqual(arch.approve(self.root, self.rt, arch.parse_proposal(reply(), "tweak"))["design_system"]["id"], "mantine")
        changed = arch.parse_proposal(reply(design_system={"id": "antd"}), "tweak")
        self.assertIn("Design system: Mantine → Ant Design", arch.what_changed(arch.load_decision(self.root), changed))

    def test_a_record_from_before_design_systems_still_works(self):
        record = arch.approve(self.root, self.rt, arch.parse_proposal(reply()))
        del record["design_system"]
        (self.root / arch.RECORD_PATH).write_text(json.dumps(record))
        self.assertIn("Chosen: React + Vite", arch.context_block(self.root, "builder"))
        self.assertNotIn("## Design system", arch.render_markdown(record))


class JobTests(ProjectTestCase):
    JOB = {"title": "Add a trip page", "summary": "A page listing trips"}

    def told(self, audience="builder", job=None):
        return design_system.context_block(self.root, audience, job=job or self.JOB)

    def test_ui_work_is_told_the_decided_one_and_other_work_is_not(self):
        arch.approve(self.root, self.rt, arch.parse_proposal(reply(design_system={"id": "mantine", "why": "Forms."})))
        for audience in ("planner", "builder", "reviewer"):
            self.assertIn("Design system: Mantine (chosen and approved", self.told(audience))
        self.assertEqual(self.told(job={"title": "Speed up the database query", "summary": "Add an index"}), "")

    def test_with_nothing_decided_what_the_project_uses_is_kept(self):
        (self.root / "package.json").write_text(json.dumps({"dependencies": {"react": "19", "antd": "6"}}))
        self.assertIn("Design system: Ant Design (already used in this project, so keep it)", self.told())

    def test_a_new_interface_gets_a_suggestion_and_an_existing_one_is_left_alone(self):
        self.assertIn("suggested, not decided", self.told("planner", {"title": "Snake game", "summary": "A snake game with a start screen"}))
        self.assertNotIn("suggested, not decided", self.told("reviewer"))
        (self.root / "index.html").write_text("<h1>Trips</h1>")
        self.assertNotIn("### Design system:", self.told("planner"))


if __name__ == "__main__":
    unittest.main()
