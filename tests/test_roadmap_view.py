"""Adaptive product planning, slice 6: the roadmap on the Product page. Only a product planned as milestones shows it; what is
under way and what comes next show in full and later milestones stay one line; and what each needs from the person (a decision,
a failed check, showing the outcome) is worked out on the computer and only drawn by the page."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import decisions, features, integration_check, milestones
from tests.milestone_helpers import show
from tests.test_web_ui import UI_HEADERS, ServerTestCase

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"

HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { globalThis: null };
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const f of ['html.js', 'feature-plan.js']) vm.runInContext(fs.readFileSync(process.argv[1] + '/' + f, 'utf8'), ctx);
ctx.input = JSON.parse(process.argv[2]);
console.log(JSON.stringify(vm.runInContext(process.argv[3], ctx)));
"""


class AnnotateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rt = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.lobby = features.create(self.rt, "Lobby")["id"]
        self.cards = features.create(self.rt, "Card play", depends_on=[self.lobby])["id"]
        self.chat = features.create(self.rt, "Chat")["id"]
        self.first = milestones.create(self.rt, "First playable", "Two people play a hand", ["A hand is scored"], epics=[self.lobby, self.cards])["id"]
        self.second = milestones.create(self.rt, "Social", "Friends chat", ["A message arrives"], epics=[self.chat], depends_on=[self.first])["id"]

    def rows(self, holds=None, blockers=None):
        rows = milestones.rollup(milestones.load(self.rt), features.load(self.rt))
        return {r["id"]: r for r in milestones.annotate(rows, holds, blockers)}

    def test_the_next_action_follows_what_is_in_the_way(self):
        self.assertEqual(self.rows()[self.first]["next_action"], "Start Lobby.")
        self.assertEqual(self.rows()[self.second]["next_action"], 'Waiting for "First playable".')
        features.set_status(self.rt, self.lobby, "in-progress")
        self.assertEqual(self.rows()[self.first]["next_action"], "Finish Lobby, Card play.")
        for fid in (self.lobby, self.cards):
            features.set_status(self.rt, fid, "complete")
        self.assertEqual(self.rows()[self.first]["next_action"], "Show the outcome and record the evidence.")
        show(self.rt, self.first, "Played a hand")
        self.assertEqual(self.rows()[self.first]["next_action"], "")

    def test_a_decision_or_a_failed_check_comes_before_showing_or_finishing(self):
        held = {self.cards: ["D-abc123: Do players pay?"]}
        self.assertEqual(self.rows(held)[self.first]["next_action"], "Answer: D-abc123: Do players pay?")
        self.assertEqual(self.rows(held)[self.first]["decisions"], ["D-abc123: Do players pay?"])
        row = self.rows(held, {self.lobby: "The last combined check failed"})[self.first]
        self.assertEqual((row["next_action"], [b["name"] for b in row["blockers"]]), ("Fix Lobby: its jobs don't work together.", ["Lobby"]))

    def test_a_milestone_with_no_epics_asks_for_them(self):
        empty = milestones.create(self.rt, "Someday", "Later", ["Done"])["id"]
        self.assertEqual(self.rows()[empty]["next_action"], "Add the epics this milestone needs.")


class TheServerGivesTheRoadmapTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.rt = self.root / ".orchestrator"
        self.lobby = features.create(self.rt, "Lobby")["id"]
        self.mid = milestones.create(self.rt, "First playable", "Two people play", ["A hand is scored"], epics=[self.lobby])["id"]

    def row(self, path="/api/milestones"):
        _, data = self.request("GET", path)
        return data["milestones"][0] if path == "/api/milestones" else data["milestones"][0]

    def test_the_product_page_data_carries_the_roadmap_and_a_plain_product_carries_none(self):
        self.assertEqual(self.row("/api/epics")["name"], "First playable")
        for m in milestones.load(self.rt):
            milestones.delete(self.rt, m["id"])
        _, data = self.request("GET", "/api/epics")
        self.assertEqual(data["milestones"], [])

    def test_an_open_blocking_decision_and_a_failed_check_reach_the_row(self):
        decisions.open_decision(decisions.runtime_for(self.root), "Do players pay a subscription price?", kind="product", affects={"product": True})
        integration_check.save_result(self.rt, self.lobby, {"at": 1.0, "status": "test-failed", "conflicts": []})
        row = self.row()
        self.assertTrue(row["decisions"][0].endswith("Do players pay a subscription price?"))
        self.assertEqual([b["feature"] for b in row["blockers"]], [self.lobby])
        self.assertTrue(row["next_action"].startswith("Fix Lobby"))


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class TheRoadmapCardTests(unittest.TestCase):
    def js(self, data, expression):
        out = subprocess.run(["node", "-e", HARNESS, str(STATIC), json.dumps(data), expression], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def render(self, rows, owner=True):
        return self.js(rows, f"globalThis.FeaturePlan.renderRoadmap(input, {{owner: {str(owner).lower()}}})")

    def row(self, **kw):
        base = {"id": "m1", "name": "First playable", "outcome": "Two people play a hand", "status": "in-progress", "focus": "current", "layer": 0,
                "epics_total": 2, "epics_done": 1, "epics_detail": [{"id": "a", "name": "Lobby", "state": "complete"}, {"id": "b", "name": "Card play", "state": "in-progress"}],
                "acceptance_criteria": ["A hand is scored"], "waiting_on": [], "waiting_on_names": [], "demonstrated": None, "demonstration_stale": False,
                "improvements": [], "stop": False, "decisions": [], "blockers": [], "next_action": "Finish Card play."}
        return {**base, **kw}

    def test_a_product_without_milestones_shows_nothing(self):
        self.assertEqual(self.render([]), "")

    def test_what_is_under_way_shows_in_full_and_later_milestones_stay_light(self):
        html = self.render([self.row(), self.row(id="m2", name="Social", status="waiting", focus="future", layer=1, outcome="Friends chat",
                                                  next_action='Waiting for "First playable".')])
        now, later = html.split("Later")
        self.assertIn("1/2 epics complete", now)
        self.assertIn("Acceptance criteria", now)
        self.assertIn("Next:</strong> Finish Card play.", now)
        self.assertIn("Social", later)
        self.assertIn("Friends chat", later)
        self.assertNotIn("Acceptance criteria", later)                        # not planned in detail before its turn
        self.assertNotIn("epics complete", later)

    def test_a_decision_and_a_blocker_are_shown_and_the_blocker_can_be_set_aside_by_the_owner(self):
        row = self.row(decisions=["D-abc123: Do players pay?"], blockers=[{"feature": "b", "name": "Card play", "why": "The last combined check failed"}])
        html = self.render([row])
        self.assertIn("Waiting for a decision: D-abc123: Do players pay?", html)
        self.assertIn('data-ms-waive="b"', html)
        self.assertNotIn("data-ms-waive", self.render([row], owner=False))

    def test_showing_it_is_offered_only_once_every_epic_is_done(self):
        self.assertNotIn("data-ms-demonstrate", self.render([self.row()]))
        ready = self.row(status="ready-to-demonstrate", epics_done=2, next_action="Show the outcome and record the evidence.")
        self.assertIn('data-ms-demonstrate="m1"', self.render([ready]))
        self.assertNotIn("data-ms-demonstrate", self.render([ready], owner=False))

    def test_a_complete_milestone_says_it_is_done_and_keeps_improvements_apart(self):
        done = self.row(status="complete", focus="complete", stop=True, next_action="", improvements=["Sound effects"],
                        demonstrated={"at": 1, "by": "you", "evidence": "Played a hand on the build", "epics": ["a", "b"],
                                      "criteria": [{"criterion": "A hand is scored", "evidence": "Scored 21 at the table"}]})
        html = self.render([done])
        self.assertIn("Evidence for each criterion", html)
        self.assertIn("A hand is scored", html)
        self.assertIn("Scored 21 at the table", html)
        self.assertIn("Done. More work on it is optional.", html)
        self.assertIn("Optional improvements (1)", html)
        self.assertIn("Shown: Played a hand on the build", html)
        self.assertNotIn("data-ms-demonstrate", html)

    def test_an_open_decision_is_said_once_and_not_on_a_finished_milestone(self):
        asked = self.row(decisions=["D-abc123: Do players pay?"], next_action="Answer: D-abc123: Do players pay?")
        self.assertEqual(self.render([asked]).count("Do players pay?"), 1)                  # the Next: line says it
        finished = self.row(status="complete", focus="complete", stop=True, next_action="", decisions=["D-abc123: Do players pay?"])
        self.assertNotIn("Do players pay?", self.render([finished]))

    def test_a_milestone_that_has_not_started_offers_no_button(self):
        for status in ("waiting", "planned"):
            self.assertNotIn("<button", self.render([self.row(status=status, focus="upcoming", epics_done=0)]), status)
        self.assertIn("data-ms-improve", self.render([self.row()]))                            # under way: improvements can be noted

    def test_the_form_for_showing_a_milestone_asks_for_each_criterion_and_sends_them_in_order(self):
        m = self.row(acceptance_criteria=["A hand is dealt", "A winner is <b>shown</b>"])
        html = self.js(m, "globalThis.FeaturePlan.renderDemonstrateForm(input)")
        self.assertEqual(html.count('<textarea name="c'), 2)
        self.assertIn('name="c0"', html)
        self.assertIn('name="c1"', html)
        self.assertIn("A winner is &lt;b&gt;shown&lt;/b&gt;", html)
        self.assertNotIn("<b>shown</b>", html)
        body = self.js({"m": m, "v": {"c0": " Dealt 5 ", "c1": "", "evidence": "", "improvements": "Faster\n\n Sound "}},
                       "globalThis.FeaturePlan.demonstrateBody(input.m, input.v)")
        self.assertEqual(body, {"criteria": ["Dealt 5", ""], "evidence": "", "improvements": ["Faster", "Sound"]})   # the computer refuses the blank one

    def test_a_milestone_missing_an_epic_the_roadmap_needs_says_so(self):
        html = self.render([self.row(missing_epics=["Card engine"], next_action="Approve Card engine: this milestone needs it.")])
        self.assertIn("Still needed and not here: Card engine", html)
        self.assertIn("Approve Card engine", html)

    def test_a_reopened_epic_says_to_show_it_again(self):
        row = self.row(demonstrated={"at": 1, "by": "you", "evidence": "Played a hand", "epics": ["a"]}, demonstration_stale=True)
        self.assertIn("show it again", self.render([row]))

    def test_everything_from_the_computer_is_escaped(self):
        html = self.render([self.row(name="<img src=x onerror=alert(1)>", outcome="<script>1</script>", next_action="<b>x</b>")])
        self.assertNotIn("<img", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("<b>x", html)


class ThePageWiresTheRoadmapTests(unittest.TestCase):
    def test_the_epics_section_shows_the_roadmap_and_wires_its_actions(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        for needle in ("FeaturePlan.renderRoadmap(ov.milestones, { owner })", "data-ms-demonstrate", "data-ms-improve", "data-ms-waive",
                       "/demonstrate`", "/improvements`", "/integration-waiver`"):
            self.assertIn(needle, app)


if __name__ == "__main__":
    unittest.main()
