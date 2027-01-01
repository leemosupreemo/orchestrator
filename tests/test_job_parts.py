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
        self.assertEqual([p["title"] for p in parts], ["Rejoin a dropped match", "Invite a friend"])   # the stories are the parts
        rejoin, invite = parts
        self.assertEqual((rejoin["parent_job_id"], rejoin["deferred_from"], rejoin["status"]), ("20261130-feature-mp",) * 2 + ("backlog",))
        self.assertEqual(rejoin["story"], {"id": "story-2", "title": "Rejoin a dropped match", "slice": "Next", "covers": ["R-2"],
                                           "acceptance_criteria": ["A player who reconnects within 60 s resumes"]})
        self.assertEqual(rejoin["depends_on"], ["20261130-feature-mp"])        # waits for the job's own first story
        self.assertEqual(invite["depends_on"], [rejoin["job_id"]])             # named by title
        self.assertIn("Done when:\n- A player who reconnects within 60 s resumes", rejoin["description"])
        self.assertEqual(parent["story"]["id"], "story-1")                     # the job owns its first story explicitly
        self.assertEqual(living_spec.create_deferred_backlog_jobs(self.runtime, parent), made)  # nothing new the second time

    def test_reworded_deferred_lines_dont_duplicate_the_story_parts(self):
        # Job 21's real case: three planning passes left the same stories in plan.deferred, reworded each time.
        parent = self.parent()
        parent["plan"]["deferred"] = ["story-2 — Complete the remainder of Camelot Hills", "Rejoin a dropped match beyond the lobby",
                                      "Invite friends by link: send it from the lobby", "story-3 — Invite a friend"]
        made = living_spec.create_deferred_backlog_jobs(self.runtime, parent)
        self.assertEqual([self.load(i)["title"] for i in made], ["Rejoin a dropped match", "Invite a friend"])
        alone = {"job_id": "solo", "title": "Solo", "plan": {"deferred": ["Weekly season reset and badges"]}}
        self.assertEqual(len(living_spec.create_deferred_backlog_jobs(self.runtime, alone)), 1)   # no stories: lines still make parts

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
                     "Parent intent: Play cards with a friend", "Matches complete without desync",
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
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
                    del sys.modules[mod]
                from orchestrator import cli
                cli.main(["init", "--root", str(root), "--project-name", "Test", "--base-branch", "main"])
                for mod in [m for m in sys.modules if m.startswith("orchestrator") or m in ("common", "new_job", "probe_machine")]:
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
                    if k.get("role") == "verifier":
                        return (json.dumps({"status": "approved", "comments": "The plan was reviewed."}), "mock-model", "sid-v")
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


# ---- Slice 2: outcome status and planning in waves ----

from orchestrator import job_parts  # noqa: E402

NOW = 1_800_000_000.0


def family(**over):
    """A job that builds its own first story (Part 1), with parts 2 to 4."""
    jobs = {
        "mp": {"job_id": "mp", "title": "Multiplayer", "status": "completed", "story": {"id": "story-1", "title": "Play a match"},
               "deferred_job_ids": ["p2", "p3", "p4"]},
        "p2": {"job_id": "p2", "parent_job_id": "mp", "title": "Rejoin", "status": "backlog", "depends_on": ["mp"], "story": {"slice": "Next"}},
        "p3": {"job_id": "p3", "parent_job_id": "mp", "title": "Invite", "status": "backlog", "depends_on": ["p2"], "story": {"slice": "Next"}},
        "p4": {"job_id": "p4", "parent_job_id": "mp", "title": "Tournaments", "status": "backlog", "story": {"slice": "Later"}},
    }
    for key, value in over.items():
        jobs[key] = {**jobs[key], **value}
    return jobs


class PartStateTests(unittest.TestCase):
    def labels(self, jobs):
        find = jobs.get
        out = job_parts.outcome(jobs["mp"], find, now=NOW)
        return {r["id"]: r["label"] for r in out["parts"]}, out

    def test_each_part_says_why_it_hasnt_started(self):
        labels, out = self.labels(family(p3={"depends_on": ["p2"]}))
        self.assertEqual(labels, {"mp": "Complete", "p2": "Ready to plan", "p3": "Waiting for Part 2", "p4": "Planned for later"})
        self.assertEqual([r["number"] for r in out["parts"]], [1, 2, 3, 4])
        self.assertEqual(out["headline"], "In progress · 1 of 4 parts complete")
        labels, _ = self.labels(family(mp={"status": "executing"}))
        self.assertEqual(labels["p2"], "Waiting for Part 1")                     # the job's own first story isn't done

    def test_planning_feedback_building_and_set_aside(self):
        jobs = family(p2={"planning_since": NOW - 60}, p3={"status": "planned"}, p4={"status": "discarded"})
        labels, out = self.labels(jobs)
        self.assertEqual((labels["p2"], labels["p3"], labels["p4"]), ("Planning", "Waiting for your feedback", "Set aside"))
        self.assertEqual((out["done"], out["required"]), (1, 3))                # a set-aside part is no longer required
        stale = family(p2={"planning_since": NOW - 2 * job_parts.PLANNING_STALE})
        self.assertEqual(self.labels(stale)[0]["p2"], "Ready to plan")         # a planning run that died
        building = family(p2={"status": "executing"})
        out = job_parts.outcome(building["mp"], building.get, own_label=lambda part: "Building", now=NOW)
        self.assertEqual(out["parts"][1]["label"], "Building")

    def test_all_parts_complete_is_not_yet_complete_without_final_verification(self):
        jobs = family(p2={"status": "completed"}, p3={"status": "completed"}, p4={"status": "archived"})
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual((out["parts_complete"], out["complete"], out["headline"]),
                         (True, False, "All parts complete · final verification next"))
        passed = {**jobs["mp"], "outcome_verification": {"result": "passed", "at": NOW}}
        self.assertEqual(job_parts.outcome(passed, jobs.get, now=NOW)["headline"], "Complete")
        self.assertIsNone(job_parts.outcome({"job_id": "solo"}, jobs.get))

    def test_a_split_job_without_its_own_story_numbers_its_parts_from_one(self):
        jobs = {"big": {"job_id": "big", "status": "decomposed", "subtask_job_ids": ["a", "b"]},
                "a": {"job_id": "a", "title": "A", "status": "completed"}, "b": {"job_id": "b", "title": "B", "status": "executing"}}
        out = job_parts.outcome(jobs["big"], jobs.get, now=NOW)
        self.assertEqual([(r["number"], r["state"]) for r in out["parts"]], [(1, "complete"), (2, "building")])


