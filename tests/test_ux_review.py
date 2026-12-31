from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(PACKAGE_ROOT / "orchestrator" / "scripts"))

from orchestrator import ux_review as ux  # noqa: E402


class ProductReviewProgressTests(unittest.TestCase):
    def test_review_reports_each_real_stage_before_doing_the_work(self):
        import ux_review_run as runner
        from orchestrator.web.run_progress import RunProgress

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = io.StringIO()
            observed = []

            def observe_stage(*args, **kwargs):
                progress = RunProgress()
                progress.feed(output.getvalue().encode())
                observed.append(progress.snapshot()["step"])
                return ux.parse_result('{}'), '{}', 'fixture-model'

            def capture_stage(*args, **kwargs):
                progress = RunProgress()
                progress.feed(output.getvalue().encode())
                observed.append(progress.snapshot()["step"])
                return [], []

            with (
                patch.object(runner, "ROOT", root),
                patch.object(runner, "OUTPUT_DIR", root / "output"),
                patch.object(runner, "project_settings", return_value=ux.settings({})),
                patch.object(runner, "git_out", return_value="src/App.tsx"),
                patch.object(runner, "capture", side_effect=capture_stage),
                patch.object(runner, "review", side_effect=observe_stage),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(runner.product_pass(False, "fixture-model"), 0)

            self.assertEqual(observed, [1, 2, 3])
            progress = RunProgress()
            progress.feed(output.getvalue().encode())
            self.assertEqual((progress.snapshot()["step"], progress.snapshot()["total"]), (4, 4))
            self.assertEqual(progress.snapshot()["label"], "Save report")
            self.assertEqual(len(list((root / "output" / "ux-pass").glob("*/result.json"))), 1)

    def run_pass(self, tracked, shots):
        import ux_review_run as runner
        from orchestrator.web.run_progress import RunProgress

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = io.StringIO()
            with (
                patch.object(runner, "ROOT", root),
                patch.object(runner, "OUTPUT_DIR", root / "output"),
                patch.object(runner, "project_settings", return_value=ux.settings({})),
                patch.object(runner, "git_out", return_value=tracked),
                patch.object(runner, "capture", return_value=(shots, [])),
                patch.object(runner, "review", return_value=(ux.parse_result('{}'), '{}', 'fixture-model')) as reviewer,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(runner.product_pass(False, "fixture-model"), 0)
            progress = RunProgress()
            progress.feed(output.getvalue().encode())
            result = json.loads(next((root / "output" / "ux-pass").glob("*/result.json")).read_text())
            return result, progress.snapshot()["notice"], reviewer.call_count, progress.snapshot()["label"]

    def test_an_empty_project_is_reported_as_nothing_to_review_without_calling_a_model(self):
        result, notice, reviews, label = self.run_pass("README.md", [])
        self.assertEqual((result["coverage"], reviews), ("empty", 0))
        self.assertIn("nothing to review", notice)
        self.assertEqual(label, "No interface to review")

    def test_a_review_without_screenshots_says_only_the_code_was_read(self):
        result, notice, reviews, _ = self.run_pass("src/App.tsx", [])
        self.assertEqual((result["coverage"], reviews), ("code_only", 2))
        self.assertIn("No screenshots were captured", notice)

    def test_a_review_with_screenshots_has_no_notice(self):
        result, notice, _, _ = self.run_pass("src/App.tsx", [{"file": "home.png", "route": "/", "width": 390, "dark": False}])
        self.assertEqual((result["coverage"], notice), ("full", ""))


class ScreenshotEvidenceTests(unittest.TestCase):
    def run_change(self, *, review_enabled=True, review_error=False):
        import ux_review_run as runner
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        path = root / "job.json"
        path.write_text(json.dumps({"job_id": "20261009-feature-1", "branch": "feature", "base_branch": "main", "title": "New settings screen"}))
        cfg = ux.settings({"ui_review": {"url": "http://localhost:3000", "review_changes": review_enabled}})
        shot = {"file": "settings-390-light.png", "route": "/settings", "width": 390, "dark": False}

        def capture(_cfg, folder, **kwargs):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / shot["file"]).write_bytes(b"\x89PNG\r\n\x1a\nfixture")
            return [shot], []

        with patch.object(runner, "ROOT", root), patch.object(runner, "OUTPUT_DIR", root / "output"), \
             patch.object(runner, "project_settings", return_value=cfg), \
             patch.object(runner, "git_out", return_value="src/pages/Settings.tsx"), \
             patch.object(runner, "capture", side_effect=capture) as captured, \
             patch.object(runner, "review", side_effect=RuntimeError("Reviewer unavailable") if review_error else None,
                          return_value=(ux.parse_result('{}'), '{}', 'fixture')) as reviewer, \
             contextlib.redirect_stdout(io.StringIO()):
            runner.job_review(path)
        return root, json.loads(path.read_text()), captured.call_count, reviewer.call_count

    def test_capture_is_saved_even_if_the_reviewer_fails(self):
        root, job, captures, _ = self.run_change(review_error=True)
        evidence = json.loads((root / "output/20261009-feature-1/ux-review/screens.json").read_text())
        self.assertEqual(evidence["screens"][0]["route"], "/settings")
        self.assertEqual(job["ux_review"]["screens"], 1)
        self.assertEqual(captures, 1)

    def test_disabling_ai_review_does_not_disable_screenshot_evidence(self):
        root, job, captures, reviews = self.run_change(review_enabled=False)
        self.assertEqual((captures, reviews), (1, 0))
        self.assertTrue((root / "output/20261009-feature-1/ux-review/screens.json").exists())
        self.assertEqual(job["ux_review"]["screens"], 1)

    def test_colliding_route_names_archive_as_distinct_screens(self):
        import ux_review_run as runner
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "job.json"
            path.write_text(json.dumps({"job_id": "route-collision", "branch": "feature", "base_branch": "main"}))
            cfg = ux.settings({"ui_review": {"url": "http://localhost:3000", "routes": ["/settings/profile", "/settings-profile", "/settings/profile"], "widths": [390, 390], "dark_mode": False, "review_changes": False}})
            with patch.object(runner, "ROOT", root), patch.object(runner, "OUTPUT_DIR", root / "output"), \
                 patch.object(runner, "project_settings", return_value=cfg), \
                 patch.object(runner, "git_out", return_value="src/pages/Settings.tsx"), \
                 patch.object(ux, "find_browser", return_value="fixture"), patch.object(ux, "reachable", return_value=True), \
                 patch.object(ux, "Browser") as browser, contextlib.redirect_stdout(io.StringIO()):
                browser.return_value.__enter__.return_value.screenshot.return_value = b"fixture PNG"
                runner.job_review(path)
                runner.job_review(path)
            folder = root / "output/route-collision/ux-review"
            records = [json.loads(p.read_text()) for p in (folder / "captures").glob("*.json")]
            self.assertEqual(len(records), 2)
            files = [s["file"] for record in records for s in record["screens"]]
            self.assertEqual(len(files), 4)
            self.assertEqual(len(set(files)), 4)
            self.assertTrue(all((folder / "screens" / name).is_file() for name in files))

    def test_failed_screen_state_keeps_successful_captures_and_reports_missing_state(self):
        cfg = ux.capture_plan(ux.settings({"ui_review": {"url": "http://localhost:3000", "widths": [390], "dark_mode": False}}),
                              {"screens": [{"name": "Edit dialog", "route": "/", "actions": [{"click": "#missing"}]}]})
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux, "find_browser", return_value="fixture"), \
             patch.object(ux, "reachable", return_value=True), patch.object(ux, "Browser") as browser:
            browser.return_value.__enter__.return_value.screenshot.side_effect = [b"fixture PNG", ux.BrowserError("missing selector")]
            shots, problem = ux.capture_web(Path(tmp), cfg, Path(tmp), log=lambda *_: None)
            self.assertEqual(len(shots), 1)
            self.assertTrue((Path(tmp) / shots[0]["file"]).is_file())
            self.assertIn("Missing screenshots: Edit dialog", problem)

    def test_navigation_error_does_not_capture_a_browser_error_page(self):
        browser = ux.Browser("fixture", "fixture", settle=0)
        with patch.object(browser, "call", side_effect=[{}, {}, {"errorText": "net::ERR_CONNECTION_REFUSED"}]) as calls:
            with self.assertRaisesRegex(ux.BrowserError, "Navigation failed"):
                browser.screenshot("http://localhost:3000", 390, False)
            self.assertNotIn("Page.captureScreenshot", [call.args[0] for call in calls.call_args_list])

    def test_capture_plan_adds_new_routes_and_modal_states(self):
        cfg = ux.settings({"ui_review": {"url": "http://localhost:3000", "routes": ["/"]}})
        expanded = ux.capture_plan(cfg, {"routes": ["/settings"], "screens": [
            {"name": "New item dialog", "route": "/settings", "actions": [{"click": "button.new-item"}]}]})
        self.assertEqual(expanded["routes"], ["/", "/settings"])
        self.assertEqual(expanded["scenarios"][0]["name"], "New item dialog")
        self.assertEqual(cfg["routes"], ["/"])
        with self.assertRaises(ux.ConfigError):
            ux.capture_plan(cfg, {"screens": [{"route": "https://other.example", "actions": []}]})


