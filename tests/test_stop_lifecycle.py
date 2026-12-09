"""Regression tests for the unified Stop / Pause run & job lifecycle across backend and Web UI."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from orchestrator import job_runs, oversight
from orchestrator.web import server as srv

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "orchestrator" / "web" / "static" / "app.js"
RUN_PROGRESS_JS = ROOT / "orchestrator" / "web" / "static" / "run-progress.js"


class StopLifecycleBackendTests(unittest.TestCase):
    def test_ptysession_stop_transitions_stopping_then_confirmed_stopped_with_result_and_job_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            (jobs / "job-1.json").write_text(json.dumps({
                "job_id": "job-1",
                "title": "Build feature",
                "status": "executing",
                "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]},
                "completed_tasks": ["T1"],
                "completed_task_indices": [0],
            }), encoding="utf-8")
            sess = srv.PtySession(
                "run-stop-1",
                "execute",
                "Execute · Build feature",
                [sys.executable, "-c", "import time; print('working', flush=True); time.sleep(30)"],
                root,
                dict(os.environ),
            )
            sess.job_id = "job-1"
            time.sleep(0.15)
            sess.stop(reason="user")
            # Immediately after stop(): stopping=True, stopped=False until process exit is confirmed.
            self.assertTrue(sess.stopping)
            self.assertFalse(sess.stopped)
            self.assertEqual(sess.stop_reason, "user")
            self.assertIsNotNone(sess.stop_requested_at)

            deadline = time.time() + 6
            while sess.running and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(sess.running)
            self.assertFalse(sess.stopping)
            self.assertTrue(sess.stopped)
            self.assertIsInstance(sess.result, dict)
            self.assertTrue(sess.result.get("partial"))

            saved_job = json.loads((jobs / "job-1.json").read_text(encoding="utf-8"))
            self.assertIsInstance(saved_job.get("paused_by_user"), dict)
            self.assertEqual(saved_job["paused_by_user"]["run_id"], "run-stop-1")
            self.assertEqual(saved_job["paused_by_user"]["reason"], "user")

    def test_job_state_distinguishes_stopping_paused_by_user_and_unexpected_interruption(self) -> None:
        stopping = srv.job_state(
            {"job_id": "j1", "status": "executing", "plan": {"tasks": [{"title": "T1"}]}},
            active_run={"id": "r1", "running": True, "stopping": True},
        )
        self.assertEqual(stopping["label"], "Stopping…")
        self.assertTrue(stopping["stopping"])

        paused_impl = srv.job_state({
            "job_id": "j2",
            "status": "executing",
            "paused_by_user": {"at": 1700000000.0, "action": "execute", "reason": "user"},
            "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]},
            "completed_tasks": ["T1"],
            "completed_task_indices": [0],
        })
        self.assertEqual(paused_impl["label"], "Paused by you")
        self.assertEqual(paused_impl["next"], {"action": "resume", "label": "Resume run"})
        self.assertIn("1 of 2 tasks completed", paused_impl["reason"])
        self.assertIn("Saved work is available", paused_impl["reason"])

        paused_plan = srv.job_state({
            "job_id": "j3",
            "status": "planning",
            "paused_by_user": {"at": 1700000000.0, "action": "revise", "reason": "user"},
            "plan": {"tasks": [{"title": "T1"}]},
        })
        self.assertEqual(paused_plan["label"], "Paused by you")
        self.assertEqual(paused_plan["next"]["action"], "revise")
        self.assertEqual(paused_plan["next"]["label"], "Resume run")
        self.assertTrue(paused_plan["next"]["params"]["change"])
        self.assertNotIn("Saved work is available", paused_plan["reason"])

        paused_new_job = srv.job_state({
            "job_id": "j3b",
            "status": "planning",
            "paused_by_user": {"at": 1700000000.0, "action": "new_job", "reason": "user"},
        })
        self.assertEqual(paused_new_job["next"]["action"], "revise")
        self.assertEqual(paused_new_job["next"]["label"], "Resume run")
        self.assertTrue(paused_new_job["next"]["params"]["change"])

        paused_epic = srv.job_state({
            "job_id": "j3c",
            "status": "backlog",
            "paused_by_user": {"at": 1700000000.0, "action": "plan_epic", "params": {"epic": "epic-1"}, "reason": "user"},
        })
        self.assertEqual(paused_epic["next"], {"action": "plan_epic", "label": "Resume run", "params": {"epic": "epic-1"}})

        paused_debug = srv.job_state({
            "job_id": "j4",
            "status": "debugging",
            "paused_by_user": {"at": 1700000000.0, "action": "debug", "params": {"feedback": "keep"}, "reason": "user"},
        })
        self.assertEqual(paused_debug["next"], {"action": "debug", "label": "Resume run", "params": {"feedback": "keep"}})

        paused_verify = srv.job_state({
            "job_id": "j4b",
            "status": "verifying",
            "paused_by_user": {"at": 1700000000.0, "action": "visual_check", "reason": "user"},
        })
        self.assertEqual(paused_verify["next"], {"action": "visual_check", "label": "Resume run"})

        # Resource blocker after/without manual pause yields single primary status "Run interrupted"
        # with work_remaining + technical_details instead of contradicting "Paused by you".
        usage_interrupted = srv.job_state({
            "job_id": "j6",
            "status": "human-needed",
            "paused_by_user": {"at": 1700000000.0, "action": "execute", "reason": "user"},
            "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "at": 1700000100.0},
            "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]},
            "completed_tasks": ["T1"],
            "completed_task_indices": [0],
            "verification": {
                "status": "concerns",
                "comments": "Raw dump-NOT_RUN comments here",
                "remaining_work": ["Resolve 128 missing textures", "Verify NPC spawns"],
            },
        })
        self.assertEqual(usage_interrupted["label"], "Run interrupted")
        self.assertEqual(usage_interrupted["blocker_headline"], "AI usage limit reached")
        self.assertEqual(usage_interrupted["progress_summary"], "Task 2 of 2 · Progress saved")
        self.assertEqual(usage_interrupted["next"]["label"], "Resume run")
        self.assertIn("Resolve 128 missing textures", usage_interrupted["work_remaining"])
        self.assertIn("Raw dump-NOT_RUN comments here", usage_interrupted["technical_details"])
        self.assertEqual(usage_interrupted["issues"], [])

        interrupted = srv.job_state({
            "job_id": "j5",
            "status": "executing",
            "plan": {"tasks": [{"title": "T1"}]},
        })
        self.assertEqual(interrupted["label"], "Interrupted")

    def test_oversight_blocks_auto_dispatch_when_paused_by_user(self) -> None:
        job = {"job_id": "j-pause", "status": "planned", "paused_by_user": {"at": 1.0, "reason": "user"}}
        self.assertIn("Paused by you", oversight.dispatch_block(job, resuming=False))
        self.assertEqual(oversight.dispatch_block(job, resuming=True), "")

    def test_job_runs_and_run_history_preserve_stop_context_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / ".orchestrator"
            (runtime / "logs" / "ui").mkdir(parents=True)
            log_file = runtime / "logs" / "ui" / "20261208-181400-abc123-execute.log"
            log_file.write_text("line\n", encoding="utf-8")
            job_runs.record(runtime, {
                "id": "20261208-181400-abc123",
                "action": "execute",
                "title": "Execute · Feature",
                "job": "j1",
                "started": 100.0,
                "ended": 150.0,
                "exit_code": -15,
                "stopped": True,
                "stop_reason": "user",
                "stop_requested_at": 148.0,
                "result": {"partial": True, "tone": "attention"},
                "progress": {"percent": 50, "stage": "build", "metrics": {"tasks_done": 1, "tasks_total": 2}},
            })
            hist = srv.run_history(root, limit=10)
            self.assertEqual(len(hist), 1)
            self.assertTrue(hist[0]["stopped"])
            self.assertEqual(hist[0]["stop_reason"], "user")
            self.assertEqual(hist[0]["progress"]["percent"], 50)
            self.assertEqual(hist[0]["progress"]["metrics"]["tasks_done"], 1)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class StopLifecycleJsTests(unittest.TestCase):
    def test_run_progress_freezes_bar_and_renders_stopping_and_static_paused_orb(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const ctx = { window: {}, globalThis: {} };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const RPV = ctx.window.RunProgressView;

const stoppingState = RPV.computeProgress({ running: true, stopping: true, progress: { percent: 45, retrying: true } });
const stoppingOrb = RPV.orbState({ running: true, stopping: true });
const pausedOrbHtml = RPV.renderOrb({ running: false, stopped: true });
const details = RPV.renderDetails({
  running: false,
  stopped: true,
  progress: { percent: 50, metrics: { tasks_done: 1, tasks_total: 2 } },
}, (s) => String(s));

console.log(JSON.stringify({ stoppingState, stoppingOrb, pausedOrbHtml, details }));
"""
        proc = subprocess.run(["node", "-e", script, str(RUN_PROGRESS_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        out = json.loads(proc.stdout)
        self.assertFalse(out["stoppingState"]["indeterminate"])
        self.assertFalse(out["stoppingState"]["retrying"])
        self.assertEqual(out["stoppingState"]["percent"], 45)
        self.assertEqual(out["stoppingOrb"], "stopping")
        self.assertIn("is-static", out["pausedOrbHtml"])
        self.assertIn("#i-pause", out["pausedOrbHtml"])
        self.assertIn("1/2 tasks", out["details"])

    def test_run_status_renders_paused_by_you_with_backend_cta_and_no_failure_tone(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');
const rpvSrc = fs.readFileSync(process.argv[2], 'utf8');

const ctx = {
  window: {}, globalThis: {},
  esc: (s) => String(s ?? ''),
  act: (a, p) => `data-action="${a}" data-params='${JSON.stringify(p || {})}'`,
  stoppingRuns: new Set(),
  planMade: () => false,
};
vm.createContext(ctx);
vm.runInContext(rpvSrc, ctx);
ctx.RunProgressView = ctx.window.RunProgressView;
const fnStart = appSrc.indexOf('function runStatus(');
const fnEnd = appSrc.indexOf('function nextStep(', fnStart);
vm.runInContext(appSrc.slice(fnStart, fnEnd), ctx);

const html = ctx.runStatus(
  {
    id: 'run-1',
    action: 'execute',
    job: 'job-1',
    running: false,
    stopped: true,
    stop_reason: 'user',
    ended: 1700000000,
    progress: { percent: 50, metrics: { tasks_done: 1, tasks_total: 2 } },
  },
  null,
  {
    state: {
      label: 'Paused by you',
      reason: '1 of 2 tasks completed. Task 2 was interrupted. Saved work is available when you resume.',
      next: { action: 'resume', label: 'Resume job' },
    },
  }
);
console.log(html);
"""
        proc = subprocess.run(["node", "-e", script, str(APP_JS), str(RUN_PROGRESS_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        html = proc.stdout
        self.assertIn("Paused by you", html)
        self.assertIn("Resume job", html)
        self.assertIn("Back to job", html)
        self.assertIn("1/2 tasks", html)
        self.assertIn("#i-pause", html)
        self.assertNotIn("banner failed", html)

    def test_run_status_reads_api_summary_state_and_update_run_status_excludes_stopped_from_run_failed(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');
const rpvSrc = fs.readFileSync(process.argv[2], 'utf8');

const ctx = {
  window: {}, globalThis: {},
  esc: (s) => String(s ?? ''),
  act: (a, p) => `data-action="${a}" data-params='${JSON.stringify(p || {})}'`,
  stoppingRuns: new Set(),
  planMade: () => false,
};
vm.createContext(ctx);
vm.runInContext(rpvSrc, ctx);
ctx.RunProgressView = ctx.window.RunProgressView;
const fnStart = appSrc.indexOf('function runStatus(');
const fnEnd = appSrc.indexOf('function nextStep(', fnStart);
vm.runInContext(appSrc.slice(fnStart, fnEnd), ctx);

        const html = ctx.runStatus(
          { id: 'run-api', action: 'new_job', job: 'job-plan', running: false, stopped: true, stop_reason: 'user' },
          null,
          { summary: { state: { label: 'Paused by you', reason: 'Planning paused.', paused_by_user: { run_id: 'run-api' }, next: { action: 'revise', label: 'Resume planning', params: { change: 'keep' } } } } }
        );
        const staleHtml = ctx.runStatus(
          { id: 'run-old', action: 'execute', job: 'job-done', running: false, stopped: true, stop_reason: 'user' },
          null,
          { summary: { state: { label: 'Completed', reason: 'Finished.' } } }
        );
        const pendingHtml = ctx.runStatus(
          { id: 'run-pending', action: 'new_job', running: false, stopped: true, stop_reason: 'user' },
          null,
          null
        );
        const updateFn = appSrc.slice(appSrc.indexOf('function updateRunStatus('), appSrc.indexOf('function updateRunStatus(') + 1200);
        console.log(JSON.stringify({ html, staleHtml, pendingHtml, hasStoppedGuard: updateFn.includes('r.exit_code !== 0 && !r.stopped') }));
        """
        proc = subprocess.run(["node", "-e", script, str(APP_JS), str(RUN_PROGRESS_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        out = json.loads(proc.stdout)
        self.assertIn("Resume planning", out["html"])
        self.assertIn("Planning paused.", out["html"])
        self.assertIn("View job", out["staleHtml"])
        self.assertNotIn("Resume job", out["staleHtml"])
        self.assertIn('data-unfinished-plan="run-pending"', out["pendingHtml"])
        self.assertTrue(out["hasStoppedGuard"])

    def test_sync_payload_includes_stop_metadata_and_parts_tick_skips_paused_jobs(self) -> None:
        payload = job_runs._clean_sync_run({
            "id": "20261208-181400-abc123",
            "action": "execute",
            "job": "j1",
            "stopped": True,
            "stop_reason": "user",
            "stop_requested_at": 1700000000.0,
            "partial": True,
            "progress": {"percent": 40},
        })
        self.assertEqual(payload["stop_reason"], "user")
        self.assertEqual(payload["stop_requested_at"], 1700000000.0)
        self.assertTrue(payload["partial"])
        self.assertEqual(payload["progress"]["percent"], 40)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            (jobs / "parent.json").write_text(json.dumps({
                "job_id": "parent", "title": "Parent", "status": "decomposed",
                "outcome": {"parts": ["p1"]}, "parts": ["p1"],
            }), encoding="utf-8")
            (jobs / "p1.json").write_text(json.dumps({
                "job_id": "p1", "title": "Part 1", "status": "backlog",
                "part_of": {"id": "parent", "number": 1},
                "paused_by_user": {"at": 1.0, "reason": "user"},
            }), encoding="utf-8")
            import types
            fake_server = types.SimpleNamespace(root=root, sessions=srv.SessionManager(), _publishing_jobs=set())
            started = srv.UIServer.parts_tick(fake_server)
            self.assertEqual(started, [])


class InterruptedRunCorrectiveTests(unittest.TestCase):
    def test_manual_pause_before_and_after_quota_interruption(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            base_job = {
                "job_id": "j-pause-order",
                "status": "human-needed",
                "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                "plan": {"tasks": [{"title": "T1"}]},
            }
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={"free_ai_exhausted": True, "unconnected_free_providers": [], "recovery_alternatives": []}):
                before = srv.job_state({**base_job, "paused_by_user": {"at": 100.0, "reason": "user"}}, root=root)
                self.assertEqual(before["label"], "Run interrupted")
                self.assertEqual(before["primary_cta"], "connect_ai")

                after = srv.job_state({**base_job, "paused_by_user": {"at": 300.0, "reason": "user"}}, root=root)
                self.assertEqual(after["label"], "Paused by you")
                self.assertNotIn("free_ai_exhausted", after)

    def test_cleared_quota_blocker_and_no_saved_progress_claim(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            job = {
                "job_id": "j-cleared",
                "status": "human-needed",
                "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                "plan": {"tasks": [{"title": "T1"}]},
            }
            with patch.object(blockers, "is_cleared", return_value=True):
                st = srv.job_state(job, root=root)
            self.assertEqual(st["label"], "Blocker cleared")
            self.assertEqual(st["next"]["action"], "resume")
            self.assertNotIn("Progress saved", st.get("reason", ""))

            # Without saved work/checkpoint, Run interrupted must not claim Progress saved.
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={"free_ai_exhausted": True, "unconnected_free_providers": [], "recovery_alternatives": []}):
                st_no_cp = srv.job_state(job, root=root)
            self.assertNotIn("Progress saved", st_no_cp.get("progress_summary", ""))

            # With a checkpoint, Progress saved is shown.
            job_with_cp = {**job, "handoff_checkpoint": {"git_revision": "abc123"}}
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={"free_ai_exhausted": True, "unconnected_free_providers": [], "recovery_alternatives": []}):
                st_cp = srv.job_state(job_with_cp, root=root)
            self.assertIn("Progress saved", st_cp.get("progress_summary", ""))

    def test_eligible_model_and_machine_restriction_derive_primary_cta(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            job = {
                "job_id": "j-elig",
                "status": "human-needed",
                "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                "allowed_machines": ["studio"],
                "plan": {"tasks": [{"title": "T1"}]},
            }
            # Another eligible model available -> primary CTA is resume
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={}):
                st_ready = srv.job_state(job, root=root)
            self.assertEqual(st_ready["label"], "Run interrupted")
            self.assertEqual(st_ready["primary_cta"], "resume")
            self.assertEqual(st_ready["next"]["label"], "Resume run")

            # Machine restricted -> primary CTA is machine_restricted, no local resume
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={
                     "free_ai_exhausted": True, "machine_restricted": True,
                     "recovery_alternatives": [], "unconnected_free_providers": [],
                 }):
                st_mach = srv.job_state(job, root=root)
            self.assertEqual(st_mach["primary_cta"], "machine_restricted")
            self.assertTrue(st_mach["machine_restricted"])
            self.assertIsNone(st_mach["next"])
            self.assertIn("studio", st_mach["reason"])

    def test_interrupted_planning_execution_and_verification_preserve_stage_and_params(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={}):
                plan_st = srv.job_state({
                    "job_id": "j-plan",
                    "status": "planning",
                    "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                    "interrupted_run": {"at": 200.0, "action": "revise", "params": {"change": "Keep auth scope"}},
                }, root=root)
                self.assertEqual(plan_st["next"]["action"], "revise")
                self.assertEqual(plan_st["next"]["params"]["change"], "Keep auth scope")

                exec_st = srv.job_state({
                    "job_id": "j-exec",
                    "status": "executing",
                    "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                    "interrupted_run": {"at": 200.0, "action": "resume"},
                }, root=root)
                self.assertEqual(exec_st["next"]["action"], "resume")

                ver_st = srv.job_state({
                    "job_id": "j-ver",
                    "status": "verifying",
                    "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0},
                    "interrupted_run": {"at": 200.0, "action": "visual_check"},
                }, root=root)
                self.assertEqual(ver_st["next"]["action"], "visual_check")

    def test_resource_interruption_with_unresolved_review_concerns_auto_revises_on_clear(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers
        import types

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            job_file = jobs / "j-rev.json"
            job_file.write_text(json.dumps({
                "job_id": "j-rev",
                "title": "Fix spawns",
                "status": "human-needed",
                "blocker": {"kind": "usage_limit", "title": "AI usage limit reached", "detail": "Quota hit", "at": 200.0, "until": 100.0},
                "verification": {
                    "status": "concerns",
                    "comments": "Raw technical diagnostics about manifest paths.",
                    "remaining_work": ["Resolve missing textures", "Verify NPC spawns"],
                },
                "plan": {"tasks": [{"title": "T1"}]},
            }), encoding="utf-8")

            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={
                     "free_ai_exhausted": True, "unconnected_free_providers": [],
                     "recovery_alternatives": [{"action": "ollama_models", "label": "Use local Ollama"}],
                 }):
                st = srv.job_state(json.loads(job_file.read_text()), root=root)
            self.assertEqual(st["work_remaining"], ["Resolve missing textures", "Verify NPC spawns"])
            self.assertIn("Raw technical diagnostics", st["technical_details"])
            self.assertEqual(st["next"]["action"], "revise")

            started_actions = []
            fake_sessions = types.SimpleNamespace(
                running_job_ids=lambda: set(),
                start=lambda action, title, argv, cwd, env, log_dir: (
                    started_actions.append((action, argv)) or types.SimpleNamespace(job_id=None, job_title=None)
                ),
            )
            fake_server = types.SimpleNamespace(
                sessions=fake_sessions,
                _publishing_jobs=set(),
                child_env=lambda: {},
                audit=types.SimpleNamespace(record=lambda *a, **kw: None),
            )
            with patch.object(blockers, "is_cleared", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
            self.assertEqual(resumed, ["j-rev"])
            self.assertEqual(started_actions[0][0], "revise")

            # If human decision is genuinely required, resume_cleared_jobs does not auto-resume.
            data = json.loads(job_file.read_text())
            data["human_clarification_question"] = "Should we drop offline mode?"
            job_file.write_text(json.dumps(data), encoding="utf-8")
            started_actions.clear()
            with patch.object(blockers, "is_cleared", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed_human = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
            self.assertEqual(resumed_human, [])


if __name__ == "__main__":
    unittest.main()