class WaveTests(unittest.TestCase):
    def test_ready_parts_with_a_story_are_planned_up_to_the_cap(self):
        jobs = family(p3={"depends_on": []})                    # Rejoin and Invite are both ready: one wave
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW), ["p2", "p3"])
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW, cap=1), ["p2"])
        busy = family(p3={"depends_on": [], "status": "planned"})   # one already waits on the person
        self.assertEqual(job_parts.ready_wave(busy["mp"], busy.get, now=NOW, cap=2), ["p2"])

    def test_waiting_later_legacy_already_tried_and_set_aside_jobs_arent_planned(self):
        self.assertEqual(job_parts.ready_wave(family(mp={"status": "executing"})["mp"], family(mp={"status": "executing"}).get, now=NOW), [])
        legacy = family(p2={"story": None})                    # made before parts kept their story: by hand only
        self.assertEqual(job_parts.ready_wave(legacy["mp"], legacy.get, now=NOW), [])
        tried = family(p2={"auto_planned": True})
        self.assertEqual(job_parts.ready_wave(tried["mp"], tried.get, now=NOW), [])
        gone = family(mp={"status": "discarded"})
        self.assertEqual(job_parts.ready_wave(gone["mp"], gone.get, now=NOW), [])


class FinderTests(InheritedContextTests):
    def test_a_planned_part_is_found_by_the_id_its_parent_still_names(self):
        self.save({"job_id": "planned-rejoin", "replaces": "waiting-rejoin", "status": "planned"})
        self.save({"job_id": "old", "status": "completed"}, archived=True)
        find = job_lineage.finder(self.runtime)
        self.assertEqual(find("waiting-rejoin")["job_id"], "planned-rejoin")
        self.assertEqual(find("old")["status"], "completed")
        self.assertIsNone(find("nowhere"))