@unittest.skipUnless(ux.find_browser(), "needs a Chrome-family browser")
class CaptureClickTests(unittest.TestCase):
    def test_a_click_step_reaches_a_control_that_acts_on_the_press(self):
        page = ("<button id=b>x</button><p id=o></p><script>const seen=[];for(const t of ['pointerdown','mousedown','pointerup','mouseup','click'])"
                "b.addEventListener(t,()=>{seen.push(t);o.textContent=seen.join(' ')})</script>")
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "page.html"
            file.write_text(page)
            with ux.Browser(ux.find_browser(), str(Path(tmp) / "profile"), settle=0.3) as browser:
                browser.screenshot(file.as_uri(), 390, False, actions=[{"click": "#b"}])
                said = browser.call("Runtime.evaluate", {"expression": "o.textContent", "returnByValue": True}, session=True)
        self.assertEqual(said["result"]["value"], "pointerdown mousedown pointerup mouseup click")


class FrontendDetectionTests(unittest.TestCase):
    def test_interface_files_are_picked_out_of_a_diff(self):
        changed = ["orchestrator/web/static/app.js", "orchestrator/web/server.py", "App/Views/HomeView.swift",
                   "App/Model/User.swift", "src/components/Button.tsx", "lib/util.ts", "styles/site.scss", "README.md"]
        self.assertEqual(ux.frontend_files(changed),
                         ["orchestrator/web/static/app.js", "App/Views/HomeView.swift", "src/components/Button.tsx", "styles/site.scss"])

    def test_configured_patterns_always_count(self):
        self.assertEqual(ux.frontend_files(["lib/theme.py"], ["lib/theme*"]), ["lib/theme.py"])


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        cfg = ux.settings({})
        self.assertEqual((cfg["url"], cfg["routes"], cfg["widths"], cfg["dark_mode"], cfg["review_changes"]),
                         ("", ["/"], [390, 1440], True, True))

    def test_values_that_cannot_work_are_explained(self):
        for bad in ({"url": "localhost:3000"}, {"routes": "/"}, {"widths": [100]}, {"paths": "src"}, "yes"):
            with self.assertRaises(ux.ConfigError):
                ux.settings({"ui_review": bad})

    def test_urls_and_file_names_for_each_screen(self):
        self.assertEqual(ux.screen_url("http://x:1/", "#/jobs"), "http://x:1#/jobs")
        self.assertEqual(ux.screen_url("http://x:1", "settings"), "http://x:1/settings")
        self.assertEqual(ux.screen_url("http://x:1", "https://other/"), "https://other/")
        self.assertEqual(ux.shot_name("#/jobs?filter=all", 390, True), "jobs-filter-all-390-dark.png")
        self.assertEqual(ux.shot_name("/", 1440, False), "home-1440-light.png")

    def test_the_projects_own_conventions_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ux.conventions_text(root), ("", ""))
            (root / "docs").mkdir()
            (root / "docs" / "web-ui-conventions.md").write_text("One primary action per screen.")
            self.assertEqual(ux.conventions_text(root), ("docs/web-ui-conventions.md", "One primary action per screen."))
            self.assertEqual(ux.conventions_text(root, "../outside.md"), ("docs/web-ui-conventions.md", "One primary action per screen."))


class PromptAndResultTests(unittest.TestCase):
    def test_the_prompt_lists_every_checklist_item_the_code_knows(self):
        prompt = (PACKAGE_ROOT / "orchestrator" / "prompts" / "ux_reviewer.md").read_text()
        for item in ux.CHECK_IDS:
            self.assertIn(f"`{item}`", prompt, item)

    def test_every_item_the_prompt_asks_about_is_one_the_code_keeps(self):
        import re
        prompt = (PACKAGE_ROOT / "orchestrator" / "prompts" / "ux_reviewer.md").read_text()
        asked = set(re.findall(r"^- `((?:ux|design)\.[a-z-]+)`", prompt, re.M))
        self.assertEqual(asked, ux.CHECK_IDS)  # an item only in the prompt would be dropped from every result

    def test_the_card_navigation_and_content_principles_are_on_the_checklist(self):
        for item in ("ux.grouping", "ux.decision-context", "ux.menus", "ux.no-terminal", "ux.back", "ux.action-labels", "ux.long-content", "design.section-headers",
                     "design.header-anatomy", "design.fields", "design.native-controls"):
            self.assertIn(item, ux.CHECK_IDS)

    def test_reviews_of_the_product_and_of_a_change_get_the_shared_ux_defaults(self):
        from orchestrator import design_system
        # Both kinds of review build their prompt here.
        prompt = ux.build_prompt("check", scope="s", ask="", conventions=("", ""), shots=[], shot_dir=None, code="", limits=[])
        self.assertIn(design_system.ux_defaults(), prompt)

    def test_screens_and_conventions_reach_the_prompt(self):
        text = ux.build_prompt("CHECKLIST", scope="One change", ask="Add a filter", conventions=("docs/ui.md", "Rule"),
                               shots=[{"file": "home-390-light.png", "route": "/", "width": 390, "dark": False}],
                               shot_dir=Path("/tmp/screens"), code="diff", limits=["No dark mode"])
        for part in ("/tmp/screens/home-390-light.png", "docs/ui.md", "Rule", "Add a filter", "No dark mode"):
            self.assertIn(part, text)

    def test_the_answer_is_normalised(self):
        answer = "Here you go:\n```json\n" + json.dumps({
            "summary": "Mostly fine.",
            "checklist": [{"id": "ux.one-primary", "status": "FAIL", "note": "Two filled buttons"},
                          {"id": "made.up", "status": "pass"}, {"id": "design.contrast", "status": "weird"}],
            "findings": [{"area": "ux", "item": "ux.one-primary", "severity": 9, "screen": "Home", "problem": "Two primaries", "fix": "Demote one"},
                         {"area": "design", "severity": "x", "problem": "Cramped"}, {"problem": ""}],
            "limits": "No dark mode"}) + "\n```"
        result = ux.parse_result(answer)
        by_id = {c["id"]: c for c in result["checklist"]}
        self.assertEqual(len(result["checklist"]), len(ux.CHECK_IDS))  # every item once, unknown ones dropped
        self.assertEqual((by_id["ux.one-primary"]["status"], by_id["design.contrast"]["status"], by_id["ux.forms"]["note"]),
                         ("fail", "n/a", "not reported"))
        self.assertEqual([(f["severity"], f["area"]) for f in result["findings"]], [(4, "ux"), (2, "design")])
        counts = ux.counts(result)
        self.assertEqual((counts["findings"], counts["major"], counts["failed"]), (2, 1, 1))

    def test_an_unreadable_answer_says_so(self):
        result = ux.parse_result("I looked and it is nice.")
        self.assertTrue(result["unreadable"])
        self.assertEqual(result["findings"], [])

    def test_report_and_fix_job(self):
        result = ux.parse_result(json.dumps({"summary": "S", "findings": [
            {"area": "design", "item": "design.overlap", "severity": 3, "screen": "New job, phone", "element": "+ button", "problem": "Covers a field", "fix": "Remove it"},
            {"area": "ux", "severity": 0, "problem": "Tiny thing"}]}))
        report = ux.report_markdown(result, title="Pass", scope="Whole product",
                                    shots=[{"file": "a.png", "route": "/", "width": 390, "dark": True}], when="2026-10-04 10:00")
        for part in ("# Pass", "## UX findings", "## Design findings", "**major** · New job, phone · + button (`design.overlap`): Covers a field Fix: Remove it",
                     "## Checklist", "(screens/a.png)"):
            self.assertIn(part, report)
        fix = ux.fix_job_text(result["findings"])
        self.assertIn("[major] New job, phone: Covers a field", fix)
        self.assertNotIn("Tiny thing", fix)  # cosmetic findings don't make the job


