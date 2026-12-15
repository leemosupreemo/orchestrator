"""A job's references: one list of everything attached, and one way to add, change and remove it (orchestrator/references.py)."""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import references
from tests.test_web_ui import UI_HEADERS, ServerTestCase, ui


class ReferenceRecordTests(unittest.TestCase):
    def setUp(self):
        self.job = {"job_id": "j", "external_links": [{"provider": "figma", "ref": "f1", "title": "Lobby", "url": "https://figma.test/f1"}],
                    "reference_artifacts": [
                        {"type": "text_reference", "note": "figma: Lobby", "url": "https://figma.test/f1", "path": ".orchestrator/output/j/references/figma-f1.md", "provider": "figma", "ref": "f1"},
                        {"type": "image_reference", "note": "Figma render: Lobby", "path": ".orchestrator/output/j/references/figma-f1.png", "provider": "figma", "ref": "f1"},
                        {"type": "image_reference", "path": ".orchestrator/ui/uploads/20260101-000000-abcdef-shot.png", "note": "The empty seat"}]}

    def rows(self, root=Path("/nowhere")):
        return references.records(self.job, root, root / ".orchestrator")

    def test_an_apps_item_and_its_saved_copies_are_one_reference(self):
        self.assertEqual([(r["name"], r["kind"]) for r in self.rows()], [("Lobby", "app"), ("shot.png", "file")])

    def test_older_records_keep_their_name_and_get_a_steady_id(self):
        shot = self.rows()[1]
        self.assertEqual(shot["description"], "The empty seat")
        self.assertEqual(shot["id"], self.rows()[1]["id"])

    def test_a_missing_file_says_so(self):
        self.assertIs(self.rows()[1]["available"], False)

    def test_removing_an_apps_item_takes_its_copies_and_nothing_else(self):
        self.assertTrue(references.remove(self.job, self.rows()[0]["id"]))
        self.assertEqual(self.job["external_links"], [])
        self.assertEqual([r["name"] for r in self.rows()], ["shot.png"])
        self.assertFalse(references.remove(self.job, "r-gone"))

    def test_replacing_keeps_the_id_and_the_description(self):
        rid = self.rows()[1]["id"]
        self.assertTrue(references.update(self.job, rid, source={"url": "https://x.test/a", "name": "https://x.test/a", "type": "url_reference"}))
        row = self.rows()[1]
        self.assertEqual((row["id"], row["kind"], row["description"]), (rid, "link", "The empty seat"))

    def test_the_same_thing_is_added_once(self):
        link = {"url": "https://x.test/a", "name": "a", "type": "url_reference"}
        self.assertEqual((references.add(self.job, [link, link]), references.add(self.job, [link])), (1, 0))

    def test_adding_says_what_happens_next_and_never_promises_a_restart(self):
        say = lambda status, **k: references.when_used({"status": status}, **k)
        self.assertIn("stays complete", say("completed"))
        self.assertIn("plan was made without it", say("planned"))
        self.assertIn("next one will", say("executing", running=True))
        self.assertIn("client files", say("human-needed", missing="client files"))


