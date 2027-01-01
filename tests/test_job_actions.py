from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PACKAGE_ROOT / "orchestrator" / "scripts"
for p in (PACKAGE_ROOT, SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import job_actions  # noqa: E402


class JobActionsTests(unittest.TestCase):
    def test_answer_records_clarification_and_replans(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "human-needed", "type": "bug-fix",
                                        "human_clarification_question": "Which lobby size?"}))
            with patch("job_actions.subprocess.call", return_value=0) as call:
                self.assertEqual(job_actions.main(["answer", str(path), "--answer", "Four players"]), 0)
            job = json.loads(path.read_text())
            argv = call.call_args[0][0]
        self.assertEqual(job["clarification_history"][-1]["answer"], "Four players")
        self.assertIsNone(job["human_clarification_question"])
        self.assertEqual(argv[2:6], ["bug", "--no-dispatch", "--update", str(path.resolve())])
        self.assertIn("Four players", argv[-1])

    def test_answer_on_yolo_job_auto_approves_and_schedules_when_replan_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({
                "status": "human-needed",
                "type": "feature-plan",
                "yolo": True,
                "human_clarification_question": "Drop stale files?",
            }))
            calls = []

            def fake_call(argv):
                calls.append(argv)
                if argv[1].endswith("new_job.py"):
                    data = json.loads(path.read_text())
                    data["status"] = "planned"
                    data["human_clarification_question"] = None
                    data["verification"] = {"status": "approved"}
                    path.write_text(json.dumps(data))
                return 0

            with patch("job_actions.subprocess.call", side_effect=fake_call):
                self.assertEqual(job_actions.main(["answer", str(path), "--answer", "Drop stale files"]), 0)
            saved = json.loads(path.read_text())
        self.assertTrue(saved["approved"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][1].endswith("new_job.py"))
        self.assertTrue(calls[1][1].endswith("schedule_job.py"))

    def test_yolo_replan_does_not_schedule_with_unresolved_work(self):
        for blocker in ({"plan": {"uncovered_requirements": ["R-1"]}},
                        {"verification": {"status": "concerns"}, "verification_required": True},
                        {"status": "human-needed", "human_clarification_question": "Which region?"}):
            with self.subTest(blocker=blocker), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "job.json"
                path.write_text(json.dumps({"status": "planned", "yolo": True, **blocker}))
                with patch.object(job_actions, "run_script") as launch:
                    self.assertEqual(job_actions._maybe_auto_schedule_yolo(path), 0)
                    launch.assert_not_called()
                saved = json.loads(path.read_text())
                self.assertFalse(saved.get("approved"))
                self.assertTrue(saved.get("yolo_stop_reason") or saved.get("human_clarification_question"))

    def test_a_failed_replan_puts_the_question_back_so_the_job_is_not_stuck(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "human-needed", "type": "feature-plan", "human_clarification_question": "Count punctuation?"}))
            with patch("job_actions.subprocess.call", return_value=1):
                self.assertEqual(job_actions.main(["answer", str(path), "--answer", "No"]), 1)
            job = json.loads(path.read_text())
            self.assertEqual(job["human_clarification_question"], "Count punctuation?")
            self.assertEqual(job.get("pending_clarification_answer"), "No")
            self.assertEqual(len(job.get("clarification_history", [])), 1)
            with patch("job_actions.subprocess.call", return_value=0):  # and it can be answered again
                self.assertEqual(job_actions.main(["answer", str(path), "--answer", "No"]), 0)

    def test_answer_refuses_when_no_question_is_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "planned"}))
            with patch("job_actions.subprocess.call") as call:
                self.assertEqual(job_actions.main(["answer", str(path), "--answer", "x"]), 1)
            call.assert_not_called()

    def test_answering_builder_scope_pause_resumes_worker_instead_of_replanning(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({
                "status": "human-needed",
                "type": "feature-plan",
                "pr_number": 2,
                "completed_task_indices": [0, 1, 2],
                "clarification_asker": "builder",
                "human_clarification_question": "Paused for unnecessary scope expansion: Part 1 included UI files.",
                "last_error": "Builder clarification needed: Paused for unnecessary scope expansion: Part 1 included UI files.",
            }))
            with patch.object(job_actions, "run_script", return_value=0) as run_script:
                self.assertEqual(job_actions.answer(path, "Keep scope it's fine"), 0)
            run_script.assert_called_once_with("worker_run.py", [str(path), "--resume"])
            saved = json.loads(path.read_text())
            self.assertEqual(saved["status"], "executing")
            self.assertIsNone(saved["human_clarification_question"])
            self.assertEqual(saved["clarification_history"][-1]["asker"], "builder")
            self.assertEqual(saved["clarification_history"][-1]["answer"], "Keep scope it's fine")

    def test_answering_builder_question_restores_question_if_resume_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({
                "status": "human-needed",
                "type": "feature-plan",
                "clarification_asker": "builder",
                "human_clarification_question": "Paused for unnecessary scope expansion: extra files.",
            }))
            with patch.object(job_actions, "run_script", return_value=1):
                self.assertEqual(job_actions.answer(path, "Keep scope"), 1)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["status"], "human-needed")
            self.assertEqual(saved["clarification_asker"], "builder")
            self.assertEqual(saved["human_clarification_question"], "Paused for unnecessary scope expansion: extra files.")

    def test_merge_uses_the_console_implementation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "review-needed", "pr_number": 141}))
            with patch("dev_console.handle_merge_cleanup") as merge:
                self.assertEqual(job_actions.main(["merge", str(path)]), 0)
        job = merge.call_args[0][0]
        self.assertEqual((job["pr_number"], job["_path"]), (141, path.resolve()))

    def test_merge_marks_draft_pr_ready_before_merging_and_reports_failures(self):
        import dev_console
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"job_id": "job-17", "status": "review-needed", "pr_number": 17, "branch": "ai/job-17"}))
            commands = []

            def fake_run(cmd, **kwargs):
                commands.append(cmd)
                stdout = b"" if cmd[:2] == ["git", "--no-replace-objects"] else ""
                return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

            with patch.object(dev_console.subprocess, "check_output", return_value=b'{"isDraft": true}'), \
                 patch.object(dev_console.subprocess, "run", side_effect=fake_run), \
                 patch.object(dev_console, "archive_job", return_value=Path(tmp) / "job-17.json"), \
                 patch.object(dev_console, "_back_to_menu"):
                self.assertEqual(job_actions.main(["merge", str(path)]), 0)

        self.assertIn(["gh", "pr", "ready", "17"], commands)
        self.assertIn(["gh", "pr", "merge", "17", "--merge", "--delete-branch"], commands)
        self.assertLess(commands.index(["gh", "pr", "ready", "17"]),
                        commands.index(["gh", "pr", "merge", "17", "--merge", "--delete-branch"]))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"job_id": "job-17", "status": "review-needed", "pr_number": 17, "branch": "ai/job-17"}))
            with patch.object(dev_console.subprocess, "check_output", return_value=b'{"isDraft": true}'), \
                 patch.object(dev_console.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="failed")), \
                 patch.object(dev_console, "_back_to_menu"):
                self.assertEqual(job_actions.main(["merge", str(path)]), 1)
    def test_complete_archives_a_job_without_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "review-needed", "branch": "ai/issue-3"}))
            with patch("dev_console.archive_job") as archive:
                self.assertEqual(job_actions.main(["complete", str(path)]), 0)
        archive.assert_called_once()
        self.assertEqual(archive.call_args.kwargs["status"], "completed")
        self.assertEqual(archive.call_args[0][0]["restore_status"], "review-needed")  # lets the web UI undo it

    def test_complete_refuses_a_job_with_a_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({"status": "review-needed", "pr_number": 7}))
            with patch("dev_console.archive_job") as archive:
                self.assertEqual(job_actions.main(["complete", str(path)]), 1)
        archive.assert_not_called()


