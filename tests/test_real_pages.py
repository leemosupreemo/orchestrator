"""The app itself, open in a real browser on a phone, with a real server and a project that has jobs. ui_gallery.py looks at the state of a
job in isolation; this looks at whole pages: that buttons keep to one size and place on each, that dialogs do too, and that choosing an
architecture option and its design system does what it says. Nothing can be changed or started: every request that isn't a read is
recorded and refused."""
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

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import ui_gallery  # noqa: E402
from orchestrator import architecture, epics, opencode_providers, pending_requests, prd, project_chat, quality_gate, ux_review  # noqa: E402

PHONE = 390
JOBS = ("approve", "question", "review", "tests-failed")
PAGES = ("", "product", "tests", "config/ai", "config/access", "config/fleet", "projects", "packages", "code-quality", "delivery", "git",
         "ux-review", "project-docs", *(f"jobs/{key}{section}" for key in JOBS for section in ("", "/plan", "/changes", "/tests", "/design", "/history", "/settings")))
DIALOGS = (("config/fleet", "Add computer"), ("packages", "Add package"), ("tests", "Add check"), ("git", "New branch…"), ("jobs/review", "Mark complete"))

BEFORE = """window.SENT = [];
const read = window.fetch;
window.fetch = async (url, options = {}) => {
  if (!options.method || options.method === "GET") return read(url, options);
  SENT.push([String(url).split("/api/")[1], JSON.parse(options.body || "{}")]);
  return new Response(JSON.stringify({ error: "Refused by the test" }), { status: 409, headers: { "Content-Type": "application/json" } });
};"""

# What is wrong with the buttons in `scope`, in words. The rules are the conventions' ("Buttons are small, and at the right").
RULES = """(scope) => {
  const shown = (el) => el.checkVisibility(), box = (el) => el.getBoundingClientRect(), wrong = [];
  const skip = ".sidebar, .more-menu, .filters, .keybar, .tabbar, .dialog-tabs, .job-swipe-archive";
  const name = (b) => (b.innerText.trim() || b.getAttribute("aria-label") || "?").replace(/\\s+/g, " ");
  const buttons = [...scope.querySelectorAll(".btn")].filter((b) => shown(b) && b.tagName !== "SELECT" && !b.closest(skip));
  for (const b of buttons) {
    if (box(b).height > 34) wrong.push(`${name(b)}: ${Math.round(box(b).height)}px tall`);
    if (b.innerText.trim() && box(b).width > 200) wrong.push(`${name(b)}: ${Math.round(box(b).width)}px wide`);
    if (b.innerText.trim().split(/\\s+/).filter((w) => /[\\p{L}\\p{N}]/u.test(w)).length > 3) wrong.push(`${name(b)}: more than three words`);
    if (!b.closest(".mcp-grid-wrap") && box(b).right > innerWidth + 1) wrong.push(`${name(b)}: off the screen`);
  }
  // A row of nothing but buttons, and the buttons in a card's heading, end at the right edge of what holds them.
  for (const row of new Set(buttons.map((b) => b.parentElement))) {
    if (row.closest("nav") || !row.matches(".row, .status-actions, .dialog-actions") || [...row.children].some((c) => shown(c) && !c.matches(".btn, details.more"))) continue;
    const card = row.closest(".card-h, .card-b, .notice, .banner, .status-card, dialog");
    if (!card || getComputedStyle(row).flexDirection !== "row") continue;
    const last = Math.max(...[...row.children].filter(shown).map((c) => box(c).right));
    const gap = box(card).right - parseFloat(getComputedStyle(card).paddingRight) - last;
    if (gap > 24) wrong.push(`${name([...row.children].filter(shown).at(-1))}: ${Math.round(gap)}px from the right`);
  }
  return wrong;
}"""


def option(name: str, best_for: str, fit: int, **more: Any) -> dict[str, Any]:
    return {"name": name, "best_for": best_for, "fit": fit, "pros": ["Good"], "cons": ["Bad"], **more}


PROPOSAL = {"summary": "A trip planner.", "chosen": "React web app", "stack": {"language": "typescript", "framework": "React", "test_command": "npm test"},
            "layers": [{"name": "Screens", "responsibility": "React pages"}],
            "candidates": [option("React web app", "Friends on any device", 88, design_system={"id": "shadcn", "why": "A look of your own."}),
                           option("SwiftUI + CloudKit", "iPhone-only groups", 61)]}


class RealPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        browser = ux_review.find_browser()
        if not browser:
            if os.environ.get("CI"):
                raise AssertionError("The pull request check needs a browser: without one it would pass without looking.")
            raise unittest.SkipTest("no Chrome, Chromium or Edge to look with")
        from orchestrator.web import server as ui
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name) / "project"
        cls.runtime = root / ".orchestrator"
        (cls.runtime / "jobs").mkdir(parents=True)
        (cls.runtime / "project.json").write_text(json.dumps({"project_name": "Trips"}))
        git = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run([*git, "init", "-q"], cwd=root, check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "Start"], cwd=root, check=True)
        for key in JOBS:
            (cls.runtime / "jobs" / f"{key}.json").write_text(json.dumps({"job_id": key, **ui_gallery.STATES[key]["job"]}))
        home = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp.name) / "home")})
        home.start()
        cls.addClassCleanup(home.stop)
        server = ui.UIServer(("127.0.0.1", 0), root, token="pages")
        cls.server = server
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.addClassCleanup(server.sessions.stop_all)
        cls.chrome = ux_review.Browser(browser, str(Path(tmp.name) / "profile"), settle=0)
        cls.chrome.__enter__()
        cls.addClassCleanup(cls.chrome.__exit__)
        call = lambda method, **params: cls.chrome.call(method, params, session=True)
        call("Network.enable")
        call("Network.setBlockedURLs", urls=["https://*"])  # the fonts, sign-in and terminal scripts: not what is looked at
        call("Emulation.setDeviceMetricsOverride", width=PHONE, height=900, deviceScaleFactor=1, mobile=True)
        call("Page.addScriptToEvaluateOnNewDocument", source=BEFORE)
        call("Page.navigate", url=f"http://127.0.0.1:{server.server_address[1]}/?token=pages")
        cls.wait("typeof pages === 'object' && !!state.project && !!document.querySelector('#view *')")

    @classmethod
    def js(cls, expression: str) -> Any:
        return ui_gallery.run_js(cls.chrome, expression)

    @classmethod
    def wait(cls, condition: str) -> None:
        deadline = time.time() + 40
        while not cls.js(f"Boolean({condition})"):
            if time.time() > deadline:
                raise AssertionError(f"never happened: {condition}. The page says: {cls.js('document.body.innerText.slice(0, 400)')}")
            time.sleep(0.05)

    def open(self, page: str) -> None:
        """Go to a page and wait until what it shows has stopped changing."""
        self.js("document.querySelectorAll('dialog[open]').forEach((d) => d.close('cancel')); SENT.length = 0; document.querySelector('#view').dataset.old = '1'")
        target = f"#/{page}"
        self.js(f"""(async () => {{ if (location.hash === {json.dumps(target)}) {{ await route(); }} else {{ location.hash = {json.dumps(target)}; }} }})()""")
        self.js("""(async () => { let last = "", same = 0; for (let i = 0; i < 100 && same < 5; i++) { await new Promise((r) => setTimeout(r, 80));
          const now = document.querySelector("#view").innerHTML.replace(/\\d+/g, ""); same = now === last && !/Loading…/.test(now) && !document.body.classList.contains("route-loading") ? same + 1 : 0; last = now; } })()""")

    def test_losing_the_computer_grays_the_page_until_it_is_back_or_the_person_opts_out(self):
        self.open("")
        self.addCleanup(self.js, "window.realFetch && (window.fetch = window.realFetch)")
        cut = "window.realFetch ||= window.fetch; window.fetch = async () => { throw new TypeError('Failed to fetch'); }"
        dim = "document.documentElement.hasAttribute('data-offline-dim')"
        way_out = "[...document.querySelectorAll('button')].find((b) => b.textContent.trim() === 'View anyway')"
        self.js(cut)
        self.wait(dim)
        self.wait(f"getComputedStyle(document.querySelector('#view')).pointerEvents === 'none' && {way_out}")
        self.assertTrue(self.js("messageStore.list().find((m) => m.id === 'connection').sticky"), "it stays until it is over")
        self.js(f"{way_out}.click()")
        self.assertFalse(self.js(dim))
        self.js("toast(\"Can't reach Orchestrator.\", true)")  # a tap that fails while still offline is never silent
        self.wait("document.querySelector('#messages').textContent.includes(\"Can't reach Orchestrator\")")
        self.js("document.querySelectorAll('#messages button[aria-label]').forEach((b) => b.click())")
        self.js("new Promise((r) => setTimeout(r, 500))")
        self.js("toast(\"Can't reach Orchestrator.\", true)")
        self.wait("document.querySelector('#messages').textContent.includes(\"Can't reach Orchestrator\")")
        self.js("window.fetch = window.realFetch")
        self.wait("!connectionLost")
        self.js(cut)
        self.wait(dim)
        self.js("window.fetch = window.realFetch")
        self.wait(f"!connectionLost && !{dim}")
        self.assertEqual(self.js("messageStore.list().filter((m) => m.id.startsWith('connection')).map((m) => m.text)"), ["Back online."])

    def test_a_new_projects_settings_ask_once_where_it_is_kept(self):
        self.open("new-project")
        self.wait("Boolean(document.querySelector('#np-settings'))")
        self.js("document.querySelector('#np-settings').open = true")
        self.wait("document.querySelector('#np-folder').textContent.includes('/')")
        said = {}
        for repo in ("public", "local", "private"):
            self.js(f"document.querySelector('input[name=repo][value={repo}]').click()")
            said[repo] = self.js("[document.querySelector('#np-settings-summary').textContent, document.querySelector('#np-repo-hint').textContent]")
        self.assertEqual([said[r][0] for r in ("private", "public", "local")], ["GitHub · Private", "GitHub · Public", "Local only"])
        self.assertIn("sync to your other computers", said["private"][1])
        self.assertIn("stay on this computer", said["public"][1])
        self.assertEqual(self.js("document.querySelectorAll('#np-settings select, #np-settings input[type=checkbox]').length"), 1, "only: start building")
        self.assertFalse(self.js("document.querySelector('[name=parent]').checkVisibility()"), "the folder is one line until it is changed")
        self.js("document.querySelector('#np-change-parent').click()")
        self.assertTrue(self.js("document.querySelector('[name=parent]').checkVisibility()"))
        # What is saved for a public repository never shares, whatever was chosen before.
        self.js("""window.saved = []; window.fetch = ((real) => (url, options) => {
          if (String(url).includes("new-project/draft")) saved.push(JSON.parse(options.body)); return real(url, options); })(window.fetch); true""")
        self.js("document.querySelector('input[name=repo][value=public]').click()")
        self.wait("saved.length > 0")
        draft = self.js("saved[0]")
        self.assertEqual((draft["host"], draft["visibility"], draft["share"]), ("github", "public", False))

    def add_plan_to_approve(self, name: str, **job: Any) -> None:
        """A new game's plan as a planner writes it: a set-up task, three later parts, a revision, a high risk."""
        story = lambda n, title, covers, needs: {"id": f"US{n}", "title": title, "covers": covers, "depends_on": needs, "slice": "Now" if n == 1 else "Next"}  # noqa: E731
        self.add_job(name, status="planned", human_clarification_question=None, clarification_asker=None, completed_task_indices=[], title="Galaga", **{
            "revision_tasks": {"added": ["Set up"], "modified": ["Engine", "Tests"], "removed": ["Old"]},
            "spec": {"title": "Galaga", "functional_requirements": [{"id": f"R-{n}", "text": f"Requirement {n}"} for n in (1, 2, 3)],
                     "stories": [story(1, "Core playable prototype", ["R-1"], []), story(2, "Enemy formations", ["R-2"], ["US1"]), story(3, "Title and restart", ["R-3"], ["US1"])]},
            "plan": {"summary": "Lets a person play a Galaga-style game.", "deferred": ["Sound", "Title screen"],
                     "risks": [{"summary": "Collisions may feel unfair", "severity": "high"}], "acceptance_criteria": ["The ship moves"],
                     "tasks": [{"title": "Project setup", "complexity": "small", "new_files": ["package.json"]}, {"title": "Core game engine", "complexity": "medium", "depends_on": [1]},
                               {"title": "Unit tests for the engine", "complexity": "small", "depends_on": [2]}]}, **job})

    def test_a_plan_to_approve_shows_the_decision_and_its_tasks_and_folds_the_rest(self):
        self.add_plan_to_approve("galaga")
        self.open("jobs/galaga")
        self.wait("Boolean(document.querySelector('[data-plan-more]'))")
        said = self.js("document.querySelector('#view').innerText")
        for shown in ("Awaiting approval", "Approve & build", "Builds part 1 of 3: Core playable prototype.", "Project setup", "Unit tests for the engine", "More about this plan", "1 high risk"):
            self.assertIn(shown, said)
        for noise in ("Ready to build", "Build or test setup incomplete", "Not started", "Queued", "Last revision", "Left for later", "Enemy formations", "to check when", "owns no requirement"):
            self.assertNotIn(noise, said)
        self.assertEqual(self.js("[...document.querySelectorAll('#view .btn.primary')].filter((b) => b.checkVisibility()).length"), 1)
        self.js("document.querySelector('[data-plan-more] > summary').click()")
        more = self.js("document.querySelector('[data-plan-more]').innerText")
        for found in ("Enemy formations", "Title and restart", "Left for later", "Last revision", "Plan notes", "3 of 3 requirements covered"):
            self.assertIn(found, more)

    def test_the_run_that_planned_it_shows_the_same_decision_once(self):
        self.add_plan_to_approve("galaga")
        run = self.server.sessions.start("revise", "Revise", [sys.executable, "-c", "print('Updating existing job: galaga\\nUpdated issue: #1\\n[3/3] Skipping dispatch (--no-dispatch).')"],
                                         self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
        run.job_id = "galaga"
        self.addCleanup(self.server.sessions.stop_all)
        self.wait(f"(() => {{ refreshState(); return state.runs.some((r) => r.id === '{run.id}' && !r.running && r.job === 'galaga'); }})()")
        self.js(f"location.hash = '#/runs/{run.id}'")
        self.wait("document.querySelector('#run-plan-card')")
        said = self.js("document.querySelector('#view').innerText")
        for once in ("ready for approval", "Approve & build", "Project setup", "Core game engine", "Unit tests for the engine", "Open job"):
            self.assertEqual(said.count(once), 1, once)
        for noise in ("Last revision", "Updated 3 tasks", "GitHub issue #1", "Approve plan"):
            self.assertNotIn(noise, said)
        self.assertEqual(self.js("[...document.querySelectorAll('#view .btn.primary')].filter((b) => b.checkVisibility()).length"), 1)

    def test_missing_commands_only_stop_a_plan_that_does_not_set_them_up(self):
        verdict = self.js("""(() => { const b = [{ id: 'build_test_commands', text: 'x' }, { id: 'no-model', text: 'y' }], ids = (tasks) => stopsStart(b, tasks).map((x) => x.id);
          return [ids([{ new_files: ['package.json'] }]), ids([{ likely_files: ['web/Cargo.toml'] }]), ids([{ likely_files: ['src/game.ts'] }]), ids([])]; })()""")
        both = ["build_test_commands", "no-model"]
        self.assertEqual(verdict, [["no-model"], ["no-model"], both, both])

    def test_the_create_menu_opens_above_the_bottom_bar(self):
        self.open("")
        self.js("document.querySelector('.tabbar-new').click()")
        self.wait("document.querySelector('#tabbar-create-pop')?.checkVisibility() && !document.querySelector('#tabbar-create-pop').getAnimations().length")
        menu, bar = (self.js(f"(({{top, bottom, left, right}}) => ({{top, bottom, left, right}}))(document.querySelector('{name}').getBoundingClientRect())")
                     for name in ("#tabbar-create-pop", ".tabbar"))
        self.assertLessEqual(menu["bottom"], bar["top"])
        self.assertTrue(menu["top"] > bar["top"] - 250 and menu["left"] >= 0 and menu["right"] <= PHONE, menu)

    def test_preview_quick_actions_lead_with_ui_select(self):
        self.js("""(() => { const real = window.api; window.realPreviewApi = real; window.api = async (p, o) => p === 'preview'
          ? {preview: {branch: 'trip', branch_exists: true, live: {url: 'about:blank'}, gaps: []}} : real(p, o); })()""")
        self.addCleanup(self.js, "window.api = window.realPreviewApi")
        self.open("preview")
        self.assertEqual(self.js("""(() => { const first = document.querySelector('.page-quick-buttons .btn');
          return [first.textContent, first.classList.contains('primary')]; })()"""), ["UI Select", True])
        self.click("UI Select", ".page-quick-actions")
        self.assertFalse(self.js("document.querySelector('#job-preview-pins').hidden"))
        self.click("Cancel", ".page-quick-actions")
        self.assertTrue(self.js("document.querySelector('#job-preview-pins').hidden"))
        self.assertTrue(self.js("document.querySelector('#job-preview-ask .nj-submit-arrow').hidden"))
        self.js("""(() => { const box = document.querySelector('#job-preview-ask textarea');
          box.value = 'Make the header tighter'; box.dispatchEvent(new Event('input', {bubbles: true})); })()""")
        self.assertFalse(self.js("document.querySelector('#job-preview-ask .nj-submit-arrow').hidden"))
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])

    def test_home_names_the_part_a_job_builds_itself(self):
        self.open("jobs/review")
        out = self.js("""(async () => { const real = window.api;
          window.api = async () => ({parts: {parts: [{own: true, title: 'Core prototype', label: 'Built'}]}});
          const box = document.createElement('div'); document.body.append(box);
          const draw = () => { box.innerHTML = '<a data-own-part="x"><div class="col-job-main">' + ownPartHtml(ownPartOf({id: 'x'})) + '</div></a>'; };
          draw(); await new Promise((r) => setTimeout(r, 50)); window.api = real; const said = box.innerText; box.remove(); return said; })()""")
        self.assertIn("Part 1 · Core prototype", out)
        self.assertIn("Built", out)

    def test_an_architect_checkpoint_is_said_once_by_the_top_card(self):
        self.js("""(() => { const real = window.api; window.realJobApi = real;
          window.api = async (p, o) => { const found = await real(p, o); if (p.split('?')[0] !== 'jobs/review') return found;
            const part = (id, number) => ({id, number, title: 'Part ' + number, own: number === 1, state: 'waiting', label: 'Waiting', waits_for: [], serves: true});
            return {...found, runs: [], summary: {...found.summary, question: '', state: {group: 'needs_you', label: 'Architect checkpoint', reason: 'Overlap.', steps: []}},
              parts: {parts: [part('review', 1), part('p2', 2)], requirements: [], verification: {state: 'none'}, checkpoint: {decision: 'revise_remaining_plan', needs_person: true,
                summary: 'Part 2 repeats Part 1.', findings: [{id: 'A', severity: 'major', recommendation: 'Drop it.', affected_parts: ['p2'], evidence: []}]}}}; }; })()""")
        self.addCleanup(self.js, "window.api = window.realJobApi")
        self.open("jobs/review")
        self.assertEqual(self.js("document.querySelectorAll('#job-checkpoint').length"), 1)
        hero = self.js("document.querySelector('#job-hero').innerText")
        for said in ("Part 2 repeats Part 1.", "Why?", "Skip", "Revise"):
            self.assertIn(said, hero)
        self.assertEqual(self.js("[...document.querySelectorAll('#view h2')].filter((h) => h.innerText === 'Architect checkpoint').length"), 1)
        revise = "[...document.querySelectorAll('#job-hero [data-action=revise]')].find((b) => b.innerText === 'Revise')"
        change = self.js(f"JSON.parse({revise}.dataset.params).change")
        self.assertIn("Part 2 repeats Part 1.", change)
        self.assertIn("- Drop it.", change)

    def test_a_note_for_the_planner_goes_with_the_one_retry(self):
        self.js("""(() => { const real = window.api; window.realJobApi = real; window.sent = null;
          window.api = async (p, o) => { if (o?.method === 'POST') { window.sent = o.body; return {run: {id: 'r'}}; }
            const found = await real(p, o); if (p.split('?')[0] !== 'jobs/review') return found;
            return {...found, runs: [], summary: {...found.summary, question: '', state: {group: 'needs_you', label: 'Plan needs correction', reason: 'Gaps.', steps: [],
              next: {action: 'revise', label: 'Retry planning', params: {change: 'Fix the gaps.'}}}}}; }; })()""")
        self.addCleanup(self.js, "window.api = window.realJobApi")
        self.open("jobs/review")
        self.assertEqual(self.js("[...document.querySelectorAll('#job-steer')].map((f) => f.dataset.mode + ':' + f.querySelectorAll('button').length).join()"), 'revise:0')
        self.js("document.querySelector('#job-steer textarea').value = 'Keep it small.'")
        self.js("dialogs.revise({job: 'review', change: 'Fix the gaps.'})")
        self.wait("window.sent")
        self.assertIn("Additional guidance: Keep it small.", self.js("JSON.stringify(window.sent)"))
        self.assertIn("Fix the gaps.", self.js("JSON.stringify(window.sent)"))

    def test_requirements_are_not_listed_again_under_the_parts(self):
        self.js("""(() => { const real = window.api; window.realJobApi = real; window.checked = true;
          window.api = async (p, o) => { const found = await real(p, o); if (p.split('?')[0] !== 'jobs/review') return found;
            return {...found, runs: [], parts: {headline: 'Building', parts: [{id: 'review', number: 1, title: 'Part 1', own: true, state: 'building', label: 'Building', waits_for: [], serves: true}],
              requirements: [{id: 'R-1', text: 'Move the ship', state: 'pending'}], verification: {state: 'none'}},
              verification_status: window.checked ? {state: 'pending', headline: 'Verification pending', requirements: [{id: 'R-1', text: 'Move the ship', status: 'unverified', why: ''}]} : null}; }; })()""")
        self.addCleanup(self.js, "window.api = window.realJobApi")
        self.open("jobs/review")
        self.assertNotIn("requirements met", self.js("document.querySelector('#view').textContent"))
        self.js("window.checked = false")
        self.open("jobs/review")
        self.assertIn("requirements met", self.js("document.querySelector('#view').textContent"))

    def test_a_jobs_reference_is_added_in_place_with_no_dialog(self):
        self.open("jobs/review/plan")
        form = "document.querySelector('[data-ref-inline]')"
        self.wait(f"{form}?.querySelector('input[name=url]')")
        self.assertTrue(self.js(f"{form}.querySelector('.ref-send').hidden"))
        self.js(f"{form}.elements.url.value = 'https://example.com'; {form}.elements.url.dispatchEvent(new Event('input', {{bubbles: true}}))")
        self.assertFalse(self.js(f"{form}.querySelector('.ref-send').hidden"))
        self.assertTrue(self.js(f"{form}.hasAttribute('data-dirty')"))
        self.assertFalse(self.js("document.querySelector('#dialog').open"))

    def test_the_jobs_menu_reaches_every_section_listed_on_its_page(self):
        self.open("jobs/review")
        rows = self.js("[...document.querySelectorAll('.job-section-link .title')].map((e) => e.textContent)")
        menu = self.js("[...document.querySelectorAll('details.more .more-menu [data-href]')].map((e) => e.textContent.trim())")
        self.assertTrue(rows)
        self.assertLessEqual(set(rows), set(menu))

    def test_a_plan_with_nothing_built_has_no_verification_card(self):
        self.js("""(() => { const real = window.api; window.realJobApi = real; window.vstate = 'planned';
          window.api = async (p, o) => { const found = await real(p, o); if (p.split('?')[0] !== 'jobs/review') return found;
            return {...found, runs: [], parts: {headline: '', parts: [{id: 'review', number: 1, title: 'Part 1', own: true, state: 'feedback', label: 'Waiting', waits_for: [], serves: true}],
              requirements: [], verification: {state: 'none'}},
              verification_status: {state: window.vstate, headline: 'Verification pending', requirements: [{id: 'R-1', text: 'Move the ship', status: 'unverified', why: ''}]}}; }; })()""")
        self.addCleanup(self.js, "window.api = window.realJobApi")
        shown = "[!!document.querySelector('#verification-status'), !!document.querySelector('#results-section')].join()"
        self.open("jobs/review")
        self.assertEqual(self.js(shown), "false,false")
        self.js("window.vstate = 'pending'")
        self.open("jobs/review")
        self.assertEqual(self.js(shown), "true,true")

    def test_the_requirements_being_checked_are_open_while_a_run_checks_them(self):
        self.js("""(() => { const real = window.api; window.realJobApi = real; window.stepNow = 'Running tests';
          const row = (id, text, status) => ({id, label: text, status, conditions: [{id, text, status, why: ''}]});
          window.api = async (p, o) => { const found = await real(p, o); if (p.split('?')[0] !== 'jobs/review') return found;
            return {...found, runs: [{id: 'live', job: 'review', action: 'execute', running: true, started: Date.now() / 1000, progress: {label: window.stepNow}}],
              verification_status: {state: 'incomplete', headline: 'Verification incomplete', why: 'w', next: '', details: [], outcomes: [
                row('R-1', 'The snake moves', 'unverified'), row('R-2', 'Food adds to the score', 'unverified'), row('R-3', 'It restarts', 'verified')]}}; }; })()""")
        self.addCleanup(self.js, "window.api = window.realJobApi")
        self.open("jobs/review")
        shown = """(() => { const list = document.querySelector('#verification-checks-list');
          return [...list.querySelectorAll('.pill')].map((p) => p.textContent); })()"""
        self.assertEqual(self.js(shown), ["Checking", "Checking", "Passed"])
        self.assertIn("Now running the tests.", self.js("document.querySelector('#verification-status').innerText"))
        self.js("window.stepNow = 'Reviewing changes'")
        self.open("jobs/review")
        self.assertIn("Now reviewing the work against these requirements.", self.js("document.querySelector('#verification-status').innerText"))
        self.assertEqual(self.js(shown), ["Checking", "Checking", "Passed"])

    def test_home_says_when_work_resumes_and_what_goes_first(self):
        soon = time.time() + 3000
        for key, title, done in (("limit-late", "Coverage tests", 0), ("limit-first", "Nokia Snake", 2)):
            self.add_job(key, title=title, status="human-needed", human_clarification_question=None, clarification_asker=None, free_only=True, completed_task_indices=list(range(done)),
                         plan={"tasks": [{"title": "Build"}, {"title": "Test"}]},
                         blocker={"kind": "usage_limit", "key": "usage", "title": "AI usage limit reached", "detail": "Resumes by itself.", "until": soon})
        self.open("")
        said = self.js("document.querySelector('#home-jobs #home-comeback').innerText")
        self.assertRegex(said, r"^Work resumes around \S*\s?\d")
        self.assertIn("Starts with Nokia Snake (final checks), then Coverage tests (task 1 of 2).", said)
        self.assertLessEqual(self.js("document.documentElement.scrollWidth"), PHONE)

    def test_a_job_waiting_for_a_stronger_ai_says_so_in_one_card(self):
        until = time.time() + 3 * 3600
        hold = lambda model, *a, **k: {"until": until, "family": "claude"} if model == "claude-opus-4-8" else None  # noqa: E731
        for module, name, value in ((project_chat, "out_of_usage", hold), (opencode_providers, "has_available_route", lambda *a, **k: True)):
            instead = patch.object(module, name, value)
            instead.start()
            self.addCleanup(instead.stop)
        self.add_job("stronger", status="human-needed", human_clarification_question=None, clarification_asker=None, completed_task_indices=[0],
                     plan={"tasks": [{"title": "Rename a button"}, {"title": "Rework the game loop"}]},
                     blocker={"kind": "usage_limit", "key": "stronger-ai", "title": "Waiting for Claude", "detail": "Task 2 needs a stronger AI.", "until": until,
                              "needs": "Task 2 needs a stronger AI", "tools": ["Claude"], "waits_for": ["claude-opus-4-8"]})
        self.open("jobs/stronger")
        said = self.js("document.querySelector('#job-hero').innerText")
        self.assertRegex(said, r"^Waiting for an AI\s+Task 2 needs a stronger AI\.\s+It carries on by itself when Claude is back, around ")
        self.assertNotIn("Another eligible AI", said)

    def set_test_discovery(self, *counts: int, error: str = "", coverage=None, **settings) -> None:
        """Change the discovery result without replacing the page or its event handlers."""
        previous = getattr(self.server, "tests_cache", None)
        self.addCleanup(setattr, self.server, "tests_cache", previous)
        suites = [{"name": f"Suite {i}", "tests": count} for i, count in enumerate(counts)]
        self.server.tests_cache = (self.runtime.parent, time.time(), {
            "suites": suites, "plans": [], "coverage": coverage, "error": error, **settings,
        })

    def test_frameworks_follow_project_changes_without_a_swift_fallback(self):
        manifest = self.runtime.parent / "package.json"
        self.assertFalse(manifest.exists())
        self.addCleanup(manifest.unlink, missing_ok=True)
        self.addCleanup(setattr, self.server, "tests_cache", None)
        self.open("tests?refresh=1")
        self.assertFalse(self.js("Boolean(document.querySelector('#test-frameworks'))"))
        for deps, expected in [({"vite": "1"}, ["Vitest", "Suggested"]),
                               ({"jest": "1"}, ["Jest", "Detected"])]:
            manifest.write_text(json.dumps({"devDependencies": deps}))
            self.open("tests?refresh=1")
            self.assertEqual(self.js("""Array.from(document.querySelectorAll('#test-frameworks .framework-h > *'),
                                                    el => el.textContent.trim())"""), expected)
            self.assertFalse(self.js("Boolean(document.querySelector('.test-run-all-btn'))"))

    def test_default_test_command_is_a_setting_even_without_tests(self):
        self.set_test_discovery(main_command="npm test")
        self.open("tests")
        self.assertFalse(self.js("Boolean(document.querySelector('#main-tests, [data-action=test], #automated-checks[open], #test-settings[open]'))"))
        self.js("document.querySelector('#test-settings summary').click()")
        self.assertEqual(self.js("document.querySelector('#test-settings code').innerText"), "npm test")
        self.assertFalse(self.js("Boolean(document.querySelector('#test-settings .btn'))"))
        self.js("document.querySelector('#automated-checks summary').click()")
        self.assertTrue(self.js("document.querySelector('#command-add').checkVisibility()"))
        self.assertFalse(self.js("Boolean(document.querySelector('#automated-checks [data-action=test_command]'))"))

    def test_phone_check_actions_stay_centered_when_command_expands(self):
        self.set_test_discovery(2, main_command="npm test", commands=[
            dict(name="lint", title="Application code quality", command="npm run lint", tier="nightly", editable=True),
        ])
        self.open("tests")
        self.assertTrue(self.js("""(() => {
          const row = document.querySelector('[data-command=lint]');
          const rect = selector => row.querySelector(selector).getBoundingClientRect();
          const run = rect('.side > button'), menu = rect('.side > .more > summary');
          const main = rect('.main-col'), center = box => box.top + box.height / 2;
          row.querySelector('.setup-command').open = true;
          return Math.abs(menu.left - run.right - 8) < 1
            && Math.abs(center(main) - center(run)) < 1
            && Math.abs(center(menu) - center(run)) < 1
            && Math.abs(rect('.side > button').top - run.top) < 1
            && row.scrollWidth <= row.clientWidth;
        })()"""))

    def test_run_targets_only_the_available_additional_check(self):
        self.set_test_discovery(2, main_command="npm test", commands=[
            dict(name="lint", title="Code quality", command="npm run lint", tier="nightly"),
            dict(name="default", title="Unit tests", command="npm test", tier="per-job", in_main=True),
            dict(name="server", title="Server", command="npm run server", tier="manual", unmet=["Docker is offline"]),
        ])
        self.open("tests")
        self.assertEqual(self.js("document.querySelectorAll('[data-action=test]').length"), 1)
        self.assertEqual(self.js("document.querySelectorAll('[data-action=test_command]').length"), 1)
        self.assertTrue(self.js("document.querySelector('[data-command=server] [data-checks-recheck]').checkVisibility()"))
        self.assertIn("Docker is offline", self.js("document.querySelector('[data-command=server]').innerText"))
        self.assertIn("Nightly", self.js("document.querySelector('[data-command=lint]').innerText"))
        self.assertEqual(self.js("document.querySelector('[data-command=lint] button').getAttribute('aria-label')"), "Run Code quality")
        self.click("Run", "[data-command=lint]")
        request = self.sent("runs")
        self.assertEqual((request["action"], request["params"]["name"]), ("test_command", "lint"))

    def test_test_actions_follow_discovery_and_coverage_changes(self):
        measured = {"overall_coverage_pct": 0, "total_lines": 100, "total_tests": 2, "total_suites": 1}
        for counts, coverage, expected in [
            ((), None, None),
            ((0, 2), None, "Calculate"),
            ((0, 2), measured, "Recalculate"),
            ((0,), measured, None),  # stale coverage cannot make an empty suite runnable
            ((1,), None, "Calculate"),
        ]:
            with self.subTest(counts=counts, expected=expected):
                self.set_test_discovery(*counts, coverage=coverage)
                self.open("tests")
                visible = self.js("""(() => {
                  const count = selector => [...document.querySelectorAll(selector)].filter(b => b.checkVisibility()).length;
                  return [count('.page-quick-actions'), count('.test-distribute-link'), count('#expand-coverage'),
                          count('.test-run-all-btn'), count('#suite-filter'), count('#view [data-action=add_tests]'),
                          document.querySelector('#recalc-coverage')?.innerText ?? null];
                })()""")
                self.assertEqual(visible, [1, 1, 1, 1, 1, 0, expected] if expected else [0, 0, 0, 0, 0, 1, None])
                self.assertEqual(self.js("document.querySelector('#view .big-number')?.innerText ?? null"),
                                 "0%" if expected == "Recalculate" else None)

    def test_test_buttons_dispatch_the_requested_action_once(self):
        for label, counts, coverage, action in [
            ("Add tests", (), None, "new_job"),
            ("Run all tests", (0, 2), None, "test"),
            ("Calculate", (2,), None, "coverage"),
            ("Recalculate", (2,), {"overall_coverage_pct": 80, "total_tests": 2, "total_suites": 1}, "coverage"),
        ]:
            with self.subTest(label=label):
                self.set_test_discovery(*counts, coverage=coverage)
                self.open("tests")
                self.click(label)
                request = self.sent("runs")
                self.assertEqual(request["action"], action)
                self.assertEqual(self.js("SENT.filter(([path]) => path === 'runs').length"), 1)
                if label == "Add tests":
                    self.assertEqual(request["params"]["type"], "coverage")

    def test_quick_actions_group_only_page_commands(self):
        self.set_test_discovery(0)
        self.open("tests")
        self.assertEqual(self.js("document.querySelectorAll('#view [data-action=add_tests]').length"), 1)
        self.assertFalse(self.js("Boolean(document.querySelector('.page-quick-actions, .test-run-all-btn, #recalc-coverage, #suite-filter'))"))
        self.assertNotIn("0%", self.js("document.querySelector('#view').innerText"))
        self.set_test_discovery(1)
        self.open("tests")
        self.assertTrue(self.js("Boolean(document.querySelector('.test-run-all-btn'))"))
        self.set_test_discovery(1, error="Discovery failed")  # discard stale counts on a failed refresh
        self.open("tests")
        self.assertIn("Discovery failed", self.js("document.querySelector('#view').innerText"))
        self.assertFalse(self.js("Boolean(document.querySelector('#view [data-action=add_tests], .page-quick-actions, #recalc-coverage, #suite-filter'))"))
        self.set_test_discovery(2)
        self.click("Try again", "#view")
        self.wait("document.querySelector('.test-run-all-btn') && document.querySelector('#recalc-coverage')")
        self.assertEqual(self.js("document.querySelector('.test-distribute-link').getAttribute('href')"), "#/delivery")
        self.click("Expand coverage", ".page-quick-actions")
        self.wait("document.querySelector('dialog[open] #coverage-specific')")
        self.assertEqual(self.js("document.querySelector('#coverage-specific').getAttribute('href')"), "#/new?type=coverage")
        self.js("document.querySelector('dialog[open]').close('cancel')")
        self.assertFalse(self.js("SENT.some(([path]) => path === 'runs')"))
        for page, labels in (("tests?q=no-match", ["Distribute build", "Expand coverage", "Run all tests"]),
                             ("tests/cases", ["New test case", "Back to tests"])):
            self.open(page)
            self.assertEqual(self.js("""Array.from(document.querySelectorAll('.page-quick-buttons .btn'), b => b.innerText.trim())"""), labels)
            self.assertTrue(self.js("""(() => {
              const group = document.querySelector('.page-quick-actions');
              return group.getAttribute('role') === 'group' &&
                document.getElementById(group.getAttribute('aria-labelledby')).innerText === 'Quick actions' &&
                !group.querySelector('.account-profile, .home-health-inline') &&
                group.scrollWidth <= group.clientWidth && group.getBoundingClientRect().right <= innerWidth;
            })()"""))
        self.open("")
        self.assertFalse(self.js("Boolean(document.querySelector('.page-quick-actions'))"))

    def click(self, text: str, within: str = "#view, .topbar") -> None:
        found = self.js(f"""(() => {{ const b = [...document.querySelectorAll({json.dumps(within)})].flatMap((el) => [...el.querySelectorAll("button, a, summary")])
          .find((b) => b.getClientRects().length && (b.innerText.trim() || b.getAttribute("aria-label")) === {json.dumps(text)}); b?.click(); return Boolean(b); }})()""")
        self.assertTrue(found, f"no {text} button")

    def sent(self, path: str) -> dict[str, Any]:
        """What the page asked for at `path`, once it has: the app sends things of its own too, at any time."""
        self.wait(f"SENT.some(([path]) => path === {json.dumps(path)})")
        return self.js(f"SENT.find(([path]) => path === {json.dumps(path)})[1]")

    def test_buttons_keep_the_rules_on_every_main_page(self):
        for page in PAGES:
            with self.subTest(page or "home"):
                self.open(page)
                self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
                self.assertLessEqual(self.js("document.documentElement.scrollWidth"), PHONE, "wider than the phone")

    def test_dialogs_keep_them_too(self):
        for page, button in DIALOGS:
            with self.subTest(button):
                self.open(page)
                if page == "tests" and self.js("Boolean(document.querySelector('details#automated-checks:not([open])'))"):
                    self.js("document.querySelector('#automated-checks summary').click()")
                self.click(button)
                self.wait("document.querySelector('#dialog[open]')")
                self.assertEqual(self.js(f"({RULES})(document.querySelector('#dialog'))"), [])
                self.assertEqual(self.js("[...document.querySelectorAll('.dialog-actions .btn')].filter((b) => b.getClientRects().length).at(-1).matches('.primary, .danger')"), True)
        self.assertEqual(self.js("document.querySelector('#dialog-title').textContent"), "Mark complete", "a confirmation has its button's name")

    def test_the_computers_menu_opens_on_the_screen_and_runs_what_it_says(self):
        self.open("config/fleet")
        self.click("More for connected computers")
        left, right = self.js("(() => { const r = document.querySelector('details.more[open] .more-menu').getBoundingClientRect(); return [r.left, r.right]; })()")
        self.assertGreaterEqual(left, 0)
        self.assertLessEqual(right, PHONE)
        self.click("Test LLMs")
        self.assertEqual(self.sent("runs")["action"], "fleet_llm_check")
        self.wait("!document.querySelector('details.more[open]')")  # it closes with a short animation

    def test_the_computers_screens_draw_an_arrow_on_folds_and_never_on_a_button(self):
        """The list shown for a moment after signing in: each card's ⋯ had a 44px arrow, the fold's arrow at the size of the button's touch target."""
        self.open("config/fleet")
        screens = self.js("""(() => {
          const now = Date.now() / 1000, pc = (id, name) => ({id, name, online: true, reachable: true, api_version: 99, last_seen: now, connection: {state: "connected"}});
          const tasks = [{title: "One"}], jobs = Array.from({length: 7}, (_, i) => ({job_id: `j${i}`, title: `Job ${i}`, tasks}));
          const draw = {list: Account.renderMachines([pc("a", "Studio"), pc("b", "Laptop")], {email: "a@x.com"}),
                        snapshot: Account.renderSnapshot({machine_id: "a", machine_name: "Studio", projects: [], recent_jobs: jobs})};
          const view = document.querySelector("#view"), was = view.innerHTML;
          const out = Object.fromEntries(Object.entries(draw).map(([name, html]) => {
            view.innerHTML = html;
            return [name, [...view.querySelectorAll("summary")].filter((s) => s.getClientRects().length).map((s) => {
              const after = getComputedStyle(s, "::after"), arrow = after.content !== "none" && after.borderRightWidth !== "0px";
              return {button: s.matches(".btn"), arrow: arrow ? after.width : ""};
            })];
          }));
          view.innerHTML = was;
          return out;
        })()""")
        self.assertEqual([s["arrow"] for s in screens["list"] if s["button"]], ["", "", ""], "the profile and each computer's options")
        for name, summaries in screens.items():
            self.assertEqual({s["arrow"] for s in summaries if not s["button"]}, {"7px"}, f"every fold on the {name} has the one small arrow")
        self.assertEqual([s["arrow"] for s in screens["snapshot"] if s["button"]], [""], "the profile")

    def test_the_computers_screens_follow_the_button_and_colour_rules(self):
        self.open("help")
        self.js("""(() => { const now = Date.now() / 1000, pc = (id, name) => ({id, name, online: true, reachable: true, api_version: 99, last_seen: now, connection: {state: "connected"}});
          document.querySelector("#view").innerHTML = Account.renderMachines([pc("a", "Studio"), pc("b", "Laptop")], {email: "a@x.com"}); })()""")
        gaps = self.js("""[...document.querySelectorAll('.account-machine')].map((c) => {
          const inner = c.getBoundingClientRect().right - parseFloat(getComputedStyle(c).paddingRight) - parseFloat(getComputedStyle(c).borderRightWidth);
          return Math.round(inner - c.querySelector('.account-machine-actions .btn').getBoundingClientRect().right); })""")
        self.assertEqual(gaps, [0, 0], "Open is at the card's right edge")
        labels = self.js("""(() => {
          const jobs = ["completed", "failed", "human-needed", "review-needed", "planned"].map((status) => ({job_id: status, title: status, status}));
          const view = document.querySelector("#view"), probe = (name) => { const e = document.createElement("i"); e.style.color = `var(--${name})`; view.append(e); return getComputedStyle(e).color; };
          view.innerHTML = Account.renderSnapshot({machine_id: "a", machine_name: "Studio", recent_jobs: jobs, projects: [{name: "Trips", root: "/t", jobs_count: 1, latest_job: jobs[0]}]});
          const names = Object.fromEntries(["ok", "bad", "warn", "muted"].map((n) => [probe(n), n]));
          return [...view.querySelectorAll(".account-machine .pill")].map((p) => [p.innerText, names[getComputedStyle(p).color]]); })()""")
        self.assertEqual(labels, [["Completed", "ok"], ["Completed", "ok"], ["Failed", "bad"], ["Needs you", "warn"], ["Ready for review", "warn"], ["Planned", "muted"]])

    def test_a_plan_that_never_finished_is_a_row_with_its_own_way_on(self):
        pending_requests.save(self.runtime, "20261225-000001-aaaaaa", {"type": "freestyle", "yolo": True,
                              "summary": "A game of snake\nProblem: Having fun\nBuilt for: iOS app"})
        self.addCleanup(pending_requests.done, self.runtime, "20261225-000001-aaaaaa")
        self.open("?filter=needs_you")
        self.wait("document.querySelector('[data-planning-request]')")
        row = "document.querySelector('[data-planning-request]')"
        self.assertEqual(self.js(f"{row}.querySelector('.job-title').innerText"), "A game of snake")
        self.assertIn("Planning interrupted", self.js(f"{row}.innerText"))   # nothing was recorded for it, so the AI isn't blamed
        self.assertEqual(self.js("document.querySelector('#home-project-status')"), None)
        self.assertEqual(self.js("document.querySelectorAll('#job-list .home-job-main').length"), self.js("Number(document.querySelector('.home-jobs-h .count').innerText)"))
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
        self.js(f"{row}.querySelector('.job-table-row').click()")   # the row opens its detail page; its button retries at once
        self.wait("location.hash === '#/planning/20261225-000001-aaaaaa' && document.querySelector('#planning-original-request')")
        self.assertIn("Built for: iOS app", self.js("document.querySelector('#planning-original-request').innerText"))
        self.assertIn("Platform · iOS app", self.js("document.querySelector('#planning-original-request').innerText"))
        self.assertNotIn("Keep in history", self.js("document.querySelector('#view').innerText"))
        self.assertEqual(self.js("SENT.filter(([path]) => path.startsWith('new-job')).length"), 0)
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
        same_row = self.js("(() => { const t = document.querySelector('#page-title').getBoundingClientRect(); const m = document.querySelector('.topbar details.more summary').getBoundingClientRect(); return Math.abs(m.top - t.top) <= 12 && m.left >= t.right - 2; })()")
        self.assertTrue(same_row, "More options ellipses menu should sit on the same row as the title, upper right")
        self.click("More options", ".topbar")
        self.click("Delete", ".topbar")
        self.wait("document.querySelector('#dialog[open]')")
        self.click("Delete", "#dialog")
        self.sent("new-job/unfinished/20261225-000001-aaaaaa/dismiss")
        self.open("")
        self.wait(row)
        self.click("Retry")
        self.sent("new-job/unfinished/20261225-000001-aaaaaa/restart")

    def test_what_blocks_a_plan_is_read_before_it_is_retried(self):
        self.add_job("sentback", yolo=True, plan={"summary": "Snake", "tasks": [{"title": "Build it"}]}, clarification_asker="architect",
                     verification={"status": "concerns", "round": 1, "suggested_additions": ["Test the snake hitting itself.", "Name the score file."],
                                   "recovery": {"stopped": "budget", "attempts": []}},
                     human_clarification_question="Plan couldn't pass review: the Senior Architect still raised concerns.")
        self.open("?filter=needs_you")
        row = "document.querySelector('#job-list a[href$=\"/sentback\"]').closest('.home-job-main')"
        self.assertIn("Plan needs 2 fixes.", self.js(f"{row}.innerText"))
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
        self.js(f"[...{row}.querySelectorAll('.home-job-action .btn')].find((b) => b.innerText === 'See fixes').click()")
        self.wait("document.querySelector('.plan-review-stop')")
        self.assertIn("Test the snake hitting itself.", self.js("document.querySelector('#job-hero').innerText"))
        self.assertEqual(self.js("getComputedStyle(document.querySelector('#page-title')).fontSize"), "20px")
        signed_in_header_ok = self.js("""(() => {
          const bar = document.querySelector('#topbar-actions');
          const more = bar.querySelector('details.more');
          if (!more) return false;
          if (!more.closest('.global-topbar-tools')) {
            const wrap = document.createElement('div');
            wrap.className = 'global-topbar-tools row gap-8 align-center';
            const h = document.createElement('details'); h.className = 'home-health-inline';
            const p = document.createElement('details'); p.className = 'account-profile';
            wrap.append(more, h, p);
            bar.replaceChildren(wrap);
          }
          const t = document.querySelector('#page-title').getBoundingClientRect();
          const m = bar.querySelector('details.more summary').getBoundingClientRect();
          return Math.abs(m.top - t.top) <= 12 && m.left >= t.right - 2;
        })()""")
        self.assertTrue(signed_in_header_ok, "Job ellipses menu stays on the title row even with signed-in .global-topbar-tools")
        self.assertEqual(self.js("SENT.filter(([path]) => path === 'runs').length"), 0, "reading it starts nothing")
        self.addCleanup(self.server.sessions.stop_all)
        for error, action, says, main in (("Unity is not installed on this Mac", "Set up", "Unity is not installed on this Mac", "Retry"),
                                          ("Clarification needed: which screens?", "Add details", "which screens?", "Edit request")):
            with self.subTest(action):
                run = self.server.sessions.start("new_job", "Plan", [sys.executable, "-c", f"import sys; sys.exit({'Error: ' + error!r})"], self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
                name = run.id
                pending_requests.save(self.runtime, name, {"type": "freestyle", "summary": f"Blocked: {action}"})
                self.addCleanup(pending_requests.done, self.runtime, name)
                self.wait(f"(() => {{ refreshState(); return state.runs.some((r) => r.id === '{name}' && !r.running); }})()")
                self.open("?filter=needs_you")
                self.wait(f"document.querySelector('[data-planning-request=\"{name}\"]')")
                self.click(action, f"[data-planning-request='{name}']")
                self.wait(f"location.hash === '#/planning/{name}' && document.querySelector('#planning-retry-btn')")
                card = self.js("(() => { const c = document.querySelector('#view .status-card'); return [c.innerText, [...c.querySelectorAll('.btn.primary')].map((b) => b.innerText)]; })()")
                self.assertIn(says, card[0])
                self.assertEqual(card[1], [main])
                self.assertNotIn("A required tool, license", card[0], "the reason itself, not that there is one")
                self.assertGreater(self.js("document.querySelector('#view .status-card .status-head svg, #view .status-card svg').getBBox().width"), 0, "with its icon drawn")
                self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])

    def test_a_run_that_simply_works_has_no_card_and_its_facts_are_behind_the_info_button(self):
        code = ("import time\nfor line in ['[1/3] Planning…', '      - Running LLM (free/model, timeout=600s)...', 'reading the project']: print(line, flush=True)\n"
                "time.sleep(60)")
        run = self.server.sessions.start("new_job", "New job", [sys.executable, "-c", code], self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
        self.addCleanup(self.server.sessions.stop_all)
        self.js("refreshState()")
        self.js(f"location.hash = '#/runs/{run.id}'")
        self.wait("document.querySelector('.run-step-event')?.textContent.startsWith('Asking free/model · ')")   # a long wait doesn't look stuck
        card, facts = "document.querySelector('#next-step')", "document.querySelector('.run-info')"
        self.assertEqual(self.js(f"[{card}.innerHTML, {facts}.checkVisibility()]"), ["", False])
        self.wait("/^Step 1 of 3 · \\d+s · /.test(document.querySelector('#run-live').innerText)")
        bar = "document.querySelector('#run-live > [role=progressbar], #run-live > .live-run-progress-row')"
        self.assertEqual(self.js(f"[{bar}.innerText, {bar}.querySelector('progress').value]"), ["0%", 0], "shows 0% right away on Step 1 of 3")
        self.js("""(() => { const r = state.runs.find((r) => r.running); updateRunStatus({...r, progress: {...r.progress, percent: 54, indeterminate: false}}); })()""")
        shown = self.js(f"""(() => {{ const b = {bar}, line = document.querySelector('#run-live .status-meta').getBoundingClientRect(), box = b.getBoundingClientRect();
          return [b.innerText, b.querySelector('progress').value, box.top >= line.bottom, Math.abs(box.width - line.width) < 2, document.querySelectorAll('#run-live progress').length]; }})()""")
        self.assertEqual(shown, ["54%", 54, True, True, 1], "the bar and its number under the line, once")
        self.assertEqual(self.js(f"({RULES})(document.querySelector('.run-stream'))"), [])
        self.js("document.querySelector('#run-info-toggle').click()")
        self.assertTrue(self.js("document.querySelector('#run-live').getAnimations().length >= 1"), "opening run info animates height instead of jumping")
        self.assertTrue(self.js(f"{facts}.checkVisibility() && document.querySelector('#run-info-toggle').getAttribute('aria-expanded') === 'true'"))
        self.wait("document.querySelector('#run-live').getAnimations().length === 0")
        self.js("document.querySelector('#run-info-toggle').click()")
        self.assertTrue(self.js("document.querySelector('#run-live').getAnimations().length >= 1"), "closing run info retracts smoothly")
        self.wait(f"!{facts}.checkVisibility() && document.querySelector('#run-info-toggle').getAttribute('aria-expanded') === 'false'")
        self.js("document.querySelector('#run-info-toggle').click()")
        self.wait("document.querySelector('#run-live').getAnimations().length === 0")
        self.wait(f"{facts}.innerText.includes('free/model (working for ') && {facts}.innerText.includes('Space available')")
        # Facts in .run-info align into two clean columns (labels left, values right) without wrapping values below labels.
        cols_ok = self.js("""(() => {
          const dts = [...document.querySelectorAll('.run-info .run-status-details dt')];
          const dds = [...document.querySelectorAll('.run-info .run-status-details dd')];
          if (dts.length < 2 || dts.length !== dds.length) return false;
          const dtLeft = dts[0].getBoundingClientRect().left;
          const ddLeft = dds[0].getBoundingClientRect().left;
          return ddLeft > dtLeft + 40
            && dts.every((el, i) => {
              const tr = el.getBoundingClientRect(), dr = dds[i].getBoundingClientRect();
              return Math.abs(tr.left - dtLeft) < 2 && Math.abs(dr.left - ddLeft) < 2 && Math.abs(tr.top - dr.top) < 6 && dr.right <= innerWidth + 1;
            });
        })()""")
        self.assertTrue(cols_ok, "Run info facts should align into two clean label/value columns on mobile")
        # what needs you comes back above the steps, and the panel stays as it was left
        self.js("Object.assign(state, {disk_free_bytes: 1e9, disk_required_bytes: 5e9}); updateRunStatus(state.runs.find((r) => r.running))")
        self.assertIn("Disk space is low", self.js(f"{card}.innerText"))
        self.assertTrue(self.js(f"{facts}.checkVisibility()"))
        self.server.sessions.stop_all()
        self.wait(f"{card}.innerText.includes('Run interrupted') || {card}.innerText.includes('Stopped by you')")
        # Run details stay behind the info button after the run ends (never moved onto the status card).
        self.assertEqual(self.js("[document.querySelector('#run-live').hidden, document.querySelector('#run-info-toggle').hidden]"), [False, False])
        self.assertFalse(self.js(f"Boolean({card}.querySelector('.run-status-details, .run-fold'))"))
        self.assertTrue(self.js(f"Boolean({facts}.querySelector('.run-status-details'))"))

    def test_running_terminal_expands_and_collapses_smoothly(self):
        run = self.server.sessions.start("execute", "Build", [sys.executable, "-u", "-c", "import time; print('live terminal'); time.sleep(60)"], self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
        self.addCleanup(self.server.sessions.stop_all)
        self.js("refreshState()")
        self.js(f"location.hash = '#/runs/{run.id}'")
        self.wait("document.querySelector('[data-run-tab=terminal]')")
        self.js("document.querySelector('[data-run-tab=terminal]').click()")
        self.wait("document.querySelector('#term-wrap').checkVisibility() && document.querySelector('#term').innerText.includes('live terminal')")
        call = lambda method, **params: self.chrome.call(method, params, session=True)
        self.addCleanup(lambda: call("Emulation.setDeviceMetricsOverride", width=PHONE, height=900, deviceScaleFactor=1, mobile=True))
        self.addCleanup(lambda: call("Emulation.setEmulatedMedia", features=[]))
        for width in (PHONE, 1280):
            with self.subTest(width=width):
                call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=width == PHONE)
                self.js("document.querySelector('#term-fullscreen-btn').scrollIntoView({block: 'center'})")
                result = self.js("""(() => {
                  const panel = document.querySelector('#term-wrap'), b = document.querySelector('#term-fullscreen-btn');
                  window.savedTerminal = document.querySelector('#term');
                  const rect = () => { const r = panel.getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; };
                  const before = rect();
                  b.click();
                  const a = panel.getAnimations()[0];
                  if (!a) return {animated: false};
                  a.pause(); a.currentTime = 0;
                  const start = rect(); a.currentTime = 110;
                  const middle = rect(); a.finish();
                  return {animated: true, before, start, middle, expanded: b.getAttribute('aria-expanded'), viewport: [innerWidth, innerHeight]};
                })()""")
                self.assertTrue(result["animated"])
                self.assertEqual(result["expanded"], "true")
                for a, b in zip(result["before"], result["start"]):
                    self.assertAlmostEqual(a, b, delta=2)
                self.assertGreater(result["middle"][2], result["start"][2])
                self.wait("document.querySelector('#term-wrap').getAnimations().length === 0")
                self.assertTrue(self.js("""(() => { const r = document.querySelector('#term-wrap').getBoundingClientRect();
                  return Math.abs(r.width - innerWidth) < 2 && Math.abs(r.height - innerHeight) < 2
                    && document.querySelector('#term') === window.savedTerminal; })()"""))
                shrink = self.js("""(() => {
                  const panel = document.querySelector('#term-wrap'), b = document.querySelector('#term-fullscreen-btn');
                  const full = panel.getBoundingClientRect().width;
                  document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));
                  const a = panel.getAnimations()[0];
                  if (!a) return false;
                  a.pause(); a.currentTime = 110;
                  const smaller = panel.getBoundingClientRect().width < full;
                  a.finish();
                  return smaller && b.getAttribute('aria-expanded') === 'false';
                })()""")
                self.assertTrue(shrink)
                self.wait("!document.querySelector('#term-wrap').classList.contains('term-fullscreen')")
                self.assertTrue(self.js("document.querySelector('#term') === window.savedTerminal && !document.body.classList.contains('term-fullscreen-active')"))
                # Reversing mid-flight cancels the old tween without leaving a stale fullscreen state.
                self.js("""(() => { const p = document.querySelector('#term-wrap'), b = document.querySelector('#term-fullscreen-btn');
                  b.click(); p.getAnimations()[0].pause(); p.getAnimations()[0].currentTime = 100;
                  b.click(); p.getAnimations()[0].finish(); })()""")
                self.wait("!document.querySelector('#term-wrap').classList.contains('term-fullscreen') && document.querySelector('#term-wrap').getAnimations().length === 0")
        call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
        self.assertTrue(self.js("""(() => { const p = document.querySelector('#term-wrap'), b = document.querySelector('#term-fullscreen-btn');
          b.click(); const expanded = p.classList.contains('term-fullscreen') && !p.getAnimations().length;
          b.click(); return expanded && !p.classList.contains('term-fullscreen') && !p.getAnimations().length; })()"""))
        self.js("document.querySelector('#term-fullscreen-btn').click()")
        self.open("")
        self.assertFalse(self.js("document.body.classList.contains('term-fullscreen-active')"))

    def test_skipped_models_are_readable_and_keep_provider_details(self):
        failures = [
            {"model": "openrouter/nvidia/nemotron-3.5-super-vl:free", "reason": "Error: [Nvidia] content safety screening is temporarily unavailable). Attempting fallback..."},
            {"model": "openrouter/google/gemma-4-31b-it:free", "reason": "Error: [Google AI Studio] google/gemma-4-31b-it:free is temporarily rate-limited upstream."},
            {"model": "openrouter/google/gemma-4-26b-a4b-it:free", "reason": "Unexpected <provider> error"},
        ]
        lines = [f"⚠️ {f['model']} failed ({f['reason']})" for f in failures]
        code = f"import time; [print(line, flush=True) for line in {lines!r}]; time.sleep(60)"
        run = self.server.sessions.start("execute", "Build", [sys.executable, "-u", "-c", code], self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
        self.addCleanup(self.server.sessions.stop_all)
        self.js("refreshState()")
        self.js(f"location.hash = '#/runs/{run.id}'")
        self.wait("document.querySelector('#run-info-toggle') && document.querySelectorAll('[data-run-skipped] details').length === 3")
        self.js("document.querySelector('#run-info-toggle').click()")
        self.wait("document.querySelector('[data-run-skipped] summary')?.checkVisibility()")
        shown = self.js("""(() => {
          const list = document.querySelector('[data-run-skipped]');
          return {rows: [...list.querySelectorAll('summary')].map(s => s.innerText),
                  folded: [...list.querySelectorAll('details')].every(d => !d.open),
                  fit: list.getBoundingClientRect().right <= innerWidth};
        })()""")
        self.assertEqual(len(shown["rows"]), 3)
        self.assertIn("Safety screening temporarily unavailable", shown["rows"][0])
        self.assertIn("Temporarily rate-limited", shown["rows"][1])
        self.assertIn("Model could not answer", shown["rows"][2])
        self.assertTrue(shown["folded"] and shown["fit"])
        self.js("document.querySelector('[data-run-skipped] summary').click()")
        self.wait("document.querySelector('[data-run-skipped] details').open")
        self.assertIn(failures[0]["reason"], self.js("document.querySelector('[data-run-skipped] details').innerText"))
        self.js("drawLiveRun(state.runs.find(r => r.running))")
        self.assertTrue(self.js("document.querySelector('[data-run-skipped] details').open"))

    def test_a_plan_cut_off_by_a_restart_says_so_on_its_run_page(self):
        rule, logs = "-" * 78, self.runtime / "logs" / "ui"
        logs.mkdir(parents=True, exist_ok=True)
        output = f"Planning\n        [stderr] docs/design-system.md MISSING\n\n{rule}\n\n        [stderr] \n\n{rule}\n"
        said = {}
        for n, ending in {"3": "", "4": "\n[exited with code -15]\n", "5": "\n[exited with code 1]\n", "6": "Error: no plan came back\n[exited with code 1]\n"}.items():
            log = logs / f"20261225-00000{n}-cccccc-new_job.log"
            log.write_text(output + ending, encoding="utf-8")
            self.addCleanup(log.unlink)
            self.open(f"runs/20261225-00000{n}-cccccc")
            self.wait("document.querySelector('.run-status') && document.querySelector('.run-step')")
            said[n] = self.js("document.querySelector('.run-status').textContent.replace(/\\s+/g, ' ')")
            self.assertNotIn("---", said[n])
            steps = self.js("document.querySelector('#run-timeline').innerText")
            self.assertIn("Stopped" if n in "34" else "Failed", steps)
            self.assertNotIn("Complete", steps)
        for n in "34":                                        # nothing recorded how it ended, or a signal did
            self.assertIn("Run interrupted", said[n])
            self.assertIn("It stopped before it finished, and no error was recorded.", said[n])
            self.assertNotIn("design-system.md", said[n])
        self.assertIn("Couldn't create the job", said["5"])
        self.assertIn("doesn't give a reason", said["5"])
        self.assertIn("Error: no plan came back", said["6"])   # a recorded error is still shown

    def test_a_dialog_opened_straight_after_another_still_answers_its_own_button(self):
        self.open("")
        self.js("""(() => { window.ANSWERS = [];
          formDialog('First', '', 'Go').then((a) => ANSWERS.push(['first', Boolean(a)]));
          document.querySelector('#dialog').close('cancel');                    // its close is reported after the next one has opened
          formDialog('Second', '', 'Remove', {danger: true}).then((a) => ANSWERS.push(['second', Boolean(a)])); })()""")
        self.wait("ANSWERS.length === 1")
        self.assertEqual(self.js("[ANSWERS[0], document.querySelector('#dialog').open, document.querySelector('#dialog-ok').className]"),
                         [["first", False], True, "btn danger"])
        self.click("Remove", "#dialog")
        self.wait("ANSWERS.length === 2")
        self.assertEqual(self.js("ANSWERS[1]"), ["second", True])

    def test_jobs_come_in_sections_in_the_order_the_product_is_built(self):
        jobs = self.runtime / "jobs"
        extra = {"later": {"job_id": "later", "title": "[app/controls] Player controls", "type": "epic", "status": "backlog"}}
        def add(name, job):
            (jobs / f"{name}.json").write_text(json.dumps(job))
            self.addCleanup((jobs / f"{name}.json").unlink, missing_ok=True)
        for name, job in extra.items():
            add(name, job)
        plan = [("tests-failed", 0), ("later", 1), ("approve", 1)]
        epics.save(self.runtime, {"breakdown": None, "epics": [{"id": f"ep-{job}", "name": job, "status": "approved", "layer": layer, "job": job} for job, layer in reversed(plan)]})
        self.addCleanup(epics.store_path(self.runtime).unlink)
        document = prd.document_path(self.runtime.parent)
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text("# Trips\n\n## Pitch\n\nA trip planner\n\nBuilt for: Web\n")
        self.addCleanup(document.unlink)
        # The same product asked for again, by Build project: its plan already has every job, so there is nothing to retry.
        pending_requests.save(self.runtime, "20261225-000002-bbbbbb", {"type": "freestyle", "summary": "A trip planner\n\nBuilt for: Web"})
        self.addCleanup(pending_requests.done, self.runtime, "20261225-000002-bbbbbb")
        self.open("")
        self.wait("[...document.querySelectorAll('.home-section h3')].length === 2")
        self.assertEqual(self.js("[...document.querySelectorAll('.home-section h3')].map((h) => h.innerText)"), [f"Needs you {len(JOBS)}", "Backlog 1"])
        rows = self.js("[...document.querySelectorAll('#job-list [data-swipe-job]')].map((r) => r.dataset.swipeJob)")
        self.assertEqual([rows[0], rows[1], rows[-1]], ["tests-failed", "approve", "later"])
        self.assertEqual(self.js("[...document.querySelectorAll('#job-list .job-title')].at(-1).innerText"), "Player controls")
        self.assertEqual(self.js("document.querySelectorAll('[data-planning-request]').length"), 0)
        self.assertEqual(self.js("document.querySelectorAll('.home-jobs-filters').length"), 0, "the sections say what the filters did")
        self.assertEqual(self.js("document.querySelectorAll('#execution-settings, #yolo-all, #free-all').length"), 0, "Home has no project-wide switches")
        self.open("?filter=needs_you")
        self.wait("document.querySelector('.home-jobs-filters')")   # a link to one of them still has the way back
        self.assertEqual(self.js("document.querySelectorAll('.home-section').length"), 0)
        for n in range(9):
            add(f"later-{n}", {**extra["later"], "job_id": f"later-{n}", "title": f"Later {n}"})
        self.open("")
        self.wait("document.querySelector('[data-show-all=\"job-list\"]') && document.querySelector('.home-jobs-filters')")
        shown = "[...document.querySelectorAll('#job-list [data-swipe-job]')].filter((r) => r.checkVisibility()).length"
        self.assertEqual(self.js(shown), 10)
        self.js("document.querySelector('[data-show-all=\"job-list\"]').click()")
        self.assertEqual(self.js(shown), len(JOBS) + 10)

    def test_a_plan_its_review_sent_back_says_where_it_stopped_what_to_fix_and_how(self):
        fixes = ["Test the snake hitting itself.", "Define the Nokia look."]
        review = {"status": "concerns", "round": 1, "verifier_model": "gpt", "comments": "Good direction; the tests are thin.", "suggested_additions": fixes,
                  "plain_problems": ["Nothing checks the snake hitting itself.", "The Nokia look isn't described."],
                  "risks_identified": ["Self-collision is never checked."], "findings": [{"id": "a", "kind": "technical_deficiency", "summary": "R-3 has no self-collision test, so a broken game passes."}],
                  "recovery": {"attempts": [], "stopped": "budget"}}
        plan = {"summary": "Snake", "acceptance_criteria": [{"requirement_id": "R-1", "text": "The snake moves"}], "tasks": [{"title": "Build it"}, {"title": "Test it"}]}
        self.add_job("sentback", yolo=True, plan=plan, verification=review, clarification_asker="architect",
                     human_clarification_question="Plan couldn't pass review: the Senior Architect still raised concerns.")
        self.open("jobs/sentback")
        self.wait("document.querySelector('.plan-review-stop')")
        said = self.js("document.querySelector('#job-hero').innerText")
        plain = ["Nothing checks the snake hitting itself.", "The Nokia look isn't described."]
        for once in ("Plan needs 2 fixes", "Nothing is built yet. Select Retry and the AI will fix these, then build if the new plan passes.", *plain):
            self.assertEqual(said.count(once), 1, once)
        for gone in ("Plan couldn't pass review", "automatic corrections", "Good direction", *fixes):        # not true, or already said; the notes are folded
            self.assertNotIn(gone, said)
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#job-hero'))"), [])
        self.assertNotIn("Verified", self.js("document.querySelector('#view').innerText"))
        self.js("document.querySelector('.plan-review-stop details').open = true")
        notes = self.js("document.querySelector('.plan-review-stop details').innerText")
        for once in (*fixes, "R-3 has no self-collision test, so a broken game passes."):
            self.assertEqual(notes.count(once), 1, once)
        # the run that ended there says the same, with the same button, and no plan to puzzle over
        shown = self.js("""(async () => { const data = await api('jobs/sentback'), box = document.createElement('div');
          const run = {id: 'r', action: 'answer', title: 'Answer', job: 'sentback', running: false, exit_code: 0, started: 1, ended: 9, progress: {},
            result: {headline: "Plan couldn't pass review (nothing built yet)", details: ['Updated 2 tasks: Build it; Test it', 'Architect review: Good direction; the tests are thin.'], tone: 'warn'}};
          document.querySelector('#view').append(box); box.innerHTML = runStatus(run, null, data);
          return {text: box.innerText, buttons: [...box.querySelectorAll('.status-actions button')].map((b) => b.innerText.trim()), plan: renderRunPlanReviewHtml(run, data)}; })()""")
        for once in ("Plan needs 2 fixes", "Nothing is built yet.", *plain):
            self.assertEqual(shown["text"].count(once), 1, once)
        self.assertNotIn("Job now", shown["text"])
        self.assertEqual((shown["buttons"], shown["plan"]), (["Retry"], ""))
        self.click("Retry", "#job-hero")
        self.assertEqual((self.sent("runs")["action"], self.sent("runs")["params"]["job"]), ("revise", "sentback"))

    def test_a_stopped_run_shows_launch_settings_behind_the_info_button(self):
        self.add_job("sentback", yolo=True, plan={"summary": "Snake", "tasks": [{"title": "Build it"}]}, clarification_asker="architect",
                     verification={"status": "concerns", "round": 1, "suggested_additions": ["Test the snake hitting itself."]},
                     human_clarification_question="Plan couldn't pass review: the Senior Architect still raised concerns.")
        run = self.server.sessions.start("revise", "Revise", [sys.executable, "-c", "import sys; print('Planning'); sys.exit(1)"], self.runtime.parent, dict(os.environ), self.runtime / "logs" / "ui")
        run.job_id = "sentback"
        run.launch_settings = {"yolo": False, "free_only": True}
        self.addCleanup(self.server.sessions.stop_all)
        self.wait(f"(() => {{ refreshState(); return state.runs.some((r) => r.id === '{run.id}' && !r.running && r.job === 'sentback'); }})()")
        self.js(f"location.hash = '#/runs/{run.id}'")
        self.wait("document.querySelector('#next-step .status-actions') && document.querySelector('.run-info .job-settings')")
        look = "document.querySelector('.run-info .job-settings').checkVisibility()"
        self.assertFalse(self.js(look))
        self.assertEqual(self.js("document.querySelector('#run-live').getBoundingClientRect().height"), 0, "and no empty strip while closed")
        self.click("Run info", ".run-stream-head")
        self.assertTrue(self.js(look))
        self.assertIn("At launch · YOLO off · Free AI only on", self.js("document.querySelector('.run-info').innerText"))
        self.assertFalse(self.js("Boolean(document.querySelector('#next-step .run-status-details, #next-step .run-fold'))"), "Run details never move onto the status card")
        self.assertTrue(self.js("Boolean(document.querySelector('.run-info .run-status-details')?.checkVisibility())"), "Run details stay visible inside the info panel after the run ends")
        self.assertEqual(self.js(f"({RULES})(document.querySelector('.run-stream'))"), [])
        self.js("updateRunStatus({...state.runs.find((r) => r.job === 'sentback'), title: 'Again'})")
        self.assertTrue(self.js(look), "a refresh leaves the panel open")
        self.assertEqual(self.js("document.querySelectorAll('.run-info [data-job-yolo], .run-info [data-job-free]').length"), 0)

    def test_every_drop_down_looks_the_same_and_slides_without_a_jump(self):
        """Pages had some twenty kinds: boxed, with +/−, ›, or the browser's triangle; some slid short of their end and jumped."""
        document = prd.document_path(self.runtime.parent)
        self.assertFalse(document.exists())
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text("# Trips: Product requirements\n\n## Pitch\nA Nokia style snake game\n")
        self.addCleanup(document.unlink)
        seen, looks = set(), {}
        for page in ("", "product", "tests", "config/ai", "config/access", "config/fleet", "packages", "git", "delivery", "code-quality", "help", "jobs/review", "jobs/review/changes", "jobs/tests-failed", "jobs/tests-failed/tests", "account"):
            self.open(page if page != "account" else "help")
            if page == "account":
                self.js("document.querySelector('#view').innerHTML = Account.renderMachines([{id: 'a', name: 'Studio', online: true, reachable: true, api_version: 99}], {email: 'a@x.com'})")
            found = self.js("""(async () => {
              const out = [], frame = () => new Promise((r) => requestAnimationFrame(r)), height = (d) => d.getBoundingClientRect().height;
              for (const d of document.querySelectorAll('#view details:not(.more)')) {
                const summary = d.querySelector(':scope > summary'), title = summary.innerText.trim().split('\\n')[0];
                if (!summary.checkVisibility() || d.matches('.home-health-inline, [data-no-animate]')) continue;
                const arrow = getComputedStyle(summary, '::after'), jumps = [], was = d.open;
                for (let i = 0; i < 2; i++) {
                  Disclosure.toggle(d);
                  const slide = d.getAnimations().find((a) => a.effect.getKeyframes()[0].height);
                  if (!slide) continue;
                  const end = parseFloat(slide.effect.getKeyframes().at(-1).height);
                  slide.finish(); await frame(); await frame();
                  if (Math.abs(height(d) - end) > 1) jumps.push(`${d.open ? 'opening' : 'closing'} ends at ${end}, then ${height(d)}`);
                }
                const style = getComputedStyle(d);
                out.push({title, jumps, arrow: arrow.width + arrow.borderRightWidth, look: !summary.className && !summary.children.length ? [getComputedStyle(summary).fontSize, getComputedStyle(summary).color, style.borderLeftWidth].join(' ') : '', same: d.open === was});
              }
              return out; })()""")
            for one in found:
                with self.subTest(page=page, title=one["title"]):
                    seen.add(one["title"])
                    looks.setdefault(one["look"], []).append(one["title"])
                    self.assertEqual((one["jumps"], one["arrow"], one["same"]), ([], "7px2px", True))
        looks.pop("", None)                                    # a card's heading, or a row of a list
        self.assertEqual(len(looks), 1, looks)
        self.assertLessEqual({"Advanced options", "More options", "Add computer"}, seen)

    def test_products_sections_are_one_open_list_in_order_filled_or_not(self):
        document = prd.document_path(self.runtime.parent)
        before = document.read_text() if document.exists() else None
        self.addCleanup(lambda: document.unlink(missing_ok=True) if before is None else document.write_text(before))
        document.parent.mkdir(parents=True, exist_ok=True)
        document.write_text("# Trips: Product requirements\n\n## Pitch\nA Nokia style snake game\n\n## Look and feel\nGreen screen\n")
        self.open("product")
        self.wait("document.querySelector('#sec-pitch.is-filled')")
        cards = self.js("""[...document.querySelectorAll('.prd-sec[id]:not(#sec-architecture, #sec-epics)')].map((c) =>
          [c.id, c.matches('.is-filled'), c.querySelector('[data-prd-body]').checkVisibility(), Boolean(c.parentElement.closest('.card, details'))])""")
        filled = {"pitch", "look"}
        self.assertEqual(cards, [[f"sec-{s['id']}", s["id"] in filled, True, False] for s in prd.SECTIONS], "a card each, open, never inside another")
        said = self.js("document.querySelector('#view').innerText")
        self.assertNotIn("Unfilled", said)
        self.assertEqual(said.count("A Nokia style snake game"), 1, "the pitch is in its own card, not in the overview too")

    def test_what_waits_for_you_has_a_slim_edge_in_its_labels_colour_and_nothing_else_does(self):
        self.add_job("paused-me", **ui_gallery.STATES["paused"]["job"])
        self.add_job("finished", **ui_gallery.STATES["completed"]["job"])
        self.add_job("later", type="epic", status="backlog", plan={}, human_clarification_question="", clarification_asker="")
        self.open("")
        marks = self.js("""Object.fromEntries([...document.querySelectorAll('#job-list a.job-summary-row')].filter((a) => a.closest('.home-job-main')).map((a) => {
          const row = a.closest('.home-job-main'), edge = getComputedStyle(row).boxShadow, pill = a.querySelector('.job-mobile-info .pill, .col-status .pill, .job-mobile-info > *');
          return [decodeURIComponent(a.hash.split('/').at(-1)), edge === 'none' ? '' : edge.match(/rgba?\\([^)]*\\)/)[0] === getComputedStyle(pill).color ? 'as label' : edge + ' vs ' + getComputedStyle(pill).color]; }))""")
        self.assertEqual({k: marks.get(k) for k in ("approve", "question", "tests-failed", "review")}, dict.fromkeys(("approve", "question", "tests-failed", "review"), "as label"), marks)
        self.assertEqual({k: v for k, v in marks.items() if k in ("paused-me", "finished", "later") and v}, {}, "paused by you, done, or nobody's turn yet")
        widths = self.js("[...document.querySelectorAll('.home-job-main:has(> .needs-you)')].map((r) => getComputedStyle(r).boxShadow.includes('3px 0px 0px 0px inset') && getComputedStyle(r).animationName === 'none')")
        self.assertTrue(widths and all(widths), "an edge, and nothing that moves")
        cards = self.js("""(() => { const pc = (o) => ({id: "a", name: "Studio", online: true, reachable: true, api_version: 99, last_seen: Date.now() / 1000, connection: {state: "connected"}, ...o});
          return [pc({}), pc({reachable: false, connection: {state: "failed"}}), pc({online: false, reachable: false})].map((m) => Account.renderMachines([m], {email: "a@x.com"}).includes("needs-you")); })()""")
        self.assertEqual(cards, [False, True, False], "a computer that needs setting right, not one that is off")

    def test_connecting_a_computer_starts_with_installing_and_keeps_the_two_ways_apart(self):
        self.open("help")
        self.js("document.querySelector('#view').innerHTML = Account.renderMachines([], {email: 'a@x.com'})")
        ways = self.js("""[...document.querySelectorAll('.account-method')].map((w) => [w.querySelector('h2').innerText, w.checkVisibility(),
          [...w.querySelectorAll('code')].map((c) => c.innerText).filter((t) => t.startsWith('orchestrator') || t.startsWith('curl')).length, parseFloat(getComputedStyle(w).borderTopWidth) > 0])""")
        self.assertEqual(ways, [["Install Orchestrator on a Mac", True, 1, False], ["Connect a Mac that already has Orchestrator", True, 2, True]])
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
        # Where the screen sends an owner to share a computer is where it is done.
        self.open("config/access")
        self.assertEqual(self.js("document.querySelector('h1').innerText"), "Access & permissions")
        self.assertTrue(self.js("[...document.querySelectorAll('#view .btn')].some((b) => b.innerText === 'Add email')"))

    def test_the_profile_button_stays_in_the_top_bar_on_every_computer_screen(self):
        self.open("help")
        # The page is shared with the other tests: back to a signed-in project afterwards.
        self.addCleanup(self.js, "stopAccountPoll(); window.cpApi = window.realCpApi; endSigningIn(); document.querySelector('.app').classList.remove('session-locked'); route()")
        self.js("""(() => { window.realCpApi = window.cpApi; window.cpApi = async (path) => path === 'machines' ? {machines: [], invitations: []} : path === 'pair/preview' ? {name: 'Studio', os: 'macOS'}
          : {snapshot: {machine_id: 'a', machine_name: 'Studio', projects: [], recent_jobs: []}}; })()""")
        def bar():
            return self.js("""(() => { const buttons = [...document.querySelectorAll('.account-profile-trigger')].filter((b) => b.checkVisibility());
              const box = (el) => el.getBoundingClientRect(), bar = box(document.querySelector('.account-bar')), b = box(buttons[0]), brand = box(document.querySelector('.account-bar-brand'));
              return {count: buttons.length, inBar: Boolean(buttons[0].closest('.account-bar')), atTop: bar.top === 0 && b.bottom <= bar.bottom, right: bar.right - b.right,
                middle: Math.abs(brand.left + brand.width / 2 - innerWidth / 2) <= 1, level: Math.abs((b.top + b.bottom) - (brand.top + brand.bottom)) <= 2}; })()""")
        title = "document.querySelector('.account-card h1, .account-card h2')?.innerText"
        for name, show, heading in (("computers", "openAccount({list: true})", "Connect a computer"), ("snapshot", "showSnapshotScreen('a')", "Studio"),
                                    ("pairing", "showPairScreen('ABCD2345')", "Connect this Mac?")):
            with self.subTest(name):
                self.js(show)
                self.wait(f"{title} === {json.dumps(heading)}")
                where = bar()
                self.assertEqual(where, {"count": 1, "inBar": True, "atTop": True, "right": 16, "middle": True, "level": True})
                # The menu opens on screen, and works from here too.
                self.js("document.querySelector('.account-bar .account-profile-trigger').click()")
                menu = self.js("(() => { const m = document.querySelector('.account-bar .account-profile-menu').getBoundingClientRect(); return m.width > 0 && m.left >= 0 && m.right <= innerWidth; })()")
                self.assertTrue(menu)
                self.js("document.querySelector('.account-bar [data-account-action=open-settings]').click()")
                self.wait(f"{title} === 'Account settings'")
                self.assertEqual(bar(), where)

    def test_missing_source_on_phone_keeps_reason_and_actions_together(self):
        self.add_job("missing-source", status="human-needed", human_clarification_question=None, clarification_asker=None,
                     stopped_for_resource=True, plan={"tasks": [{"title": "Coverage", "resources": ["N-1"]}]},
                     required_resources=[{"id": "N-1", "kind": "folder", "name": "Game source and test tools",
                                          "why": "Coverage needs the game files in " + "nested/" * 16 + "package.json."}])
        self.open("jobs/missing-source")
        self.wait("document.querySelector('#job-hero [data-resource-add]')")
        card = self.js("""(() => {
          const hero = document.querySelector('#job-hero'), row = hero.querySelector('[data-resource]');
          return {text: hero.innerText, count: hero.querySelectorAll('[data-resource-add]').length,
                  fits: row.scrollWidth <= row.clientWidth && row.getBoundingClientRect().right <= innerWidth};
        })()""")
        self.assertIn("package.json", card["text"])
        self.assertIn("Find alternative", card["text"])
        self.assertNotIn("Previous work is saved", card["text"])
        self.assertEqual(card["count"], 1)
        self.assertTrue(card["fits"])

    def test_a_plan_lists_the_test_details_left_to_the_builder(self):
        self.add_job("details", status="planned", approved=False, human_clarification_question=None, clarification_asker=None, verification_required=True,
                     verification={"status": "approved", "reviewed_as": "concerns", "comments": "Right plan.", "builder_notes": ["TC-2 needs a manual clock."],
                                   "plain_problems": ["The snake could move by itself during a test."]})
        self.open("jobs/details")
        fold = "[...document.querySelectorAll('#plan-section details.fold')].find((d) => d.innerText.includes('Details for the builder'))"
        self.wait(f"Boolean({fold})")
        self.js(f"{fold}.querySelector('summary').click()")
        self.wait(f"{fold}.innerText.includes('The snake could move by itself during a test.')")
        self.assertNotIn("TC-2 needs", self.js(f"{fold}.innerText"), "in plain words when there are any")
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#plan-section'))"), [])

    def test_success_metrics_show_mixpanels_numbers_or_take_them_by_hand(self):
        from orchestrator import features, metric_readings
        login, now = {"username": "orc", "secret": "s", "project": "12"}, time.time()
        settings = self.runtime / "config" / "settings.json"
        settings.parent.mkdir(exist_ok=True)
        before = settings.read_text() if settings.exists() else None
        self.addCleanup(lambda: settings.write_text(before) if before is not None else settings.unlink(missing_ok=True))
        self.addCleanup((self.runtime / "features.json").unlink, missing_ok=True)

        def metric(name, event, direction, target, value=None, **reading):
            kpi = {"id": event, "name": name, "event": event, "unit": "%", "direction": direction, "target": target, "measurements": [],
                   **({"role": "guardrail"} if direction == "down" else {}), **({"report": "456"} if value is not None else {})}
            if value is not None:
                kpi["measurements"] = [{"t": now, "value": value, "note": "", "decision": "", "source": "mixpanel"}]
            return {**kpi, "reading": {"at": now - 7200, "basis": metric_readings._basis(kpi, login), "events": 0, **reading}}
        kpis = [metric("Games finished", "game_over", "up", 60, 42, events=128), metric("Crashes", "app_crash", "down", 2, 1, events=3),
                metric("Quits in 5 seconds", "early_quit", "down", 10), metric("Slow starts", "slow_start", "down", 5, 9, at=now - 60, error="That report has no number yet.")]
        features.save(self.runtime, [{"id": "snake", "name": "Snake", "status": "planned", "kpis": kpis}])
        page = "document.querySelector('#view')"
        row = lambda name: f"[...document.querySelectorAll('.kpi-row')].find((r) => r.innerText.includes({json.dumps(name)}))"

        settings.write_text(json.dumps({**json.loads(before or "{}"), "analytics_provider": "mixpanel", "analytics_key": "T", "integrations": {"mixpanel": login}}))
        self.open("measure")
        self.wait("Boolean(document.querySelector('#success-primary-metric'))")
        primary = self.js("document.querySelector('#success-primary-metric').innerText")
        for said in ("Games finished", "42 %", "Target ≥60 %", "128 events in 7 days · Updated 2h ago", "Plan an improvement"):
            self.assertIn(said, primary)
        self.assertEqual(self.js(f"{row('Crashes')}.querySelector('.delivery-dot').dataset.state"), "ready")
        self.assertIn("No events in 7 days", self.js(f"{row('Quits')}.innerText"))
        self.assertIn("Choose report", self.js(f"{row('Quits')}.innerText"))
        self.assertIn("That report has no number yet.", self.js(f"{row('Slow')}.innerText"))
        self.assertNotIn("Log result", self.js(f"{page}.innerText"), "Mixpanel's number isn't typed over")
        self.assertEqual(self.js(f"({RULES})({page})"), [])
        self.assertEqual(self.js("document.documentElement.scrollWidth <= innerWidth"), True)

        settings.write_text(before or "{}")   # no Mixpanel: a result is typed in
        self.open("help")
        self.open("measure")
        self.wait("Boolean(document.querySelector('#success-primary-metric [data-kpi=log]'))")
        self.assertNotIn("events in", self.js(f"{page}.innerText"))
        self.js("document.querySelector('#success-primary-metric [data-kpi=log]').click()")
        self.wait("Boolean(document.querySelector('#dialog-body [name=value]'))")
        self.js("(() => { document.querySelector('#dialog-body [name=value]').value = '66'; document.querySelector('#dialog-ok').click(); })()")
        self.assertEqual(self.sent("features/snake/kpis"), {"op": "measure", "kpi": "game_over", "value": "66", "decision": "", "note": ""})

    def test_a_question_that_stops_the_job_says_paused_everywhere(self):
        self.open("")
        self.js("refreshState()")
        self.add_job("stops", title="Pick a provider", status="human-needed", human_clarification_question="Which provider?", clarification_asker="planner")
        self.js("refreshState()")
        self.wait("document.querySelector('#messages')?.innerText.includes('Paused: needs answer')")   # it arrived while the app was open
        self.wait("[...document.querySelectorAll('.home-job-main')].some((r) => r.innerText.includes('Pick a provider') && r.innerText.includes('Paused: needs answer'))")
        self.assertNotIn("Question for you", self.js("document.body.innerText"))
        self.open("jobs/stops")
        self.wait("document.querySelector('#job-hero .status-title')?.textContent.trim() === 'Paused: needs answer'")
        self.assertNotRegex(self.js("document.body.innerText"), r"Question for you|[Bb]locking")

    def add_job(self, name: str, **job: Any) -> None:
        path = self.runtime / "jobs" / f"{name}.json"
        path.write_text(json.dumps({"job_id": name, **ui_gallery.STATES["question"]["job"], **job}))
        self.addCleanup(path.unlink, missing_ok=True)

    def asked(self, question: str) -> dict[str, Any]:
        """The open job page's question: how often it is said, what answers it, and where."""
        return self.js(f"""(() => {{ const view = document.querySelector('#view'), card = document.querySelector('#job-hero'), shown = (b) => b.getClientRects().length;
          return {{ times: view.innerText.split({json.dumps(question)}).length - 1, boxes: view.querySelectorAll('textarea[name=answer]').length,
            inCard: Boolean(card.querySelector('#clarify')), buttons: [...card.querySelectorAll('#clarify button')].filter(shown).map((b) => b.innerText.trim()),
            answers: [...view.querySelectorAll('[data-action=answer]')].filter(shown).length, wrong: ({RULES})(view) }}; }})()""")

    def test_a_question_is_asked_once_and_answered_in_one_place(self):
        question = "Should the timer reset on rematch?"
        self.add_job("ask", status="human-needed", human_clarification_question=question, clarification_asker="planner",
                     clarification_history=[{"question": "Which colours?", "answer": "Green", "asker": "planner"}])
        self.open("jobs/ask")
        self.assertEqual(self.asked(question), {"times": 1, "boxes": 1, "inCard": True, "buttons": ["Let AI decide", "Send answer"], "answers": 0, "wrong": []})
        self.assertIn("1 earlier question", self.js("document.querySelector('.job-section-link[href$=history]').innerText"))
        self.open("jobs/ask/history")
        self.assertEqual(self.js("document.querySelector('#clarify-history h2').innerText"), "Earlier questions 1")
        self.assertTrue(self.js("document.querySelector('#page-sub').hidden"), "History page omits the job title subline")
        beside_title = self.js("""(() => {
          const h = document.querySelector('#clarify-history h2').getBoundingClientRect();
          const b = document.querySelector('#clarify-history .clarify-export-more summary').getBoundingClientRect();
          return b.left >= h.right && b.left - h.right <= 20 && Math.abs(b.top + b.height / 2 - (h.top + h.height / 2)) <= 8;
        })()""")
        self.assertTrue(beside_title, "Download button sits immediately to the right of the Earlier questions title")
        self.assertFalse(self.js("document.querySelector('#clarify-history details').open"), "what is settled is folded")
        self.open("jobs/ask")
        self.click("Send answer")
        self.assertEqual(self.js("SENT.filter(([path]) => path === 'runs').length"), 0, "an empty answer isn't one")
        self.js("document.querySelector('#clarify-reply textarea').value = 'Yes, reset it'")
        self.click("Send answer")
        self.assertEqual(self.sent("runs")["params"], {"job": "ask", "answer": "Yes, reset it"})
        self.open("jobs/ask")
        self.click("Let AI decide")
        self.assertEqual(self.sent("runs")["params"]["answer"], "Start now with your best assumptions.")

    def test_what_the_quality_gate_stopped_is_kept_or_undone_with_one_tap(self):
        def stopped(title: str, file: str) -> dict[str, Any]:
            gate = {"findings": [{"id": "F1", "title": title, "files": [file]}], "blocking": ["F1"]}
            return {"status": "human-needed", "clarification_asker": "quality_gate", "quality_gate": gate, "human_clarification_question": quality_gate.hold_question(gate)}
        self.add_job("code", **stopped("A test was deleted", "tests/test_a.py"), completed_tasks=[0, 1, 2])
        self.open("jobs/code")
        self.js("refreshState().then(() => refreshState())")
        self.assertNotIn("#/jobs/code", self.js("[...refreshState._shownQuestionNotices.values()]"), "the page asks it: no notice over it")
        said = self.asked("A test was deleted (tests/test_a.py)")
        self.assertEqual((said["times"], said["buttons"], said["wrong"]), (1, ["Undo it", "Keep it"], []))
        self.assertNotIn("Reply with why", self.js("document.querySelector('#view').innerText"))
        self.click("Undo it")
        self.assertTrue(quality_gate.rejects(self.sent("runs")["params"]["answer"]))
        self.open("jobs/code")
        self.js("document.querySelector('#clarify-reply textarea').value = 'It tested removed code.'")
        self.click("Keep it")
        answer = self.sent("runs")["params"]["answer"]
        self.assertIn("It tested removed code.", answer)
        self.assertFalse(quality_gate.rejects(answer))
        # The project's settings aren't code: re-planning can't undo them, so it isn't offered.
        self.add_job("settings", **stopped("The test settings changed during the job: test command was none, now make test", ".orchestrator/project.json"))
        self.open("jobs/settings")
        said = self.asked("test command was none, now make test")
        self.assertEqual((said["times"], said["buttons"]), (1, ["Keep it"]))
        self.assertNotIn("project.json", self.js("document.querySelector('#clarify').innerText"))

    def test_a_run_that_stopped_early_is_one_plain_line_that_fits_the_phone(self):
        """Reported: a box in the status card held a command with paths too long to wrap, and made the page wider than the phone."""
        from orchestrator import job_runs
        command = "Command '/Library/Frameworks/Python.framework/Versions/3.13/bin/python3 /Users/someone/Projects/orchestrator/.worktrees/web-ui/orchestrator/scripts/worker_r"
        now = time.time()
        self.add_job("early", status="human-needed", human_clarification_question=None, clarification_asker=None, updated_at="2026-01-05T10:00:00", completed_tasks=[0],
                     last_error=f"{command}un.py' returned non-zero exit status 2.", plan={"summary": "Snake", "tasks": [{"title": "Game", "likely_files": ["index.html"]}]})
        kept = job_runs.record(self.runtime, {"id": "early-run", "action": "answer", "job": "early", "exit_code": 1, "started": now - 60, "ended": now,
                                              "result": {"tone": "bad", "headline": f"CRITICAL ERROR during execution: {command}"}})
        assert kept
        self.addCleanup(kept.unlink, missing_ok=True)
        self.open("jobs/early")
        said = self.js("document.querySelector('#job-hero').innerText")
        self.assertIn("The last run stopped early.", said)
        self.assertNotRegex(said, r"/Library|worker_r|exit status")
        self.assertEqual(said.lower().count("a command it ran failed"), 1)
        self.assertEqual(self.js("document.querySelector('.hero-last-run a').getAttribute('href')"), "#/runs/early-run")
        self.assertEqual(self.js("document.querySelectorAll('#job-hero .notice').length"), 0)
        self.assertLessEqual(self.js("document.documentElement.scrollWidth"), PHONE, "wider than the phone")
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])
        plain = lambda text: self.js(f"withoutCommands({json.dumps(text)})")  # noqa: E731
        self.assertEqual(plain("Failed: Command '['git', 'x']' returned non-zero exit status 1.. Run a fix."), "Failed: a command it ran failed. Run a fix.")
        self.assertEqual(plain("Command 'npm test' timed out after 60 seconds"), "A command it ran failed.")
        self.assertEqual(plain("Command palette is missing. Add it."), "Command palette is missing. Add it.")

    def test_a_job_waiting_for_an_ai_says_until_when_with_two_ways_on(self):
        from orchestrator import blockers
        error = ("The review couldn't run. No model could answer (tried: pool). Last error: 400 Bad Request: Model version x is deactivated "
                 "Not asked: OpenCode is out of usage (8 models); its limit resets at 11:59 PM.")
        blocker = blockers.detect(error)
        assert blocker
        self.add_job("waits", status="human-needed", human_clarification_question=None, clarification_asker=None, completed_tasks=[0], free_only=True,
                     allowed_models=["opencode/deepseek-v4.1-flash-free"], last_error=error, blocker={**blocker, "detected_at": time.time()},
                     plan={"summary": "Snake", "tasks": [{"title": "Game", "likely_files": ["index.html"]}]})
        with patch("orchestrator.opencode_providers.has_available_route", return_value=False):
            self.open("jobs/waits")
            said = self.js("document.querySelector('#job-hero').innerText")
        self.assertIn("Waiting for an AI", said)
        self.assertIn("Your free AI models are out of usage.", said)
        self.assertIn("Connect more, or turn off Free AI only in this job's settings.", said)
        manage = "[...document.querySelectorAll('%s a.btn')].filter((a) => a.textContent === 'Manage AI models').map((a) => a.getAttribute('href'))"
        self.assertEqual(self.js(manage % "#job-hero"), ["#/config/ai"], "a link to the page, not a dialog")
        self.assertRegex(said, r"carries on by itself around (?:\w{3},? )?\d+:59")
        self.assertNotIn("Bad Request", said)
        self.assertEqual(self.js("[...document.querySelectorAll('#job-hero .btn')].filter((b) => b.innerText.trim() && b.checkVisibility()).map((b) => b.innerText + (b.matches('.primary') ? '*' : ''))"),
                         ["Resume", "Manage AI models*"], "two ways on, neither of them folded away")
        self.assertNotIn("Other recovery options", said)
        from orchestrator import job_runs
        now = time.time()
        for n, name in enumerate(("waits-old", "waits-new")):
            kept = job_runs.record(self.runtime, {"id": name, "action": "resume", "job": "waits", "exit_code": 1, "started": now - 90 + n * 40, "ended": now - 60 + n * 40, "error_summary": error})
            assert kept
            self.addCleanup(kept.unlink, missing_ok=True)
        with patch("orchestrator.opencode_providers.has_available_route", return_value=False):
            for name in ("waits-old", "waits-new"):
                with self.subTest(name):
                    self.open(f"runs/{name}")
                    said = self.js("document.querySelector('#view').innerText")
                    self.assertIn("Waiting for an AI" if name == "waits-old" else "Your free AI models are out of usage. Connect more, or turn off Free AI only in this job's settings.", said)
                    self.assertNotIn("How to resolve", said)
                    self.assertNotRegex(said, "won't take more|Resolve requirements|Set up|taken over")
                    self.assertEqual(self.js(manage % "#view"), ["#/config/ai"])
                    self.assertEqual("older run" in said, name == "waits-old")
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])

    def test_the_ai_tools_have_one_word_for_ready_and_their_statuses_line_up(self):
        self.open("config/ai")
        tool = lambda i, name, cost, ready=True, **more: {"id": i, "name": name, "cost_label": cost, "what": "", "sign_in": "", "link": "https://example.com", "installed": True, "ready": ready, **more}  # noqa: E731
        link = lambda i, name, **more: {"id": i, "name": name, "connected": False, "auth_type": "api_key", **more}  # noqa: E731
        ai = {"any_ready": True, "plugins": [], "providers": [
                  tool("ollama", "Ollama", "Free"), tool("opencode", "OpenCode", "Free"), tool("pool", "Poolside", "Free"), tool("gemini-agy", "Antigravity CLI (Google)", "Free, with limits"),
                  tool("claude", "Claude Code (Anthropic)", "Subscription or pay as you go", False), tool("gemini", "Gemini CLI (Google)", "Pay as you go", False, key_only=True, deprecated=True, deprecation="Old")],
              "opencode_providers": [
                  link("opencode-zen", "OpenCode Zen", connected=True, ready=True, verified_free=True, out_of_usage=True, hold_reason="out of usage until Tue 12:03 AM"),
                  link("github-copilot", "GitHub Copilot", connected=True, ready=True), link("openrouter", "OpenRouter", verified_free=True, auth_type="oauth_pkce"),
                  link("groq", "Groq"), link("google", "Google Gemini")],
              "models": {"ollama": [{"id": "a", "free": True}], "pool": [{"id": "pool", "free": True, "usable": False}],
                         "opencode": [{"id": "z", "connection": "opencode-zen", "free": True}]}}
        self.js(f"document.querySelector('#view').innerHTML = ConfigurationPages.render('ai', {{ai: {json.dumps(ai)}, viewer: {{role: 'owner'}}, free_only: true}}).html")
        rows = self.js("""[...document.querySelectorAll('.ai-provider-group :is(.ai-tool, .ai-connection)')].map((row) => {
          const end = row.querySelector(':scope > summary > .pill, :scope > .pill, :scope > .btn'), line = (row.querySelector('summary') || row).getBoundingClientRect(), box = end.getBoundingClientRect();
          return [row.querySelector('.ai-tool-name').innerText, end.innerText.trim(), Math.round(box.right), Math.abs(box.top + box.height / 2 - line.top - line.height / 2) < 2]; })""")
        self.assertEqual({name: said for name, said, *_ in rows}, {
            "Ollama": "Ready", "OpenCode": "Ready", "Poolside": "Ready", "Antigravity CLI (Google)": "Ready", "OpenCode Zen": "Limit reached", "GitHub Copilot": "Ready",
            "Claude Code (Anthropic)": "Needs sign-in", "Gemini CLI (Google)": "Needs API key", "OpenRouter": "Connect", "Google Gemini": "Connect"})
        self.assertEqual(len({right for *_, right, _ in rows}), 1, rows)
        self.assertTrue(all(centred for *_, centred in rows), "beside the arrow, which is at the row's middle")
        self.assertEqual(self.js("[...document.querySelectorAll('.ai-provider-group .pill')].filter((p) => p.innerText === 'Ready').every((p) => p.matches('.done'))"), True)
        self.assertEqual(self.js("[...document.querySelectorAll('#ai-installed .card > .card-h')].map((h) => h.innerText)"), ["Local models", "AI tools", "Providers via OpenCode"])
        self.assertLessEqual(self.js("document.documentElement.scrollWidth"), PHONE)
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])

    def draw_ai_tools(self):
        tool = lambda i, name, cost, ready=False, **more: {"id": i, "name": name, "cli": i, "cost_label": cost, "what": f"What {name} costs.", "sign_in": "", "link": "https://example.com", "installed": True, "ready": ready, "yolo_supported": True, **more}  # noqa: E731
        ai = {"any_ready": True, "plugins": [], "providers": [
                  tool("claude", "Claude Code (Anthropic)", "Subscription or pay as you go", can_connect=True, key="anthropic_api_key"),
                  tool("codex", "Codex (OpenAI)", "Subscription or pay as you go", can_connect=True, key="openai_api_key"),
                  tool("pool", "Poolside", "Free", ready=True), tool("muse", "Muse Code (Meta)", "Pay as you go", key="meta_api_key")],
              "opencode_providers": [], "models": {i: [{"id": f"{i}-{n}"} for n in range(11)] for i in ("claude", "pool")}}
        keys = [{"id": f"{k}_api_key", "label": k, "saved": k == "openai"} for k in ("anthropic", "openai", "meta")]
        self.wait("document.querySelector('.configuration-page')")  # under load the page can still be drawing when open() returns
        self.js(f"document.querySelector('.configuration-page').outerHTML = ConfigurationPages.render('ai', {{ai: {json.dumps(ai)}, keys: {json.dumps(keys)}, viewer: {{role: 'owner'}}}}).html")

    def test_an_opened_ai_tool_says_what_it_is_as_facts_with_the_way_in_last(self):
        self.open("config/ai")
        self.draw_ai_tools()
        self.js("document.querySelectorAll('.ai-tool').forEach((d) => { d.open = true; })")
        said = self.js("""Object.fromEntries([...document.querySelectorAll('.ai-tool')].map((row) => [row.dataset.provider, {
          facts: Object.fromEntries([...row.querySelectorAll('.ai-facts > div')].map((d) => [d.children[0].innerText, d.children[1].innerText.split('\\n')[0]])),
          buttons: [...row.querySelectorAll('.ai-tool-details > .stack .row > .btn:not(.danger[data-ai-uninstall])')].map((b) => b.innerText + (b.matches('.primary') ? '*' : '')),
          folds: [...row.querySelectorAll('.ai-tool-details > .stack > .fold > summary')].map((f) => f.innerText.trim())}]))""")
        self.assertEqual(said["claude"], {"facts": {"Cost": "Subscription or pay as you go", "Models": "11", "API key": "Not set", "Help": "Official instructions ↗"},
                                          "buttons": ["API key", "Sign in*"], "folds": ["Supported models", "Advanced settings"]})
        self.assertEqual(said["codex"]["buttons"], ["Clear key", "Replace key", "Sign in*"])
        self.assertEqual(said["muse"]["buttons"], ["Add API key*"], "the only way in is the main one")
        self.assertEqual(said["pool"]["buttons"], [], "nothing to do")
        # Lines part one tool from the next, so none is drawn inside a tool.
        lines = self.js("""[...document.querySelectorAll('.ai-tool-details, .ai-tool-details > *, .ai-facts > div, .ai-tool-details > .stack > *')]
          .filter((el) => { const s = getComputedStyle(el); return parseFloat(s.borderTopWidth) || parseFloat(s.borderBottomWidth); }).map((el) => el.className)""")
        self.assertEqual(lines, [])
        self.assertLessEqual(self.js("document.documentElement.scrollWidth"), PHONE)
        self.assertEqual(self.js(f"({RULES})(document.querySelector('#view'))"), [])

    def tap(self, target: str) -> None:
        self.js(f"document.querySelector({json.dumps(target)}).scrollIntoView({{block: 'center'}})")
        x, y = self.js(f"(() => {{ const b = document.querySelector({json.dumps(target)}).getBoundingClientRect(); return [b.x + b.width / 2, b.y + b.height / 2]; }})()")
        self.chrome.call("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]}, session=True)
        time.sleep(0.05)
        self.chrome.call("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []}, session=True)

    def test_signing_in_to_an_ai_tool_is_one_dialog_that_stays_until_closed(self):
        """Reported: Connect "brought up more than one modal and acted wonky". Closing a dialog tapped what was under it, and its late refresh closed the next one."""
        self.open("config/ai")
        self.draw_ai_tools()
        self.chrome.call("Emulation.setTouchEmulationEnabled", {"enabled": True}, session=True)
        self.addCleanup(self.chrome.call, "Emulation.setTouchEmulationEnabled", {"enabled": False}, session=True)
        self.js("""(() => {
          document.querySelectorAll('.ai-tool').forEach((d) => { d.open = true; });
          window.TITLES = []; window.STOPPED = []; window.CLICKED = [];
          const dialog = document.querySelector('#dialog'), show = dialog.showModal;
          dialog.showModal = function () { TITLES.push(document.querySelector('#dialog-title').textContent); show.call(this); };
          document.querySelector('#view').addEventListener('click', (e) => CLICKED.push(e.target.innerText));
          window.__fetch = window.fetch; let n = 0;
          const json = (x) => new Response(JSON.stringify(x), { status: 200, headers: { 'Content-Type': 'application/json' } });
          window.fetch = async (url, options = {}) => {
            const path = String(url).split('/api/')[1] || '';
            if (path === 'runs' && options.method === 'POST') return json({ run: { id: `sign-in-${++n}` } });
            if (/^runs\\/sign-in-.*output/.test(path)) { await new Promise((r) => setTimeout(r, 100)); return json({ offset: 1, finished: false,
              data: btoa('@@ORCHESTRATOR_CONNECT@@{"step":"sign_in","detail":"Approve"}\\nhttps://claude.ai/x\\n') }); }
            if (/^runs\\/sign-in-.*stop/.test(path)) { STOPPED.push(path.split('/')[1]); return json({}); }
            const answer = await __fetch(url, options);
            if (/^state/.test(path)) await new Promise((r) => setTimeout(r, 700));
            return answer;
          };
        })()""")
        self.addCleanup(self.js, "window.fetch = window.__fetch; delete document.querySelector('#dialog').showModal; document.querySelector('#dialog').close('cancel')")
        self.tap("[data-ai-connect=claude]")
        self.wait("document.querySelector('#dialog-ok').checkVisibility() && document.querySelector('#dialog-ok').innerText === 'Open sign-in page'")
        self.assertTrue(self.js("document.querySelector('#connect-steps').hidden"), "already installed: no checklist flashes by")
        self.tap("#dialog-close")
        self.wait("!document.querySelector('#dialog').open")
        time.sleep(0.3)
        self.assertEqual(self.js("CLICKED"), ["Sign in"], "closing taps nothing on the page")
        self.tap("[data-ai-connect=codex]")
        time.sleep(1.5)
        self.assertEqual(self.js("[TITLES, STOPPED, document.querySelector('#dialog').open]"),
                         [["Sign in to Claude Code (Anthropic)", "Sign in to Codex (OpenAI)"], ["sign-in-1"], True])

    def test_the_dialogs_that_connect_an_ai_keep_their_buttons_in_the_footer(self):
        """Reported: "The button just kinda floating and the x close button gets some highlight automatically"."""
        self.open("config/ai")
        self.addCleanup(self.js, "document.querySelector('#dialog').close('cancel')")
        self.js("""window.__real = window.fetch; window.fetch = async (url, options = {}) => {
          const path = String(url).split('/api/')[1] || '', json = (x) => new Response(JSON.stringify(x), { status: 200, headers: { 'Content-Type': 'application/json' } });
          if (path === 'runs' && options.method === 'POST') return json({ run: { id: 'sign-in' } });
          if (path.startsWith('runs/sign-in/output')) { await new Promise((r) => setTimeout(r, 100)); return json({ offset: 1, finished: false,
            data: btoa('@@ORCHESTRATOR_CONNECT@@{"step":"sign_in","detail":"Waiting for you to approve it"}\\nhttps://claude.ai/x\\n') }); }
          if (path.startsWith('runs/sign-in')) return json({});
          return __real(url, options); }""")
        self.addCleanup(self.js, "window.fetch = window.__real")
        provider = lambda i, name: json.dumps({"id": i, "name": name, "key_url": "https://example.com", "connected": False})  # noqa: E731
        connect = lambda i, name: f"void openOpenCodeConnectModal({{ provider: '{i}', providers: [{provider(i, name)}] }})"  # noqa: E731
        shown = lambda: self.js("[...document.querySelectorAll('#dialog .btn')].filter((b) => b.checkVisibility()).map((b) => (b.closest('.dialog-actions') ? '' : 'floating ') + b.innerText + (b.matches('.primary') ? '*' : ''))")  # noqa: E731
        tool = "void ToolConnect.open('claude', 'Claude', { api, formDialog, installed: true })"
        for name, opens, buttons in (("openrouter", connect("openrouter", "OpenRouter"), ["Use API key", "OAuth*"]),
                                     ("google", connect("google", "Google Gemini"), ["Connect*"]),
                                     ("copilot", connect("github-copilot", "GitHub Copilot"), ["Get code*"]), ("claude", tool, ["Copy link", "Open sign-in page*"])):
            with self.subTest(name):
                self.js(opens)
                self.wait("document.querySelector('#dialog').open && document.querySelector('#dialog-ok').checkVisibility()")
                self.assertEqual(shown(), buttons)
                self.assertNotEqual(self.js("document.activeElement.id"), "dialog-close", "nothing lights the ✕ up")
                self.assertEqual(self.js(f"({RULES})(document.querySelector('#dialog'))"), [])
                if name == "openrouter":
                    self.js("document.querySelector('#dialog-alt').click()")
                    self.assertEqual((shown(), self.js("document.activeElement.id")), (["Use OAuth", "Connect*"], "oc-api-key"))
                    self.js("document.querySelector('#dialog-ok').click()")
                    self.assertIn("Paste an API key first.", self.js("document.querySelector('#dialog-body').innerText"))
                    self.assertTrue(self.js("document.querySelector('#dialog').open"))
                if name == "claude":
                    self.js("window.OPENED = []; window.open = (url) => OPENED.push(url); document.querySelector('#dialog-ok').click()")
                    self.assertGreaterEqual(self.js("document.querySelector('#connect-code').offsetHeight"), 36, "a field like any other")
                    self.assertEqual((self.js("OPENED"), shown()), (["https://claude.ai/x"], ["Open again", "Submit*"]))
                self.js("document.querySelector('#dialog').close('cancel')")
        self.js("void formDialog('Another', '<p>Hello</p>', 'Save')")
        self.assertEqual(shown(), ["Cancel", "Save*"], "the next dialog has its own buttons back")

    def test_a_copied_report_says_the_question_and_never_another_runs_log(self):
        self.add_job("copied", status="human-needed", human_clarification_question="Keep the new ESLint settings?", clarification_asker="quality_gate",
                     clarification_run_id="run-elsewhere", last_error="Stopped by the quality gate")
        self.open("jobs/copied")
        self.js("Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { write: async ([item]) => { window.COPIED = await (await item.getType('text/plain')).text(); } } })")
        self.addCleanup(self.js, "delete navigator.clipboard")
        self.js("document.querySelector('#copy-job-failure-log').click()")
        self.wait("window.COPIED")
        copied = self.js("window.COPIED")
        self.assertIn("Question:\nKeep the new ESLint settings?", copied)
        self.assertNotIn("needs an answer to continue", copied)
        self.assertNotIn("Latest run log", copied)
        self.js("window.COPIED = ''; document.querySelector('[data-job-report=markdown]').click()")
        self.wait("window.COPIED")
        self.assertIn("## Question\n\nKeep the new ESLint settings?", self.js("window.COPIED"))
        self.wait("!document.querySelector('.hero-copy-log-btn').getAttribute('aria-busy')")
        self.js("window.COPIED = ''; document.querySelector('[data-job-report=summary]').click()")
        self.wait("window.COPIED")
        self.assertNotIn("log", self.js("window.COPIED").lower())
        self.assertEqual(self.js("['.topbar', '.job-phases'].map((q) => getComputedStyle(document.querySelector(q)).marginBottom)"), ["24px", "24px"], "one gap at the top of every page")
        runs = "[{id: 'new', status: 'succeeded'}, {id: 'side', side: true}, {id: 'task', run_type: 'task'}, {id: 'asked'}, {id: 'old', status: 'failed'}]"
        picked = lambda *rest: self.js(f"reportRun({runs}, {', '.join(rest)})?.id || ''")  # noqa: E731
        self.assertEqual([picked("null", "'asked'"), picked("null", "'elsewhere'"), picked("null", "''"), picked("{id: 'crashed'}", "null")], ["asked", "", "new", "crashed"])

    def test_the_preview_card_leads_the_page_and_stays_reachable(self):
        self.js("""(() => { const real = api; window.PREVIEW = null; window.realApi = real;
          api = async (path, ...rest) => path === 'preview' ? { preview: window.PREVIEW } : real(path, ...rest); })()""")
        self.addCleanup(self.js, "void (api = window.realApi)")
        job = {"status": "human-needed", "branch": "ai/x", "completed_task_indices": [0], "revision_tasks": {"added": ["Set up"], "modified": [], "removed": []}, "plan": {"tasks": [{"title": "Board"}, {"title": "Sound"}]}}
        self.add_job("previewed", **job)
        self.open("jobs/previewed")
        self.assertFalse(self.js("Boolean(document.querySelector('#job-preview-card, #job-preview-bar'))"), "nothing until there is one")
        self.js("window.PREVIEW = { branch: 'ai/x', branch_exists: true, live: { url: 'http://127.0.0.1:9/' }, hosted: null, gaps: [] }; void route()")
        self.wait("document.querySelector('#job-preview-card')")
        self.wait("document.body.innerText.includes('Preview ready')")
        self.assertTrue(self.js("document.querySelector('.job-phases').compareDocumentPosition(document.querySelector('#job-preview-card')) === Node.DOCUMENT_POSITION_FOLLOWING"))
        self.assertTrue(self.js("document.querySelector('#job-preview-bar').hidden"))
        self.assertNotIn("Last revision", self.js("document.querySelector('#view').textContent"), "only while the plan is being decided on")
        self.assertEqual(self.js("(() => { const r = document.querySelector('#job-preview-card').getBoundingClientRect(); return document.elementFromPoint(r.left + 40, r.top + 40).closest('a')?.href; })()"), "http://127.0.0.1:9/", "the thumbnail opens it")
        self.js("document.querySelector('.view, #view').style.minHeight = '3000px'; window.scrollTo(0, 1500)")
        self.wait("!document.querySelector('#job-preview-bar').hidden")
        top = self.js("document.querySelector('#job-preview-bar a').getBoundingClientRect().top")
        self.assertTrue(64 <= top < 120, top)
        self.js("window.scrollTo(0, 0); document.querySelector('#view').style.minHeight = ''")
        self.wait("document.querySelector('#job-preview-bar').hidden")

    def test_the_job_page_is_what_needs_you_and_a_way_to_the_rest(self):
        self.open("jobs/tests-failed")
        self.assertLessEqual(self.js("document.querySelector('#view').scrollHeight"), 1300, "about a screen and a half on a phone")
        links = self.js("[...document.querySelectorAll('.job-section-link')].map((a) => [a.querySelector('.title').innerText, a.getAttribute('href')])")
        self.assertTrue(self.js("[...document.querySelectorAll('.job-section-link')].every((a) => a.querySelector('.opens-view use').getAttribute('href') === '#i-external' && getComputedStyle(a, '::after').content === 'none')"), "these open a page: no chevron")
        self.assertEqual([label for label, _ in links], ["Plan", "Changes", "Tests", "History"])   # no design check was made; a job has no Settings page
        for label, href in links:
            with self.subTest(label):
                self.open(href.removeprefix("#/"))
                self.assertEqual(self.js("document.querySelector('.page-title, h1').innerText"), label)
                self.assertEqual(self.js("resolveRoute().parent"), "#/jobs/tests-failed", "Back goes to the job")
                self.assertGreater(self.js("document.querySelector('#view').innerText.trim().length"), 0)
        self.open("jobs/tests-failed/nonsense")
        self.wait("document.querySelector('#job-hero')")                    # an address that means nothing is the job itself
        self.open("jobs/tests-failed/history")
        self.assertFalse(self.js("Boolean(document.querySelector('.job-stepper'))"), "History omits the plan/build/verify loop")
        self.open("jobs/approve")
        self.assertTrue(self.js("Boolean(document.querySelector('#plan-section'))"), "a plan to decide on is on the page")
        self.assertNotIn("Plan", self.js("[...document.querySelectorAll('.job-section-link .title')].map((t) => t.innerText)"))

    def test_changes_are_what_the_diff_says_not_every_file_the_ai_touched(self):
        root = self.runtime.parent
        git = lambda *args: subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
        start = git("branch", "--show-current")
        git("branch", "main") if start != "main" else None
        git("checkout", "-q", "-b", "ai/files")
        deep = "app/a-very-long-folder-name/another-quite-long-folder-name/and-one-more/Sources/Screen.swift"
        built = [f".build/f{n:03}" for n in range(230)]
        for path in [*built, "app/real.swift", deep]:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("one\ntwo\n")
        git("add", "-f", ".build", "app")
        git("commit", "-q", "-m", "Build")
        git("rm", "-rq", "--cached", ".build")
        git("commit", "-q", "-m", "Untrack build files")
        git("checkout", "-q", start)
        self.add_job("files", **{**ui_gallery.STATES["review"]["job"], "job_id": "files", "branch": "ai/files", "ai_modified_files": [*built, "app/real.swift", deep]})
        self.open("jobs/files")
        self.assertIn("2 files · 4 added", self.js("document.querySelector('.job-section-link[href$=changes]').innerText"))
        self.open("jobs/files/changes")
        changes = self.js("document.querySelector('#changes-section').innerText")
        self.assertIn("2 files changed, 4 insertions(+)", changes)
        self.assertNotIn(".build", changes)
        paths = self.js("[...document.querySelectorAll('[data-diff-path]')].map((d) => d.dataset.diffPath)")
        self.assertEqual(len(paths), 2)
        shortened = next(p for p in paths if p != "app/real.swift")
        self.js(f"document.querySelector('[data-diff-path=\"{shortened}\"]').open = true")
        self.wait("/one/.test([...document.querySelectorAll('.diff-file[open] pre')].map((p) => p.innerText).join())")
        self.assertNotIn("real.swift", self.js("document.querySelector('.diff-file[open] pre').innerText"))

    def test_every_job_that_needs_you_has_one_button_in_one_place(self):
        self.open("?filter=needs_you")
        self.wait("document.querySelector('#job-list .home-job-main')")
        counts, edges, own_col = self.js("""(() => { const rows = [...document.querySelectorAll("#job-list .home-job-main")];
          return [rows.map((r) => r.querySelectorAll(".home-job-action .btn").length),
                  [...new Set(rows.map((r) => Math.round(r.querySelector(".home-job-action .btn").getBoundingClientRect().right)))],
                  rows.every((r) => r.querySelector(".job-table-row").getBoundingClientRect().right <= r.querySelector(".home-job-action").getBoundingClientRect().left + 1)]; })()""")
        self.assertEqual(set(counts), {1})
        self.assertEqual(len(edges), 1)
        self.assertTrue(own_col, "each row's action button should sit in its own column to the right of the job content")

    # ---- choosing an architecture option and its design system

    def propose(self, note: str = "", **changes: Any) -> None:
        proposal = {**architecture.parse_proposal(json.dumps({**PROPOSAL, **changes})), "status": "proposed", "note": note}
        architecture.save_proposal(self.runtime, proposal)
        self.addCleanup(architecture.clear_proposal, self.runtime)
        self.open("product?section=architecture")
        self.wait("document.querySelector('#arch-proposal')")

    def pick(self, option_index: int, design: str) -> None:
        self.js(f"""(() => {{ const s = document.querySelectorAll("[data-design-pick]")[{option_index}]; s.value = {json.dumps(design)};
          s.dispatchEvent(new Event("change", {{ bubbles: true }})); }})()""")

    def submit(self) -> str:
        label = self.js("document.querySelector('#arch-proposal [type=submit]').textContent")
        self.js("document.querySelector('#arch-proposal').requestSubmit()")
        return label

    def test_each_option_offers_the_design_systems_that_run_on_it(self):
        self.propose()
        first, second = self.js("[...document.querySelectorAll('[data-design-pick]')].map((s) => [...s.options].map((o) => o.text))")
        self.assertEqual(first[0], "shadcn/ui (best fit)")
        self.assertIn("Mantine", first)
        self.assertEqual(second, ["Apple native (best fit)", "Your own simple style"])
        self.assertIn("A look of your own.", self.js("document.querySelector('[data-design-about]').innerText"))
        self.pick(0, "mantine")
        self.assertIn("Watch out: Its own look shows", self.js("document.querySelector('[data-design-about]').innerText"))
        self.assertEqual(self.submit(), "Approve architecture")
        self.assertEqual(self.sent("architecture/edit")["chosen"], {"option": "React web app", "design_system": "mantine"})

    def test_another_option_has_its_details_worked_out_before_it_can_be_approved(self):
        self.propose()
        shown = "['[data-option-details]', '[data-other-option]', '#arch-skip', '#arch-revise'].map((s) => document.querySelector(s).getClientRects().length > 0)"
        self.assertEqual(self.js(shown), [True, False, True, True])
        self.pick(1, "custom")  # switching an option's design system chooses the option
        self.assertEqual(self.js("document.querySelector('input[name=chosen]:checked').value"), "SwiftUI + CloudKit")
        self.assertEqual(self.js(shown), [False, True, False, False])
        self.js("document.querySelector('#arch-proposal').feedback.value = 'Keep it offline'")
        self.assertEqual(self.submit(), "Work out details")
        asked = self.sent("architecture/propose")["feedback"]
        for said in ('"SwiftUI + CloudKit"', "Your own simple style", "Keep it offline"):
            self.assertIn(said, asked)
        self.js("(() => { const r = document.querySelector('input[name=chosen]'); r.checked = true; r.dispatchEvent(new Event('change')); })()")
        self.assertEqual(self.js(shown), [True, False, True, True])

    def pick_the_other(self, more: str = "", design: str = "custom") -> str:
        """Pick the option that isn't recommended; what the page then asks for is what the answer keeps as its note."""
        self.propose()
        self.pick(1, design)
        self.js(f"document.querySelector('#arch-proposal').feedback.value = {json.dumps(more)}")
        self.submit()
        return self.sent("architecture/propose")["feedback"]

    def warning(self) -> str:
        return self.js("document.querySelector('[data-not-kept]')?.innerText || ''")

    def test_an_answer_that_did_not_keep_the_pick_says_so_and_asks_before_approving(self):
        note = self.pick_the_other("Keep it offline")
        self.propose(note)  # the AI recommends the React app again
        self.assertIn("You picked SwiftUI + CloudKit, but the AI came back with React web app.", self.warning())
        self.assertIn("select SwiftUI + CloudKit and choose Work out details again", self.warning())
        said = self.js("document.querySelector('#arch-proposal').innerText")
        self.assertIn("You asked: “Keep it offline”", said)
        self.assertNotIn("I choose the option", said)  # the page's words to the AI, not the person's
        self.submit()
        self.wait("document.querySelector('#dialog[open]')")
        self.assertEqual(self.js("document.querySelector('#dialog-ok').textContent"), "Approve anyway")
        self.click("Go back", "#dialog")
        self.assertFalse(self.js("SENT.some(([path]) => path === 'architecture/edit')"))
        self.submit()
        self.wait("document.querySelector('#dialog[open]')")
        self.click("Approve anyway", "#dialog")
        self.assertEqual(self.sent("architecture/edit")["chosen"]["option"], "React web app")

    def test_reopening_approval_before_the_previous_close_event(self):
        self.propose(self.pick_the_other())
        self.submit()
        self.wait("document.querySelector('#dialog[open]')")
        self.js("document.querySelector('#dialog-cancel').click(); document.querySelector('#arch-proposal').requestSubmit()")
        self.wait("document.querySelector('#dialog[open]')")
        self.assertFalse(self.js("SENT.some(([path]) => path === 'architecture/edit')"))
        self.click("Approve anyway", "#dialog")
        self.assertEqual(self.sent("architecture/edit")["chosen"]["option"], "React web app")
        self.assertEqual(self.js("SENT.filter(([path]) => path === 'architecture/edit').length"), 1)

    def test_a_pick_that_is_no_longer_listed_has_its_own_way_back(self):
        note = self.pick_the_other()
        self.propose(note, candidates=PROPOSAL["candidates"][:1])
        self.assertIn("SwiftUI + CloudKit is no longer listed. Ask for it under Request changes", self.warning())

    def test_an_answer_that_kept_the_pick_is_approved_without_a_question(self):
        note = self.pick_the_other()
        kept = {**PROPOSAL["candidates"][1], "design_system": {"id": "custom"}}
        self.propose(note, chosen=kept["name"], candidates=[PROPOSAL["candidates"][0], kept], stack={"language": "swift", "framework": "SwiftUI"})
        self.assertEqual(self.warning(), "")
        self.submit()
        self.assertEqual(self.sent("architecture/edit")["chosen"], {"option": "SwiftUI + CloudKit", "design_system": "custom"})

    def test_a_design_system_that_was_not_kept_can_be_switched_back(self):
        note = self.pick_the_other()
        self.propose(note, chosen="SwiftUI + CloudKit", stack={"language": "swift", "framework": "SwiftUI"})
        self.assertIn("You picked Your own simple style, but the AI came back with Apple native.", self.warning())
        self.pick(1, "custom")
        self.submit()
        self.assertEqual(self.sent("architecture/edit")["chosen"]["design_system"], "custom")

    def test_a_computer_on_an_older_version_gets_only_the_options_name(self):
        self.propose()
        proposal = architecture.load_proposal(self.runtime)
        assert proposal
        for candidate in proposal["candidates"]:
            candidate.pop("design_system"), candidate.pop("stack")
        architecture.save_proposal(self.runtime, proposal)
        self.open("product?section=architecture")
        self.wait("document.querySelector('#arch-proposal')")
        self.submit()
        self.assertEqual(self.sent("architecture/edit")["chosen"], "React web app")


if __name__ == "__main__":
    unittest.main()