class ServerPartsTests(unittest.TestCase):
    def setUp(self):
        from orchestrator.web import server
        self.server = server
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".orchestrator" / "jobs" / "archive").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, jobs, archived=("mp",)):
        for job_id, job in jobs.items():
            folder = self.root / ".orchestrator" / "jobs" / ("archive" if job_id in archived else "")
            (folder / f"{job_id}.json").write_text(json.dumps(job))

    def test_parts_show_their_place_and_a_finished_job_with_open_parts_stays_in_progress(self):
        self.save(family())
        listed = {j["id"]: j for j in self.server.list_jobs(self.root)}
        self.assertEqual((listed["p2"]["state"]["label"], listed["p2"]["state"]["next"]["action"]), ("Ready to plan", "plan_epic"))
        self.assertEqual(listed["p3"]["state"]["label"], "Waiting for Part 2")
        self.assertEqual(listed["p2"]["part_of"], {"id": "mp", "title": "Multiplayer", "number": 2})
        self.assertNotIn("mp", listed)                                        # archived when its own part finished...
        [parent] = self.server.open_parent_jobs(self.root, list(listed.values()))
        self.assertEqual((parent["id"], parent["state"]["group"], parent["state"]["label"]),
                         ("mp", "working", "In progress · 1 of 4 parts complete"))   # ...but shown in progress
        view = self.server.job_parts_view(self.root, family()["mp"])
        self.assertEqual([(r["number"], r["label"]) for r in view["parts"]],
                         [(1, "Complete"), (2, "Ready to plan"), (3, "Waiting for Part 2"), (4, "Planned for later")])

    def test_once_every_part_is_complete_and_verified_the_job_is_done_again(self):
        jobs = family(p2={"status": "completed"}, p3={"status": "completed"}, p4={"status": "completed"},
                      mp={"outcome_verification": {"result": "passed", "at": NOW}})
        self.save(jobs, archived=("mp", "p2", "p3", "p4"))
        summary = self.server.job_summary(self.root / ".orchestrator/jobs/archive/mp.json", jobs["mp"])
        self.assertEqual((summary["state"]["group"], summary["outcome"]["headline"]), ("done", "Complete"))
        failed = {**jobs["mp"], "outcome_verification": {"result": "failed", "at": NOW, "test_ok": False}}
        summary = self.server.job_summary(self.root / ".orchestrator/jobs/archive/mp.json", failed)
        self.assertEqual((summary["state"]["group"], summary["state"]["label"], summary["state"]["next"]["action"]),
                         ("needs_you", "Final verification failed", "fix_part"))

    def test_a_split_job_is_in_progress_not_building(self):
        state = self.server.job_state({"status": "decomposed"}, self.root)
        self.assertEqual((state["group"], state["label"]), ("working", "In progress"))

    def test_unmerged_part_1_shows_ready_to_merge_with_merge_button_and_clear_verification_copy(self):
        from orchestrator import acceptance, verification_status
        jobs = family(mp={
            "status": "review-needed",
            "pr_number": 2,
            "test_status": "passed",
            "review_outcome": {"verdict": "approve", "needs_changes": False, "criteria_evidence": {"met": ["Lobby works (lobby.py:1)"]}},
        })
        self.save(jobs, archived=())
        summary = self.server.job_summary(self.root / ".orchestrator/jobs/mp.json", jobs["mp"])
        self.assertEqual(summary["state"]["group"], "needs_you")
        self.assertEqual(summary["state"]["label"], "Part 1 ready to merge · 0 of 4 parts complete")
        self.assertEqual(summary["state"]["next"], {"action": "merge", "label": "Merge Part 1"})
        self.assertIn("PR #2", summary["state"]["reason"])

        # Merging Part 1's own PR validates Part 1's evidence without deadlocking on Parts 2–4.
        self.assertTrue(acceptance.missing_completion_evidence(jobs["mp"], find=jobs.get))
        self.assertEqual(acceptance.missing_completion_evidence(jobs["mp"], find=jobs.get, own_part_only=True), [])

        # End-to-end job_actions.completion_refused: allows merging verified Part 1 PR, refuses unverified Part 1 PR,
        # and still refuses marking the whole parent job complete while Parts 2–4 are unfinished.
        from types import SimpleNamespace
        from orchestrator.scripts import job_actions
        fake_cfg = SimpleNamespace(runtime_dir=self.root / ".orchestrator")
        with patch.object(job_actions, "ROOT", self.root), \
             patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
             patch.object(job_actions, "_current_git_head", return_value=None), \
             patch("orchestrator.project_config.PROJECT_CONFIG", fake_cfg):
            self.assertEqual(job_actions.completion_refused(jobs["mp"], "merge"), "")
            unverified_p1 = {**jobs["mp"], "test_status": "failed"}
            self.assertIn("Required tests failed", job_actions.completion_refused(unverified_p1, "merge"))
            self.assertIn("Integrated parent verification", job_actions.completion_refused(jobs["mp"], "mark complete"))

        # Multi-part verification card shows "X of Y completed" and labels checks with Part 1 instead of verbose prose.
        vs = verification_status.summarize(jobs["mp"], find=jobs.get, checks=[{"name": "app-eslint", "status": "passed", "required": True}])
        self.assertEqual(vs["headline"], "0 of 4 completed")
        self.assertEqual(vs["why"], "")
        self.assertEqual(vs["check_part"], 1)

        vs_failed = verification_status.summarize(
            jobs["mp"], find=jobs.get,
            checks=[{"name": "app-prettier", "status": "failed", "required": True}],
        )
        self.assertEqual(vs_failed["headline"], "0 of 4 completed")
        self.assertEqual(vs_failed["why"], "")
        self.assertEqual(vs_failed["check_part"], 1)
        self.assertEqual(vs_failed["uncertain"][0]["name"], "App prettier")

        # Because next.action stays "merge", app.js's steer box renders "Request changes" (required) rather than "Run fix".
        app_js = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        steer_block = app_js[app_js.index("const steer = activeRun"):app_js.index("const steerHtml =")]
        self.assertIn('["merge", "complete"].includes(nextAction) ? { mode: "iterate", button: "Request changes", required: true', steer_block)
        self.assertEqual(summary["state"]["next"]["action"], "merge")

    def test_the_background_loop_plans_the_ready_wave_once(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        self.save(family(p3={"depends_on": []}))
        fake = SimpleNamespace(root=self.root, sessions=MagicMock(), child_env=lambda: {})
        # how the wave is planned; the architect's checkpoint before it is tests/test_checkpoints.py
        with patch.object(self.server, "build_plan_epic", side_effect=lambda params, root: ["plan", params["job"]]), \
             patch("orchestrator.oversight.checkpoint_due", return_value=False):
            started = self.server.UIServer.parts_tick(fake)
            again = self.server.UIServer.parts_tick(fake)
        self.assertEqual((started, again), (["p2", "p3"], []))
        self.assertEqual([c.args[2] for c in fake.sessions.start.call_args_list], [["plan", "p2"], ["plan", "p3"]])
        marked = json.loads((self.root / ".orchestrator/jobs/p2.json").read_text())
        self.assertTrue(marked["auto_planned"] and marked["planning_since"])

    def test_a_part_of_a_yolo_job_is_planned_and_built_without_stopping(self):
        (self.root / ".orchestrator/jobs").mkdir(parents=True, exist_ok=True)
        part = {"id": "slice", "status": "backlog", "title": "Explore Camelot Hills", "deferred_from": "parent"}
        for parent_yolo, expect in ((True, True), (False, False)):
            self.save({"parent": {"status": "executing", "title": "Albion", "yolo": parent_yolo}}, archived=())
            with patch.object(self.server, "build_new_job", side_effect=lambda params, root: [params]) as built:
                self.server._plan_deferred_slice("slice", part, self.root)
            params = built.call_args.args[0]
            self.assertEqual((params["yolo"], params["no_dispatch"]), (expect, not expect))


@unittest.skipUnless(__import__("shutil").which("node"), "Node.js required")
class PartsPageTests(unittest.TestCase):
    def render(self, expr, arg):
        app = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// A part of a larger job:'), src.indexOf('// Job list sorting')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], Object.assign(ctx, {arg: JSON.parse(process.argv[3])}))));
"""
        out = subprocess.run(["node", "-e", script, str(app), expr, json.dumps(arg)], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_the_parts_section_and_the_part_label(self):
        jobs = family(p3={"story": {"slice": "Next", "acceptance_criteria": ["An invite reaches the friend"]}})   # its contract is whole
        outcome = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        for row in outcome["parts"]:
            row["job_id"] = row["id"]
        html = self.render("partsSectionHtml(arg)", outcome)
        self.assertIn("<h2>Parts</h2><span class=\"muted\">In progress · 1 of 4 parts complete</span>", html)
        self.assertIn('Part 3 · <a href="#/jobs/p3">Invite</a></span>\n      <span class="pill neutral">Waiting for Part 2</span>', html)
        self.assertIn('Part 1 · Play a match</span>', html)                  # the job's own part isn't a link to itself
        self.assertIn('Part 2 · <a href="#/jobs/p2">Rejoin</a> <span class="muted" title="What this part\'s contract is missing: '
                      'its planner fills it in, or revise the plan">· no done-when yet</span>', html)   # oversight slice 2
        self.assertEqual(self.render("partOfText(arg)", {"part_of": {"number": 2, "title": "Multiplayer"}}), "Part 2 of Multiplayer")
        self.assertEqual(self.render("partsSectionHtml(arg)", None), "")
        preview = job_parts.preview({"job_id": "j21", "status": "planned", "spec": ALBION})
        html = self.render("partsSectionHtml(arg)", preview)
        self.assertNotIn("Final verification", html)                                  # nothing to verify before approval
        self.assertIn("Part 2 · Explore Camelot Hills</span>", html)                   # not a link: it doesn't exist yet
        self.assertIn("Planning: 3 of 4 requirements covered", html)
        self.assertNotIn("Waive…", html)


# ---- Slice 3: fulfilment and final verification ----

def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def verified_family(**over):
    """Parts that each own a requirement, all complete and reviewed."""
    approve = {"verdict": "approve", "needs_changes": False, "met_criteria": ["- Works: **Met**"], "unmet_criteria": []}
    jobs = family(mp={"spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}, {"id": "R-2", "text": "Rejoin"}],
                               "acceptance_criteria": [{"text": "A full match can be played and rejoined"}]},
                      "story": {"id": "story-1", "title": "Play a match", "covers": ["R-1"], "acceptance_criteria": ["Plays"]},
                      "review_outcome": approve, "completed_at": NOW - 300},
                  p2={"status": "completed", "story": {"covers": ["R-2"], "acceptance_criteria": ["Rejoins"]}, "review_outcome": approve,
                      "completed_at": NOW - 200},
                  p3={"status": "completed", "story": {"covers": []}, "review_outcome": approve},
                  p4={"status": "discarded"})
    for key, value in over.items():
        jobs[key] = {**jobs[key], **value}
    return jobs


class FulfilmentTests(unittest.TestCase):
    def test_a_requirement_is_fulfilled_by_its_parts_completed_and_approving_review(self):
        jobs = verified_family()
        self.assertEqual([(r["id"], r["owner"], r["state"]) for r in job_parts.fulfilment(jobs["mp"], jobs.get)],
                         [("R-1", 1, "fulfilled"), ("R-2", 2, "fulfilled")])

    def test_pending_unevidenced_and_unowned_requirements_hold_the_job(self):
        cases = {
            "pending": verified_family(p2={"status": "executing"}),
            "no review": verified_family(p2={"review_outcome": None}),
            "unmet": verified_family(p2={"review_outcome": {"needs_changes": True, "unmet_criteria": ["- Rejoins: **Not met**"]}}),
            "not marked met": verified_family(p2={"review_outcome": {"needs_changes": False, "met_criteria": []}}),
            "unowned": verified_family(p2={"story": {"covers": []}}),
        }
        states = {name: job_parts.fulfilment(jobs["mp"], jobs.get)[1] for name, jobs in cases.items()}
        self.assertEqual({k: v["state"] for k, v in states.items()},
                         {"pending": "pending", "no review": "unevidenced", "unmet": "unevidenced", "not marked met": "unevidenced",
                          "unowned": "unowned"})
        self.assertEqual(states["no review"]["why"], "Part 2 finished without a review.")
        out = job_parts.outcome(cases["no review"]["mp"], cases["no review"].get, now=NOW)
        self.assertEqual((out["gaps"], out["headline"]), (1, "All parts complete · 1 requirement not yet evidenced"))
        self.assertFalse(job_parts.needs_final_check(cases["no review"]["mp"], cases["no review"].get, now=NOW))

    def test_final_verification_runs_once_reruns_after_a_fix_and_waits_politely(self):
        jobs = verified_family()
        mp = jobs["mp"]
        self.assertTrue(job_parts.needs_final_check(mp, jobs.get, now=NOW))
        running = {**mp, "outcome_verification": {"result": "running", "at": NOW}}
        self.assertFalse(job_parts.needs_final_check(running, jobs.get, now=NOW))
        failed = {**mp, "outcome_verification": {"result": "failed", "at": NOW}}
        self.assertTrue(job_parts.outcome(failed, jobs.get, now=NOW)["blocked"])
        self.assertFalse(job_parts.needs_final_check(failed, jobs.get, now=NOW))
        # A fix part: in progress, not blocked; once it completes, the check runs again.
        fix = {"job_id": "fix", "parent_job_id": "mp", "status": "executing", "story": {"covers": []}}
        jobs2 = {**jobs, "fix": fix, "mp": {**failed, "deferred_job_ids": failed["deferred_job_ids"] + ["fix"]}}
        out = job_parts.outcome(jobs2["mp"], jobs2.get, now=NOW)
        self.assertEqual((out["blocked"], out["headline"]), (False, "In progress · 3 of 4 parts complete"))
        jobs2["fix"] = {**fix, "status": "completed", "review_outcome": {"needs_changes": False}, "completed_at": NOW + 60}
        self.assertTrue(job_parts.needs_final_check(jobs2["mp"], jobs2.get, now=NOW + 120))
        waiting = {**mp, "outcome_verification": {"result": "waiting", "at": NOW, "reason": "Waiting for Part 2 to be merged into main."}}
        self.assertEqual(job_parts.outcome(waiting, jobs.get, now=NOW)["headline"], "All parts complete · Waiting for Part 2 to be merged into main.")
        self.assertFalse(job_parts.needs_final_check(waiting, jobs.get, now=NOW + 60))
        self.assertTrue(job_parts.needs_final_check(waiting, jobs.get, now=NOW + job_parts.WAIT_RETRY))

    def test_all_parts_set_aside_never_says_in_progress_0_of_0(self):
        jobs = family()
        jobs["mp"]["parts_set_aside"] = {pid: {"reason": "Not needed"} for pid in ("mp", "p2", "p3", "p4")}
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual(out["required"], 0)
        self.assertEqual(out["headline"], "All parts set aside")


def with_dropped_follow_ups(**over):
    """A job that builds its own work, whose two follow-ups (holding none of its requirements) were archived."""
    jobs = {
        "evidence": {"job_id": "evidence", "title": "Correct the evidence", "status": "human-needed", "deferred_job_ids": ["s2", "s3"],
                     "spec": {"functional_requirements": [{"id": "R-1", "text": "The record matches the check"}]},
                     "review_outcome": {"needs_changes": False, "unmet_criteria": [], "unverified_criteria": ["R-1"]}},
        "s2": {"job_id": "s2", "parent_job_id": "evidence", "title": "story-2", "status": "archived"},
        "s3": {"job_id": "s3", "parent_job_id": "evidence", "title": "story-3", "status": "archived"},
    }
    for key, value in over.items():
        jobs[key] = {**jobs[key], **value}
    return jobs


class DroppedFollowUpTests(unittest.TestCase):
    """The reported loop: the job was taken for an empty container ("All parts set aside") and offered a check that couldn't run."""

    def test_it_is_a_single_job_again_and_offers_its_own_retry(self):
        from orchestrator import job_parts, verification_status
        jobs = with_dropped_follow_ups()
        job = jobs["evidence"]
        self.assertIsNone(job_parts.outcome(job, jobs.get, now=NOW))
        self.assertFalse(job_parts.needs_final_check(job, jobs.get, now=NOW))
        summary = verification_status.summarize(job, find=jobs.get)
        self.assertEqual(summary["action"], verification_status.RETRY)
        self.assertNotIn("parts set aside", json.dumps(summary).lower())
        self.assertTrue(job_parts.outcome_done({**job, "status": "completed"}, jobs.get))
        self.assertFalse(job_parts.outcome_done(job, jobs.get))

    def test_follow_ups_that_still_owe_something_keep_it_a_job_of_parts(self):
        from orchestrator import job_parts
        for over in ({"s2": {"story": {"covers": ["R-1"]}}},          # it held a requirement: someone has to decide
                     {"s3": {"status": "backlog"}},                   # still to do
                     {"evidence": {"status": "decomposed"}}):         # it builds nothing but its parts
            jobs = with_dropped_follow_ups(**over)
            self.assertIsNotNone(job_parts.outcome(jobs["evidence"], jobs.get, now=NOW), over)
        jobs = with_dropped_follow_ups()
        del jobs["s2"]                                                # can't be found: still required
        self.assertIsNotNone(job_parts.outcome(jobs["evidence"], jobs.get, now=NOW))

    def test_a_check_of_the_parts_is_not_offered_while_parts_are_open(self):
        from orchestrator import verification_status
        jobs = family(p2={"status": "completed"})
        job = {**jobs["mp"], "status": "human-needed", "verification_blocked": [{"name": "Device tests", "reason": "No device"}]}
        summary = verification_status.summarize(job, find=jobs.get)
        self.assertNotEqual((summary["action"] or {}).get("action"), "final_check")


class FinalCheckTests(unittest.TestCase):
    """scripts/final_check.py over a real repository, with the checks and the reviewer stood in."""

    def setUp(self):
        from types import SimpleNamespace
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "T")
        (self.root / ".git" / "info" / "exclude").write_text(".orchestrator/\n")   # the job records aren't project code
        (self.root / "a.txt").write_text("a")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "start")
        self.base = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-qb", "mp-branch")
        commits = {}
        for name in ("play", "rejoin"):
            (self.root / f"{name}.txt").write_text(name)
            git(self.root, "add", "-A")
            git(self.root, "commit", "-qm", name)
            commits[name] = git(self.root, "rev-parse", "HEAD")
        self.head = commits["rejoin"]
        self.runtime = self.root / ".orchestrator"
        (self.runtime / "jobs").mkdir(parents=True)
        jobs = verified_family(mp={"branch": "mp-branch", "base_branch": "main", "outcome_base": self.base,
                                   "task_commits": {"0": commits["play"]}},
                               p2={"task_commits": {"0": commits["rejoin"]}})
        for job_id, job in jobs.items():
            (self.runtime / "jobs" / f"{job_id}.json").write_text(json.dumps(job))
        self.path = self.runtime / "jobs" / "mp.json"
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
        import final_check
        self.fc = final_check
        self.patches = [patch.object(final_check, "ROOT", self.root), patch.object(final_check, "OUTPUT_DIR", self.runtime / "output"),
                        patch.object(final_check, "PROJECT_CONFIG", SimpleNamespace(runtime_dir=self.runtime, base_branch="main"))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_check(self, checks=None, verdict=None):
        calls = []
        record = self.fc.check(self.path, now=lambda: NOW,
                               run_checks=lambda job_id, commit: calls.append(commit) or (checks or {"build_ok": True, "test_ok": True}),
                               review=lambda job, commit: verdict or {"verdict": "approve", "needs_changes": False, "met_criteria": [f"{c}: Met" for c in self.fc.criteria(job)]})
        return record, calls, json.loads(self.path.read_text())["outcome_verification"]

    def test_parts_on_one_branch_are_checked_together_at_its_head_and_recorded(self):
        record, calls, saved = self.run_check()
        self.assertEqual((record["result"], record["commit"], calls, saved["result"]), ("passed", self.head, [self.head], "passed"))

    def write_evidence(self, **fields):
        evidence = self.runtime / "output" / "p2" / "verified.json"
        evidence.parent.mkdir(parents=True)
        evidence.write_text(json.dumps({"head": self.head, "changes": self.fc.CLEAN, **fields}))

    def current_requirements(self):
        """What the checks would have to satisfy now, as the evidence of a finished run records it."""
        import run_build_and_tests
        requirements = run_build_and_tests.verification_requirements(self.root, json.loads(self.path.read_text()))
        self.assertIsNotNone(requirements, "the test project's verification setup could not be read")
        return requirements

    def test_evidence_for_exactly_that_code_is_reused_not_run_again(self):
        requirements = self.current_requirements()
        self.write_evidence(requirements=requirements, passed_checks=[check["name"] for check in requirements["checks"]])
        record, calls, _ = self.run_check()
        self.assertEqual((record["result"], record["reused"], calls), ("passed", "p2", []))

    def test_evidence_that_does_not_say_what_it_was_checked_against_is_not_reused(self):
        self.write_evidence()  # the code is the same, but it is not recorded which checks passed, or what they had to satisfy
        record, calls, _ = self.run_check()
        self.assertEqual((record["result"], record.get("reused"), calls), ("passed", None, [self.head]))

    def test_evidence_from_before_the_requirements_changed_is_not_reused(self):
        requirements = self.current_requirements()
        self.write_evidence(requirements={**requirements, "build_command": "something else"},
                            passed_checks=[check["name"] for check in requirements["checks"]])
        record, calls, _ = self.run_check()
        self.assertEqual((record.get("reused"), calls), (None, [self.head]))

    def test_a_review_that_did_not_run_is_recoverable_and_counts_its_automatic_retries(self):
        record, _, saved = self.run_check(verdict={"error": "The reviewer timed out."})
        self.assertEqual((record["result"], record.get("recoverable")), ("unverified", True))
        self.assertEqual(json.loads(self.path.read_text())["verification_retries"], 1)
        self.run_check(verdict={"error": "The reviewer timed out."})
        self.assertEqual(json.loads(self.path.read_text())["verification_retries"], 2)
        record, _, _ = self.run_check()  # a review that ran: the count starts again
        self.assertEqual((record["result"], json.loads(self.path.read_text())["verification_retries"]), ("passed", 0))

    def test_a_review_that_found_problems_is_not_recoverable(self):
        record, _, _ = self.run_check(verdict={"verdict": "request_changes", "needs_changes": True, "feedback": "No."})
        self.assertNotIn("recoverable", record)

    def test_failing_tests_or_a_review_that_wants_changes_fail_it(self):
        record, _, _ = self.run_check(checks={"build_ok": True, "test_ok": False})
        self.assertEqual((record["result"], record["review"]), ("failed", {"skipped": "The build or tests failed first."}))
        record, _, _ = self.run_check(verdict={"verdict": "request_changes", "needs_changes": True, "feedback": "Rankings are stale."})
        self.assertEqual(record["result"], "failed")

    def test_an_unmerged_part_on_its_own_branch_is_waited_for(self):
        git(self.root, "checkout", "-q", "main")
        git(self.root, "checkout", "-qb", "p2-branch")
        (self.root / "p2.txt").write_text("p2")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "p2 alone")
        p2_commit = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        p2 = json.loads((self.runtime / "jobs" / "p2.json").read_text())
        (self.runtime / "jobs" / "p2.json").write_text(json.dumps({**p2, "branch": "p2-branch", "task_commits": {"0": p2_commit}}))
        mp = json.loads(self.path.read_text())
        self.path.write_text(json.dumps({**mp, "branch": "gone"}))     # not one branch: the base branch is where parts meet
        record, calls, _ = self.run_check()
        self.assertEqual((record["result"], record["reason"], calls), ("waiting", "Waiting for Part 2 to be merged into main.", []))

    def test_nothing_runs_before_every_part_is_complete_and_evidenced(self):
        p2 = json.loads((self.runtime / "jobs" / "p2.json").read_text())
        (self.runtime / "jobs" / "p2.json").write_text(json.dumps({**p2, "review_outcome": None}))
        record = self.fc.check(self.path)
        self.assertEqual(record["result"], "not_ready")
        self.assertNotIn("outcome_verification", json.loads(self.path.read_text()))

    def test_the_review_sees_the_whole_change_and_the_jobs_own_criteria(self):
        seen = {}

        def reviewer(argv, **kw):
            seen["argv"] = argv
            job_file = Path(argv[argv.index("--job-file") + 1])
            job_file.write_text(json.dumps({**json.loads(job_file.read_text()), "review_outcome": {"verdict": "approve", "needs_changes": False}}))
            return subprocess.CompletedProcess(argv, 0, "", "")
        verdict = self.fc.review(json.loads(self.path.read_text()), self.head, run=reviewer)
        argv = seen["argv"]
        self.assertEqual((argv[argv.index("--branch") + 1], argv[argv.index("--base") + 1]), (self.head, self.base))
        brief = Path(argv[argv.index("--brief-file") + 1]).read_text()
        self.assertIn("- A full match can be played and rejoined\n- R-1: Play\n- R-2: Rejoin", brief)
        self.assertEqual(verdict["verdict"], "approve")
        self.assertIn("skipped", self.fc.review({"job_id": "old"}, self.head, run=reviewer))   # no outcome_base: said so

    def test_a_failure_becomes_a_fix_part_with_what_failed_as_done_when(self):
        import job_actions
        mp = json.loads(self.path.read_text())
        self.path.write_text(json.dumps({**mp, "outcome_verification": {"result": "failed", "build_ok": True, "test_ok": True,
                             "review": {"needs_changes": True, "feedback": "Rankings are stale after a rejoin.",
                                        "unmet_criteria": ["- A full match can be played and rejoined: **Not met**"]}}}))
        self.assertEqual(job_actions.fix_part(self.path), 0)
        parent = json.loads(self.path.read_text())
        fix = json.loads((self.runtime / "jobs" / f"{parent['deferred_job_ids'][-1]}.json").read_text())
        self.assertEqual((fix["parent_job_id"], fix["status"], fix["story"]["acceptance_criteria"]),
                         ("mp", "backlog", ["A full match can be played and rejoined"]))
        self.assertIn("Rankings are stale after a rejoin.", fix["description"])
        self.path.write_text(json.dumps({**parent, "outcome_verification": {"result": "passed"}}))
        self.assertEqual(job_actions.fix_part(self.path), 1)                  # nothing failed: nothing to fix

    def test_where_parts_start_is_recorded_when_they_are_made(self):
        parent = {"job_id": "new", "title": "New", "base_branch": "main", "plan": {"deferred": ["Something later to do"]}}
        living_spec.create_deferred_backlog_jobs(self.runtime, parent)
        self.assertEqual(parent["outcome_base"], self.base)


