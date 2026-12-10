from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))

from orchestrator import reuse_brief as R  # noqa: E402

DEFS = [
    ("src/scoring.py", 3, "score_player"),
    ("src/scoring.py", 10, "rank_players"),
    ("src/scoring.py", 20, "ScoreService"),
    ("src/scoring.py", 30, "round_score"),
    ("src/scoring.py", 40, "score_history"),
    ("src/dates.py", 1, "format_date"),
    ("web/board.ts", 5, "renderBoard"),
    ("src/payments.py", 7, "charge_card"),
]


class TokenTests(unittest.TestCase):
    def test_names_split_at_underscores_and_capitals_and_endings_are_trimmed(self):
        self.assertEqual(R.tokens("rankPlayers"), R.tokens("rank_players"))
        self.assertEqual(R.tokens("rankPlayers"), {"rank", "player"})
        self.assertEqual(R.tokens("Ranking scores"), R.tokens("rank score"))

    def test_filler_and_short_words_are_dropped(self):
        self.assertEqual(R.tokens("Add a new feature for the user to make it work"), set())


class RankTests(unittest.TestCase):
    def test_definitions_sharing_words_with_the_task_come_back_best_first(self):
        got = R.rank(DEFS, "Global leaderboard ranking players by score")
        self.assertEqual(got[0]["name"], "rank_players")  # matches both ranking and player
        self.assertNotIn("charge_card", [g["name"] for g in got])
        self.assertNotIn("format_date", [g["name"] for g in got])

    def test_nothing_related_means_nothing_suggested(self):
        self.assertEqual(R.rank(DEFS, "Rotate the log files nightly"), [])

    def test_a_definition_in_a_file_the_plan_changes_ranks_higher(self):
        defs = [("src/a.py", 1, "score_value"), ("src/b.py", 1, "score_value")]
        self.assertEqual(R.rank(defs, "score", ["src/b.py"])[0]["path"], "src/b.py")
        self.assertEqual(R.rank(defs, "score", ["src/"])[0]["path"], "src/a.py")  # a directory plan covers both: stable order

    def test_one_file_cannot_fill_the_list(self):
        got = R.rank(DEFS, "score player ranking history round")
        self.assertLessEqual(sum(1 for g in got if g["path"] == "src/scoring.py"), R.PER_FILE)

    def test_the_list_is_capped(self):
        many = [(f"src/f{i}.py", 1, f"score_helper_{i}") for i in range(30)]
        self.assertEqual(len(R.rank(many, "score helper")), R.LIMIT)


class MergeTests(unittest.TestCase):
    def test_each_tasks_suggestions_join_the_jobs_once(self):
        a = {"name": "rank_players", "path": "src/scoring.py", "line": 10}
        b = {"name": "format_date", "path": "src/dates.py", "line": 1}
        self.assertEqual(R.merge(None, [a]), [a])
        self.assertEqual(R.merge([a], [{**a, "line": 99}, b]), [a, b])  # the same definition again is not added twice
        self.assertEqual(R.merge([a], None), [a])
        self.assertEqual(R.merge(None, None), [])

    def test_it_does_not_change_what_it_was_given(self):
        known = [{"name": "x_helper", "path": "a.py", "line": 1}]
        R.merge(known, [{"name": "y_helper", "path": "b.py", "line": 1}])
        self.assertEqual(len(known), 1)


class TaskTextAndBlockTests(unittest.TestCase):
    def test_the_task_text_gathers_title_summary_and_criteria(self):
        job = {"title": "Leaderboard", "plan": {"summary": "Rank everyone", "acceptance_criteria": ["Shows top ten", {"text": "Ties share a rank"}]}}
        text = R.task_text(job)
        for part in ("Leaderboard", "Rank everyone", "Shows top ten", "Ties share a rank"):
            self.assertIn(part, text)

    def test_the_block_names_each_suggestion_and_says_it_is_a_guess(self):
        block = R.prompt_block([{"name": "rank_players", "path": "src/scoring.py", "line": 10}])
        self.assertIn("### EXISTING CODE TO REUSE", block)
        self.assertIn("`rank_players` (src/scoring.py:10)", block)
        self.assertIn("It is a guess", block)
        self.assertTrue(block.endswith("\n\n"))

    def test_there_is_no_block_when_there_is_nothing_to_say(self):
        self.assertEqual(R.prompt_block([]), "")

    def test_planned_files_that_already_exist_are_called_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "src").mkdir()
            (Path(tmp) / "src" / "scoring.py").write_text("x = 1\n")
            block = R.prompt_block([], Path(tmp), ["src/scoring.py", "src/new_file.py"])
            self.assertIn("src/scoring.py", block)
            self.assertNotIn("new_file", block)


