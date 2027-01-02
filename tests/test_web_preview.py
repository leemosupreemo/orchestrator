from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.scripts import web_preview
from orchestrator.web import server as ui

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


class WebPreviewScriptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_branch_names_become_valid_channel_ids(self):
        self.assertEqual(web_preview.channel_name("feature/Login_Page"), "feature-login-page")
        self.assertEqual(web_preview.channel_name("///"), "preview")
        self.assertLessEqual(len(web_preview.channel_name("a" * 100)), 36)

    def test_it_reads_the_url_from_firebases_reply(self):
        reply = 'i  hosting: deploying\n{"status": "success", "result": {"site": {"site": "site", "url": "https://site--b-x.web.app", "expireTime": "2026-11-16T00:00:00Z"}}}'
        self.assertEqual(web_preview.preview_url(reply), ("https://site--b-x.web.app", "2026-11-16T00:00:00Z"))
        with self.assertRaises(ValueError):
            web_preview.preview_url('{"status": "error", "error": "Not signed in"}')

    def test_it_builds_with_the_projects_own_build(self):
        self.assertEqual(web_preview.build_commands(self.root, {}), [])  # plain static site: nothing to build
        (self.root / "package.json").write_text(json.dumps({"scripts": {"build": "vite build"}}))
        self.assertEqual(web_preview.build_commands(self.root, {}), [["npm", "install"], ["npm", "run", "build"]])
        (self.root / "package-lock.json").write_text("{}")
        self.assertEqual(web_preview.build_commands(self.root, {})[0], ["npm", "ci"])
        self.assertEqual(web_preview.build_commands(self.root, {"preview_build_command": "make site"}), [["/bin/sh", "-c", "make site"]])

    def test_firebase_project_comes_from_project_json_or_firebaserc(self):
        self.assertEqual(web_preview.recorded_project(self.root, {}), "")
        self.assertEqual(web_preview.firebase_project(self.root, {}), web_preview.new_project_id(self.root))
        (self.root / ".firebaserc").write_text(json.dumps({"projects": {"default": "my-site"}}))
        self.assertEqual(web_preview.firebase_project(self.root, {}), "my-site")
        self.assertEqual(web_preview.firebase_project(self.root, {"firebase_project": "other"}), "other")


    def test_a_new_projects_id_is_valid_and_the_same_every_time(self):
        app = self.root / "123 Galaga Arcade: Build a Playable Clone"
        app.mkdir()
        made = web_preview.new_project_id(app)
        self.assertRegex(made, r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
        self.assertTrue(made.startswith("galaga-arcade"))
        self.assertEqual(web_preview.new_project_id(app), made)

    def test_a_project_with_no_hosting_settings_gets_them_for_what_was_built(self):
        (self.root / "package.json").write_text("{}")
        (self.root / "index.html").write_text("source")
        with self.assertRaises(ValueError):  # never the unbuilt source folder
            web_preview.hosting_settings(self.root)
        (self.root / "dist").mkdir()
        (self.root / "dist" / "index.html").write_text("built")
        web_preview.hosting_settings(self.root)
        self.assertEqual(json.loads((self.root / "firebase.json").read_text())["hosting"]["public"], "dist")

    def test_the_first_publish_creates_the_project_once_and_remembers_it(self):
        ran = []
        with patch.object(web_preview.subprocess, "run", lambda command, **kw: ran.append(command) or web_preview.subprocess.CompletedProcess(command, 0, "", "")):
            self.assertTrue(web_preview.create_project(self.root, "galaga-abc123"))
        self.assertEqual(ran[0][:3], ["firebase", "projects:create", "galaga-abc123"])
        self.assertEqual(web_preview.recorded_project(self.root, {}), "galaga-abc123")


class WebProjectDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_web_projects_are_told_apart_from_phone_apps(self):
        self.assertFalse(ui.is_web_app(self.root, {}))
        (self.root / "package.json").write_text("{}")
        self.assertTrue(ui.is_web_app(self.root, {}))
        (self.root / "App.xcodeproj").mkdir()  # a phone app with a package.json is still a phone app
        self.assertFalse(ui.is_web_app(self.root, {}))

    def test_gaps_say_what_to_set_up_and_clear_when_ready(self):
        with patch.object(ui.shutil, "which", return_value=None):
            gaps = ui.web_preview_gaps(self.root, {})
        self.assertTrue(any("npm install -g firebase-tools" in g for g in gaps))
        self.assertFalse(any("firebase init hosting" in g for g in gaps))  # publishing sets hosting up itself
        (self.root / "firebase.json").write_text(json.dumps({"hosting": {"public": "dist"}}))
        (self.root / ".firebaserc").write_text(json.dumps({"projects": {"default": "my-site"}}))
        with patch.object(ui.shutil, "which", return_value="/usr/local/bin/firebase"):
            self.assertEqual(ui.web_preview_gaps(self.root, {}), [])

    def test_the_action_takes_a_branch_and_confirms_first(self):
        argv = ui.build_web_preview({"branch": "feature/x"}, self.root)
        self.assertEqual(argv[-5:], ["web_preview.py", "--branch", "feature/x", "--root", str(self.root)])
        with self.assertRaises(ui.UIError):
            ui.build_web_preview({"branch": "--upload-pack=evil"}, self.root)
        self.assertIn("anyone with the link", ui.ACTIONS["web_preview"].confirm)

    def test_delivery_shows_a_preview_in_place_of_sending_to_devices(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('<h2>${web ? "Web preview" : "Test builds"}</h2>', app)
        self.assertIn("${web ? previewBlock : `", app)  # a web project shows the preview, never the send setup
        self.assertIn('id="delivery-send"${!web && !targetReady ? " hidden" : ""}', app)
        self.assertIn('runAction("web_preview", { branch: selected_branch })', app)
        export = app.split("async export_job_bundle(params)", 1)[1].split("\n  },", 1)[0]
        self.assertNotIn('runAction("web_preview"', export)
        self.assertIn('downloadText(', export)
        self.assertIn('downloadApiFile(', export)


if __name__ == "__main__":
    unittest.main()


class ProjectsPageHeaderTests(unittest.TestCase):
    """The Projects page: no sentence under the title, and the filters (All, GitHub, Other Git hosts, On this computer) on a line
    of their own below "Your projects" instead of beside it."""

    def test_there_is_no_line_under_the_title(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app = (static / "app.js").read_text()
        self.assertNotIn("Manage and switch between codebases", app)
        view = app[app.index('title: "Projects",'):]
        self.assertTrue(view.startswith('title: "Projects",\n    sub: "",'))

    def test_the_filters_sit_under_the_heading(self):
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        rule = css[css.index(".projects-head {"):].splitlines()[0]
        self.assertIn("flex-direction: column", rule)
        self.assertIn("align-items: flex-start", rule)
        self.assertNotIn("space-between", rule)  # not pushed to the far side of the heading


class ProjectKindTests(unittest.TestCase):
    """Projects are labelled Web, Desktop or Mobile wherever they're named."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)

    def unity_project(self, folder="DaocUnity", targets=""):
        unity = self.root / folder
        (unity / "ProjectSettings").mkdir(parents=True)
        (unity / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 6000.6.6f1\n")
        (unity / "Assets/Editor").mkdir(parents=True)
        (unity / "Assets/Editor/Build.cs").write_text(targets)
        (self.root / "package.json").write_text(json.dumps({"dependencies": {"puppeteer": "^25.16.0"}}))

    def test_nested_unity_mobile_build_beats_node_tooling(self):
        self.unity_project(targets="target = BuildTarget.iOS; target = BuildTarget.StandaloneOSX;")
        self.assertEqual(ui.project_kind(self.root, {}), "mobile")
        self.assertTrue(ui.is_mobile_app(self.root, {}))
        self.assertFalse(ui.is_web_app(self.root, {}))
        self.assertEqual(ui.project_kind(self.root, {"project_kind": "desktop"}), "desktop")

    def test_unity_desktop_build_is_not_a_web_or_phone_app(self):
        self.unity_project(folder=".", targets="target = BuildTarget.StandaloneOSX;")
        self.assertEqual(ui.project_kind(self.root, {}), "desktop")
        self.assertFalse(ui.is_mobile_app(self.root, {}))
        self.assertFalse(ui.is_web_app(self.root, {}))

    def test_unity_without_build_targets_does_not_infer_web_from_tooling(self):
        self.unity_project()
        self.assertEqual(ui.project_kind(self.root, {}), "")
        self.assertFalse(ui.is_web_app(self.root, {}))

    def test_unity_webgl_build_can_be_a_web_app(self):
        self.unity_project(targets="target = BuildTarget.WebGL;")
        self.assertEqual(ui.project_kind(self.root, {}), "web")
        self.assertTrue(ui.is_web_app(self.root, {}))

    def test_unity_android_build_is_mobile_and_commented_targets_are_ignored(self):
        self.unity_project(targets="// BuildTarget.iOS\n/* BuildTarget.StandaloneOSX */\ntarget = BuildTarget.Android;")
        self.assertEqual(ui.project_kind(self.root, {}), "mobile")
        self.assertTrue(ui.is_mobile_app(self.root, {}))
        self.assertFalse(ui.is_web_app(self.root, {}))

    def test_commented_unity_build_target_does_not_choose_a_platform(self):
        self.unity_project(targets="// BuildTarget.iOS\n/* BuildTarget.StandaloneOSX */")
        self.assertEqual(ui.project_kind(self.root, {}), "")

    def xcode(self, sdk):
        (self.root / "App.xcodeproj").mkdir(exist_ok=True)
        (self.root / "App.xcodeproj" / "project.pbxproj").write_text(f"SDKROOT = {sdk};\n")

    def test_apple_projects_follow_the_platform_they_build_for(self):
        self.xcode("iphoneos")
        self.assertEqual(ui.project_kind(self.root, {}), "mobile")
        self.xcode("macosx")
        self.assertEqual(ui.project_kind(self.root, {}), "desktop")

    def test_package_json_tells_desktop_mobile_and_web_apart(self):
        (self.root / "package.json").write_text(json.dumps({"devDependencies": {"electron": "^30"}}))
        self.assertEqual(ui.project_kind(self.root, {}), "desktop")
        (self.root / "package.json").write_text(json.dumps({"dependencies": {"react-native": "0.74"}}))
        self.assertEqual(ui.project_kind(self.root, {}), "mobile")
        (self.root / "package.json").write_text(json.dumps({"dependencies": {"react": "19"}}))
        self.assertEqual(ui.project_kind(self.root, {}), "web")

    def test_android_and_unknown_projects_and_the_override(self):
        self.assertEqual(ui.project_kind(self.root, {}), "")  # nothing to go on: no label
        (self.root / "android").mkdir()
        self.assertEqual(ui.project_kind(self.root, {}), "mobile")
        self.assertEqual(ui.project_kind(self.root, {"project_kind": "Desktop"}), "desktop")  # project.json wins

    def test_the_label_shows_in_the_sidebar_picker_phone_header_and_project_cards(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app = (static / "app.js").read_text()
        self.assertIn('const KIND_LABELS = { web: "web app", desktop: "desktop app", mobile: "mobile app" };', app)
        css = (static / "style.css").read_text()
        # Centred on the line it sits in, not dropped to the lowercase letters' middle
        self.assertIn(".project-switch > .label { display: flex; align-items: center;", css)
        self.assertIn(".mobile-title { display: flex; align-items: center; justify-content: center;", css)
        self.assertIn('<span class="mobile-title-name">', app)
        self.assertIn('${KIND_LABELS[o.kind] ? ` · ${KIND_LABELS[o.kind]}` : ""}', app)  # project picker
        self.assertEqual(app.count("setMobileProjectTitle("), 5)  # phone header also names a project while it downloads or switches (4 callers + definition)
        self.assertIn('<div class="project-card-badges">\n          ${kindPill(p.kind)}', app)
        self.assertIn('<span id="project-kind"></span>', (static / "index.html").read_text())
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertGreaterEqual(server.count('"kind": project_kind('), 3)  # the open project and the project cards

    def test_a_project_keeps_its_label_in_the_picker_while_another_is_open(self):
        web, other = self.root / "site", self.root / "other"
        for folder in (web, other):
            (folder / ".orchestrator").mkdir(parents=True)
        (web / ".orchestrator" / "project.json").write_text(json.dumps({"project_kind": "web"}))
        with patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(self.root / "state")}), \
             patch.object(ui, "github_repos", return_value={"repos": []}):
            ui.remember_project(web)
            ui.remember_project(other)
            ui.project_state(web)  # opening it records what it is
            entry = next(p for p in ui.project_state(other)["recent"] if p["name"] == "site")
        self.assertEqual(entry["kind"], "web")

    def test_home_names_the_project_larger_and_switches_it_like_the_sidebar(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app, css = (static / "app.js").read_text(), (static / "style.css").read_text()
        self.assertIn('titleHtml: homeProjectTitle(p)', app)
        fn = app[app.index("function homeProjectTitle"):][:900]
        self.assertIn('class="home-project-select"', fn)
        self.assertIn('aria-label="Switch project"', fn)
        self.assertIn('renderProjectSelect($(".home-project-select"))', app)
        self.assertIn('e.target.matches("#project-select, .home-project-select, .mobile-project-select")', app)
        self.assertIn('body[data-page="home"] #page-title { font-size: var(--type-home); }', css)
        # Top bar titles are the page size plus 10% (the line under them is not), and Home's is 10% over that
        self.assertIn('--type-title: 26px;', css)
        self.assertIn('--type-home: 26px;', css)
        self.assertIn('.topbar h1 { font-size: var(--type-title); font-weight: var(--weight-bold); }', css)
        self.assertNotIn('body[data-page="tests"] #page-title', css)
        self.assertIn('body[data-page="product"] #page-title, body[data-page="activity"] #page-title { display: none; }', css)

    def test_the_phone_header_name_switches_projects_like_the_sidebar(self):
        static = PACKAGE_ROOT / "orchestrator" / "web" / "static"
        app, css = (static / "app.js").read_text(), (static / "style.css").read_text()
        fn = app[app.index("function setMobileProjectTitle"):].split("\n}\n", 1)[0]
        self.assertIn('class="mobile-project-select"', fn)
        self.assertIn('aria-label="Switch project"', fn)
        self.assertIn('renderProjectSelect(mobileTitle.querySelector(".mobile-project-select"))', fn)
        self.assertIn(".mobile-project-select { position: absolute; inset: 0;", css)

    def test_the_tests_page_counts_suites_in_their_card_and_says_how_to_measure_coverage(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        page = app[app.index("pages.tests = async"):][:9000]
        self.assertNotIn('sub: `${withTests.length} suites', page)
        self.assertIn('<h2>Suites <span class="count">${plural(withTests.length, "suite")} · ${plural(total, "test")}</span></h2>', page)
        self.assertIn('Not measured yet. ${matchMedia("(pointer: coarse)").matches ? "Tap" : "Click"} Calculate to populate.', page)
        self.assertIn('class="btn small${measured ? "" : " primary"}" id="recalc-coverage"', page)
        self.assertIn('<label class="yolo-switch coverage-sub-option"><input type="checkbox" role="switch" name="free"', app)

    def test_the_phone_tab_bar_grows_the_chosen_icon_smoothly(self):
        css = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertIn(".tabbar a.active .icon { transform: scale(1.14); }", css)
        self.assertIn(".tabbar .icon { transform-origin: 50% 60%; transition: transform var(--motion-medium)", css)  # off with reduced motion


class QuietExportTests(unittest.TestCase):
    """Exporting a job's bundle is an errand, not work on the job: it runs in the background and the job stays idle."""

    def test_export_runs_do_not_make_the_job_busy(self):
        self.assertIn("export_job", ui.SIDE_ACTIONS)
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn("s.action not in SIDE_ACTIONS", server)
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('runs.find((r) => r.running && !SIDE_RUNS.has(r.action))', app)
        self.assertIn('const SIDE_RUNS = new Set(["export_job"', app)
        dialog = app[app.index("async export_job_bundle(params)"):app.index("async run_visual_check(params)")]
        self.assertNotIn('runAction("export_job"', dialog)  # no run page
        self.assertNotIn('api("runs"', dialog)
        self.assertIn('toast("Download started", "info")', dialog)


class FailedTestSummaryTests(unittest.TestCase):
    """A failed test run says which tests failed, and why, in the summary on top."""

    def test_names_and_reasons_come_from_common_runners(self):
        from orchestrator import run_result
        unittest_out = ["FAIL: test_adds (tests.t.MathTests.test_adds)", "Traceback (most recent call last):",
                        "AssertionError: 1 != 2", "", "Ran 4 tests in 0.01s", "", "FAILED (failures=1)"]
        self.assertEqual(run_result.tests(unittest_out, 1)["details"], ["test_adds: AssertionError: 1 != 2"])
        pytest_out = ["FAILED tests/test_a.py::test_login - AssertionError: expected 200", "=== 1 failed, 3 passed in 0.12s ==="]
        self.assertEqual(run_result.tests(pytest_out, 1)["details"], ["test_login: AssertionError: expected 200"])
        xctest_out = ["/x/LoginTests.swift:12: error: -[AppTests.LoginTests testSignIn] : XCTAssertTrue failed - not signed in",
                      "Test Case '-[AppTests.LoginTests testSignIn]' failed (0.010 seconds).",
                      "Executed 10 tests, with 1 failure (0 unexpected) in 0.3 seconds"]
        result = run_result.tests(xctest_out, 1)
        self.assertEqual((result["headline"], result["details"]), ("1 of 10 tests failed", ["testSignIn: XCTAssertTrue failed - not signed in"]))

    def test_the_summary_on_top_uses_them_once(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('detail: r.result?.details?.length ? r.result.details.join(" · ")', app)
        self.assertIn("fromResult: Boolean(r.result?.details?.length),", app)
        self.assertIn("!guidance?.fromResult", app)  # not repeated in the card below


class JobNamedByTitleTests(unittest.TestCase):
    """Run pages name a job by its title, not an ID like "job-1"."""

    def test_runs_carry_the_job_title_and_the_page_shows_it(self):
        server = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn('"job": self.job_id, "job_title": self.job_title,', server)
        self.assertIn('session.job_title = job_title if job_id else ""', server)
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("r.job_title || family?.job?.title", app)
        export = (PACKAGE_ROOT / "orchestrator" / "scripts" / "export_job.py").read_text()
        self.assertIn('print_phase("exporting", subtext=job.get("title") or job.get("summary") or job_id)', export)


class OneAddProjectButtonTests(unittest.TestCase):
    """One "Add existing project": a folder already set up is added; one that isn't goes through setup."""

    def test_add_routes_folders_that_are_not_set_up_to_setup(self):
        app = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertNotIn("Import existing project", app)
        self.assertIn("!(await api(`projects/import-info?path=${encodeURIComponent(root)}`)).has_config", app)
        self.assertEqual(app.count("if (await needsImport("), 2)  # discovered folders and a typed path; downloads use their own Home flow
        self.assertIn("location.hash = `#/import-project?path=${encodeURIComponent(result.importPath)}`", app)
        setup = app[app.index('pages["import-project"] = async (_, query)'):]
        self.assertIn('let path = query?.get("path") || "";', setup[:400])
        self.assertIn('data-then="#/">Switch</button>', app)  # not "Switch & Open"


class ProductRequirementsStatusTests(unittest.TestCase):
    def test_the_card_says_how_complete_the_requirements_are(self):
        import json as _json, subprocess as _sp
        app = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"
        source = app.read_text()
        self.assertIn("<h2>Product requirements</h2>${prdStatusPill(p.sections || [])}", source)
        fn = source[source.index("const prdStatusPill"):source.index("const pill = (tone, label)")]
        script = fn + """
const s = (n, of) => Array.from({length: of}, (_, i) => ({filled: i < n}));
console.log(JSON.stringify([prdStatusPill(s(0, 6)), prdStatusPill(s(3, 6)), prdStatusPill(s(6, 6)), prdStatusPill([])]));"""
        out = _json.loads(_sp.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        for html, label in zip(out, ["Needs completion", "Requirements draft", "Completed", "Needs completion"]):
            self.assertIn(f">{label}</span>", html)


class JobTitleSplitTests(unittest.TestCase):
    def test_split_job_title_moves_task_suffix_to_subtitle(self):
        import json as _json, subprocess as _sp
        source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        fn = source[source.index("function splitJobTitle"):source.index("// Job list sorting")]
        script = fn + """
console.log(JSON.stringify([
  splitJobTitle("[World Vegetation] Fuller, more varied ground cover in Camelot Hills (Task 1: Capture the baseline and tune the Camelot Hills flora profile)"),
  splitJobTitle("Plain feature title"),
]));"""
        [with_task, plain] = _json.loads(_sp.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(with_task["title"], "[World Vegetation] Fuller, more varied ground cover in Camelot Hills")
        self.assertEqual(with_task["task"], "Task 1: Capture the baseline and tune the Camelot Hills flora profile")
        self.assertEqual(plain, {"title": "Plain feature title", "task": ""})

    def test_fix_routing_and_hero_controls(self):
        source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertNotIn("job-fix-series", source)
        self.assertIn("const stayOnJobPage = Boolean(stayOnJob && params?.job);", source)
        self.assertIn('const transitionTitle = optimisticRunTitle || (action === "debug" || action === "fix" ? "Starting fix…" : "");', source)
        self.assertIn("location.hash = `#/runs/${run.id}`;", source)
        self.assertIn('const steer = activeRun || s.question || reviewingPlan || signIn || diskBlocked || s.state.blocker || autoStopped ? null', source)
        self.assertRegex(source, r': reviewingPlan \? hero\(\{[\s\S]*?: diskBlocked \? hero\(')
        self.assertIn('primary: nextAction === "debug" && !signIn && !diskBlocked', source)
        self.assertIn('actions: ckpt ? ckpt.actions : heroAsks && next?.action === "answer" ? "" : heroAction && !steer?.primary ? heroAction : "",', source)
        self.assertIn('cls: "ghost hero-copy-log-btn"', source)
        disk_fn = source[source.index("async function openDiskSpace"):source.index("document.addEventListener(\"click\"", source.index("async function openDiskSpace"))]
        self.assertIn("skeleton skeleton-line", disk_fn)
        self.assertLess(disk_fn.index("showLoading("), disk_fn.index("api(`recovery/disk-space?"))
        self.assertIn("syncDiskState(report);", disk_fn)
        self.assertIn("syncDiskState(result);", disk_fn)
        self.assertIn('$("#dialog-cancel").textContent = "Close";', disk_fn)
        self.assertIn('formDialog("Free up disk space", body, "Check again", { cancelLabel: "Close" })', disk_fn)
        self.assertIn("function liveRunCard(r, { onJobPage = false, showDetails = !onJobPage, showDoing = true } = {})", source)
        self.assertIn("job-hero-next-preview", source)
        # Room on this computer says nothing about the one that retries, so an old disk failure still asks to check.
        self.assertIn('recoveryAction: "disk-space",', source)
        self.assertNotIn("disk-space-cleared", source)

    def test_low_disk_takes_priority_over_run_fix_on_job_page(self):
        import json as _json, subprocess as _sp
        source = (PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn("const localDiskBlocked = !activeRun && !job.moved_to && !data.remote_machine", source)
        self.assertIn("|| localDiskBlocked", source)
        self.assertIn("const failoverAction = HANDOFF_RUNS.has(next?.action) ? next.action", source)
        # Verify the exact priority logic in Node for Needs a fix vs cleared/review-needed/remote states.
        start = source.index("const diskErrorText = ")
        end = source.index("const nextButtonHtml =", start)
        snippet = source[start:end]
        script = f"""
function evalCase({{ state, s, job = {{}}, data = {{}}, activeRun = null, runRel = null, signInAction = "" }}) {{
  const next = s.state.next;
  {snippet}
  return {{ localDiskBlocked, diskBlocked, showNextAction }};
}}
console.log(JSON.stringify({{
  needsFixLowDisk: evalCase({{
    state: {{ disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3), disk_required_bytes: 15 * (1024 ** 3), disk_needed_bytes: 0.9 * (1024 ** 3) }},
    s: {{ status: "debugging", state: {{ reason: "The last attempt's diagnosis: ...", next: {{ action: "debug", label: "Run fix" }} }} }},
  }}),
  needsFixHealthyDisk: evalCase({{
    state: {{ disk_low: false, disk_free_bytes: 25 * (1024 ** 3) }},
    s: {{ status: "debugging", state: {{ reason: "The last attempt's diagnosis: ...", next: {{ action: "debug", label: "Run fix" }} }} }},
  }}),
  needsFixRemoteMachine: evalCase({{
    state: {{ disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3) }},
    data: {{ remote_machine: "Mac Studio" }},
    s: {{ status: "debugging", state: {{ reason: "The last attempt's diagnosis: ...", next: {{ action: "debug", label: "Run fix" }} }} }},
  }}),
  reviewNeededLowDisk: evalCase({{
    state: {{ disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3) }},
    s: {{ status: "review-needed", state: {{ reason: "PR #12 ready", next: {{ action: "merge", label: "Merge & complete" }} }} }},
  }}),
  completedLowDisk: evalCase({{
    state: {{ disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3) }},
    s: {{ status: "completed", state: {{ reason: "Merged", next: null }} }},
  }}),
}}));
"""
        out = _json.loads(_sp.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out["needsFixLowDisk"], {"localDiskBlocked": True, "diskBlocked": True, "showNextAction": False})
        self.assertEqual(out["needsFixHealthyDisk"], {"localDiskBlocked": False, "diskBlocked": False, "showNextAction": True})
        self.assertEqual(out["needsFixRemoteMachine"], {"localDiskBlocked": False, "diskBlocked": False, "showNextAction": True})
        self.assertEqual(out["reviewNeededLowDisk"], {"localDiskBlocked": False, "diskBlocked": False, "showNextAction": True})
        self.assertEqual(out["completedLowDisk"], {"localDiskBlocked": False, "diskBlocked": False, "showNextAction": None})

        # Verify machineDiskLineHtml only renders when disk space is directly relevant (diskBlocked or state.disk_low).
        disk_line_start = source.index("const machineDiskFreeGb = ")
        disk_line_end = source.index("const diskBlockedReason = ", disk_line_start)
        disk_line_snippet = source[disk_line_start:disk_line_end]
        script_disk_line = f"""
const esc = (s) => String(s);
function renderDiskLine(state, diskBlocked) {{
  {disk_line_snippet}
  return machineDiskLineHtml;
}}
console.log(JSON.stringify({{
  healthyFix: renderDiskLine({{ project: {{ computer: {{ name: "Leemos MacBook Pro" }} }}, disk_low: false, disk_free_bytes: 19.0 * (1024 ** 3) }}, false),
  lowDisk: renderDiskLine({{ project: {{ computer: {{ name: "Leemos MacBook Pro" }} }}, disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3) }}, false),
  diskBlocked: renderDiskLine({{ project: {{ computer: {{ name: "Leemos MacBook Pro" }} }}, disk_low: false, disk_free_bytes: 14.1 * (1024 ** 3) }}, true),
}}));
"""
        out_disk = _json.loads(_sp.run(["node", "-e", script_disk_line], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out_disk["healthyFix"], "")
        self.assertIn("Leemos MacBook Pro · 14.1 GB free", out_disk["lowDisk"])
        self.assertIn("Leemos MacBook Pro · 14.1 GB free", out_disk["diskBlocked"])

        # Verify diskBlockedReason wording and More-menu hiding when diskBlocked is true.
        reason_start = source.index("const diskBlockedReason = ")
        reason_end = source.index("const hero = (parts)", reason_start)
        reason_snippet = source[reason_start:reason_end]
        header_fn = source[source.index("function jobHeaderActions("):source.index("\ndocument.addEventListener", source.index("function jobHeaderActions("))]
        script2 = f"""
const esc = (s) => String(s);
const act = (a) => `data-action="${{a}}"`;
const attrJSON = (v) => JSON.stringify(v);
const moreMenu = (items) => JSON.stringify(items);
const state = {{ you: {{ role: "owner" }}, project: {{ computer: {{ name: "Mac" }} }}, disk_low: true, disk_free_bytes: 14.1 * (1024 ** 3), disk_required_bytes: 15 * (1024 ** 3), disk_needed_bytes: 0.9 * (1024 ** 3) }};
{header_fn}
const shortReason = "The last attempt's diagnosis: overall cover improved";
const machineDiskFreeGb = "14.1";
const next = {{ action: "debug", label: "Run fix" }};
{reason_snippet}
const menuBlocked = jobHeaderActions({{ id: "j1", status: "planned", state: {{ next: {{ action: "approve" }} }} }}, {{ diskBlocked: true }});
const menuAllowed = jobHeaderActions({{ id: "j1", status: "planned", state: {{ next: {{ action: "approve" }} }} }}, {{ diskBlocked: false }});
console.log(JSON.stringify({{ diskBlockedReason, menuBlocked, menuAllowed }}));
"""
        out2 = _json.loads(_sp.run(["node", "-e", script2], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(
            out2["diskBlockedReason"],
            "Free at least 1 GB on Mac before running a fix. Builds need 15 GB free and Mac has 14.1 GB.",
        )
        self.assertNotIn("Revise plan", out2["menuBlocked"])
        self.assertIn("Revise plan", out2["menuAllowed"])
        server_src = (PACKAGE_ROOT / "orchestrator" / "web" / "server.py").read_text()
        self.assertIn('"disk_required_bytes": disk_report.get("required_bytes")', server_src)
        self.assertIn('"disk_needed_bytes": disk_report.get("needed_bytes")', server_src)
        self.assertIn('"remote_machine": assigned_ssh_machine(root, job) or ""', server_src)
