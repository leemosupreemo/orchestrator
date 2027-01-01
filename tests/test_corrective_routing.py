"""Architectural oversight, slice 4: corrective work goes where it can succeed (docs/superpowers/specs/2026-12-01-architectural-
oversight-design.md). The reviewer reports architectural problems apart from implementation defects; a defect goes to the
existing fix loop, a wrong approach goes back to planning (the person decides, YOLO too); a checkpoint's "fix a finished part"
becomes a part whose done-when is the architect's findings, and the parts it held wait for it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import oversight
from tests import test_worker_run as harness
from tests.test_parts_integrity import family

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import review_ready  # noqa: E402

worker = harness.worker
REVIEW = """## Blockers
None
## Architectural problems
- Duplicates LobbyStore in GameState (game.py:40); extend LobbyStore instead.
## Acceptance criteria
- Rejoin works: **Met** (game.py:52)
## Verdict
Request changes: the approach duplicates the lobby state.
"""


class ReviewTests(unittest.TestCase):
    def test_architectural_problems_are_reported_apart_from_blockers(self):
        got = review_ready.parse_review_outcome(REVIEW)
        self.assertEqual(got["architectural"], ["Duplicates LobbyStore in GameState (game.py:40); extend LobbyStore instead."])
        self.assertFalse(got["has_blockers"])
        self.assertTrue(got["needs_changes"])
        self.assertIn("Architectural problems (re-plan, don't patch)", got["feedback"])
        self.assertEqual(review_ready.parse_review_outcome(REVIEW.replace("- Duplicates LobbyStore in GameState (game.py:40); extend LobbyStore instead.", "None"))["architectural"], [])
        prompt = (ROOT / "orchestrator" / "prompts" / "reviewer.md").read_text()
        self.assertIn("## Architectural problems", prompt)
        self.assertIn("these go back to planning instead of to another fix of the same code", prompt)


class SayingThereIsNothingAndWhyTests(unittest.TestCase):
    """A live tic-tac-toe run: an approving review wrote "None. The change stays inside the package..." under Architectural
    problems, and the job was sent back to planning as if the approach were wrong."""

    def parsed(self, section, heading="Architectural problems"):
        return review_ready.parse_review_outcome(f"## {heading}\n{section}\n## Acceptance criteria\n- Play works: **Met** (web.py:1)\n## Verdict\nApprove")

    def test_an_explanation_after_none_is_not_a_finding(self):
        for section in ("None. The change stays inside the existing `wordgame` package, adds one module and leaves scoring "
                        "untouched, reusing the single styling path (`web.py`) rather than adding a second one.",
                        "- None: the page only calls the rules module.", "**None.**\n\nThe layering follows the approved design.\nNothing is duplicated.",
                        "None (the change adds no subsystem).", "None — it reuses `apply_move`.", "N/A. A one-line change.",
                        "None. Prior [B-1] (`design.overlap`, HUD over top enemy row) is resolved: `<header class=\"hud\">` now precedes `<section class=\"stage\">`.",
                        "None. [B-1] is now resolved by moving the HUD into normal flow."):
            for heading in ("Architectural problems", "Blockers"):
                got = self.parsed(section, heading)
                self.assertEqual((got["architectural"], got["has_blockers"], got["needs_changes"], got["approve"] if "approve" in got else True),
                                 ([], False, False, True), section)

    def test_something_reported_after_none_is_still_read(self):
        for section in ("None, except that GameState duplicates LobbyStore (game.py:40).",
                        "None. However, game.py:40 duplicates LobbyStore; extend it instead.",
                        "None.\n- [A-1] Duplicates LobbyStore in GameState (game.py:40); extend LobbyStore instead.",
                        "None. Prior [A-1] is resolved, however [A-2] GameState still duplicates LobbyStore (game.py:40).",
                        "None of the rules live in game.py: web.py:40 duplicates them, so extend game.py instead."):
            self.assertTrue(self.parsed(section)["architectural"], section)


class ReviewComplexityConsequenceTests(unittest.TestCase):
    """The reviewer holds complexity to the same materiality policy as the plan review: an indicator alone is a concern,
    a demonstrated consequence (or a genuinely redundant implementation) is what triggers corrective work."""

    REVIEW_TEMPLATE = """## Blockers
{blockers}

## Architectural problems
None

## Medium-risk concerns
{concerns}

## Minor suggestions
None

## Acceptance criteria
- AC-1: Save label — Met (src/label.py:3)