class RepositoryTests(unittest.TestCase):
    """The git half, in a throwaway repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)
        (self.root / "src").mkdir()
        (self.root / "tests").mkdir()
        (self.root / "src" / "scoring.py").write_text("def rank_players(scores):\n    return sorted(scores)\n\n\nclass ScoreService:\n    pass\n\n\n    def method_inside(self):\n        pass\n")
        (self.root / "tests" / "test_scoring.py").write_text("def rank_players_test_helper():\n    pass\n")
        (self.root / "notes.md").write_text("def rank_players_in_docs():\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base"], cwd=self.root, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_index_has_top_level_source_definitions_only_including_uncommitted_files(self):
        (self.root / "src" / "fresh.py").write_text("def brand_new_helper():\n    pass\n")  # untracked: an earlier task in the same job
        names = {(p, n) for p, _, n in R.index(self.root)}
        self.assertEqual(names, {("src/scoring.py", "rank_players"), ("src/scoring.py", "ScoreService"), ("src/fresh.py", "brand_new_helper")})

    def test_candidates_for_a_job_find_the_existing_helper(self):
        job = {"title": "Leaderboard", "plan": {"summary": "Rank the players", "likely_files": ["src/scoring.py"]}}
        got = R.candidates(self.root, job)
        self.assertEqual([g["name"] for g in got][:1], ["rank_players"])
        self.assertEqual(got[0]["line"], 1)

    def test_outside_a_repository_there_is_simply_no_index(self):
        with tempfile.TemporaryDirectory() as plain:
            self.assertEqual(R.index(Path(plain)), [])


class SimplicityPolicyTests(unittest.TestCase):
    def test_every_role_gets_the_preference_order_and_the_guard_rails(self):
        for role in ("planner", "builder", "debug"):
            block = R.simplicity_block(role)
            self.assertIn("### SIMPLICITY", block, role)
            for part in ("1. Reuse existing functionality.", "2. Extend or modify", "3. Replace an inadequate implementation",
                         "4. Create something new only when", "This is a preference, not a rule", "Keep one source of truth",
                         "not a line, file, function or abstraction count",
                         "Never trade away functionality, tests, security or maintainability"):
                self.assertIn(part, block, (role, part))
            self.assertTrue(block.startswith("\n\n<!-- ctx:begin") and block.rstrip().endswith("<!-- ctx:end -->"))

    def test_only_the_planner_is_asked_to_justify_material_additions_and_never_for_ordinary_changes(self):
        planner, builder = R.simplicity_block("planner"), R.simplicity_block("builder")
        for kind in ("layer or abstraction", "service or dependency", "setting or configuration", "second source of truth",
                     "parallel workflow", "compatibility layer or fallback"):
            self.assertIn(kind, planner)
        self.assertIn("needs no such sentence", planner)
        self.assertIn("don't add justification text", planner)
        self.assertNotIn("material addition* is", builder)
        self.assertIn("read your own `git diff`", builder)
        self.assertNotIn("read your own `git diff`", planner)

    def test_a_correction_is_told_to_reconsider_instead_of_piling_on_workarounds(self):
        job = {"correction_budget": {"total_attempts": 1, "history": [{"kind": "implementation", "is_baseline": False}]}}
        self.assertTrue(R.corrective(job))
        self.assertTrue(R.corrective({"iteration": 2}))
        # Started but not finished, interrupted by the provider, or only a baseline: nothing has failed to settle it yet.
        started = {"total_attempts": 1, "active_attempt": {"kind": "debug"}, "history": [{"kind": "baseline", "is_baseline": True}]}
        interrupted = {"history": [{"kind": "implementation", "is_baseline": False, "resource_interrupted": True}]}
        for fresh in (None, {}, {"iteration": 1}, {"correction_budget": started}, {"correction_budget": interrupted}):
            self.assertFalse(R.corrective(fresh), fresh)
        self.assertIn("Don't add another workaround", R.simplicity_block("builder", job))
        self.assertIn("Don't add another workaround", R.simplicity_block("debug", job))
        self.assertNotIn("Don't add another workaround", R.simplicity_block("builder", {}))
        self.assertNotIn("Don't add another workaround", R.simplicity_block("planner", job))   # a re-plan is not a fix attempt


class SimplicityReachesTheActualPromptsTests(unittest.TestCase):
    """The prompts as assembled by the real code paths, not the policy text on its own."""

    def builder_prompt(self, job):
        import run_builder
        captured = {}

        def fake_run_llm(model, prompt, **_kw):
            captured["prompt"] = prompt
            raise RuntimeError("stop after the prompt is built")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_path = root / "j.json"
            job_path.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(run_builder, "run_llm", side_effect=fake_run_llm), \
                 patch.object(run_builder, "OUTPUT_DIR", root / "out"), patch.object(run_builder, "ROOT", root), \
                 patch.object(run_builder, "require_build_space"), \
                 patch.object(run_builder, "resolve_builder_model", return_value="claude-opus-4-8"):
                with self.assertRaises(RuntimeError):
                    run_builder.run_builder(job_path)
        return captured["prompt"]

    def job(self, kind, **extra):
        plan = {"summary": "Rename the label", "likely_files": ["src/label.py"], "acceptance_criteria": ["The label reads Save"]}
        return {"job_id": "j-s", "type": kind, "title": "Rename the label", "plan": plan, **extra}

    def test_every_builder_path_carries_the_policy_and_keeps_its_test_discipline(self):
        for kind in ("feature-plan", "bug-fix", "quick-fix", "infrastructure"):
            prompt = self.builder_prompt(self.job(kind))
            self.assertIn("### SIMPLICITY", prompt, kind)
            self.assertIn("read your own `git diff`", prompt, kind)
            self.assertNotIn("Don't add another workaround", prompt, kind)       # a first attempt is not a correction
        feature = self.builder_prompt(self.job("feature-plan"))
        self.assertIn("MANDATORY TEST-DRIVEN DEVELOPMENT", feature)   # simplicity never replaces the test requirement
        self.assertIn("EXISTING CODE", feature + "EXISTING CODE")

    def test_a_corrective_builder_attempt_is_told_to_reconsider_the_approach(self):
        for kind in ("feature-plan", "bug-fix"):
            prompt = self.builder_prompt(self.job(kind, correction_budget={"history": [{"kind": "implementation", "is_baseline": False}]}))
            self.assertIn("Don't add another workaround on top of it", prompt, kind)

    def test_the_debug_prompt_carries_the_policy_and_asks_for_a_rethink_after_failed_attempts(self):
        import debug_job
        for iteration, expected in ((0, False), (1, True)):   # the loop counts this attempt before it proposes: 1st, then 2nd
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "job.json"
                path.write_text(json.dumps({"job_id": "j-d", "type": "bug-fix", "status": "debugging", "debug_phase": "propose",
                                            "reviewer": "claude-sonnet-4-6", "iteration": iteration, "plan": {}}))
                out_dir = Path(tmp) / "output"
                proposal = json.dumps({"evidence": "e", "hypothesis": "h", "confidence": 0.9, "action": "patch", "files_changed": [],
                                       "targeted_tests": [], "implementation_plan": "p", "expected_signal": "s",
                                       "stop_condition": "c", "summary": "s"})
                with patch.object(debug_job, "OUTPUT_DIR", out_dir), patch.object(debug_job, "run_implement"), \
                     patch.object(debug_job, "run_llm", return_value=(proposal, "claude-sonnet-4-6", "sess")):
                    debug_job.run_debug_iteration(path)
                saved = json.loads(path.read_text())
                prompt = (out_dir / "j-d" / f"iter_{saved['iteration']}" / "prompt.md").read_text(encoding="utf-8")
            self.assertIn("### SIMPLICITY", prompt)
            self.assertEqual("Don't add another workaround" in prompt, expected, iteration)

    def test_the_quick_planner_is_given_the_policy_without_a_justification_ritual(self):
        import new_job
        seen = {}

        def fake(model, prompt, **_kw):
            seen["prompt"] = prompt
            return json.dumps({"tasks": [{"title": "Rename"}]}), "m", "sid"

        with patch.object(new_job, "run_llm", side_effect=fake):
            new_job.fast_track_quick_plan("Rename the Save button", planner="auto", allowed_models=None)
        self.assertIn("### SIMPLICITY", seen["prompt"])
        self.assertIn("needs no such sentence", seen["prompt"])


class PlanReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src" / "scoring.py").write_text("def top_photo_scores(limit):\n    return []\n")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.root, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, files, title="Render top photo scores leaderboard", description="List the best scores"):
        return {"summary": title, "tasks": [{"title": title, "description": description, "likely_files": files}]}

    def test_a_change_inside_existing_files_gets_no_review_overhead(self):
        self.assertEqual(R.plan_review_block(self.root, self.plan(["src/scoring.py"])), "")
        self.assertEqual(R.plan_review_block(self.root, self.plan(["src/scoring.py", "tests/test_scoring.py"])), "")   # a new test is not an addition
        self.assertEqual(R.plan_review_block(self.root, {}), "")
        self.assertEqual(R.plan_review_block(self.root, None), "")

    def test_a_new_file_beside_code_that_already_does_it_is_pointed_out_as_a_hint(self):
        block = R.plan_review_block(self.root, self.plan(["src/photo_leaderboard.py"]))
        self.assertIn("### WHAT THE PLAN ADDS", block)
        self.assertIn("New file `src/photo_leaderboard.py`; the project already has `top_photo_scores` (src/scoring.py:1)", block)
        self.assertIn("not proof that anything duplicates it", block)

    def test_a_genuinely_new_file_is_listed_without_blame(self):
        block = R.plan_review_block(self.root, self.plan(["src/payment_gateway.py"], title="Charge the saved card"))
        self.assertIn("New file `src/payment_gateway.py`; nothing with matching names was found", block)

    def test_new_dependencies_and_configuration_are_surfaced(self):
        block = R.plan_review_block(self.root, self.plan(["package.json", "src/feature_flags.py", "src/settings_screen.py"], title="Charge the saved card"))
        self.assertIn("New dependency or build settings: package.json", block)
        self.assertIn("New configuration or settings: src/feature_flags.py, src/settings_screen.py", block)

    def test_a_single_shared_word_is_not_enough_to_call_something_a_duplicate(self):
        block = R.plan_review_block(self.root, self.plan(["src/photo_gallery.py"], title="Show the gallery", description="Grid of thumbnails"))
        self.assertIn("nothing with matching names was found", block)
        self.assertNotIn("top_photo_scores", block)


if __name__ == "__main__":
    unittest.main()
