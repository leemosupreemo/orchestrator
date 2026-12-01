"""A.1 of the outcome-first requirements (lifecycle integrity): a part's own parts count toward its outcome, a dependency
on a job waits for its whole outcome except the parent's own first story, a missing part stays visible and blocks, a
replaced part resolves the same everywhere, dependency loops fail closed with a reason, and a part keeps its job's model
limits. Written before the fixes, to confirm each gap (job_parts.py, job_lineage.py, server._plan_deferred_slice)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import job_lineage, job_parts

NOW = 1_800_000_000.0


def family(**over):
    """mp builds its own first story (Part 1) and has parts p2 to p4: p3 waits for p2."""
    jobs = {
        "mp": {"job_id": "mp", "title": "Multiplayer", "status": "completed", "story": {"id": "story-1", "title": "Play a match"},
               "deferred_job_ids": ["p2", "p3", "p4"]},
        "p2": {"job_id": "p2", "parent_job_id": "mp", "title": "Rejoin", "status": "completed", "depends_on": ["mp"], "story": {"slice": "Next"}},
        "p3": {"job_id": "p3", "parent_job_id": "mp", "title": "Invite", "status": "backlog", "depends_on": ["p2"], "story": {"slice": "Next"}},
        "p4": {"job_id": "p4", "parent_job_id": "mp", "title": "Tournaments", "status": "completed", "story": {"slice": "Next"}},
    }
    for key, value in over.items():
        jobs[key] = {**jobs.get(key, {}), **value} if value is not None else None
    return {k: v for k, v in jobs.items() if v is not None}


def rows(jobs, root="mp"):
    out = job_parts.outcome(jobs[root], jobs.get, now=NOW)
    return {r["id"]: (r["state"], r["label"]) for r in out["parts"]}, out


class NestedOutcomeTests(unittest.TestCase):
    """A part with parts of its own is complete only when they are: its own build finishing isn't its outcome."""

    def nested(self, child_status):
        # p2's own build is done, but it split again: its part p2a is still open.
        return family(p2={"deferred_job_ids": ["p2a"], "story": {"id": "story-2", "slice": "Next"}},
                      p2a={"job_id": "p2a", "parent_job_id": "p2", "title": "Rejoin on mobile", "status": child_status,
                           "story": {"slice": "Next"}})

    def test_a_part_with_an_open_part_of_its_own_is_not_complete(self):
        states, out = rows(self.nested("executing"))
        self.assertNotEqual(states["p2"][0], "complete")
        self.assertFalse(out["parts_complete"])
        self.assertEqual(out["done"], 2)                                         # Part 1 and p4; not p2

    def test_work_waiting_on_that_part_waits_for_its_whole_outcome(self):
        states, _ = rows(self.nested("executing"))
        self.assertEqual(states["p3"], ("waiting", "Waiting for Part 2"))

    def test_once_its_own_parts_finish_it_counts_again(self):
        jobs = self.nested("completed")
        jobs["p2"]["outcome_verification"] = {"result": "passed", "at": NOW}
        states, out = rows(jobs)
        self.assertEqual(states["p2"][0], "complete")
        self.assertEqual(states["p3"][0], "ready")

    def test_a_nested_part_whose_own_check_hasnt_passed_isnt_complete_either(self):
        states, _ = rows(self.nested("completed"))                              # p2a done, p2's final verification not run
        self.assertNotEqual(states["p2"][0], "complete")


class FirstStoryMilestoneTests(unittest.TestCase):
    """A part waiting on its parent waits for the parent's own first story (a milestone), not the parent's whole outcome,
    which includes that very part and would never finish."""

    def test_a_part_waiting_on_its_parent_starts_once_part_1_is_built(self):
        jobs = family(p2={"status": "backlog"})
        states, out = rows(jobs)
        self.assertFalse(out["complete"])                                        # the parent's outcome is far from done
        self.assertEqual(states["p2"][0], "ready")                               # but Part 1 is: p2 may start

    def test_and_waits_while_part_1_is_still_being_built(self):
        states, _ = rows(family(mp={"status": "executing"}, p2={"status": "backlog"}))
        self.assertEqual(states["p2"], ("waiting", "Waiting for Part 1"))


class MissingPartTests(unittest.TestCase):
    def test_a_missing_part_stays_visible_and_blocks_completion(self):
        jobs = family(p3={"status": "completed"})
        jobs["mp"] = {**jobs["mp"], "deferred_job_ids": ["p2", "p3", "p4", "gone"], "outcome_verification": {"result": "passed", "at": NOW}}
        states, out = rows(jobs)
        self.assertIn("gone", states)
        self.assertEqual(states["gone"][0], "missing")
        self.assertIn("can't be found", states["gone"][1])
        self.assertEqual((out["done"], out["required"]), (4, 5))                # still counted
        self.assertFalse(out["parts_complete"])
        self.assertFalse(out["complete"])

    def test_waiting_on_a_missing_job_says_so_instead_of_waiting_forever(self):
        states, _ = rows(family(p3={"depends_on": ["nowhere"]}))
        self.assertEqual(states["p3"][0], "blocked")
        self.assertIn("can't be found", states["p3"][1])