## Verdict
{verdict}: reason.
"""

    def outcome(self, blockers="None", concerns="None", verdict="Approve with changes"):
        md = self.REVIEW_TEMPLATE.format(blockers=blockers, concerns=concerns, verdict=verdict)
        return review_ready.parse_review_outcome(
            md, expected_criteria=[{"id": "AC-1", "text": "Save label"}], observed_artifacts={"src/label.py", "src/dates.py", "src/dates2.py"})

    def test_the_prompt_no_longer_blocks_on_complexity_indicators_alone(self):
        prompt = (ROOT / "orchestrator" / "prompts" / "reviewer.md").read_text()
        self.assertNotIn("Flag as a Blocker any new helper", prompt)
        self.assertNotIn("abstractions with a single user, options nobody asked for", prompt.split("Medium-risk concern, never a Blocker by itself")[0])
        for part in ("Classify by consequence, not by indicator",
                     "Medium-risk concern, never a Blocker by itself: a helper with no callers that no requirement depends on, "
                     "an abstraction with a single user, an option nobody asked for",
                     "only when you can show a material consequence in this change",
                     "complexity indicators without a demonstrated material consequence as Blockers",
                     "report one only when it has a demonstrated consequence"):
            self.assertIn(part, prompt)

    def test_the_prompt_still_blocks_redundant_implementations_and_genuine_defects(self):
        prompt = (ROOT / "orchestrator" / "prompts" / "reviewer.md").read_text()
        blocker = prompt.split("  - Blocker:")[1].split("\n")[0]
        for part in ("re-implements behavior the repository already has (name the existing one)", "owned in two places",
                     "nothing calls, so the requirement is not met", "shared state overwritten per loop iteration", "token stub"):
            self.assertIn(part, blocker)
        self.assertIn("duplicates an existing subsystem", prompt)        # architectural problems are unchanged
        self.assertIn("## Architectural problems", prompt)

    def test_a_single_use_abstraction_or_unrequested_option_starts_no_corrective_work(self):
        concerns = ("- `Formatter` has a single user (src/label.py:10); inline it unless it gains users.\n"
                    "- An unrequested `--verbose` option was added (src/label.py:20); nothing depends on it.")
        got = self.outcome(concerns=concerns)
        self.assertFalse(got["has_blockers"])
        self.assertFalse(got["needs_changes"])

    def test_a_genuinely_redundant_implementation_still_blocks_however_it_is_worded(self):
        for wording in ("re-implements", "reimplements", "duplicates", "re-implemented"):
            blocker = (f"- [B-1] `format_date_v2` (src/dates2.py:4) {wording} `format_date` (src/dates.py:1), so AC-1's label "
                       "can render two formats; call the existing one.")
            got = self.outcome(blockers=blocker, verdict="Request changes")
            self.assertTrue(got["has_blockers"], wording)
            self.assertTrue(got["needs_changes"], wording)


class WorkerTests(unittest.TestCase):
    pipeline = harness.WorkerRunTests.pipeline

    def setUp(self):
        harness.WorkerRunTests.setUp(self)

    def test_a_wrong_approach_goes_back_to_planning_not_to_another_fix(self):
        outcome = {**review_ready.parse_review_outcome(REVIEW)}
        with self.pipeline({"review_outcome": outcome, "yolo": True, "architectural_replan_attempts": 1}) as (path, calls):
            with patch.object(worker, "trigger_followup_iteration") as follow:
                worker.execute_job(path)
            follow.assert_not_called()                                         # no automated patch of the same code, YOLO or not
            job = worker.read_json(path)
        self.assertEqual(job["status"], "human-needed")
        self.assertEqual(job["architectural_findings"], outcome["architectural"])
        self.assertIn("the approach itself is wrong", job["last_error"])
        self.assertEqual(calls["send_notifications"].call_args.args[1], "Job Paused: the approach needs re-planning")

    def test_a_rejected_approach_is_remembered_so_the_planner_can_avoid_it(self):
        from orchestrator import experience_loop
        outcome = {**review_ready.parse_review_outcome(REVIEW)}
        with self.pipeline({"review_outcome": outcome, "yolo": True, "architectural_replan_attempts": 1}) as (path, calls):
            with patch.object(worker, "trigger_followup_iteration"):
                worker.execute_job(path)
            (lesson,) = experience_loop.stored_lessons(worker.ROOT)
        self.assertEqual((lesson["category"], lesson["kind"], lesson["jobs"]), ("unnecessary_complexity", "approach_rejected", ["job-1"]))
        self.assertEqual(lesson["what"][:20], outcome["architectural"][0][:20])
        self.assertIsNone(lesson["resolution"])                                 # nothing was resolved: the job went back to the person

    def test_an_implementation_defect_still_goes_to_the_fix_loop(self):
        outcome = {"verdict": "request_changes", "needs_changes": True, "has_blockers": True, "architectural": [], "feedback": "Fix X"}
        with self.pipeline({"review_outcome": outcome}) as (path, calls):
            with patch.object(worker, "trigger_followup_iteration") as follow:
                worker.execute_job(path)
            follow.assert_called_once()


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "jobs").mkdir()

    def save(self, job):
        path = self.runtime / "jobs" / f"{job['job_id']}.json"
        path.write_text(json.dumps(job))
        return path

    def test_re_planning_tells_the_planner_the_findings_and_clears_them(self):
        from orchestrator.scripts import job_actions
        path = self.save({"job_id": "j", "status": "human-needed", "architectural_findings": ["Duplicates LobbyStore"]})
        with patch.object(job_actions, "revise", return_value=0) as revise:
            self.assertEqual(job_actions.replan_from_review(path), 0)
        self.assertIn("- Duplicates LobbyStore", revise.call_args.args[1])
        self.assertIn("change the approach, not just the code", revise.call_args.args[1])
        self.assertNotIn("architectural_findings", json.loads(path.read_text()))
        self.assertEqual(job_actions.replan_from_review(path), 1)               # nothing left to re-plan for

    def test_a_checkpoints_fix_a_finished_part_becomes_a_part_the_held_parts_wait_for(self):
        from orchestrator.scripts import job_actions
        jobs = family()
        found = {"decision": "correct_implementation", "summary": "Part 2 duplicates the lobby state.",
                 "findings": [{"id": "ARCH-001", "severity": "blocker", "affected_parts": ["p3"], "evidence": ["lobby.py:12"],
                               "recommendation": "Reuse LobbyStore in Part 2.", "requirement_ids": ["R-2"]}]}
        jobs["mp"]["checkpoints"] = [{"completed": ["p2", "p4"], **oversight.parse_checkpoint(found, ["p2", "p3", "p4"])}]
        for job in jobs.values():
            self.save(job)
        path = self.runtime / "jobs" / "mp.json"
        self.assertEqual(job_actions.fix_part(path), 0)
        parent = json.loads(path.read_text())
        fix_id = parent["deferred_job_ids"][-1]
        fix = json.loads((self.runtime / "jobs" / f"{fix_id}.json").read_text())
        self.assertEqual(fix["story"]["acceptance_criteria"], ["Reuse LobbyStore in Part 2."])   # judged against the finding
        self.assertIn(fix_id, json.loads((self.runtime / "jobs" / "p3.json").read_text())["depends_on"])
        self.assertEqual(parent["checkpoints"][-1]["resolved"], {"by": "fix part", "fix_part": fix_id, "at": parent["checkpoints"][-1]["resolved"]["at"]})
        self.assertEqual(parent["checkpoints"][-1]["findings"][0]["state"], "fixing")     # resolved only once a later check confirms it
        self.assertFalse(oversight.needs_person(parent))

    def test_the_job_offers_the_right_next_step(self):
        from orchestrator.web import server
        st = server.job_state({"job_id": "j", "status": "human-needed", "architectural_findings": ["Duplicates LobbyStore"]})
        self.assertEqual((st["label"], st["next"]["action"]), ("Approach needs re-planning", "replan_review"))
        st = server.job_state({"job_id": "j", "status": "human-needed", "verification": {"status": "rejected", "comments": "No.", "round": 2}})
        self.assertEqual((st["label"], st["next"]["label"]), ("Plan needs correction", "Fix plan"))
        self.assertEqual(st["next"]["action"], "revise")
        self.assertIn("No.", (st["next"].get("params") or {}).get("change", ""))
        self.assertIn("Never resolve a review concern by reducing requested scope", st["next"]["params"]["change"])
        self.assertEqual(st["review_findings"]["comments"], "No.")

        # Complete findings (>600 chars) are preserved without truncation in params.change
        long_comment = "A" * 700 + " end_marker"
        st_long = server.job_state({"job_id": "j2", "status": "human-needed", "verification": {"status": "rejected", "comments": long_comment, "round": 2}})
        self.assertIn("end_marker", st_long["next"]["params"]["change"])

        # Remote / moved_to job reports the remote host cleanly without claiming local execution
        st_remote = server.job_state({
            "job_id": "j-remote", "status": "human-needed", "moved_to": "Build Mac",
            "verification": {"status": "concerns", "comments": "Missing fix tasks.", "round": 2},
        })
        self.assertIn("Build Mac", st_remote["label"])
        self.assertIsNone(st_remote["next"])

        # When no eligible AI models remain, Fix plan is not recommended into a guaranteed usage error
        with unittest.mock.patch("orchestrator.scripts.model_router.get_prioritized_models", return_value=[]):
            st_no_ai = server.job_state({
                "job_id": "j3", "status": "human-needed", "free_only": True,
                "last_error": "opencode/qwen is out of usage",
                "verification": {"status": "rejected", "comments": "Fix it.", "round": 2},
            })
        self.assertEqual(st_no_ai["label"], "Run interrupted")
        self.assertEqual(st_no_ai["blocker_headline"], "AI usage limit reached")
        self.assertEqual(st_no_ai["primary_cta"], "connect_ai")
        self.assertEqual(st_no_ai["next"]["label"], "Resume run")
        self.assertEqual(st_no_ai["next"]["action"], "revise")
        st = server.job_state({"job_id": "j", "status": "human-needed", "verification": {"status": "rejected", "comments": "No.", "round": 1}})
        self.assertEqual(st["next"]["label"], "Accept suggestions")
        from orchestrator import job_sync
        for field in ("checkpoints", "architectural_findings"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS)

    def test_blocker_and_unavailable_review_take_precedence_over_routine_approval(self):
        from orchestrator.web import server
        blocked_plan = server.job_state({
            "job_id": "j", "status": "planned", "type": "feature-plan", "approved": False,
            "blocker": {"kind": "disk_full", "title": "Low disk space", "detail": "Only 1 GB free"},
        })
        self.assertEqual(blocked_plan["label"], "Disk full")
        self.assertEqual(blocked_plan["tone"], "failed")

        unreviewed_plan = server.job_state({
            "job_id": "j", "status": "planned", "verification_required": True,
            "verification": {"status": "unavailable", "comments": "No verifier could answer"},
        })
        self.assertEqual(unreviewed_plan["label"], "Review unavailable")

    def test_stopped_job_explains_cause_preservation_and_next_step(self):
        from orchestrator.web import server
        unknown_partial = server.job_state({
            "job_id": "j", "status": "human-needed", "completed_tasks": ["t1"],
            "plan": {"tasks": [{"title": "t1"}, {"title": "t2"}]},
        })
        self.assertIn("Previous work is saved", unknown_partial["reason"])
        self.assertIn("Cause is unknown", unknown_partial["reason"])
        self.assertIn("Resume picks up", unknown_partial["reason"])

        confirmed = server.job_state({
            "job_id": "j", "status": "human-needed", "last_error": "xcodebuild exited 65",
            "plan": {"tasks": [{"title": "t1"}]},
        })
        self.assertIn("xcodebuild exited 65", confirmed["reason"])
        self.assertEqual(confirmed["tone"], "failed")

    def test_with_parts_preserves_higher_priority_blocker_over_incomplete_plan(self):
        from orchestrator.web import server
        job = {
            "job_id": "parent-1",
            "status": "planned",
            "type": "feature-plan",
            "approved": False,
            "blocker": {"kind": "disk_full", "title": "Low disk space", "detail": "Only 1 GB free"},
            "spec": {"requirements": [{"id": "R1", "text": "Login"}], "stories": []},
        }
        summary = {"id": "parent-1", "state": server.job_state(job)}
        with unittest.mock.patch("orchestrator.job_parts.has_parts", return_value=True), \
             unittest.mock.patch("orchestrator.job_parts.outcome", return_value={
                 "headline": "Incomplete", "done": 0, "required": 1, "complete": False, "blocked": False,
                 "requirements": [{"id": "R1", "text": "Login", "state": "unowned"}],
             }):
            res = server.with_parts(summary, job, Path("."))
        self.assertEqual(res["state"]["label"], "Disk full")
        self.assertEqual(res["state"]["tone"], "failed")

    def test_planned_job_with_unresolved_error_or_failed_run_surfaces_failure(self):
        from orchestrator.web import server
        st_err = server.job_state({"job_id": "j", "status": "planned", "last_error": "Planner timed out"})
        self.assertEqual(st_err["tone"], "failed")
        self.assertEqual(st_err["next"]["action"], "revise")
        self.assertIn("Previous work is saved", st_err["reason"])

        st_run = server.job_state({"job_id": "j", "status": "planned"}, active_run={"running": False, "exit_code": 1})
        self.assertEqual(st_run["tone"], "failed")
        self.assertEqual(st_run["next"]["action"], "revise")

    def test_quota_exhaustion_is_resource_blocker_on_both_job_and_run_pages(self):
        import subprocess
        from orchestrator.web import server

        st = server.job_state({
            "job_id": "j",
            "status": "human-needed",
            "free_only": True,
            "last_error": "claude-opus-4-8 is out of usage for now.",
        })
        self.assertEqual(st["label"], "Run interrupted")
        self.assertEqual(st["blocker_headline"], "AI usage limit reached")
        self.assertEqual(st["tone"], "failed")
        self.assertEqual(st["next"]["action"], "resume")
        relationships = {i["relationship"] for i in st.get("issues") or []}
        self.assertIn("recovery_constraint", relationships)

        app_path = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"
        app_src = app_path.read_text(encoding="utf-8")
        # Extract runFailureGuidance and run it in node
        start = app_src.index("function runFailureGuidance(r")
        end = app_src.index("\nfunction ", start + 10)
        fn_src = app_src[start:end]
        script = f"""
