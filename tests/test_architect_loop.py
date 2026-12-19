"""Architectural oversight, slice 1: the Senior Architect's verification loop is closed
(docs/superpowers/specs/2026-12-01-architectural-oversight-design.md). Written before the fixes, against what the code did:

- a consequential plan is verified whatever the planner's tier (Extreme-tier planners skipped it), while a small grounded
  plan still costs no extra model call;
- the verifier comes from another model family than the planner where one is allowed;
- accepting the architect's suggestions re-plans and re-verifies once (it passed --skip-verify), and a second rejection
  goes to the person, also in YOLO;
- what was verified or approved is bound to a fingerprint of the plan, requirements and architecture version, and a job
  whose plan needed the architect can't start without a current approval.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import living_spec, oversight, risk_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))

SPEC = living_spec.normalize({"pass": "combined", "title": "[Scoring] Bonus badge", "intent": "Add bonus badge",
                              "stories": [{"id": "story-1", "title": "Bonus badge", "summary": "Show bonus badge"}]}, raw_input="Add bonus badge")
GROUNDED = {"tasks": [{"title": "Render bonus badge when score bonus applies", "description": "Add badge to score view",
                       "acceptance_criteria": ["Badge renders when bonus > 0"], "likely_files": ["wordgame/scoring.py", "tests/test_scoring.py"],
                       "tests": ["test_bonus_badge"], "complexity": "small"}]}
UNGROUNDED = {"tasks": [{"title": f"Task {i}", "acceptance_criteria": ["AC"], "likely_files": [], "tests": []} for i in range(5)]}
EXTREME, HIGH, FREE = SimpleNamespace(tier=1, cost_factor=10.0), SimpleNamespace(tier=2, cost_factor=5.0), SimpleNamespace(tier=4, cost_factor=0.0)


class WhenTheArchitectRunsTests(unittest.TestCase):
    def test_every_feature_plan_requires_review_even_when_small_and_grounded(self):
        risk = risk_engine.evaluate(SPEC)
        for meta in (EXTREME, HIGH, FREE, None):
            self.assertTrue(risk_engine.should_run_architect_verifier(SPEC, risk, GROUNDED, meta, require_intent_review=True))

    def test_a_consequential_plan_is_verified_whatever_the_planners_tier(self):
        risk = risk_engine.evaluate(SPEC)
        for meta in (EXTREME, HIGH, FREE, None):                           # None: a planner the registry doesn't know
            self.assertTrue(risk_engine.should_run_architect_verifier(SPEC, risk, UNGROUNDED, meta), meta)

    def test_a_small_grounded_plan_from_a_capable_planner_costs_no_extra_call(self):
        risk = risk_engine.evaluate(SPEC)
        self.assertFalse(risk_engine.should_run_architect_verifier(SPEC, risk, GROUNDED, EXTREME))
        self.assertFalse(risk_engine.should_run_architect_verifier(SPEC, risk, GROUNDED, HIGH))
        self.assertTrue(risk_engine.should_run_architect_verifier(SPEC, risk, GROUNDED, FREE))   # a free planner is still checked


class IndependentVerifierTests(unittest.TestCase):
    def test_the_verifier_avoids_the_planners_family_when_another_is_allowed(self):
        from model_router import get_prioritized_models
        allowed = ["claude-opus-4-8", "gpt-5.5"]
        with mock.patch("model_router.model_usable", return_value=True):
            self.assertEqual(get_prioritized_models(role="verifier", allowed_models=allowed, avoid_family="claude")[0], "gpt-5.5")
            self.assertEqual(get_prioritized_models(role="verifier", allowed_models=allowed, avoid_family="openai")[0], "claude-opus-4-8")
            # only the planner's family allowed: it still verifies, rather than not at all
            self.assertEqual(get_prioritized_models(role="verifier", allowed_models=["claude-opus-4-8"], avoid_family="claude"), ["claude-opus-4-8"])


class BoundedRevisionTests(unittest.TestCase):
    def test_accepting_suggestions_replans_and_verifies_again(self):
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs" / "j.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"job_id": "j", "type": "feature-plan", "status": "human-needed",
                                        "verification": {"status": "rejected", "comments": "Reuse the store", "round": 1}}))
            with mock.patch.object(job_actions, "run_script", return_value=0) as run, mock.patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0):
                job_actions.approve(path)
            argv = run.call_args.args[1]
            self.assertNotIn("--skip-verify", argv)
            self.assertEqual(argv[argv.index("--architect-round") + 1], "2")

    def test_after_the_second_round_approve_accepts_the_plan_as_it_stands(self):
        from orchestrator.scripts import job_actions
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jobs" / "j.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"job_id": "j", "type": "feature-plan", "status": "human-needed", "verification_required": True,
                                        "plan": {"tasks": ["a"]}, "verification": {"status": "rejected", "comments": "Still wrong", "round": 2}}))
            with mock.patch.object(job_actions, "run_script", return_value=0) as run:
                job_actions.approve(path)
            saved = json.loads(path.read_text())
            self.assertEqual(run.call_args.args[0], "schedule_job.py")                        # no third round: the person decided
            self.assertEqual((saved["status"], saved["approved"], saved["plan_approval"]["by"]), ("planned", True, "person"))
            self.assertEqual(saved["plan_approval"]["fingerprint"], oversight.job_fingerprint(saved, job_actions.ROOT))

    def test_new_job_re_verifies_a_yolo_revision_and_escalates_a_persistent_blocker(self):
        src = (ROOT / "orchestrator" / "scripts" / "new_job.py").read_text()
        self.assertIn('parser.add_argument("--architect-round"', src)
        self.assertIn("def verify_plan(", src)                                              # one reusable verification step
        self.assertIn("oversight.MAX_ROUNDS", src)
        self.assertIn("Senior Architect still", src)                                       # the escalation the person sees


class ApprovalBindingTests(unittest.TestCase):
    PLAN = {"tasks": [{"title": "A", "description": "do a", "likely_files": ["a.py"], "acceptance_criteria": ["works"]}]}
    SPEC = {"functional_requirements": [{"id": "R-1", "text": "Join"}], "acceptance_criteria": ["Joins"]}

    def job(self, **extra):
        return {"job_id": "j", "status": "planned", "plan": json.loads(json.dumps(self.PLAN)), "spec": json.loads(json.dumps(self.SPEC)), **extra}

    def test_the_fingerprint_moves_with_material_changes_only(self):
        base = oversight.job_fingerprint(self.job())
        self.assertEqual(oversight.job_fingerprint(self.job(title="Renamed", summary="other words")), base)
        edited = self.job(); edited["plan"]["tasks"][0]["description"] = "do b"
        amended = self.job(); amended["spec"]["functional_requirements"].append({"id": "R-2", "text": "Leave"})
        self.assertNotEqual(oversight.job_fingerprint(edited), base)
        self.assertNotEqual(oversight.job_fingerprint(amended), base)
        with mock.patch("orchestrator.oversight._architecture_version", return_value="1.3"):
            self.assertNotEqual(oversight.job_fingerprint(self.job()), base)                 # the architecture was re-approved

    def test_the_states(self):
        j = self.job()
        self.assertEqual(oversight.verification_state(j), "not_required")
        self.assertEqual(oversight.verification_state({**j, "verification_required": True}), "unavailable")
        for status in ("concerns", "rejected", "approved"):
            self.assertEqual(oversight.verification_state({**j, "verification": {"status": status}}), status)
        approved = {**j, "verification": {"status": "approved", "fingerprint": oversight.job_fingerprint(j), "fingerprint_version": oversight.FINGERPRINT_VERSION}}
        self.assertEqual(oversight.verification_state(approved), "approved")
        approved["plan"] = {"tasks": ["changed"]}
        self.assertEqual(oversight.verification_state(approved), "stale")

    def test_a_job_that_needed_the_architect_starts_only_with_a_current_approval(self):
        j = self.job(verification_required=True)
        self.assertIn("Approve it", oversight.dispatch_block(j))
        oversight.approve(j, "architect")
        self.assertEqual(oversight.dispatch_block(j), "")
        j["plan"]["tasks"][0]["title"] = "B"                                                # edited after approval
        self.assertIn("changed after it was approved", oversight.dispatch_block(j))
        self.assertIn("changed after it was approved", oversight.dispatch_block({**j, "completed_tasks": [0]}, resuming=True))  # under way too (stabilization)
        self.assertEqual(oversight.dispatch_block(self.job()), "")                          # never needed the architect

    def test_dispatch_and_run_now_both_check(self):
        self.assertIn("oversight.dispatch_block(", (ROOT / "orchestrator" / "scripts" / "schedule_job.py").read_text())
        self.assertIn("oversight.dispatch_block(", (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text())

    def test_the_records_travel_between_computers(self):
        from orchestrator import job_sync
        for field in ("verification_required", "plan_approval"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS)
        import inspect
        self.assertIn('entry["verification"] = _trim_extra(job["verification"])', inspect.getsource(job_sync))   # synced on its own already


if __name__ == "__main__":
    unittest.main()


class PageTests(unittest.TestCase):
    def test_a_changed_plan_asks_to_be_approved_again_instead_of_offering_start(self):
        from orchestrator.web import server
        job = {"job_id": "j", "status": "planned", "approved": True, "verification_required": True, "plan": {"tasks": ["a"]}}
        oversight.approve(job, "architect")
        self.assertEqual(server.job_state(job)["next"]["action"], "schedule")
        job["plan"]["tasks"].append("b")
        st = server.job_state(job)
        self.assertEqual((st["label"], st["next"]["action"]), ("Approve again", "approve"))
        view = server.oversight_view(None, job)
        self.assertEqual((view["approved_by"], view["approval_current"], view["state"]), ("architect", False, "unavailable"))

    def test_the_plan_card_says_what_the_architect_did(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("Node.js required")
        app = ROOT / "orchestrator" / "web" / "static" / "app.js"
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s) }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function architectLineHtml('), src.indexOf('// ---- end job page links')), ctx);
console.log(JSON.stringify(vm.runInContext(process.argv[2], ctx)));"""
        cases = """[architectLineHtml({ state: 'approved', round: 2, verifier: 'gpt-5.5', approved_by: 'architect', approval_current: true }),
                    architectLineHtml({ state: 'approved', round: 1, approved_by: 'person', approval_current: false }),
                    architectLineHtml({ state: 'rejected', round: 2 }), architectLineHtml({ state: 'not_required' })]"""
        out = subprocess.run(["node", "-e", harness, str(app), cases], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        ok, changed, rejected, quiet = json.loads(out.stdout)
        self.assertIn("Senior Architect: Approved after one revision · gpt-5.5", ok)
        self.assertNotIn("approved by the architect", ok)
        self.assertNotIn("plan-flag", ok)
        self.assertIn("changed since it was approved", changed)
        self.assertIn("plan-flag", changed)
        self.assertIn("Rejected after one revision", rejected)
        self.assertEqual(quiet, "")
        self.assertIn("${architectLineHtml(data.oversight)}", app.read_text())
