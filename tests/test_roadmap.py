"""Adaptive product planning, slice 3: a complex or large product is planned as a roadmap of milestones, and only the first
milestone is broken down in detail (docs/superpowers/specs/2026-12-12-adaptive-product-planning-audit.md).

The model proposes; `feature_map.roadmap` checks the proposal (and strips detail from later milestones whatever it wrote);
approving epics makes the milestones real (`milestones.sync_roadmap`); the milestone gate keeps later epics from starting.
"""
import json
import tempfile
import unittest
from pathlib import Path

from orchestrator import epics, feature_map, features, milestones, plan_run
from tests.milestone_helpers import show

PRD_TEXT = "# Game\n\n## Pitch\nA game.\n\n## Core features\n" + "\n".join(f"- Feature {i}" for i in range(10)) + "\n" + "x" * 2600


def epic(name, depends_on=(), detailed=True):
    return {"name": name, "summary": f"{name} summary", "depends_on": list(depends_on), "serves": "Play",
            "requirements": [f"{name} works"] if detailed else [], "stories": [f"As a player I use {name}."] if detailed else [],
            "paths": [f"app/{name.lower().replace(' ', '_')}/"] if detailed else []}


def milestone(name, epic_names, depends_on=(), criteria=("It can be demonstrated",)):
    return {"name": name, "outcome": f"{name}: shown working", "acceptance_criteria": list(criteria), "epics": list(epic_names),
            "depends_on": list(depends_on)}


def reply(epic_list, milestone_list, scope):
    return json.dumps({"technique": "wbs", "rationale": "Components.", "open_questions": ["How should players pay?"],
                       "features": epic_list, "scope": scope, "milestones": milestone_list})


CARD_EPICS = [epic("Lobby"), epic("Card engine"), epic("Turns", ["Card engine"]), epic("Matchmaking", ["Lobby"]),
              epic("Chat", ["Lobby"]), epic("Ranked play", ["Turns", "Matchmaking"])]          # every epic fully written by the model
CARD_MILESTONES = [milestone("Playable table", ["Lobby", "Card engine", "Turns"]),
                   milestone("Online play", ["Matchmaking", "Chat"], ["Playable table"]),
                   milestone("Competitive", ["Ranked play"], ["Online play"])]
MMO_EPICS = [epic(n, d) for n, d in (("World server", ()), ("Accounts", ()), ("Movement", ("World server",)), ("Combat", ("Movement",)),
                                     ("Inventory", ("Accounts",)), ("Quests", ("Combat", "Inventory")), ("Guilds", ("Accounts",)),
                                     ("Economy", ("Inventory",)), ("Raids", ("Combat", "Guilds")), ("Events", ("Quests",)))]
MMO_MILESTONES = [milestone("Walk around together", ["World server", "Accounts", "Movement"]),
                  milestone("Fight and loot", ["Combat", "Inventory"], ["Walk around together"]),
                  milestone("Story and economy", ["Quests", "Economy"], ["Fight and loot"]),
                  milestone("Social and endgame", ["Guilds", "Raids", "Events"], ["Story and economy"])]


class RoadmapCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def parse(self, epic_list, milestone_list, scope):
        return feature_map.parse(reply(epic_list, milestone_list, scope), [], "detailed", "wbs")

    def detailed(self, proposal):
        return sorted(f["name"] for f in proposal["features"] if f["requirements"] or f["stories"] or f["paths"])


