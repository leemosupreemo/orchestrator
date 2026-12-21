from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import new_project as np
from orchestrator import prd
from orchestrator.project_config import load_recent_projects
from orchestrator.web import server as ui

ANSWERS = {"name": "Word Duel", "pitch": "A turn-based word game.", "audience": "Friends who like games",
           "problem": "Async games are clunky.", "features": "- Start a match\n2) Take turns\n\nSee scores",
           "platform": "iOS app", "stack": "SwiftUI"}
GIT_ENV = {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@t"}


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        (self.home / "state").mkdir()
        self.env = patch.dict(os.environ, {"HOME": str(self.home), "ORCHESTRATOR_USER_STATE_DIR": str(self.home / "state"), **GIT_ENV})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class PrdTests(unittest.TestCase):
    def test_the_prd_is_filled_in_from_every_answer(self):
        md = np.render_prd(ANSWERS)
        parts = prd.split(md)
        self.assertTrue(md.startswith("# Word Duel: product requirements"))
        self.assertIn("A turn-based word game.", parts["pitch"])
        self.assertIn("Problem: Async games are clunky.", parts["pitch"])
        self.assertIn("Built for: iOS app", parts["pitch"])
        self.assertIn("SwiftUI", parts["pitch"])
        self.assertIn("Friends who like games", parts["who"])
        self.assertEqual([l for l in parts["features"].splitlines() if l.startswith("- ")], ["- Start a match", "- Take turns", "- See scores"])

    def test_sections_nothing_was_asked_about_keep_their_guidance_and_stay_empty(self):
        parts = prd.split(np.render_prd({**ANSWERS, "stack": ""}))
        self.assertFalse(prd.is_filled(parts["look"]))
        self.assertFalse(prd.is_filled(parts["not"]))
        self.assertNotIn("Technology preferences", parts["pitch"])
        self.assertNotIn("Version 1 is done when", parts["features"])
        self.assertIn("## Look and feel", np.render_prd(ANSWERS))  # the section is there to fill in later
        self.assertNotIn("done", [q["key"] for q in np.QUESTIONS])
        self.assertNotIn("How will you know version 1 works?", [q["label"] for q in np.QUESTIONS])

    def test_look_and_not_sections_populated_when_provided(self):
        answers = {**ANSWERS, "look": "Minimal, typography-driven style.", "not": "No social login, no ads."}
        parts = prd.split(np.render_prd(answers))
        self.assertTrue(prd.is_filled(parts["look"]))
        self.assertEqual(parts["look"], "Minimal, typography-driven style.")
        self.assertTrue(prd.is_filled(parts["not"]))
        self.assertEqual(parts["not"], "No social login, no ads.")

    def test_a_project_can_be_started_with_none_of_the_product_fields_answered(self):
        parts = prd.split(np.render_prd({"name": "Bare", "platform": "Web app"}))
        self.assertEqual(parts["who"], "")
        self.assertFalse(prd.is_filled(parts["features"]))
        self.assertEqual(np.missing_answers({"name": "Bare", "platform": "Web app"}), [])

    def test_only_the_lean_questions_are_required(self):
        self.assertEqual(np.REQUIRED, ["name", "platform"])  # every product requirements field is optional, as on the Product page
        self.assertEqual(np.missing_answers({"name": "x"}), [q["label"] for q in np.QUESTIONS if q["required"] and q["key"] != "name"])


class WizardMatchesPrdTests(Isolated):
    def test_each_prd_field_is_asked_once_with_its_own_title_and_hint_in_prd_order(self):
        asked = [q for q in np.QUESTIONS if q["section"] != "project"]
        self.assertEqual([q["section"] for q in asked], [s["id"] for s in prd.SECTIONS])
        self.assertEqual([(q["label"], q["help"]) for q in asked], [(s["title"], s["hint"]) for s in prd.SECTIONS])
        self.assertEqual([s["keys"] for s in np.PRD_SECTIONS], [[q["key"]] for q in asked])

    def test_an_older_draft_keeps_what_it_said_about_the_problem_and_technology(self):
        saved = np.save_draft({"answers": {"name": "X", "pitch": "A word game.", "problem": "Async games are clunky.", "stack": "SwiftUI"}})
        self.assertEqual(saved["answers"]["pitch"], "A word game.\n\nProblem: Async games are clunky.\n\nTechnology preferences: SwiftUI")
        self.assertNotIn("problem", saved["answers"])
        legacy = {"answers": {"pitch": "A word game.", "problem": "Clunky."}, "step": "describe"}
        np.draft_path().write_text(json.dumps(legacy))
        self.assertEqual(np.load_draft()["answers"], {"pitch": "A word game.\n\nProblem: Clunky."})


class PlatformTests(unittest.TestCase):
    def test_several_platforms_are_listed_in_the_pitch(self):
        md = np.render_prd({**ANSWERS, "platform": "iOS app, Android app, Backend / API"})
        self.assertEqual(prd.platforms(md), (["iOS app", "Android app", "Backend / API"], False))

    def test_recommend_me_tells_the_ai_to_choose_and_explain(self):
        md = np.render_prd({**ANSWERS, "platform": np.RECOMMEND})
        self.assertEqual(prd.platforms(md), ([], True))
        self.assertIn("recommend platforms, with reasons", md)
        self.assertNotIn("Not sure", md)

    def test_recommend_alongside_a_pick_keeps_what_was_picked(self):
        self.assertEqual(prd.platforms(np.render_prd({**ANSWERS, "platform": f"Web app, {np.RECOMMEND}"})), (["Web app"], False))

    def test_old_single_choice_values_still_work(self):
        self.assertEqual(np.platform_list("iOS app"), ["iOS app"])
        self.assertEqual(np.platform_list(" Web app,Web app , Backend / API\n"), ["Web app", "Backend / API"])
        self.assertEqual(prd.platforms(np.render_prd({**ANSWERS, "platform": "Something else"}))[0], ["Something else"])

    def test_platform_is_required_and_next_steps_exist_for_each_real_choice(self):
        self.assertEqual(np.missing_answers({k: v for k, v in ANSWERS.items() if k != "platform"}), ["What are you building it for?"])
        real = [p for p in np.PLATFORMS if p != np.RECOMMEND]
        self.assertTrue(all(np.PLATFORM_NEEDS[p] for p in real))
        self.assertEqual([n["platform"] for n in np.platform_needs("iOS app, Not sure: recommend for me, Web app")], ["iOS app", "Web app"])

    def test_cli_asks_for_several_platforms_and_joins_them(self):
        pass


class DraftTests(Isolated):
    def test_draft_roundtrip_drops_unknown_fields_and_remembers_the_step(self):
        saved = np.save_draft({"answers": {**ANSWERS, "evil": "x"}, "step": "where", "host": "github", "waiting_on_github": True, "extra": 1})
        self.assertNotIn("evil", saved["answers"])
        self.assertNotIn("extra", saved)
        loaded = np.load_draft()
        self.assertEqual((loaded["step"], loaded["host"], loaded["waiting_on_github"]), ("where", "github", True))
        np.clear_draft()
        self.assertIsNone(np.load_draft())

    def test_a_bad_step_or_host_falls_back_to_what_was_saved(self):
        np.save_draft({"answers": ANSWERS, "step": "where", "host": "github"})
        again = np.save_draft({"answers": ANSWERS, "step": "hack", "host": "gitlab"})
        self.assertEqual((again["step"], again["host"]), ("where", "github"))


class CreateTests(Isolated):
    def test_creates_folder_brief_agents_and_a_git_commit(self):
        root, steps = np.create_local(ANSWERS, str(self.home / "Projects"))
        self.assertEqual(root.name, "Word-Duel")
        self.assertIn("Word Duel", (root / "docs" / "product" / "prd.md").read_text())
        self.assertIn("docs/product/prd.md", (root / "AGENTS.md").read_text())
        self.assertTrue(all(s["ok"] for s in steps), steps)
        log = subprocess.run(["git", "log", "--oneline"], cwd=root, capture_output=True, text=True).stdout
        self.assertIn("product requirements", log)

    def test_refuses_unsafe_or_incomplete_requests(self):
        with self.assertRaises(np.NewProjectError):
            np.create_local({**ANSWERS, "platform": ""}, str(self.home))
        with self.assertRaises(np.NewProjectError):
            np.create_local(ANSWERS, "/tmp/elsewhere")  # outside the home folder
        with self.assertRaises(np.NewProjectError):
            np.create_local({**ANSWERS, "name": "!!!"}, str(self.home))
        np.create_local(ANSWERS, str(self.home))
        with self.assertRaises(np.NewProjectError):  # already there and not empty
            np.create_local(ANSWERS, str(self.home))

    def test_local_only_project_is_registered_and_never_touches_github(self):
        with patch.object(np, "publish_to_github") as publish:
            result = np.create_project({"answers": ANSWERS, "parent": str(self.home), "host": "local"})
        publish.assert_not_called()
        self.assertTrue(result["github_ok"])
        self.assertEqual(load_recent_projects()["projects"][0]["name"], "Word Duel")

    def test_github_not_ready_keeps_the_local_project_and_reports_it(self):
        with patch("orchestrator.setup_checklist.github_cli_state", return_value={"installed": True, "user": None}):
            result = np.create_project({"answers": ANSWERS, "parent": str(self.home), "host": "github"})
        self.assertTrue(Path(result["root"], "docs", "product", "prd.md").exists())
        self.assertFalse(result["github_ok"])
        self.assertIn("Not signed in", result["steps"][-2]["detail"])

    def test_github_publish_uses_a_private_repo_by_default(self):
        root, _ = np.create_local(ANSWERS, str(self.home))
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "https://github.com/me/Word-Duel\n", "")
        with patch("orchestrator.setup_checklist.github_cli_state", return_value={"installed": True, "user": "me"}), \
             patch.object(np.subprocess, "run", fake_run):
            step = np.publish_to_github(root, "Word Duel", "private")
        self.assertTrue(step["ok"])
        self.assertIn("--private", calls[0])
        self.assertEqual(step["url"], "https://github.com/me/Word-Duel")