class CaptureTests(unittest.TestCase):
    def test_without_a_browser_capture_explains_what_to_do(self):
        cfg = ux.settings({"ui_review": {"url": "http://127.0.0.1:9/"}})
        with patch.object(ux, "find_browser", return_value=None), tempfile.TemporaryDirectory() as tmp:
            shots, problem = ux.capture_web(Path(tmp), cfg, Path(tmp) / "s", log=lambda *_: None)
        self.assertEqual(shots, [])
        self.assertIn("ORCHESTRATOR_BROWSER", problem)

    def test_an_app_that_is_not_running_and_has_no_start_command_is_explained(self):
        cfg = ux.settings({"ui_review": {"url": "http://127.0.0.1:9/"}})
        with patch.object(ux, "find_browser", return_value="/bin/true"), tempfile.TemporaryDirectory() as tmp:
            shots, problem = ux.capture_web(Path(tmp), cfg, Path(tmp) / "s", log=lambda *_: None)
        self.assertIn("isn't answering", problem)

    def test_each_model_cli_is_given_the_screenshots_its_own_way(self):
        from llm import image_args
        images = [Path("/tmp/s/a.png"), Path("/tmp/s/b.png")]
        self.assertEqual(image_args("codex exec", images), " -i /tmp/s/a.png -i /tmp/s/b.png")
        self.assertEqual(image_args("opencode run --model x", images), " -f /tmp/s/a.png -f /tmp/s/b.png")
        self.assertEqual(image_args("claude -p --model y", images), " --add-dir /tmp/s")
        self.assertEqual(image_args("gemini --model z --skip-trust --prompt - --yolo", images), " --include-directories /tmp/s")
        self.assertEqual(image_args("ollama run qwen", images), "")
        self.assertEqual(image_args("codex exec", None), "")


if __name__ == "__main__":
    unittest.main()


class NativeCaptureWiringTests(unittest.TestCase):
    def capture(self, ui_review):
        import ux_review_run as runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(runner, "ROOT", root),
                patch.object(runner.native, "capture_android", return_value=([{"file": "android-launch-light.png", "route": "Android, after launch", "width": 0, "dark": False}], "")) as android,
                patch.object(runner.native, "capture_macos", return_value=([], "My.app has no visible window to capture.")) as mac,
            ):
                shots, limits = runner.capture(ux.settings({"ui_review": ui_review}), root / "screens", dark=None)
            return shots, limits, android, mac

    def test_android_and_mac_captures_join_the_review_with_their_problems_as_limits(self):
        shots, limits, android, mac = self.capture({"android": {"package": "com.example.app"}, "macos": {"app": "build/My.app"}})
        self.assertEqual([s["file"] for s in shots], ["android-launch-light.png"])
        self.assertEqual(limits, ["My.app has no visible window to capture."])
        android.assert_called_once()
        mac.assert_called_once()

    def test_nothing_is_captured_or_claimed_when_no_platform_is_set_up(self):
        shots, limits, android, mac = self.capture({})
        self.assertEqual(shots, [])
        self.assertIn("No screens configured", limits[0])
        android.assert_not_called()
        mac.assert_not_called()

    def test_capture_reuses_running_live_preview_and_preview_url_when_url_unset(self):
        import os
        import ux_review_run as runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / ".orchestrator" / "output"
            dev_dir = out / "dev-previews"
            dev_dir.mkdir(parents=True)
            (dev_dir / "main.json").write_text(json.dumps({
                "branch": "feature-ui", "url": "http://127.0.0.1:4100", "direct": "http://127.0.0.1:4101", "pid": os.getpid()
            }))
            with patch.object(runner, "ROOT", root), patch.object(runner, "OUTPUT_DIR", out):
                resolved, source = runner.preview_web_target(ux.settings({}), branch="feature-ui")
                self.assertEqual((resolved["url"], source), ("http://127.0.0.1:4101", "live preview"))

                (dev_dir / "main.json").unlink()
                (root / ".orchestrator" / "project.json").write_text(json.dumps({
                    "preview_url": "http://localhost:5173", "preview_dev_command": "npm run dev"
                }))
                resolved2, source2 = runner.preview_web_target(ux.settings({}))
                self.assertEqual((resolved2["url"], resolved2["start_command"], source2),
                                 ("http://localhost:5173", "npm run dev", "preview settings"))

    def test_preview_web_target_does_not_reuse_wrong_branch_preview(self):
        import os
        import ux_review_run as runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / ".orchestrator" / "output"
            dev_dir = out / "dev-previews"
            dev_dir.mkdir(parents=True)
            (dev_dir / "main.json").write_text(json.dumps({
                "branch": "main", "url": "http://127.0.0.1:4100", "direct": "http://127.0.0.1:4101", "pid": os.getpid()
            }))
            with patch.object(runner, "ROOT", root), patch.object(runner, "OUTPUT_DIR", out):
                resolved_wrong, source_wrong = runner.preview_web_target(ux.settings({}), branch="feature-ui")
                self.assertEqual((resolved_wrong["url"], source_wrong), ("", ""))

                resolved_any, source_any = runner.preview_web_target(ux.settings({}), branch="")
                self.assertEqual((resolved_any["url"], source_any), ("http://127.0.0.1:4101", "live preview"))

    def test_capture_auto_starts_and_cleans_up_temporary_branch_preview(self):
        import subprocess
        import urllib.request
        import ux_review_run as runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *args: subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
            git("init", "-q", "-b", "main")
            git("config", "user.email", "test@example.invalid")
            git("config", "user.name", "Test")
            (root / "index.html").write_text("<h1>Main Version</h1>", encoding="utf-8")
            git("add", ".")
            git("commit", "-q", "-m", "main")
            git("checkout", "-q", "-b", "feature-ui")
            (root / "index.html").write_text("<h1>Feature UI Branch</h1>", encoding="utf-8")
            git("add", ".")
            git("commit", "-q", "-m", "feature")

            out = root / ".orchestrator" / "output"
            dev_dir = out / "dev-previews"
            dev_dir.mkdir(parents=True)
            fetched_body: list[str] = []

            def fake_capture_web(_root, web_cfg, _screens_dir, dark=None):
                with urllib.request.urlopen(web_cfg["url"], timeout=5) as resp:
                    fetched_body.append(resp.read().decode("utf-8"))
                return [{"file": "home.png", "route": "/", "width": 390, "dark": False}], ""

            with patch.object(runner, "ROOT", root), \
                 patch.object(runner, "OUTPUT_DIR", out), \
                 patch.object(runner.ux, "find_browser", return_value="/usr/bin/chromium"), \
                 patch.object(runner.ux, "capture_web", side_effect=fake_capture_web):
                shots, limits = runner.capture(ux.settings({}), root / "screens", dark=False, branch="feature-ui")

            self.assertEqual([s["file"] for s in shots], ["home.png"])
            self.assertEqual(len(fetched_body), 1)
            self.assertIn("Feature UI Branch", fetched_body[0])
            self.assertTrue(any("temporary live preview of feature-ui" in line for line in limits))
            self.assertFalse((dev_dir / "feature-ui.json").exists())

    def test_inferred_targets_prefers_preview_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            found = ux.inferred_targets(root, [], "", config={"preview_url": "http://localhost:4321", "preview_dev_command": "npm run preview"})
            self.assertEqual(found["web"]["url"], "http://localhost:4321")
            self.assertEqual(found["web"]["start_command"], "npm run preview")
            self.assertEqual(found["web"]["why"], "Preview settings")