class FinalCheckServerTests(ServerPartsTests):
    def test_the_background_loop_starts_final_verification_once(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        self.save(verified_family())
        fake = SimpleNamespace(root=self.root, sessions=MagicMock(), child_env=lambda: {})
        started = self.server.UIServer.parts_tick(fake)
        again = self.server.UIServer.parts_tick(fake)
        self.assertEqual((started, again), (["mp:final"], []))
        self.assertEqual(fake.sessions.start.call_args.args[0], "final_check")
        self.assertEqual(json.loads((self.root / ".orchestrator/jobs/archive/mp.json").read_text())["outcome_verification"]["result"], "running")

    def test_no_run_is_started_when_there_is_nothing_to_verify_together(self):
        from unittest.mock import MagicMock
        self.save(with_dropped_follow_ups(), archived=("s2", "s3"))
        self.save(family(), archived=())
        handler = self.server.UIHandler.__new__(self.server.UIHandler)
        handler.server = MagicMock()
        handler._require_owner = MagicMock()
        for job_id in ("evidence", "mp"):
            with self.assertRaisesRegex(self.server.UIError, "nothing to verify together yet"):
                handler._launch_run("final_check", {"job": job_id}, self.root)
        handler.server.sessions.start.assert_not_called()


class FinalCheckPageTests(PartsPageTests):
    def test_the_parts_section_shows_requirements_and_final_verification(self):
        jobs = verified_family(mp={"outcome_verification": {"result": "failed", "at": NOW, "build_ok": True, "test_ok": False}})
        outcome = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        for row in outcome["parts"]:
            row["job_id"] = row["id"]
        html = self.render("act = (a, p) => `data-action=\"${a}\"`; partsSectionHtml(arg, 'mp')", outcome)
        self.assertIn("Final verification</span><span class=\"muted\">Failed: the tests fail on the combined code.", html)
        self.assertIn('<button type="button" class="btn small" data-action="fix_part">Make a part to fix it</button>', html)
        self.assertIn("Building: 2 of 2 requirements met", html)
        self.assertIn("<span>Rejoin</span>", html)
        self.assertNotIn("R-2 ·", html)
        self.assertNotIn("Waive…", html)
        ready = verified_family()
        html = self.render("act = (a, p) => `data-action=\"${a}\"`; partsSectionHtml(arg, 'mp')", job_parts.outcome(ready["mp"], ready.get, now=NOW))
        self.assertIn('Next. <button type="button" class="btn small" data-action="final_check">Run now</button>', html)

        waived_outcome = {
            "headline": "Complete",
            "complete": True,
            "gaps": 0,
            "parts": [{"id": "p1", "number": 1, "title": "Core", "state": "done", "label": "Complete", "own": True}],
            "requirements": [
                {"id": "R1", "text": "Core flow", "state": "fulfilled"},
                {"id": "R2", "text": "Extra export", "state": "waived"},
            ],
            "final_check": {"state": "passed"},
        }
        waived_html = self.render("partsSectionHtml(arg, 'mp')", waived_outcome)
        self.assertIn("Complete: 1 of 2 verified (1 waived)", waived_html)
        self.assertNotIn("All requirements verified", waived_html)


# ---- Slice 4: splitting by outcome, guards, early scope ----

STORIES = [
    {"id": "story-1", "title": "Play a complete match", "summary": "Two players finish a match", "slice": "MVP", "covers": ["R-1"],
     "acceptance_criteria": ["A match ends with a winner"], "depends_on": []},
    {"id": "story-2", "title": "Rejoin a dropped match", "summary": "Reconnect", "slice": "Next", "covers": ["R-2"],
     "acceptance_criteria": ["Resumes within 60 s"], "depends_on": ["story-1"]},
    {"id": "story-3", "title": "Show a lobby", "summary": "See who is online", "slice": "Next", "covers": ["R-3"],
     "acceptance_criteria": [], "depends_on": []},
    {"id": "story-4", "title": "Tournaments", "summary": "Brackets", "slice": "Later", "covers": [], "depends_on": []},
]


class SplitByOutcomeTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name) / ".orchestrator"
        (self.runtime / "jobs").mkdir(parents=True)
        self.path = self.runtime / "jobs" / "mp.json"
        import splinter_job
        self.split = splinter_job
        self.patch = mock.patch.object(splinter_job, "PROJECT_CONFIG", mock.Mock(runtime_dir=self.runtime))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def job(self, stories, **extra):
        job = {"job_id": "mp", "title": "Multiplayer", "status": "planned", "type": "feature-plan",
               "spec": {"stories": stories, "ready_story": stories[0] if stories else None,
                        "functional_requirements": [{"id": "R-1", "text": "Play"}, {"id": "R-2", "text": "Rejoin"}, {"id": "R-3", "text": "Lobby"}]},
               "plan": {"tasks": [{"title": "Task A"}, {"title": "Task B"}]}, **extra}
        self.path.write_text(json.dumps(job))
        return job

    def load(self, job_id):
        return json.loads((self.runtime / "jobs" / f"{job_id}.json").read_text())

    def test_each_story_becomes_a_part_and_the_job_only_coordinates(self):
        self.job(STORIES)
        parts = self.split.splinter_job(self.path)
        job = json.loads(self.path.read_text())
        self.assertEqual((job["status"], len(parts), "story" in job), ("decomposed", 4, False))   # the job builds no part itself
        loaded = [self.load(p) for p in parts]
        self.assertEqual([p["title"] for p in loaded], ["Play a complete match", "Rejoin a dropped match", "Show a lobby", "Tournaments"])
        self.assertEqual(loaded[1]["depends_on"], [parts[0]])                  # waits for the part that plays a match, not the job
        self.assertTrue(all(p["parent_job_id"] == "mp" and p["type"] == "epic" and p["status"] == "backlog" for p in loaded))
        find = job_lineage.finder(self.runtime)
        out = job_parts.outcome(job, find)
        self.assertEqual([(r["number"], r["label"]) for r in out["parts"]],
                         [(1, "Ready to plan"), (2, "Waiting for Part 1"), (3, "Ready to plan"), (4, "Planned for later")])
        self.assertEqual(job_parts.ready_wave(job, find), [parts[0], parts[2]])   # Parts 1 and 3 are planned together

    def test_a_one_outcome_plan_is_refused_with_the_reason_and_left_alone(self):
        self.job(STORIES[:1])
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(self.split.splinter_job(self.path), [])
            self.assertEqual(self.split.main([str(self.path)]), 1)
        self.assertIn("one outcome, so it can't be split into parts. Use Revise", out.getvalue())
        self.assertEqual(json.loads(self.path.read_text())["status"], "planned")
        self.assertEqual([p.name for p in (self.runtime / "jobs").iterdir() if not p.name.endswith(".lock")], ["mp.json"])  # no part was made

    def test_parts_never_go_more_than_three_levels_deep(self):
        for job_id, above in (("product", None), ("feature", "product")):
            (self.runtime / "jobs" / f"{job_id}.json").write_text(json.dumps({"job_id": job_id, "title": job_id, "parent_job_id": above}))
        self.job(STORIES, parent_job_id="feature")                            # already a part of a part
        self.assertEqual(self.split.splinter_job(self.path), [])
        self.assertIn("already 3 levels down", json.loads(self.path.read_text())["parts_refused"])
        two_down = {"job_id": "f2", "title": "F2", "parent_job_id": "product", "spec": {"stories": STORIES, "ready_story": STORIES[0]}}
        self.assertEqual(len(living_spec.create_deferred_backlog_jobs(self.runtime, two_down)), 3)   # one level up: allowed

    def test_a_part_that_repeats_a_job_above_or_a_waiting_sibling_isnt_made(self):
        (self.runtime / "jobs" / "game.json").write_text(json.dumps({"job_id": "game", "title": "Tournaments"}))
        (self.runtime / "jobs" / "older.json").write_text(json.dumps({"job_id": "older", "title": "Show a lobby!", "status": "backlog"}))
        self.job(STORIES, parent_job_id="game")
        parts = self.split.splinter_job(self.path)
        self.assertEqual([self.load(p)["title"] for p in parts], ["Play a complete match", "Rejoin a dropped match"])

    def test_a_part_that_owns_no_requirement_is_flagged(self):
        self.job(STORIES)
        self.split.splinter_job(self.path)
        out = job_parts.outcome(json.loads(self.path.read_text()), job_lineage.finder(self.runtime))
        self.assertEqual([r["serves"] for r in out["parts"]], [True, True, True, False])


