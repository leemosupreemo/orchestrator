"""Full-app end-to-end browser coverage against a live UIServer in real headless Chrome.

Every registered page in orchestrator/web/static/app.js, every Configuration section, every route alias
in routes.js, desktop (1440px) and mobile (390px) layouts, and real end-to-end interactive user journeys
with live backend persistence (no mocked fetch) are verified here.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT)]
import test_real_pages  # noqa: E402
import ui_gallery  # noqa: E402
from orchestrator import job_runs, new_project, pending_requests, ux_review  # noqa: E402

PHONE = 390
DESKTOP = 1440
JOBS = ("approve", "question", "review", "tests-failed")
SAMPLE_RUN_ID = "20261225-010000-a1b2c3"

# Canonical map from every pages.* key registered in orchestrator/web/static/app.js to a concrete hash route
# exercised in a real browser. tests/test_app_coverage_guardrails.py enforces that this stays 100% complete.
COVERED_PAGES: dict[str, str] = {
    "home": "",
    "preview": "preview",
    "remote-job": "remote-job/offline-mac/approve",
    "job": "jobs/approve",
    "job-versions": "jobs/review/versions",
    "planning": "planning/sample-id",
    "new": "new",
    "features": "features",
    "delivery": "delivery",
    "delivery-setup": "delivery/setup",
    "packages": "packages",
    "measure": "measure",
    "ux-review": "ux-review",
    "code-quality": "code-quality",
    "checkup": "checkup",
    "help": "help",
    "docs": "docs/file?path=README.md",
    "project-docs": "project-docs",
    "product": "product",
    "devlogs": "devlogs",
    "tests": "tests",
    "test-cases": "tests/cases",
    "git": "git",
    "config": "config",
    "connections": "connections",
    "new-project": "new-project",
    "activity": "activity",
    "file": "file?path=README.md",
    "projects": "projects",
    "import-project": "import-project",
    "console": "console",
    "run": f"runs/{SAMPLE_RUN_ID}",
    "auto-improve": "auto-improve",
}

COVERED_CONFIG_SECTIONS: tuple[str, ...] = (
    "firebase",
    "verification",
    "ai",
    "models",
    "ai-instructions",
    "fleet",
    "access",
    "alerts",
    "email",
    "updates",
)

ERROR_TRAP = """window.__E2E_ERRORS__ = [];
window.addEventListener("error", (e) => {
  window.__E2E_ERRORS__.push(`error: ${e.message || e.error}`);
});
window.addEventListener("unhandledrejection", (e) => {
  const reason = e.reason?.message || String(e.reason || "rejection");
  window.__E2E_ERRORS__.push(`rejection: ${reason}`);
});
"""


class FullAppBrowserE2ETests(unittest.TestCase):
    """End-to-end verification of every page, route alias, responsive viewport, and interactive workflow."""

    @classmethod
    def setUpClass(cls) -> None:
        browser = ux_review.find_browser()
        if not browser:
            if os.environ.get("CI"):
                raise AssertionError("Full-app E2E requires a browser in CI.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge available")

        from orchestrator.web import server as ui

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        cls.project_root = Path(tmp.name) / "project"
        cls.runtime = cls.project_root / ".orchestrator"
        (cls.runtime / "jobs").mkdir(parents=True)
        (cls.runtime / "logs" / "ui").mkdir(parents=True)
        (cls.project_root / "README.md").write_text("# Trips\n\nA sample project for full-app E2E tests.\n", encoding="utf-8")
        (cls.runtime / "project.json").write_text(json.dumps({
            "project_name": "Trips",
            "build_command": "python3 -c 'print(\"ok\")'",
            "test_command": "python3 -c 'print(\"ok\")'",
        }), encoding="utf-8")

        git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run([*git, "init", "-q"], cwd=cls.project_root, check=True)
        subprocess.run([*git, "add", "README.md"], cwd=cls.project_root, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "Initial commit"], cwd=cls.project_root, check=True)

        for key in JOBS:
            (cls.runtime / "jobs" / f"{key}.json").write_text(
                json.dumps({"job_id": key, **ui_gallery.STATES[key]["job"]}),
                encoding="utf-8",
            )

        # Seed a real saved run log and run metadata for Activity and Run Detail pages.
        (cls.runtime / "logs" / "ui" / f"{SAMPLE_RUN_ID}-test.log").write_text(
            "Running tests...\nRan 3 tests in 0.01s\nOK\n",
            encoding="utf-8",
        )
        job_runs.record(cls.runtime, {
            "id": SAMPLE_RUN_ID,
            "action": "test",
            "job": "review",
            "exit_code": 0,
            "started": time.time() - 5,
            "ended": time.time(),
            "headline": "3 tests passed",
            "tone": "ok",
        })

        home_env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp.name) / "home")})
        home_env.start()
        cls.addClassCleanup(home_env.stop)

        cls.server = ui.UIServer(("127.0.0.1", 0), cls.project_root, token="e2e-token")
        threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.addClassCleanup(cls.server.sessions.stop_all)

        cls.chrome = ux_review.Browser(browser, str(Path(tmp.name) / "profile"), settle=0)
        cls.chrome.__enter__()
        cls.addClassCleanup(cls.chrome.__exit__)

        cls.cdp("Network.enable")
        cls.cdp("Network.setBlockedURLs", urls=["https://*"])
        cls.set_viewport(PHONE, mobile=True)
        cls.cdp("Page.addScriptToEvaluateOnNewDocument", source=ERROR_TRAP)
        cls.cdp("Page.navigate", url=f"http://127.0.0.1:{cls.server.server_address[1]}/?token=e2e-token")
        cls.wait("typeof pages === 'object' && !!state.project && !!document.querySelector('#view *')")

    @classmethod
    def cdp(cls, method: str, **params: Any) -> Any:
        return cls.chrome.call(method, params, session=True)

    @classmethod
    def set_viewport(cls, width: int, *, height: int = 900, mobile: bool = False) -> None:
        cls.cdp(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1,
            mobile=mobile,
        )

    @classmethod
    def js(cls, expression: str) -> Any:
        return ui_gallery.run_js(cls.chrome, expression)

    @classmethod
    def wait(cls, condition: str, timeout: float = 25.0) -> None:
        deadline = time.time() + timeout
        while not cls.js(f"Boolean({condition})"):
            if time.time() > deadline:
                snippet = cls.js("document.body.innerText.slice(0, 400)")
                raise AssertionError(f"Timed out waiting for: {condition}. Page text: {snippet!r}")
            time.sleep(0.05)

    def clear_errors(self) -> None:
        self.js("window.__E2E_ERRORS__ = []")

    def assert_no_errors(self, context: str) -> None:
        errors = self.js("window.__E2E_ERRORS__ || []")
        self.assertEqual(errors, [], f"Uncaught JS errors on {context}: {errors}")

    def open(self, route: str) -> None:
        """Navigate to a hash route and wait until #view settles."""
        self.clear_errors()
        self.js("document.querySelectorAll('dialog[open]').forEach((d) => d.close('cancel'))")
        target = f"#/{route}"
        self.js(f"(async () => {{ if (location.hash === {json.dumps(target)}) {{ await route(); }} else {{ location.hash = {json.dumps(target)}; }} }})()")
        self.js("""(async () => {
          let last = "", same = 0;
          for (let i = 0; i < 300 && same < 3; i++) {
            await new Promise((r) => setTimeout(r, 60));
            const view = document.querySelector("#view");
            const now = view ? view.innerHTML.replace(/\\d+/g, "") : "";
            same = now && now === last && !/Loading…/.test(now) && !document.body.classList.contains("route-loading") ? same + 1 : 0;  // not the old page or the skeleton
            last = now;
          }
        })()""")
        self.assert_no_errors(f"#/{route}")
        self.assertTrue(self.js("Boolean(document.querySelector('#view') && document.querySelector('#view').innerText.trim().length > 0)"),
                        f"Empty view rendered for #/{route}")

    def test_01_every_registered_page_and_config_section_renders_cleanly_on_mobile_and_desktop(self) -> None:
        """Every page in app.js and every Configuration section renders with zero JS errors and follows button layout rules."""
        self.set_viewport(PHONE, mobile=True)
        for page_name, route in COVERED_PAGES.items():
            with self.subTest(viewport="mobile", page=page_name, route=route):
                self.open(route)
                if page_name != "console":
                    scroll_w = self.js("document.documentElement.scrollWidth")
                    self.assertLessEqual(scroll_w, PHONE + 2, f"#/{route} overflowed mobile viewport ({scroll_w}px > {PHONE}px)")
                    btn_issues = self.js(f"({test_real_pages.RULES})(document.querySelector('#view'))")
                    self.assertEqual(btn_issues, [], f"#/{route} violated button layout rules on mobile: {btn_issues}")

        for section in COVERED_CONFIG_SECTIONS:
            route = f"config/{section}"
            with self.subTest(viewport="mobile", config_section=section):
                self.open(route)
                scroll_w = self.js("document.documentElement.scrollWidth")
                self.assertLessEqual(scroll_w, PHONE + 2, f"#/{route} overflowed mobile viewport ({scroll_w}px > {PHONE}px)")
                btn_issues = self.js(f"({test_real_pages.RULES})(document.querySelector('#view'))")
                self.assertEqual(btn_issues, [], f"#/{route} violated button layout rules on mobile: {btn_issues}")

        # Verify key high-traffic pages on desktop viewport too.
        self.set_viewport(DESKTOP, mobile=False)
        for route in ("", "product", "new", "jobs/approve", "activity", f"runs/{SAMPLE_RUN_ID}", "tests", "git", "config", "config/ai", "projects", "checkup", "docs/user-guide.md"):
            with self.subTest(viewport="desktop", route=route):
                self.open(route)
                scroll_w = self.js("document.documentElement.scrollWidth")
                self.assertLessEqual(scroll_w, DESKTOP + 2, f"#/{route} overflowed desktop viewport ({scroll_w}px > {DESKTOP}px)")
        self.set_viewport(PHONE, mobile=True)

    def test_02_every_route_alias_redirects_in_the_real_browser(self) -> None:
        """Legacy and convenience aliases in routes.js redirect cleanly to their canonical destination."""
        aliases = self.js("Object.entries(RouteAliases.ALIASES)")
        self.assertTrue(aliases)
        for old_path, expected_target in aliases:
            with self.subTest(alias=old_path, target=expected_target):
                self.clear_errors()
                self.js(f"location.hash = {json.dumps('#/' + old_path)}")
                expected_hash = f"#/{expected_target}"
                self.wait(f"location.hash === {json.dumps(expected_hash)}", timeout=10.0)
                self.assert_no_errors(f"alias #/{old_path}")

    def test_03_home_product_header_menu_and_free_yolo_switches_persist_end_to_end(self) -> None:
        """Home Product card puts the ellipses menu in the header row, and Free AI only persists to disk."""
        # 1. Product card empty-state (no jobs yet): ellipses menu is in .card-h (not .status-actions) and opens Import PRD / Reverse engineer.
        jobs_dir = self.runtime / "jobs"
        saved_jobs = {p.name: p.read_text(encoding="utf-8") for p in jobs_dir.glob("*.json")}
        try:
            for p in jobs_dir.glob("*.json"):
                p.unlink()
            self.open("")
            menu_in_header = self.js("Boolean(document.querySelector('#product-strip .card-h details.more'))")
            menu_in_actions = self.js("Boolean(document.querySelector('#product-strip .status-actions details.more'))")
            self.assertTrue(menu_in_header, "Product ellipses menu should be in the Product card header row")
            self.assertFalse(menu_in_actions, "Product ellipses menu should not sit inside .status-actions")
            self.js("document.querySelector('#product-strip .card-h details.more summary').click()")
            menu_text = self.js("document.querySelector('#product-strip .card-h details.more .more-menu').innerText")
            self.assertIn("Import PRD", menu_text)
            self.assertIn("Reverse engineer", menu_text)
        finally:
            for name, content in saved_jobs.items():
                (jobs_dir / name).write_text(content, encoding="utf-8")
            self.open("")

        # 2. Execution settings groups both switches; toggling Free AI only persists via POST /api/config/free-only without redrawing the page.
        # The page's own five-second refresh may redraw Home at any moment. It leaves a hidden page alone, so what is checked here is the switch.
        self.js("Object.defineProperty(document, 'hidden', { value: true, configurable: true })")
        self.addCleanup(self.js, "delete document.hidden")
        self.assertTrue(self.js("Boolean(document.querySelector('#execution-settings #yolo-all'))"))
        self.assertTrue(self.js("Boolean(document.querySelector('#execution-settings #free-all'))"))
        self.assertEqual(self.js("document.querySelector('#execution-settings').innerText.replace(/\\s+/g, ' ').trim()"),
                         "Execution settings YOLO for new jobs Free AI only")
        self.assertFalse(self.js("document.querySelector('#free-all').checked"))
        self.js("window.__freeNode = document.querySelector('#free-all'); window.__yoloNode = document.querySelector('#yolo-all');")

        self.js("document.querySelector('#free-all').click()")
        self.wait("state.project?.free_only === true && document.querySelector('#free-all')?.checked === true && !document.querySelector('#free-all').disabled && !document.body.classList.contains('route-loading')")
        self.assertTrue(self.js("window.__freeNode === document.querySelector('#free-all')"), "Toggling Free AI only should not re-render the whole page")
        settings_path = self.runtime / "config" / "settings.json"
        self.assertTrue(json.loads(settings_path.read_text(encoding="utf-8")).get("free_only"))

        # Reload Home and confirm persisted state stays checked, then toggle back off cleanly.
        self.open("")
        self.assertTrue(self.js("document.querySelector('#free-all').checked"))
        self.js("window.__freeNode = document.querySelector('#free-all'); window.__yoloNode = document.querySelector('#yolo-all');")
        self.js("document.querySelector('#free-all').click()")
        self.wait("state.project?.free_only === false && document.querySelector('#free-all')?.checked === false && !document.querySelector('#free-all').disabled && !document.body.classList.contains('route-loading')")
        self.assertTrue(self.js("window.__freeNode === document.querySelector('#free-all')"), "Toggling Free AI only off should not re-render the whole page")
        self.assertFalse(json.loads(settings_path.read_text(encoding="utf-8")).get("free_only", False))

        # 3. Clicking YOLO toggles immediately without a confirmation dialog or whole-page refresh, persists, and toggles back off cleanly.
        self.js("document.querySelector('#yolo-all').click()")
        self.wait("state.project?.yolo === true && document.querySelector('#yolo-all')?.checked === true && !document.querySelector('#yolo-all').disabled && !document.body.classList.contains('route-loading')")
        self.assertFalse(self.js("Boolean(document.querySelector('#dialog[open]'))"))
        self.assertTrue(self.js("window.__yoloNode === document.querySelector('#yolo-all')"), "Toggling YOLO on should not re-render the whole page")
        self.assertTrue(json.loads(settings_path.read_text(encoding="utf-8"))["yolo"])
        self.open("")
        self.assertTrue(self.js("document.querySelector('#execution-settings #yolo-all').checked"))
        self.js("window.__yoloNode = document.querySelector('#yolo-all')")
        self.js("document.querySelector('#yolo-all').click()")
        self.wait("state.project?.yolo === false && document.querySelector('#yolo-all')?.checked === false && !document.querySelector('#yolo-all').disabled && !document.body.classList.contains('route-loading')")
        self.assertTrue(self.js("window.__yoloNode === document.querySelector('#yolo-all')"), "Toggling YOLO off should not re-render the whole page")
        self.assertFalse(self.js("document.querySelector('#yolo-all').checked"))

    def test_03b_a_slow_older_refresh_does_not_undo_a_switch_just_changed(self) -> None:
        """A refresh asked for before YOLO was saved, but answered after, used to put the switch back to its old value."""
        self.open("")
        self.js("Object.defineProperty(document, 'hidden', { value: true, configurable: true })")
        self.addCleanup(self.js, "delete document.hidden")
        self.js("""(() => {
          const real = window.__realFetch = window.fetch, held = new Promise((go) => { window.__release = go; });
          window.fetch = async (...args) => {
            const answer = await real(...args);
            if (/\\/state(\\?|$)/.test(String(args[0]?.url || args[0])) && !window.__held) { window.__held = true; await held; }
            return answer;
          };
          window.__older = refreshState();
        })()""")
        self.addCleanup(self.js, "window.fetch = window.__realFetch")
        self.wait("window.__held === true")
        self.js("document.querySelector('#yolo-all').click()")
        self.wait("state.project?.yolo === true && !document.querySelector('#yolo-all').disabled")
        try:
            self.js("(async () => { window.__release(); await window.__older; })()")
            self.assertTrue(self.js("state.project.yolo"))
        finally:
            self.js("document.querySelector('#yolo-all').click()")
            self.wait("state.project?.yolo === false && !document.querySelector('#yolo-all').disabled")

    def test_04_product_requirements_edit_persists_to_prd_and_updates_home(self) -> None:
        """Editing a Product section writes .orchestrator/product/prd.md and transitions the Home Product card."""
        prd_path = self.runtime / "product" / "prd.md"
        self.addCleanup(lambda: prd_path.unlink(missing_ok=True))

        self.open("product")
        self.js("document.querySelector('[data-prd-edit=\"pitch\"]').click()")
        self.wait("document.querySelector('#prd-text-pitch')")
        self.js("""(() => {
          const ta = document.querySelector('#prd-text-pitch');
          ta.value = 'Plan group trips together with shared itineraries.';
          ta.dispatchEvent(new Event('input', { bubbles: true }));
          document.querySelector('#prd-save-pitch').click();
        })()""")
        self.wait("document.querySelector('#sec-pitch .md')?.innerText.includes('shared itineraries')")
        self.assertTrue(prd_path.is_file())
        self.assertIn("shared itineraries", prd_path.read_text(encoding="utf-8"))

        # Confirm Home Product card now displays the saved pitch (open the fold when jobs collapse it).
        self.open("")
        self.js("const d = document.querySelector('#product-strip details'); if (d) d.open = true;")
        self.assertIn("shared itineraries", self.js("document.querySelector('#product-strip').innerText"))

    def test_05_job_detail_switches_persist_and_job_versions_loads(self) -> None:
        """Toggling YOLO and Free AI only on a Job detail page persists to the job JSON file."""
        self.open("jobs/approve/settings")
        self.assertTrue(self.js("Boolean(document.querySelector('[data-job-yolo=\"approve\"]'))"))
        self.assertTrue(self.js("Boolean(document.querySelector('[data-job-free=\"approve\"]'))"))

        job_file = self.runtime / "jobs" / "approve.json"
        self.js("(() => { const pick = document.querySelector('[data-job-yolo=\"approve\"]'); pick.value = 'on'; pick.dispatchEvent(new Event('change', { bubbles: true })); })()")
        deadline = time.time() + 10.0
        while time.time() < deadline and not json.loads(job_file.read_text(encoding="utf-8")).get("yolo"):
            time.sleep(0.05)
        self.assertTrue(json.loads(job_file.read_text(encoding="utf-8")).get("yolo"))
        self.wait("!document.querySelector('[data-job-yolo=\"approve\"]')?.disabled")

        # Toggle back off so fixture remains clean.
        self.js("(() => { const pick = document.querySelector('[data-job-yolo=\"approve\"]'); pick.value = 'off'; pick.dispatchEvent(new Event('change', { bubbles: true })); })()")
        deadline = time.time() + 10.0
        while time.time() < deadline and json.loads(job_file.read_text(encoding="utf-8")).get("yolo"):
            time.sleep(0.05)
        self.assertFalse(json.loads(job_file.read_text(encoding="utf-8")).get("yolo"))

        # Open job versions page.
        self.open("jobs/review/versions")
        self.assert_no_errors("jobs/review/versions")

    def test_06_activity_run_detail_new_job_command_palette_and_docs_work_end_to_end(self) -> None:
        """Activity lists saved runs, Run detail shows the outcome, New job accepts input, Palette navigates, Docs renders."""
        # 1. Activity -> Run detail
        self.open("activity")
        self.assertIn("Run all tests", self.js("document.querySelector('#view').innerText"))
        self.open(f"runs/{SAMPLE_RUN_ID}")
        run_text = self.js("document.querySelector('#view').innerText")
        self.assertIn("Run completed", run_text)
        self.assertIn("Timeline", run_text)

        # 2. New job intake form accepts input
        self.open("new")
        self.wait("document.querySelector('#nj-desc, textarea[name=description], textarea')")
        self.js("""(() => {
          const ta = document.querySelector('#nj-desc, textarea[name=description], textarea');
          ta.value = 'Add dark mode toggle to settings';
          ta.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        self.assertIn("dark mode toggle", self.js("document.querySelector('#nj-desc, textarea[name=description], textarea').value"))

        # 3. Command palette opens, filters, and navigates
        self.js("openPalette()")
        self.wait("palette.open === true && document.querySelector('#palette-input')")
        self.js("""(() => {
          const inp = document.querySelector('#palette-input');
          inp.value = 'Project health';
          inp.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        self.wait("document.querySelector('#palette-list')?.innerText.includes('Project health')")
        self.js("document.querySelector('#palette-list [data-idx=\"0\"], #palette-list button, #palette-list .palette-item')?.click()")
        self.wait("location.hash === '#/checkup'")
        self.assert_no_errors("palette navigation to #/checkup")

        # 4. Help & Docs hub lists all 3 bundled guides and opening user-guide.md renders its synced sections in a dialog
        self.open("help")
        help_text = self.js("document.querySelector('#view').innerText")
        for guide_name in ("getting-started.md", "user-guide.md", "recommended-mcp-plugins.md"):
            self.assertIn(guide_name, help_text)
        self.js("""(() => {
          const item = [...document.querySelectorAll('#help-guides .item')].find((el) => el.querySelector('.title')?.textContent?.trim() === 'user-guide.md');
          item?.querySelector('[data-guide]')?.click();
        })()""")
        self.wait("document.querySelector('#dialog[open]') && document.querySelector('#dialog-body')?.innerText.includes('Engineering Quality Gate')")
        self.assertIn("Web UI", self.js("document.querySelector('#dialog-body').innerText"))
        self.js("document.querySelector('#dialog-ok')?.click()")
        self.wait("!document.querySelector('#dialog[open]')")

        # 5. Project Docs markdown viewer renders README.md cleanly
        self.open("docs/file?path=README.md")
        self.assertIn("sample project for full-app E2E tests", self.js("document.querySelector('#view').innerText"))

    def test_07_removing_active_project_opens_confirmation_instead_of_navigating(self) -> None:
        """Clicking Remove on the active project card opens the confirmation dialog rather than following data-href."""
        other = self.project_root.parent / "other-project"
        (other / ".orchestrator").mkdir(parents=True, exist_ok=True)
        (other / ".orchestrator" / "project.json").write_text(json.dumps({"project_name": "Other"}), encoding="utf-8")
        self.js(f"api('projects/add', {{ method: 'POST', body: {{ root: {json.dumps(str(other))} }} }})")
        self.addCleanup(lambda: self.js(f"api('projects', {{ method: 'DELETE', body: {{ root: {json.dumps(str(other))} }} }}).catch(() => {{}})"))
        self.wait(f"api('projects').then((d) => (d.projects || []).some((p) => p.root === {json.dumps(str(other))}))")

        self.open("projects")
        self.wait("Boolean(document.querySelector('.project-card.active-project [data-forget-project]'))")
        self.js("document.querySelector('.project-card.active-project [data-forget-project]').click()")
        self.wait("document.querySelector('#dialog[open]')")
        self.assertEqual(self.js("location.hash"), "#/projects")
        self.assertIn("Remove", self.js("document.querySelector('#dialog-title').textContent"))
        self.js("document.querySelector('#dialog-cancel').click()")
        self.wait("!document.querySelector('#dialog[open]')")

        # Confirm removing the secondary project shows spinner + "Removing…" on its card while the DELETE is in flight, then removes it.
        self.js("""(() => {
          const origFetch = window.fetch;
          window.__releaseDelete = null;
          window.fetch = function(url, opts) {
            if (opts?.method === 'DELETE' && String(url).includes('/api/projects')) {
              return new Promise((resolve) => {
                window.__releaseDelete = () => { window.fetch = origFetch; resolve(origFetch.call(window, url, opts)); };
              });
            }
            return origFetch.apply(this, arguments);
          };
          const btn = document.querySelector('.project-card:not(.active-project) [data-forget-project]');
          btn?.click();
        })()""")
        self.wait("document.querySelector('#dialog[open]')")
        self.js("document.querySelector('#dialog-ok').click()")
        self.wait("Boolean(document.querySelector('.project-card.is-removing .spinner'))")
        self.assertIn("Removing…", self.js("document.querySelector('.project-card.is-removing').innerText"))
        self.js("window.__releaseDelete?.()")
        self.wait("!document.querySelector('.project-card:not(.active-project)')")

    def test_08_home_shows_original_creation_prompt_at_top_only_when_created_with_one(self) -> None:
        """Home shows the original project-creation prompt card at the top iff creation metadata exists."""
        creation_file = self.runtime / "project_creation.json"
        self.addCleanup(lambda: creation_file.unlink(missing_ok=True))

        # Without creation metadata, no prompt card is shown on Home.
        creation_file.unlink(missing_ok=True)
        self.js("refreshState()")
        self.wait("state.project && !state.project.creation_prompt")
        self.open("")
        self.assertFalse(self.js("Boolean(document.querySelector('#home-creation-prompt'))"))

        # With project_creation.json, Home shows the Original prompt card at the top above #home-jobs.
        creation_file.write_text(json.dumps({"prompt": "A Nokia-style snake game with crisp retro sound effects"}), encoding="utf-8")
        self.js("refreshState()")
        self.wait("state.project?.creation_prompt?.includes('Nokia-style snake game')")
        self.open("")
        self.assertTrue(self.js("Boolean(document.querySelector('#home-creation-prompt'))"))
        self.assertIn("Nokia-style snake game", self.js("document.querySelector('#home-creation-prompt').innerText"))
        above_jobs = self.js("document.querySelector('#home-creation-prompt').getBoundingClientRect().bottom <= document.querySelector('#home-jobs').getBoundingClientRect().top + 1")
        self.assertTrue(above_jobs, "Original prompt card should appear at the top above #home-jobs")

    def test_09_new_project_creation_launches_initial_build_and_seeds_home_defaults(self) -> None:
        """Creating a local project via #/new-project runs _launch_initial_build without SessionManager errors and seeds Home."""
        parent_dir = self.project_root.parent / "created-projects"
        parent_dir.mkdir(parents=True, exist_ok=True)
        orig_root = str(self.project_root)

        def restore_original_project() -> None:
            self.server.sessions.stop_all()
            self.server.root = self.project_root
            self.js("refreshState().catch(() => {})")
            self.wait("state.project?.name === 'Trips'")
            self.open("")

        self.addCleanup(restore_original_project)
        within_home_patch = patch.object(new_project, "_within_home", return_value=True)
        within_home_patch.start()
        self.addCleanup(within_home_patch.stop)
        self.open("new-project")
        self.wait("Boolean(document.querySelector('#np-pitch-box'))")
        prompt = "Build a crisp retro Nokia snake game for the browser"
        self.js(f"""(() => {{
          const form = document.querySelector('#np-describe');
          const settings = document.querySelector('#np-settings');
          if (settings) settings.open = true;
          const localRadio = form.querySelector('input[name="host"][value="local"]');
          if (localRadio) {{
            localRadio.checked = true;
            localRadio.dispatchEvent(new Event('change', {{ bubbles: true }}));
          }}
          const parentInput = form.querySelector('input[name="parent"]');
          if (parentInput) {{
            parentInput.value = {json.dumps(str(parent_dir))};
            parentInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
          }}
          const nameInput = form.querySelector('#np-name-input');
          if (nameInput) {{
            nameInput.value = 'Retro Snake E2E';
            nameInput.dispatchEvent(new Event('input', {{ bubbles: true }}));
          }}
          const yolo = form.querySelector('input[name="yolo"]');
          if (yolo && !yolo.checked) {{ yolo.checked = true; yolo.dispatchEvent(new Event('change', {{ bubbles: true }})); }}
          const free = form.querySelector('input[name="free"]');
          if (free && !free.checked) {{ free.checked = true; free.dispatchEvent(new Event('change', {{ bubbles: true }})); }}
          const autoBuild = form.querySelector('#np-auto-build');
          if (autoBuild && !autoBuild.checked) {{ autoBuild.checked = true; autoBuild.dispatchEvent(new Event('change', {{ bubbles: true }})); }}
          const box = document.querySelector('#np-pitch-box');
          box.value = {json.dumps(prompt)};
          box.dispatchEvent(new Event('input', {{ bubbles: true }}));
        }})()""")
        self.wait("!document.querySelector('#np-continue')?.disabled")
        self.js("document.querySelector('#np-continue').click()")
        # Wait until project creation completes and switches away from #/new-project or shows the created project on Home.
        self.wait("Boolean(state.project && state.project.name === 'Retro Snake E2E')", timeout=30.0)
        created_root = Path(self.js("state.project.root"))
        self.addCleanup(lambda: self.js(f"api('projects', {{ method: 'DELETE', body: {{ root: {json.dumps(str(created_root))} }} }}).catch(() => {{}})"))
        # Confirm no SessionManager.start() error surfaced during initial build launch.
        view_text = self.js("document.body.innerText")
        self.assertNotIn("missing 1 required positional argument", view_text)
        self.assertNotIn("transcript_dir", view_text)
        self.open("")
        # Home must show the original project-creation prompt at the top and seed Free AI only + YOLO from creation.
        self.wait("Boolean(document.querySelector('#home-creation-prompt'))")
        self.assertIn("Nokia snake game", self.js("document.querySelector('#home-creation-prompt').innerText"))
        self.assertTrue(self.js("Boolean(document.querySelector('#free-all')?.checked)"), "Free AI only should mirror project creation")
        self.assertTrue(self.js("Boolean(document.querySelector('#yolo-all')?.checked)"), "YOLO should mirror project creation")
        # Initial build launch must have recorded either a live/finished run or a saved planning request.
        runs_count = self.js("(state.runs || []).length")
        reqs_count = len(list((created_root / ".orchestrator" / "ui" / "new-job-requests").glob("*.json")))
        self.assertTrue(runs_count > 0 or reqs_count > 0, "Initial build should launch a run or save a planning request")

    def test_10_planning_failure_detail_edit_retry_and_delete_flow(self) -> None:
        """A failed planning request opens #/planning/<id>, allows Edit/Retry without duplicates, and Delete via title-row menu."""
        req_id = "e2e-plan-fail-1"
        req_text = "Make a Nokia snake style game web app\nBuilt for: Web app"
        pending_requests.save(
            self.runtime,
            req_id,
            {"summary": req_text, "description": req_text, "type": "feature"},
            title="Nokia snake web app",
        )
        job_runs.record(self.runtime, {
            "id": req_id,
            "action": "new_job",
            "exit_code": 1,
            "started": time.time() - 5,
            "ended": time.time(),
            "error_summary": "Planner exited with an error",
        })
        self.addCleanup(lambda: pending_requests.done(self.runtime, req_id))

        # 1. Home shows the failed planning row with a concise "Retry" button.
        self.js("refreshState()")
        self.open("")
        self.wait(f"Boolean(document.querySelector('[data-unfinished-plan=\"{req_id}\"][data-op=\"restart\"]'))")
        retry_label = self.js(f"document.querySelector('[data-unfinished-plan=\"{req_id}\"][data-op=\"restart\"]')?.textContent?.trim()")
        self.assertEqual(retry_label, "Retry")

        # 2. Clicking the row navigates directly to #/planning/<id> (no modal).
        self.js(f"document.querySelector('a[href=\"#/planning/{req_id}\"]')?.click()")
        self.wait(f"location.hash === '#/planning/{req_id}' && Boolean(document.querySelector('#planning-original-request'))")
        self.assertFalse(self.js("Boolean(document.querySelector('#dialog[open]'))"))
        detail_text = self.js("document.querySelector('#view').innerText")
        self.assertIn("Make a Nokia snake style game web app", detail_text)
        self.assertIn("Platform · Web app", detail_text)
        self.assertIn("Edit request", detail_text)
        self.assertEqual(self.js("document.querySelector('#planning-retry-btn')?.textContent?.trim()"), "Retry")

        # 3. Overflow menu sits on the title row (top-right) and only contains Delete.
        title_row_aligned = self.js("""(() => {
          const title = document.querySelector('#page-title');
          const more = document.querySelector('#topbar-actions details.more');
          if (!title || !more) return false;
          const tr = title.getBoundingClientRect(), mr = more.getBoundingClientRect();
          return Math.abs(tr.top - mr.top) < 28 && mr.left >= tr.left;
        })()""")
        self.assertTrue(title_row_aligned, "Ellipses menu should sit on the same row as the title on upper right")
        self.js("document.querySelector('#topbar-actions details.more summary')?.click()")
        menu_items = self.js("[...(document.querySelector('#topbar-actions details.more .more-menu')?.querySelectorAll('button') || [])].map((b) => b.textContent.trim())")
        self.assertEqual(menu_items, ["Delete"])

        # 4. Edit request prefills #/new with the original request text.
        self.js("document.querySelector('a[href^=\"#/new?summary=\"]')?.click()")
        self.wait("location.hash.startsWith('#/new?summary=') && Boolean(document.querySelector('#nj-request-box'))")
        self.assertIn("Make a Nokia snake style game web app", self.js("document.querySelector('#nj-request-box').value"))

        # 5. Return to #/planning/<id> and delete the request cleanly.
        self.open(f"planning/{req_id}")
        self.wait("Boolean(document.querySelector('#planning-delete-btn'))")
        self.js("document.querySelector('#topbar-actions details.more summary')?.click()")
        self.js("document.querySelector('#planning-delete-btn').click()")
        self.wait("document.querySelector('#dialog[open]')")
        self.js("document.querySelector('#dialog-ok').click()")
        self.wait("location.hash === '#/' || location.hash === ''")
        self.open("")
        self.assertFalse(self.js(f"Boolean(document.querySelector('[data-unfinished-plan=\"{req_id}\"]'))"))

    def test_11_live_run_shows_progress_percent_and_timeline_completion(self) -> None:
        """Starting a real run streams live progress, renders determinate % when known, and completes on #/runs/<id>."""
        run_id = self.js("""(async () => {
          const res = await api('runs', { method: 'POST', body: { action: 'test', params: {} } });
          return res.run?.id || '';
        })()""")
        self.assertTrue(run_id, "POST /api/runs should start a test run")
        self.open(f"runs/{run_id}")
        self.wait(f"(state.runs || []).some((r) => r.id === {json.dumps(run_id)} && !r.running && r.exit_code === 0)", timeout=25.0)
        view_text = self.js("document.querySelector('#view').innerText")
        self.assertIn("Timeline", view_text)
        self.assertTrue(self.js("Boolean(document.querySelector('#run-timeline'))"))
        # Verify determinate progress helper renders explicit "{percent}%" text alongside the bar.
        progress_html = self.js("""RunProgressView.renderCompact({
          running: true,
          action: 'test',
          progress: { step: 2, total: 4, stage: 'test', stage_label: 'Running tests' }
        }, Html.esc)""")
        self.assertIn("%", progress_html)
        self.assertIn("run-progress-pct", progress_html)


if __name__ == "__main__":
    unittest.main()
