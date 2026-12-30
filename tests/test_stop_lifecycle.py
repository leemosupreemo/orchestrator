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


# A process that needs a second to stop, so a test can see it stopping however busy the computer is.
TAKES_A_MOMENT_TO_STOP = """import pathlib, signal, sys, time
def leave(*_):
    time.sleep(1)
    sys.exit(0)
for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(s, leave)
pathlib.Path(sys.argv[1]).touch()
time.sleep(30)"""


class StopLifecycleBackendTests(unittest.TestCase):
    def test_stop_ends_a_model_in_its_own_group_and_its_descendant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaf = ("import pathlib,sys,time; "
                    "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(2); "
                    "pathlib.Path(sys.argv[2]).write_text('late')")
            model = ("import pathlib,subprocess,sys,time; "
                     "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3]]); "
                     "time.sleep(2); pathlib.Path(sys.argv[4]).write_text('late')")
            parent = ("import subprocess,sys,time; "
                      "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]], "
                      "start_new_session=True); time.sleep(30)")
            ready, late, model_late = root / "ready", root / "late", root / "model-late"
            sess = srv.PtySession("tree-stop", "execute", "Stop process tree",
                                  [sys.executable, "-c", parent, model, leaf, str(ready), str(late), str(model_late)],
                                  root, dict(os.environ))
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "model descendant did not start")
                self.assertGreaterEqual(len(sess._descendants()), 2)
                sess.stop(reason="user")
                deadline = time.monotonic() + 10
                while sess.running and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(sess.running, "controller did not stop")
                time.sleep(2.2)
                self.assertFalse(late.exists(), "a stopped model descendant continued and produced a late result")
                self.assertFalse(model_late.exists(), "the stopped model continued in its separate process group")
            finally:
                if sess.running:
                    sess.stop(reason="user")

    def test_ptysession_stop_transitions_stopping_then_confirmed_stopped_with_result_and_job_pause(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:  # the run's last files can land as it is removed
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
                [sys.executable, "-c", TAKES_A_MOMENT_TO_STOP, str(root / "ready")],
                root,
                dict(os.environ),
            )
            sess.job_id = "job-1"
            deadline = time.time() + 20
            while not (root / "ready").exists() and time.time() < deadline:
                time.sleep(0.02)
            sess.stop(reason="user")
            # Immediately after stop(): stopping=True, stopped=False until process exit is confirmed.
            self.assertTrue(sess.stopping)
            self.assertFalse(sess.stopped)
            self.assertEqual(sess.stop_reason, "user")
            self.assertIsNotNone(sess.stop_requested_at)

            deadline = time.time() + 20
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
        self.assertEqual(len(usage_interrupted["issues"]), 1)
        self.assertEqual(usage_interrupted["issues"][0]["title"], "Usage limit reached")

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
const stoppingOrb = RPV.runActivity({ running: true, stopping: true });
const pausedOrbHtml = RPV.renderHero(RPV.runActivity({ running: false, stopped: true }));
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
        self.assertNotIn("indeterminate", out["stoppingState"])  # there is no looping bar any more
        self.assertEqual(out["stoppingState"]["activity"], "stopping")
        self.assertEqual(out["stoppingState"]["percent"], 45)
        self.assertEqual(out["stoppingOrb"], "stopping")
        self.assertNotIn("run-spin", out["pausedOrbHtml"])
        self.assertIn("#i-pause", out["pausedOrbHtml"])
        self.assertIn('value="50"', out["details"])

    def test_run_status_renders_paused_by_you_with_backend_cta_and_no_failure_tone(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');
const rpvSrc = fs.readFileSync(process.argv[2], 'utf8');

const Html = (require(require('path').join(require('path').dirname(process.argv[1]), 'html.js')), globalThis.Html);
const ctx = {
  Html, window: {}, globalThis: {},
  esc: (s) => String(s ?? ''),
  act: (a, p) => `data-action="${a}" data-params='${JSON.stringify(p || {})}'`,
  stoppingRuns: new Set(),
  planMade: () => false, state: {},
};
vm.createContext(ctx);
vm.runInContext(rpvSrc, ctx);
ctx.globalThis.RunProgressView = ctx.RunProgressView = ctx.window.RunProgressView;
const fnStart = appSrc.indexOf('function runDuration(');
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
        self.assertIn("Stopped by you", html)
        self.assertNotIn("Paused by you", html)  # the same fact in other words
        self.assertIn("Resume job", html)
        self.assertNotIn("<progress", html)  # nothing is progressing
        self.assertIn("1 of 2 tasks completed", html)
        self.assertIn("#i-pause", html)
        self.assertNotIn("tone-failed", html)

    def test_run_status_reads_api_summary_state_and_update_run_status_excludes_stopped_from_run_failed(self) -> None:
        script = r"""
const fs = require('fs');
const vm = require('vm');
const appSrc = fs.readFileSync(process.argv[1], 'utf8');
const rpvSrc = fs.readFileSync(process.argv[2], 'utf8');

const Html = (require(require('path').join(require('path').dirname(process.argv[1]), 'html.js')), globalThis.Html);
const ctx = {
  Html, window: {}, globalThis: {},
  esc: (s) => String(s ?? ''),
  act: (a, p) => `data-action="${a}" data-params='${JSON.stringify(p || {})}'`,
  stoppingRuns: new Set(),
  planMade: () => false, state: {},
};
vm.createContext(ctx);
vm.runInContext(rpvSrc, ctx);
ctx.globalThis.RunProgressView = ctx.RunProgressView = ctx.window.RunProgressView;
const fnStart = appSrc.indexOf('function runDuration(');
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
        const updateFn = appSrc.slice(appSrc.indexOf('function updateRunStatus('), appSrc.indexOf('function updateRunStatus(') + 2600);
        console.log(JSON.stringify({ html, staleHtml, pendingHtml, hasStoppedGuard: updateFn.includes('r.exit_code !== 0 && !r.stopped') }));
        """
        proc = subprocess.run(["node", "-e", script, str(APP_JS), str(RUN_PROGRESS_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        out = json.loads(proc.stdout)
        self.assertIn(">Resume</button>", out["html"])
        self.assertIn('data-action="revise"', out["html"])
        self.assertIn("Planning paused.", out["html"])
        self.assertIn("Open job", out["staleHtml"])
        self.assertNotIn("Resume job", out["staleHtml"])
        self.assertIn('href="#/planning/run-pending"', out["pendingHtml"])
        self.assertIn("Review planning request", out["pendingHtml"])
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
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(base_job, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit",
            }, now=200.0)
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
                "branch": "job/j-cleared",
                "handoff_checkpoint": {"git_revision": "abc123", "failed_attempts": [{"model": "m1", "reason": "quota"}]},
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(job, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit",
            }, now=200.0)
            with patch.object(blockers, "is_cleared", return_value=True):
                st = srv.job_state(job, root=root)
            self.assertEqual(st["label"], "Blocker cleared")
            self.assertEqual(st["next"]["action"], "resume")
            self.assertNotIn("Progress saved", st.get("reason", ""))

            # Bare branch + git_revision without meaningful persisted work/evidence must NOT claim Progress saved.
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={"free_ai_exhausted": True, "unconnected_free_providers": [], "recovery_alternatives": []}):
                st_no_cp = srv.job_state(job, root=root)
            self.assertNotIn("Progress saved", st_no_cp.get("progress_summary", ""))

            # With meaningful checkpoint evidence, Progress saved is shown.
            job_with_cp = {**job, "handoff_checkpoint": {"tool_evidence": [{"text": "Edited src/a.py", "source": "tool_observed"}]}}
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={"free_ai_exhausted": True, "unconnected_free_providers": [], "recovery_alternatives": []}):
                st_cp = srv.job_state(job_with_cp, root=root)
            self.assertIn("Progress saved", st_cp.get("progress_summary", ""))

    def test_quota_expiration_confirms_machine_and_model_eligibility(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            job = {
                "job_id": "j-expired-check",
                "status": "human-needed",
                "allowed_machines": ["studio"],
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(job, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit", "until": 1.0,
            }, now=0.5)

            # Even though `until` expired, disallowed local machine must prevent clearing.
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=False), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=True):
                self.assertFalse(blockers.is_cleared(job["blocker"], root, job=job))
                st_mach = srv.job_state(job, root=root)
            self.assertEqual(st_mach["primary_cta"], "machine_restricted")
            self.assertTrue(st_mach["machine_restricted"])
            self.assertIsNone(st_mach["next"])

            # Permitted machine but no available model route -> still not cleared after `until`.
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=False):
                self.assertFalse(blockers.is_cleared(job["blocker"], root, job=job))

            # Permitted machine + available model route -> cleared after `until`.
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=True):
                self.assertTrue(blockers.is_cleared(job["blocker"], root, job=job))
                st_ready = srv.job_state(job, root=root)
            self.assertEqual(st_ready["label"], "Blocker cleared")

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
                "allowed_machines": ["studio"],
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(job, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit",
            }, now=200.0)
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={}):
                st_ready = srv.job_state(job, root=root)
            self.assertEqual(st_ready["label"], "Run interrupted")
            self.assertEqual(st_ready["primary_cta"], "resume")
            self.assertEqual(st_ready["next"]["label"], "Resume run")

    def test_interrupted_planning_execution_and_verification_preserve_stage_and_params(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir(parents=True)
            with patch.object(blockers, "is_cleared", return_value=False), \
                 patch("orchestrator.opencode_providers.quota_recovery_state", return_value={}):
                j_plan = {"job_id": "j-plan", "status": "planning", "interrupted_run": {"at": 200.0, "action": "revise", "params": {"change": "Keep auth scope"}}}
                blockers.record(j_plan, {"kind": "usage_limit", "scope": "machine", "key": "usage", "title": "AI usage limit reached", "detail": "Quota hit"}, now=200.0)
                plan_st = srv.job_state(j_plan, root=root)
                self.assertEqual(plan_st["next"]["action"], "revise")
                self.assertEqual(plan_st["next"]["params"]["change"], "Keep auth scope")

                j_exec = {"job_id": "j-exec", "status": "executing", "interrupted_run": {"at": 200.0, "action": "resume"}}
                blockers.record(j_exec, {"kind": "usage_limit", "scope": "machine", "key": "usage", "title": "AI usage limit reached", "detail": "Quota hit"}, now=200.0)
                exec_st = srv.job_state(j_exec, root=root)
                self.assertEqual(exec_st["next"]["action"], "resume")

                j_ver = {"job_id": "j-ver", "status": "verifying", "interrupted_run": {"at": 200.0, "action": "visual_check"}}
                blockers.record(j_ver, {"kind": "usage_limit", "scope": "machine", "key": "usage", "title": "AI usage limit reached", "detail": "Quota hit"}, now=200.0)
                ver_st = srv.job_state(j_ver, root=root)
                self.assertEqual(ver_st["next"]["action"], "visual_check")

    def test_structured_findings_distinguish_correctable_vs_human_decision_and_retain_params(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers
        from orchestrator.scripts import new_job
        import types

        verifier_prompt = (Path(__file__).resolve().parents[1] / "orchestrator" / "prompts" / "verifier.md").read_text(encoding="utf-8")
        self.assertIn("remaining_work", verifier_prompt)

        normalized = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Raw technical diagnostics about manifest paths.",
            "remaining_work": ["Resolve missing textures", "Verify NPC spawns"],
            "findings": [{"id": "f1", "kind": "technical_deficiency", "summary": "Missing texture fix task"}],
        }, "verifier-m")
        self.assertEqual(normalized["remaining_work"], ["Resolve missing textures", "Verify NPC spawns"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            job_file = jobs / "j-rev.json"
            job_data = {
                "job_id": "j-rev",
                "title": "Fix spawns",
                "status": "human-needed",
                "verification": normalized,
                "interrupted_run": {"at": 150.0, "action": "revise", "params": {"change": "Preserve CamelotHills fixes"}},
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(job_data, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit", "until": 100.0,
            }, now=200.0)
            job_file.write_text(json.dumps(job_data), encoding="utf-8")

            started_sessions = []
            def fake_start(action, title, argv, cwd, env, log_dir):
                sess = types.SimpleNamespace(job_id=None, job_title=None, action_params=None)
                started_sessions.append((action, argv, sess))
                return sess

            fake_server = types.SimpleNamespace(
                sessions=types.SimpleNamespace(running_job_ids=lambda: set(), start=fake_start),
                _publishing_jobs=set(),
                child_env=lambda: {},
                audit=types.SimpleNamespace(record=lambda *a, **kw: None),
            )
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch.object(blockers, "is_cleared", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
            self.assertEqual(resumed, ["j-rev"])
            self.assertEqual(started_sessions[0][0], "revise")
            self.assertEqual(started_sessions[0][2].action_params, {"change": "Preserve CamelotHills fixes"})

            # Structured human_decision finding must prevent auto-revision / auto-resume.
            human_ver = new_job.normalize_verification({
                "status": "concerns",
                "comments": "Product choice needed.",
                "findings": [{"id": "hd1", "kind": "human_decision", "summary": "Keep offline mode?"}],
            }, "verifier-m")
            job_data["verification"] = human_ver
            job_data["blocker"] = {**job_data["blocker"], "auto_resumed_at": 0}
            job_file.write_text(json.dumps(job_data), encoding="utf-8")
            started_sessions.clear()
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch.object(blockers, "is_cleared", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed_human = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
            self.assertEqual(resumed_human, [])
            human_state = srv.job_state({**job_data, "blocker": None}, root=root)
            self.assertEqual(human_state["label"], "Question for you")
            self.assertEqual(human_state["next"]["action"], "answer")


class HumanDecisionAndPrerequisiteTests(unittest.TestCase):
    def test_human_decision_finding_answer_resumes_and_preserves_on_failure(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator.scripts import job_actions, new_job

        ver = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Needs user decision on offline mode.",
            "findings": [{"id": "hd-1", "kind": "human_decision", "summary": "Should offline caching be preserved?"}],
        }, "verifier-m")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            jpath = jobs / "j-hd.json"
            job_data = {
                "job_id": "j-hd",
                "title": "Offline cache",
                "status": "human-needed",
                "verification": ver,
                "requirements": ["Keep offline sync"],
                "completed_task_indices": [0],
                "handoff_checkpoint": {"tool_evidence": [{"text": "Edited cache.py", "source": "tool_observed"}]},
                "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]},
            }
            jpath.write_text(json.dumps(job_data), encoding="utf-8")

            # 1. Produces an answerable question in both job_state and job_summary
            st = srv.job_state(job_data, root=root)
            self.assertEqual(st["label"], "Question for you")
            self.assertEqual(st["next"]["action"], "answer")
            summary = srv.job_summary(jpath, job_data)
            self.assertEqual(summary["question"], "Should offline caching be preserved?")

            # 2. Failed recovery preserves both question and submitted response
            with patch.object(job_actions, "run_script", return_value=1):
                rc_fail = job_actions.answer(jpath, "Yes, preserve offline caching.")
            self.assertEqual(rc_fail, 1)
            after_fail = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertEqual(after_fail["status"], "human-needed")
            self.assertEqual(after_fail["human_clarification_question"], "Should offline caching be preserved?")
            self.assertEqual(after_fail["pending_clarification_answer"], "Yes, preserve offline caching.")
            self.assertEqual(after_fail["clarification_history"][-1]["answer"], "Yes, preserve offline caching.")

            # 3. Successful answer resumes workflow and preserves requirements, completed work, checkpoint & findings
            calls = []
            def ok_run(script, argv):
                calls.append((script, argv))
                return 0
            with patch.object(job_actions, "run_script", side_effect=ok_run), \
                 patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0):
                rc_ok = job_actions.answer(jpath, "Yes, preserve offline caching.")
            self.assertEqual(rc_ok, 0)
            self.assertEqual(calls[0][0], "new_job.py")
            self.assertIn("--feedback", calls[0][1])
            after_ok = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertNotIn("pending_clarification_answer", after_ok)
            self.assertEqual(after_ok["requirements"], ["Keep offline sync"])
            self.assertEqual(after_ok["completed_task_indices"], [0])
            self.assertTrue(after_ok["handoff_checkpoint"]["tool_evidence"])
            self.assertEqual(after_ok["verification"]["findings"][0]["id"], "hd-1")

    def test_external_prerequisite_blocks_even_mixed_or_after_quota_reset_and_resumes_when_satisfied(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers
        from orchestrator.scripts import job_actions, new_job
        import types

        mixed_ver = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Missing iOS certificate and missing test case.",
            "findings": [
                {"id": "ext-1", "kind": "external_prerequisite", "summary": "Provision TestFlight distribution certificate"},
                {"id": "tech-1", "kind": "technical_deficiency", "summary": "Add unit test for login retry"},
            ],
        }, "verifier-m")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            jpath = jobs / "j-ext.json"
            job_data = {
                "job_id": "j-ext",
                "title": "TestFlight deploy",
                "status": "human-needed",
                "verification": mixed_ver,
                "completed_task_indices": [0],
                "handoff_checkpoint": {"tool_evidence": [{"text": "Edited auth.swift", "source": "tool_observed"}]},
                "plan": {"tasks": [{"title": "T1"}, {"title": "T2"}]},
            }
            blockers.record(job_data, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit", "until": 100.0,
            }, now=50.0)
            jpath.write_text(json.dumps(job_data), encoding="utf-8")

            started = []
            fake_server = types.SimpleNamespace(
                sessions=types.SimpleNamespace(
                    running_job_ids=lambda: set(),
                    start=lambda action, title, argv, cwd, env, log_dir: (
                        started.append((action, argv)) or types.SimpleNamespace(job_id=None, job_title=None, action_params=None)
                    ),
                ),
                _publishing_jobs=set(),
                child_env=lambda: {},
                audit=types.SimpleNamespace(record=lambda *a, **kw: None),
            )

            # Even when usage_limit resets, mixed external_prerequisite blocks automatic execution & shows Prerequisite needed.
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
                self.assertEqual(resumed, [])
                st = srv.job_state(job_data, root=root)
                self.assertEqual(st["label"], "Prerequisite needed")
                self.assertEqual(st["next"]["action"], "confirm_prerequisite")
                self.assertIn("Provision TestFlight distribution certificate", st["reason"])

                # Confirming the prerequisite unblocks recovery without discarding progress and runs technical revision.
                calls = []
                with patch.object(job_actions, "ROOT", root), \
                     patch.object(job_actions, "run_script", side_effect=lambda s, a: calls.append((s, a)) or 0), \
                     patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0):
                    rc = job_actions.confirm_prerequisite(jpath)
                self.assertEqual(rc, 0)
                self.assertEqual(calls[0][0], "new_job.py")
                updated = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertIn("ext-1", updated["confirmed_prerequisites"])
                self.assertEqual(updated["completed_task_indices"], [0])
                self.assertTrue(updated["handoff_checkpoint"]["tool_evidence"])

            # Technical-only findings continue to support automatic correction.
            tech_only = {
                "job_id": "j-tech",
                "title": "Tech only",
                "status": "human-needed",
                "verification": new_job.normalize_verification({
                    "status": "concerns",
                    "comments": "Missing unit test.",
                    "findings": [{"id": "t-1", "kind": "technical_deficiency", "summary": "Add unit test"}],
                }, "verifier-m"),
                "plan": {"tasks": [{"title": "T1"}]},
            }
            blockers.record(tech_only, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit", "until": 100.0,
            }, now=50.0)
            (jobs / "j-tech.json").write_text(json.dumps(tech_only), encoding="utf-8")
            (jobs / "j-ext.json").unlink()
            started.clear()
            with patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=True), \
                 patch.object(blockers, "due_for_auto_resume", return_value=True):
                resumed_tech = srv.UIServer.resume_cleared_jobs(fake_server, root, force=True)
            self.assertEqual(resumed_tech, ["j-tech"])
            self.assertEqual(started[0][0], "revise")

    def test_automated_prerequisite_cannot_be_bypassed_and_confirmations_are_scoped(self):
        from unittest.mock import patch
        from orchestrator.web import server as srv
        from orchestrator import blockers
        from orchestrator.scripts import job_actions, new_job

        ver = new_job.normalize_verification({
            "status": "concerns",
            "comments": "Missing Xcode CLI tool and App Store Connect approval.",
            "findings": [
                {"id": "auto-tool", "kind": "external_prerequisite", "summary": "Missing tool: xcodegen is not installed"},
                {"id": "manual-asc", "kind": "external_prerequisite", "summary": "App Store Connect team access approved"},
            ],
        }, "verifier-m")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            jpath = jobs / "j-scoped.json"
            job_data = {
                "job_id": "j-scoped",
                "title": "Build iOS",
                "status": "human-needed",
                "verification": ver,
                "confirmed_prerequisites": ["all", "auto-tool"],  # stale/blanket entries must not bypass failed auto check
                "plan": {"tasks": [{"title": "T1"}]},
            }
            jpath.write_text(json.dumps(job_data), encoding="utf-8")

            # 1. Failed automated check cannot be overridden manually or by "all"
            with patch.object(blockers, "detect", side_effect=lambda s: {"kind": "tool", "key": "xcodegen", "title": "Install xcodegen"} if "xcodegen" in s else None), \
                 patch.object(blockers, "is_cleared", return_value=False), \
                 patch.object(blockers, "steps", return_value=["Install xcodegen"]):
                st = srv.job_state(job_data, root=root)
                self.assertEqual(st["label"], "Prerequisite needed")
                self.assertEqual(st["next"]["label"], "Verify prerequisite")
                self.assertEqual(st["next"]["params"], {"id": "auto-tool"})

                with patch.object(job_actions, "ROOT", root):
                    rc_blocked = job_actions.confirm_prerequisite(jpath, "auto-tool")
                self.assertEqual(rc_blocked, 1)

                # Confirming only the manual prerequisite scopes confirmation to manual-asc, still blocks on auto-tool
                with patch.object(job_actions, "ROOT", root):
                    rc_partial = job_actions.confirm_prerequisite(jpath, "manual-asc")
                self.assertEqual(rc_partial, 1)
                saved = json.loads(jpath.read_text(encoding="utf-8"))
                self.assertIn("manual-asc", saved["confirmed_prerequisites"])
                self.assertNotIn("all", saved["confirmed_prerequisites"])

            # 2. Once automated check passes, recovery proceeds (unless an unrelated resource blocker is still active)
            job_with_quota = json.loads(jpath.read_text(encoding="utf-8"))
            blockers.record(job_with_quota, {
                "kind": "usage_limit", "scope": "machine", "key": "usage",
                "title": "AI usage limit reached", "detail": "Quota hit",
            }, now=200.0)
            jpath.write_text(json.dumps(job_with_quota), encoding="utf-8")
            with patch.object(blockers, "detect", side_effect=lambda s: {"kind": "tool", "key": "xcodegen", "title": "Install xcodegen"} if "xcodegen" in s else None), \
                 patch.object(blockers, "is_cleared", side_effect=lambda b, *a, **kw: b.get("kind") == "tool"), \
                 patch.object(job_actions, "ROOT", root), \
                 patch.object(job_actions, "run_script") as mock_run:
                rc_saved = job_actions.confirm_prerequisite(jpath)
            self.assertEqual(rc_saved, 0)
            mock_run.assert_not_called()

            # Once resource blocker also clears, recovery proceeds
            with patch.object(blockers, "detect", side_effect=lambda s: {"kind": "tool", "key": "xcodegen", "title": "Install xcodegen"} if "xcodegen" in s else None), \
                 patch.object(blockers, "is_cleared", return_value=True), \
                 patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 patch("orchestrator.opencode_providers.has_available_route", return_value=True), \
                 patch.object(job_actions, "ROOT", root), \
                 patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0):
                rc_ok = job_actions.confirm_prerequisite(jpath)
            self.assertEqual(rc_ok, 0)


if __name__ == "__main__":
    unittest.main()
