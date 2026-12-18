"""Fixes from a review of the outcome-first work (static findings, each confirmed by a test here before the fix):

1. A job split into parts that builds nothing itself (`decomposed`) never counted as done, so work waiting on it waited forever.
2. An unfinished job with parts disappeared from Home and from automatic final verification once every part was archived too.
3. A job whose Part 1 was built (status completed) but whose outcome wasn't refused a new required part.
4. Only `coverage` was guarded: `test-audit`, `design` and `feature-design` jobs, and jobs under them, could get production parts.
5. A request saying the code mustn't change went to a production planner when Continue was skipped.
6. Final verification passed an unreadable verdict, a "can't tell", or criteria the review left out.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import intake, job_lineage, job_parts, living_spec
from orchestrator.web import server
from tests.test_parts_integrity import NOW, family, rows

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import final_check  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"


class SplitParentTests(unittest.TestCase):
    def split(self, child_status, passed=True):
        # p2 was split into parts (it builds nothing itself); p3 waits for p2.
        jobs = family(p2={"status": "decomposed", "story": None, "deferred_job_ids": ["p2a"]},
                      p2a={"job_id": "p2a", "parent_job_id": "p2", "title": "Rejoin on mobile", "status": child_status, "story": {"slice": "Next"}})
        jobs["p2"] = {k: v for k, v in jobs["p2"].items() if v is not None}
        if passed:
            jobs["p2"]["outcome_verification"] = {"result": "passed", "at": NOW}
        return jobs

    def test_a_split_job_is_done_once_its_parts_are_and_its_check_passed(self):
        jobs = self.split("completed")
        self.assertTrue(job_parts.outcome_done(jobs["p2"], jobs.get))
        states, _ = rows(jobs)
        self.assertEqual(states["p2"][0], "complete")
        self.assertEqual(states["p3"][0], "ready")                               # it no longer waits forever

    def test_but_not_before(self):
        self.assertFalse(job_parts.outcome_done(self.split("executing")["p2"], self.split("executing").get))
        jobs = self.split("completed", passed=False)
        self.assertFalse(job_parts.outcome_done(jobs["p2"], jobs.get))
        self.assertFalse(job_parts.outcome_done({**jobs["p2"], "status": "discarded", "outcome_verification": {"result": "passed"}}, jobs.get))

    def test_a_job_that_builds_its_own_part_1_still_needs_that_built(self):
        jobs = family(mp={"status": "executing"})
        self.assertFalse(job_parts.outcome_done(jobs["mp"], jobs.get))


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime = server.runtime_dir(self.root)
        (self.runtime / "jobs" / "archive").mkdir(parents=True)

    def save(self, job, archived=False):
        (self.runtime / "jobs" / ("archive" if archived else "") / f"{job['job_id']}.json").write_text(json.dumps(job))


class ArchivedParentTests(Folder):
    def test_explicitly_archived_family_stays_in_the_archive(self):
        self.save({"job_id": "mp", "title": "Multiplayer", "status": "archived", "deferred_job_ids": ["p2"]}, archived=True)
        self.save({"job_id": "p2", "title": "Rejoin", "parent_job_id": "mp", "status": "archived"}, archived=True)
        self.assertEqual(server.archived_parent_ids(self.root), [])
        self.assertEqual(server.open_parent_jobs(self.root, []), [])
        self.assertEqual({j["id"] for j in server.archived_jobs(self.root)}, {"mp", "p2"})

    def test_an_unfinished_job_whose_parts_are_all_archived_is_still_found(self):
        self.save({"job_id": "mp", "title": "Multiplayer", "status": "completed", "story": {"id": "s"}, "deferred_job_ids": ["p2"]}, archived=True)
        self.save({"job_id": "p2", "title": "Rejoin", "parent_job_id": "mp", "status": "completed", "story": {"slice": "Next"}}, archived=True)
        self.assertEqual(server.archived_parent_ids(self.root), ["mp"])              # no active job names it any more
        self.assertEqual([j["id"] for j in server.open_parent_jobs(self.root, [])], ["mp"])

    def test_a_finished_or_discarded_one_isnt(self):
        self.save({"job_id": "done", "status": "completed", "deferred_job_ids": ["x"]}, archived=True)
        self.save({"job_id": "x", "parent_job_id": "done", "status": "completed"}, archived=True)
        fp = job_parts.fingerprint(json.loads((self.runtime / "jobs" / "archive" / "done.json").read_text()))
        self.save({"job_id": "done", "status": "completed", "deferred_job_ids": ["x"],
                   "outcome_verification": {"result": "passed", "at": 1, "requirements": fp}}, archived=True)
        self.save({"job_id": "gone", "status": "discarded", "deferred_job_ids": ["y"]}, archived=True)
        self.save({"job_id": "plain", "status": "completed"}, archived=True)
        self.assertEqual(server.archived_parent_ids(self.root), [])

    def test_the_parts_loop_looks_at_them_too(self):
        import inspect
        self.assertIn("| set(archived_parent_ids(root))", inspect.getsource(server.UIServer.parts_tick))


class RequiredPartTests(Folder):
    def test_a_job_whose_part_1_is_built_but_whose_outcome_isnt_takes_a_part(self):
        job = {"job_id": "mp", "status": "completed", "type": "feature", "story": {"id": "s"}, "deferred_job_ids": ["p2"]}
        self.save(job)
        self.save({"job_id": "p2", "parent_job_id": "mp", "status": "backlog", "story": {"slice": "Next"}})
        self.assertEqual(living_spec.part_refusal(self.runtime, job), "")
        self.assertIn("stays finished", living_spec.part_refusal(self.runtime, {"job_id": "solo", "status": "completed"}))
        self.assertIn("discarded", living_spec.part_refusal(self.runtime, {"job_id": "d", "status": "discarded"}))

    def test_every_non_production_kind_and_everything_under_one_is_refused(self):
        for kind in ("coverage", "test-audit", "design", "feature-design"):
            self.assertIn("may change the product", living_spec.part_refusal(self.runtime, {"job_id": "n", "status": "executing", "type": kind}))
        self.save({"job_id": "mock", "type": "design", "status": "executing"})
        under = {"job_id": "u", "parent_job_id": "mock", "status": "executing", "type": "feature", "story": {}}
        self.assertEqual(living_spec.nonproduction_kind(self.runtime, under), "mockup-only")
        self.assertIn("may change the product", living_spec.part_refusal(self.runtime, under))

    def test_what_a_mockup_job_leaves_for_later_never_becomes_production_parts(self):
        stories = [{"id": "s1", "title": "Lobby screen", "slice": "Now"}, {"id": "s2", "title": "Rejoin screen", "slice": "Next"}]
        job = {"job_id": "mock", "type": "design", "title": "Lobby mockups", "spec": {"stories": stories, "ready_story": stories[0]}}
        made = living_spec.create_deferred_backlog_jobs(self.runtime, job)
        self.assertEqual(made, [])
        self.assertIn("mockup-only", job["parts_refused"])
        self.assertEqual([u["title"] for u in job["unplaced_parts"]], ["Rejoin screen"])   # kept for the person to decide

    def test_planning_a_part_already_under_one_is_refused_and_so_is_a_fix_part(self):
        import inspect
        self.assertIn("living_spec.nonproduction_kind(runtime_dir(root), waiting)", inspect.getsource(server._plan_deferred_slice))
        from orchestrator.scripts import job_actions
        self.assertIn("living_spec.nonproduction_kind(runtime, job)", inspect.getsource(job_actions.fix_part))


class SkippedRefinementTests(unittest.TestCase):
    CASES = [("Make a mockup only of the lobby", "mockup"), ("Only a wireframe for settings", "mockup"), ("Tests only for the parser", "tests"),
             ("Just write tests for checkout", "tests"), ("Just investigate why startup is slow", "report"), ("A report only on crashes", "report"),
             ("Add dark mode without changing the app code", "unclear"), ("Don't touch the code", "unclear"),
             ("Implement the lobby from the mockup", ""), ("Fix the login crash", ""), ("Explain errors to the user in the app", "")]

    def test_requests_that_say_the_code_mustnt_change_are_recognised(self):
        for text, kind in self.CASES:
            self.assertEqual(intake.scope_hint(text), kind, text)

    def test_the_server_refuses_them_until_the_scope_is_answered(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        with self.assertRaises(server.UIError) as caught:
            server.build_new_job({"type": "freestyle", "summary": "Make a mockup only of the lobby"}, root)
        self.assertIn("mockup only", str(caught.exception))
        self.assertTrue(intake.scope_answered({"answers": [{"id": "execution_scope", "answer": "Change the app"}]}))
        self.assertFalse(intake.scope_answered({}))

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_the_page_uses_the_same_rules_and_question(self):
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {}; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('const NJ_SCOPE_QUESTION ='), src.indexOf('// ---- end New job intake logic')), ctx);
vm.runInContext('this.out = (' + process.argv[2] + ')();', ctx);
console.log(JSON.stringify(ctx.out));"""
        texts = json.dumps([t for t, _ in self.CASES])
        body = f"""() => [{texts}.map(njScopeHint), NJ_SCOPE_QUESTION,
            njNeedsScope('freestyle', 'Tests only please', null, {{}}), njNeedsScope('freestyle', 'Tests only please', null, {{ execution_scope: 'tests' }}),
            njNeedsScope('bug', 'Tests only please', null, {{}}), njNeedsScope('freestyle', 'Add a rematch button', null, {{}}),
            njNeedsScope('freestyle', 'Tests only', {{ classification: {{ intent: ['create'] }}, questions: [1] }}, {{}})]"""
        out = subprocess.run(["node", "-e", harness, str(APP), body], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        hints, question, ask, answered, shortcut, plain, read = json.loads(out.stdout)
        self.assertEqual(hints, [k for _, k in self.CASES])
        self.assertEqual(question, intake.SCOPE_QUESTION)
        self.assertEqual(ask["scope_question"], intake.SCOPE_QUESTION)
        self.assertEqual((answered, shortcut, plain), (None, None, None))
        self.assertEqual((read["classification"], read["questions"]), ({"intent": ["create"]}, [1]))   # Continue's reading is kept


class FinalVerdictTests(unittest.TestCase):
    WANTED = ["Players can rejoin", "R-2: Invite a friend"]

    def test_only_an_approving_review_with_every_criterion_met_passes(self):
        ok = {"verdict": "approve", "has_blockers": False, "unmet_criteria": [], "met_criteria": ["a: Met", "b: Met"]}
        self.assertEqual(final_check.review_failures(ok, self.WANTED), [])
        self.assertEqual(final_check.review_failures({**ok, "verdict": "approve_with_changes"}, self.WANTED), [])
        cases = {
            "the review's verdict couldn't be read": {**ok, "verdict": "unknown"},
            "the review didn't approve": {**ok, "verdict": "request_changes"},
            "the review found blockers": {**ok, "has_blockers": True},
            "1 criteria not met": {**ok, "unmet_criteria": ["b: Not met"]},
            "the review marked 1 of 2 criteria Met": {**ok, "met_criteria": ["a: Met"]},          # a "can't tell", or one left out
            "the review didn't finish": {"error": "timed out"},
        }
        for reason, verdict in cases.items():
            self.assertIn(reason, final_check.review_failures(verdict, self.WANTED), reason)

    def test_a_skipped_review_isnt_a_verdict_and_check_records_why_it_failed(self):
        self.assertEqual(final_check.review_failures({"skipped": "predates outcome_base"}, self.WANTED), [])
        import inspect
        source = inspect.getsource(final_check.check)
        self.assertIn('verdict["failures"] = review_failures(verdict, criteria(job))', source)
        self.assertIn('failed_review = bool(verdict.get("needs_changes") or verdict.get("failures"))', source)
        self.assertIn("check.review?.failures?.length ? check.review.failures", APP.read_text())


if __name__ == "__main__":
    unittest.main()