class ArchivingTests(unittest.TestCase):
    def test_a_completed_and_a_discarded_job_are_both_archived(self):
        import dev_console
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "archive").mkdir()
            for status, jid in (("completed", "j-done"), ("discarded", "j-gone")):
                job_file = root / f"{jid}.json"
                job_file.write_text(json.dumps({"job_id": jid, "title": f"Title {jid}", "status": "review-needed"}))
                with patch.object(dev_console, "ROOT", root), patch.object(dev_console, "ARCHIVE_DIR", root / "archive"):
                    dev_console.archive_job({"job_id": jid, "title": f"Title {jid}", "_path": job_file}, status=status)
            self.assertEqual(sorted(p.name for p in (root / "archive").glob("*.json")), ["j-done.json", "j-gone.json"])


class ApproveReviseTests(unittest.TestCase):
    def run_action(self, job, *args):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps(job))
            with patch("job_actions.subprocess.call", return_value=0) as call:
                code = job_actions.main([args[0], str(path), *args[1:]])
            return code, json.loads(path.read_text()), (call.call_args[0][0] if call.called else None), path.resolve()

    def test_approve_plan_marks_approved_and_schedules(self):
        code, job, argv, path = self.run_action({"status": "planned", "type": "feature-plan"}, "approve")
        self.assertEqual((code, job["approved"]), (0, True))
        self.assertTrue(argv[1].endswith("schedule_job.py"))
        self.assertEqual(argv[2], str(path))

    def test_approve_design_turns_it_into_a_feature_plan(self):
        design = {"summary": "Rematch", "vibe": "calm", "visual_components": ["Button"], "interaction_flows": ["Tap"]}
        code, job, argv, _ = self.run_action({"status": "designing", "plan": design}, "approve")
        self.assertEqual((job["status"], job["type"], job["design_spec"]), ("planned", "feature-plan", design))
        self.assertIn("APPROVED DESIGN SPEC", job["raw_input"])
        self.assertEqual(argv[2:5], ["feature", "--no-dispatch", "--update"])

    def test_approve_architect_suggestions_replans_with_them(self):
        job = {"status": "human-needed", "type": "bug-fix",
               "verification": {"status": "concerns", "comments": "Add tests", "suggested_additions": ["Unit test"]}}
        _, _, argv, _ = self.run_action(job, "approve")
        self.assertEqual(argv[2], "bug")
        feedback = argv[argv.index("--feedback") + 1]
        self.assertIn("Add tests", feedback)
        self.assertIn("- Unit test", feedback)

    def test_accepting_the_architects_suggestions_replans_and_asks_the_architect_once_more(self):
        # Otherwise a verifier that always finds something would hold the job in "concerns" forever.
        job = {"status": "human-needed", "type": "bug-fix", "verification": {"status": "concerns", "comments": "Add tests"}}
        _, _, argv, _ = self.run_action(job, "approve")
        self.assertEqual(argv[argv.index("--architect-round") + 1], "2")  # verified again, once (oversight.MAX_ROUNDS)

    def test_accepting_architect_suggestions_on_yolo_job_auto_approves_and_schedules(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "job.json"
            path.write_text(json.dumps({
                "status": "human-needed",
                "type": "feature-plan",
                "yolo": True,
                "human_clarification_question": "Architect raised concerns: fix helper.",
                "verification": {"status": "concerns", "comments": "Split helper"},
            }))
            calls = []

            def fake_call(argv):
                calls.append(argv)
                if argv[1].endswith("new_job.py"):
                    data = json.loads(path.read_text())
                    data["status"] = "planned"
                    data["human_clarification_question"] = None
                    data["verification"] = {"status": "approved"}
                    path.write_text(json.dumps(data))
                return 0

            with patch("job_actions.subprocess.call", side_effect=fake_call):
                self.assertEqual(job_actions.main(["approve", str(path)]), 0)
            saved = json.loads(path.read_text())
        self.assertTrue(saved["approved"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--architect-round") + 1], "2")  # one revision, verified again (oversight)
        self.assertTrue(calls[1][1].endswith("schedule_job.py"))

    def test_approve_refuses_other_states(self):
        code, _, argv, _ = self.run_action({"status": "completed"}, "approve")
        self.assertEqual((code, argv), (1, None))

    def test_revise_builds_the_console_feedback_and_uses_stitch_for_designs(self):
        _, _, argv, _ = self.run_action({"status": "designing", "type": "feature-design"}, "revise",
                                        "--change", "Bigger button", "--where", "Results", "--done-when", "Tappable")
        self.assertEqual(argv[2], "design")
        feedback = argv[argv.index("--feedback") + 1]
        self.assertEqual(feedback, "Requested change: Bigger button\nAffected area: Results\nDone when: Tappable")
        self.assertIn("--stitch", argv)

    def test_test_inventory_defaults_to_zero_coverage_when_no_tests(self):
        with patch("dev_console.discover_test_suites", return_value=[]), \
             patch("dev_console.get_coverage_data", return_value={"last_error": "Coverage measurement failed: No tests", "last_error_at": "2026-10-14T00:00:00Z"}), \
             patch("orchestrator.coverage.count_source_lines", return_value=42):
            inv = job_actions.test_inventory()
            self.assertEqual(inv["suites"], [])
            self.assertEqual(inv["coverage"]["overall_coverage_pct"], 0)
            self.assertEqual(inv["coverage"]["total_tests"], 0)
            self.assertEqual(inv["coverage"]["total_suites"], 0)
            self.assertEqual(inv["coverage"]["covered_lines"], 0)
            self.assertEqual(inv["coverage"]["total_lines"], 42)
            self.assertEqual(inv["coverage"]["last_error"], "Coverage measurement failed: No tests")



class AddFrameworkTests(unittest.TestCase):
    MANIFEST = 'import PackageDescription\nlet package = Package(\n    name: "App",\n    targets: [\n        .target(name: "App"),\n        .testTarget(name: "AppTests"),\n    ]\n)\n'

    def run_add(self, key, root, run=None):
        import dev_console
        config = type("Config", (), {"test_target": "AppTests"})()
        run = run or (lambda *a, **k: type("Done", (), {"returncode": 0})())
        with patch.object(dev_console, "ROOT", root), patch.object(dev_console, "PROJECT_CONFIG", config), \
                patch("job_actions.subprocess.run", side_effect=run) as proc:
            return job_actions.add_framework(key), proc

    def test_adds_package_starter_test_and_resolves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Package.swift").write_text(self.MANIFEST)
            code, proc = self.run_add("quick_nimble", root)
            manifest = (root / "Package.swift").read_text()
            self.assertEqual(code, 0)
            self.assertIn("github.com/Quick/Quick.git", manifest)
            self.assertIn("github.com/Quick/Nimble.git", manifest)
            self.assertIn("import Quick", (root / "Tests" / "AppTests" / "SampleSpec.swift").read_text())
            self.assertEqual(proc.call_args[0][0], ["swift", "package", "resolve"])

    def test_without_a_package_manifest_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, proc = self.run_add("snapshot_testing", Path(tmp))
            self.assertEqual(code, 1)
            proc.assert_not_called()
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_xcbeautify_needs_homebrew(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch("shutil.which", return_value=None):
                code, proc = self.run_add("xcbeautify", Path(tmp))
            self.assertEqual(code, 1)
            proc.assert_not_called()
            with patch("shutil.which", return_value="/opt/homebrew/bin/brew"):
                code, proc = self.run_add("xcbeautify", Path(tmp))
            self.assertEqual(proc.call_args[0][0], ["brew", "install", "xcbeautify"])


if __name__ == "__main__":
    unittest.main()
