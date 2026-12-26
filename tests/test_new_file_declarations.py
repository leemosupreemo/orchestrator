"""A plan says which files it creates in one format (`new_files`), however the model spelled it; a file that isn't declared still fails.

Found by planning a tic-tac-toe request with a real model: the check wanted `creates` / `new_files`, the planner prompts gave it no
such field, and a plan that only listed its new files in `likely_files` was stopped as "stale path" and put to the person.
"""
import re
import tempfile
import unittest
from pathlib import Path

from orchestrator import living_spec

PROMPTS = Path(__file__).resolve().parents[1] / "orchestrator" / "prompts"


def task(**fields):
    return {"title": "Add the rules engine", "description": "Write the module", **fields}


def gaps(plan, spec=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "game").mkdir()
        (root / "game" / "__init__.py").write_text("")
        (root / "game" / "old.py").write_text("x = 1\n")
        return living_spec.evaluate_context_grounding(plan, spec or {}, root)


def says_missing(found, path):
    return any(path in g and "not found" in g for g in found)


class ValidDeclarationsAreRecognisedTests(unittest.TestCase):
    def check(self, **declaration):
        plan = {"summary": "A game", "tasks": [task(likely_files=["game/rules.py"], **declaration)]}
        self.assertFalse(says_missing(gaps(plan), "game/rules.py"), declaration)

    def test_every_spelling_a_model_uses_counts(self):
        self.check(new_files=["game/rules.py"])
        self.check(creates=["game/rules.py"])
        self.check(create=["game/rules.py"])
        self.check(files_to_create=["game/rules.py"])
        self.check(created_files=["game/rules.py"])
        self.check(new_files="game/rules.py")                                    # one path, not a list

    def test_the_way_the_path_is_written_does_not_matter(self):
        self.check(new_files=["./game/rules.py"])
        self.check(new_files=["/game/rules.py"])
        self.check(new_files=["game/rules.py (new)"])
        self.check(new_files=["`game/rules.py` [new file]"])
        self.check(new_files=["new: game/rules.py"])
        self.check(new_files=[{"path": "game/rules.py"}])
        self.check(new_files=[{"file": "game/rules.py", "reason": "the engine"}])

    def test_a_plan_level_declaration_covers_the_files_its_tasks_name(self):
        plan = {"summary": "A game", "new_files": ["game/rules.py"], "tasks": [task(likely_files=["game/rules.py"])]}
        self.assertFalse(says_missing(gaps(plan), "game/rules.py"))

    def test_a_declared_file_is_not_a_stale_reference(self):
        spec = {"stale_references": [{"path": "game/rules.py", "reason": "missing", "replacements": ["game/old.py"], "inspected": False}]}
        plan = {"summary": "A game", "tasks": [task(likely_files=["game/rules.py"], creates=["game/rules.py"])]}
        self.assertFalse(any("stale path" in g for g in gaps(plan, spec)))


