from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from tests import tool_stubs

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PACKAGE_ROOT / "orchestrator" / "scripts"

# Add current dir to sys.path so we can import orchestrator and common
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# What the Senior Architect was asked, in tests whose fake model answers it separately from the planner
VERIFIER_PROMPTS: list[str] = []

class E2EWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        tool_stubs.install(self, "claude", "codex")  # planning needs a model this computer can run
        # Create a temporary project root
        self.test_dir = tempfile.TemporaryDirectory(prefix="orchestrator-e2e-")
        self.root = Path(self.test_dir.name)
        self.state_dir = tempfile.TemporaryDirectory(prefix="orchestrator-user-state-")
        self.old_env = os.environ.copy()
        os.environ["ORCHESTRATOR_USER_STATE_DIR"] = self.state_dir.name
        
        # Set environment variables BEFORE any orchestrator modules are imported or used
        os.environ["ORCHESTRATOR_PROJECT_ROOT"] = str(self.root)
        os.environ["ORCHESTRATOR_RUNTIME_DIR"] = ".orchestrator"
        os.environ["ORCHESTRATOR_USER_STATE_DIR"] = self.state_dir.name

        # Mock a git repo
        subprocess.run(["git", "init"], cwd=str(self.root), capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(self.root))
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(self.root))
        (self.root / "README.md").write_text("# Test Project")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.root))
        self.old_modules = dict(sys.modules)
        for mod_name in list(sys.modules.keys()):
            if mod_name.startswith("orchestrator") or mod_name in ["common", "new_job", "probe_machine", "llm", "model_router", "model_registry"]:
                del sys.modules[mod_name]

        # Initialize orchestrator in this project
        from orchestrator import cli
        cli.main(["init", "--root", str(self.root), "--project-name", "TestProject", "--base-branch", "master"])
        # These tests cover the GitHub flow (issues are mocked); this throwaway repo has no GitHub origin to detect.
        config = self.root / ".orchestrator" / "project.json"
        config.write_text(json.dumps({**json.loads(config.read_text()), "code_host": "github"}))
        for mod_name in list(sys.modules.keys()):  # init loaded the config before that; read it again
            if mod_name.startswith("orchestrator") or mod_name in ["common", "new_job", "probe_machine", "llm", "model_router", "model_registry"]:
                del sys.modules[mod_name]
        
        # Mock some required files for new_job.py
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "build-test-commands.md").write_text("## iOS app build\n```bash\necho build\n```\n## iOS app tests\n```bash\necho test\n```")
        self.patcher_stdin_tty = patch("sys.stdin.isatty", return_value=False)
        self.patcher_stdin_tty.start()

    def tearDown(self) -> None:
        self.patcher_stdin_tty.stop()
        sys.modules.clear()
        sys.modules.update(self.old_modules)
        os.environ.clear()
        os.environ.update(self.old_env)
        self.state_dir.cleanup()
        self.test_dir.cleanup()

    @staticmethod
    def answer_architect(mock_llm):
        planner_reply = mock_llm.return_value
        mock_llm.side_effect = lambda *a, **k: (
            (json.dumps({"status": "approved", "comments": "The plan matches the request."}), "mock-verifier", "verifier-session")
            if k.get("role") == "verifier" else planner_reply
        )

    def make_job_paths(self, job_id):
        from orchestrator.scripts import common

        jobs_dir = self.root / ".orchestrator" / "jobs"
        output_dir = self.root / ".orchestrator" / "output" / job_id
        jobs_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        return common.JobPaths(
            job_file=jobs_dir / f"{job_id}.json",
            brief_file=output_dir / "brief.md",
            output_dir=output_dir
        )

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_new_job_branch_mode_mapping(self, mock_create_issue, mock_llm):
        """
        Tests that branch mode choice in dev_console.py is correctly mapped 
        when passed to new_job.py.
        """
        mock_create_issue.return_value = 123
        mock_llm.return_value = (json.dumps({
            "title": "E2E Test Job",
            "summary": "Summary",
            "assumptions": [],
            "constraints": [],
            "risks": [],
            "tasks": [{"title": "Task 1", "description": "Desc", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]
        }), "mock-model", "mock-session-id")

        args = ["feature", "--branch-mode", "manual", "--no-dispatch", "--yolo"]
        input_data = "E2E Test Job\nAC1\n\nConstraints\n\n"
        
        self.answer_architect(mock_llm)
        from orchestrator.scripts import new_job

        with patch("orchestrator.scripts.new_job.ROOT", self.root):
          with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
            with patch("sys.stdin", io.StringIO(input_data)):
                new_job.main(args)
        
        # Check the created job file
        jobs_dir = self.root / ".orchestrator" / "jobs"
        job_files = list(jobs_dir.glob("*.json"))
        self.assertEqual(len(job_files), 1)
        job_data = json.loads(job_files[0].read_text())
        self.assertEqual(job_data["branch_mode"], "manual")
        self.assertIsNone(job_data["branch"])
        mock_create_issue.assert_called_once()

    def run_yolo_with_reviews(self, reviews, extra_args=(), planner_fails_after=None, plan_override=None):
        """One YOLO feature plan whose architect gives `reviews` in turn. Returns (job, planner calls, verifier calls)."""
        plan = json.dumps(plan_override or {"title": "Record fix", "summary": "Fix the record", "assumptions": [], "constraints": [], "risks": [],
            "tasks": [{"title": "Task 1", "description": "Desc", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]})
        calls = {"planner": 0, "verifier": 0}

        def llm(*a, **k):
            if k.get("role") == "verifier":
                calls["verifier"] += 1
                return json.dumps(reviews[min(calls["verifier"], len(reviews)) - 1]), "mock-verifier", f"v{calls['verifier']}"
            calls["planner"] += 1
            if planner_fails_after is not None and calls["planner"] > planner_fails_after:
                raise RuntimeError("You have reached your free usage limit for today")
            return plan, "mock-model", f"p{calls['planner']}"

        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.run_llm", side_effect=llm), \
             patch("orchestrator.scripts.new_job.create_issue", return_value=126), \
             patch("orchestrator.scripts.new_job.ROOT", self.root), \
             patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths), \
             patch("sys.stdin", io.StringIO("")):
            new_job.main(["feature", "--summary", "fix the record", "--branch-mode", "manual", "--no-dispatch", "--yolo", *extra_args])
        job = json.loads(next((self.root / ".orchestrator" / "jobs").glob("*.json")).read_text())
        return job, calls["planner"], calls["verifier"]

    CONCERN = {"status": "concerns", "comments": "Acceptance criteria miss stale claims.",
               "findings": [{"id": "F-1", "kind": "technical_deficiency", "summary": "Task 1 acceptance criteria miss stale claims in the record."}]}

    def test_yolo_does_not_autorespond_to_a_material_planner_question(self):
        question = "Should the new page expose personal data?"
        job, _, reviews = self.run_yolo_with_reviews([{"status": "approved", "comments": "OK"}],
            plan_override={"title": "Record fix", "summary": "Fix the record", "clarification_needed": question,
                           "tasks": [{"title": "Record", "description": "Fix the record", "acceptance_criteria": ["AC"]}]})
        self.assertEqual(job["human_clarification_question"], question)
        self.assertEqual(reviews, 0)
        self.assertFalse(any(item.get("auto") for item in job.get("clarification_history", [])))

    def test_yolo_plan_with_correctable_concerns_in_two_reviews_is_not_handed_to_the_person(self):
        """The reported run: the architect raised correctable concerns, then raised them again after a revision. YOLO used to
        stop for the person there; it changes its approach and gets a third review."""
        approved = {"status": "approved", "comments": "Resolved.", "resolved_findings": ["F-1: criterion added"]}
        job, planner_calls, verifier_calls = self.run_yolo_with_reviews([self.CONCERN, self.CONCERN, approved])
        self.assertEqual(verifier_calls, 3)
        self.assertEqual(job["status"], "planned")
        self.assertFalse(job.get("human_clarification_question"))
        self.assertEqual(job["verification"]["status"], "approved")
        self.assertTrue(job["yolo"])  # the mode survives into the saved job

    def test_yolo_that_cannot_clear_a_concern_stops_with_what_it_tried_and_what_to_do(self):
        job, _planner_calls, verifier_calls = self.run_yolo_with_reviews([self.CONCERN])
        self.assertEqual(verifier_calls, 3)                       # bounded: the first review and two revisions
        self.assertEqual(job["status"], "human-needed")
        question = job["human_clarification_question"]
        self.assertIn("Plan couldn't pass review", question)
        self.assertIn("revised the plan 2 times", question)
        self.assertIn("miss stale claims", question)
        self.assertIn("Retry planning, or Approve to build this plan as it is", question)
        self.assertEqual(job["verification"]["recovery"]["stopped"], "exhausted")

    def test_yolo_with_no_available_ai_stops_as_a_usage_limit_with_the_findings_kept(self):
        """The architect's concerns are known; the planner can't run because every allowed AI is out of usage."""
        job, planner_calls, verifier_calls = self.run_yolo_with_reviews([self.CONCERN], planner_fails_after=1)
        self.assertEqual(verifier_calls, 1)                         # reviewed once; the revision found no AI to run on
        self.assertEqual(job["status"], "human-needed")
        recovery = job["verification"]["recovery"]
        self.assertEqual(recovery["stopped"], "resource")
        self.assertIn("usage limit", recovery["error"])
        self.assertEqual(job["last_error"], recovery["error"])      # the limit that stopped this run is the current error
        self.assertIn("AI usage limit reached", job["human_clarification_question"])
        self.assertIn("miss stale claims", job["human_clarification_question"])   # nothing is lost: the unresolved concern stays
        budget = job["correction_budget"]
        self.assertTrue(budget["active_attempt"])                   # the attempt stays open: resuming joins it, no second charge
        self.assertTrue(any(h.get("resource_interrupted") for h in budget["history"]))

    REQ_PLAN = {"title": "Zone textures", "summary": "Deliver working textures and NPCs for the zone", "assumptions": [], "constraints": [], "risks": [],
                "functional_requirements": [{"id": "FR-1", "text": "Working NPCs spawn in the zone from the local spawn dump"},
                                            {"id": "FR-2", "text": "Textures render without missing materials in the zone"}],
                "acceptance_criteria": ["NPCs spawn in the zone", "Textures render without missing materials"],
                "tasks": [{"title": "Fix NPC spawns", "description": "Spawn NPCs from the dump", "acceptance_criteria": ["NPCs spawn in the zone"],
                           "likely_files": [], "tests": [], "complexity": "low"},
                          {"title": "Fix textures", "description": "Repair materials", "acceptance_criteria": ["Textures render without missing materials"],
                           "likely_files": [], "tests": [], "complexity": "low"}],
                "test_cases": [{"title": "NPCs spawn", "type": "functionality", "expected": "NPCs present", "covers": ["NPCs spawn in the zone"], "tests": ["test_npcs"]},
                               {"title": "Textures render", "type": "functionality", "expected": "no missing materials",
                                "covers": ["Textures render without missing materials"], "tests": ["test_textures"]}]}

    def test_the_first_plan_of_a_job_records_its_requirements_as_the_baseline(self):
        job, _p, _v = self.run_yolo_with_reviews([{"status": "approved", "comments": "ok"}], plan_override=self.REQ_PLAN)
        ids = [r.get("id") for r in (job.get("intent_baseline") or {}).get("requirements") or []]
        self.assertTrue(ids, job.get("intent_baseline"))

    def replan_existing_job(self, first_plan, planner_replies, feedback="Fix the documentation gaps the architect found", extra_args=(),
                            before=None):
        """Create a YOLO job from `first_plan`, then re-plan it (`--update`) with the planner answering `planner_replies` in turn.
        Returns (job after the re-plan, what the run printed, the prompts the planner was given)."""
        self.run_yolo_with_reviews([{"status": "approved", "comments": "ok"}], plan_override=first_plan)
        job_path = next((self.root / ".orchestrator" / "jobs").glob("*.json"))
        if before:   # change the saved job first, as an earlier review or the person would have
            saved = json.loads(job_path.read_text())
            before(saved)
            job_path.write_text(json.dumps(saved))
        prompts, replies = [], list(planner_replies)

        def llm(*a, **k):
            if k.get("role") == "verifier":
                return json.dumps({"status": "approved", "comments": "ok"}), "mock-verifier", "v"
            prompts.append(str(a[1]) if len(a) > 1 else "")
            return json.dumps(replies.pop(0) if len(replies) > 1 else replies[0]), "mock-model", f"p{len(prompts)}"

        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.run_llm", side_effect=llm), \
             patch("orchestrator.scripts.new_job.create_issue", return_value=126), \
             patch("orchestrator.scripts.new_job.ROOT", self.root), \
             patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths), \
             patch("orchestrator.scripts.new_job.gh_text", return_value=""), \
             patch("sys.stdin", io.StringIO("")), patch("sys.stdout", new_callable=io.StringIO) as out:
            new_job.main(["feature", "--update", str(job_path), "--feedback", feedback, "--branch-mode", "manual", "--no-dispatch", "--yolo", *extra_args])
        return json.loads(job_path.read_text()), out.getvalue(), prompts

    def drifted_plan(self):
        """The re-plan of the reported run: it turns the work into documentation, and drops a requirement's tests with it."""
        plan = json.loads(json.dumps(self.REQ_PLAN))
        plan["summary"] = "Document why NPCs and textures are not delivered"
        plan["functional_requirements"] = [{"id": "FR-1", "text": "Document that NPC spawns are unverified"}]
        plan["acceptance_criteria"] = ["NPC spawn counts are marked unverified"]
        plan["tasks"] = [{"title": "Write the report", "description": "Document", "acceptance_criteria": ["NPC spawn counts are marked unverified"],
                          "likely_files": [], "tests": [], "complexity": "low"}]
        plan["test_cases"] = [{"title": "Report written", "type": "functionality", "expected": "report", "covers": ["NPC spawn counts are marked unverified"],
                               "tests": ["test_report"]}]
        return plan

    def test_a_replan_that_drops_a_requirement_says_which_one_and_is_corrected_by_a_focused_edit(self):
        job, printed, prompts = self.replan_existing_job(self.REQ_PLAN, [self.drifted_plan(), self.REQ_PLAN])
        self.assertIn("The re-plan would change approved requirements", printed)       # what the gate saw is in the log, not only its state
        self.assertIn("R-2", printed)
        self.assertIn("Textures render without missing materials", printed)             # with the approved text
        self.assertTrue(any("Do not rewrite the plan" in p for p in prompts))          # the correction was a focused edit
        self.assertFalse((job.get("plan") or {}).get("replan_violations"), job.get("plan", {}).get("replan_violations"))

    def test_a_correction_that_forgets_the_tests_does_not_cost_a_second_coverage_fix(self):
        """The reported run fixed test coverage, re-planned for drift, and then had to fix coverage again. The cases that were
        already accepted come back with the correction, so the planner is asked twice (re-plan, correction), not three times."""
        no_tests = {k: v for k, v in self.REQ_PLAN.items() if k != "test_cases"}
        job, printed, prompts = self.replan_existing_job(self.REQ_PLAN, [self.drifted_plan(), no_tests])
        self.assertEqual(len(prompts), 2, printed[-1500:])
        self.assertEqual(sorted(c["title"] for c in job["plan"]["test_cases"]), ["NPCs spawn", "Textures render"])
        self.assertIn("Kept 2 test case(s)", printed)

    def test_a_correction_keeps_the_approved_spec_but_a_persons_own_change_may_rewrite_it(self):
        job, printed, _prompts = self.replan_existing_job(self.REQ_PLAN, [self.REQ_PLAN], extra_args=("--corrective",))
        self.assertIn("Pass B", printed)
        self.assertNotIn("Spec synthesis", printed)                       # the approved spec was kept, not synthesised again
        self.assertEqual([r["text"] for r in job["spec"]["functional_requirements"][:2]],
                         [r["text"] for r in job["intent_baseline"]["requirements"][:2]])
        _job, printed, _p = self.replan_existing_job(self.REQ_PLAN, [self.REQ_PLAN], extra_args=("--corrective",),
                                                     before=lambda j: j.update(user_scope_amendment_pending=True,
                                                                               user_amendment_summary="Also add a retry button"))
        self.assertIn("Spec synthesis", printed)                          # the person's own change is the one thing that may rewrite it

    def test_a_blocked_follow_up_that_says_it_is_not_an_approved_requirement_is_not_a_deferral_of_it(self):
        # the CamelotHills run: the planner listed follow-ups "(blocked follow-up; not R-1/R-2)" and each id in the text was read as a deferral
        plan = {**self.REQ_PLAN, "deferred": [
            "Regenerate missing textures after an authorized client source is provided (blocked follow-up; not R-1/R-2).",
            "Collect private spawn dump evidence and rerun zone acceptance (blocked follow-up; not R-1/R-2)."]}
        job, printed, prompts = self.replan_existing_job(self.REQ_PLAN, [plan])
        self.assertEqual(len(prompts), 1)                                    # no correction round was spent on a non-problem
        self.assertNotIn("replan_stop", job)
        self.assertNotIn("The re-plan would change approved requirements", printed)
        self.assertEqual(job["plan"]["deferred"], plan["deferred"])          # the follow-ups stay recorded as follow-ups

    def test_a_good_replan_replaces_the_plan_and_ends_the_stop(self):
        stop = {"items": [{"text": "Approved requirement R-1 was dropped: 'x'", "requirement_ids": ["R-1"], "kind": "drift",
                           "waits_on": [], "suggested": []}]}
        job, printed, _prompts = self.replan_existing_job(
            self.REQ_PLAN, [self.REQ_PLAN], before=lambda saved: saved.update(replan_stop=stop, rejected_candidates=[{"plan": {}}]))
        self.assertNotIn("replan_stop", job)
        self.assertNotIn("The previous plan is kept", printed)
        self.assertFalse(job.get("human_clarification_question"))

    def test_a_requirement_blocked_by_something_unavailable_is_kept_and_named_not_reworded_away(self):
        def reviewed_earlier(saved):
            saved["verification"] = {"status": "concerns", "round": 1, "comments": "needs the dump", "verifier_model": "mock-verifier", "findings": [
                {"id": "E-1", "kind": "external_prerequisite", "requirement_ids": ["R-1"],
                 "summary": "The local spawn dump for the zone is needed so NPCs spawn"}]}
        job, printed, prompts = self.replan_existing_job(self.REQ_PLAN, [self.drifted_plan()], before=reviewed_earlier)
        self.assertEqual(len(prompts), 2)                                 # one focused correction, for the textures only
        correction = prompts[1].split("Correct intent drift while preserving completed work and original requirements:")[1][:600]
        self.assertIn("Textures render without missing materials", correction)
        self.assertNotIn("local spawn dump", correction)                  # rewording the plan can't supply a dump: it isn't "fixed"
        question = job["human_clarification_question"]
        self.assertIn("Blocked, not dropped", question)                   # the dump requirement is kept and its prerequisite named
        self.assertIn("The local spawn dump for the zone is needed", question)
        self.assertIn("Nothing was reduced", question)
        self.assertEqual({i["requirement_ids"][0]: i["kind"] for i in job["replan_stop"]["items"]}, {"R-1": "feasibility", "R-2": "drift"})
        # the review's prerequisite survives the stop, so the job page still shows it and confirming it can resume the job
        from orchestrator import blockers
        self.assertEqual([p["id"] for p in blockers.unresolved_external_prerequisites(job)], ["E-1"])

    def test_a_replan_the_planner_cannot_bring_back_in_scope_stops_with_the_exact_requirements(self):
        job, printed, prompts = self.replan_existing_job(self.REQ_PLAN, [self.drifted_plan()])   # the planner keeps documenting
        self.assertEqual(len(prompts), 2)                                    # one re-plan, one focused correction: no loop
        self.assertEqual(job["status"], "human-needed")
        listed = [i["text"] for i in job["replan_stop"]["items"]]
        self.assertTrue(all("Approved requirement R-" in v for v in listed), listed)
        self.assertEqual({i["kind"] for i in job["replan_stop"]["items"]}, {"drift"})
        self.assertIn("Working NPCs spawn in the zone from the local spawn dump", job["human_clarification_question"])
        self.assertIn("The re-plan would change approved requirements", printed)
        # the candidate did not replace the plan: the job keeps the valid one, and the rejected plan is kept aside, never dispatched
        self.assertEqual([t["title"] for t in job["plan"]["tasks"]], [t["title"] for t in self.REQ_PLAN["tasks"]])
        self.assertEqual(len(job["rejected_candidates"]), 1)
        self.assertNotEqual([t["title"] for t in job["rejected_candidates"][0]["plan"]["tasks"]], [t["title"] for t in job["plan"]["tasks"]])
        self.assertIn("approved requirements", __import__("orchestrator.oversight", fromlist=["x"]).dispatch_block(job))
        # and it is plan work, not a question for the person: the card offers Retry planning, and the gate agrees
        from orchestrator import architect_recovery, oversight
        from orchestrator.web import server
        self.assertTrue(architect_recovery.review_feedback_only(job))
        card = server.job_state(job, active_run=None)
        self.assertEqual((card["label"], card["next"]["action"], card["next"]["params"].get("corrective")),
                         ("Plan needs correction", "revise", True))

    def test_a_decision_only_the_person_can_make_is_not_guessed_at(self):
        decision = {"status": "concerns", "comments": "Pick one.", "findings": [
            {"id": "D-1", "kind": "human_decision", "summary": "Keep the legacy texture set or drop it?"}]}
        job, planner_calls, verifier_calls = self.run_yolo_with_reviews([decision])
        self.assertEqual((job["status"], verifier_calls), ("human-needed", 1))
        self.assertIn("Keep the legacy texture set", job["human_clarification_question"])

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue", return_value=124)
    def test_auto_fills_roles_the_ai_tools_page_leaves_on_auto(self, _issue, mock_llm):
        mock_llm.return_value = (json.dumps({"title": "Auto Job", "summary": "S", "assumptions": [], "constraints": [], "risks": [],
            "tasks": [{"title": "T", "description": "D", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]}),
            "mock-model", "mock-session-id")
        picks = {"architect": "gpt-6.1-sol", "planner": "gpt-6.1-sol", "builder": "gpt-6.1-sol", "reviewer": "claude-sonnet-4-6"}
        self.answer_architect(mock_llm)
        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.ROOT", self.root), \
             patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths), \
             patch("orchestrator.scripts.new_job.team_role_settings", return_value={"builder": "claude-opus-4-8"}), \
             patch("orchestrator.scripts.new_job.auto_assign_roles", return_value=picks) as assign, \
             patch("sys.stdin", io.StringIO("")):
            new_job.main(["bug", "--summary", "intermittent crash from a race condition", "--branch-mode", "manual",
                          "--no-dispatch", "--allowed-models", "gpt-6.1-sol,claude-sonnet-4-6,claude-opus-4-8"])
        profile = assign.call_args.args[1]
        self.assertEqual(profile.complexity, "complex")  # read from the brief
        job = json.loads(next((self.root / ".orchestrator" / "jobs").glob("*.json")).read_text())
        self.assertEqual((job["planner"], job["builder"], job["reviewer"]), ("gpt-6.1-sol", "claude-opus-4-8", "claude-sonnet-4-6"))
        self.assertEqual(job["auto_assignment"]["roles"], {"planner": "gpt-6.1-sol", "reviewer": "claude-sonnet-4-6"})  # the chosen builder stays
        self.assertEqual(job["auto_assignment"]["complexity"], "complex")

    @patch("orchestrator.scripts.new_job.create_issue", return_value=125)
    def test_free_only_stops_instead_of_using_paid_models(self, _issue):
        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.ROOT", self.root), \
             patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths), \
             patch("model_registry.get_free_models", return_value=[]), patch("sys.stdin", io.StringIO("")), \
             patch("sys.stdout", new_callable=io.StringIO) as out:
            with self.assertRaises(SystemExit):
                new_job.main(["feature", "--summary", "add a screen", "--branch-mode", "manual", "--no-dispatch", "--free"])
        self.assertIn("Free models only was chosen, but no free model is set up", out.getvalue())

    PLAN = json.dumps({
        "title": "Context Test", "summary": "Summary", "assumptions": [], "constraints": [], "risks": [],
        "tasks": [{"title": "Task 1", "description": "Desc", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}],
        "test_cases": [{"title": "AC holds", "type": "unit", "expected": "AC is satisfied", "covers": ["AC"], "tests": ["test_ac"]}]})

    PRD_TEXT = None

    def plan_with_docs(self, prd_text, kind="feature"):
        from orchestrator import prd
        if prd_text:
            prd.Prd(self.root, self.root / ".orchestrator").write(prd_text, record=False)
        prompts = []

        def fake_llm(model, prompt, *a, **k):
            if k.get("role") == "verifier":  # the Senior Architect (oversight slice 1): approves; not a planner call
                VERIFIER_PROMPTS.append(prompt)
                return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
            prompts.append(prompt)
            return (self.PLAN, "gemini-3.1-pro-preview", "sid")  # a real model id, so the verification step runs as it does for real jobs

        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.run_llm", side_effect=fake_llm), patch("orchestrator.scripts.new_job.create_issue", return_value=130):
            with patch("orchestrator.scripts.new_job.ROOT", self.root), patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO("Add rematch\n\n")):
                    new_job.main([kind, "--branch-mode", "manual", "--no-dispatch", "--summary", "Add rematch", "--allowed-models", "gemini,codex", "--allowed-machines", "local"])
        return prompts

    @staticmethod
    def prd_with_non_goals():
        from orchestrator import prd
        text = prd.replace_section(prd.template("Word Duel"), "pitch", "A word game for two friends.")
        text = prd.replace_section(text, "features", "- As a player I can start a match\n- As a player I can take a turn")
        return prd.replace_section(text, "not", "- No chat\n- No accounts")

    def test_the_planner_reads_the_product_requirements_first(self):
        prompts = self.plan_with_docs(self.prd_with_non_goals())
        self.assertTrue(prompts)
        self.assertIn("## Product context (source of truth", prompts[0])
        self.assertIn("No chat", prompts[0])
        self.assertLess(prompts[0].index("Product context"), prompts[0].index("Raw input:"))

    def test_the_plan_verifier_checks_the_plan_against_the_requirements(self):
        VERIFIER_PROMPTS.clear()
        prompts = self.plan_with_docs(self.prd_with_non_goals())
        verifier = [p for p in prompts + VERIFIER_PROMPTS if "### GENERATED PLAN ###" in p]
        self.assertTrue(verifier, "the verifier did not run")
        self.assertIn("builds something under \"Not this\"", verifier[0])
        self.assertIn("No chat", verifier[0])

    def plan_json(self, tasks):
        return json.dumps({"title": "Slice Test", "summary": "Summary", "assumptions": [], "constraints": [], "risks": [], "tasks": tasks,
                           "test_cases": [{"title": "AC holds", "type": "unit", "expected": "AC is satisfied", "covers": ["AC"], "tests": ["test_ac"]}]})

    LAYERED = [{"title": "Database schema for matches", "description": "Entities and migrations", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"},
               {"title": "Matches API endpoint", "description": "", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"},
               {"title": "Match screen UI", "description": "", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]
    SLICED = [{"title": "Player can start a match from the home screen", "description": "Simplest version end to end", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"},
              {"title": "Player can take a turn", "description": "", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]

    def run_planner(self, replies, kind="feature"):
        prompts, queue = [], list(replies)

        def fake_llm(model, prompt, *a, **k):
            if k.get("role") == "verifier":  # the Senior Architect (oversight slice 1): approves; not a planner call
                VERIFIER_PROMPTS.append(prompt)
                return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
            prompts.append(prompt)
            return (queue.pop(0) if len(queue) > 1 else queue[0], "mock-model", "sid")

        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.run_llm", side_effect=fake_llm), patch("orchestrator.scripts.new_job.create_issue", return_value=131):
            with patch("orchestrator.scripts.new_job.ROOT", self.root), patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO("Add rematch\n\n")):
                    new_job.main([kind, "--branch-mode", "manual", "--no-dispatch", "--summary", "Add rematch", "--allowed-models", "gemini,codex", "--allowed-machines", "local"])
        job_files = list((self.root / ".orchestrator" / "jobs").glob("*.json"))
        return prompts, json.loads(job_files[0].read_text())

    def test_a_layered_feature_plan_is_sent_back_once_and_the_fixed_plan_is_kept(self):
        prompts, job = self.run_planner([self.plan_json(self.LAYERED), self.plan_json(self.SLICED)])
        self.assertEqual(len(prompts), 2)
        self.assertIn("PLAN SHAPE (re-plan requested)", prompts[1])
        self.assertEqual(job["plan"]["tasks"][0]["title"], "Player can start a match from the home screen")
        self.assertNotIn("slice_warnings", job["plan"])

    def test_a_plan_that_stays_layered_is_kept_with_the_warning_visible(self):
        prompts, job = self.run_planner([self.plan_json(self.LAYERED)])
        self.assertEqual(len(prompts), 2)  # one re-plan, no loop
        self.assertTrue(job["plan"]["slice_warnings"])
        self.assertEqual(job["status"], "planned")

    BIG = list(map(lambda i, base=SLICED[0]: {**base, "title": f"Player can do thing {i}"}, range(6)))

    def test_a_plan_too_big_for_one_job_is_sent_back_once_and_the_smaller_plan_is_kept(self):
        prompts, job = self.run_planner([self.plan_json(self.BIG), self.plan_json(self.SLICED)])
        self.assertEqual(len(prompts), 2)
        self.assertIn("PLAN SIZE (re-plan requested)", prompts[1])
        self.assertIn("`deferred`", prompts[1])
        self.assertEqual(len(job["plan"]["tasks"]), 2)

    def test_a_plan_that_stays_too_big_is_kept_so_the_page_can_offer_a_split(self):
        from orchestrator import plan_size
        prompts, job = self.run_planner([self.plan_json(self.BIG)])
        self.assertEqual(len(prompts), 2)  # one re-plan, no loop
        self.assertEqual(len(job["plan"]["tasks"]), 6)
        self.assertTrue(plan_size.measure(job["plan"])["too_large"])
        self.assertEqual(job["status"], "planned")

    def test_a_replan_keeps_the_jobs_own_models_and_machines(self):
        # Answering a question or accepting the architect's suggestions re-plans with --update. It used to fall back to the
        # paid defaults, so a free-only job quietly started calling paid models.
        from orchestrator.scripts import new_job
        free = "opencode/nemotron-3-ultra-free"
        seen = []

        def fake_llm(model, prompt, *a, **k):
            if k.get("role") == "verifier":  # the Senior Architect (oversight slice 1): approves; not a planner call
                VERIFIER_PROMPTS.append(prompt)
                return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
            seen.append((model, k.get("allowed_models")))
            return (self.plan_json(self.SLICED), free, "sid")

        jobs_dir = self.root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        path = jobs_dir / "20260101-000000-feature-9.json"
        path.write_text(json.dumps({"job_id": "20260101-000000-feature-9", "type": "feature-plan", "issue_number": 9, "title": "Add rematch", "status": "human-needed",
                                    "planner": free, "builder": free, "reviewer": free, "allowed_models": [free], "allowed_machines": ["local"], "branch_mode": "manual", "branch": "main"}))
        with patch("orchestrator.scripts.new_job.run_llm", side_effect=fake_llm), patch("orchestrator.scripts.new_job.ROOT", self.root), \
                patch("orchestrator.scripts.new_job.gh_text", return_value=""), patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
            with patch("sys.stdin", io.StringIO("")):
                new_job.main(["feature", "--no-dispatch", "--update", str(path), "--feedback", "answer"])
        job = json.loads(path.read_text())
        self.assertEqual((job["planner"], job["builder"], job["reviewer"]), (free, free, free))
        self.assertEqual(job["allowed_models"], [free])
        self.assertEqual(job["allowed_machines"], ["local"])
        self.assertEqual(job["branch_mode"], "manual")
        self.assertEqual(seen, [(free, [free])])  # one planner call, and only the allowed model

    def test_web_replan_reuses_saved_raw_input_and_settings_without_prompting(self):
        # Answering a question from the web app runs new_job.py --update with ORCHESTRATOR_NONINTERACTIVE=1 and no --summary.
        # It must reuse the saved raw_input and job settings instead of calling prompt_multiline (which raises EOFError).
        from orchestrator.scripts import new_job
        free = "opencode/nemotron-3-ultra-free"
        prompts = []

        def fake_llm(model, prompt, *a, **k):
            if k.get("role") == "verifier":  # the Senior Architect (oversight slice 1): approves; not a planner call
                VERIFIER_PROMPTS.append(prompt)
                return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
            prompts.append(prompt)
            return (self.plan_json(self.SLICED), free, "sid")

        jobs_dir = self.root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        path = jobs_dir / "20261121-084115-feature-19.json"
        original_raw = "VISION: Add a rematch button that remembers the last board size."
        path.write_text(json.dumps({
            "job_id": "20261121-084115-feature-19",
            "type": "feature-plan",
            "issue_number": 19,
            "title": "Add rematch",
            "status": "human-needed",
            "planner": free,
            "builder": free,
            "reviewer": free,
            "allowed_models": [free],
            "allowed_machines": ["local"],
            "branch_mode": "current",
            "branch": "feature/rematch",
            "yolo": True,
            "raw_input": original_raw,
            "plan": {"title": "Add rematch", "summary": "Rematch button"},
        }))
        with patch.dict(os.environ, {"ORCHESTRATOR_NONINTERACTIVE": "1"}), \
                patch("orchestrator.scripts.new_job.run_llm", side_effect=fake_llm), \
                patch("orchestrator.scripts.new_job.ROOT", self.root), \
                patch("orchestrator.scripts.new_job.gh_text", return_value=""), \
                patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
            new_job.main([
                "feature", "--no-dispatch", "--update", str(path),
                "--feedback", "### USER CLARIFICATION ###\nUse UserDefaults for persistence.",
            ])
        job = json.loads(path.read_text())
        self.assertEqual(len(prompts), 1)
        self.assertIn(original_raw, prompts[0])
        self.assertIn("Use UserDefaults for persistence.", prompts[0])
        self.assertEqual(job["raw_input"], original_raw)
        self.assertEqual(job["branch_mode"], "current")
        self.assertEqual(job["branch"], "feature/rematch")
        self.assertTrue(job["yolo"])

    def test_web_replan_falls_back_when_existing_job_has_no_raw_input(self):
        from orchestrator.scripts import new_job
        free = "opencode/nemotron-3-ultra-free"
        prompts = []

        def fake_llm(model, prompt, *a, **k):
            if k.get("role") == "verifier":  # the Senior Architect (oversight slice 1): approves; not a planner call
                VERIFIER_PROMPTS.append(prompt)
                return (json.dumps({"status": "approved", "comments": "Fits"}), "mock-verifier", "sid-v")
            prompts.append(prompt)
            return (self.plan_json(self.SLICED), free, "sid")

        jobs_dir = self.root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        path = jobs_dir / "20261121-084116-feature-20.json"
        path.write_text(json.dumps({
            "job_id": "20261121-084116-feature-20",
            "type": "feature-plan",
            "issue_number": 20,
            "title": "Legacy rematch",
            "status": "human-needed",
            "planner": free,
            "builder": free,
            "reviewer": free,
            "allowed_models": [free],
            "allowed_machines": ["local"],
            "branch_mode": "new",
            "plan": {"summary": "Allow instant rematch from game over"},
        }))
        with patch.dict(os.environ, {"ORCHESTRATOR_NONINTERACTIVE": "1"}), \
                patch("orchestrator.scripts.new_job.run_llm", side_effect=fake_llm), \
                patch("orchestrator.scripts.new_job.ROOT", self.root), \
                patch("orchestrator.scripts.new_job.gh_text", return_value=""), \
                patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
            new_job.main([
                "feature", "--no-dispatch", "--update", str(path),
                "--feedback", "### USER CLARIFICATION ###\nReset the timer too.",
            ])
        job = json.loads(path.read_text())
        self.assertEqual(len(prompts), 1)
        self.assertIn("Allow instant rematch from game over", prompts[0])
        self.assertEqual(job["raw_input"], "Allow instant rematch from game over")

    def test_a_sliced_plan_costs_no_extra_model_call(self):
        prompts, job = self.run_planner([self.plan_json(self.SLICED)])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("slice_warnings", job["plan"])

    def test_without_a_written_prd_nothing_is_added(self):
        prompts = self.plan_with_docs("")
        self.assertNotIn("## Product context (source of truth", prompts[0])

    def test_the_feature_planner_is_told_to_build_vertical_slices(self):
        text = (Path(__file__).resolve().parents[1] / "orchestrator" / "prompts" / "planner_feature.md").read_text()
        self.assertIn("Vertical slices, not layers", text)
        self.assertIn("after the FIRST task something real runs end to end", text)
        self.assertIn("Serve the product", text)
        self.assertIn("One job stays small", text)  # the budget the page enforces (orchestrator/plan_size.py)

    @patch("orchestrator.scripts.new_job.flush_stdin")
    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_stdin_flushing_is_called(self, mock_create_issue, mock_llm, mock_flush):
        """
        Tests that flush_stdin is called before multiline prompts.
        """
        mock_create_issue.return_value = 124
        mock_llm.return_value = (json.dumps({
            "title": "Flush Test",
            "summary": "Summary",
            "assumptions": [],
            "constraints": [],
            "risks": [],
            "tasks": [{"title": "Task 1", "description": "Desc", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}]
        }), "mock-model", "mock-session-id")

        args = ["feature", "--branch-mode", "new", "--no-dispatch", "--yolo"]
        input_data = "Flush Test Job\nAC1\n\n\n"
        
        self.answer_architect(mock_llm)
        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO(input_data)):
                    new_job.main(args)
        
        # Verify flush_stdin was called
        self.assertTrue(mock_flush.called)
        mock_create_issue.assert_called_once()

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_malformed_verifier_output_stops_planning(self, mock_create_issue, mock_llm):
        mock_create_issue.return_value = 125
        mock_llm.side_effect = [
            (json.dumps({
                "title": "Verifier Fallback",
                "summary": "Summary",
                "assumptions": [],
                "constraints": [],
                "risks": [],
                "tasks": [{"title": "Task 1", "description": "Desc", "acceptance_criteria": ["AC"], "likely_files": [], "tests": [], "complexity": "low"}],
                "test_cases": [{"title": "AC holds", "type": "unit", "expected": "AC is satisfied", "covers": ["AC"], "tests": ["test_ac"]}]
            }), "gemini-3.1-pro-preview", "sid-1"),
            (json.dumps({"comments": "Missing status"}), "gemini-3.1-pro-preview", "sid-2"),
        ]

        args = [
            "feature",
            "--branch-mode", "manual",
            "--no-dispatch",
            "--allowed-models", "gemini,codex",
            "--allowed-machines", "local",
        ]
        input_data = "Verifier fallback\n\n"

        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO(input_data)):
                    new_job.main(args)
        jobs = list((self.root / ".orchestrator" / "jobs").glob("*.json"))
        self.assertEqual(len(jobs), 1)
        job_data = json.loads(jobs[0].read_text(encoding="utf-8"))
        self.assertEqual((job_data.get("verification") or {}).get("status"), "unavailable")

    @patch("orchestrator.scripts.dev_console.prompt_radio")
    @patch("orchestrator.scripts.dev_console.prompt_confirm")
    @patch("orchestrator.scripts.dev_console.run_script")
    def test_dev_console_mapping_logic(self, mock_run_script, mock_confirm, mock_radio):
        """
        Tests the mapping logic inside dev_console.handle_new_job.
        """
        from orchestrator.scripts import dev_console
        
        # Mock UI interactions
        mock_radio.side_effect = [
            "feature", # Job type
            "manual (no git actions)" # Branch choice
        ]
        mock_confirm.return_value = False # No Stitch, No Spec, No Advanced, No YOLO
        dev_console.handle_new_job(session_allowed_models=["gpt-5.5"], session_allowed_machines=["local"])
        
        # Verify run_script was called with mapped branch mode
        args_passed = mock_run_script.call_args[0][1]
        self.assertIn("--branch-mode", args_passed)
        idx = args_passed.index("--branch-mode")
        self.assertEqual(args_passed[idx+1], "manual")

    @patch("orchestrator.scripts.new_job.gh_text")
    def test_create_issue_retry_on_missing_labels(self, mock_gh_text):
        from orchestrator.scripts import new_job
        import subprocess
        
        # First call fails because 'source:manual' is not found
        # Second call succeeds
        mock_gh_text.side_effect = [
            subprocess.CalledProcessError(
                returncode=1,
                cmd=["gh", "issue", "create"],
                output="",
                stderr="could not add label: 'source:manual' not found"
            ),
            "https://github.com/org/repo/issues/123"
        ]
        
        issue_number = new_job.create_issue("Test issue", "Body text", ["job:bug", "source:manual"])
        
        self.assertEqual(issue_number, 123)
        self.assertEqual(mock_gh_text.call_count, 2)
        # Check second call didn't have '--label source:manual'
        last_call_args = mock_gh_text.call_args_list[1][0]
        self.assertNotIn("source:manual", last_call_args)

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_new_job_coverage_with_summary(self, mock_create_issue, mock_llm):
        """Verify new_job supports --summary argument for coverage job creation."""
        (self.root / "AuthViewModel.swift").write_text("struct AuthViewModel {}\n")
        mock_create_issue.return_value = 130
        mock_llm.return_value = (json.dumps({
            "title": "Coverage: AuthViewModel",
            "summary": "Expand Unit Test Coverage: AuthViewModel",
            "assumptions": [],
            "constraints": [],
            "risks": [],
            "tasks": [{"title": "Write AuthViewModel tests", "description": "Desc", "acceptance_criteria": ["100% coverage"], "likely_files": [], "tests": [], "complexity": "low"}]
        }), "mock-model", "mock-session-id")

        self.answer_architect(mock_llm)
        from orchestrator.scripts import new_job
        args = ["coverage", "--summary", "Expand Unit Test Coverage: AuthViewModel", "--branch-mode", "manual", "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"]
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO("")):
                    new_job.main(args)

        # Check job file creation
        jobs_dir = self.root / ".orchestrator" / "jobs"
        job_files = list(jobs_dir.glob("*coverage*.json"))
        self.assertEqual(len(job_files), 1)
        job_data = json.loads(job_files[0].read_text())
        self.assertEqual(job_data["type"], "test-audit")
        mock_create_issue.assert_called_once()

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_new_job_coverage_handles_list_shaped_planner_outputs(self, mock_create_issue, mock_llm):
        """Verify new_job handles list-shaped LLM planner responses without AttributeError."""
        (self.root / "AuthViewModel.swift").write_text("struct AuthViewModel {}\n")
        mock_create_issue.return_value = 140
        from orchestrator.scripts import new_job

        cases = [
            # 1. Wrapped dict inside list
            json.dumps([{
                "title": "Coverage: AuthViewModel",
                "summary": "Audit Auth",
                "audit_goals": ["goal 1"],
                "target_subsystems": ["Auth"],
            }]),
            # 2. List of test case dicts
            json.dumps([
                {"title": "Test login", "covers": ["AC1"], "expected": "Passes"},
                {"title": "Test logout", "covers": ["AC2"], "expected": "Passes"},
            ]),
            # 3. List of strings
            json.dumps([
                "Audit auth flow and token refresh",
                "Audit session expiration handling",
            ]),
        ]

        for idx, llm_response in enumerate(cases):
            with self.subTest(case_idx=idx):
                jobs_dir = self.root / ".orchestrator" / "jobs"
                for f in jobs_dir.glob("*.json"):
                    f.unlink()
                mock_create_issue.return_value = 140 + idx
                mock_llm.return_value = (llm_response, "mock-model", f"sid-{idx}")
                self.answer_architect(mock_llm)
                args = [
                    "coverage",
                    "--summary", f"Expand Coverage Case {idx}",
                    "--branch-mode", "manual",
                    "--no-dispatch",
                    "--allowed-models", "gemini",
                    "--allowed-machines", "local",
                ]
                with patch("orchestrator.scripts.new_job.ROOT", self.root):
                    with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                        with patch("sys.stdin", io.StringIO("")):
                            new_job.main(args)

                job_files = list(jobs_dir.glob(f"*coverage*.json"))
                self.assertEqual(len(job_files), 1)
                latest_job = json.loads(job_files[0].read_text())
                self.assertEqual(latest_job["type"], "test-audit")
                self.assertIsInstance(latest_job["plan"], dict)
                self.assertIn("title", latest_job["plan"])
                self.assertIn("summary", latest_job["plan"])

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_new_job_coverage_fast_fails_on_codeless_repo(self, mock_create_issue, mock_llm):
        """Coverage jobs exit immediately without calling any LLM when the repo has no source files or manifests."""
        from orchestrator.scripts import new_job
        args = ["coverage", "--summary", "Improve test coverage", "--branch-mode", "manual", "--no-dispatch", "--allowed-models", "gemini", "--allowed-machines", "local"]
        with patch("orchestrator.scripts.new_job.ROOT", self.root), \
             patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths), \
             patch("sys.stdin", io.StringIO("")):
            with self.assertRaises(SystemExit) as exited:
                new_job.main(args)
        self.assertEqual(exited.exception.code, 1)
        mock_llm.assert_not_called()
        mock_create_issue.assert_not_called()


    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_new_job_records_its_feature_and_plan_run_as_it_is_created(self, mock_create_issue, mock_llm):
        """Jobs created at the same time each know their feature: new_job writes it, nothing guesses afterwards."""
        mock_create_issue.return_value = 132
        mock_llm.side_effect = AssertionError("a quick job must not call the planner")
        from orchestrator import features as feature_store
        runtime = self.root / ".orchestrator"
        feature_store.create(runtime, "Lobby")
        from orchestrator.scripts import new_job
        args = ["quick", "--summary", "Add a lobby timer", "--branch-mode", "manual", "--no-dispatch",
                "--feature", "lobby", "--plan-run", "r1"]
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                new_job.main(args)
        job = json.loads(next((self.root / ".orchestrator" / "jobs").glob("*.json")).read_text())
        self.assertEqual((job["feature"], job["plan_run"]), ("lobby", "r1"))
        self.assertEqual(feature_store.load(runtime)[0]["status"], "in-progress")

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    def test_quick_job_makes_one_issue_and_skips_ai_planning(self, mock_create_issue, mock_llm):
        """A quick change is the instruction itself: one GitHub issue, no planner call, one job file named after it."""
        mock_create_issue.return_value = 131
        mock_llm.side_effect = AssertionError("a quick job must not call the planner")

        from orchestrator.scripts import new_job
        args = ["quick", "--summary", "Rename the Save button to Done", "--branch-mode", "manual", "--no-dispatch"]
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                new_job.main(args)

        mock_create_issue.assert_called_once()
        job_files = list((self.root / ".orchestrator" / "jobs").glob("*.json"))
        self.assertEqual([f.name for f in job_files], [f.name for f in job_files if "-quick-131" in f.name])
        self.assertEqual(len(job_files), 1)
        job_data = json.loads(job_files[0].read_text())
        self.assertEqual(job_data["type"], "quick-fix")
        self.assertEqual(job_data["issue_number"], 131)
        self.assertEqual(job_data["actual_planner_used"], "user-prompt")
        self.assertEqual(job_data["status"], "planned")
        self.assertIn("Rename the Save button to Done", json.dumps(job_data["plan"]))

    @patch("orchestrator.scripts.new_job.run_llm")
    @patch("orchestrator.scripts.new_job.create_issue")
    @patch("orchestrator.design_system.context_block", return_value="### DESIGN SYSTEM CONTEXT ###\nUse existing switch tokens.")
    def test_design_context_reaches_two_pass_planning_and_verifier(self, mock_ds, mock_create_issue, mock_llm):
        mock_create_issue.return_value = 132
        prompts_seen = []

        def fake_llm(model, prompt, **kwargs):
            prompts_seen.append(prompt)
            if len(prompts_seen) == 1:
                # Pass A: LivingFeatureSpec without tasks so Pass B must run
                return (json.dumps({
                    "title": "Settings UI",
                    "summary": "Summary",
                    "requirements": [{"id": "R1", "text": "Use single switch", "provenance": "explicit"}],
                    "acceptance_criteria": [{"id": "AC1", "text": "Single switch", "provenance": "explicit"}],
                    "non_goals": [],
                    "constraints": [],
                    "assumptions": [],
                    "decisions": [],
                    "conflicts": [],
                    "clarification_needed": "",
                }), "gemini-3.1-pro-preview", "sid-1")
            if len(prompts_seen) == 2:
                # Pass B: execution tasks
                return (json.dumps({
                    "title": "Settings UI",
                    "summary": "Summary",
                    "assumptions": [],
                    "constraints": [],
                    "risks": [],
                    "tasks": [{"title": "Update toggle", "description": "Use switch", "acceptance_criteria": ["Single switch"], "likely_files": [], "tests": [], "complexity": "low"}],
                    "test_cases": [{"title": "Toggle works", "type": "unit", "expected": "Switch works", "covers": ["Single switch"], "tests": ["test_toggle"]}]
                }), "gemini-3.1-pro-preview", "sid-2")
            return (json.dumps({"status": "approved", "comments": "Looks good", "suggested_additions": [], "risks_identified": []}), "claude-opus-4-8", "sid-3")

        mock_llm.side_effect = fake_llm
        args = ["feature", "--branch-mode", "manual", "--no-dispatch", "--allowed-models", "gemini,claude", "--allowed-machines", "local"]
        from orchestrator.scripts import new_job
        with patch("orchestrator.scripts.new_job.ROOT", self.root):
            with patch("orchestrator.scripts.new_job.make_job_paths", side_effect=self.make_job_paths):
                with patch("sys.stdin", io.StringIO("Add a settings toggle UI\n\n")):
                    new_job.main(args)
        self.assertEqual(len(prompts_seen), 3)
        for p in prompts_seen:
            self.assertIn("Use existing switch tokens.", p)

if __name__ == "__main__":
    unittest.main()