class ScopeMessageTests(unittest.TestCase):
    def test_plan_review_says_how_many_parts_and_how_they_run(self):
        spec = {"stories": STORIES, "ready_story": STORIES[0]}
        self.assertEqual(living_spec.scope_message(spec), "This is 4 parts. Part 1 is planned now; Part 2 waits for Part 1; "
                                                          "Part 3 can start alongside it; Part 4 is planned for later.")
        self.assertEqual(living_spec.scope_message(spec, split=True), "This is 4 parts. Part 1 can start straight away; "
                         "Part 2 waits for Part 1; Part 3 can start straight away; Part 4 is planned for later.")
        self.assertEqual(living_spec.scope_message({"stories": STORIES[:1]}), "")      # a simple request makes no parts


if __name__ == "__main__":
    unittest.main()


# ---- Naming the outcome, the architect's view, and the parts before approval ----

ALBION = {"title": "[World] Complete Albion zones", "ready_story": {"id": "story-1"},
          "functional_requirements": [{"id": f"R-{n}", "text": f"Requirement {n}"} for n in range(1, 5)],
          "stories": [{"id": "story-1", "title": "Walk to Ellyn and browse armour", "slice": "MVP", "covers": ["R-1"], "depends_on": []},
                      {"id": "story-2", "title": "Explore Camelot Hills", "slice": "Next", "covers": ["R-2"], "depends_on": ["story-1"]},
                      {"id": "story-3", "title": "The rest of outdoor Albion", "slice": "Next", "covers": ["R-3"], "depends_on": []},
                      {"id": "story-4", "title": "Journeys across Albion", "slice": "Later", "covers": [], "depends_on": ["story-2", "story-3"]}]}