class ServerFlowTests(Isolated):
    class FakeServer:
        bootstrap_enabled = False
        root = None

        def set_root(self, root):
            self.root = root

    def test_new_project_state_includes_prd_sections(self):
        state = ui.new_project_state()
        self.assertIn("prd_sections", state)
        self.assertEqual([s["id"] for s in state["prd_sections"]], ["pitch", "who", "features", "look", "not", "success"])

    def test_success_switches_project_and_clears_the_draft(self):
        np.save_draft({"answers": ANSWERS, "parent": str(self.home), "host": "local"})
        srv = self.FakeServer()
        result = ui.create_new_project(srv)
        self.assertEqual(srv.root, Path(result["root"]))
        self.assertIsNone(np.load_draft())

    def test_github_failure_keeps_a_draft_waiting_on_github(self):
        np.save_draft({"answers": ANSWERS, "parent": str(self.home), "host": "github"})
        with patch("orchestrator.setup_checklist.github_cli_state", return_value={"installed": False, "user": None}):
            result = ui.create_new_project(self.FakeServer())
        self.assertFalse(result["github_ok"])
        draft = np.load_draft()
        self.assertTrue(draft["waiting_on_github"])
        self.assertEqual(draft["step"], "create")

    def test_nothing_to_create_without_a_draft(self):
        with self.assertRaises(ui.UIError):
            ui.create_new_project(self.FakeServer())

    def test_publish_only_works_on_known_projects_without_a_remote(self):
        with self.assertRaises(ui.UIError):
            ui.publish_known_project(str(self.home), "private")
        root, _ = np.create_local(ANSWERS, str(self.home))
        from orchestrator.project_config import remember_project
        remember_project(root, "Word Duel")
        with patch("orchestrator.setup_checklist.github_cli_state", return_value={"installed": True, "user": None}):
            step = ui.publish_known_project(str(root), "private")
        self.assertFalse(step["ok"])