class DetectedDeviceTests(unittest.TestCase):
    """A UI job gets native screenshots from the simulator/device setup the project already has."""

    def detect(self, raw, *, files="App.xcodeproj/project.pbxproj", xcode=True, xcrun="/usr/bin/xcrun", adb=None):
        import ux_review_run as runner
        project = type("P", (), {"uses_xcode": xcode})()
        with (
            patch.object(runner, "git_out", return_value=files),
            patch.object(runner, "PROJECT_CONFIG", project),
            patch.object(runner.shutil, "which", return_value=xcrun),
            patch.object(runner.native, "find_adb", return_value=adb),
        ):
            return runner.with_detected_devices(ux.settings(raw), raw)

    def test_xcode_project_turns_on_the_simulator_with_a_note(self):
        cfg, note = self.detect({})
        self.assertTrue(cfg["simulator"])
        self.assertIn("iOS simulator", note)

    def test_explicit_false_keeps_the_simulator_off(self):
        cfg, note = self.detect({"ui_review": {"simulator": False}})
        self.assertFalse(cfg["simulator"])
        self.assertEqual(note, "")

    def test_configured_targets_are_left_alone(self):
        raw = {"ui_review": {"macos": {"app": "build/My.app"}}}
        cfg, note = self.detect(raw)
        self.assertFalse(cfg["simulator"])
        self.assertEqual(note, "")

    def test_no_xcrun_means_no_simulator(self):
        cfg, note = self.detect({}, xcrun=None)
        self.assertFalse(cfg["simulator"])
        self.assertEqual(note, "")

    def test_control_semantics_checklist_item_exists_across_registry_prompt_and_ui(self):
        from orchestrator import ux_review
        self.assertIn("ux.control-semantics", ux_review.CHECKLIST["ux"])
        root = Path(__file__).resolve().parents[1]
        self.assertIn("ux.control-semantics", (root / "orchestrator" / "prompts" / "ux_reviewer.md").read_text(encoding="utf-8"))
        self.assertIn('"ux.control-semantics"', (root / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8"))

    def test_ux_reviewer_prompt_includes_surrounding_and_interaction_state_context(self):
        root = Path(__file__).resolve().parents[1]
        prompt = (root / "orchestrator" / "prompts" / "ux_reviewer.md").read_text(encoding="utf-8")
        self.assertIn("surrounding screen", prompt)
        self.assertIn("interaction states", prompt)
        self.assertIn("spatial placement", prompt)



REV, BASE_REV = "a1b2c3d4e5f6", "0f9e8d7c6b5a"
SHOT_FILE = "20261210-101010-123456-alerts-390-light--ab12cd34ef56.png"
CARD = "src/components/AlertsCard.tsx"


def reviewed(*findings, revision=REV, shots=None, files=(CARD,)):
    """A job as the UX review leaves it: what was captured of which revision, and what the reviewer found."""
    shots = [{"file": SHOT_FILE, "route": "/alerts", "width": 390, "dark": False, "phase": "after", "revision": REV}] if shots is None else shots
    return {"ux_review": {"revision": revision, "files": list(files), "screen_list": shots, "findings": list(findings),
                          "capture_status": "captured" if shots else "missing"}}


def finding(**over):
    base = {"area": "ux", "item": "ux.control-semantics", "severity": 3, "state": "default", "screen": "Alerts, phone",
            "element": "the On and Off buttons", "problem": "Two opposing buttons set one reversible setting.",
            "consequence": "People tap the wrong one and cannot see which is active.",
            "evidence": f"{SHOT_FILE} shows both buttons filled; {CARD}:42", "fix": "Use one labelled switch."}
    return {**base, **over}


class CorrectiveFindingEvidenceTests(unittest.TestCase):
    """A finding starts a bounded correction only when it names where it is, what it costs and what it rests on, and that
    evidence checks out against the capture of the revision under review. Severity alone never does."""

    def correctable(self, job, **kw):
        return ux.correctable_ux_findings(job, REV, **kw)

    def test_a_grounded_finding_is_correctable(self):
        found = self.correctable(reviewed(finding()))
        self.assertEqual([f["item"] for f in found], ["ux.control-semantics"])

    def test_copy_and_control_findings_can_rest_on_the_changed_code_alone(self):
        for item in ("ux.say-once", "ux.action-labels", "ux.control-semantics"):
            job = reviewed(finding(item=item, evidence=f"{CARD}:12 renders the status and a sentence repeating it"), shots=[])
            self.assertEqual(len(self.correctable(job)), 1, item)

    def test_a_high_severity_alone_is_not_enough(self):
        for missing in ("consequence", "evidence", "fix", "element", "screen"):
            self.assertEqual(self.correctable(reviewed(finding(severity=4, **{missing: ""}))), [], missing)

    def test_minor_and_taste_findings_never_correct_anything(self):
        self.assertEqual(self.correctable(reviewed(finding(severity=1))), [])
        self.assertEqual(self.correctable(reviewed(finding(item="design.tokens"))), [])      # looks, not behavior
        self.assertEqual(self.correctable(reviewed(finding(item=""))), [])

    def test_behaviour_defects_correct_but_looks_stay_advice(self):
        code_only = {"evidence": f"{CARD}:12 has no way to dismiss it"}
        for item in ("ux.menus", "ux.status", "ux.words", "design.focus"):
            self.assertEqual(len(self.correctable(reviewed(finding(item=item, **code_only), shots=[]))), 1, item)
        for item in ("design.tokens", "design.hierarchy", "design.sizing"):
            self.assertEqual(self.correctable(reviewed(finding(item=item))), [], item)
        # Spacing corrects only when it gets in the way, and only from a capture that shows it.
        self.assertEqual(self.correctable(reviewed(finding(item="design.spacing", severity=2))), [])
        self.assertEqual(len(self.correctable(reviewed(finding(item="design.spacing", severity=3)))), 1)
        self.assertEqual(self.correctable(reviewed(finding(item="design.spacing", **code_only), shots=[])), [])

    def test_a_visual_claim_needs_a_screenshot_that_exists_in_this_review(self):
        invented = finding(evidence="alerts-1440-dark.png shows the buttons overlapping")
        self.assertEqual(self.correctable(reviewed(invented)), [])
        no_screens = reviewed(finding(evidence="In the screenshot the buttons look cramped"), shots=[])
        self.assertEqual(self.correctable(no_screens), [])

    def test_screenshots_of_another_revision_cannot_establish_the_current_one(self):
        for seen in (BASE_REV, REV + "+dirty", ""):
            shot = {"file": SHOT_FILE, "route": "/alerts", "width": 390, "dark": False, "revision": seen}
            only_visual = finding(evidence=f"{SHOT_FILE} shows both buttons filled")
            self.assertEqual(self.correctable(reviewed(only_visual, shots=[shot])), [], seen or "unknown revision")
            self.assertFalse(ux.evidence_current(shot, REV))
        self.assertTrue(ux.evidence_current({"revision": REV}, REV))
        self.assertFalse(ux.evidence_current({"revision": REV}, ""))

    def test_a_pre_existing_problem_in_code_this_change_did_not_touch_is_not_corrective(self):
        elsewhere = finding(evidence="src/pages/Billing.tsx:9 repeats the status", item="ux.say-once")
        self.assertEqual(self.correctable(reviewed(elsewhere, shots=[])), [])

    def test_findings_from_an_earlier_revision_are_stale(self):
        code_only = finding(evidence=f"{CARD}:42 renders two buttons")
        job = reviewed(code_only, revision=BASE_REV, shots=[])
        self.assertEqual(self.correctable(job), [])                                     # the code has changed since this was found
        self.assertEqual(len(ux.correctable_ux_findings(job, BASE_REV)), 1)             # still current for the revision it describes

    def test_citing_a_test_does_not_establish_its_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "tests").mkdir()
            (Path(tmp) / "tests" / "alerts.test.tsx").write_text("it('toggles')")
            job = reviewed(finding(evidence="tests/alerts.test.tsx toggles both states at once"), shots=[])
            self.assertEqual(self.correctable(job, root=Path(tmp)), [])                      # it exists, but nothing here says it ran or passed

    def test_how_something_looks_needs_a_capture_of_that_state_not_just_code(self):
        for item in ("ux.grouping", "ux.one-primary"):
            code_only = reviewed(finding(item=item, evidence=f"{CARD}:42 renders two filled buttons"), shots=[])
            self.assertEqual(self.correctable(code_only), [], item)
            seen = reviewed(finding(item=item, evidence=f"{SHOT_FILE} shows two filled buttons"))
            self.assertEqual(len(self.correctable(seen)), 1, item)

    def test_how_something_behaves_needs_the_changed_code_or_a_capture_of_that_state(self):
        for item in ("ux.control-semantics", "ux.errors", "ux.empty-states", "ux.forms", "ux.destructive", "ux.no-duplicate-actions"):
            by_code = reviewed(finding(item=item, evidence=f"{CARD}:42 sets the value on click"), shots=[])
            by_capture = reviewed(finding(item=item, evidence=f"{SHOT_FILE} shows the saved state"))
            self.assertEqual((len(self.correctable(by_code)), len(self.correctable(by_capture))), (1, 1), item)

    def test_a_capture_of_another_state_does_not_support_a_finding_about_this_one(self):
        shot = {"file": SHOT_FILE, "route": "/alerts", "width": 390, "dark": False, "revision": REV, "state": "empty"}
        about_error = reviewed(finding(state="error", evidence=f"{SHOT_FILE} shows the failure message"), shots=[shot])
        self.assertEqual(self.correctable(about_error), [])
        about_empty = reviewed(finding(state="empty", evidence=f"{SHOT_FILE} shows nothing to start with"), shots=[shot])
        self.assertEqual(len(self.correctable(about_empty)), 1)
        blank = {**shot, "state": ""}                                                      # a configured page is the default state
        self.assertEqual(len(self.correctable(reviewed(finding(), shots=[blank]))), 1)
        self.assertEqual(self.correctable(reviewed(finding(state="loading", evidence=f"{SHOT_FILE} shows a spinner"), shots=[blank])), [])

    def test_the_affected_state_must_be_named(self):
        for state in ("", "glittery"):
            self.assertEqual(self.correctable(reviewed(finding(state=state))), [], state or "missing")

    def test_code_evidence_must_point_at_a_line_that_exists_in_the_changed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / CARD).parent.mkdir(parents=True)
            (Path(tmp) / CARD).write_text("one\ntwo\nthree\n")
            near = reviewed(finding(evidence=f"{CARD}:3 renders both buttons"), shots=[])
            far = reviewed(finding(evidence=f"{CARD}:300 renders both buttons"), shots=[])
            self.assertEqual(len(self.correctable(near, root=Path(tmp))), 1)
            self.assertEqual(self.correctable(far, root=Path(tmp)), [])

    def test_the_reviewers_answer_keeps_the_state_the_consequence_and_the_evidence(self):
        parsed = ux.parse_result(json.dumps({"summary": "x", "findings": [
            {"area": "ux", "item": "ux.empty-states", "severity": 3, "state": "In progress", "screen": "Alerts", "element": "list",
             "problem": "Nothing says what goes here.", "consequence": "A new person sees a blank page.", "evidence": SHOT_FILE, "fix": "Add one line."},
            {"area": "ux", "item": "ux.say-once", "severity": 2, "state": "bogus", "screen": "Alerts", "element": "badge", "problem": "Repeats."}]}))
        first, second = parsed["findings"]
        self.assertEqual((first["state"], first["consequence"], first["evidence"]), ("loading", "A new person sees a blank page.", SHOT_FILE))
        self.assertEqual((second["state"], second["consequence"], second["evidence"]), ("", "", ""))
        self.assertIn("Why it matters: A new person sees a blank page.", ux.finding_line(first))