class JobReferenceApiTests(ServerTestCase):
    JOB = "20260101-000000-refs"

    def setUp(self):
        super().setUp()
        self.file = self.root / ".orchestrator" / "jobs" / f"{self.JOB}.json"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.save(status="planned")
        self.upload = ui.save_upload(self.root, "notes.md", b"Seats fill clockwise.")

    def save(self, **job):
        self.file.write_text(json.dumps({"job_id": self.JOB, "title": "T", "type": "feature", "plan": {"tasks": [{"title": "One"}]}, **job}))

    def job(self):
        return json.loads(self.file.read_text())

    def post(self, path, body):
        return self.request("POST", path, body=body, headers=UI_HEADERS)

    def send(self, body, tail=""):
        return self.post(f"/api/jobs/{self.JOB}/references{tail}", body)

    def test_add_edit_replace_and_remove_without_touching_the_plan_or_the_file(self):
        res, data = self.send({"uploads": [self.upload["path"]], "urls": ["https://x.test/a"], "text": "Fatal: index 9", "description": "Seat order"})
        self.assertEqual(res.status, 200, data)
        self.assertEqual([r["name"] for r in data["references"]], ["notes.md", "https://x.test/a", "Pasted text"])
        self.assertEqual({r["description"] for r in data["references"]}, {"Seat order"})
        self.assertIn("plan was made without it", data["message"])
        rid = data["references"][0]["id"]
        _, data = self.send({"name": "Seating rules", "description": ""}, f"/{rid}")
        self.assertEqual((data["references"][0]["name"], data["references"][0]["description"]), ("Seating rules", ""))
        _, data = self.send({"urls": ["https://x.test/b"]}, f"/{rid}")
        self.assertEqual((data["references"][0]["id"], data["references"][0]["url"]), (rid, "https://x.test/b"))
        _, data = self.send({}, f"/{rid}/remove")
        self.assertEqual(len(data["references"]), 2)
        self.assertTrue((self.root / self.upload["path"]).is_file())
        self.assertEqual((self.job()["status"], self.job()["plan"]), ("planned", {"tasks": [{"title": "One"}]}))
        self.assertEqual(self.server.sessions.list(), [])
        self.assertEqual(self.send({}, f"/{rid}/remove")[0].status, 404)

    def test_only_uploads_project_documents_and_web_links_are_taken(self):
        (self.root / ".orchestrator" / "project.json").write_text("{}")
        for body in ({}, {"uploads": ["../../etc/passwd"]}, {"uploads": [".orchestrator/project.json"]}, {"urls": ["file:///etc/passwd"]}, {"project_files": ["secret.txt"]}):
            self.assertEqual(self.send(body)[0].status, 400, body)
        self.assertNotIn("reference_artifacts", self.job())

    def test_one_added_during_a_run_survives_the_run_saving_the_job(self):
        with patch.object(self.server.sessions, "running_job_ids", return_value={self.JOB}):
            res, data = self.send({"uploads": [self.upload["path"]]})
            self.assertEqual((res.status, len(data["references"])), (200, 1))
            self.assertEqual(self.send({}, f"/{data['references'][0]['id']}/remove")[0].status, 409)
        self.save(status="review-needed")  # the run finishes and writes its own copy of the record
        _, page = self.request("GET", f"/api/jobs/{self.JOB}")
        self.assertEqual([r["name"] for r in page["references"]], ["notes.md"])
        self.send({"urls": ["https://x.test/a"]})
        self.assertEqual(len(self.job()["reference_artifacts"]), 2)
        self.assertEqual(references.waiting(self.root / ".orchestrator", self.JOB), [])

    def test_removing_one_that_was_still_waiting_keeps_it_gone(self):
        with patch.object(self.server.sessions, "running_job_ids", return_value={self.JOB}):
            _, data = self.send({"uploads": [self.upload["path"]]})
        _, data = self.send({}, f"/{data['references'][0]['id']}/remove")
        self.assertEqual(data["references"], [])

    def test_a_worker_the_service_did_not_start_counts_as_running(self):
        self.save(status="executing", worker_pid=os.getpid())
        self.assertIn("next one will", self.send({"urls": ["https://x.test/a"]})[1]["message"])
        self.assertNotIn("reference_artifacts", self.job())

    def test_the_prompts_read_one_added_during_a_run_and_a_revision_only_later_ones(self):
        from orchestrator.scripts import reference_artifacts
        runtime = self.root / ".orchestrator"
        job = {"job_id": self.JOB, "reference_artifacts": [{"type": "url_reference", "url": "https://x.test/first"}]}
        references.wait(runtime, job, [{"type": "url_reference", "url": "https://x.test/late"}])
        with patch.object(reference_artifacts, "OUTPUT_DIR", runtime / "output"):
            everything = reference_artifacts.reference_context(job)
            later = reference_artifacts.reference_context(job, added_since_planned=True)
        self.assertIn("/first", everything); self.assertIn("/late", everything)
        self.assertNotIn("/first", later); self.assertIn("/late", later)

    def test_a_new_job_carries_what_each_reference_is_for(self):
        params = {"type": "feature", "summary": "Add rematch", "files": [self.upload["path"]], "urls": ["https://x.test/a"], "reference_notes": {self.upload["path"]: "Seat order"}}
        argv = ui.build_new_job(params, self.root)
        self.assertIn("- notes.md: Seat order", Path(argv[argv.index("--spec-file") + 1]).read_text())
        self.assertEqual([r.get("description") for r in params["_attachments"]["refs"]], ["Seat order", None])


if __name__ == "__main__":
    unittest.main()