class WhichProductsGetARoadmapTests(RoadmapCase):
    def test_a_multiplayer_card_game_gets_milestones_and_only_the_first_is_detailed(self):
        out = self.parse(CARD_EPICS, CARD_MILESTONES, "complex product")
        road = out["roadmap"]
        self.assertEqual([m["name"] for m in road["milestones"]], ["Playable table", "Online play", "Competitive"])
        self.assertEqual(road["first"], "Playable table")
        self.assertEqual(self.detailed(out), ["Card engine", "Lobby", "Turns"])
        later = {f["name"]: f for f in out["features"]}["Chat"]
        self.assertEqual((later["milestone"], later["headline"], later["requirements"], later["stories"], later["paths"]),
                         ("Online play", True, [], [], []))
        self.assertEqual(later["summary"], "Chat summary")                      # the headline survives

    def test_an_mmorpg_gets_a_phased_roadmap_with_one_milestone_decomposed_not_every_epic(self):
        out = self.parse(MMO_EPICS, MMO_MILESTONES, "large product")
        self.assertEqual(out["roadmap"]["scope"], "large product")
        self.assertEqual(len(out["roadmap"]["milestones"]), 4)
        self.assertEqual(self.detailed(out), ["Accounts", "Movement", "World server"])      # 3 of 10: the first milestone only
        self.assertEqual(sum(1 for f in out["features"] if f["headline"]), 7)
        self.assertEqual(out["open_questions"], ["How should players pay?"])                # the foundational decision is put to the person

    def test_a_small_product_gets_no_roadmap_even_if_the_model_gives_milestones(self):
        for scope in ("small product", "feature", "atomic change", "", "galaxy"):
            out = self.parse(CARD_EPICS, CARD_MILESTONES, scope)
            self.assertIsNone(out["roadmap"], scope)
            self.assertEqual(len(self.detailed(out)), 6, scope)                           # nothing is stripped
            self.assertTrue(all("milestone" not in f for f in out["features"]))

    def test_an_older_reply_with_no_scope_or_milestones_is_read_as_before(self):
        out = feature_map.parse(json.dumps({"features": [epic("A"), epic("B")]}), [], "detailed")
        self.assertIsNone(out["roadmap"])
        self.assertEqual(len(out["features"]), 2)

    def test_the_prompt_asks_for_a_roadmap_unless_the_brief_is_thin(self):
        for level, asked in (("moderate", True), ("detailed", True), ("sparse", False)):
            text = feature_map.prompt(PRD_TEXT, [], "app/", level)
            self.assertEqual("milestones" in text and "complex product" in text, asked, level)
        self.assertIn("ONLY for the epics of the first milestone", feature_map.prompt(PRD_TEXT, [], "app/", "detailed"))


class WhatIsCheckedTests(RoadmapCase):
    def test_a_milestone_without_an_outcome_or_criteria_or_epics_is_left_out_with_a_note(self):
        ms = [milestone("One", ["Lobby", "Card engine"]), milestone("Two", ["Turns", "Matchmaking", "Chat"], ["One"]),
              {**milestone("No criteria", ["Ranked play"]), "acceptance_criteria": []}, milestone("Empty", [])]
        out = self.parse(CARD_EPICS, ms, "complex product")
        self.assertEqual([m["name"] for m in out["roadmap"]["milestones"]], ["One", "Two"])
        text = " ".join(out["warnings"])
        self.assertIn("no outcome or acceptance criteria", text)
        self.assertIn("has no epics", text)
        self.assertIn("Ranked play", text)                                              # in no milestone: planned later
        self.assertTrue({f["name"]: f for f in out["features"]}["Ranked play"]["headline"])

    def test_unknown_epics_and_an_epic_in_two_milestones_are_dealt_with(self):
        ms = [milestone("One", ["Lobby", "Card engine", "Ghost"]), milestone("Two", ["Card engine", "Turns", "Chat", "Matchmaking", "Ranked play"], ["One"])]
        out = self.parse(CARD_EPICS, ms, "complex product")
        by = {f["name"]: f for f in out["features"]}
        self.assertEqual(by["Card engine"]["milestone"], "One")
        self.assertIn('"Ghost", which isn\'t a proposed epic', " ".join(out["warnings"]))
        self.assertIn("was in two milestones", " ".join(out["warnings"]))

    def test_one_milestone_or_too_few_epics_is_not_a_roadmap(self):
        one = self.parse(CARD_EPICS, [milestone("Everything", [e["name"] for e in CARD_EPICS])], "complex product")
        self.assertIsNone(one["roadmap"])
        self.assertIn("roadmap was left out", " ".join(one["warnings"]))
        few = self.parse(CARD_EPICS[:3], [milestone("A", ["Lobby"]), milestone("B", ["Card engine", "Turns"])], "complex product")
        self.assertIsNone(few["roadmap"])

    def test_an_epic_that_builds_on_another_milestone_makes_its_milestone_wait_for_it(self):
        ms = [milestone("Online play", ["Matchmaking", "Chat", "Ranked play"]), milestone("Playable table", ["Lobby", "Card engine", "Turns"])]
        out = self.parse(CARD_EPICS, ms, "complex product")                              # no depends_on given: the epics' own order decides
        by = {m["name"]: m for m in out["roadmap"]["milestones"]}
        self.assertEqual(by["Online play"]["depends_on"], ["Playable table"])
        self.assertEqual(out["roadmap"]["first"], "Playable table")                      # the one that waits for nothing comes first

    def test_milestones_that_depend_on_each_other_are_refused(self):
        ms = [milestone("One", ["Lobby", "Card engine", "Turns"], ["Two"]), milestone("Two", ["Matchmaking", "Chat", "Ranked play"], ["One"])]
        with self.assertRaisesRegex(feature_map.FeatureMapError, "circle"):
            self.parse(CARD_EPICS, ms, "complex product")