class CaptureInventoryStatesTests(unittest.TestCase):
    def cfg(self):
        return ux.settings({"ui_review": {"url": "http://localhost:3000", "widths": [390], "dark_mode": False}})

    def test_the_capture_inventory_names_the_states_a_change_touches(self):
        plan = ux.capture_plan(self.cfg(), {"screens": [
            {"name": "No alerts", "route": "/alerts", "state": "empty", "actions": []},
            {"name": "Saving", "route": "/alerts", "state": "In progress", "actions": [{"click": "button.save"}]},
            {"name": "Plain", "route": "/alerts", "actions": []}]})
        self.assertEqual([s["state"] for s in plan["scenarios"]], ["empty", "loading", ""])
        with self.assertRaises(ux.ConfigError):
            ux.capture_plan(self.cfg(), {"screens": [{"route": "/alerts", "state": "glittery", "actions": []}]})

    def test_the_state_reaches_the_screenshot_record_and_the_reviewers_list(self):
        plan = ux.capture_plan(self.cfg(), {"screens": [{"name": "No alerts", "route": "/alerts", "state": "empty", "actions": []}]})
        with tempfile.TemporaryDirectory() as tmp, patch.object(ux, "find_browser", return_value="fixture"), \
             patch.object(ux, "reachable", return_value=True), patch.object(ux, "Browser") as browser:
            browser.return_value.__enter__.return_value.screenshot.return_value = b"fixture PNG"
            shots, _ = ux.capture_web(Path(tmp), {**plan, "routes": []}, Path(tmp), log=lambda *_: None)
        self.assertEqual(shots[0]["state"], "empty")
        prompt = ux.build_prompt("# checklist", scope="s", ask="a", conventions=("", ""), limits=[], code="", shot_dir=Path("/shots"),
                                 shots=[{**shots[0], "revision": REV},
                                        {**shots[0], "phase": "before", "revision": BASE_REV, "file": "before.png"}])
        self.assertIn("(/alerts, 390 px, empty state, revision a1b2c3d)", prompt)
        self.assertIn("empty state, BEFORE the change, revision 0f9e8d7)", prompt)


def subprocess_ls(root: Path) -> list[str]:
    import subprocess
    return subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout.splitlines()


def make_ui_repo(root: Path) -> None:
    """A small web app: Settings contains AlertsCard, AlertsCard is built from Button, Badge sits beside it, Billing is unrelated."""
    import subprocess
    files = {
        "src/pages/Settings.tsx": 'import { AlertsCard } from "../components/AlertsCard";\nexport const SettingsPage = () => <AlertsCard />;\n',
        CARD: 'import { Button } from "./Button";\nexport const AlertsCard = () => <Button>Alerts</Button>;\n',
        "src/components/Button.tsx": "export const Button = (p) => <button {...p} />;\n",
        "src/components/Badge.tsx": "export const Badge = (p) => <span {...p} />;\n",
        "src/pages/Billing.tsx": "export const BillingPage = () => <main>Billing</main>;\n",
        "docs/design-system.md": "# Design system\nUse the Button component.\n",
        "src/label.py": "LABEL = 'Save'\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class SurroundingExperienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        make_ui_repo(self.root)

    def test_the_surrounding_ui_is_found_from_imports_and_usage_not_file_names(self):
        around = ux.surrounding_ui(self.root, ["src/pages/Settings.tsx", CARD, "src/components/Button.tsx", "src/components/Badge.tsx",
                                               "src/pages/Billing.tsx"], [CARD])
        self.assertEqual(around["parents"], ["src/pages/Settings.tsx"])               # contains it: imports and renders it
        self.assertEqual(around["children"], ["src/components/Button.tsx"])           # what it is built from
        self.assertEqual(around["siblings"], ["src/components/Badge.tsx"])            # the comparable control beside it
        self.assertNotIn("src/pages/Billing.tsx", sum(around.values(), []))

    def test_a_name_half_the_app_mentions_does_not_make_every_file_a_parent(self):
        tracked = self.add_pages(10, "export const P = () => <Button>go</Button>;\n")   # a globally registered component: used, never imported
        around = ux.surrounding_ui(self.root, tracked + ["src/components/Button.tsx"], ["src/components/Button.tsx"])
        self.assertEqual(around["parents"], [])

    def add_pages(self, count, body):
        import subprocess
        names = [f"src/pages/Page{n}.tsx" for n in range(count)]
        for rel in names:
            (self.root / rel).write_text(body)
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True, capture_output=True)
        return names

    def reads(self, files, tracked=None, **kw):
        tracked = tracked or subprocess_ls(self.root)
        with patch.object(ux, "_read_text", wraps=ux._read_text) as read:
            around = ux.surrounding_ui(self.root, tracked, files, **kw)
        return around, {call.args[1] for call in read.call_args_list}

    def test_only_files_the_search_finds_are_read_not_every_interface_file(self):
        self.add_pages(30, "export const P = () => <main>Unrelated</main>;\n")
        around, read = self.reads([CARD])
        self.assertEqual(around["parents"], ["src/pages/Settings.tsx"])
        self.assertEqual(read, {CARD, "src/pages/Settings.tsx"})                       # not Billing, Badge, Button or the 30 pages

    def test_the_search_is_for_the_changed_files_own_name_and_symbols_only(self):
        with patch.object(ux, "_files_mentioning", wraps=ux._files_mentioning) as search:
            ux.surrounding_ui(self.root, subprocess_ls(self.root), [CARD])
        self.assertEqual({call.args[1] for call in search.call_args_list}, {"AlertsCard"})

    def test_a_generic_file_name_is_searched_by_its_folder(self):
        import subprocess
        (self.root / "src/components/alerts").mkdir()
        (self.root / "src/components/alerts/index.tsx").write_text("export default () => <i/>;\n")
        (self.root / "src/pages/Home.tsx").write_text('import Alerts from "../components/alerts";\n')
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True, capture_output=True)
        around, read = self.reads(["src/components/alerts/index.tsx"])
        self.assertEqual(around["parents"], ["src/pages/Home.tsx"])
        self.assertEqual(read, {"src/components/alerts/index.tsx", "src/pages/Home.tsx"})

    def test_a_name_used_everywhere_reads_a_bounded_number_of_files(self):
        self.add_pages(40, 'import { Button } from "../components/Button";\nexport const P = () => <Button/>;\n')
        around, read = self.reads(["src/components/Button.tsx"])
        self.assertLessEqual(len(read), ux.MAX_CANDIDATES + 1)
        self.assertLessEqual(len(around["parents"]), ux.MAX_SURROUNDING)

    def test_a_small_change_reads_the_component_and_its_containing_context_only(self):
        around, read = self.reads([CARD], small=True)
        self.assertEqual(read, {CARD, "src/pages/Settings.tsx"})
        self.assertEqual((around["children"], around["siblings"]), ([], []))

    def test_a_small_change_only_needs_its_containing_screen(self):
        around = ux.surrounding_ui(self.root, ["src/pages/Settings.tsx", CARD, "src/components/Button.tsx", "src/components/Badge.tsx"], [CARD], small=True)
        self.assertEqual(around, {"parents": ["src/pages/Settings.tsx"], "children": [], "siblings": []})

    def test_the_block_says_what_to_do_with_it_and_is_empty_for_non_interface_files(self):
        block = ux.surrounding_block(self.root, [CARD])
        self.assertIn("Surrounding interface (found from imports and usage", block)
        self.assertIn("src/pages/Settings.tsx", block)
        self.assertEqual(ux.surrounding_block(self.root, ["src/label.py"]), "")

    def test_change_size_separates_copy_tweaks_from_real_changes(self):
        tweak = "--- a/x.tsx\n+++ b/x.tsx\n@@\n-<b>Edit brief</b>\n+<b>Edit</b>\n"
        self.assertTrue(ux.change_is_small(tweak))
        self.assertFalse(ux.change_is_small("new file mode 100644\n+++ b/new.tsx\n+<div/>\n"))
        self.assertFalse(ux.change_is_small("+++ b/x.tsx\n" + "+<li/>\n" * 40))


