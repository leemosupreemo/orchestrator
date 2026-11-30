import tempfile
import unittest
from pathlib import Path

from orchestrator import fleet


class FleetFileTests(unittest.TestCase):
    def test_kept_privately_cleaned_and_refreshed_about_once_a_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "fleet.json"
            self.assertTrue(fleet.due(now=100.0, file=file))
            fleet.save([{"id": "a", "name": "Air", "online": True, "inventory": {"cores": 8}, "secret": "x"}, "junk"],
                       now=100.0, file=file)
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(fleet.load(file)["computers"], [{"id": "a", "name": "Air", "online": True, "inventory": {"cores": 8}}])
            self.assertFalse(fleet.due(now=130.0, file=file))
            self.assertTrue(fleet.due(now=161.0, file=file))
            fleet.save("not a list", file=file)  # ignored
            self.assertEqual(len(fleet.load(file)["computers"]), 1)
            file.write_text("{broken")
            self.assertEqual(fleet.load(file), {"at": 0, "computers": []})


if __name__ == "__main__":
    unittest.main()
