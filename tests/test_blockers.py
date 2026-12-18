"""Blockers: a job stopped by the machine (a git lock, a sign-in, a missing tool, a full disk) pauses instead of starting AI fix
attempts, Home shows each blocker once with its jobs, and once it's cleared they resume by themselves, at most once an hour."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import blockers
from orchestrator.web import server as ui

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))


class DetectTests(unittest.TestCase):
    def test_machine_problems_are_recognised(self):
        cases = {
            "fatal: Unable to create '/p/.git/index.lock': File exists.": ("git_lock", "project", "git"),
            "Failed to authenticate. API Error: 401 OAuth access token has expired. Re-authenticate to continue. (claude)": ("sign_in", "machine", "claude"),
            "bash: xcbeautify: command not found": ("tool", "machine", "xcbeautify"),
            "error: No space left on device": ("disk_full", "machine", "disk"),
            "CoreSimulator is out of date for the selected Xcode": ("simulator", "machine", "xcode"),
            "No model could answer (tried: gpt-6.2-astra, gemini-4-hydrogen-xhigh). Last error: error: Individual quota reached. Resets in 18m3s.": ("usage_limit", "machine", "usage"),
            "No model could answer (tried: gpt-6.2-astra). Last error: 429 Too Many Requests": ("usage_limit", "machine", "rate"),
        }
        for text, expected in cases.items():
            found = blockers.detect(text)
            self.assertEqual((found["kind"], found["scope"], found["key"]), expected, text)

    def test_a_problem_in_the_code_is_not_a_blocker(self):
        for text in ("AssertionError: 3 != 4", "error: cannot find 'GrassSystem' in scope", "Permission denied for user in test fixture", "AssertionError: expected HTTP 429 got 200", "error: cannot find 'quota' in scope", ""):
            self.assertIsNone(blockers.detect(text), text)


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / ".git").mkdir()
        self.lock = self.root / ".git" / "index.lock"

    def test_a_git_lock_is_cleared_only_when_old_and_unused(self):
        self.lock.write_text("")
        blocker = {**blockers.detect("index.lock': File exists."), "detected_at": time.time()}
        self.assertFalse(blockers.is_cleared(blocker, self.root))
        self.assertFalse(blockers.clear_git_lock(self.root))  # just made: a git command may be using it
        old = time.time() - 60
        os.utime(self.lock, (old, old))
        with mock.patch.object(blockers, "lock_in_use", return_value=True):
            self.assertFalse(blockers.clear_git_lock(self.root))
        with mock.patch.object(blockers, "lock_in_use", return_value=False):
            self.assertTrue(blockers.clear_git_lock(self.root))
        self.assertTrue(blockers.is_cleared(blocker, self.root))

    def test_a_blocker_that_comes_back_after_an_automatic_resume_is_not_resumed_again_within_the_hour(self):
        job = {"blocker": {"kind": "git_lock", "key": "git", "auto_resumed_at": time.time()}}
        job["last_blocker"] = job.pop("blocker")  # what the worker does as the resumed run starts
        blockers.record(job, blockers.detect("index.lock': File exists."))
        self.assertFalse(blockers.due_for_auto_resume(job["blocker"]))
        other = {}
        blockers.record(other, blockers.detect("index.lock': File exists."))
        self.assertTrue(blockers.due_for_auto_resume(other["blocker"]))

    def test_home_groups_jobs_by_the_blocker_they_wait_on(self):
        jobs_dir = self.root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True)
        lock = blockers.detect("index.lock': File exists.")
        for name, blocker in (("a", lock), ("b", lock), ("c", None)):
            job = {"status": "human-needed", "title": name.upper(), **({"blocker": {**lock, "detected_at": 1.0}} if blocker else {})}
            ui.write_json_file(jobs_dir / f"{name}.json", job)
        groups = ui.blocker_groups(self.root)
        self.assertEqual(len(groups), 1)
        self.assertEqual([j["title"] for j in groups[0]["jobs"]], ["A", "B"])
        self.assertTrue(groups[0]["cleared"])  # no lock file in this folder

    def test_the_job_page_says_what_blocks_it_checked_now(self):
        job = {"status": "human-needed", "blocker": {**blockers.detect("bash: zzz-missing-tool: command not found"), "detected_at": 1.0}}
        state = ui.job_state(job, self.root)
        self.assertEqual((state["label"], state["next"]["label"]), ("Missing requirements", "Try again"))
        self.assertIn("Install zzz-missing-tool", state["steps"][0])
        with mock.patch("shutil.which", return_value="/usr/local/bin/zzz-missing-tool"):
            cleared = ui.job_state(job, self.root)
        self.assertEqual((cleared["label"], cleared["next"]["action"]), ("Blocker cleared", "resume"))


class AutoResumeTests(unittest.TestCase):
    def test_cleared_jobs_resume_once_and_a_still_blocked_one_waits(self):
        root = Path(tempfile.mkdtemp())
        (root / ".git").mkdir()
        jobs_dir = root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True)
        cleared = {**blockers.detect("index.lock': File exists."), "detected_at": 1.0}  # no lock file: cleared
        still = {**blockers.detect("bash: zzz-missing-tool: command not found"), "detected_at": 1.0}
        ui.write_json_file(jobs_dir / "a.json", {"status": "human-needed", "blocker": cleared})
        ui.write_json_file(jobs_dir / "b.json", {"status": "human-needed", "blocker": still})
        # the server's own loop does this (no browser needed); Home's refresh and Clear the lock call the same method
        started = []
        server = SimpleNamespace(
            sessions=SimpleNamespace(running_job_ids=lambda: set(),
                                     start=lambda key, title, argv, *a, **k: started.append((key, argv)) or SimpleNamespace()),
            _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())
        resume = lambda **kw: ui.UIServer.resume_cleared_jobs(server, root, **kw)
        self.assertEqual(resume(), ["a"])
        self.assertEqual([key for key, _ in started], ["resume"])
        self.assertTrue(any(str(a).endswith("a.json") for a in started[0][1]))
        server.audit.record.assert_called_once()
        self.assertEqual(resume(), [])  # already resumed this hour: not again
        self.assertEqual(resume(force=True), ["a"])  # Clear the lock skips the wait

    def test_usage_limit_blocker_waits_until_reset_then_auto_resumes(self):
        root = Path(tempfile.mkdtemp())
        jobs_dir = root / ".orchestrator" / "jobs"
        jobs_dir.mkdir(parents=True)
        detected = blockers.detect(
            "No model could answer (tried: gpt-6.2-astra, gemini-4-hydrogen-xhigh). "
            "Last error: error: Individual quota reached. Resets in 18m3s."
        )
        self.assertEqual(detected["kind"], "usage_limit")
        with mock.patch("orchestrator.opencode_providers.has_available_route", return_value=False):
            self.assertFalse(blockers.is_cleared(detected, root))
            self.assertTrue(any("resumes by itself" in s for s in blockers.steps(detected, root)))

            waiting = {**detected, "detected_at": time.time(), "until": time.time() + 600}
            ready = {**detected, "detected_at": time.time() - 1200, "until": time.time() - 10}
            ui.write_json_file(jobs_dir / "wait.json", {"status": "human-needed", "blocker": waiting})
            ui.write_json_file(jobs_dir / "ready.json", {"status": "human-needed", "blocker": ready})
            started = []
            server = SimpleNamespace(
                sessions=SimpleNamespace(running_job_ids=lambda: set(),
                                         start=lambda key, title, argv, *a, **k: started.append((key, argv)) or SimpleNamespace()),
                _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())
            with mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                 mock.patch("orchestrator.opencode_providers.has_available_route",
                            side_effect=lambda *a, job=None, **kw: bool(job and float((job.get("blocker") or {}).get("until") or 0) <= time.time())):
                self.assertEqual(ui.UIServer.resume_cleared_jobs(server, root), ["ready"])
        self.assertEqual([key for key, _ in started], ["resume"])
        server.audit.record.assert_called_once_with("blocked_job_resumed", "Orchestrator", ip="server", job="ready", blocker="usage_limit")

    def test_a_job_list_asks_whether_a_blocker_cleared_only_where_the_answer_matters(self):
        """The check can run a git status of the whole project: an archived job never needs it, a blocked one needs it once."""
        job = {"job_id": "j", "status": "human-needed", "blocker": {"kind": "job_work", "title": "Other work", "detail": "d", "at": 100.0}}
        with mock.patch.object(blockers, "is_cleared", return_value=False) as asked:
            self.assertEqual(ui.job_state(job, Path("/p"), archived=True)["label"], "Archived")
            asked.assert_not_called()
            self.assertEqual(ui.job_state({**job, "paused_by_user": {"at": 200.0}}, Path("/p"))["label"], "Paused by you")  # paused since
            asked.assert_not_called()
            self.assertEqual(ui._job_state_core(job, Path("/p"))["label"], "Waiting on another job")
            self.assertEqual(asked.call_count, 1)
            self.assertEqual(ui._job_state_core({**job, "paused_by_user": {"at": 50.0}}, Path("/p"))["label"], "Waiting on another job")
            asked.return_value = True
            self.assertEqual(ui._job_state_core({**job, "paused_by_user": {"at": 50.0}}, Path("/p"))["label"], "Paused by you")

    def test_the_servers_own_loop_resumes_them(self):
        source = (ROOT / "orchestrator" / "web" / "server.py").read_text(encoding="utf-8")
        loop = source[source.index("    def start_notifier("):source.index("    def _plan_inputs(")]
        self.assertIn("self.resume_cleared_jobs(self.root)", loop)

class WiringTests(unittest.TestCase):
    def test_the_worker_pauses_on_a_blocker_instead_of_starting_fix_attempts(self):
        source = (ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text(encoding="utf-8")
        failed = source.index("        if not build_ok or not test_ok:\n            blocker = blocker_in_logs(job)")
        self.assertLess(failed, source.index('job["status"] = "debugging"', failed))
        self.assertIn("blockers.record(job, blocker)", source)
        self.assertIn('job["last_blocker"] = job.pop("blocker")', source)

    def test_a_blocker_in_the_build_log_is_found(self):
        import worker_run
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(worker_run, "OUTPUT_DIR", Path(tmp)):
            (Path(tmp) / "j1").mkdir()
            (Path(tmp) / "j1" / "build.log").write_text("Compiling...\nerror: No space left on device\n")
            self.assertEqual(worker_run.blocker_in_logs({"job_id": "j1"})["kind"], "disk_full")
            self.assertIsNone(worker_run.blocker_in_logs({"job_id": "missing"}))

    def test_a_planned_tasks_own_build_log_is_read_until_that_task_is_done(self):
        import worker_run
        job = {"job_id": "j1", "plan": {"tasks": [{}, {}]}}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(worker_run, "OUTPUT_DIR", Path(tmp)):
            for folder, text, at in (("j1", "fine", 100), ("j1_task_2", "No valid Unity Editor license found. Please activate your license.", 200)):
                (Path(tmp) / folder).mkdir()
                (Path(tmp) / folder / "build.log").write_text(text)
                os.utime(Path(tmp) / folder / "build.log", (at, at))
            self.assertEqual(worker_run.blocker_in_logs(job)["kind"], "license")
            self.assertIsNone(worker_run.blocker_in_logs({**job, "completed_task_indices": [1]}))
            os.utime(Path(tmp) / "j1/build.log", (300, 300))   # the job was built again since
            self.assertIsNone(worker_run.blocker_in_logs(job))

    def test_a_unity_license_is_the_computers_problem_until_one_is_there(self):
        from orchestrator import build_tools
        found = blockers.detect("[Licensing::Module] Error: Access token is unavailable\nNo valid Unity Editor license found. Please activate your license.")
        self.assertEqual((found["kind"], found["scope"]), ("license", "machine"))
        self.assertIn(found["kind"], blockers.ONLY_A_PERSON)
        self.assertIsNone(blockers.detect("Assets/License.cs(3,1): error CS1002: ; expected"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(Path, "home", return_value=Path(tmp) / "home"), \
                mock.patch.object(build_tools, "_ask_unity", return_value=None), \
                mock.patch.object(build_tools, "unity_license_in_env", return_value=False):
            home, stopped = Path(tmp) / "home", {**found, "detected_at": 1000.0}
            with mock.patch.object(build_tools, "unity_license_files", side_effect=lambda h=None: sorted((home / "Library/Unity/licenses").glob("*.xml"))):
                self.assertIs(blockers.is_cleared(stopped, Path(tmp)), False)
                license_file = home / "Library/Unity/licenses/UnityEntitlementLicense.xml"
                license_file.parent.mkdir(parents=True)
                license_file.write_text("x")
                os.utime(license_file, (500, 500))            # there before it was refused: it can't be told, so the person may try
                self.assertIsNone(blockers.is_cleared(stopped, Path(tmp)))
                os.utime(license_file, (2000, 2000))
                self.assertIs(blockers.is_cleared(stopped, Path(tmp)), True)

    def test_pausing_on_a_blocker_records_it_and_starts_no_fix(self):
        import worker_run
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j1.json"
            job = {"job_id": "j1", "title": "Grass", "status": "executing"}
            with mock.patch.object(worker_run, "update_issue_status"), mock.patch.object(worker_run, "send_notifications") as notify:
                worker_run.pause_on_blocker(path, job, blockers.detect("No space left on device"), 16)
            saved = json.loads(path.read_text())
        self.assertEqual((saved["status"], saved["blocker"]["kind"]), ("human-needed", "disk_full"))
        self.assertNotIn("debug_phase", saved)
        self.assertIn("Low disk space", notify.call_args[0][1])

    def test_a_run_starting_moves_the_blocker_to_last_blocker(self):
        import worker_run
        job = {"job_id": "j1", "status": "human-needed", "moved_to": None,
               "blocker": {"kind": "git_lock", "key": "git", "auto_resumed_at": 5.0}}
        written = []
        with mock.patch.object(worker_run, "read_json", return_value=job), mock.patch.object(worker_run, "remove_task_views"), \
             mock.patch.object(worker_run, "write_json", side_effect=lambda p, j: written.append(dict(j))), \
             mock.patch.object(worker_run, "prepare_git_branch", side_effect=RuntimeError("stop here")), \
             mock.patch.object(worker_run, "update_issue_status"), mock.patch.object(worker_run, "send_notifications"):
            try:
                worker_run.execute_job(Path("j1.json"), resume=True)
            except Exception:
                pass
        self.assertTrue(written)
        self.assertNotIn("blocker", written[0])
        self.assertEqual(written[0]["last_blocker"]["auto_resumed_at"], 5.0)

    def test_home_resumes_cleared_jobs_and_a_lock_can_be_cleared(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('api("blockers", { method: "POST", body: {} }).catch(() => api("blockers")', app)
        self.assertIn('api("blockers/clear-lock", { method: "POST", body: {} })', app)

    def test_disk_full_steps_report_needed_and_available_space(self):
        report = {"required_bytes": 15 * blockers.disk_space.GIB, "free_bytes": int(13.3 * blockers.disk_space.GIB), "volume": "Project", "needed_bytes": int(1.7 * blockers.disk_space.GIB)}
        with mock.patch.object(blockers.disk_space, "status", return_value=report):
            self.assertEqual(blockers.steps({"kind": "disk_full"}, Path(".")), ["15 GB space needed. 13.3 GB space available."])

    def test_job_prerequisites_deduplicates_license_and_preserves_unrelated_env_deps(self):
        from orchestrator.web import server as ui
        job = {"job_id": "j1", "status": "human-needed", "blocker": {"kind": "license", "key": "unity", "title": "Unity license required"}}
        state = {"prerequisites": [{"id": "blocker", "name": "Unity license"}]}

        # 1. Duplicate license in environment -> merged into one entry ("blocker")
        env_only_lic = {"ready": False, "title": "Unity license", "manual_items": [{"id": "unity-license", "name": "Unity license"}], "auto_steps": []}
        merged = ui.job_prerequisites(job, Path("/tmp"), state, env_only_lic, [])
        self.assertEqual([p["id"] for p in merged], ["blocker"])

        # 2. Unrelated missing environment dependency (cmake) alongside license -> both preserved without duplicating license
        env_with_cmake = {"ready": False, "title": "Unity license, cmake",
                          "manual_items": [{"id": "unity-license", "name": "Unity license"}],
                          "auto_steps": [{"id": "cmake", "name": "cmake", "binary": "cmake"}]}
        both = ui.job_prerequisites(job, Path("/tmp"), state, env_with_cmake, [])
        self.assertEqual([(p["id"], p["name"]) for p in both], [("environment", "cmake"), ("blocker", "Unity license")])

    def test_license_reason_only_claims_no_computer_has_license_when_all_failed_for_license(self):
        from orchestrator.web import server as ui
        from orchestrator import machine_fit, build_tools
        job = {"job_id": "j1", "status": "human-needed", "blocker": {"kind": "license", "key": "unity", "title": "Unity license required"}}
        with mock.patch.object(machine_fit, "computers", return_value=[
            {"name": "Local", "can": False, "why": "Doesn't have a Unity license"},
            {"name": "Mini", "can": False, "why": "Offline"},
        ]), mock.patch.object(build_tools, "unity_license_here", return_value=False):
            st = ui.job_state(job, Path("/tmp"))
            self.assertNotIn("No eligible computer has a valid license", st["reason"])

        with mock.patch.object(machine_fit, "computers", return_value=[
            {"name": "Local", "can": False, "why": "Doesn't have a Unity license"},
            {"name": "Mini", "can": False, "why": "Doesn't have a Unity license"},
        ]), mock.patch.object(build_tools, "unity_license_here", return_value=False):
            st = ui.job_state(job, Path("/tmp"))
            self.assertEqual(st["reason"], "No eligible computer has a valid license.")


if __name__ == "__main__":
    unittest.main()