class ContextReachesBuilderAndReviewerTests(unittest.TestCase):
    """The prompts as the real code assembles them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        make_ui_repo(self.root)

    def builder_prompt(self, job):
        import run_builder
        captured = {}

        def fake_run_llm(model, prompt, **_kw):
            captured["prompt"] = prompt
            raise RuntimeError("stop after the prompt is built")

        path = self.root / "j.json"
        path.write_text(json.dumps(job))
        with patch.object(run_builder, "run_llm", side_effect=fake_run_llm), patch.object(run_builder, "OUTPUT_DIR", self.root / "out"), \
             patch.object(run_builder, "ROOT", self.root), patch.object(run_builder, "require_build_space"), \
             patch.object(run_builder, "resolve_builder_model", return_value="claude-opus-4-8"):
            with self.assertRaises(RuntimeError):
                run_builder.run_builder(path)
        return captured["prompt"]

    def job(self, title, files):
        return {"job_id": "j-ux", "type": "feature-plan", "title": title,
                "plan": {"summary": title, "likely_files": files, "acceptance_criteria": ["It works"]}}

    def test_the_builder_sees_the_surrounding_screens_and_the_conventions(self):
        prompt = self.builder_prompt(self.job("Alerts switch", [CARD]))
        self.assertIn("Surrounding interface (found from imports and usage", prompt)
        for path in ("src/pages/Settings.tsx", "src/components/Button.tsx", "src/components/Badge.tsx"):
            self.assertIn(path, prompt)
        self.assertNotIn("src/pages/Billing.tsx", prompt)
        self.assertIn("docs/design-system.md", prompt)
        self.assertIn("Choose a control for its behavior", prompt)
        self.assertIn("Precedence:", prompt)

    def test_the_builder_is_asked_for_the_states_it_touches_in_the_existing_inventory(self):
        prompt = self.builder_prompt(self.job("Alerts switch", [CARD]))
        self.assertIn("### UI screenshot evidence", prompt)
        self.assertIn("ux-screens.json", prompt)
        self.assertIn('"state": "modal"', prompt)
        self.assertIn("default, loading, empty, error, disabled, success, modal, confirmation, navigation", prompt)
        self.assertIn("Name only the states this change touches", prompt)
        self.assertIn("A screenshot does not show that an interaction works", prompt)

    def test_a_job_that_touches_no_interface_gets_no_ux_requirements(self):
        prompt = self.builder_prompt({**self.job("Rename the label", ["src/label.py"]), "title": "Rename the label"})
        for text in ("Surrounding interface", "### UI screenshot evidence", "ux-screens.json", "Choose a control for its behavior"):
            self.assertNotIn(text, prompt)

    def test_the_code_reviewer_sees_the_same_surroundings_for_a_ui_diff_and_nothing_for_other_diffs(self):
        from orchestrator import design_system
        ui = design_system.context_block(self.root, "reviewer", job={"title": "Alerts switch"}, changed_files=[CARD])
        self.assertIn("src/pages/Settings.tsx", ui)
        self.assertIn("In context:", ui)
        self.assertEqual(design_system.context_block(self.root, "reviewer", job={"title": "Rename"}, changed_files=["src/label.py"]), "")

    def test_the_ux_reviewer_prompt_states_the_context_and_evidence_rules(self):
        prompt = (PACKAGE_ROOT / "orchestrator" / "prompts" / "ux_reviewer.md").read_text(encoding="utf-8")
        for text in ("Judge at the level the change lives at", "guidance, not law", "BEFORE the change", "Screenshots marked with another revision",
                     "Never ask for a switch where the change needs confirmation", '"consequence"', '"evidence"', '"state"',
                     "A severity alone never does"):
            self.assertIn(text, prompt)


BIG_DIFF = "+++ b/src/components/AlertsCard.tsx\n" + "+<Switch/>\n-<button>On</button>\n" * 15
TINY_DIFF = "+++ b/src/components/AlertsCard.tsx\n+<b>Edit</b>\n-<b>Edit brief</b>\n"


class ReviewedChangeEvidenceTests(unittest.TestCase):
    """`job_review` end to end with the browser and the model stubbed: what is captured, of which revision, and what the reviewer
    is given. Git is answered by a table so each case states its own situation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        make_ui_repo(self.root)
        self.job_id = "20261210-feature-1"

    def run_change(self, *, diff=BIG_DIFF, changed=CARD, manifest=None, prior=None, captured_revision=REV, existed=True,
                   baseline_shots="ok", shots_present=True):
        import ux_review_run as runner
        job = {"job_id": self.job_id, "branch": "feature", "base_branch": "main", "title": "Alerts switch"}
        if prior:
            job["ux_review"] = prior
        path = self.root / "job.json"
        path.write_text(json.dumps(job))
        if manifest is not None:
            (self.root / "output" / self.job_id).mkdir(parents=True, exist_ok=True)
            (self.root / "output" / self.job_id / "ux-screens.json").write_text(json.dumps(manifest))
        cfg = ux.settings({"ui_review": {"url": "http://localhost:3000", "widths": [390], "dark_mode": False}})
        revisions = {"feature^{commit}": REV, "main^{commit}": BASE_REV, "HEAD^{commit}": REV}

        def git(*args):
            if args[0] == "diff" and args[1] == "--name-only":
                return changed
            if args[0] == "diff":
                return diff
            if args[0] == "rev-parse":
                return revisions.get(args[-1], "")
            if args[0] == "ls-files":
                return "\n".join(p.relative_to(self.root).as_posix() for p in self.root.rglob("*.tsx"))
            return ""

        seen = {"capture_cfgs": [], "baselines": [], "prompts": []}

        def capture(plan, folder, **_kw):
            seen["capture_cfgs"].append(plan)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "alerts.png").write_bytes(b"after")
            return ([{"file": "alerts.png", "route": "/alerts", "name": "Alerts toggle", "state": "default", "width": 390, "dark": False,
                      "revision": captured_revision}] if shots_present else []), []

        def baseline(plan, out_dir, base, base_rev, job_id):
            seen["baselines"].append((base, base_rev, plan["routes"]))
            if baseline_shots != "ok":
                return [], ["Before screens of the base branch could not be captured; the change was judged on its result and the surrounding interface."]
            (out_dir / "baseline").mkdir(parents=True, exist_ok=True)
            (out_dir / "baseline" / "alerts-before.png").write_bytes(b"before")
            return [{"file": "alerts-before.png", "route": "/alerts", "name": "Alerts toggle", "state": "default", "width": 390, "dark": False,
                     "revision": base_rev, "phase": "before"}], []

        def review(prompt, shots, folder, **_kw):
            seen["prompts"].append((prompt, [s["file"] for s in shots]))
            return ux.parse_result("{}"), "{}", "fixture"

        with patch.object(runner, "ROOT", self.root), patch.object(runner, "OUTPUT_DIR", self.root / "output"), \
             patch.object(runner, "project_settings", return_value=cfg), patch.object(runner, "git_out", side_effect=git), \
             patch.object(runner, "existed_at", return_value=existed), patch.object(runner, "capture", side_effect=capture), \
             patch.object(runner, "baseline", side_effect=baseline), patch.object(runner, "review", side_effect=review), \
             contextlib.redirect_stdout(io.StringIO()):
            code = runner.job_review(path)
        seen["code"] = code
        seen["job"] = json.loads(path.read_text())
        return seen

    MANIFEST = {"routes": ["/alerts"], "screens": [
        {"name": "Alerts toggle", "route": "/alerts", "state": "default", "actions": []},
        {"name": "Billing dialog", "route": "/billing", "state": "modal", "actions": [{"click": "button.pay"}]}]}

    def test_after_captures_carry_the_revision_they_show_and_the_review_records_it(self):
        seen = self.run_change(manifest=self.MANIFEST)
        record = seen["job"]["ux_review"]
        self.assertEqual((record["revision"], record["base_revision"], record["capture_status"]), (REV, BASE_REV, "captured"))
        after = [s for s in record["screen_list"] if s.get("phase") != "before"]
        self.assertEqual([s["revision"] for s in after], [REV])
        self.assertEqual(seen["code"], 0)

    def test_a_meaningful_change_to_existing_ui_is_also_captured_as_it_was_before(self):
        seen = self.run_change(manifest=self.MANIFEST)
        self.assertEqual(seen["baselines"], [("main", BASE_REV, [])])                    # only the states the change names, not the whole app
        before = [s for s in seen["job"]["ux_review"]["screen_list"] if s.get("phase") == "before"]
        self.assertEqual([(s["revision"], s["state"]) for s in before], [(BASE_REV, "default")])
        prompt, opened = seen["prompts"][0]
        self.assertIn("BEFORE the change, revision 0f9e8d7", prompt)
        self.assertEqual(len(opened), 2)                                                 # the reviewer opens the before and the after
        self.assertTrue(all((self.root / "output" / self.job_id / "ux-review" / "screens" / name).is_file() for name in opened))
        self.assertIn("Surrounding interface", prompt)
        self.assertIn("src/pages/Settings.tsx", prompt)

    def test_a_small_change_gets_no_baseline_and_only_its_containing_screen(self):
        seen = self.run_change(diff=TINY_DIFF, manifest=self.MANIFEST)
        self.assertEqual(seen["baselines"], [])
        self.assertEqual(len(seen["capture_cfgs"]), 1)                                   # one capture for the change, as before
        prompt = seen["prompts"][0][0]
        self.assertIn("src/pages/Settings.tsx", prompt)
        self.assertNotIn("src/components/Badge.tsx", prompt)                             # no sibling survey for a label tweak

    def test_a_new_screen_is_judged_against_its_neighbours_not_a_baseline_that_cannot_exist(self):
        seen = self.run_change(manifest=self.MANIFEST, existed=False)
        self.assertEqual(seen["baselines"], [])
        self.assertIn("Surrounding interface", seen["prompts"][0][0])

    def test_without_a_capture_plan_there_is_nothing_to_compare_and_nothing_extra_is_captured(self):
        seen = self.run_change(manifest=None)
        self.assertEqual(seen["baselines"], [])

    def test_when_the_before_screens_cannot_be_had_the_review_goes_on_and_says_so(self):
        seen = self.run_change(manifest=self.MANIFEST, baseline_shots="none")
        record = seen["job"]["ux_review"]
        self.assertEqual(seen["code"], 0)
        self.assertTrue(any("Before screens of the base branch could not be captured" in line for line in record["capture_limits"]))
        self.assertEqual(len(seen["prompts"]), 1)                                        # not a gate: the review still ran

    def test_screens_that_cannot_be_tied_to_the_reviewed_revision_are_context_not_evidence(self):
        for shown in ("", BASE_REV, REV + "+dirty"):
            seen = self.run_change(manifest=self.MANIFEST, captured_revision=shown)
            record = seen["job"]["ux_review"]
            self.assertEqual(record["capture_status"], "unverified", shown)
            self.assertTrue(any("can't be tied to the reviewed revision" in line for line in record["capture_limits"]), shown)
            visual = {**finding(evidence=f"alerts.png shows both buttons filled"), }
            record = {**seen["job"], "ux_review": {**record, "findings": [visual]}}
            self.assertEqual(ux.correctable_ux_findings(record, REV), [], shown)

    def test_missing_screenshots_do_not_stop_the_review_or_the_job(self):
        seen = self.run_change(manifest=self.MANIFEST, shots_present=False)
        self.assertEqual(seen["code"], 0)
        self.assertEqual(seen["job"]["ux_review"]["capture_status"], "missing")
        self.assertEqual(len(seen["prompts"]), 1)

    def test_a_change_without_interface_files_gets_no_ux_review_at_all(self):
        seen = self.run_change(changed="src/label.py", diff="")
        self.assertEqual((seen["capture_cfgs"], seen["baselines"], seen["prompts"]), ([], [], []))
        self.assertEqual(seen["job"]["ux_review"], {"at": seen["job"]["ux_review"]["at"], "skipped": "No interface files changed."})

    def test_after_a_correction_only_the_flagged_screen_is_looked_at_again(self):
        prior = {"revision": BASE_REV, "files": [CARD], "findings": [finding(screen="Alerts toggle, phone")]}
        seen = self.run_change(manifest=self.MANIFEST, prior=prior)
        plan = seen["capture_cfgs"][0]
        self.assertEqual([s["name"] for s in plan["scenarios"]], ["Alerts toggle"])
        self.assertEqual(plan["routes"], [])                                             # not the configured pages or the other screens
        self.assertEqual(seen["baselines"], [])
        scope = seen["prompts"][0][0]
        self.assertIn("re-check after a correction", scope)
        self.assertIn("Reassess only these screens", scope)
        self.assertIn("Two opposing buttons set one reversible setting.", scope)
        self.assertEqual(seen["job"]["ux_review"]["reassessed"], ["alerts toggle, phone"])

    def test_a_vague_earlier_finding_never_hides_the_change(self):
        prior = {"revision": BASE_REV, "files": [CARD], "findings": [finding(screen="Somewhere else")]}
        seen = self.run_change(manifest=self.MANIFEST, prior=prior)
        self.assertEqual(len(seen["capture_cfgs"][0]["scenarios"]), 2)
        self.assertEqual(seen["job"]["ux_review"]["reassessed"], [])

    def test_the_same_revision_is_a_fresh_review_not_a_re_check(self):
        prior = {"revision": REV, "files": [CARD], "findings": [finding(screen="Alerts toggle, phone")]}
        seen = self.run_change(manifest=self.MANIFEST, prior=prior)
        self.assertEqual(len(seen["capture_cfgs"][0]["scenarios"]), 2)