class ApprovingMakesTheRoadmapRealTests(RoadmapCase):
    def setUp(self):
        super().setUp()
        self.out = self.parse(CARD_EPICS, CARD_MILESTONES, "complex product")
        epics.add_suggestions(self.rt, self.out)
        self.by_name = {e["name"]: e for e in epics.load(self.rt)["epics"]}

    def approve(self, *names):
        epics.approve(self.rt, [self.by_name[n]["id"] for n in names])

    def test_the_breakdown_keeps_the_roadmap_and_each_epic_its_milestone(self):
        data = epics.load(self.rt)
        self.assertEqual(data["breakdown"]["roadmap"]["first"], "Playable table")
        self.assertEqual((self.by_name["Chat"]["milestone"], self.by_name["Chat"]["headline"]), ("Online play", True))
        self.assertEqual(milestones.load(self.rt), [])                                    # a proposal makes no milestone

    def test_approving_epics_creates_the_milestones_once_with_the_epics_approved_so_far(self):
        self.approve("Lobby", "Card engine")
        first = {m["name"]: m for m in milestones.load(self.rt)}
        self.assertEqual(set(first), {"Playable table", "Online play", "Competitive"})
        by_feature = {f["name"]: f["id"] for f in features.load(self.rt)}
        self.assertEqual(sorted(first["Playable table"]["epics"]), sorted([by_feature["Lobby"], by_feature["Card engine"]]))
        self.assertEqual(first["Online play"]["epics"], [])
        self.assertEqual(first["Online play"]["depends_on"], [first["Playable table"]["id"]])
        ids = {m["name"]: m["id"] for m in milestones.load(self.rt)}
        self.approve("Turns", "Chat")                                                    # Chat needs Lobby, already approved
        later = {m["name"]: m for m in milestones.load(self.rt)}
        self.assertEqual({n: m["id"] for n, m in later.items()}, ids)                    # ids are stable
        self.assertEqual(len(later["Playable table"]["epics"]), 3)
        self.assertEqual(len(later["Online play"]["epics"]), 1)
        self.assertEqual(len(milestones.load(self.rt)), 3)                               # no duplicates

    def test_the_person_s_edits_to_a_milestone_survive_later_approvals(self):
        self.approve("Lobby")
        mid = next(m["id"] for m in milestones.load(self.rt) if m["name"] == "Playable table")
        milestones.update(self.rt, mid, outcome="Two friends can play a full hand", acceptance_criteria=["A hand is dealt and scored"])
        self.approve("Card engine")
        kept = milestones.get(milestones.load(self.rt), mid)
        self.assertEqual((kept["outcome"], kept["acceptance_criteria"]), ("Two friends can play a full hand", ["A hand is dealt and scored"]))

    def test_nothing_in_a_later_milestone_starts_until_the_first_is_demonstrated(self):
        self.approve(*[e["name"] for e in CARD_EPICS])
        by_feature = {f["name"]: f for f in features.load(self.rt)}
        run = {"id": "r", "features": [f["id"] for f in features.load(self.rt)], "auto_approve": False, "paused": False, "finished": False, "starting": {}}

        def starts():
            return {features.get(features.load(self.rt), fid)["name"]
                    for fid in plan_run.decide(run, features.load(self.rt), [], 9, milestones=milestones.load(self.rt))["start"]}

        self.assertEqual(starts(), {"Lobby", "Card engine"})                             # the first milestone's ready epics, nothing else
        for name in ("Lobby", "Card engine", "Turns"):
            features.set_status(self.rt, by_feature[name]["id"], "complete")
        self.assertNotIn("Matchmaking", starts())                                        # built, but the outcome isn't demonstrated yet
        first = next(m["id"] for m in milestones.load(self.rt) if m["name"] == "Playable table")
        show(self.rt, first, "Two testers played a hand end to end")
        self.assertEqual(starts(), {"Matchmaking", "Chat"})

    def test_the_next_milestone_is_elaborated_only_when_the_first_is_shown_and_its_epics_are_approved(self):
        """Progressive elaboration end to end: finish milestone 1 on evidence, and only then does milestone 2 turn into work."""
        self.approve("Lobby", "Card engine", "Turns")                                        # the first milestone's epics only
        ids = {f["name"]: f["id"] for f in features.load(self.rt)}
        rows = lambda: {r["name"]: r for r in milestones.annotate(milestones.rollup(milestones.load(self.rt), features.load(self.rt)))}
        run = {"id": "r", "features": list(ids.values()), "auto_approve": False, "paused": False, "finished": False, "starting": {}}
        starts = lambda: {features.get(features.load(self.rt), f)["name"]
                          for f in plan_run.decide(run, features.load(self.rt), [], 9, milestones=milestones.load(self.rt))["start"]}
        self.assertEqual(rows()["Playable table"]["status"], "planned")
        self.assertEqual(rows()["Online play"]["status"], "waiting")                          # nothing of it is approved or started
        self.assertEqual(rows()["Online play"]["epics"], [])
        for name in ("Lobby", "Card engine", "Turns"):
            features.set_status(self.rt, ids[name], "complete")
        self.assertEqual(rows()["Playable table"]["status"], "ready-to-demonstrate")
        self.assertEqual(rows()["Online play"]["status"], "waiting")                          # built is not shown
        self.assertEqual(starts(), set())
        show(self.rt, rows()["Playable table"]["id"], "Two testers played a hand end to end")
        after = rows()
        self.assertEqual(after["Playable table"]["status"], "complete")
        self.assertEqual(after["Online play"]["status"], "planned")                           # released, but none of its epics is approved yet
        self.assertEqual(after["Online play"]["epics"], [])
        self.assertIn("Approve Matchmaking", after["Online play"]["next_action"])             # the person is asked for exactly that
        self.assertEqual(starts(), set())
        self.assertEqual(after["Competitive"]["status"], "waiting")                           # two milestones ahead stays untouched
        self.approve("Matchmaking", "Chat")
        run["features"] = [f["id"] for f in features.load(self.rt)]                           # the run takes in the newly approved epics
        self.assertEqual(rows()["Online play"]["status"], "planned")
        self.assertEqual(starts(), {"Matchmaking", "Chat"})
        self.assertEqual(rows()["Competitive"]["status"], "waiting")
        self.assertEqual(rows()["Playable table"]["status"], "complete")                      # the earlier milestone is not disturbed

    def test_a_milestone_is_not_ready_while_an_epic_its_roadmap_needs_is_not_approved(self):
        self.approve("Lobby")
        first = next(m for m in milestones.load(self.rt) if m["name"] == "Playable table")
        self.assertEqual(first["required_epics"], ["Lobby", "Card engine", "Turns"])        # what the roadmap says it needs
        by_feature = {f["name"]: f["id"] for f in features.load(self.rt)}
        features.set_status(self.rt, by_feature["Lobby"], "complete")                       # every epic approved so far is done ...
        row = next(r for r in milestones.rollup(milestones.load(self.rt), features.load(self.rt)) if r["name"] == "Playable table")
        self.assertEqual((row["status"], row["missing_epics"]), ("in-progress", ["Card engine", "Turns"]))   # ... but that is not the milestone
        with self.assertRaisesRegex(milestones.MilestoneError, "Still needed"):
            show(self.rt, first["id"])
        self.assertIn("Approve Card engine", milestones.annotate([row])[0]["next_action"])
        self.approve("Card engine", "Turns")
        for name in ("Card engine", "Turns"):
            features.set_status(self.rt, {f["name"]: f["id"] for f in features.load(self.rt)}[name], "complete")
        row = next(r for r in milestones.rollup(milestones.load(self.rt), features.load(self.rt)) if r["name"] == "Playable table")
        self.assertEqual((row["status"], row["missing_epics"]), ("ready-to-demonstrate", []))

    def test_a_declined_epic_keeps_its_milestone_open_until_the_person_changes_what_it_needs(self):
        self.approve("Lobby", "Card engine")
        epics.decline(self.rt, [self.by_name["Turns"]["id"]])
        first = next(m for m in milestones.load(self.rt) if m["name"] == "Playable table")
        by_feature = {f["name"]: f["id"] for f in features.load(self.rt)}
        for name in ("Lobby", "Card engine"):
            features.set_status(self.rt, by_feature[name], "complete")
        rows = lambda: {r["name"]: r for r in milestones.rollup(milestones.load(self.rt), features.load(self.rt))}
        self.assertEqual(rows()["Playable table"]["missing_epics"], ["Turns"])
        milestones.update(self.rt, first["id"], epics=first["epics"])                        # the person decides it doesn't need Turns
        self.assertEqual((rows()["Playable table"]["missing_epics"], rows()["Playable table"]["status"]), ([], "ready-to-demonstrate"))

    def test_what_the_person_should_look_at_is_current_then_upcoming_then_future(self):
        self.approve("Lobby")
        rows = {m["name"]: m["focus"] for m in milestones.rollup(milestones.load(self.rt), features.load(self.rt))}
        self.assertEqual(rows, {"Playable table": "current", "Online play": "upcoming", "Competitive": "future"})

    def test_a_product_without_a_roadmap_makes_no_milestones(self):
        epics.add_suggestions(self.rt, self.parse(CARD_EPICS, CARD_MILESTONES, "small product"))
        small = {e["name"]: e for e in epics.load(self.rt)["epics"] if e["status"] == "suggested"}
        epics.approve(self.rt, [small["Lobby"]["id"]])
        self.assertEqual(milestones.load(self.rt), [])


if __name__ == "__main__":
    unittest.main()
