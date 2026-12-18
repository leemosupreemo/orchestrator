"""Two ways a builder's finished work was lost, found by a live tic-tac-toe run: its reply held only a JSON list, which stopped
the whole job; and it committed its own work, so nothing looked changed and the task was judged unwritten."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))

import common  # noqa: E402
import llm  # noqa: E402


class AReplyMustBeAnObjectTests(unittest.TestCase):
    def test_a_list_a_string_or_a_number_is_unreadable_like_broken_json(self):
        for reply in ('[0, 3, 1]', 'Clicked cells [0,3,1,4,2] and X won.', '```json\n["a"]\n```', '"done"', '7', 'no json here', ''):
            with self.assertRaises(json.JSONDecodeError, msg=reply):
                llm.extract_json_object(reply)

    def test_an_object_is_still_read_past_prose_and_lists(self):
        self.assertEqual(llm.extract_json_object('Cells [0,3].\n```json\n{"summary": "ok"}\n```'), {"summary": "ok"})


class ABuildersOwnCommitsAreFoldedBackTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"]):
            self.git(*args)
        self.write("a.txt", "a")
        self.commit("start")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        (self.root / name).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def test_the_work_is_uncommitted_again_with_every_file_as_it_was(self):
        before, hashes = common.head_position(self.root), common.dirty_file_hashes(self.root)
        self.write("b.txt", "new")
        self.commit("builder: add b")
        self.write("a.txt", "changed")
        self.commit("builder: change a")
        self.assertEqual(common.files_changed_between(hashes, common.dirty_file_hashes(self.root)), [])  # what was judged "no code written"
        self.assertEqual(common.fold_commits_since(before, self.root), 2)
        self.assertEqual(common.files_changed_between(hashes, common.dirty_file_hashes(self.root)), ["a.txt", "b.txt"])
        self.assertEqual(self.git("rev-parse", "HEAD"), before[0])
        self.assertEqual((self.root / "a.txt").read_text(), "changed")

    def test_nothing_new_is_left_alone(self):
        before = common.head_position(self.root)
        self.write("b.txt", "uncommitted")
        self.assertEqual(common.fold_commits_since(before, self.root), 0)
        self.assertEqual(self.git("status", "--porcelain"), "?? b.txt")

    def test_a_branch_switch_a_rewrite_or_pushed_commits_are_never_undone(self):
        before = common.head_position(self.root)
        self.git("checkout", "-q", "-b", "other")
        self.write("b.txt", "b")
        self.commit("on another branch")
        self.assertEqual(common.fold_commits_since(before, self.root), 0)
        self.git("checkout", "-q", "main")
        self.git("commit", "-q", "--amend", "-m", "rewritten")
        self.assertEqual(common.fold_commits_since(before, self.root), 0)
        before = common.head_position(self.root)
        self.write("c.txt", "c")
        self.commit("pushed")
        remote = self.root.parent / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "origin", "main")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(common.fold_commits_since(before, self.root), 0)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)


if __name__ == "__main__":
    unittest.main()