class UndeclaredFilesStillFailTests(unittest.TestCase):
    def test_a_file_that_does_not_exist_and_is_not_declared_is_a_gap(self):
        plan = {"summary": "A game", "tasks": [task(likely_files=["game/rules.py"])]}
        self.assertTrue(says_missing(gaps(plan), "game/rules.py"))

    def test_a_declaration_covers_only_the_paths_it_names(self):
        plan = {"summary": "A game", "tasks": [task(likely_files=["game/rules.py", "game/board.py"], new_files=["game/rules.py"])]}
        found = gaps(plan)
        self.assertFalse(says_missing(found, "game/rules.py"))
        self.assertTrue(says_missing(found, "game/board.py"))

    def test_a_directory_a_pattern_or_a_neighbour_is_not_a_declaration(self):
        for declared in (["game/"], ["game/*.py"], ["game/rules_test.py"], ["rules.py"], ["game"], [""], [None], [{}], [3]):
            plan = {"summary": "A game", "tasks": [task(likely_files=["game/rules.py"], new_files=declared)]}
            self.assertTrue(says_missing(gaps(plan), "game/rules.py"), declared)

    def test_the_plain_words_create_or_new_in_a_title_are_not_a_declaration_of_another_file(self):
        plan = {"summary": "A game", "tasks": [task(title="Create the board", likely_files=["game/rules.py"])]}
        self.assertTrue(says_missing(gaps(plan), "game/rules.py"))

    def test_prose_naming_a_file_in_one_directory_says_nothing_about_the_same_name_elsewhere(self):
        def plan(text, *likely):
            return {"summary": "A game", "tasks": [task(description=text, likely_files=list(likely), files=list(likely))]}
        for text in ("Create frontend/config.py", "Create config.py", "Create backend/config.py.bak", "Create old/backend/config.py"):
            self.assertTrue(says_missing(gaps(plan(text, "backend/config.py")), "backend/config.py"), text)
        for text in ("Create backend/config.py", "Create `./backend/config.py`.", "create /backend/config.py, then use it"):
            self.assertFalse(says_missing(gaps(plan(text, "backend/config.py")), "backend/config.py"), text)
        self.assertTrue(says_missing(gaps(plan("Create frontend/config.py", "config.py")), "config.py"))  # the root file isn't that one
        self.assertFalse(says_missing(gaps({"summary": "Introduce backend/config.py for settings", "tasks": [task(likely_files=["backend/config.py"])]}), "backend/config.py"))

    def test_a_stale_path_the_plan_edits_is_still_stale(self):
        spec = {"stale_references": [{"path": "game/gone.py", "reason": "missing", "replacements": ["game/old.py"], "inspected": False}]}
        plan = {"summary": "Fix it", "tasks": [task(title="Call it in game/gone.py", likely_files=["game/gone.py"])]}
        self.assertTrue(any("stale path" in g for g in gaps(plan, spec)))

    def test_a_dotfile_keeps_its_dot(self):
        spec = living_spec.normalize({"tasks": [task(likely_files=["./.gitignore"])]}, raw_input="Update .github/ci.yml")
        self.assertEqual({e["path"] for e in spec["evidence"]}, {".gitignore", ".github/ci.yml"})

    def test_a_stale_path_is_matched_whole_not_inside_another_name(self):
        spec = {"stale_references": [{"path": "gitignore", "reason": "missing", "replacements": []}]}   # as older jobs saved it
        def stale(text, *likely):
            return any("stale path" in g for g in gaps({"summary": text, "tasks": [task(title="Set up", likely_files=list(likely))]}, spec))
        for text in ("Add build output to .gitignore", "Edit docs/gitignore", "Read gitignore.txt", "Fix my-gitignore"):
            self.assertFalse(stale(text), text)
        self.assertFalse(stale("Set up", ".gitignore"))
        self.assertTrue(stale("Edit ./gitignore, then test"))
        self.assertTrue(stale("Set up", "./gitignore"))

    def test_an_existing_file_needs_no_declaration(self):
        plan = {"summary": "Edit", "tasks": [task(likely_files=["game/old.py"])]}
        self.assertFalse(says_missing(gaps(plan), "game/old.py"))


class OneCanonicalFormatTests(unittest.TestCase):
    def test_every_spelling_is_rewritten_to_new_files_sorted_and_clean(self):
        plan = {"creates": ["./b.py"], "tasks": [task(creates=["z.py (new)", "a.py"], files_to_create=[{"path": "m.py"}]), task(), "not a task"]}
        living_spec.canonical_new_files(plan)
        self.assertEqual(plan["new_files"], ["b.py"])
        self.assertEqual(plan["tasks"][0]["new_files"], ["a.py", "m.py", "z.py"])
        self.assertNotIn("new_files", plan["tasks"][1])                              # nothing declared, nothing invented
        for holder in (plan, plan["tasks"][0]):
            self.assertFalse(set(living_spec.NEW_FILE_KEYS[1:]) & set(holder))

    def test_it_is_idempotent_and_declares_nothing_new(self):
        plan = {"tasks": [task(likely_files=["x.py"], creates=["x.py"])]}
        once = living_spec.canonical_new_files(plan)
        snapshot = repr(once)
        self.assertEqual(repr(living_spec.canonical_new_files(once)), snapshot)
        self.assertEqual(living_spec.declared_new_files(plan), {"x.py"})
        bare = living_spec.canonical_new_files({"tasks": [task(likely_files=["y.py"])]})
        self.assertEqual(living_spec.declared_new_files(bare), set())

    def test_the_gap_check_reads_the_canonical_form_too(self):
        plan = living_spec.canonical_new_files({"summary": "A game", "tasks": [task(likely_files=["game/rules.py"], creates=["game/rules.py"])]})
        self.assertFalse(says_missing(gaps(plan), "game/rules.py"))


class PlannerPromptsAskForItTests(unittest.TestCase):
    def test_every_planner_prompt_that_lists_files_has_the_field_to_declare_new_ones(self):
        for prompt in PROMPTS.glob("planner_*.md"):
            text = prompt.read_text(encoding="utf-8")
            if re.search(r'"likely_files"', text):
                self.assertIn('"new_files"', text, prompt.name)

    def test_the_feature_prompt_says_an_undeclared_missing_file_is_read_as_stale(self):
        text = (PROMPTS / "planner_feature.md").read_text(encoding="utf-8")
        self.assertIn("not in `new_files`", text)


if __name__ == "__main__":
    unittest.main()
