"""The app's side of saved workflows and project learning: who may do what, and that a chosen workflow reaches the job."""
import dataclasses
import json
import unittest
from unittest.mock import patch

from orchestrator import project_learning, workflows
from orchestrator.web import server as ui
from tests.test_web_ui import UI_HEADERS, ServerTestCase

MINE = {"name": "Tidy the docs", "instructions": "Compare docs with code."}


class GuidanceApi(ServerTestCase):
    def post(self, path, body):
        return self.request("POST", f"/api/{path}", body=body, headers=UI_HEADERS)

    def listed(self, scope):
        return [w["id"] for w in self.request("GET", "/api/workflows")[1]["workflows"] if w["scope"] == scope]

    def test_a_workflow_is_saved_changed_and_deleted_from_the_page(self):
        self.assertEqual(self.post("workflows", {"scope": "project", "workflow": MINE})[0].status, 201)
        self.assertEqual(self.listed("project"), ["tidy-the-docs"])
        res, refused = self.post("workflows", {"scope": "project", "workflow": MINE})
        self.assertEqual(res.status, 400)
        self.assertIn("already a workflow", refused["error"])
        self.assertEqual(self.post("workflows/delete", {"scope": "project", "id": "tidy-the-docs"})[0].status, 200)
        self.assertEqual(self.listed("project"), [])

    def test_a_member_sees_the_projects_but_not_the_owners_own_and_changes_neither(self):
        self.post("workflows", {"scope": "project", "workflow": MINE})
        self.post("workflows", {"scope": "personal", "workflow": {**MINE, "name": "Private one"}})
        with patch.object(ui.UIHandler, "_is_owner", lambda self: False):
            self.assertEqual((self.listed("project"), self.listed("personal")), (["tidy-the-docs"], []))
            for path, body in (("workflows", {"scope": "project", "workflow": {**MINE, "name": "B"}}), ("workflows/delete", {"scope": "project", "id": "tidy-the-docs"}),
                               ("learning/promote", {"id": "x", "text": "y"}), ("learning/remove", {"id": "x"}), ("learning/settle", {"id": "x"}),
                               ("runs", {"action": "new_job", "params": {"summary": "x", "workflow": "personal:private-one"}})):
                self.assertEqual(self.post(path, body)[0].status, 403, path)
            self.assertEqual(self.request("GET", "/api/learning")[1]["suggestions"], [])

    def test_a_bare_name_reaches_only_what_the_person_may_use(self):
        self.post("workflows", {"scope": "personal", "workflow": {**MINE, "name": "Private one"}})
        self.post("workflows", {"scope": "personal", "workflow": {**MINE, "name": "Release check"}})   # the same name as a built-in one
        chosen = []
        action = dataclasses.replace(ui.ACTIONS["new_job"], build=lambda params, root: chosen.append(params["workflow"]) or ["true"])

        def start(ref):
            return self.post("runs", {"action": "new_job", "params": {"summary": f"{ref} {len(chosen)}", "workflow": ref}})[0].status
        with patch.dict(ui.ACTIONS, {"new_job": action}):
            start("release-check")
            with patch.object(ui.UIHandler, "_is_owner", lambda self: False):
                self.assertEqual(start("private-one"), 400)
                start("release-check")
        self.assertEqual(chosen, ["personal:release-check", "builtin:release-check"])

    def test_a_lesson_that_no_longer_applies_is_said_in_words(self):
        self.assertEqual(self.request("GET", "/api/learning")[1], {"suggestions": []})
        res, said = self.post("learning/promote", {"id": "gone", "text": "Do it"})
        self.assertEqual((res.status, said["error"]), (400, "That suggestion no longer applies."))


if __name__ == "__main__":
    unittest.main()
