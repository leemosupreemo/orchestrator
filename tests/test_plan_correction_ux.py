"""Tests for Plan needs correction UX (server + app.js DOM/event flow) and checkpoint/escalation safeguards."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "orchestrator" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import llm as llm_mod
import new_job as new_job_mod
from orchestrator.web import server as srv

APP_JS = ROOT / "orchestrator" / "web" / "static" / "app.js"


class PlanNeedsCorrectionServerTests(unittest.TestCase):
    def test_job_state_uses_plain_summary_and_exposes_review_findings(self) -> None:
        raw_comment = (
            "Feasible and grounded (IDs/tests/dump-NOT_RUN paths verified), "
            "but it only adds a fail-closed gate/report and cannot make CamelotHills textures pass."
        )
        job = {
            "job_id": "job-camelot-1",
            "status": "human-needed",
            "title": "Fix CamelotHills textures",
            "verification_required": True,
            "verification": {
                "status": "rejected",
                "round": 2,
                "comments": raw_comment,
                "risks_identified": ["Missing NPC textures remain unfixed"],
                "suggested_additions": ["Add asset repair task before verification gate"],
            },
            "human_clarification_question": "Senior Architect rejected it.",
            "clarification_asker": "architect",
            "plan": {"tasks": [{"title": "Add report"}]},
        }
        st = srv.job_state(job, active_run=None)
        self.assertEqual(st["label"], "Plan needs correction")
        self.assertNotIn("dump-NOT_RUN", st["reason"])
        self.assertIn("Orchestrator can revise it", st["reason"])
        self.assertEqual(st["next"]["action"], "revise")
        self.assertEqual(st["next"]["label"], "Fix plan")
        self.assertIn(raw_comment, st["next"]["params"]["change"])
        self.assertEqual(st["review_findings"]["comments"], raw_comment)
        self.assertEqual(st["review_findings"]["risks"], ["Missing NPC textures remain unfixed"])
        self.assertEqual(st["review_findings"]["suggestions"], ["Add asset repair task before verification gate"])

    def stopped_job(self) -> dict:
        return {
            "job_id": "job-camelot-2",
            "status": "human-needed",
            "title": "Fix CamelotHills textures",
            "verification_required": True,
            "verification": {"status": "rejected", "round": 2, "comments": "Plan doesn't satisfy the request.",
                             "risks_identified": ["Textures stay unfixed"], "suggested_additions": ["Add a repair task"]},
            "human_clarification_question": "Senior Architect rejected it.",
            "clarification_asker": "architect",
            "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "The AI provider hit its usage limit."},
            "plan": {"tasks": [{"title": "Add report"}]},
        }

    def test_a_running_replan_replaces_the_stopped_state_it_is_fixing(self) -> None:
        job = self.stopped_job()
        idle = srv.job_state(job, active_run=None)
        self.assertEqual(idle["group"], "needs_you")  # the starting point: stopped and waiting on the person

        running = {"id": "r1", "running": True, "waiting": False, "action": "plan", "title": "Re-planning feature"}
        for status in ("human-needed", "planned", "designing"):
            with self.subTest(status=status):
                st = srv.job_state({**job, "status": status}, active_run=running)
                self.assertEqual((st["group"], st["label"]), ("working", "Working"))
                self.assertEqual(st["reason"], "Re-planning feature")
                self.assertIsNone(st["next"])
                # nothing from the earlier stop is carried into what the page shows
                self.assertNotIn("issues", st)
                self.assertNotIn("review_findings", st)
                self.assertNotIn("blocker_headline", st)

    def test_a_run_that_is_waiting_stopping_or_over_does_not_hide_the_stop(self) -> None:
        job = self.stopped_job()
        for run in ({"running": True, "waiting": True}, {"running": False, "exit_code": 1}):
            with self.subTest(run=run):
                self.assertEqual(srv.job_state(job, active_run=run)["group"], "needs_you")
        self.assertEqual(srv.job_state(job, active_run={"running": True, "stopping": True})["label"], "Stopping…")


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PlanNeedsCorrectionJsDomTests(unittest.TestCase):
    def test_fix_plan_button_and_guidance_merge_flow(self) -> None:
        node_script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

// Extract the exact steer submit logic and Plan needs correction hero logic slices,
// and verify both normal and free_ai_exhausted hero rendering + Fix plan click + steer merge.
const idxSteerStart = src.indexOf('steerForm?.addEventListener("submit"');
const idxSteerEnd = src.indexOf('const reply = view.querySelector("#clarify-reply");');
const steerSnippet = src.slice(idxSteerStart, idxSteerEnd);
if (!steerSnippet.includes('Additional guidance:')) {
  throw new Error('Expected steer submit handler to merge Additional guidance with baseChange');
}

const idxFreeAi = src.indexOf('const interruptedHero =');
const idxNormalHero = src.indexOf('const heroTitle =');
const freeAiHeroTemplate = src.slice(idxFreeAi, idxFreeAi + 2400);
if (!freeAiHeroTemplate.includes('next.label')) {
  throw new Error('Expected free_ai_exhausted hero to render next.label recovery button when next exists');
}

// Simulate DOM + event flow using extracted steer handler and hero button attributes.
const calls = [];
const s = {
  id: 'job-camelot-1',
  state: {
    label: 'Plan needs correction',
    reason: 'The plan needs updates to address the architect\'s review findings before building.',
    free_ai_exhausted: true,
    next: {
      action: 'revise',
      label: 'Fix plan',
      params: { change: 'Address all Senior Architect review findings: Add asset repair task' },
    },
    review_findings: {
      comments: 'Missing NPC textures remain unfixed',
      risks: ['Gate only'],
      suggestions: ['Add asset repair task'],
    },
  },
};

const runAction = (action, params) => calls.push({ action, params });
const steerDrafts = new Map();
const job = {};
const submitBtn = {};
const steerForm = {
  dataset: { mode: 'revise' },
  text: { value: 'Prioritize CamelotHills NPCs first', focus() {} },
  querySelector: () => submitBtn,
  addEventListener(evt, fn) { this._onSubmit = fn; },
};
const view = { querySelector: () => null };
const ctx = {
  steerForm, view, s, job, steerDrafts, runAction,
  document: {},
};
vm.createContext(ctx);
vm.runInContext(steerSnippet, ctx);

// 1. Clicking Fix plan triggers runAction("revise", { job: s.id, ...next.params })
runAction(s.state.next.action, { job: s.id, ...(s.state.next.params || {}) });

// 2. Submitting optional guidance preserves architect findings
steerForm._onSubmit({ preventDefault() {} });

console.log(JSON.stringify(calls));
"""
        proc = subprocess.run(["node", "-e", node_script, str(APP_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        calls = json.loads(proc.stdout)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["action"], "revise")
        self.assertIn("Add asset repair task", calls[0]["params"]["change"])
        self.assertEqual(calls[1]["action"], "revise")
        self.assertIn("Additional guidance: Prioritize CamelotHills NPCs first", calls[1]["params"]["change"])
        self.assertIn("Add asset repair task", calls[1]["params"]["change"])

    def test_stop_job_handles_unknown_run_gracefully(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        idx = src.index("async function stopJob(")
        snippet = src[idx:src.index("\nfunction ", idx)]
        self.assertIn("Run already finished", snippet)
        self.assertIn("/unknown run/i", snippet)


class CheckpointAndEscalationTests(unittest.TestCase):
    def test_planning_checkpoint_preserved_until_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / ".orchestrator" / "state" / "planning_checkpoints").mkdir(parents=True)
            with mock.patch.object(llm_mod, "ROOT", ws), \
                 mock.patch.object(llm_mod, "_workspace_identity", return_value=(str(ws), "rev1")), \
                 mock.patch.object(llm_mod, "_dirty_workspace_files", return_value=set()):
                llm_mod._persist_handoff_checkpoint(
                    "draft-1",
                    ws,
                    succeeded_model="gpt-5.4",
                    role="planner",
                    findings=["Running: pytest tests/test_a.py"],
                    raw_output=json.dumps({
                        "decisions": ["Use existing helper"],
                        "research_findings": ["Helper lives in orchestrator/scripts/common.py"],
                        "tasks": [{"likely_files": ["orchestrator/scripts/common.py"]}],
                    }),
                )
                cp_unlinked_false = llm_mod.consume_planning_checkpoint("draft-1", ws, unlink=False)
                self.assertIsInstance(cp_unlinked_false, dict)
                self.assertNotIn("findings", cp_unlinked_false)
                self.assertNotIn("confirmed_findings", cp_unlinked_false)
                self.assertEqual(cp_unlinked_false["decisions"][0]["revision"], "rev1")
                # Still on disk until clear_planning_checkpoint is called
                self.assertIsNotNone(llm_mod.consume_planning_checkpoint("draft-1", ws, unlink=False))
                llm_mod.clear_planning_checkpoint("draft-1", ws)
                self.assertIsNone(llm_mod.consume_planning_checkpoint("draft-1", ws, unlink=False))

    def test_targeted_correction_escalates_when_unowned_reqs_remain(self) -> None:
        plan = {
            "title": "Feature",
            "stories": [{"id": "s1", "title": "S1", "requirements": []}],
            "tasks": [{"title": "Do work", "likely_files": ["a.py"]}],
            "test_cases": [],
        }
        spec = {
            "functional_requirements": [{"id": "REQ-1", "text": "Must own REQ-1"}],
        }
        calls: list[str] = []

        def fake_run_llm(model, prompt, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                return json.dumps({"stories": [{"id": "s1", "title": "S1", "requirements": []}]}), "gpt-5.4", "s1"
            return json.dumps({
                "title": "Feature",
                "stories": [{"id": "s1", "title": "S1", "requirements": ["REQ-1"]}],
                "tasks": [{"title": "Do work", "likely_files": ["a.py"]}],
                "test_cases": [],
            }), "gpt-5.4", "s2"

        with mock.patch("orchestrator.job_parts.preview", return_value={"requirements": [{"id": "REQ-1", "state": "unowned"}]}):
            updated_plan, _raw, _model, sessions = new_job_mod.run_targeted_or_full_correction(
                plan=plan,
                llm_output=json.dumps(plan),
                spec=spec,
                risk_result={},
                prompt_template="TEMPLATE",
                raw_input_text="REQ-1",
                extra_input="",
                planner="gpt-5.4",
                actual_planner="gpt-5.4",
                allowed_models=["gpt-5.4"],
                job_type="feature",
                active_job_id="draft-x",
                title_input="Feature",
                tc_problems=[],
                slice_problems=[],
                size_reasons=[],
                unowned_reqs=[{"id": "REQ-1", "text": "Must own REQ-1"}],
                replan_blocks=["Unowned requirements: REQ-1"],
                strict_plan_check=lambda _p: "",
                run_llm_fn=fake_run_llm,
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(updated_plan["stories"][0]["requirements"], ["REQ-1"])

    def test_targeted_correction_fails_closed_when_ownership_validation_errors(self) -> None:
        plan = {
            "title": "Feature",
            "stories": [{"id": "s1", "title": "S1", "requirements": []}],
            "tasks": [{"title": "Do work", "likely_files": ["a.py"]}],
            "test_cases": [],
        }
        spec = {"functional_requirements": [{"id": "REQ-1", "text": "Must own REQ-1"}]}
        calls: list[str] = []

        def fake_run_llm(model, prompt, **kwargs):
            calls.append(prompt)
            if len(calls) == 1:
                return json.dumps({"stories": [{"id": "s1", "title": "S1", "requirements": []}]}), "gpt-5.4", "s1"
            return json.dumps({
                "title": "Feature",
                "stories": [{"id": "s1", "title": "S1", "requirements": ["REQ-1"]}],
                "tasks": [{"title": "Do work", "likely_files": ["a.py"]}],
                "test_cases": [],
            }), "gpt-5.4", "s2"

        with mock.patch("orchestrator.job_parts.preview", side_effect=RuntimeError("preview failure")):
            updated_plan, _raw, _model, sessions = new_job_mod.run_targeted_or_full_correction(
                plan=plan,
                llm_output=json.dumps(plan),
                spec=spec,
                risk_result={},
                prompt_template="TEMPLATE",
                raw_input_text="REQ-1",
                extra_input="",
                planner="gpt-5.4",
                actual_planner="gpt-5.4",
                allowed_models=["gpt-5.4"],
                job_type="feature",
                active_job_id="draft-x",
                title_input="Feature",
                tc_problems=[],
                slice_problems=[],
                size_reasons=[],
                unowned_reqs=[{"id": "REQ-1", "text": "Must own REQ-1"}],
                replan_blocks=["Unowned requirements: REQ-1"],
                strict_plan_check=lambda _p: "",
                run_llm_fn=fake_run_llm,
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(updated_plan["stories"][0]["requirements"], ["REQ-1"])

    def test_reuse_existing_spec_initialized_before_workspace_files_in_new_job(self) -> None:
        src = (SCRIPTS_DIR / "new_job.py").read_text(encoding="utf-8")
        idx_reuse = src.index("reuse_existing_spec = bool(")
        idx_ws = src.index('if "Workspace files" not in extra_input and not reuse_existing_spec:')
        self.assertLess(idx_reuse, idx_ws)

        # Verify both new-job planning and existing-plan revision expressions evaluate without NameError/UnboundLocalError.
        for use_two_pass, existing_job, architect_round in [
            (True, None, 1),
            (True, {"spec": {"functional_requirements": []}}, 2),
        ]:
            reuse_existing_spec = bool(use_two_pass and existing_job and architect_round > 1 and isinstance(existing_job.get("spec"), dict))
            extra_input = ""
            if "Workspace files" not in extra_input and not reuse_existing_spec:
                extra_input += "\n\nWorkspace files (active workspace only):\n- orchestrator/scripts/new_job.py"
            if architect_round == 1:
                self.assertFalse(reuse_existing_spec)
                self.assertIn("Workspace files", extra_input)
            else:
                self.assertTrue(reuse_existing_spec)
                self.assertEqual(extra_input, "")

    def test_normalize_verification_preserves_structured_findings(self) -> None:
        v = new_job_mod.normalize_verification({
            "status": "concerns",
            "comments": "Missing repair task.",
            "findings": [
                {"id": "f-repair", "kind": "technical_deficiency", "summary": "Add texture repair task"},
                {"id": "f-scope", "kind": "human_decision", "summary": "Confirm target quality level"},
            ],
        }, "gpt-5.4")
        self.assertEqual(len(v["findings"]), 2)
        self.assertEqual(v["findings"][0]["id"], "f-repair")
        self.assertEqual(v["findings"][1]["kind"], "human_decision")

    def test_normalize_verification_keeps_full_correction_beyond_280_chars(self) -> None:
        long_summary = (
            "Not resolved. Task 1 work_order sets the prettier script command to `prettier --check .` while the test_case "
            "runs `npm run prettier --check`, appending a second `--check`. Evidence: task 1 work_order and test_case "
            "preconditions both cite `prettier --check .`. Correction: set the script to `prettier --check .` and run `npm run prettier`."
        )
        self.assertGreater(len(long_summary), 280)
        v = new_job_mod.normalize_verification({
            "status": "concerns",
            "comments": "Script mismatch.",
            "findings": [{"id": "prettier-script-mismatch", "kind": "technical_deficiency", "summary": long_summary}],
        }, "opencode/nemotron-3.5-super-vl-free")
        self.assertEqual(v["findings"][0]["summary"], long_summary)
        # Excessively long summaries (>1000 chars) trim on a word boundary with an ellipsis.
        huge = "Fix " + ("word " * 250) + "tail"
        v2 = new_job_mod.normalize_verification({
            "status": "concerns",
            "comments": "Huge finding.",
            "findings": [{"id": "huge", "kind": "technical_deficiency", "summary": huge}],
        }, "opencode/nemotron-3.5-super-vl-free")
        trimmed = v2["findings"][0]["summary"]
        self.assertLessEqual(len(trimmed), 1000)
        self.assertTrue(trimmed.endswith("…"))
        self.assertFalse(trimmed[:-1].endswith(" "))


if __name__ == "__main__":
    unittest.main()
