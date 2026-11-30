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

    def test_the_outcome_is_complete_only_when_every_required_part_is(self):
        jobs = family(p2={"status": "completed"}, p3={"status": "completed"}, p4={"status": "archived"})
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual((out["complete"], out["headline"]), (True, "All parts complete"))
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

    def test_once_every_part_is_complete_the_job_is_done_again(self):
        jobs = family(p2={"status": "completed"}, p3={"status": "completed"}, p4={"status": "completed"})
        self.save(jobs, archived=("mp", "p2", "p3", "p4"))
        summary = self.server.job_summary(self.root / ".orchestrator/jobs/archive/mp.json", jobs["mp"])
        self.assertEqual((summary["state"]["group"], summary["outcome"]["headline"]), ("done", "All parts complete"))

    def test_a_split_job_is_in_progress_not_building(self):
        state = self.server.job_state({"status": "decomposed"}, self.root)
        self.assertEqual((state["group"], state["label"]), ("working", "In progress"))

    def test_the_background_loop_plans_the_ready_wave_once(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        self.save(family(p3={"depends_on": []}))
        fake = SimpleNamespace(root=self.root, sessions=MagicMock(), child_env=lambda: {})
        with patch.object(self.server, "build_plan_epic", side_effect=lambda params, root: ["plan", params["job"]]):
            started = self.server.UIServer.parts_tick(fake)
            again = self.server.UIServer.parts_tick(fake)
        self.assertEqual((started, again), (["p2", "p3"], []))
        self.assertEqual([c.args[2] for c in fake.sessions.start.call_args_list], [["plan", "p2"], ["plan", "p3"]])
        marked = json.loads((self.root / ".orchestrator/jobs/p2.json").read_text())
        self.assertTrue(marked["auto_planned"] and marked["planning_since"])


@unittest.skipUnless(__import__("shutil").which("node"), "Node.js required")
class PartsPageTests(unittest.TestCase):
    def render(self, expr, arg):
        app = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// A part of a larger job:'), src.indexOf('function jobItem(')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], Object.assign(ctx, {arg: JSON.parse(process.argv[3])}))));
"""
        out = subprocess.run(["node", "-e", script, str(app), expr, json.dumps(arg)], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_the_parts_section_and_the_part_label(self):
        jobs = family()
        outcome = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        for row in outcome["parts"]:
            row["job_id"] = row["id"]
        html = self.render("partsSectionHtml(arg)", outcome)
        self.assertIn("<h2>Parts</h2><span class=\"muted\">In progress · 1 of 4 parts complete</span>", html)
        self.assertIn('Part 3 · <a href="#/jobs/p3">Invite</a></span>\n      <span class="pill neutral">Waiting for Part 2</span>', html)
        self.assertIn('Part 1 · Play a match</span>', html)                  # the job's own part isn't a link to itself
        self.assertEqual(self.render("partOfText(arg)", {"part_of": {"number": 2, "title": "Multiplayer"}}), "Part 2 of Multiplayer")
        self.assertEqual(self.render("partsSectionHtml(arg)", None), "")


if __name__ == "__main__":
    unittest.main()