class BeforeCaptureTests(unittest.TestCase):
    """`baseline`: the same states on the base branch, kept with the revision they show and reused while nothing changed."""

    def setUp(self):
        import ux_review_run as runner
        self.runner = runner
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)
        plan = ux.capture_plan(ux.settings({"ui_review": {"url": "http://localhost:3000", "widths": [390], "dark_mode": False}}),
                               {"screens": [{"name": "Alerts toggle", "route": "/alerts", "actions": []}]})
        self.cfg = {**plan, "routes": []}
        self.calls = []

    def fake_capture(self, revision=BASE_REV):
        def capture(cfg, folder, **kw):
            self.calls.append(kw)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "alerts.png").write_bytes(b"before")
            return [{"file": "alerts.png", "route": "/alerts", "width": 390, "dark": False, "revision": revision}], ["from a preview"]
        return capture

    def baseline(self, base_rev=BASE_REV, revision=BASE_REV):
        with patch.object(self.runner, "capture", side_effect=self.fake_capture(revision)):
            return self.runner.baseline(self.cfg, self.out, "main", base_rev, "job-1")

    def test_the_base_branch_is_captured_with_only_its_own_web_preview(self):
        shots, limits = self.baseline()
        self.assertEqual([(s["phase"], s["revision"]) for s in shots], [("before", BASE_REV)])
        self.assertEqual(self.calls[0]["branch"], "main")
        self.assertTrue(self.calls[0]["web_only"])
        self.assertTrue((self.out / "baseline" / "alerts.png").is_file())

    def test_matching_screens_are_reused_instead_of_captured_again(self):
        self.baseline()
        shots, _ = self.baseline()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(shots[0]["phase"], "before")

    def test_a_new_base_revision_or_a_different_plan_captures_again(self):
        self.baseline()
        self.baseline(base_rev="1111111", revision="1111111")
        self.assertEqual(len(self.calls), 2)
        self.cfg = {**self.cfg, "scenarios": []}
        self.baseline(base_rev="1111111", revision="1111111")
        self.assertEqual(len(self.calls), 3)

    def test_a_capture_that_does_not_show_the_base_revision_is_discarded(self):
        shots, limits = self.baseline(revision=REV)                                       # this checkout, not the base branch
        self.assertEqual(shots, [])
        self.assertTrue(any("Before screens of the base branch could not be captured" in line for line in limits))
        self.assertFalse((self.out / "baseline").exists())


