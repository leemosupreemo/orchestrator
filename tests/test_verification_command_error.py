"""A verification stop whose last error is a failed command line shows a plain sentence, never the command."""
import unittest
from unittest.mock import patch

from orchestrator.web import server as web_server

COMMAND = "Command '/usr/bin/python3 /work/orchestrator/scripts/review_ready.py 12' returned non-zero exit status 1."


def state(error, **outcome):
    job = {"status": "human-needed", "last_error": error,
           "review_outcome": {"unreadable_review": True, "missing_evidence": True, **outcome},
           "outcome_verification": [{"status": "unverified"}, {"status": "met"}]}
    with patch.object(web_server, "worker_alive", return_value=False):
        return web_server.job_state(job)


class VerificationCommandErrorTests(unittest.TestCase):
    def test_a_failed_command_line_is_replaced_by_a_sentence(self):
        s = state(COMMAND)
        self.assertEqual(s["label"], "Verification incomplete")
        self.assertNotIn("Command '", s["reason"])
        self.assertNotIn("review_ready.py", s["reason"])
        self.assertIn("Verifying the remaining", s["reason"])
        self.assertEqual(s["next"]["label"], "Verify")
        self.assertEqual(s["next"]["action"], "retry_verification")

    def test_a_readable_error_is_still_shown(self):
        self.assertIn("The reviewer timed out", state("The reviewer timed out after 600s.")["reason"])


if __name__ == "__main__":
    unittest.main()
