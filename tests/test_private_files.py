"""private_files: whole files only, readable by this user only."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import private_files


class PrivateFilesTests(unittest.TestCase):
    def test_a_file_is_written_whole_and_private_and_its_folder_made(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "new" / "state.json"
            private_files.write_json(path, {"a": 1})
            private_files.write_json(path, {"a": 2})
            self.assertEqual(json.loads(path.read_text()), {"a": 2})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(os.listdir(path.parent), ["state.json"])          # no temporary left behind

    def test_a_failed_write_leaves_the_old_file_and_no_temporary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            private_files.write_text(path, "old")
            with patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                private_files.write_text(path, "new")
            self.assertEqual((path.read_text(), os.listdir(tmp)), ("old", ["secret"]))


if __name__ == "__main__":
    unittest.main()
