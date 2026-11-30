"""Progressive decomposition, slice 1: requirements with owners, parts that keep their story and order, and what a part
inherits from the job it belongs to (docs/superpowers/specs/2026-11-30-progressive-decomposition-design.md)."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import job_lineage, job_sync, living_spec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import review_ready  # noqa: E402


def req(text, rid=None):
    return {"text": text, "provenance": "explicit", "source": "user_prompt", **({"id": rid} if rid else {})}


class RequirementOwnershipTests(unittest.TestCase):
    def test_ids_are_kept_across_a_replan_and_the_planners_own_numbers_when_free(self):
        first = [req("Show the top 50 scores", "R-1"), req("Highlight my row", "R-2")]
        living_spec.assign_requirement_ids(first)
        self.assertEqual([r["id"] for r in first], ["R-1", "R-2"])
        # The replan reorders, renumbers and adds one: known text keeps its id, the new one gets the next free number.
        again = [req("Highlight my row", "R-1"), req("Filter by friends", "R-2"), req("Show the top 50 scores", "R-3")]
        renamed = living_spec.assign_requirement_ids(again, {"functional_requirements": first})
        self.assertEqual({r["text"]: r["id"] for r in again},
                         {"Highlight my row": "R-2", "Filter by friends": "R-3", "Show the top 50 scores": "R-1"})
        self.assertEqual(renamed, {"R-1": "R-2", "R-2": "R-3", "R-3": "R-1"})

    def test_unnumbered_requirements_are_numbered(self):
        items = [req("A"), req("B", "R-7"), req("C")]
        living_spec.assign_requirement_ids(items)
        self.assertEqual([r["id"] for r in items], ["R-8", "R-7", "R-9"])

    def test_stories_own_requirements_by_id_by_text_or_all_of_them_alone(self):
        requirements = [req("Players can play a full match", "R-1"), req("Players rejoin after a lost connection", "R-2")]
        stories = [{"title": "Play a match", "summary": "A full match end to end", "covers": ["R-9"]},
                   {"title": "Reconnect", "summary": "Players rejoin after a lost connection", "covers": []}]
        living_spec.assign_story_owners(stories, requirements, {"R-9": "R-1"})
        self.assertEqual([s["covers"] for s in stories], [["R-1"], ["R-2"]])
        alone = [{"title": "Everything", "covers": []}]
        living_spec.assign_story_owners(alone, requirements, {})
        self.assertEqual(alone[0]["covers"], ["R-1", "R-2"])

    def test_the_spec_carries_ids_owners_and_the_planner_sees_them(self):
        spec = living_spec.normalize({
            "title": "Multiplayer",
            "functional_requirements": [req("Players can play a full match", "R-1"), req("Players rejoin after a lost connection", "R-2")],
            "stories": [{"id": "story-1", "title": "Play a match", "covers": ["R-1"]},
                        {"id": "story-2", "title": "Reconnect", "covers": ["R-2"], "depends_on": ["story-1"]}],
            "ready_story_id": "story-1",
        }, raw_input="Multiplayer card game matches")
        self.assertEqual(spec["ready_story"]["covers"], ["R-1"])
        block = living_spec.pass_b_context(spec, {})
        self.assertIn("**The Ready Story Owns**: R-1", block)
        self.assertIn("- R-2 [explicit] Players rejoin after a lost connection", block)


class PartsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name) / ".orchestrator"

    def tearDown(self):
        self.tmp.cleanup()

    def parent(self):
        stories = [
            {"id": "story-1", "title": "Play a complete match", "summary": "Two players finish a match", "slice": "MVP",
             "acceptance_criteria": ["A match ends with a winner"], "depends_on": [], "covers": ["R-1"]},
            {"id": "story-2", "title": "Rejoin a dropped match", "summary": "Reconnect after losing the network", "slice": "Next",
             "acceptance_criteria": ["A player who reconnects within 60 s resumes"], "depends_on": ["story-1"], "covers": ["R-2"]},
            {"id": "story-3", "title": "Invite a friend", "summary": "Send an invite link", "slice": "Later",
             "acceptance_criteria": [], "depends_on": ["Rejoin a dropped match"], "covers": ["R-3"]},
        ]
        return {"job_id": "20261130-feature-mp", "title": "Multiplayer", "feature": "mp",
                "spec": {"stories": stories, "ready_story": stories[0],
                         "deferred": ["Rejoin a dropped match: Reconnect after losing the network", "Invite a friend: Send an invite link"]},
                "plan": {"deferred": ["Rejoin a dropped match: Reconnect after losing the network",
                                      "Invite a friend: Send an invite link", "Spectator mode for tournaments"]}}

    def load(self, job_id):
        return json.loads((self.runtime / "jobs" / f"{job_id}.json").read_text())

    def test_each_later_story_becomes_a_part_with_its_story_and_order(self):
        parent = self.parent()
        made = living_spec.create_deferred_backlog_jobs(self.runtime, parent)
        parts = [self.load(i) for i in made]
        self.assertEqual([p["title"] for p in parts], ["Rejoin a dropped match", "Invite a friend", "Spectator mode for tournaments"])
        rejoin, invite, spectator = parts
        self.assertEqual((rejoin["parent_job_id"], rejoin["deferred_from"], rejoin["status"]), ("20261130-feature-mp",) * 2 + ("backlog",))
        self.assertEqual(rejoin["story"], {"id": "story-2", "title": "Rejoin a dropped match", "slice": "Next", "covers": ["R-2"],
                                           "acceptance_criteria": ["A player who reconnects within 60 s resumes"]})
        self.assertEqual(rejoin["depends_on"], ["20261130-feature-mp"])        # waits for the job's own first story
        self.assertEqual(invite["depends_on"], [rejoin["job_id"]])             # named by title
        self.assertIn("Done when:\n- A player who reconnects within 60 s resumes", rejoin["description"])
        self.assertNotIn("story", spectator)                                   # a plain deferred line still makes a part
        self.assertEqual(parent["story"]["id"], "story-1")                     # the job owns its first story explicitly
        self.assertEqual(living_spec.create_deferred_backlog_jobs(self.runtime, parent), made)  # nothing new the second time

    def test_planning_a_part_keeps_its_place_in_the_job(self):
        parent = self.parent()
        waiting = living_spec.create_deferred_backlog_jobs(self.runtime, parent)[0]
        planned = {"job_id": "20261201-feature-rejoin"}
        self.assertTrue(living_spec.replace_waiting_job(self.runtime, waiting, planned))
        self.assertEqual((planned["parent_job_id"], planned["story"]["id"], planned["depends_on"]),
                         ("20261130-feature-mp", "story-2", ["20261130-feature-mp"]))


class InheritedContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)
        (self.runtime / "jobs" / "archive").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, job, archived=False):
        folder = self.runtime / "jobs" / ("archive" if archived else "")
        (folder / f"{job['job_id']}.json").write_text(json.dumps(job))
        return job

    def family(self):
        self.save({"job_id": "game", "title": "Card game", "spec": {"non_goals": [{"text": "No real-money wagering"}],
                                                                     "constraints": [{"text": "Must run on iPhone SE"}]}})
        parent = self.save({"job_id": "mp", "title": "Multiplayer", "parent_job_id": "game", "status": "completed",
                            "story": {"id": "story-1", "title": "Play a complete match"},
                            "deferred_job_ids": ["invite", "rejoin"],
                            "spec": {"intent": "Play cards with a friend", "expected_outcome": "Two people finish a match",
                                     "non_goals": [{"text": "No offline play"}],
                                     "success_criteria": [{"text": "Matches complete without desync"}],
                                     "functional_requirements": [{"id": "R-1", "text": "Play a match"},
                                                                 {"id": "R-2", "text": "Rejoin after a dropped connection"}]}})
        self.save({"job_id": "invite", "title": "Invite a friend", "status": "completed", "plan": {"summary": "Invite links"}},
                  archived=True)
        return parent, {"job_id": "rejoin", "title": "Rejoin", "parent_job_id": "mp", "story": {"covers": ["R-2"]}}

    def test_a_part_inherits_non_goals_constraints_and_its_requirements_from_every_job_above(self):
        _, part = self.family()
        block, inherited = job_lineage.context(self.runtime, part)
        self.assertIn('one part of "Multiplayer"', block)
        for text in ("No offline play", "No real-money wagering", "Must run on iPhone SE", "R-2: Rejoin after a dropped connection",
                     "Intent: Play cards with a friend", "Matches complete without desync",
                     "Play a complete match (built by the job itself)", "Invite a friend: Invite links"):
            self.assertIn(text, block)
        self.assertNotIn("R-1", block)                                       # another part's requirement
        self.assertEqual(inherited, {"from": ["mp", "game"], "requirements": ["R-2"],
                                     "non_goals": ["No offline play", "No real-money wagering"]})

    def test_the_block_is_bounded_and_non_goals_are_never_what_is_cut(self):
        parent, part = self.family()
        parent["spec"]["success_criteria"] = [{"text": "x" * 400} for _ in range(10)]
        self.save(parent)
        block, _ = job_lineage.context(self.runtime, part)
        self.assertLessEqual(len(block), job_lineage.BUDGET)
        self.assertIn("No real-money wagering", block)
        self.assertNotIn("x" * 400, block)

    def test_a_job_on_its_own_or_a_loop_inherits_nothing_and_ends(self):
        self.assertEqual(job_lineage.context(self.runtime, {"job_id": "solo"}), ("", None))
        self.save({"job_id": "a", "parent_job_id": "b"})
        self.save({"job_id": "b", "parent_job_id": "a"})
        self.assertEqual([j["job_id"] for j in job_lineage.ancestors(self.runtime, {"job_id": "c", "parent_job_id": "a"})], ["a", "b"])
        self.assertIsNone(job_lineage.find(self.runtime, "../etc/passwd"))

    def test_a_part_plan_that_builds_a_ruled_out_thing_becomes_a_question(self):
        _, part = self.family()
        _, inherited = job_lineage.context(self.runtime, part)
        self.assertEqual(job_lineage.conflicts(inherited, {"summary": "Rejoin, with offline play while disconnected"}),
                         ["The job this is part of rules out 'No offline play', but this plan includes it (matched 'offline play')."])
        self.assertEqual(job_lineage.conflicts(inherited, {"summary": "Rejoin within 60 seconds"}), [])


class EvidenceAndSyncTests(unittest.TestCase):
    def test_the_review_keeps_the_criteria_it_judged_met(self):
        outcome = review_ready.parse_review_outcome(
            "## Blockers\nNone\n## Acceptance criteria\n- Resumes within 60 s: **Met** (match.py:40)\n"
            "- Shows a banner: **Not met**\n- Logs the drop: **Can't tell** (no log seen)\n## Verdict\nRequest changes: banner missing.")
        self.assertEqual(outcome["met_criteria"], ["- Resumes within 60 s: **Met** (match.py:40)"])
        self.assertEqual(len(outcome["unmet_criteria"]), 1)

    def test_parts_links_travel_between_computers(self):
        for field in ("parent_job_id", "story", "depends_on", "inherited"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS)


class PlanningAPartTests(unittest.TestCase):
    """The real planner (new_job.main) with a stand-in model: a waiting part is planned with what it inherits."""

    def test_a_part_is_planned_with_its_inheritance_and_a_ruled_out_plan_becomes_a_question(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as state_tmp:
            root = Path(tmp)
            old_env, old_modules = os.environ.copy(), dict(sys.modules)
            try:
                os.environ.update(ORCHESTRATOR_PROJECT_ROOT=str(root), ORCHESTRATOR_RUNTIME_DIR=".orchestrator",
                                  ORCHESTRATOR_USER_STATE_DIR=state_tmp)
                subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
                (root / "README.md").write_text("# Test")
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job")]:
                    del sys.modules[mod]
                from orchestrator import cli
                cli.main(["init", "--root", str(root), "--project-name", "Test", "--base-branch", "main"])
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job")]:
                    del sys.modules[mod]
                from orchestrator.scripts import common, new_job

                jobs = root / ".orchestrator" / "jobs"
                jobs.mkdir(parents=True, exist_ok=True)
                (jobs / "mp.json").write_text(json.dumps({
                    "job_id": "mp", "title": "Multiplayer", "status": "completed",
                    "spec": {"non_goals": [{"text": "No offline play"}],
                             "functional_requirements": [{"id": "R-2", "text": "Rejoin after a dropped connection"}]}}))
                (jobs / "part.json").write_text(json.dumps({
                    "job_id": "part", "title": "Rejoin a dropped match", "status": "backlog", "type": "epic",
                    "parent_job_id": "mp", "deferred_from": "mp", "story": {"id": "story-2", "covers": ["R-2"]}}))

                def make_paths(job_id):
                    out = root / ".orchestrator" / "output" / job_id
                    out.mkdir(parents=True, exist_ok=True)
                    return common.JobPaths(job_file=jobs / f"{job_id}.json", brief_file=out / "brief.md", output_dir=out)

                prompts = []

                def planner(model, prompt, *a, **k):
                    prompts.append(prompt)
                    return (json.dumps({
                        "pass": "combined", "title": "Rejoin a dropped match", "summary": "Rejoin, with offline play while disconnected",
                        "tasks": [{"title": "A dropped player rejoins end to end", "description": "Reconnect", "acceptance_criteria": ["Rejoins"],
                                   "likely_files": ["README.md"], "tests": ["test_rejoin"], "complexity": "small"}],
                        "test_cases": [{"title": "Rejoins", "type": "unit", "expected": "Resumes", "covers": ["Rejoins"], "tests": ["test_rejoin"]}],
                    }), "mock-model", "sid-1")

                with patch.object(new_job, "ROOT", root), patch.object(new_job, "make_job_paths", side_effect=make_paths), \
                     patch.object(new_job, "run_llm", side_effect=planner), patch("sys.stdin", io.StringIO("")):
                    new_job.main(["feature", "--summary", "Rejoin a dropped match", "--replaces", "part", "--branch-mode", "manual",
                                  "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"])

                self.assertIn('### FROM THE JOB THIS IS PART OF ###\nThis job is one part of "Multiplayer"', prompts[0])
                self.assertIn("R-2: Rejoin after a dropped connection", prompts[0])
                planned = [json.loads(f.read_text()) for f in jobs.glob("*.json") if f.stem not in ("mp",)]
                self.assertEqual(len(planned), 1)                                  # it took the waiting part's place
                job = planned[0]
                self.assertEqual((job["parent_job_id"], job["story"]["id"], job["inherited"]["non_goals"]),
                                 ("mp", "story-2", ["No offline play"]))
                self.assertIn("rules out 'No offline play'", job.get("human_clarification_question") or "")
            finally:
                os.environ.clear()
                os.environ.update(old_env)
                sys.modules.clear()
                sys.modules.update(old_modules)


if __name__ == "__main__":
    unittest.main()