class ReplacedPartTests(unittest.TestCase):
    """A waiting part is replaced by its planned job (`replaces`); the parent and siblings still name the waiting id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)
        (self.runtime / "jobs" / "archive").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, job, archived=False):
        folder = self.runtime / "jobs" / ("archive" if archived else "")
        (folder / f"{job['job_id']}.json").write_text(json.dumps(job))

    def test_the_planned_job_stands_for_the_waiting_one_in_state_readiness_and_numbering(self):
        jobs = family(p2={"status": "backlog"})
        for job in jobs.values():
            if job["job_id"] != "p2":
                self.save(job)
        self.save({"job_id": "feature-22", "replaces": "p2", "parent_job_id": "mp", "title": "Rejoin", "status": "completed",
                   "story": {"slice": "Next"}})
        find = job_lineage.finder(self.runtime)
        out = job_parts.outcome(find("mp"), find, now=NOW)
        states = {r["id"]: r["state"] for r in out["parts"]}
        self.assertEqual(states["p2"], "complete")                               # found through `replaces`
        self.assertEqual(states["p3"], "ready")                                  # its dependent sees the same
        self.assertEqual([r["number"] for r in out["parts"]], [1, 2, 3, 4])

    def test_an_archived_parent_is_still_found_by_its_parts(self):
        jobs = family()
        self.save(jobs["mp"], archived=True)
        self.save(jobs["p3"])
        find = job_lineage.finder(self.runtime)
        self.assertEqual(job_lineage.parent_id(find("p3")), "mp")
        self.assertIsNotNone(find("mp"))


class DependencyLoopTests(unittest.TestCase):
    def test_parts_that_wait_for_each_other_fail_closed_with_a_reason(self):
        states, out = rows(family(p2={"status": "backlog", "depends_on": ["p3"]}, p3={"depends_on": ["p2"]}))
        for pid in ("p2", "p3"):
            self.assertEqual(states[pid][0], "blocked", pid)
            self.assertIn("wait for each other", states[pid][1])
        self.assertFalse(out["parts_complete"])

    def test_a_part_that_waits_for_itself_is_a_loop_too(self):
        states, _ = rows(family(p3={"depends_on": ["p3"]}))
        self.assertEqual(states["p3"][0], "blocked")

    def test_a_loop_of_parents_doesnt_hang(self):
        jobs = family(p2={"deferred_job_ids": ["mp"]})                           # mp contains p2 contains mp
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)                   # returns; doesn't recurse forever
        self.assertFalse(out["complete"])


class PartKeepsItsJobsLimitsTests(unittest.TestCase):
    """A part is planned with its job's model limits: free-only, its allowed models, and YOLO."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".orchestrator" / "jobs").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def params_for(self, parent):
        from orchestrator.web import server
        (self.root / ".orchestrator" / "jobs" / "parent.json").write_text(json.dumps({"job_id": "parent", **parent}))
        part = {"job_id": "slice", "status": "backlog", "title": "Explore Camelot Hills", "deferred_from": "parent"}
        with patch.object(server, "build_new_job", side_effect=lambda params, root: [params]) as built:
            server._plan_deferred_slice("slice", part, self.root)
        return built.call_args.args[0]

    def test_free_only_carries_to_the_part(self):
        self.assertTrue(self.params_for({"title": "Albion", "free": True}).get("free"))

    def test_free_only_recorded_as_allowed_free_models_carries_too(self):
        params = self.params_for({"title": "Albion", "allowed_models": ["deepseek", "opencode/deepseek-v4-flash-free"]})
        self.assertTrue(params.get("free"))
        paid = self.params_for({"title": "Albion", "allowed_models": ["deepseek", "claude-sonnet-4-6"]})
        self.assertFalse(paid.get("free"))                                       # one paid model: not a free-only job

    def test_a_job_without_limits_gives_none(self):
        params = self.params_for({"title": "Albion"})
        self.assertFalse(params.get("free"))


if __name__ == "__main__":
    unittest.main()


class PartsPageStatesTests(unittest.TestCase):
    """The Parts section shows a missing part (not as a link: there's no page for it) and a blocked one, both asking for
    attention, and counts them as not complete."""

    def test_missing_and_blocked_parts_are_shown_and_counted(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node.js required")
        jobs = family(p2={"status": "backlog", "depends_on": ["p3"]}, p3={"depends_on": ["p2"]})
        jobs["mp"] = {**jobs["mp"], "deferred_job_ids": ["p2", "p3", "p4", "gone"]}
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        for row in out["parts"]:
            row["job_id"] = row["id"]
        app = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// A part of a larger job:'), src.indexOf('function jobItem(')), ctx);
console.log(JSON.stringify(vm.runInContext('partsSectionHtml(arg)', Object.assign(ctx, {arg: JSON.parse(process.argv[2])}))));
"""
        html = json.loads(subprocess.run(["node", "-e", script, str(app), json.dumps(out)], capture_output=True, text=True, check=True).stdout)
        self.assertIn("Part 5 · gone", html)
        self.assertNotIn('href="#/jobs/gone"', html)
        self.assertIn('<span class="pill attention">This part can&#39;t be found', html.replace("'", "&#39;"))
        self.assertIn("these parts wait for each other", html)
        self.assertIn("In progress · 2 of 5 parts complete", html)
