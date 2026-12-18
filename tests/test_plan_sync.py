"""Adaptive product planning, slice 4b: the product plan (features, epic breakdown, milestones, decisions) is the same on all the
computers working on a project, through the project's own repository (refs/orchestrator/state). These run two computers against
a real bare remote, like test_product_sync."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestrator import decisions, epics, features, milestones, oversight, plan_run, plan_sync, product_sync, state_ref  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def snap(features_=(), milestones_=(), decisions_=(), epic_list=(), breakdown=None):
    s = plan_sync._empty()
    s.update(features=list(features_), milestones=list(milestones_), decisions=list(decisions_))
    s["epics"] = {"breakdown": breakdown, "epics": list(epic_list)}
    return s


def rec(i, **kw):
    return {"id": i, "created": 1.0, **kw}


class MergeTests(unittest.TestCase):
    def merge(self, base, local, remote):
        return plan_sync.merge(base, local, remote)

    def test_a_record_only_one_side_added_is_kept_and_both_sides_additions_are_joined(self):
        merged, found = self.merge(snap(), snap(features_=[rec("a")]), snap(features_=[rec("b")]))
        self.assertEqual(([r["id"] for r in merged["features"]], found), (["a", "b"], []))

    def test_a_record_only_one_side_changed_takes_that_side(self):
        base = snap(decisions_=[rec("D-1", answer="x")])
        merged, found = self.merge(base, base, snap(decisions_=[rec("D-1", answer="y")]))
        self.assertEqual((merged["decisions"][0]["answer"], found), ("y", []))
        merged, found = self.merge(base, snap(decisions_=[rec("D-1", answer="z")]), base)
        self.assertEqual((merged["decisions"][0]["answer"], found), ("z", []))

    def test_a_removal_on_one_side_stands_unless_the_other_side_changed_the_record(self):
        base = snap(milestones_=[rec("m", outcome="a")])
        self.assertEqual(self.merge(base, snap(), base)[0]["milestones"], [])
        self.assertEqual(self.merge(base, base, snap())[0]["milestones"], [])
        merged, found = self.merge(base, snap(), snap(milestones_=[rec("m", outcome="b")]))
        self.assertEqual([r["outcome"] for r in merged["milestones"]], ["b"])     # changed elsewhere: it stays, with a note
        self.assertEqual(len(found), 1)

    def test_both_changing_a_record_keeps_this_computers_and_sets_the_other_aside(self):
        base = snap(features_=[rec("f", summary="x")])
        merged, found = self.merge(base, snap(features_=[rec("f", summary="mine")]), snap(features_=[rec("f", summary="theirs")]))
        self.assertEqual(merged["features"][0]["summary"], "mine")
        self.assertEqual(found, [{"store": "features", "id": "f", "other": rec("f", summary="theirs")}])

    def test_both_adding_the_same_id_differently_is_a_conflict_not_a_loss(self):
        merged, found = self.merge(snap(), snap(features_=[rec("lobby", summary="mine")]), snap(features_=[rec("lobby", summary="theirs")]))
        self.assertEqual((len(merged["features"]), found[0]["other"]["summary"]), (1, "theirs"))

    def test_the_breakdown_and_its_epics_merge_too(self):
        base = snap(epic_list=[rec("ep-1", name="A", status="suggested")], breakdown={"technique": "list"})
        remote = snap(epic_list=[rec("ep-1", name="A", status="approved"), rec("ep-2", name="B", status="suggested")], breakdown={"technique": "list"})
        merged, found = self.merge(base, base, remote)
        self.assertEqual(([e["status"] for e in merged["epics"]["epics"]], found), (["approved", "suggested"], []))
        _, found = self.merge(base, snap(breakdown={"technique": "wbs"}), snap(breakdown={"technique": "story_map"}))
        self.assertEqual(found[0]["store"], "breakdown")

    def test_the_result_is_the_same_whichever_computer_merges(self):
        base = snap(features_=[rec("a")])
        one = snap(features_=[rec("a"), rec("b", created=2.0)], decisions_=[rec("D-1")])
        two = snap(features_=[rec("a"), rec("c", created=3.0)], milestones_=[rec("m")])
        self.assertEqual(self.merge(base, one, two)[0], self.merge(base, two, one)[0])


class TwoComputers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.remote = base / "remote.git"
        git(base, "init", "-q", "--bare", str(self.remote))
        self.root = {}
        for name in ("studio", "laptop"):
            root = base / name
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            git(root, "remote", "add", "origin", str(self.remote))
            (root / ".orchestrator").mkdir()
            state_ref.set_consent(root, True)
            self.root[name] = root
        self.card = self.build("studio")

    def rt(self, name):
        return self.root[name] / ".orchestrator"

    def sync(self, name):
        return plan_sync.sync_project(self.root[name], name=name.capitalize())

    def build(self, name):
        """A small card-game plan on one computer: two epics, a milestone and a blocking decision."""
        rt = self.rt(name)
        lobby = features.create(rt, "Lobby")["id"]
        cards = features.create(rt, "Card engine", depends_on=[lobby])["id"]
        m = milestones.create(rt, "Playable table", "Two people play a hand", ["A hand is dealt and scored"], epics=[lobby, cards])["id"]
        d = decisions.open_decision(decisions.runtime_for(self.root[name]), "Do players pay a subscription price?", recommended="Free to play",
                                    affects={"features": [cards]})["id"]
        return {"lobby": lobby, "cards": cards, "milestone": m, "decision": d}

    def ids(self, name, store):
        loaders = {"features": lambda: features.load(self.rt(name)), "milestones": lambda: milestones.load(self.rt(name)),
                   "decisions": lambda: decisions.load(decisions.runtime_for(self.root[name]))}
        return sorted(r["id"] for r in loaders[store]())


class SyncTests(TwoComputers):
    def test_a_new_computer_gets_the_whole_plan(self):
        self.assertEqual(self.sync("studio"), "pushed")
        self.assertEqual(self.sync("laptop"), "pulled")
        for store in ("features", "milestones", "decisions"):
            self.assertEqual(self.ids("laptop", store), self.ids("studio", store), store)
        self.assertEqual(self.ids("laptop", "decisions"), [self.card["decision"]])
        self.assertEqual((self.sync("studio"), self.sync("laptop")), ("idle", "idle"))

    def test_an_edit_here_reaches_the_other_computer(self):
        self.sync("studio"), self.sync("laptop")
        decisions.accept(decisions.runtime_for(self.root["laptop"]), self.card["decision"], "Free to play")
        self.assertEqual(self.sync("laptop"), "pushed")
        self.assertEqual(self.sync("studio"), "pulled")
        self.assertEqual(decisions.load(decisions.runtime_for(self.root["studio"]))[0]["status"], "accepted")

    def test_work_on_different_records_merges_and_both_converge(self):
        self.sync("studio"), self.sync("laptop")
        features.create(self.rt("studio"), "Chat")
        milestones.update(self.rt("laptop"), self.card["milestone"], outcome="Two friends play a full hand")
        self.assertEqual(self.sync("studio"), "pushed")
        self.assertEqual(self.sync("laptop"), "merged")
        self.assertEqual(self.sync("studio"), "pulled")
        for store in ("features", "milestones"):
            self.assertEqual(self.ids("studio", store), self.ids("laptop", store))
        self.assertEqual(milestones.load(self.rt("studio"))[0]["outcome"], "Two friends play a full hand")
        self.assertEqual((self.sync("studio"), self.sync("laptop")), ("idle", "idle"))

    def test_decisions_recorded_on_both_while_apart_all_survive_with_their_own_ids(self):
        self.sync("studio"), self.sync("laptop")
        a = decisions.open_decision(decisions.runtime_for(self.root["studio"]), "Which privacy policy applies to chat?", kind="product")["id"]
        b = decisions.open_decision(decisions.runtime_for(self.root["laptop"]), "Which payment provider do we use?", kind="product")["id"]
        self.assertNotEqual(a, b)
        self.sync("studio"), self.sync("laptop"), self.sync("studio")
        want = sorted([self.card["decision"], a, b])
        self.assertEqual((self.ids("studio", "decisions"), self.ids("laptop", "decisions")), (want, want))

    def test_the_same_record_changed_on_both_keeps_one_and_sets_the_other_aside(self):
        self.sync("studio"), self.sync("laptop")
        features.update(self.rt("studio"), self.card["lobby"], summary="Where players meet")
        features.update(self.rt("laptop"), self.card["lobby"], summary="A waiting room")
        self.assertEqual(self.sync("studio"), "pushed")
        self.assertEqual(self.sync("laptop"), "pushed, 1 kept")      # this computer's version stands, the other's is set aside
        kept = plan_sync.conflicts(self.root["laptop"])
        self.assertEqual((kept[0]["store"], kept[0]["id"], kept[0]["other"]["summary"], kept[0]["from"]), ("features", self.card["lobby"], "Where players meet", "Studio"))
        self.assertEqual(self.sync("studio"), "pulled")
        self.assertEqual(features.get(features.load(self.rt("studio")), self.card["lobby"])["summary"], "A waiting room")
        self.assertEqual((self.sync("studio"), self.sync("laptop")), ("idle", "idle"))

    def test_the_epic_breakdown_travels(self):
        proposal = {"technique": "list", "technique_name": "Short list", "rationale": "", "open_questions": [], "detail": "sparse", "warnings": [],
                    "features": [{"name": "Chat", "summary": "s", "requirements": [], "stories": [], "slice": "", "paths": [], "depends_on": [], "serves": "", "layer": 0}]}
        epics.add_suggestions(self.rt("studio"), proposal)
        self.sync("studio"), self.sync("laptop")
        self.assertEqual([e["name"] for e in epics.load(self.rt("laptop"))["epics"]], ["Chat"])
        self.assertEqual(epics.load(self.rt("laptop"))["breakdown"]["technique"], "list")

    def test_nothing_is_shared_when_sharing_is_off_or_there_is_no_remote(self):
        state_ref.set_consent(self.root["studio"], False)
        self.assertEqual(self.sync("studio"), "off")
        git(self.root["laptop"], "remote", "remove", "origin")
        self.assertEqual(self.sync("laptop"), "no remote")
        self.assertEqual(git(self.remote, "for-each-ref"), "")

    def test_an_empty_computer_never_wipes_the_shared_plan(self):
        self.sync("studio")
        self.assertEqual(self.sync("laptop"), "pulled")                         # empty here: it takes the plan, never pushes nothing over it
        before = git(self.remote, "rev-parse", state_ref.REF)
        self.assertEqual(self.sync("laptop"), "idle")
        self.assertEqual(git(self.remote, "rev-parse", state_ref.REF), before)

    def test_a_newer_format_is_refused_not_overwritten(self):
        self.sync("studio")
        head = state_ref.fetch(self.root["laptop"])
        newer = json.dumps({**json.loads(state_ref.read(self.root["laptop"], head, plan_sync.PATH)), "version": 99}).encode()
        sha = state_ref.commit(self.root["laptop"], head, {plan_sync.PATH: newer}, "newer", "Laptop")
        self.assertTrue(state_ref.push(self.root["laptop"], sha))
        with self.assertRaisesRegex(state_ref.StateRefError, "update Orchestrator"):
            self.sync("studio")

    def test_the_product_document_round_and_the_plan_round_leave_each_other_alone(self):
        self.sync("studio")
        from orchestrator.prd import Prd, replace_section, template
        Prd(self.root["laptop"], self.rt("laptop")).write(replace_section(template(), "pitch", "A card game."), "you")
        self.assertEqual(product_sync.sync_project(self.root["laptop"], name="Laptop"), "pushed")       # an older computer's round
        head = state_ref.fetch(self.root["studio"])
        self.assertIsNotNone(state_ref.read(self.root["studio"], head, plan_sync.PATH))                  # the plan file is still there
        self.assertEqual(self.sync("laptop"), "pulled")

    def test_the_scheduled_round_does_both_and_says_so(self):
        results = product_sync.sync_all(self.root["studio"])
        self.assertTrue(results[str(self.root["studio"])].endswith("plan pushed"), results)


class ResumeOnAnotherComputerTests(TwoComputers):
    """What a job needs to carry on elsewhere: the product text already travels; now the decisions, epics and milestones do too."""

    def test_the_planner_gets_the_same_decisions_and_the_work_they_hold_still_waits(self):
        decisions.accept(decisions.runtime_for(self.root["studio"]), self.card["decision"], "Free to play", rationale="Lowest barrier")
        self.sync("studio"), self.sync("laptop")
        job = {"job_id": "j", "feature": self.card["cards"]}
        here = decisions.context_block(decisions.load(decisions.runtime_for(self.root["studio"])), job)
        there = decisions.context_block(decisions.load(decisions.runtime_for(self.root["laptop"])), job)
        self.assertEqual(here, there)
        self.assertIn(f"{self.card['decision']} (product-defining)", there)
        self.assertIn("Why: Lowest barrier", there)

    def test_an_approval_made_on_one_computer_still_holds_on_the_other_until_a_decision_changes(self):
        decisions.accept(decisions.runtime_for(self.root["studio"]), self.card["decision"], "Free to play")
        job = {"job_id": "j", "feature": self.card["cards"], "verification_required": True, "status": "planned",
               "plan": {"tasks": [{"title": "T", "description": "d", "likely_files": ["a.py"], "acceptance_criteria": ["x"], "tests": ["t"]}]},
               "spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}], "acceptance_criteria": ["x"]}}
        oversight.approve(job, "architect", self.root["studio"])
        self.assertEqual(oversight.dispatch_block(job, self.root["studio"]), "")
        self.sync("studio"), self.sync("laptop")
        self.assertEqual(oversight.dispatch_block(job, self.root["laptop"]), "")          # same plan, same decisions: nothing to redo
        decisions.supersede(decisions.runtime_for(self.root["laptop"]), self.card["decision"], "Subscription")
        self.sync("laptop"), self.sync("studio")
        self.assertIn("changed after it was approved", oversight.dispatch_block(job, self.root["studio"]))   # a decision made elsewhere reaches here

    def test_a_blocking_decision_holds_the_same_work_on_both_computers_and_the_rest_carries_on(self):
        self.sync("studio"), self.sync("laptop")
        for name in ("studio", "laptop"):
            fs = features.load(self.rt(name))
            held = decisions.holds(decisions.load(decisions.runtime_for(self.root[name])), [f["id"] for f in fs])
            run = {"id": "r", "features": [f["id"] for f in fs], "auto_approve": False, "paused": False, "finished": False, "starting": {}}
            out = plan_run.decide(run, fs, [], 5, holds=held, milestones=milestones.load(self.rt(name)))
            self.assertEqual(out["start"], [self.card["lobby"]], name)                     # the card engine waits for its decision (and the lobby)
            self.assertIn(self.card["cards"], held)

    def test_the_milestones_and_their_epics_are_there_to_continue_from(self):
        self.sync("studio"), self.sync("laptop")
        rows = milestones.rollup(milestones.load(self.rt("laptop")), features.load(self.rt("laptop")))
        self.assertEqual((rows[0]["name"], rows[0]["epics_total"], rows[0]["status"]), ("Playable table", 2, "planned"))


if __name__ == "__main__":
    unittest.main()