class OutcomeNamingTests(unittest.TestCase):
    def test_a_request_in_parts_keeps_its_outcomes_title_and_says_part_1_of_n(self):
        plan = {"title": "[Camelot Hills] Walk to Ellyn", "summary": "Deliver one playable visit to the forge."}
        living_spec.name_the_outcome(plan, ALBION)
        self.assertEqual(plan["title"], "[World] Complete Albion zones")
        self.assertEqual(plan["summary"], "Part 1 of 4: Walk to Ellyn and browse armour. Deliver one playable visit to the forge.")
        living_spec.name_the_outcome(plan, ALBION)                                  # a replan doesn't prefix it twice
        self.assertEqual(plan["summary"].count("Part 1 of 4"), 1)
        single = {"title": "Fix the shop", "summary": "x"}
        self.assertEqual(living_spec.name_the_outcome(single, {"title": "Shop", "stories": ALBION["stories"][:1]}), {"title": "Fix the shop", "summary": "x"})

    def test_the_architect_reviews_part_1_as_part_of_the_sequence(self):
        block = living_spec.parts_block(ALBION)
        self.assertIn("### THE PARTS THIS REQUEST BREAKS INTO ###", block)
        self.assertIn("the plan below builds only Part 1. The other parts are not dropped", block)
        self.assertIn("This is 4 parts. Part 1 is planned now; Part 2 waits for Part 1; Part 3 can start alongside it; "
                      "Part 4 is planned for later.", block)
        self.assertIn("- Part 2: Explore Camelot Hills (Next; owns R-2; waits for Part 1)", block)
        self.assertIn("- Part 4: Journeys across Albion (Later; owns no requirement; waits for Part 2, Part 3)", block)
        self.assertEqual(living_spec.parts_block({"stories": ALBION["stories"][:1]}), "")

    def test_the_planner_names_the_outcome_and_the_architect_gets_the_parts(self):
        source = (Path(__file__).resolve().parents[1] / "orchestrator/scripts/new_job.py").read_text()
        self.assertIn("{living_spec.parts_block(spec)}### GENERATED PLAN ###", source)
        naming = source.index("living_spec.name_the_outcome(plan, spec)")
        self.assertLess(naming, source.index("title, body, labels, job_id_kind, job_type = issue_payload_for_job("))