class CaptureRevisionTests(unittest.TestCase):
    """`capture` tags each screenshot with the revision it shows and never lets a fixed address stand in for a branch."""

    def setUp(self):
        import ux_review_run as runner
        self.runner = runner
        self.cfg = ux.settings({"ui_review": {"widths": [390], "dark_mode": False}})
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_capture(self, cfg, *, preview, **kw):
        shot = {"file": "a.png", "route": "/", "width": 390, "dark": False}
        with patch.object(self.runner, "preview_web_target", return_value=preview), \
             patch.object(self.runner, "revision_of", side_effect=lambda ref: {"feature": REV, "main": BASE_REV}.get(ref, "")), \
             patch.object(self.runner, "working_tree_revision", return_value="wt-rev"), \
             patch.object(self.runner, "can_auto_preview", return_value=False), \
             patch.object(ux, "capture_web", return_value=([dict(shot)], "")):
            return self.runner.capture(cfg, Path(self.tmp.name), dark=None, **kw)

    def test_a_branch_matched_live_preview_shows_that_branch(self):
        shots, _ = self.run_capture(self.cfg, preview=({**self.cfg, "url": "http://p"}, "live preview"), branch="feature")
        self.assertEqual(shots[0]["revision"], REV)

    def test_a_configured_address_shows_an_unknown_revision(self):
        cfg = {**self.cfg, "url": "http://localhost:3000"}
        shots, _ = self.run_capture(cfg, preview=(cfg, ""), branch="feature")
        self.assertEqual(shots[0]["revision"], "")

    def test_preview_settings_show_this_checkout(self):
        shots, _ = self.run_capture(self.cfg, preview=({**self.cfg, "url": "http://p"}, "preview settings"), branch="feature")
        self.assertEqual(shots[0]["revision"], "wt-rev")

    def test_a_before_capture_refuses_anything_but_a_preview_of_that_branch(self):
        cfg = {**self.cfg, "url": "http://localhost:3000"}
        shots, _ = self.run_capture(cfg, preview=(cfg, ""), branch="main", web_only=True)
        self.assertEqual(shots, [])
        shots, _ = self.run_capture(self.cfg, preview=({**self.cfg, "url": "http://p"}, "preview settings"), branch="main", web_only=True)
        self.assertEqual(shots, [])
        shots, _ = self.run_capture(self.cfg, preview=({**self.cfg, "url": "http://p"}, "live preview"), branch="main", web_only=True)
        self.assertEqual(shots[0]["revision"], BASE_REV)

    def test_the_working_tree_is_marked_dirty_while_tracked_files_differ(self):
        outputs = {("rev-parse", "--verify", "--quiet", "HEAD^{commit}"): REV, ("status", "--porcelain", "--untracked-files=no"): " M a.tsx"}
        with patch.object(self.runner, "git_out", side_effect=lambda *a: outputs.get(a, "")):
            self.assertEqual(self.runner.working_tree_revision(), REV + "+dirty")
        outputs[("status", "--porcelain", "--untracked-files=no")] = ""
        with patch.object(self.runner, "git_out", side_effect=lambda *a: outputs.get(a, "")):
            self.assertEqual(self.runner.working_tree_revision(), REV)


class UxFindingsInTheCodeReviewTests(unittest.TestCase):
    """What the code reviewer is told about the UX review, via the real `review_ready` prompt assembly: material evidence-checked
    findings can drive a correction; everything else is advisory and the job completes either way."""

    def prompt_for(self, ux_review_record):
        import os
        import review_ready as rr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_ui_repo(root)
            brief = root / "brief.md"
            brief.write_text("Replace the On and Off buttons with a switch")
            job_file = root / "job.json"
            job_file.write_text(json.dumps({"job_id": "j", "type": "feature-plan", "ux_review": ux_review_record}))
            diff = ("diff --git a/src/components/AlertsCard.tsx b/src/components/AlertsCard.tsx\n--- a/src/components/AlertsCard.tsx\n"
                    "+++ b/src/components/AlertsCard.tsx\n@@ -1 +1 @@\n-<button>On</button>\n+<Switch/>\n")
            prompts = []

            def fake(model, prompt, **kwargs):
                prompts.append(prompt)
                return ("## Blockers\nNone\n", "m", "sid")

            argv = ["review_ready.py", "7", "--brief-file", str(brief), "--job-file", str(job_file), "--reviewer", "x"]
            pr = json.dumps({"headRefOid": REV, "baseRefName": "main"})
            with patch.object(sys, "argv", argv), patch.object(rr, "ROOT", root), patch.object(rr, "OUTPUT_DIR", root / "out"), \
                 patch.object(rr, "gh_text", return_value=pr), patch.object(rr, "load_pr_diff", return_value=diff), \
                 patch.object(rr, "run_llm", side_effect=fake), open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
                rr.main()
        return prompts[0]

    def test_a_material_finding_reaches_the_reviewer_with_its_screen_consequence_and_evidence(self):
        prompt = self.prompt_for(reviewed(finding())["ux_review"])
        self.assertIn("UX Review Violations (material, evidence-checked against this revision", prompt)
        self.assertIn("Alerts, phone · the On and Off buttons (default state): Two opposing buttons set one reversible setting.", prompt)
        self.assertIn("Consequence: People tap the wrong one", prompt)
        self.assertIn("-> Fix: Use one labelled switch.", prompt)
        self.assertIn("src/pages/Settings.tsx", prompt)                                # the code reviewer also sees the surroundings

    def test_optional_stale_and_unsupported_findings_add_nothing_to_correct(self):
        record = reviewed(finding(severity=1), finding(item="design.tokens"), finding(evidence="alerts-1440-dark.png looks cramped"),
                          finding(consequence=""))["ux_review"]
        self.assertNotIn("UX Review Violations", self.prompt_for(record))
        self.assertNotIn("UX Review Violations", self.prompt_for({**reviewed(finding())["ux_review"], "revision": BASE_REV}))
