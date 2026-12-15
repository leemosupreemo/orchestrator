"""Every button the recovery policy puts on the job page does something: a server action, or a dialog of the page."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import recovery_policy, verification_status
from orchestrator.web import server

APP = Path(server.__file__).parent / "static" / "app.js"
QUESTION = {"status": "human-needed", "clarification_asker": "builder", "human_clarification_question": "Keep the old layout?"}


def finding(kind, summary, fid="P-1"):
    return {"verification": {"status": "concerns", "findings": [{"id": fid, "kind": kind, "summary": summary}]}}


def dialogs():
    source = APP.read_text(encoding="utf-8")
    body = source[source.index("const dialogs = {"):]
    return set(re.findall(r"^  (?:async )?(\w+)\(", body[:body.index("\n};")], re.M))


class RecoveryActionTests(unittest.TestCase):
    def escalation(self, root=None, **job):
        return recovery_policy.build_recovery_policy({"job_id": "j", "status": "human-needed", **job}, root=root)["escalations"][0]

    def test_every_action_offered_is_one_that_runs(self):
        kinds = ("sign_in", "usage_limit", "git_lock", "disk_full", "tool", "write_access", "simulator", "job_work", "missing_source",
                 "computer_unavailable", "human_decision", "scope_change", "provide_evidence", "unheard_of")
        cases = [{"blocker": {"kind": k, "key": "x", "title": k, "detail": "What to do.", **more}}
                 for k in kinds for more in ({}, {"provider": "claude", "name": "Claude"}, {"provider": "ai", "name": "the AI tool"})]
        cases += [finding("external_prerequisite", s) for s in ("Original textures are missing", "Spawn evidence is required", "An Apple account")]
        cases += [finding("human_decision", "Which layout?"), {**finding("human_decision", "Which layout?"), "status": "planned"}, QUESTION, {}]
        known = set(server.ACTIONS) | dialogs()
        self.assertIn("answer", dialogs())
        offered = {verification_status.RETRY["action"]}
        with tempfile.TemporaryDirectory() as tmp:
            for case in cases:
                for root in (None, Path(tmp)):
                    policy = recovery_policy.build_recovery_policy({"job_id": "j", "status": "human-needed", **case}, root=root)
                    for e in policy["escalations"]:
                        self.assertTrue(e["user_action"], case)
                        if e["primary_action"]:
                            offered.add(e["primary_action"]["action"])
        self.assertLessEqual(offered, known)
        self.assertLessEqual({"ai_connect", "confirm_prerequisite", "answer"}, offered)

    def test_sign_in_names_what_to_sign_in_to_or_offers_no_button(self):
        blocker = {"kind": "sign_in", "key": "claude", "title": "Claude sign-in expired", "detail": "Sign in again."}
        self.assertEqual(self.escalation(blocker={**blocker, "provider": "claude", "name": "Claude"})["primary_action"],
                         {"action": "ai_connect", "label": "Sign in to Claude", "params": {"provider": "claude", "name": "Claude"}})
        self.assertIsNone(self.escalation(blocker={**blocker, "provider": "ai", "name": "the AI tool"})["primary_action"])

    def test_a_usage_limit_says_it_resumes_by_itself(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(recovery_policy.blockers, "is_cleared", return_value=False):
            e = self.escalation(Path(tmp), blocker={"kind": "usage_limit", "key": "usage", "title": "AI usage limit reached", "detail": "x", "until": 4e9})
        self.assertIsNone(e["primary_action"])
        self.assertIn("resumes by itself", e["user_action"])

    def test_a_decision_is_offered_only_while_there_is_a_question_to_answer(self):
        self.assertEqual(self.escalation(**finding("human_decision", "Which layout?"))["primary_action"]["action"], "answer")
        self.assertIsNone(self.escalation(**{**finding("human_decision", "Which layout?"), "status": "planned"})["primary_action"])

    def test_the_button_carries_what_its_action_needs(self):
        source = APP.read_text(encoding="utf-8")
        start = source.index("function recoveryPolicyHtml(")
        policy = recovery_policy.build_recovery_policy({"job_id": "j", "status": "human-needed", **finding("external_prerequisite", "Original textures are missing")})
        script = ("const esc = String, act = (a, p) => `${a} ${JSON.stringify(p)}`;\n" + source[start:source.index("\n}\n", start) + 3]
                  + f"\nconsole.log(recoveryPolicyHtml({json.dumps(policy)}, 'j'));")
        html = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertIn('confirm_prerequisite {"job":"j","id":"P-1"}', html)


if __name__ == "__main__":
    unittest.main()
