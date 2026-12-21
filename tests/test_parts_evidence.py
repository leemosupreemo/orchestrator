"""A.2 of the outcome-first requirements (evidence and verification): a part's review must cover each of its criteria,
final verification needs proof a part's changes are in the integrated code (not just a deleted branch), a passed check
belongs to the requirements it checked, set-aside or missing parts' requirements need an explicit waiver, work past the
depth limit stays tracked until decided, and the parts fields travel between computers. Written before the fixes."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator import job_parts, job_sync, living_spec

NOW = 1_800_000_000.0
APPROVE = {"verdict": "approve", "needs_changes": False, "unmet_criteria": []}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def family(**over):
    """mp (Part 1, owns R-1) and p2 (owns R-2), both complete and reviewed; p3 set aside."""
    jobs = {
        "mp": {"job_id": "mp", "title": "Multiplayer", "status": "completed", "deferred_job_ids": ["p2", "p3"],
               "spec": {"functional_requirements": [{"id": "R-1", "text": "Play"}, {"id": "R-2", "text": "Rejoin"}, {"id": "R-3", "text": "Invite"}]},
               "story": {"id": "story-1", "title": "Play a match", "covers": ["R-1"], "acceptance_criteria": ["Plays"]},
               "review_outcome": {**APPROVE, "met_criteria": ["- Plays: **Met**"]}, "completed_at": NOW - 300},
        "p2": {"job_id": "p2", "parent_job_id": "mp", "title": "Rejoin", "status": "completed", "depends_on": ["mp"],
               "story": {"covers": ["R-2"], "acceptance_criteria": ["Rejoins in 60 s", "Keeps the seat", "Shows a banner"]},
               "review_outcome": {**APPROVE, "met_criteria": ["- Rejoins in 60 s: **Met**", "- Keeps the seat: **Met**", "- Shows a banner: **Met**"]},
               "completed_at": NOW - 200},
        "p3": {"job_id": "p3", "parent_job_id": "mp", "title": "Invite", "status": "discarded", "story": {"covers": ["R-3"]}},
    }
    for key, value in over.items():
        jobs[key] = {**jobs[key], **value}
    return jobs


def req_states(jobs):
    return {r["id"]: (r["state"], r["why"]) for r in job_parts.fulfilment(jobs["mp"], jobs.get)}


class ReviewCoversEachCriterionTests(unittest.TestCase):
    def test_one_met_criterion_among_three_isnt_fulfilment(self):
        jobs = family(p2={"review_outcome": {**APPROVE, "met_criteria": ["- Rejoins in 60 s: **Met**"]}})
        state, why = req_states(jobs)["R-2"]
        self.assertEqual(state, "unevidenced")
        self.assertIn("1 of 3", why)

    def test_every_criterion_met_is_fulfilment(self):
        self.assertEqual(req_states(family())["R-2"][0], "fulfilled")

    def test_a_story_without_criteria_needs_an_approving_review_only(self):
        jobs = family(p2={"story": {"covers": ["R-2"]}, "review_outcome": {**APPROVE, "met_criteria": []}})
        self.assertEqual(req_states(jobs)["R-2"][0], "fulfilled")


class SetAsideNeedsAWaiverTests(unittest.TestCase):
    def test_a_set_aside_parts_requirement_says_it_needs_a_decision(self):
        state, why = req_states(family())["R-3"]
        self.assertEqual(state, "set_aside")
        self.assertIn("waive", why.lower())

    def test_a_waived_requirement_is_no_longer_a_gap_and_records_why(self):
        jobs = family()
        job_parts.waive(jobs["mp"], "R-3", "Invites move to the social update", now=NOW)
        state, why = req_states(jobs)["R-3"]
        self.assertEqual(state, "waived")
        self.assertIn("Invites move to the social update", why)
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual(out["gaps"], 0)
        job_parts.waive(jobs["mp"], "R-3", "", undo=True, now=NOW)            # taken back: a gap again
        self.assertEqual(req_states(jobs)["R-3"][0], "set_aside")

    def test_the_headline_asks_for_a_decision_not_evidence(self):
        out = job_parts.outcome(family()["mp"], family().get, now=NOW)
        self.assertEqual(out["headline"], "All parts complete · 1 requirement needs a decision")

    def test_a_waiver_needs_a_reason(self):
        with self.assertRaises(ValueError):
            job_parts.waive(family()["mp"], "R-3", "  ", now=NOW)

    def test_a_missing_part_can_be_set_aside_on_purpose(self):
        jobs = family()
        jobs["mp"]["deferred_job_ids"] = ["p2", "p3", "gone"]
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual({r["id"]: r["state"] for r in out["parts"]}["gone"], "missing")
        job_parts.set_aside(jobs["mp"], "gone", "Deleted by mistake; its work moved into Part 2", now=NOW)
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        row = {r["id"]: r for r in out["parts"]}["gone"]
        self.assertEqual(row["state"], "set_aside")
        self.assertIn("Deleted by mistake", row["label"])
        self.assertEqual(out["required"], 2)                                    # Part 1 and p2


class VerificationBelongsToItsRequirementsTests(unittest.TestCase):
    def passed(self, jobs):
        jobs["mp"]["waived"] = {"R-3": {"reason": "Later", "at": NOW}}
        jobs["mp"]["outcome_verification"] = {"result": "passed", "at": NOW, "requirements": job_parts.fingerprint(jobs["mp"])}
        return jobs

    def test_a_passed_check_stays_passed_for_the_same_requirements(self):
        jobs = self.passed(family())
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual((out["verification"]["state"], out["complete"]), ("passed", True))

    def test_amended_requirements_make_it_stale_and_it_runs_again(self):
        jobs = self.passed(family())
        jobs["mp"]["spec"]["functional_requirements"][1] = {"id": "R-2", "text": "Rejoin, and keep the score"}
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual(out["verification"]["state"], "stale")
        self.assertFalse(out["complete"])
        self.assertIn("requirements changed", out["headline"].lower())
        self.assertTrue(job_parts.needs_final_check(jobs["mp"], jobs.get, now=NOW))

    def test_a_check_from_before_requirements_were_tracked_says_so(self):
        jobs = family()
        jobs["mp"]["waived"] = {"R-3": {"reason": "Later", "at": NOW}}
        jobs["mp"]["outcome_verification"] = {"result": "passed", "at": NOW}
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        self.assertEqual(out["verification"]["state"], "passed")
        self.assertTrue(out["verification"].get("legacy"))


class MergeProofTests(unittest.TestCase):
    """scripts/final_check.py: a part whose branch is gone counts as merged only when its changes are in the base branch
    (a squash merge), or a person confirmed it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "T")
        (self.root / ".git" / "info" / "exclude").write_text(".orchestrator/\n")
        (self.root / "a.txt").write_text("a\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "start")
        self.base = git(self.root, "rev-parse", "HEAD")
        # p2 built on its own branch: two commits
        git(self.root, "checkout", "-qb", "p2-branch")
        (self.root / "rejoin.txt").write_text("rejoin\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "rejoin 1")
        c1 = git(self.root, "rev-parse", "HEAD")
        (self.root / "rejoin.txt").write_text("rejoin\nseat\n")
        git(self.root, "commit", "-qam", "rejoin 2")
        self.p2_commits = {"0": c1, "1": git(self.root, "rev-parse", "HEAD")}
        git(self.root, "checkout", "-q", "main")
        self.runtime = self.root / ".orchestrator"
        (self.runtime / "jobs").mkdir(parents=True)
        jobs = family(mp={"branch": "", "base_branch": "main", "outcome_base": self.base, "waived": {"R-3": {"reason": "Later", "at": NOW}}},
                      p2={"branch": "p2-branch", "task_commits": self.p2_commits})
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

    def run_check(self):
        return self.fc.check(self.path, now=lambda: NOW, run_checks=lambda job_id, commit: {"build_ok": True, "test_ok": True},
                             review=lambda job, commit: {"verdict": "approve", "needs_changes": False, "met_criteria": [f"{c}: Met" for c in self.fc.criteria(job)]})

    def delete_branch(self):
        git(self.root, "branch", "-qD", "p2-branch")

    def test_a_squash_merged_part_whose_branch_is_gone_is_found_in_the_base(self):
        git(self.root, "merge", "-q", "--squash", "p2-branch")
        git(self.root, "commit", "-qm", "Rejoin (squashed)")
        (self.root / "later.txt").write_text("later work\n")                    # later, unrelated work on main
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "later")
        self.delete_branch()
        record = self.run_check()
        self.assertEqual(record["result"], "passed", record)

    def test_a_deleted_unmerged_branch_isnt_taken_as_merged(self):
        self.delete_branch()
        record = self.run_check()
        self.assertEqual(record["result"], "waiting")
        self.assertIn("Part 2", record["reason"])
        self.assertIn("can't confirm", record["reason"].lower())

    def test_a_person_can_confirm_the_merge(self):
        self.delete_branch()
        p2 = json.loads((self.runtime / "jobs" / "p2.json").read_text())
        (self.runtime / "jobs" / "p2.json").write_text(json.dumps({**p2, "merge_confirmed": {"at": NOW, "by": "person"}}))
        self.assertEqual(self.run_check()["result"], "passed")

    def test_the_check_records_the_requirements_it_checked(self):
        git(self.root, "merge", "-q", "p2-branch")
        record = self.run_check()
        self.assertEqual(record["requirements"], job_parts.fingerprint(json.loads(self.path.read_text())))


class DepthLimitTests(unittest.TestCase):
    def test_work_past_the_depth_limit_is_kept_to_decide_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            (runtime / "jobs").mkdir()
            for jid, parent in (("top", None), ("mid", "top")):
                (runtime / "jobs" / f"{jid}.json").write_text(json.dumps({"job_id": jid, "title": jid, **({"parent_job_id": parent} if parent else {})}))
            deep = {"job_id": "deep", "title": "Deep", "parent_job_id": "mid",
                    "plan": {"deferred": ["Invite friends by link", "Weekly season reset"]}}
            made = living_spec.create_deferred_backlog_jobs(runtime, deep)
            self.assertEqual(made, [])
            self.assertEqual([u["title"] for u in deep["unplaced_parts"]], ["Invite friends by link", "Weekly season reset"])
            self.assertTrue(all(u.get("state") == "open" for u in deep["unplaced_parts"]))
            # Deciding: one becomes its own job later (recorded), the other is dropped with a reason.
            job_parts.decide_unplaced(deep, 0, "separate_job", "", now=NOW)
            job_parts.decide_unplaced(deep, 1, "drop", "Not for this release", now=NOW)
            self.assertEqual([u["state"] for u in deep["unplaced_parts"]], ["separate_job", "dropped"])
            with self.assertRaises(ValueError):
                job_parts.decide_unplaced(deep, 1, "drop", "")                  # dropping needs a reason


class PartsFieldsTravelTests(unittest.TestCase):
    def test_every_field_the_outcome_needs_is_shared(self):
        for field in ("deferred_job_ids", "subtask_job_ids", "parent_job_id", "story", "depends_on", "replaces", "outcome_base",
                      "outcome_verification", "review_outcome", "waived", "parts_set_aside", "unplaced_parts", "merge_confirmed",
                      "intake", "completed_at"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS, field)


if __name__ == "__main__":
    unittest.main()


class DecisionsOnThePageTests(unittest.TestCase):
    """The Parts section and the Left for later card offer each decision where it applies (POST jobs/<id>/outcome)."""

    def render(self, expr, arg):
        import shutil
        if not shutil.which("node"):
            self.skipTest("Node.js required")
        app = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// A part of a larger job:'), src.indexOf('// Job list sorting')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], Object.assign(ctx, {arg: JSON.parse(process.argv[3])}))));
"""
        return json.loads(subprocess.run(["node", "-e", script, str(app), expr, json.dumps(arg)], capture_output=True, text=True, check=True).stdout)

    def render_job_page(self, parts, job_id="mp"):
        from tests.test_job_parts import PartsPageTests
        helper = PartsPageTests()
        return helper.render_job_page(parts, job_id=job_id)

    def outcome(self, jobs):
        out = job_parts.outcome(jobs["mp"], jobs.get, now=NOW)
        for row in out["parts"]:
            row["job_id"] = row["id"]
        return out

    def test_a_set_aside_parts_requirement_offers_waive_and_a_waived_one_undo(self):
        html = self.render_job_page(self.outcome(family()))
        self.assertNotIn("Waive…", html)
        self.assertIn("Set aside", html)
        jobs = family()
        job_parts.waive(jobs["mp"], "R-3", "Later", now=NOW)
        html = self.render_job_page(self.outcome(jobs))
        self.assertNotIn("Undo waiver", html)
        self.assertIn("Waived", html)

    def test_a_missing_part_offers_set_aside_and_a_decided_one_undo(self):
        jobs = family()
        jobs["mp"]["deferred_job_ids"] = ["p2", "p3", "gone"]
        html = self.render_job_page(self.outcome(jobs))
        self.assertIn('data-outcome-op="set_aside" data-job="mp" data-target="gone">Set aside on purpose…</button>', html)
        job_parts.set_aside(jobs["mp"], "gone", "Moved into Part 2", now=NOW)
        html = self.render_job_page(self.outcome(jobs))
        self.assertIn("Set aside on purpose: Moved into Part 2", html)
        self.assertIn('data-target="gone" data-undo="1">Undo</button>', html)

    def test_an_unconfirmed_merge_offers_confirming_it_and_stale_or_older_checks_say_so(self):
        jobs = family()
        job_parts.waive(jobs["mp"], "R-3", "Later", now=NOW)
        jobs["mp"]["outcome_verification"] = {"result": "waiting", "at": NOW,
                                              "reason": "Can't confirm Part 2's changes are in main: its branch is gone and its changes weren't found there."}
        html = self.render_job_page(self.outcome(jobs))
        self.assertIn('data-outcome-op="confirm_merged" data-job="mp" data-target="p2">Part 2 was merged</button>', html)
        jobs["mp"]["outcome_verification"] = {"result": "passed", "at": NOW, "requirements": "something-else"}
        self.assertIn("The requirements changed since it last ran, so it runs again.", self.render_job_page(self.outcome(jobs)))
        jobs["mp"]["outcome_verification"] = {"result": "passed", "at": NOW}
        self.assertIn("recorded before checks kept which requirements they checked", self.render_job_page(self.outcome(jobs)))

    def test_work_left_for_later_shows_its_choices_and_the_decisions(self):
        job = {"job_id": "deep", "parts_refused": "This job is already 3 levels down.",
               "unplaced_parts": [{"title": "Invite friends", "state": "open"}, {"title": "Season reset", "state": "dropped", "reason": "Not this release"}]}
        html = self.render("unplacedPartsHtml(arg)", job)
        self.assertIn("<h2>Left for later</h2><span class=\"muted\">1 to decide</span>", html)
        self.assertIn('href="#/new?summary=Invite%20friends&related=deep" data-outcome-op="unplaced" data-decision="separate_job"', html)
        self.assertIn('data-target="0" data-decision="drop">Drop…</button>', html)
        self.assertIn("Dropped: Not this release", html)
        self.assertEqual(self.render("unplacedPartsHtml(arg)", {"job_id": "x"}), "")

    def test_the_server_takes_each_decision_and_nothing_else(self):
        import inspect
        from orchestrator.web import routes_jobs
        api = inspect.getsource(routes_jobs)
        self.assertIs(routes_jobs._JOB_POST_SUBROUTES.get("outcome"), routes_jobs._job_outcome_post)
        for call in ("job_parts.waive(job, target, reason", "job_parts.set_aside(job, target, reason", "job_parts.decide_unplaced(job",
                     '"merge_confirmed": {"at": time.time()}', 'raise ValueError("Unknown decision.")'):
            self.assertIn(call, api)


class StaleReviewEvidenceTests(unittest.TestCase):
    def test_stale_review_is_rejected_as_evidence_while_empty_commit_stays_current(self):
        from orchestrator import oversight
        jobs = family(p2={"spec": {"acceptance_criteria": ["Rejoins in 60 s", "Keeps the seat", "Shows a banner"]}})
        fp = oversight.criteria_fingerprint(jobs["p2"])
        jobs["p2"]["review_outcome"] = {
            **jobs["p2"]["review_outcome"],
            "reviewed_commit": "aaa1111",
            "reviewed_tree": "tree111",
            "criteria": fp,
        }
        jobs["p2"]["quality_gate"] = {"head": "aaa2222", "tree": "tree111"}
        # Empty commit (same tree, no head passed): still current -> fulfilled
        self.assertEqual(req_states(jobs)["R-2"][0], "fulfilled")

        # Code changed (different tree in quality_gate): stale -> unevidenced
        jobs["p2"]["quality_gate"] = {"head": "bbb2222", "tree": "tree222"}
        state, why = req_states(jobs)["R-2"]
        self.assertEqual(state, "unevidenced")
        self.assertIn("stale review", why)

        # Head mismatch directly checked by oversight.review_current
        jobs["p2"]["quality_gate"] = {"head": "aaa1111", "tree": "tree111"}
        ok, why = oversight.review_current(jobs["p2"], head="ccc3333")
        self.assertFalse(ok)
        self.assertIn("code changed", why)

        # Criteria changed after review: stale -> unevidenced
        jobs["p2"]["spec"]["acceptance_criteria"] = ["Rejoins in 30 s", "Keeps the seat", "Shows a banner"]
        state, why = req_states(jobs)["R-2"]
        self.assertEqual(state, "unevidenced")
        self.assertIn("acceptance criteria changed", why)


class IntegratedCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "T")
        (self.root / ".git" / "info" / "exclude").write_text(".orchestrator/\n")
        (self.root / "a.py").write_text("x = 1\n")
        (self.root / "b.py").write_text("y = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "start")
        self.base = git(self.root, "rev-parse", "HEAD")

        # Part 1: a.py imports b (no cycle alone)
        git(self.root, "checkout", "-qb", "p1-branch")
        (self.root / "a.py").write_text("import b\nx = 1\n")
        git(self.root, "commit", "-qam", "p1: a imports b")
        self.p1_commit = git(self.root, "rev-parse", "HEAD")

        # Part 2: b.py imports a (no cycle alone against main)
        git(self.root, "checkout", "-q", "main")
        git(self.root, "checkout", "-qb", "p2-branch")
        (self.root / "b.py").write_text("import a\ny = 1\n")
        git(self.root, "commit", "-qam", "p2: b imports a")
        self.p2_commit = git(self.root, "rev-parse", "HEAD")

        git(self.root, "checkout", "-q", "main")
        self.runtime = self.root / ".orchestrator"
        (self.runtime / "jobs").mkdir(parents=True)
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

    def test_two_parts_that_pass_alone_but_close_an_import_cycle_fail_final_check(self):
        from orchestrator import quality_gate
        self.assertEqual(quality_gate.evaluate(self.root, self.base, self.p1_commit)["result"], "passed")
        self.assertEqual(quality_gate.evaluate(self.root, self.base, self.p2_commit)["result"], "passed")

        # Merge both into main: together they form a <-> b
        git(self.root, "merge", "-q", "--no-ff", "p1-branch", "-m", "merge p1")
        git(self.root, "merge", "-q", "--no-ff", "p2-branch", "-m", "merge p2")

        jobs = family(
            mp={"branch": "p1-branch", "base_branch": "main", "outcome_base": self.base,
                "task_commits": {"0": self.p1_commit}, "waived": {"R-3": {"reason": "Later", "at": NOW}}},
            p2={"branch": "p2-branch", "task_commits": {"0": self.p2_commit}},
        )
        combined = git(self.root, "rev-parse", "HEAD")
        cycle_ids = quality_gate.evaluate(self.root, self.base, combined)["blocking"]
        self.assertTrue(cycle_ids)
        jobs["p2"]["quality_accepted"] = cycle_ids  # a part's metadata cannot approve the combined commit
        for job_id, job in jobs.items():
            (self.runtime / "jobs" / f"{job_id}.json").write_text(json.dumps(job))

        rec = self.fc.check(
            self.runtime / "jobs" / "mp.json",
            now=lambda: NOW,
            run_checks=lambda job_id, commit: {"build_ok": True, "test_ok": True},
            review=lambda job, commit: {"verdict": "approve", "needs_changes": False,
                                        "met_criteria": [f"{c}: Met" for c in self.fc.criteria(job)]},
        )
        self.assertEqual(rec["result"], "failed")
        self.assertTrue(rec["quality"]["held"])
        self.assertTrue(any(f.get("kind") == "import_cycle" for f in rec["quality"]["findings"]))