require({json.dumps(str(app_path.with_name("run-progress.js")))});
const esc = (s) => String(s || '');
const act = (a, p) => `data-action="${{a}}"`;
{fn_src}
const g = runFailureGuidance({{
  job: 'j',
  running: false,
  exit_code: 1,
  error_summary: 'claude-opus-4-8 is out of usage for now.'
}});
console.log(JSON.stringify(g));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        guidance = json.loads(out.stdout)
        self.assertEqual(guidance["title"], "The AI ran out of usage")
        self.assertEqual(guidance["recoveryAction"], "quota")
        self.assertIn("Manage AI models", guidance["action"])

    def test_simultaneous_quota_machine_and_architect_issues_on_job_and_run_pages(self):
        import subprocess
        from orchestrator.web import server

        st = server.job_state({
            "job_id": "j-multi",
            "status": "human-needed",
            "free_only": True,
            "allowed_machines": ["mac-mini"],
            "last_error": "opencode/qwen is out of usage for now.",
            "verification": {"status": "concerns", "comments": "Split into smaller slices.", "round": 1},
        })
        issues = st.get("issues") or []
        titles = {i["title"]: i for i in issues}
        self.assertEqual(st["label"], "Review suggestions")
        self.assertIn("AI usage limit reached", titles)
        self.assertTrue(any(k in titles for k in ("Free AI only", "No free AI models available")))
        self.assertIn("Machine eligibility restricted", titles)
        # Architect review concerns are already in the primary state, so they are not duplicated in issues
        self.assertNotIn("Architect review concerns", titles)
        self.assertFalse(titles["Machine eligibility restricted"]["independent"])
        self.assertNotIn("opencode/qwen is out of usage", titles["AI usage limit reached"]["explanation"])

        app_path = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"
        app_src = app_path.read_text(encoding="utf-8")
        self.assertIn('partial ? "Interrupted"', app_src)
        self.assertIn('flagged ? "Blocked"', app_src)
        start = app_src.index("function renderStructuredIssues(issues")
        end = app_src.index("\nfunction ", start + 10)
        fn_src = app_src[start:end]
        script = f"""
const esc = (s) => String(s || '');
{fn_src}
console.log(renderStructuredIssues({json.dumps(issues)}, "Review suggestions", "Split into smaller slices."));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
        html = out.stdout
        for expected in ("Why work stopped", "What affects recovery", "AI usage limit reached", "Machine eligibility restricted"):
            self.assertIn(expected, html)

    def test_unknown_review_verdict_fails_closed(self):
        from orchestrator.scripts import review_ready
        outcome = review_ready.parse_review_outcome("The model rambled without a ## Verdict section.")
        self.assertEqual(outcome["verdict"], "unknown")
        self.assertTrue(outcome["unreadable_review"])
        self.assertFalse(outcome["needs_changes"])
        self.assertIn("fail-closed", outcome["feedback"])

        negated = review_ready.parse_review_outcome("## Verdict\nI cannot approve this change yet.")
        self.assertEqual(negated["verdict"], "unknown")
        self.assertTrue(negated["unreadable_review"])

        evidence = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- Login works: MET (test_login passed)\n"
            "- Logout works: Can't tell (no test ran)\n"
            "- Reset works: NOT MET (missing endpoint)\n"
            "## Verdict\nAPPROVE WITH CHANGES\n"
        )
        self.assertEqual(len(evidence["criteria_evidence"]["met"]), 1)
        self.assertEqual(len(evidence["criteria_evidence"]["unverified"]), 1)
        self.assertEqual(len(evidence["criteria_evidence"]["unmet"]), 1)

        missing_only = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- Logout works: Can't tell (no test ran)\n"
            "## Verdict\nAPPROVE\n"
        )
        self.assertTrue(missing_only["missing_evidence"])
        self.assertFalse(missing_only["needs_changes"])

        # Duplicate met + omitted expected criterion -> duplicate rejected, omitted flagged as unverified
        dup_and_omitted = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- Login works: MET (test 1)\n"
            "- Login works: MET (test 2)\n"
            "- Login works: MET (test 3)\n"
            "## Verdict\nAPPROVE\n",
            expected_criteria=["Login works", "Password reset works"],
        )
        self.assertEqual(len(dup_and_omitted["criteria_evidence"]["met"]), 0)
        self.assertTrue(any("Duplicate result" in u for u in dup_and_omitted["criteria_evidence"]["unverified"]))
        self.assertTrue(any("Password reset works" in u for u in dup_and_omitted["criteria_evidence"]["unverified"]))
        self.assertTrue(dup_and_omitted["missing_evidence"])

        # Unsupported MET assertion (no evidence), unknown criterion, and contradictory result are rejected
        unsupported_met = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- [AC-1] Login works: MET\n"
            "- [AC-99] Extra check: MET (saw something)\n"
            "## Verdict\nAPPROVE\n",
            expected_criteria=[{"id": "AC-1", "text": "Login works"}],
        )
        self.assertEqual(len(unsupported_met["criteria_evidence"]["met"]), 0)
        self.assertTrue(any("Unsupported MET assertion" in u for u in unsupported_met["criteria_evidence"]["unverified"]))
        self.assertTrue(any("Unknown criterion result" in u for u in unsupported_met["criteria_evidence"]["unverified"]))
        self.assertTrue(unsupported_met["missing_evidence"])

        contradictory = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- [AC-1] Login works: MET (test_login passed)\n"
            "- [AC-1] Login works: Can't tell (logs missing)\n"
            "## Verdict\nAPPROVE\n",
            expected_criteria=[{"id": "AC-1", "text": "Login works"}],
        )
        self.assertEqual(len(contradictory["criteria_evidence"]["met"]), 0)
        self.assertTrue(any("Contradictory result" in u for u in contradictory["criteria_evidence"]["unverified"]))
        self.assertTrue(contradictory["missing_evidence"])

        from orchestrator import oversight
        blocked = oversight.dispatch_block({
            "job_id": "j-uncov", "status": "planned", "verification_required": True,
            "plan": {"uncovered_requirements": ["R2"]},
        })
        self.assertIn("uncovered requirements", blocked)

        from orchestrator import job_parts
        ok, why = job_parts._review_evidence({
            "story": {"acceptance_criteria": ["A"]},
            "review_outcome": {"verdict": "approve", "met_criteria": ["A"], "missing_evidence": True},
        })
        self.assertFalse(ok)
        self.assertIn("lacked verification evidence", why)

        # Similar-but-distinct criteria (85.7% word overlap) must not false-match each other
        similar = review_ready.parse_review_outcome(
            "## Acceptance criteria\n"
            "- [AC-1] NPC spawns are within valid zone bounds: MET (checked manifest)\n"
            "## Verdict\nAPPROVE\n",
            expected_criteria=[
                {"id": "AC-1", "text": "NPC spawns are within valid zone bounds."},
                {"id": "AC-2", "text": "NPC spawns are within valid height bounds."},
            ],
        )
        self.assertEqual(len(similar["criteria_evidence"]["met"]), 1)
        self.assertTrue(similar["missing_evidence"])
        self.assertTrue(any("AC-2" in u for u in similar["criteria_evidence"]["unverified"]))

        # >12 criteria and >300-character criteria are preserved when limit=None
        from orchestrator import acceptance
        many_job = {"plan": {"acceptance_criteria": [f"Criterion {i}" for i in range(15)]}}
        many = acceptance.criteria(many_job, limit=None)
        self.assertEqual(len(many), 15)
        self.assertEqual(many[14]["id"], "AC-15")
        self.assertIn("[AC-15] Criterion 14", acceptance.block(many_job, limit=None))

        long_criterion = "Must satisfy condition " + ("X" * 350) + " at the end."
        long_job = {"plan": {"acceptance_criteria": [long_criterion]}}
        long_items = acceptance.criteria(long_job, limit=None)
        self.assertEqual(long_items[0]["text"], long_criterion)
        self.assertIn(long_criterion, acceptance.block(long_job, limit=None))

        # Collision-free IDs even when AC-2 precedes an unnumbered criterion or duplicates exist
        colliding = acceptance.criteria({
            "spec": {"acceptance_criteria": [{"id": "AC-2", "text": "First"}, {"text": "Second"}, {"id": "AC-2", "text": "Third"}]},
        }, limit=None)
        colliding_ids = [c["id"] for c in colliding]
        self.assertEqual(len(colliding_ids), len(set(colliding_ids)))
        self.assertEqual(colliding_ids[0], "AC-2")

        # Persistent IDs across revisions even when criteria are reordered or inserted
        from orchestrator import living_spec
        spec_v1 = living_spec.normalize({"title": "Feature", "acceptance_criteria": ["First criterion", "Second criterion"]}, raw_input="Feature")
        id_map_v1 = {c["text"]: c["id"] for c in spec_v1["acceptance_criteria"]}
        spec_v2 = living_spec.normalize(
            {"title": "Feature", "acceptance_criteria": ["Inserted criterion", "Second criterion", "First criterion"]},
            raw_input="Feature",
            previous_spec=spec_v1,
        )
        id_map_v2 = {c["text"]: c["id"] for c in spec_v2["acceptance_criteria"]}
        self.assertEqual(id_map_v2["First criterion"], id_map_v1["First criterion"])
        self.assertEqual(id_map_v2["Second criterion"], id_map_v1["Second criterion"])
        self.assertNotIn(id_map_v2["Inserted criterion"], set(id_map_v1.values()))

        from orchestrator.scripts import final_check
        fc_reasons = final_check.review_failures({"verdict": "approve", "met_criteria": ["A"], "missing_evidence": True}, ["A"])
        self.assertTrue(any("lacked verification evidence" in r for r in fc_reasons))

        # _maybe_auto_schedule_yolo must NOT fabricate architect approval or set approved=True when verification is absent
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "j-yolo-unverified.json"
            jpath.write_text(json.dumps({
                "job_id": "j-yolo-unverified", "status": "planned", "yolo": True, "verification_required": True,
                "plan": {"tasks": [{"title": "T1", "description": "D", "acceptance_criteria": ["AC1"]}]},
            }), encoding="utf-8")
            with unittest.mock.patch.object(job_actions, "ROOT", Path(tmp)), \
                 unittest.mock.patch.object(job_actions, "run_script", return_value=0):
                job_actions._maybe_auto_schedule_yolo(jpath)
            saved_unverified = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertFalse(saved_unverified.get("approved"))
            self.assertNotEqual(oversight.dispatch_block(saved_unverified, Path(tmp)), "")

            jpath_ok = Path(tmp) / "j-yolo-verified.json"
            job_ok = {
                "job_id": "j-yolo-verified", "status": "planned", "yolo": True, "verification_required": True,
                "plan": {"tasks": [{"title": "T1", "description": "D", "acceptance_criteria": ["AC1"]}]},
            }
            job_ok["verification"] = {"status": "approved", "round": 1, "fingerprint": oversight.job_fingerprint(job_ok, Path(tmp)), "fingerprint_version": oversight.FINGERPRINT_VERSION}
            jpath_ok.write_text(json.dumps(job_ok), encoding="utf-8")
            with unittest.mock.patch.object(job_actions, "ROOT", Path(tmp)), \
                 unittest.mock.patch.object(job_actions, "run_script", return_value=0):
                rc = job_actions._maybe_auto_schedule_yolo(jpath_ok)
            self.assertEqual(rc, 0)
            saved_ok = json.loads(jpath_ok.read_text(encoding="utf-8"))
            self.assertEqual(oversight.dispatch_block(saved_ok, Path(tmp)), "")

            # _maybe_auto_schedule_yolo must NOT approve or schedule when uncovered_requirements remain
            jpath_uncov = Path(tmp) / "j-yolo-uncov.json"
            job_uncov = {
                "job_id": "j-yolo-uncov", "status": "planned", "yolo": True, "verification_required": True,
                "plan": {"tasks": [{"title": "T1", "description": "D", "acceptance_criteria": ["AC1"]}], "uncovered_requirements": ["R-2"]},
            }
            job_uncov["verification"] = {"status": "approved", "round": 1, "fingerprint": oversight.job_fingerprint(job_uncov, Path(tmp)), "fingerprint_version": oversight.FINGERPRINT_VERSION}
            jpath_uncov.write_text(json.dumps(job_uncov), encoding="utf-8")
            with unittest.mock.patch.object(job_actions, "ROOT", Path(tmp)), \
                 unittest.mock.patch.object(job_actions, "run_script", return_value=0) as mock_run:
                job_actions._maybe_auto_schedule_yolo(jpath_uncov)
            mock_run.assert_not_called()
            saved_uncov = json.loads(jpath_uncov.read_text(encoding="utf-8"))
            self.assertFalse(saved_uncov.get("approved"))
            self.assertNotEqual(oversight.dispatch_block(saved_uncov, Path(tmp)), "")


class ConsolidationWorkflowTests(unittest.TestCase):
    def test_acceptance_criteria_lifecycle_and_independence(self):
        from orchestrator import living_spec, oversight
        from orchestrator.scripts import final_check, llm, run_builder

        spec = living_spec.normalize(
            {"title": "Spawn Gate", "acceptance_criteria": ["Spawns stay inside zone bounds", "Spawns stay inside height bounds"]},
            raw_input="Spawn Gate",
        )
        job = {
            "job_id": "j-lifecycle",
            "title": "Spawn Gate",
            "type": "feature-plan",
            "status": "planned",
            "verification_required": True,
            "outcome_base": "main",
            "spec": spec,
            "plan": {
                "summary": "Add spawn bounds",
                "tasks": [{"title": "T1", "description": "Implement bounds", "acceptance_criteria": ["Spawns stay inside zone bounds"]}],
                "acceptance_criteria": ["Spawns stay inside zone bounds", "Spawns stay inside height bounds"],
            },
        }

        # 1. Builder brief receives persistent [AC-N] IDs from acceptance.criteria()
        brief = run_builder.make_brief(job)
        self.assertIn("[AC-1] Spawns stay inside zone bounds", brief)
        self.assertIn("[AC-2] Spawns stay inside height bounds", brief)

        # 2. Model handoff preserves [AC-N] criteria across quota/model fallback
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / ".orchestrator"
            jobs_dir = rt / "jobs"
            jobs_dir.mkdir(parents=True)
            (jobs_dir / "j-lifecycle.json").write_text(json.dumps(job), encoding="utf-8")
            handoff = llm.build_handoff([("claude-opus-4-8", "quota exhausted")], cwd=tmp, job_id="j-lifecycle")
            self.assertIn("[AC-1] Spawns stay inside zone bounds", handoff)
            self.assertIn("[AC-2] Spawns stay inside height bounds", handoff)

        # 3. Approved plan change invalidates previous approval
        oversight.approve(job, "architect")
        self.assertEqual(oversight.dispatch_block(job), "")
        job["plan"]["tasks"][0]["description"] = "Changed approach"
        self.assertIn("changed after it was approved", oversight.dispatch_block(job))

        # 4. final_check.review preserves AC-N IDs in final_review_job.json
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "output"
            captured_cmds = []

            def fake_run(argv, **kwargs):
                captured_cmds.append(argv)
                rjob = out_dir / "j-lifecycle" / "final_review_job.json"
                saved = json.loads(rjob.read_text(encoding="utf-8"))
                saved["review_outcome"] = {"verdict": "approve", "met_criteria": ["[AC-1] ok", "[AC-2] ok"]}
                rjob.write_text(json.dumps(saved), encoding="utf-8")
                return unittest.mock.MagicMock(returncode=0, stderr="")

            with unittest.mock.patch.object(final_check, "OUTPUT_DIR", out_dir):
                verdict = final_check.review(job, "HEAD", run=fake_run)
            self.assertEqual(verdict["verdict"], "approve")
            rjob_data = json.loads((out_dir / "j-lifecycle" / "final_review_job.json").read_text(encoding="utf-8"))
            self.assertEqual([c["id"] for c in rjob_data["spec"]["acceptance_criteria"]], ["AC-1", "AC-2", "R-1"])

        # 5. run_llm forwards avoid_family to get_prioritized_models for fallback independence
        seen_avoid = []

        def fake_prioritized(**kwargs):
            seen_avoid.append(kwargs.get("avoid_family"))
            return ["gpt-5.5"]

        with unittest.mock.patch.object(llm, "get_prioritized_models", side_effect=fake_prioritized), \
             unittest.mock.patch.object(llm, "model_usable", return_value=True), \
             unittest.mock.patch.object(llm, "_run_llm_single", return_value="## Verdict\nAPPROVE\n"):
            out, actual, _sid = llm.run_llm("gpt-5.5", "Review", role="reviewer", avoid_family="claude")
        self.assertEqual(seen_avoid, ["claude"])
        self.assertEqual(actual, "gpt-5.5")

    def test_job_state_core_surfaces_verification_and_coverage_recovery(self):
        from orchestrator.web import server

        st_missing = server._job_state_core({
            "job_id": "j-ver", "status": "human-needed",
            "completed_task_indices": [0], "plan": {"tasks": [{"title": "T1"}]},
            "review_outcome": {"verdict": "approve", "missing_evidence": True},
            "last_error": "Verification incomplete: acceptance criteria lack evidence; retry verification without changing code.",
        })
        self.assertEqual(st_missing["label"], "Verification incomplete")
        self.assertEqual(st_missing["next"]["action"], "retry_verification")
        self.assertEqual(st_missing["next"]["label"], "Verify")

        st_uncov = server._job_state_core({
            "job_id": "j-uncov", "status": "planned", "type": "feature-plan",
            "plan": {"tasks": [{"title": "T1"}], "uncovered_requirements": ["R-2"]},
        })
        self.assertEqual(st_uncov["label"], "Uncovered requirements")
        self.assertEqual(st_uncov["next"]["action"], "revise")
        self.assertEqual(st_uncov["next"]["label"], "Fix plan")

        # Verify Fix plan passes uncovered requirements directly into build_revise without manual input
        with tempfile.TemporaryDirectory() as tmp:
            jobs_dir = Path(tmp) / ".orchestrator" / "jobs"
            jobs_dir.mkdir(parents=True)
            (jobs_dir / "j-uncov.json").write_text(json.dumps({"job_id": "j-uncov", "status": "planned"}), encoding="utf-8")
            argv = server.build_revise({"job": "j-uncov", **st_uncov["next"]["params"]}, Path(tmp))
            self.assertIn("--change", argv)
            self.assertIn("R-2", argv[argv.index("--change") + 1])

    def test_retry_verification_resumes_at_review_without_rebuilding(self):
        from orchestrator.scripts import worker_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / ".orchestrator" / "output"
            job_dir = root / ".orchestrator" / "jobs"
            job_dir.mkdir(parents=True)
            (out_dir / "j-ver").mkdir(parents=True)
            (out_dir / "j-ver" / "brief.md").write_text("# Brief\n", encoding="utf-8")
            jpath = job_dir / "j-ver.json"
            jpath.write_text(json.dumps({
                "job_id": "j-ver",
                "title": "Quick fix",
                "type": "quick-fix",
                "status": "human-needed",
                "branch": "job/j-ver",
                "base_branch": "main",
                "reviewer": "gpt-5.5",
                "completed_task_indices": [0],
                "plan": {"tasks": [{"title": "T1", "description": "D", "acceptance_criteria": ["AC1"]}]},
                "review_outcome": {"verdict": "approve", "missing_evidence": True, "unverified_criteria": ["Omitted criterion: AC-1: AC1"]},
                "review_retry_attempts": 1,
                "last_error": "Verification incomplete: acceptance criteria lack evidence; retry verification without changing code.",
            }), encoding="utf-8")

            shell_cmds = []

            def fake_run_shell(cmd, **kwargs):
                shell_cmds.append(cmd)
                if "review_ready.py" in cmd:
                    saved = json.loads(jpath.read_text(encoding="utf-8"))
                    saved["review_outcome"] = {"verdict": "approve", "met_criteria": ["[AC-1] AC1: MET (verified)"], "needs_changes": False}
                    jpath.write_text(json.dumps(saved), encoding="utf-8")
                return unittest.mock.MagicMock(returncode=0, stdout="", stderr="")

            with unittest.mock.patch.object(worker_run, "ROOT", root), \
                 unittest.mock.patch.object(worker_run, "OUTPUT_DIR", out_dir), \
                 unittest.mock.patch.object(worker_run, "StatusBar", return_value=unittest.mock.MagicMock()), \
                 unittest.mock.patch.object(worker_run, "require_build_space"), \
                 unittest.mock.patch.object(worker_run, "missing_build_tool_blocker", return_value=None), \
                 unittest.mock.patch.object(worker_run, "other_job_in_folder", return_value=None), \
                 unittest.mock.patch.object(worker_run, "prepare_git_branch", return_value=("job/j-ver", "main")), \
                 unittest.mock.patch.object(worker_run, "already_verified", return_value=True), \
                 unittest.mock.patch.object(worker_run, "run_build_and_tests", return_value=(True, True)) as mock_checks, \
                 unittest.mock.patch.object(worker_run, "get_repo_state", return_value={"modified": [], "untracked": []}), \
                 unittest.mock.patch.object(worker_run, "dirty_file_hashes", return_value={}), \
                 unittest.mock.patch.object(worker_run, "project_config_hash", return_value="h"), \
                 unittest.mock.patch.object(worker_run, "run_builder") as mock_builder, \
                 unittest.mock.patch.object(worker_run, "run_shell", side_effect=fake_run_shell), \
                 unittest.mock.patch.object(worker_run, "send_notifications"), \
                 unittest.mock.patch.object(worker_run, "update_issue_status"), \
                 unittest.mock.patch.object(worker_run, "gh_comment"), \
                 unittest.mock.patch.object(worker_run, "backup_push"):
                worker_run.execute_job(jpath, resume=True)

                final_job = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertTrue(any("review_ready.py" in c for c in shell_cmds))
                # Explicit verification of a feature with a missing completion record.
                # Neither the task loop nor YOLO should dispatch the outstanding task.
                feature = dict(final_job, type="feature-plan", approved=True, status="human-needed",
                               is_yolo=True, yolo=True, completed_task_indices=[], review_outcome={})
                jpath.write_text(json.dumps(feature), encoding="utf-8")
                shell_cmds.clear()
                with unittest.mock.patch.dict(worker_run.os.environ, {worker_run.VERIFY_ONLY_ENV: "1"}):
                    worker_run.execute_job(jpath, resume=True)
                mock_builder.assert_not_called()
                mock_checks.assert_not_called()
                self.assertTrue(any("review_ready.py" in c for c in shell_cmds))
                self.assertEqual(json.loads(jpath.read_text())["completed_task_indices"], [])

            self.assertEqual(final_job["status"], "review-needed")
            self.assertEqual(final_job["review_outcome"]["verdict"], "approve")

            # When code/config changed (already_verified=False), checks must re-run without rebuilding
            jpath.write_text(json.dumps({
                "job_id": "j-ver", "title": "Quick fix", "type": "quick-fix", "status": "human-needed",
                "branch": "job/j-ver", "base_branch": "main", "reviewer": "gpt-5.5", "completed_task_indices": [0],
                "plan": {"tasks": [{"title": "T1", "description": "D", "acceptance_criteria": ["AC1"]}]},
                "review_outcome": {"verdict": "approve", "missing_evidence": True},
            }), encoding="utf-8")
            with unittest.mock.patch.object(worker_run, "ROOT", root), \
                 unittest.mock.patch.object(worker_run, "OUTPUT_DIR", out_dir), \
                 unittest.mock.patch.object(worker_run, "StatusBar", return_value=unittest.mock.MagicMock()), \
                 unittest.mock.patch.object(worker_run, "require_build_space"), \
                 unittest.mock.patch.object(worker_run, "missing_build_tool_blocker", return_value=None), \
                 unittest.mock.patch.object(worker_run, "other_job_in_folder", return_value=None), \
                 unittest.mock.patch.object(worker_run, "prepare_git_branch", return_value=("job/j-ver", "main")), \
                 unittest.mock.patch.object(worker_run, "already_verified", return_value=False), \
                 unittest.mock.patch.object(worker_run, "run_build_and_tests", return_value=(True, True)) as mock_checks_stale, \
                 unittest.mock.patch.object(worker_run, "get_repo_state", return_value={"modified": [], "untracked": []}), \
                 unittest.mock.patch.object(worker_run, "dirty_file_hashes", return_value={}), \
                 unittest.mock.patch.object(worker_run, "project_config_hash", return_value="h"), \
                 unittest.mock.patch.object(worker_run, "run_builder") as mock_builder_stale, \
                 unittest.mock.patch.object(worker_run, "run_shell", side_effect=fake_run_shell), \
                 unittest.mock.patch.object(worker_run, "send_notifications"), \
                 unittest.mock.patch.object(worker_run, "update_issue_status"), \
                 unittest.mock.patch.object(worker_run, "gh_comment"), \
                 unittest.mock.patch.object(worker_run, "backup_push"):
                worker_run.execute_job(jpath, resume=True)

            mock_builder_stale.assert_not_called()
            mock_checks_stale.assert_called_once()

    def test_auth_fallback_and_part_evidence_by_id(self):
        from orchestrator import job_parts
        from orchestrator.scripts import llm

        # Expanded auth fallback must respect avoid_family and free_only
        with unittest.mock.patch("orchestrator.project_setup.models_ready_here", return_value=["claude-opus-4-8", "gpt-5.5", "gemini-3.1-pro-preview"]), \
             unittest.mock.patch.object(llm, "get_prioritized_models", side_effect=lambda **kw: list(kw.get("allowed_models") or [])), \
             unittest.mock.patch.object(llm, "model_usable", return_value=True):
            picked = llm._auth_fallback_models(
                "reviewer", set(), set(), "claude-opus-4-8",
                avoid_family="claude",
            )
        self.assertEqual(picked[0], "gpt-5.5")

        # job_parts._review_evidence validates expected AC-N IDs rather than count
        ok, why = job_parts._review_evidence({
            "spec": {"acceptance_criteria": [{"id": "AC-1", "text": "First"}, {"id": "AC-2", "text": "Second"}]},
            "review_outcome": {"verdict": "approve", "met_criteria": ["[AC-1] First: MET (a)", "[AC-1] First: MET (b)"]},
        })
        self.assertFalse(ok)
        self.assertIn("AC-2", why)

    def test_event_triggered_supervision_prolonged_scope_and_objective(self):
        from orchestrator import task_growth
        from orchestrator.scripts import worker_run

        # 1. Prolonged work without progress & repeated unsuccessful iterations trigger stagnation
        stagnant_job = {"job_id": "j-stag", "iteration": 3}
        res = task_growth.check_stagnation(stagnant_job, build_ok=False, test_ok=False, elapsed_seconds=950)
        self.assertIsNotNone(res)
        self.assertTrue(any("prolonged work" in r for r in res["reasons"]))
        self.assertTrue(any("fix iterations" in r for r in res["reasons"]))

        # 2. Scope expansion across unplanned files/lines is detected
        exp = task_growth.check_scope_expansion(
            {"plan": {"likely_files": ["src/app.py"]}},
            [
                {"path": "src/a.py", "added": 500, "deleted": 0, "status": "M"},
                {"path": "src/b.py", "added": 500, "deleted": 0, "status": "A"},
                {"path": "src/c.py", "added": 100, "deleted": 0, "status": "A"},
                {"path": "src/d.py", "added": 100, "deleted": 0, "status": "A"},
            ],
        )
        self.assertIsNotNone(exp)
        self.assertTrue(any("files the plan didn't mention" in r for r in exp["reasons"]))

        # 3. architect_for includes original objective (spec.intent) and [AC-N] criteria
        captured_prompts = []

        def fake_run_llm(model, prompt, **kwargs):
            captured_prompts.append(prompt)
            return ('{"decide": false, "answer": "", "why": "Changes drifted from original objective."}', model, "s-1")

        obj_job = {
            "job_id": "j-obj",
            "title": "Add spawn bounds",
            "builder": "claude-opus-4-8",
            "spec": {"intent": "Clamp NPC spawns to zone bounds", "acceptance_criteria": [{"id": "AC-1", "text": "Spawns stay in zone"}]},
            "plan": {"summary": "Clamp spawns"},
        }
        with unittest.mock.patch("model_router.get_prioritized_models", return_value=["gpt-5.5"]), \
             unittest.mock.patch("llm.run_llm", side_effect=fake_run_llm):
            decision = worker_run.supervise_event(obj_job, "scope_expansion", exp["reasons"], "Is this in scope?")
        self.assertFalse(decision["decide"])
        self.assertIn("Clamp NPC spawns to zone bounds", captured_prompts[0])
        self.assertIn("[AC-1] Spawns stay in zone", captured_prompts[0])
        self.assertEqual(obj_job["supervision_events"][-1]["trigger"], "scope_expansion")
        self.assertEqual(obj_job["supervision_events"][-1]["decision"], "stop")

    def test_archiving_parent_archives_all_children(self):
        from orchestrator.web import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jdir = root / ".orchestrator" / "jobs"
            jdir.mkdir(parents=True)
            (jdir / "parent-1.json").write_text(json.dumps({"job_id": "parent-1", "title": "Parent", "status": "planned"}), encoding="utf-8")
            (jdir / "story-2.json").write_text(json.dumps({"job_id": "story-2", "title": "story-2", "status": "backlog", "parent_job_id": "parent-1"}), encoding="utf-8")
            (jdir / "story-3.json").write_text(json.dumps({"job_id": "story-3", "title": "story-3", "status": "backlog", "deferred_from": "parent-1"}), encoding="utf-8")

            archived = server.archive_jobs(root, ["parent-1"], running=set())
            self.assertEqual(set(archived), {"parent-1", "story-2", "story-3"})
            self.assertFalse((jdir / "story-2.json").exists())
            self.assertFalse((jdir / "story-3.json").exists())
            self.assertTrue((jdir / "archive" / "story-2.json").is_file())
            self.assertTrue((jdir / "archive" / "story-3.json").is_file())

    def test_missing_parts_resolution_replacement_and_reconciliation(self):
        from orchestrator import job_lineage, job_parts, job_sync, living_spec, private_files

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            rt = repo / ".orchestrator"
            jdir = rt / "jobs"
            jdir.mkdir(parents=True)

            # 1. Simulated crashes during replacement preserve lineage, requirements, and idempotency
            waiting_id = "20261206-120000-slice-spawn-gate"
            (jdir / f"{waiting_id}.json").write_text(json.dumps({
                "job_id": waiting_id, "status": "backlog", "parent_job_id": "parent-1",
                "part_key": "parent-1:story-2", "depends_on": ["parent-1"],
                "story": {"id": "story-2", "title": "Spawn gate", "covers": ["R-2"]},
            }), encoding="utf-8")

            # 1a. Crash while writing replacement: waiting record stays intact on disk
            planned_fail = {"job_id": "20261206-120100-feature-2", "status": "planned", "title": "Spawn gate"}
            with unittest.mock.patch.object(private_files, "write_json", side_effect=OSError("disk crash before unlink")):
                with self.assertRaises(OSError):
                    living_spec.replace_waiting_job(rt, waiting_id, planned_fail)
            self.assertTrue((jdir / f"{waiting_id}.json").is_file())
            self.assertEqual(job_lineage.finder(rt)(waiting_id)["status"], "backlog")

            # 1b. Crash after persisting replacement but before unlinking waiting record: replacement wins & retry converges
            planned = {"job_id": "20261206-120100-feature-2", "status": "planned", "title": "Spawn gate"}
            orig_unlink = Path.unlink

            def crash_unlink(self_path, *a, **kw):
                if self_path.name == f"{waiting_id}.json":
                    raise OSError("crash during unlink")
                return orig_unlink(self_path, *a, **kw)

            with unittest.mock.patch.object(Path, "unlink", crash_unlink):
                with self.assertRaises(OSError):
                    living_spec.replace_waiting_job(rt, waiting_id, planned)
            # Both files exist after crash, yet finder resolves waiting_id to the new planned job with full lineage
            self.assertTrue((jdir / f"{waiting_id}.json").is_file())
            self.assertTrue((jdir / "20261206-120100-feature-2.json").is_file())
            mid_crash_resolved = job_lineage.finder(rt)(waiting_id)
            self.assertEqual(mid_crash_resolved["job_id"], "20261206-120100-feature-2")
            self.assertEqual(mid_crash_resolved["depends_on"], ["parent-1"])
            self.assertEqual(mid_crash_resolved["story"]["covers"], ["R-2"])
            # Retry finishes cleanup and a subsequent retry remains idempotent
            self.assertTrue(living_spec.replace_waiting_job(rt, waiting_id, {"job_id": "20261206-120100-feature-2", "status": "planned", "title": "Spawn gate"}))
            self.assertFalse((jdir / f"{waiting_id}.json").exists())
            self.assertTrue(living_spec.replace_waiting_job(rt, waiting_id, {"job_id": "20261206-120100-feature-2", "status": "planned", "title": "Spawn gate"}))
            self.assertEqual(job_lineage.finder(rt)(waiting_id)["part_key"], "parent-1:story-2")

            # 2. Multi-part recovery preserves dependency chains, execution order, and requirement ownership
            parent = {
                "job_id": "parent-2", "title": "World update", "status": "executing",
                "spec": {
                    "functional_requirements": [
                        {"id": "R-1", "text": "Textures"},
                        {"id": "R-2", "text": "NPC spawns"},
                        {"id": "R-3", "text": "Patrol routes"},
                    ],
                    "ready_story": {"id": "story-1", "title": "Textures", "covers": ["R-1"]},
                    "stories": [
                        {"id": "story-1", "title": "Textures", "covers": ["R-1"]},
                        {"id": "story-2", "title": "NPC spawns", "summary": "Add NPC spawns", "covers": ["R-2"], "depends_on": ["story-1"]},
                        {"id": "story-3", "title": "Patrol routes", "summary": "Add patrols", "covers": ["R-3"], "depends_on": ["story-2"]},
                    ],
                },
            }
            created_chain = living_spec.create_deferred_backlog_jobs(rt, parent)
            (jdir / "parent-2.json").write_text(json.dumps(parent), encoding="utf-8")
            self.assertEqual(len(created_chain), 2)
            p2_id, p3_id = created_chain
            # Delete both deferred child files to simulate lost local records, then recover
            (jdir / f"{p2_id}.json").unlink()
            (jdir / f"{p3_id}.json").unlink()
            reconciled = living_spec.reconcile_missing_parts(rt, parent)
            self.assertEqual(reconciled, [p2_id, p3_id])
            rec_p2 = json.loads((jdir / f"{p2_id}.json").read_text(encoding="utf-8"))
            rec_p3 = json.loads((jdir / f"{p3_id}.json").read_text(encoding="utf-8"))
            self.assertEqual(rec_p2["depends_on"], ["parent-2"])
            self.assertEqual(rec_p3["depends_on"], [p2_id])
            out_rec = job_parts.outcome(parent, job_lineage.finder(rt))
            self.assertEqual([r["state"] for r in out_rec["parts"]], ["building", "waiting", "waiting"])
            self.assertEqual({f["id"]: f["owner"] for f in job_parts.fulfilment(parent, job_lineage.finder(rt))}, {"R-1": 1, "R-2": 2, "R-3": 3})

            # 3. Unified finder reconstructs real job_sync.local_entries payload (nested extra + record + replaces)
            (repo / ".git").mkdir()
            real_entries = job_sync.local_entries(repo, "remote-mac")
            synced_bytes = {f"jobs/{jid}.json": json.dumps(ent).encode("utf-8") for jid, ent in real_entries.items()}
            # Remove local replacement file so finder must reconstruct it from the real synced entry
            (jdir / "20261206-120100-feature-2.json").unlink()
            with unittest.mock.patch("orchestrator.state_ref.sharing", return_value=True), \
                 unittest.mock.patch("orchestrator.state_ref.fetched", return_value="deadbeef"), \
                 unittest.mock.patch("orchestrator.state_ref.files", return_value=list(synced_bytes.keys())), \
                 unittest.mock.patch("orchestrator.state_ref.read", side_effect=lambda _r, _h, p: synced_bytes.get(p)):
                lookup = job_lineage.finder(rt)
                found_synced = lookup(waiting_id)
            self.assertIsNotNone(found_synced)
            self.assertEqual(found_synced["job_id"], "20261206-120100-feature-2")
            self.assertEqual(found_synced["parent_job_id"], "parent-1")
            self.assertEqual(found_synced["depends_on"], ["parent-1"])
            self.assertEqual(found_synced["story"]["covers"], ["R-2"])
            self.assertEqual(found_synced["part_key"], "parent-1:story-2")

            # 4. Unrecoverable missing part keeps human-readable title (without substring slug collision) and blocks completion
            parent_unrec = {
                "job_id": "parent-3", "title": "World update", "status": "completed",
                "deferred_job_ids": ["20261206-120500-slice-npc-spawns-validation"],
                "spec": {
                    "ready_story": {"id": "story-1", "title": "Textures", "covers": ["R-1"]},
                    "stories": [
                        {"id": "story-1", "title": "Textures", "covers": ["R-1"]},
                        {"id": "story-2", "title": "NPC spawns", "summary": "Add NPC spawns", "covers": ["R-2"]},
                        {"id": "story-3", "title": "NPC spawns validation", "summary": "Validate spawns", "covers": ["R-2"]},
                    ],
                },
            }
            out = job_parts.outcome(parent_unrec, lambda _id: None)
            self.assertFalse(out["complete"])
            self.assertEqual(out["parts"][0]["state"], "missing")
            self.assertEqual(out["parts"][0]["title"], "NPC spawns validation")

            # 5. Unrelated parent's backlog job does not suppress part creation; missing dependency blocks execution
            (jdir / "unrelated-backlog.json").write_text(json.dumps({
                "job_id": "unrelated-backlog", "title": "Shared slice title", "status": "backlog", "parent_job_id": "other-parent",
            }), encoding="utf-8")
            parent_dep = {
                "job_id": "parent-4", "title": "Main", "status": "planned",
                "spec": {
                    "ready_story": {"id": "s-1", "title": "Base"},
                    "stories": [
                        {"id": "s-1", "title": "Base"},
                        {"id": "s-2", "title": "Shared slice title", "depends_on": ["nonexistent-story"]},
                    ],
                },
            }
            made_ids = living_spec.create_deferred_backlog_jobs(rt, parent_dep)
            self.assertEqual(len(made_ids), 1)
            made_doc = json.loads((jdir / f"{made_ids[0]}.json").read_text(encoding="utf-8"))
            self.assertEqual(made_doc["depends_on"], ["unresolved-nonexistent-story"])
            out_dep = job_parts.outcome(parent_dep, job_lineage.finder(rt))
            self.assertEqual(out_dep["parts"][1]["state"], "blocked")

    def test_p0_persistence_sync_truncation_freshness_sharing_and_ownership(self):
        import subprocess
        import sys
        import threading
        from orchestrator import job_parts, job_sync, private_files, state_ref
        from orchestrator.scripts import final_check

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Concurrent update_json preserves every mutation atomically
            target = root / "concurrent.json"
            private_files.write_json(target, {"count": 0, "tags": []})
            threads = [
                threading.Thread(target=lambda idx=i: private_files.update_json(
                    target, lambda d: {**d, "count": int(d.get("count", 0)) + 1, "tags": [*(d.get("tags") or []), f"t-{idx}"]}
                ))
                for i in range(12)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            saved = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(saved["count"], 12)
            self.assertEqual(len(saved["tags"]), 12)

            # 2. job_sync preserves >50 authoritative acceptance criteria without silent truncation
            jdir = root / ".orchestrator" / "jobs"
            jdir.mkdir(parents=True)
            criteria_65 = [{"id": f"AC-{i}", "text": f"Criterion {i}"} for i in range(1, 66)]
            (jdir / "j-large.json").write_text(json.dumps({
                "job_id": "j-large", "title": "Large Spec", "status": "planned",
                "spec": {"acceptance_criteria": criteria_65},
            }), encoding="utf-8")
            entries = job_sync.local_entries(root, "mac-1")
            self.assertEqual(len(entries["j-large"]["extra"]["spec"]["acceptance_criteria"]), 65)

            # 3. Newer part completion invalidates prior final verification in outcome()
            p_job = {
                "job_id": "p-main", "status": "completed", "completed_at": 100.0,
                "story": {"id": "s1", "title": "Part 1", "covers": ["R-1"]},
                "review_outcome": {"verdict": "approve", "met_criteria": ["[AC-1] ok"]},
                "deferred_job_ids": ["p-2"],
                "spec": {"functional_requirements": [{"id": "R-1", "text": "One"}]},
            }
            p_job["outcome_verification"] = {"result": "passed", "at": 150.0, "requirements": job_parts.fingerprint(p_job)}
            child_newer = {"job_id": "p-2", "title": "Part 2", "status": "completed", "completed_at": 200.0, "review_outcome": {"verdict": "approve"}}
            out_stale = job_parts.outcome(p_job, lambda jid: child_newer if jid == "p-2" else None, now=250.0)
            self.assertEqual(out_stale["verification"]["state"], "stale")
            self.assertFalse(out_stale["complete"])

            # 4. final_check.review_failures checks distinct expected IDs rather than count alone
            failures = final_check.review_failures(
                {"verdict": "approve", "met_criteria": ["[AC-1] met once", "[AC-1] met twice"]},
                ["First", "Second"],
                expected_ids=["AC-1", "AC-2"],
            )
            self.assertTrue(any("AC-2" in f for f in failures))

            # 5. state_ref fails closed when repo visibility is unknown (unsupported host or unauthenticated gh)
            repo = root / "net-repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "remote", "add", "origin", "https://gitlab.com/example/private-or-public.git"], cwd=repo, check=True)
            self.assertIsNone(state_ref.is_public(repo))
            self.assertFalse(state_ref.sharing(repo))
            self.assertEqual(state_ref.status(repo)["state"], "ask")

            # 6. ControlPlane primary acquisition is transactional so concurrent callers agree on one winner
            cp_dir = str(Path(__file__).resolve().parents[1] / "cloud" / "functions")
            if cp_dir not in sys.path:
                sys.path.insert(0, cp_dir)
            import control_plane as cp
            store = cp.MemoryStore()
            plane = cp.ControlPlane(store, now=lambda: 1_000_000.0)
            verify = lambda _t: {"uid": "u-1", "email": "alice@example.com", "email_verified": True}
            auths = {}
            for name in ("Mac 1", "Mac 2"):
                _, started = plane.handle("POST", "/cp/pair/start", {}, {"name": name, "os": "macOS 26", "version": "0.1.0"}, verify)
                plane.handle("POST", "/cp/pair/claim", {"authorization": "Bearer tok"}, {"code": started["code"]}, verify)
                _, polled = plane.handle("POST", "/cp/pair/poll", {}, {"code": started["code"], "poll_secret": started["poll_secret"]}, verify)
                auths[polled["machine_id"]] = f"Machine {polled['machine_id']}:{polled['machine_secret']}"
            results = []
            lock = threading.Lock()

            def ask_primary(mid: str) -> None:
                res = plane.primary(auths[mid], {"project": "github.com/alice/app"})
                with lock:
                    results.append((mid, res["you"], res["primary"]["machine_id"]))

            mids = list(auths.keys())
            t1 = threading.Thread(target=ask_primary, args=(mids[0],))
            t2 = threading.Thread(target=ask_primary, args=(mids[1],))
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            winners = [mid for mid, you, _ in results if you]
            self.assertEqual(len(winners), 1)
            self.assertEqual({p for _, _, p in results}, {winners[0]})
            self.assertTrue(all(isinstance(res_epoch, int) for res_epoch in [plane.primary(auths[mids[0]], {"project": "github.com/alice/app"})["epoch"]]))

    def test_production_job_writers_do_not_lose_concurrent_updates_and_fence_ownership(self):
        import threading
        from orchestrator import private_files
        from orchestrator.scripts import worker_run
        from orchestrator.web import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jdir = root / ".orchestrator" / "jobs"
            jdir.mkdir(parents=True)
            path = jdir / "j-race.json"
            path.write_text(json.dumps({"job_id": "j-race", "status": "executing", "owner_epoch": 1, "yolo": False, "is_yolo": False,
                                        "title": "Race"}), encoding="utf-8")

            # 1. Worker saves an older in-memory copy while the web UI concurrently flips YOLO and records outcome fields:
            #    the externally-owned fields win and nothing is lost.
            stale = json.loads(path.read_text(encoding="utf-8"))
            stale["status"] = "review-needed"
            server.update_job_file(path, lambda cur: {**cur, "yolo": True, "is_yolo": True, "parts_set_aside": {"p9": {"reason": "x"}}})
            worker_run.write_json(path, stale)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["status"], "review-needed")
            self.assertTrue(merged["yolo"] and merged["is_yolo"])
            self.assertEqual(merged["parts_set_aside"], {"p9": {"reason": "x"}})

            # 2. Many concurrent production-path writers (UI helper + worker writer) never lose each other's keys
            errors: list[BaseException] = []

            def ui_writer(i: int) -> None:
                try:
                    server.update_job_file(path, lambda cur, i=i: {**cur, f"ui_{i}": i})
                except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
                    errors.append(exc)

            def worker_writer(i: int) -> None:
                try:
                    private_files.update_json(path, lambda cur, i=i: {**cur, f"worker_{i}": i})
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=ui_writer, args=(i,)) for i in range(8)] + \
                      [threading.Thread(target=worker_writer, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            final = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(final.get(f"ui_{i}") == i and final.get(f"worker_{i}") == i for i in range(8)))

            # 3. Ownership fence: once the job moved to another computer (and its epoch advanced), the old worker cannot save
            stale_worker_copy = json.loads(path.read_text(encoding="utf-8"))
            with unittest.mock.patch.object(server, "resolve_job_path", return_value=path):
                self.assertTrue(server.mark_job_moved(root, "j-race", "other-mac", min_epoch=5))
            moved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((moved["moved_to"], moved["owner_epoch"]), ("other-mac", 5))
            with self.assertRaises(worker_run.OwnershipTransferredError):
                worker_run.write_json(path, {**stale_worker_copy, "status": "completed"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["status"], moved["status"])

    def test_attaching_a_log_preserves_job_updates_during_upload(self):
        from orchestrator import private_files
        from orchestrator.web import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = server.jobs_dir(root) / "race.json"
            private_files.write_json(path, {"job_id": "race", "status": "planned"})
            original_save = server.save_upload

            def save_and_update(*args, **kwargs):
                private_files.update_json(path, lambda job: {**job, "status": "review-needed",
                                                               "reference_artifacts": [{"url": "https://example.com"}]})
                return original_save(*args, **kwargs)

            with unittest.mock.patch.object(server, "save_upload", side_effect=save_and_update):
                server.change_references(root, "race", {"text": "intermittent failure"})

            record = json.loads(path.read_text())
            self.assertEqual(record["status"], "review-needed")
            self.assertEqual(len(record["reference_artifacts"]), 2)

    def test_late_attachment_does_not_recreate_an_archived_job(self):
        from http import HTTPStatus

        from orchestrator import private_files
        from orchestrator.web import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = server.jobs_dir(root) / "race.json"
            private_files.write_json(path, {"job_id": "race", "status": "planned"})
            original_save = server.save_upload

            def archive_then_save(*args, **kwargs):
                self.assertEqual(server.archive_jobs(root, ["race"], set()), ["race"])
                return original_save(*args, **kwargs)

            with unittest.mock.patch.object(server, "save_upload", side_effect=archive_then_save):
                with self.assertRaises(server.UIError) as error:
                    server.change_references(root, "race", {"text": "intermittent failure"})

            self.assertEqual(error.exception.status, HTTPStatus.NOT_FOUND)
            self.assertFalse(path.exists())
            server.restore_archived_job(root, "race")
            record = json.loads(path.read_text())
            self.assertEqual(record["status"], "planned")
            self.assertNotIn("reference_artifacts", record)

    def test_ambiguous_or_stale_part_recovery_never_guesses_and_replacement_never_regresses(self):
        from orchestrator import job_lineage, living_spec

        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / ".orchestrator"
            jdir = rt / "jobs"
            jdir.mkdir(parents=True)
            # Ambiguous: two stories share the same title slug and the missing id carries no unique story identity
            parent = {
                "job_id": "pa", "title": "P", "status": "executing", "split_parts": False,
                "deferred_job_ids": ["20261206-000000-slice-dup"],
                "spec": {
                    "ready_story": {"id": "s-1", "title": "Base"},
                    "stories": [{"id": "s-1", "title": "Base"}, {"id": "s-2", "title": "Dup"}, {"id": "s-3", "title": "Dup"}],
                },
            }
            living_spec.reconcile_missing_parts(rt, parent)
            self.assertFalse((jdir / "20261206-000000-slice-dup.json").exists())   # ambiguous: nothing is recreated

            # Stable identity: IDs derive from parent + story id, so recreation is deterministic and repeatable
            made = living_spec.create_deferred_backlog_jobs(rt, {**parent, "deferred_job_ids": []})
            self.assertEqual(len(made), 1)   # same-title stories are the same work: one slice, never two
            self.assertTrue(all(m.startswith("pa-slice-") for m in made))
            again = living_spec.create_deferred_backlog_jobs(rt, {**parent, "deferred_job_ids": list(made)})
            self.assertEqual(again, made)

            # Replacement retry cannot overwrite an already-progressed replacement with older data
            waiting_id = made[0]
            progressed = {"job_id": "pa-feature-1", "status": "executing", "replaces": waiting_id, "completed_task_indices": [0],
                          "parent_job_id": "pa", "title": "Dup"}
            (jdir / "pa-feature-1.json").write_text(json.dumps(progressed), encoding="utf-8")
            self.assertTrue(living_spec.replace_waiting_job(rt, waiting_id, {"job_id": "pa-feature-1", "status": "planned", "title": "Dup"}))
            kept = json.loads((jdir / "pa-feature-1.json").read_text(encoding="utf-8"))
            self.assertEqual((kept["status"], kept["completed_task_indices"]), ("executing", [0]))
            self.assertEqual(job_lineage.finder(rt)(waiting_id)["job_id"], "pa-feature-1")

    def test_full_job_sync_round_trip_is_lossless_and_ssh_remotes_and_missing_ids_fail_closed(self):
        import subprocess
        from orchestrator import job_sync, state_ref
        from orchestrator.scripts import final_check

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jdir = root / ".orchestrator" / "jobs"
            jdir.mkdir(parents=True)
            original = {
                "job_id": "j-full", "title": "Full", "status": "planned", "type": "feature-plan",
                "raw_input": "R" * 40_000, "description": "D" * 20_000, "prompt": "P" * 20_000,
                "plan": {"summary": "S", "tasks": [{"title": f"T{i}", "description": "x" * 6_000, "acceptance_criteria": [f"c{i}"]} for i in range(60)]},
                "spec": {"acceptance_criteria": [{"id": f"AC-{i}", "text": f"Criterion {i}"} for i in range(1, 80)]},
                "story": {"id": "story-2", "covers": ["R-2"]}, "depends_on": ["parent"], "part_key": "parent:story-2",
                "deferred_job_ids": [f"child-{i}" for i in range(75)],
            }
            (jdir / "j-full.json").write_text(json.dumps(original), encoding="utf-8")
            entry = job_sync.local_entries(root, "mac")["j-full"]
            (root / ".git").mkdir()
            payload = json.dumps(entry).encode("utf-8")
            with unittest.mock.patch("orchestrator.state_ref.sharing", return_value=True), \
                 unittest.mock.patch("orchestrator.state_ref.fetched", return_value="deadbeef"), \
                 unittest.mock.patch("orchestrator.state_ref.read", side_effect=lambda _r, _h, p: payload if p == "jobs/j-full.json" else None):
                rebuilt = job_sync.shared_job_record(root, "j-full")
            for key in ("raw_input", "description", "prompt", "story", "depends_on", "part_key", "deferred_job_ids", "spec"):
                self.assertEqual(rebuilt[key], original[key], key)
            self.assertEqual(len(rebuilt["plan"]["tasks"]), 60)
            self.assertEqual(rebuilt["plan"]["tasks"][59]["description"], "x" * 6_000)

            # SSH-style host:path remotes are not local filesystem paths
            self.assertFalse(state_ref._is_local_remote("gitlab.example.com:team/shop.git"))
            self.assertFalse(state_ref._is_local_remote("git@gitlab.example.com:team/shop.git"))
            self.assertTrue(state_ref._is_local_remote("file:///tmp/remote.git"))
            self.assertTrue(state_ref._is_local_remote("/tmp/remote.git"))

            # Expected IDs absent from the review output entirely: verification is incomplete, never counted
            failures = final_check.review_failures(
                {"verdict": "approve", "met_criteria": ["Criterion one: Met (x)", "Criterion two: Met (y)"]},
                ["Criterion one", "Criterion two"], expected_ids=["AC-1", "AC-2"])
            self.assertTrue(any("AC-1" in f and "AC-2" in f for f in failures))


class ReviewSectionsAndMergeTests(unittest.TestCase):
    def _file_diff(self, path, body_len=60):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n+" + ("x" * body_len) + "\n"

    def test_sections_splits_whole_files_and_records_oversized_or_overflow_as_unreviewed(self):
        small1 = self._file_diff("a.py", 40)
        small2 = self._file_diff("b.py", 40)
        huge = self._file_diff("huge.py", 300)
        extra = self._file_diff("extra.py", 40)

        # Single small diff: 1 section, nothing unreviewed
        secs, unrev = review_ready.sections(small1, limit=500, most=2)
        self.assertEqual((len(secs), unrev), (1, []))

        # Multi-file diff exceeding limit and most=2: huge.py (oversized) and extra.py (past most=2) are recorded
        diff = small1 + small2 + huge + extra
        secs, unrev = review_ready.sections(diff, limit=180, most=2)
        self.assertEqual(len(secs), 2)
        self.assertTrue(all(len(section) <= 180 for section in secs))
        single, missing = review_ready.sections(huge, limit=180)
        self.assertEqual(missing, ["huge.py"])
        self.assertEqual(len(single[0]), 180)
        self.assertIn("huge.py", unrev)
        self.assertIn("extra.py", unrev)
        self.assertNotIn("a.py", unrev)

    def test_sections_compacts_generated_lockfiles_without_marking_them_unreviewed(self):
        real = self._file_diff("index.html", 40)
        lock = self._file_diff("package-lock.json", 50000)
        secs, unrev = review_ready.sections(real + lock, limit=500, most=2)
        self.assertEqual(len(secs), 1)
        self.assertEqual(unrev, [])
        self.assertIn("diff --git a/index.html b/index.html", secs[0])
        self.assertIn("package-lock.json", secs[0])
        self.assertIn("omitted from review diff (+1/-0 lines)", secs[0])
        self.assertLess(len(secs[0]), 400)

    def test_merge_reviews_combines_findings_criteria_and_picks_worst_verdict(self):
        r1 = (
            "## Blockers\nNone\n"
            "## Architectural problems\n- Coupling in a.py\n"
            "## Acceptance criteria\n"
            "- [AC-1] Auth works: **Met** (verified in a.py)\n"
            "- [AC-2] Cache clears: **Can't tell** (not in this section)\n"
            "## Verdict\nApprove with changes\n"
        )
        r2 = (
            "## Blockers\n- Missing null check in b.py\n"
            "## Architectural problems\nNone\n"
            "## Acceptance criteria\n"
            "- [AC-1] Auth works: **Unverified** (not in this section)\n"
            "- [AC-2] Cache clears: **Met** (verified in b.py)\n"
            "## Verdict\nApprove\n"
        )
        merged = review_ready.merge_reviews([r1, r2], expected=[
            {"id": "AC-1", "text": "Auth works"},
            {"id": "AC-2", "text": "Cache clears"},
        ])
        self.assertIn("- Missing null check in b.py (section 2)", merged)
        self.assertIn("- Coupling in a.py (section 1)", merged)
        self.assertNotIn("Can't tell", merged)
        self.assertNotIn("Unverified", merged)
        outcome = review_ready.parse_review_outcome(merged, expected_criteria=[
            {"id": "AC-1", "text": "Auth works"},
            {"id": "AC-2", "text": "Cache clears"},
        ])
        self.assertTrue(outcome["needs_changes"])
        self.assertEqual(outcome["verdict"], "approve_with_changes")

    def test_unreviewed_files_set_missing_evidence_and_fail_part_evidence(self):
        from orchestrator import job_parts
        part = {
            "job_id": "p1",
            "status": "completed",
            "story": {"acceptance_criteria": ["Works"]},
            "review_outcome": {
                "verdict": "approve",
                "needs_changes": False,
                "met_criteria": ["- Works: **Met**"],
                "unreviewed_files": ["huge.py"],
                "missing_evidence": True,
            },
        }
        ok, why = job_parts._review_evidence(part)
        self.assertFalse(ok)
        self.assertIn("evidence", why.lower())


if __name__ == "__main__":
    unittest.main()
