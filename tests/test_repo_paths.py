"""A file's path is written one way everywhere, and a dotfile keeps its dot."""
import re
import unittest

from orchestrator import boundaries, features, job_overlap, repo_paths, scope_check


class RepoPathTests(unittest.TestCase):
    def test_only_what_leads_to_the_project_is_taken_off(self):
        for given, wanted in {".gitignore": ".gitignore", "./.gitignore": ".gitignore", " ././a/b.py ": "a/b.py", "/a.py": "a.py",
                              ".github/ci.yml": ".github/ci.yml", "../out.py": "../out.py", "": ""}.items():
            self.assertEqual(repo_paths.clean(given), wanted, given)
        self.assertEqual(repo_paths.clean(None), "")

    def test_a_path_is_found_only_when_named_whole(self):
        for text, path, found in (("edit .gitignore.", ".gitignore", True), ("edit `./.gitignore`", ".gitignore", True), ("edit .gitignore", "gitignore", False),
                                  ("a/b.py", "b.py", False), ("b.py.bak", "b.py", False), ("see b.py, then", "b.py", True)):
            self.assertEqual(bool(re.search(repo_paths.pattern(path), text)), found, (text, path))

    def test_every_check_that_compares_files_knows_a_dotfile(self):
        self.assertTrue(scope_check.planned(".gitignore", ["./.gitignore"]))
        self.assertTrue(scope_check.planned(".github/ci.yml", [".github/"]))
        self.assertEqual(job_overlap.planned_files({"plan": {"likely_files": [".gitignore", "./a.py"]}}), {".gitignore", "a.py"})
        self.assertEqual(features._paths(".github/ci.yml\n./a.py"), [".github/ci.yml", "a.py"])
        self.assertTrue(boundaries._glob(".github/ci.yml", ".github/"))


if __name__ == "__main__":
    unittest.main()