if __name__ == "__main__":
    unittest.main()


class CliFlowTests(Isolated):
    """`orchestrator new`, driven by scripted answers."""

    def drive(self, answers, picks, gh_states, confirms=(True,), logins=None, platforms=(("iOS app",),)):
        from orchestrator import new_project_cli as cli
        asked, said = [], []
        answers, picks, states, confirms = list(answers), list(picks), list(gh_states), list(confirms)

        def ask(label, default=None, optional=False):
            asked.append(label)
            return answers.pop(0) if answers else (default or "")

        def choose(label, options):
            pick = picks.pop(0)
            match = next((o for o in options if o.startswith(pick)), None)
            assert match, f"{pick!r} not in {options}"
            return match
        platforms = [list(p) for p in platforms]

        def choose_many(label, options):
            wanted = platforms.pop(0) if platforms else ["iOS app"]
            assert all(w in options for w in wanted), f"{wanted} not in {options}"
            return wanted
        result = cli.run(ask=ask, choose=choose, choose_many=choose_many, confirm=lambda label, default: confirms.pop(0) if confirms else default, out=said.append,
                         github_state=lambda: states.pop(0) if len(states) > 1 else states[0], github_login=logins or (lambda: None))
        return result, asked, said

    def local_answers(self):
        # name, then (platform is picked, not typed) the product requirements fields as lines ending in a blank one:
        # pitch, audience, features (2 lines), look (blank), not (blank), then the folder
        return ["Pocket Notes", "A tiny notes app. Notes apps are heavy.", "", "Busy people", "", "Write a note", "Search notes", "", "", "", str(self.home)]

    def test_local_only_flow_creates_the_project_and_returns_it_for_the_wizard(self):
        (code, root), asked, said = self.drive(self.local_answers(), ["Local only"], [{"installed": False, "user": None}])
        self.assertEqual(code, 0)
        self.assertEqual(root.name, "Pocket-Notes")
        text = (root / "docs" / "product" / "prd.md").read_text()
        self.assertIn("- Write a note", prd.split(text)["features"])
        self.assertIsNone(np.load_draft())

    def test_a_new_project_gets_one_product_requirements_doc_that_every_ai_reads_first(self):
        with patch.object(np, "publish_to_github"):
            result = np.create_project({"answers": ANSWERS, "parent": str(self.home), "host": "local"})
        root = Path(result["root"])
        self.assertTrue((root / "docs" / "product" / "prd.md").is_file())
        self.assertFalse((root / "docs" / "product-brief.md").exists())  # no separate brief or six scaffolds any more
        self.assertEqual(sorted(p.name for p in (root / "docs" / "product").iterdir()), ["prd.md"])
        agents = (root / "AGENTS.md").read_text()
        self.assertIn("docs/product/prd.md", agents)
        self.assertIn("one working end-to-end slice at a time", agents)
        self.assertIn("Not this", agents)
        context = prd.context_block(root)
        self.assertIn("### Pitch", context)
        self.assertNotIn("### Look and feel", context)  # unfilled sections are not context

    def test_creation_result_lists_what_the_chosen_platforms_need(self):
        with patch.object(np, "publish_to_github"):
            result = np.create_project({"answers": {**ANSWERS, "platform": f"iOS app, Web app, {np.RECOMMEND}"}, "parent": str(self.home), "host": "local"})
        self.assertEqual([n["platform"] for n in result["platform_needs"]], ["iOS app", "Web app"])
        self.assertTrue(result["recommend_platform"])

    def test_several_platforms_chosen_in_the_terminal_are_saved_together(self):
        (code, root), _, _ = self.drive(self.local_answers(), ["Local only"], [{"installed": False, "user": None}], platforms=(("iOS app", "Backend / API"),))
        self.assertEqual(code, 0)
        self.assertEqual(prd.platforms((root / "docs" / "product" / "prd.md").read_text())[0], ["iOS app", "Backend / API"])

    def test_github_chosen_but_not_signed_in_saves_progress_and_resumes_to_finish(self):
        # first run: choose GitHub, can't sign in, stop
        (code, root), _, said = self.drive(self.local_answers()[:-1], ["GitHub", "Stop"], [{"installed": True, "user": None}])
        self.assertEqual((code, root), (0, None))
        draft = np.load_draft()
        self.assertEqual(draft["answers"]["name"], "Pocket Notes")
        self.assertTrue(draft["waiting_on_github"])
        self.assertTrue(any("Progress saved" in line for line in said))
        # second run: nothing is asked again; signed in now, so it creates the project + repo
        with patch.object(np, "publish_to_github", return_value={"name": "Create the GitHub repository", "ok": True, "detail": "u", "url": "u"}):
            (code, root), asked, _ = self.drive([str(self.home)], ["GitHub", "Only me"], [{"installed": True, "user": "me"}], confirms=[True])
        self.assertEqual(code, 0)
        self.assertNotIn("What's it called?", asked)
        self.assertTrue(root.exists())
        self.assertIsNone(np.load_draft())

    def test_signing_in_from_the_prompt_then_continuing(self):
        states = [{"installed": True, "user": None}, {"installed": True, "user": "me"}]
        logins = []
        with patch.object(np, "publish_to_github", return_value={"name": "Create the GitHub repository", "ok": True, "detail": "u"}):
            (code, root), _, said = self.drive(self.local_answers(), ["GitHub", "Sign in", "Only me"], states, logins=lambda: logins.append(1))
        self.assertEqual(code, 0)
        self.assertEqual(logins, [1])
        self.assertTrue(any("Signed in to GitHub as me" in line for line in said))

    def test_github_publish_failure_leaves_a_resumable_local_project(self):
        fail = {"name": "Create the GitHub repository", "ok": False, "detail": "name taken"}
        with patch.object(np, "publish_to_github", return_value=fail):
            (code, root), _, said = self.drive(self.local_answers(), ["GitHub", "Only me"], [{"installed": True, "user": "me"}])
        self.assertTrue(root.exists())
        self.assertEqual(np.load_draft()["created_root"], str(root))
        self.assertTrue(any("finish GitHub" in line for line in said))
        # next run only does GitHub, and doesn't ask the questions again
        with patch.object(np, "publish_to_github", return_value={**fail, "ok": True, "detail": "u"}):
            (code2, root2), asked, _ = self.drive([], [], [{"installed": True, "user": "me"}], confirms=[True])
        self.assertEqual((code2, root2), (0, root))
        self.assertEqual(asked, [])
        self.assertIsNone(np.load_draft())

    def test_declining_to_resume_starts_clean(self):
        np.save_draft({"answers": {"name": "Old idea"}, "step": "where"})
        (code, root), asked, _ = self.drive(self.local_answers(), ["Local only"], [{"installed": False, "user": None}], confirms=[False])
        self.assertEqual(root.name, "Pocket-Notes")
        self.assertIn("What's it called?", asked)

    def test_second_project_inherits_account_ai_defaults(self):
        from orchestrator import ai_providers, private_files, project_config, run_check, setup_checklist
        from orchestrator.scripts import model_router
        from orchestrator.web import server
        # 1. Existing configured project registered in projects.json (with project-specific repo_path & ssh_target)
        proj1 = self.home / "ExistingProj"
        (proj1 / ".orchestrator" / "config").mkdir(parents=True, exist_ok=True)
        private_files.write_json(proj1 / ".orchestrator" / "project.json", {"project_name": "ExistingProj", "base_branch": "main"}, indent=2)
        private_files.write_json(proj1 / ".orchestrator" / "config" / "machines.json", {
            "version": 1,
            "machines": [{
                "name": "MacBook Pro",
                "execution_mode": "local",
                "enabled": True,
                "repo_path": str(proj1),
                "roles": ["architect", "planner", "builder", "reviewer"],
                "models": ["codex/gpt-5.4"],
            }, {
                "name": "Helper",
                "execution_mode": "ssh",
                "enabled": True,
                "ssh_target": "user@helper.local",
                "repo_path": "/remote/ExistingProj",
                "roles": ["builder"],
                "models": ["codex/gpt-5.4"],
            }],
        }, indent=2)
        private_files.write_json(proj1 / ".orchestrator" / "config" / "settings.json", {
            "default_models": {"planner": "codex/gpt-5.4", "builder": "codex/gpt-5.4", "reviewer": "codex/gpt-5.4"},
        }, indent=2)
        project_config.remember_project(proj1, "ExistingProj")

        # 2. Verify defaults discovered from projects.json strip project-specific paths/SSH targets
        discovered = ai_providers.load_ai_defaults()
        self.assertTrue(any(m.get("models") == ["codex/gpt-5.4"] for m in discovered["machines"]))
        for m in discovered["machines"]:
            self.assertNotIn("repo_path", m)
            self.assertNotIn("ssh_target", m)

        # 3. Create a second project; create_local() creates machines.json with models=[] first,
        #    and seed_new_project_ai() must still populate the inherited models.
        answers = {**ANSWERS, "name": "Snake"}
        with patch("orchestrator.project_setup.models_ready_here", return_value=[]):
            out = np.create_project({"answers": answers, "parent": str(self.home), "host": "local"})
        self.assertTrue(Path(out["root"]).is_dir(), out)
        proj2 = Path(out["root"])

        effective = ai_providers.effective_machines(proj2)
        self.assertTrue(any(m.get("enabled", True) and "codex/gpt-5.4" in (m.get("models") or []) for m in effective))
        self.assertEqual(ai_providers.effective_default_models(proj2).get("builder"), "codex/gpt-5.4")

        # 4. Readiness, preflight, job blockers, and model routing must all agree on proj2
        job = {"id": "job-snake-1", "title": "Build snake game", "status": "queued", "type": "feature", "model": "codex/gpt-5.4"}
        with patch.object(setup_checklist, "ready_llm_providers", return_value=["codex"]), \
             patch.object(setup_checklist, "has_build_and_test_commands", return_value=(True, "ok")), \
             patch("orchestrator.project_setup.refresh_ready_models"), \
             patch("orchestrator.run_check.model_names_overlap", return_value=True):
            state = setup_checklist.setup_checklist(proj2, proj2 / ".orchestrator", fresh=True)
            items = {i["id"]: i for i in state["items"]}
            self.assertTrue(items["llm"]["done"], items["llm"])
            self.assertTrue(items["machines"]["done"], items["machines"])
            ps = server.project_state(proj2)
            self.assertGreater(ps["model_count"], 0)
            blockers = server.job_blockers(proj2, job, refresh=False)
            self.assertFalse(any(b.get("id") in {"no_machine", "no_model", "model_mismatch"} for b in blockers), blockers)
            self.assertTrue(model_router.local_machine_permitted(proj2, job))

        # 5. Explicit empty/disabled project override must be respected, not overwritten by global defaults
        private_files.write_json(proj2 / ".orchestrator" / "config" / "machines.json", {
            "version": 1,
            "machines": [{"name": "local", "execution_mode": "local", "enabled": True, "models": [], "models_override": True}],
        }, indent=2)
        overridden = ai_providers.effective_machines(proj2)
        self.assertEqual(overridden[0]["models"], [])
        with patch.object(setup_checklist, "ready_llm_providers", return_value=["codex"]):
            state2 = setup_checklist.setup_checklist(proj2, proj2 / ".orchestrator", fresh=True)
            self.assertFalse({i["id"]: i for i in state2["items"]}["llm"]["done"])

    def test_derive_project_name_produces_short_pithy_titles(self):
        import json as _json
        import subprocess
        composer = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "create-composer.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const ctx = { window: {}, esc: s => String(s), icon: () => '' };
ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
const cc = ctx.CreateComposer || ctx.window.CreateComposer;
const cases = {
  "web app that mimics Nokia": "Nokia",
  "web app that mimics Nokia snake": "Nokia Snake",
  "Build an app that helps people plan their meals for the week": "Plan Meals Week",
  "Create a multiplayer puzzle game where friends compete": "Multiplayer Puzzle Game",
  "iOS DAoC companion": "iOS DAoC Companion",
  "": "New Project",
};
const out = {};
for (const [k, v] of Object.entries(cases)) out[k] = cc.deriveProjectName(k);
console.log(JSON.stringify(out));
"""
        res = subprocess.run(["node", "-e", script, str(composer)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        got = _json.loads(res.stdout)
        self.assertEqual(got["web app that mimics Nokia"], "Nokia")
        self.assertEqual(got["web app that mimics Nokia snake"], "Nokia Snake")
        self.assertEqual(got["Build an app that helps people plan their meals for the week"], "Plan Meals Week")
        self.assertEqual(got["Create a multiplayer puzzle game where friends compete"], "Multiplayer Puzzle Game")
        self.assertEqual(got["iOS DAoC companion"], "iOS DAoC Companion")
        self.assertEqual(got[""], "New Project")
        for val in got.values():
            self.assertLessEqual(len(val), 32)
            self.assertLessEqual(len(val.split()), 3)

    def test_create_new_project_starts_initial_build_and_records_prd_source_answers(self):
        from orchestrator import prd
        from orchestrator.web import server as srv_mod

        class FakeSessions:
            def __init__(self):
                self.started = []

            def start(self, action, title, argv, root, env):
                self.started.append((action, title, argv, str(root)))
                return type("S", (), {"id": "run-init-1"})()

        class FakeSrv:
            def __init__(self, root):
                self.root = root
                self.bootstrap_enabled = False
                self._idempotent_projects = {}
                self.sessions = FakeSessions()

            def set_root(self, r):
                self.root = Path(r)

            def child_env(self):
                return {}

        np.save_draft({
            "answers": {**ANSWERS, "name": "Retro Snake", "pitch": "Build a web app that mimics Nokia snake"},
            "parent": str(self.home),
            "host": "local",
            "idempotency_key": "idem-snake-1",
        })
        srv = FakeSrv(self.home)
        res = srv_mod.create_new_project(srv, {"setup_only": False, "yolo": True})
        created = Path(res["root"])
        self.assertTrue(res["build_started"], res)
        self.assertEqual(res["initial_run_id"], "run-init-1")
        self.assertEqual(len(srv.sessions.started), 1)
        self.assertEqual(srv.sessions.started[0][0], "new_job")
        argv = srv.sessions.started[0][2]
        self.assertIn("--yolo", argv)
        self.assertIn("--intake-file", argv)
        intake_file = Path(argv[argv.index("--intake-file") + 1])
        saved_intake = json.loads(intake_file.read_text(encoding="utf-8"))
        self.assertEqual(saved_intake["classification"]["scope"], "small product")
        self.assertEqual(saved_intake["classification"]["risk"], "low")
        spec_file = Path(argv[argv.index("--spec-file") + 1])
        spec_text = spec_file.read_text(encoding="utf-8")
        self.assertIn("PLANNING DEPTH (S3, small product)", spec_text)
        self.assertIn("single job with coordinated tasks", spec_text)
        self.assertIn("do not create deferred jobs", spec_text)
        self.assertTrue((created / ".orchestrator" / "initial_build_request.json").is_file())
        saved_req = json.loads((created / ".orchestrator" / "initial_build_request.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_req["intake"]["classification"]["scope"], "small product")
        # Initial PRD must be recorded as source="answers", never "outside" ("edited outside Orchestrator")
        doc = prd.Prd(created, created / ".orchestrator")
        self.assertEqual(doc.history()[0].get("source"), "answers")
        # Idempotent retry does not start a duplicate build
        res2 = srv_mod._launch_initial_build(srv, created, {"name": "Retro Snake", "pitch": "Build a web app that mimics Nokia snake"}, idem="idem-snake-1")
        self.assertTrue(res2.get("idempotent_reuse"))
        self.assertEqual(len(srv.sessions.started), 1)


class YoloProductWorkflowRegressionTests(Isolated):
    """End-to-end regression coverage for: 'Make Nokia style snake game on web' with YOLO enabled."""

    def test_snake_request_infers_web_platform_automatically(self):
        pitch = "Make Nokia style snake game on web"
        self.assertEqual(np.infer_platforms_from_text(pitch), ["Web app"])
        md = np.render_prd({"name": "Retro Snake", "platform": np.RECOMMEND, "pitch": pitch})
        self.assertIn("Built for: Web app", md)
        self.assertNotIn("not decided yet", md.lower())
        platforms, undecided = prd.platforms(md)
        self.assertEqual(platforms, ["Web app"])
        self.assertFalse(undecided)

    def test_optional_decision_shows_one_at_a_time_and_can_be_dismissed(self):
        from orchestrator import decisions as dec
        rt = self.home / "rt"
        rt.mkdir(parents=True, exist_ok=True)
        q1 = dec.open_decision(
            rt,
            "Would you like to support touch controls?",
            options=["Keyboard only", "Keyboard + touch"],
            recommended="Keyboard only",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"]},
        )
        q2 = dec.open_decision(
            rt,
            "Should sound effects start muted?",
            options=["Muted", "On"],
            recommended="Muted",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"]},
        )
        b1 = dec.open_decision(
            rt,
            "Which billing provider should we use?",
            options=["Stripe", "Paddle"],
            blocking=True,
            affects={"jobs": ["job-snake"]},
        )
        shown = dec.optional_for_ui(dec.load(rt), job_id="job-snake")
        self.assertIsNotNone(shown)
        self.assertEqual(shown["id"], q1["id"])
        with self.assertRaises(dec.DecisionError):
            dec.dismiss(rt, b1["id"])
        dismissed = dec.dismiss(rt, q1["id"])
        self.assertEqual(dismissed["status"], "dismissed")
        self.assertEqual(dismissed["answer"], "Keyboard only")
        next_shown = dec.optional_for_ui(dec.load(rt), job_id="job-snake")
        self.assertIsNotNone(next_shown)
        self.assertEqual(next_shown["id"], q2["id"])

    def test_initial_build_preserves_yolo_free_and_inferred_web_platform(self):
        from types import SimpleNamespace
        from orchestrator.web import server as ui_server
        root = self.home / "retro-snake"
        root.mkdir(parents=True, exist_ok=True)

        def fake_start(kind, title, argv, cwd, env):
            return SimpleNamespace(id="run-snake-1")

        fake_srv = SimpleNamespace(sessions=SimpleNamespace(start=fake_start), child_env=lambda: {})
        res = ui_server._launch_initial_build(
            fake_srv,
            root,
            {"name": "Retro Snake", "platform": np.RECOMMEND, "pitch": "Make Nokia style snake game on web"},
            idem="snake-idem-1",
            yolo=True,
            free=True,
        )
        self.assertTrue(res["build_started"])
        self.assertEqual(res["initial_run_id"], "run-snake-1")
        self.assertEqual(res["platforms"], ["Web app"])
        saved = json.loads(ui_server._initial_build_path(root).read_text(encoding="utf-8"))
        self.assertTrue(saved["yolo"])
        self.assertTrue(saved["free"])
        self.assertEqual(saved["platforms"], ["Web app"])
        self.assertEqual(saved["intake"]["classification"]["scope"], "small product")

    def test_ui_routes_to_active_run_and_shares_optional_question_component(self):
        js = (Path(__file__).resolve().parent.parent / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        fp = (Path(__file__).resolve().parent.parent / "orchestrator" / "web" / "static" / "feature-plan.js").read_text(encoding="utf-8")
        self.assertNotIn("function offerBreakdown", js)
        self.assertIn("`#/runs/${encodeURIComponent(result.initial_run_id)}`", js)
        self.assertIn("function optionalQuestionCardHtml(", js)
        self.assertIn('mountOptionalQuestion($("#home-optional-question-slot")', js)
        self.assertIn('mountOptionalQuestion($("#job-optional-question-slot")', js)
        self.assertIn('mountOptionalQuestion($("#run-optional-question-slot")', js)
        self.assertIn('id="product-more-options"', js)
        # Job page places the optional question slot directly beneath heroHtml (current progress)
        self.assertIn('${heroHtml}\n      <div id="job-optional-question-slot"></div>', js)
        # New copy & controls on the shared question card and Product page
        for copy in ("Help refine your project", "Work continues while you answer.", "High impact", "Preference", "View other question", "Custom…", "Dismiss all"):
            self.assertIn(copy, js)
        self.assertIn("Suggested features", fp)
        self.assertNotIn("Questions to answer", fp)

    def test_snake_importance_ranking_yolo_collapsing_rework_and_obsolete_cleanup(self):
        from orchestrator import decisions as dec, feature_map
        rt = self.home / "rt-snake"
        rt.mkdir(parents=True, exist_ok=True)
        # Preferences added before high-impact question to verify highest-impact-first ordering
        q_scores = dec.open_decision(
            rt,
            "Save high scores?",
            options=["Locally", "Online", "No"],
            recommended="Locally",
            importance="preference",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"], "tasks": ["Build scoreboard"]},
        )
        q_walls = dec.open_decision(
            rt,
            "What happens at walls?",
            options=["Game over", "Wrap around"],
            recommended="Game over",
            importance="preference",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"]},
        )
        q_controls = dec.open_decision(
            rt,
            "How should players control the snake?",
            options=["Keyboard", "Touch", "Both"],
            recommended="Keyboard",
            importance="high_impact",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"]},
        )
        # Meta filler question is ignored by queue & breakdown parser
        dec.open_decision(
            rt,
            "Any success measures or non-goals?",
            recommended="None",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-snake"]},
        )
        self.assertTrue(dec.is_meta_question("Any success measures or non-goals?"))

        jobs = [{"id": "job-snake", "status": "building", "tasks": [{"title": "Build scoreboard", "status": "done"}, {"title": "Controls", "status": "in_progress"}]}]
        q_yolo = dec.optional_queue_for_ui(dec.load(rt), job_id="job-snake", yolo=True, jobs=jobs)
        self.assertEqual(q_yolo["count"], 3)
        self.assertEqual(q_yolo["high_impact_count"], 1)
        self.assertEqual(q_yolo["preference_count"], 2)
        self.assertFalse(q_yolo["collapsed"])  # High-impact question surfaces without pausing even in YOLO
        self.assertEqual(q_yolo["question"]["id"], q_controls["id"])
        self.assertEqual(q_yolo["question"]["importance"], "high_impact")

        # Rework flag triggers on completed task ("Build scoreboard")
        scores_item = next(x for x in q_yolo["questions"] if x["id"] == q_scores["id"])
        self.assertTrue(scores_item["requires_rework"])
        self.assertIn("Build scoreboard", scores_item["rework_note"])

        # Answering the high-impact question leaves only preferences -> collapsed in YOLO, uncollapsed in Standard
        dec.accept(rt, q_controls["id"], "Both", by="person")
        after_yolo = dec.optional_queue_for_ui(dec.load(rt), job_id="job-snake", yolo=True, jobs=jobs)
        after_std = dec.optional_queue_for_ui(dec.load(rt), job_id="job-snake", yolo=False, jobs=jobs)
        self.assertEqual(after_yolo["count"], 2)
        self.assertTrue(after_yolo["collapsed"])
        self.assertFalse(after_std["collapsed"])

        # Dismiss all optional questions closes remaining preferences with their defaults
        closed = dec.dismiss_all_optional(rt, job_id="job-snake")
        self.assertEqual(len(closed), 2)
        self.assertEqual(dec.optional_queue_for_ui(dec.load(rt), job_id="job-snake")["count"], 0)

        # Obsolete optional questions on finished jobs are automatically withdrawn by reconcile_jobs
        q_late = dec.open_decision(
            rt,
            "Should the snake speed up every 5 apples?",
            options=["Yes", "No"],
            recommended="Yes",
            blocking=False,
            show_optional=True,
            affects={"jobs": ["job-done"]},
        )
        self.assertEqual(q_late["status"], "open")
        dec.reconcile_jobs(rt, [{"id": "job-done", "status": "completed"}], existing_ids={"job-done"})
        self.assertEqual(dec.get(dec.load(rt), q_late["id"])["status"], "withdrawn")

        # Breakdown parser keeps structured choices/defaults while dropping meta filler questions
        parsed_qs, structured_qs = feature_map._parse_open_questions([
            {"question": "Which controls?", "options": ["Keyboard", "Touch", "Both"], "default": "Keyboard", "importance": "high_impact"},
            {"question": "Any success measures or non-goals?", "options": []},
        ])
        self.assertEqual(parsed_qs, ["Which controls?"])
        self.assertEqual(structured_qs[0]["options"], ["Keyboard", "Touch", "Both"])
        self.assertEqual(structured_qs[0]["importance"], "high_impact")


class ProportionalProjectClassificationRegressionTests(Isolated):
    """Regression fixtures for missing initial intake classification, draft preservation, and idempotency."""

    def _make_fake_server(self):
        class FakeSessions:
            def __init__(self):
                self.started = []

            def start(self, action, title, argv, root, env):
                run_id = f"run-{len(self.started) + 1}"
                self.started.append((action, title, list(argv), Path(root), run_id))
                return type("S", (), {"id": run_id})()

        class FakeSrv:
            def __init__(self, root):
                self.root = root
                self.bootstrap_enabled = False
                self._idempotent_projects = {}
                self.sessions = FakeSessions()

            def set_root(self, r):
                self.root = Path(r)

            def child_env(self):
                return {}

        return FakeSrv(self.home)

    def _read_started_planner_inputs(self, srv, index: int = -1) -> tuple[list[str], dict, str]:
        argv = srv.sessions.started[index][2]
        spec_file = Path(argv[argv.index("--spec-file") + 1])
        intake_file = Path(argv[argv.index("--intake-file") + 1])
        return argv, json.loads(intake_file.read_text(encoding="utf-8")), spec_file.read_text(encoding="utf-8")

    def test_simple_browser_game_fixture_resolves_to_s3_small_product(self):
        from orchestrator import scope_level
        from orchestrator.web import server as srv_mod

        srv = self._make_fake_server()
        np.save_draft({
            "answers": {
                "name": "Memory Cards",
                "platform": np.RECOMMEND,
                "pitch": "Build a simple browser memory card matching game with a move counter and timer.",
            },
            "parent": str(self.home),
            "host": "local",
            "idempotency_key": "idem-browser-game",
        })
        res = srv_mod.create_new_project(srv, {"yolo": True, "free": False})
        self.assertTrue(res["build_started"])
        self.assertEqual(res["platforms"], ["Web app"])
        argv, intake_data, spec_text = self._read_started_planner_inputs(srv)
        cls = intake_data["classification"]
        self.assertEqual(cls["scope"], "small product")
        self.assertEqual(scope_level.level(cls), "S3")
        self.assertEqual(cls["risk"], "low")
        self.assertIn("--yolo", argv)
        self.assertNotIn("--free", argv)
        self.assertIn("PLANNING DEPTH (S3, small product)", spec_text)

    def test_multiplayer_online_service_fixture_resolves_to_s4_complex_product_with_oversight(self):
        from orchestrator import scope_level
        from orchestrator.web import server as srv_mod

        srv = self._make_fake_server()
        np.save_draft({
            "answers": {
                "name": "Card Arena Online",
                "platform": "Web app, Backend / API",
                "pitch": (
                    "Create a real-time multiplayer online card game service with WebSocket rooms, "
                    "matchmaking, ranked leaderboards, reconnect recovery, and persistent player accounts."
                ),
            },
            "parent": str(self.home),
            "host": "local",
            "idempotency_key": "idem-multiplayer-service",
        })
        res = srv_mod.create_new_project(srv, {"yolo": False, "free": True})
        self.assertTrue(res["build_started"])
        self.assertEqual(res["platforms"], ["Web app", "Backend / API"])
        argv, intake_data, spec_text = self._read_started_planner_inputs(srv)
        cls = intake_data["classification"]
        self.assertEqual(cls["scope"], "complex product")
        self.assertEqual(scope_level.level(cls), "S4")
        self.assertEqual(cls["complexity"], "high")
        self.assertEqual(cls["risk"], "high")
        self.assertTrue(scope_level.needs_oversight(cls))
        self.assertNotIn("--yolo", argv)
        self.assertIn("--free", argv)
        self.assertIn("PLANNING DEPTH (S4, complex product)", spec_text)
        self.assertIn("first increment only", spec_text)
        self.assertIn("high risk", spec_text)

    def test_large_mmorpg_fixture_resolves_to_s5_large_product(self):
        from orchestrator import scope_level
        from orchestrator.web import server as srv_mod

        srv = self._make_fake_server()
        np.save_draft({
            "answers": {
                "name": "Realms of Aether",
                "platform": np.RECOMMEND,
                "pitch": (
                    "Build a 3D fantasy MMORPG with persistent open-world zones, sharded game servers, "
                    "character progression, guilds, raids, crafting, player auction house economy, and PvP."
                ),
            },
            "parent": str(self.home),
            "host": "local",
            "idempotency_key": "idem-mmorpg",
        })
        res = srv_mod.create_new_project(srv, {"yolo": True})
        self.assertTrue(res["build_started"])
        _argv, intake_data, spec_text = self._read_started_planner_inputs(srv)
        cls = intake_data["classification"]
        self.assertEqual(cls["scope"], "large product")
        self.assertEqual(scope_level.level(cls), "S5")
        self.assertEqual(cls["complexity"], "high")
        self.assertEqual(cls["risk"], "high")
        self.assertIn("PLANNING DEPTH (S5, large product)", spec_text)
        self.assertIn("a phased roadmap", spec_text)
        self.assertIn("first bounded increment only", spec_text)

        # Scope and risk stay independent: a large offline single-player open-world RPG without auth/economy/ranking is S5, not high-risk
        from orchestrator import intake
        offline_large = intake.infer_classification(
            "Build a single-player offline open-world RPG with quests, dungeons, skill trees, and world zones."
        )
        self.assertEqual((scope_level.level(offline_large), offline_large["risk"]), ("S5", "low"))

    def test_explicit_technology_stack_and_platform_choice_are_preserved_to_planner(self):
        from orchestrator.web import server as srv_mod

        srv = self._make_fake_server()
        # Pitch mentions "browser", but explicit platform choice is "iOS app" — explicit choice must win.
        np.save_draft({
            "answers": {
                "name": "Pocket Marks",
                "platform": "iOS app",
                "pitch": "Build a bookmark reader that imports exported tabs from a desktop browser.",
                "stack": "SwiftUI, SwiftData, SQLite FTS5",
                "features": "- Import HTML bookmark file\n- Offline full-text search\n- Tag filtering",
                "not": "No cloud account or server sync in v1.",
            },
            "parent": str(self.home),
            "host": "local",
            "idempotency_key": "idem-explicit-stack",
        })
        res = srv_mod.create_new_project(srv, {"yolo": True})
        self.assertEqual(res["platforms"], ["iOS app"])
        _argv, intake_data, spec_text = self._read_started_planner_inputs(srv)
        plat_answers = [a for a in intake_data["answers"] if a["id"] == "platform"]
        self.assertEqual(plat_answers[0]["answer"], "iOS app")
        self.assertIn("SwiftUI, SwiftData, SQLite FTS5", spec_text)
        self.assertIn("Offline full-text search", spec_text)
        self.assertIn("No cloud account or server sync in v1.", spec_text)

    def test_existing_imported_project_fixture_uses_codebase_proportional_scope_and_independent_risk(self):
        from orchestrator import intake, scope_level
        from orchestrator.web import server as srv_mod

        imported = self.home / "imported-service"
        (imported / "src").mkdir(parents=True)
        (imported / "src" / "auth.py").write_text("def verify_token(tok: str) -> bool:\n    return bool(tok)\n", encoding="utf-8")
        np.configure(imported, "Imported Service")

        self.assertTrue(intake.has_existing_codebase(imported))
        # Small UI tweak on imported codebase -> S1 atomic change, low risk
        c_ui = intake.infer_classification("Change the login button colour and padding", existing_codebase=True)
        self.assertEqual((scope_level.level(c_ui), c_ui["risk"]), ("S1", "low"))

        # Focused security/auth feature on imported codebase -> S2 feature, high risk (independent oversight intact)
        srv = self._make_fake_server()
        res = srv_mod._launch_initial_build(
            srv,
            imported,
            {"name": "Imported Service", "platform": "Backend / API", "pitch": "Add OAuth token refresh and role permission checks"},
            idem="idem-imported-auth",
            yolo=False,
            free=False,
        )
        self.assertTrue(res["build_started"])
        _argv, intake_data, spec_text = self._read_started_planner_inputs(srv)
        cls = intake_data["classification"]
        self.assertEqual(cls["scope"], "feature")
        self.assertEqual(scope_level.level(cls), "S2")
        self.assertEqual(cls["risk"], "high")
        self.assertTrue(scope_level.require_review(intake_data, "bug"))
        self.assertIn("PLANNING DEPTH (S2, feature)", spec_text)
        self.assertIn("high risk", spec_text)

    def test_existing_intake_survives_drafts_and_repeated_creation_does_not_duplicate_jobs(self):
        import shutil
        from orchestrator.web import server as srv_mod

        existing_intake = {
            "summary": "Custom pre-classified intake",
            "classification": {
                "intent": ["create"],
                "disciplines": ["engineering"],
                "deliverable": "working product",
                "scope": "complex product",
                "complexity": "high",
                "risk": "medium",
                "ambiguity": "clear",
            },
            "answers": [{"id": "q_sync", "question": "Sync topology?", "answer": "Authoritative room host"}],
        }
        np.save_draft({
            "answers": {"name": "Draft Preserved", "platform": "Web app", "pitch": "A simple puzzle."},
            "parent": str(self.home),
            "host": "local",
            "intake": existing_intake,
            "idempotency_key": "idem-draft-keep-1",
            "yolo": False,
            "free": True,
        })
        # Subsequent draft save (e.g. changing visibility) without passing intake keeps classification & preferences
        reloaded = np.save_draft({
            "answers": {"name": "Draft Preserved", "platform": "Web app", "pitch": "A simple puzzle."},
            "visibility": "private",
            "host": "local",
        })
        self.assertEqual(reloaded["intake"]["classification"]["scope"], "complex product")
        self.assertEqual(reloaded["idempotency_key"], "idem-draft-keep-1")
        self.assertFalse(reloaded["yolo"])
        self.assertTrue(reloaded["free"])

        if shutil.which("node"):
            composer = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "create-composer.js"
            out = subprocess.run(
                [
                    "node", "-e",
                    "const fs=require('fs'),vm=require('vm');const ctx={};ctx.globalThis=ctx;"
                    "vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),ctx);"
                    "const d=ctx.CreateComposer.cleanDraft({v:{summary:'x'},intake:{classification:{scope:'large product'}}});"
                    "console.log(JSON.stringify(d.intake));",
                    str(composer),
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(out.stdout)["classification"]["scope"], "large product")

        srv = self._make_fake_server()
        first = srv_mod.create_new_project(srv, {"idempotency_key": "idem-draft-keep-1"})
        # Duplicate request after draft was cleared must return idempotent result without starting a second job
        second = srv_mod.create_new_project(srv, {"idempotency_key": "idem-draft-keep-1"})
        self.assertTrue(first["build_started"])
        self.assertTrue(second.get("idempotent_reuse"))
        self.assertEqual(second["initial_run_id"], first["initial_run_id"])
        self.assertEqual(len(srv.sessions.started), 1)
        argv, intake_data, _spec = self._read_started_planner_inputs(srv)
        self.assertEqual(intake_data["classification"]["scope"], "complex product")
        self.assertTrue(any(a["id"] == "q_sync" for a in intake_data["answers"]))
        self.assertNotIn("--yolo", argv)
        self.assertIn("--free", argv)