class PartsPreviewTests(unittest.TestCase):
    def test_before_approval_the_page_shows_the_parts_the_plan_will_make(self):
        job = {"job_id": "j21", "status": "human-needed", "spec": ALBION}
        out = job_parts.preview(job)
        self.assertEqual([(r["number"], r["title"], r["label"]) for r in out["parts"]],
                         [(1, "Walk to Ellyn and browse armour", "Planned now"), (2, "Explore Camelot Hills", "Will wait for Part 1"),
                          (3, "The rest of outdoor Albion", "Starts once you approve"), (4, "Journeys across Albion", "Planned for later")])
        self.assertEqual([(r["id"], r["owner"]) for r in out["requirements"]], [("R-1", 1), ("R-2", 2), ("R-3", 3), ("R-4", None)])
        self.assertTrue(out["preview"])
        self.assertEqual(out["headline"], "4 parts: this plan is Part 1; the others are made when you approve it")
        self.assertIsNone(job_parts.preview({**job, "deferred_job_ids": ["p2"]}))       # the real parts take over
        self.assertIsNone(job_parts.preview({**job, "spec": {"stories": ALBION["stories"][:1]}}))


class SharedBranchPartsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".orchestrator/jobs/archive").mkdir(parents=True)
        (self.root / ".orchestrator/config").mkdir(parents=True)
        from orchestrator.web import server
        self.server = server

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, jobs: dict[str, dict]):
        for jid, data in jobs.items():
            (self.root / ".orchestrator/jobs" / f"{jid}.json").write_text(json.dumps(data))

    def _review(self, criterion: str) -> dict:
        return {"verdict": "approve", "needs_changes": False, "met_criteria": [criterion]}

    def test_shared_branch_advances_part_2_without_merge_and_serializes_wave(self):
        branch = "ai/issue-1-multiplayer"
        jobs = family(
            mp={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Lobby works")},
            p3={"depends_on": ["mp"]},
        )
        # Default shared_branch=True: Part 1 is complete on the shared branch, unlocking Part 2 without merging PR #2.
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW, shared_branch=True)
        self.assertEqual(out["done"], 1)
        self.assertEqual(out["parts"][0]["state"], "complete")
        self.assertEqual(out["parts"][1]["state"], "ready")
        # Sequential safety on shared branch: only ONE ready child part is returned at a time.
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW, shared_branch=True), ["p2"])
        # While Part 2 is building, Part 3 waits (empty wave) so commits never collide.
        building_p2 = {**jobs, "p2": {**jobs["p2"], "status": "executing", "branch": branch}}
        self.assertEqual(job_parts.ready_wave(building_p2["mp"], building_p2.get, now=NOW, shared_branch=True), [])

        # When toggled off (shared_branch=False): Part 1 stays incomplete until merged and Part 2 stays waiting.
        out_sep = job_parts.outcome(jobs["mp"], jobs.get, now=NOW, shared_branch=False)
        self.assertEqual(out_sep["done"], 0)
        self.assertEqual(out_sep["parts"][1]["state"], "waiting")
        self.assertEqual(job_parts.ready_wave(jobs["mp"], jobs.get, now=NOW, shared_branch=False), [])

    def test_plan_deferred_slice_uses_shared_branch_when_enabled_and_new_branch_when_disabled(self):
        branch = "ai/issue-1-multiplayer"
        jobs = family(
            mp={"status": "review-needed", "branch": branch, "branch_mode": "new", "pr_number": 2,
                "review_outcome": self._review("Lobby works")},
        )
        self.save(jobs)
        # Default (enabled): Part 2 inherits parent's shared branch via --branch-mode current --branch <branch>
        argv_shared = self.server._plan_deferred_slice("p2", jobs["p2"], self.root)
        self.assertEqual(argv_shared[argv_shared.index("--branch-mode") + 1], "current")
        self.assertEqual(argv_shared[argv_shared.index("--branch") + 1], branch)

        # Toggle off via config_update("shared-branch"): Part 2 uses a new branch instead.
        res = self.server.config_update(self.root, "shared-branch", {"enabled": False})
        self.assertEqual(res, {"saved": True, "shared_branch_for_parts": False})
        self.assertFalse(self.server.project_shared_branch_for_parts(self.root))
        self.assertIn("shared-branch", self.server.OWNER_ONLY_CONFIG)
        argv_sep = self.server._plan_deferred_slice("p2", jobs["p2"], self.root)
        self.assertEqual(argv_sep[argv_sep.index("--branch-mode") + 1], "new")
        self.assertNotIn("--branch", argv_sep)

    def test_with_parts_and_merge_gate_lifecycle_on_shared_branch(self):
        from types import SimpleNamespace
        from orchestrator.scripts import job_actions
        branch = "ai/issue-1-multiplayer"
        jobs = family(
            mp={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Lobby works")},
            p2={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Match works")},
            p3={"status": "backlog", "depends_on": ["p2"]},
            p4={"status": "backlog", "depends_on": ["p3"]},
        )
        self.save(jobs)

        # While Parts 3 & 4 remain: parent shows In progress (not "Part 1 ready to merge"), Part 2 shows Complete (shared branch).
        parent_summary = self.server.job_summary(self.root / ".orchestrator/jobs/mp.json", jobs["mp"])
        self.assertEqual(parent_summary["state"]["group"], "working")
        self.assertEqual(parent_summary["state"]["label"], "In progress · 2 of 4 parts complete")
        self.assertIsNone(parent_summary["state"]["next"])

        child_summary = self.server.job_summary(self.root / ".orchestrator/jobs/p2.json", jobs["p2"])
        self.assertEqual(child_summary["state"]["group"], "done")
        self.assertEqual(child_summary["state"]["label"], "Complete (shared branch)")
        self.assertIsNone(child_summary["state"]["next"])

        # Premature merge of either parent or child on a shared branch is refused while Parts 3 & 4 are unfinished.
        fake_cfg = SimpleNamespace(runtime_dir=self.root / ".orchestrator")
        with patch.object(job_actions, "ROOT", self.root), \
             patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
             patch.object(job_actions, "_current_git_head", return_value=None), \
             patch("orchestrator.project_config.PROJECT_CONFIG", fake_cfg):
            self.assertIn("Integrated parent verification", job_actions.completion_refused(jobs["mp"], "merge"))
            self.assertIn("shares branch", job_actions.completion_refused(jobs["p2"], "merge"))

        # Once all 4 parts pass on the shared branch AND final verification passes: parent offers single Merge & complete!
        all_done = family(
            mp={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Lobby works"),
                "outcome_verification": {"result": "passed", "at": NOW, "fingerprint": job_parts.fingerprint(jobs["mp"])}},
            p2={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Match works")},
            p3={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Rejoin works")},
            p4={"status": "review-needed", "branch": branch, "pr_number": 2, "test_status": "passed",
                "review_outcome": self._review("Replay works")},
        )
        all_done["mp"]["outcome_verification"]["fingerprint"] = job_parts.fingerprint(all_done["mp"])
        self.save(all_done)
        ready_summary = self.server.job_summary(self.root / ".orchestrator/jobs/mp.json", all_done["mp"])
        self.assertEqual(ready_summary["state"]["label"], "Outcome verified · ready to merge")
        self.assertEqual(ready_summary["state"]["next"], {"action": "merge", "label": "Merge & complete"})
        with patch.object(job_actions, "ROOT", self.root), \
             patch.object(job_actions.quality_gate, "completion_blocked", return_value=False), \
             patch.object(job_actions, "_current_git_head", return_value=None), \
             patch("orchestrator.project_config.PROJECT_CONFIG", fake_cfg):
            self.assertEqual(job_actions.completion_refused(all_done["mp"], "merge"), "")

        # Turning off shared_branch_for_parts restores "Part 1 ready to merge" on the unmerged parent.
        self.server.config_update(self.root, "shared-branch", {"enabled": False})
        self.save(jobs)
        sep_summary = self.server.job_summary(self.root / ".orchestrator/jobs/mp.json", jobs["mp"])
        self.assertEqual(sep_summary["state"]["label"], "Part 1 ready to merge · 0 of 4 parts complete")
        self.assertEqual(sep_summary["state"]["next"], {"action": "merge", "label": "Merge Part 1"})

    def test_repository_settings_exposes_advanced_shared_branch_toggle(self):
        app_js = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        self.assertIn('id="git-advanced-settings"', app_js)
        self.assertIn('id="git-shared-branch-toggle"', app_js)
        self.assertIn("Use a single shared branch for multi-part jobs", app_js)
        self.assertIn('api("config/shared-branch"', app_js)
