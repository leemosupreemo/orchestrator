"""Adding what a stopped job was missing opens the right way on (orchestrator/resource_recovery.py), and a job's uploads are on whichever
computer works on it (orchestrator/job_files.py)."""
import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

from orchestrator import blockers, job_files, job_sync, local_references as local, oversight, references, resource_recovery as recovery, state_ref
from orchestrator.web import server
from tests.test_job_sync import TwoComputers
from tests.test_local_references import Folders
from tests.test_web_ui import ServerTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))

TEXTURES = {"id": "P-TEX", "kind": "external_prerequisite", "requirement_ids": ["FR-1"],
            "summary": "128 converted textures are missing. An authorized DAoC client source is required."}
NPCS = {"id": "P-NPC", "kind": "external_prerequisite", "requirement_ids": ["FR-2"],
        "summary": "NPC verification incomplete: a spawn dump is required."}
CLIENT = {"url": "https://x.test/client", "name": "DAoC client", "description": "Original textures"}


def job(*findings, **more):
    return {"job_id": "j1", "title": "CamelotHills", "type": "feature-plan", "status": "human-needed",
            "plan": {"tasks": [{"title": "Textures", "requirement_ids": ["FR-1"]}, {"title": "NPCs", "requirement_ids": ["FR-2"]}]},
            "verification": {"status": "concerns", "findings": [dict(f) for f in findings]}, **more}


class NextMoveTests(ServerTestCase):
    def state(self, record):
        return server.job_state(record, self.root)

    def test_what_was_added_answers_only_what_it_is_for(self):
        record = job(TEXTURES, NPCS)
        self.assertEqual(self.state(record)["next"]["action"], "confirm_prerequisite")
        references.add(record, [CLIENT])
        self.assertEqual([p["id"] for p in blockers.unresolved_external_prerequisites(record)], ["P-NPC"])
        shown = self.state(record)
        self.assertEqual((shown["next"]["action"], shown["next"]["label"]), ("resume", "Resume work"))
        self.assertIn("checked again: 128 converted textures", shown["reason"])
        self.assertIn("Still missing: NPC verification", shown["reason"])

    def test_with_nothing_else_missing_work_resumes_and_it_is_said_once(self):
        record = job(TEXTURES)
        references.add(record, [CLIENT])
        shown = self.state(record)
        self.assertEqual((shown["label"], shown["next"]), ("Ready to continue", {"action": "confirm_prerequisite", "label": "Resume work"}))
        recovery.taken_up(record)
        self.assertNotEqual(self.state(record)["label"], "Ready to continue")  # what stops it next is what it says
        self.assertEqual(blockers.unresolved_external_prerequisites(record), [])

    def test_something_unrelated_or_shared_by_both_decides_nothing(self):
        for ref in ({"url": "https://x.test", "name": "Style guide"}, {"url": "https://x.test", "name": "CamelotHills verification notes"}):
            record = job(TEXTURES, NPCS)
            references.add(record, [ref])
            self.assertEqual(len(blockers.unresolved_external_prerequisites(record)), 2, ref)
        record = job({**TEXTURES, "summary": "An App Store account and its license key are needed"})
        references.add(record, [{"url": "https://x.test", "name": "App Store license"}])
        self.assertEqual(len(blockers.unresolved_external_prerequisites(record)), 1)  # signing in isn't a file

    def test_saying_later_what_it_is_for_counts_and_removing_it_brings_the_blocker_back(self):
        record = job(TEXTURES)
        references.add(record, [{"url": "https://x.test/a", "name": "Folder"}])
        rid = record["reference_artifacts"][0]["id"]
        self.assertEqual(len(blockers.unresolved_external_prerequisites(record)), 1)
        references.update(record, rid, description="the original DAoC client")
        self.assertEqual(blockers.unresolved_external_prerequisites(record), [])
        references.remove(record, rid)
        self.assertEqual(len(blockers.unresolved_external_prerequisites(record)), 1)

    def test_a_question_for_the_person_still_comes_first(self):
        record = job(TEXTURES, {"id": "D", "kind": "human_decision", "summary": "Which set?"})
        references.add(record, [CLIENT])
        self.assertEqual(self.state(record)["next"]["action"], "answer")

    def test_a_plan_made_without_it_is_updated_and_its_approval_is_not_touched(self):
        record = job(verification={"status": "approved"}, completed_task_indices=[0])
        record["plan"]["assumptions"] = ["No authorized local client source is available to regenerate the textures; blocked.",
                                         "The client screen keeps its layout."]
        oversight.approve(record, "person")
        before = json.dumps([record["plan"], record["plan_approval"], record["completed_task_indices"]])
        references.add(record, [CLIENT])
        shown = self.state(record)
        self.assertEqual((shown["next"]["action"], shown["next"]["label"]), ("revise", "Update plan"))
        self.assertIn("No authorized local client source", shown["next"]["params"]["change"])
        self.assertTrue(shown["next"]["params"]["corrective"])
        self.assertEqual(json.dumps([record["plan"], record["plan_approval"], record["completed_task_indices"]]), before)
        recovery.planned(record)
        self.assertNotEqual((self.state(record)["next"] or {}).get("action"), "revise")

    def test_everything_built_only_checks_again(self):
        record = job(TEXTURES, NPCS, completed_task_indices=[0, 1])
        references.add(record, [CLIENT])
        self.assertEqual(self.state(record)["next"]["action"], "retry_verification")

    def test_adding_it_through_the_page_says_what_it_opened_and_starts_nothing(self):
        path = self.root / ".orchestrator" / "jobs" / "j1.json"
        path.write_text(json.dumps(job(TEXTURES, NPCS)))
        said = server.change_references(self.root, "j1", {"urls": ["https://x.test/daoc"], "description": "DAoC client textures"})["message"]
        self.assertIn("Still missing: NPC", said)
        self.assertEqual(json.loads(path.read_text())["status"], "human-needed")


    def confirm(self, record, *, ready=True):
        import job_actions
        path = self.root / ".orchestrator" / "jobs" / "j1.json"
        path.write_text(json.dumps(record))
        with patch.object(job_actions, "ROOT", self.root), patch.object(job_actions, "run_script", return_value=0) as run, \
                patch("model_router.local_machine_permitted", return_value=True), patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True), \
                patch("orchestrator.opencode_providers.has_available_route", return_value=ready):
            self.assertEqual(job_actions.confirm_prerequisite(path), 0)
        return json.loads(path.read_text()), run

    def test_resume_work_carries_on_and_keeps_what_is_finished(self):
        record = job(TEXTURES, completed_task_indices=[0])
        references.add(record, [CLIENT])
        saved, run = self.confirm(record)
        self.assertEqual((run.call_args.args[0], run.call_args.args[1][1:]), ("worker_run.py", ["--resume"]))
        self.assertEqual((saved["completed_task_indices"], saved["plan"]), ([0], record["plan"]))

    def test_resume_work_that_has_to_wait_for_an_ai_is_still_offered(self):
        record = job(TEXTURES, completed_task_indices=[0])
        references.add(record, [CLIENT])
        saved, run = self.confirm(record, ready=False)
        run.assert_not_called()
        self.assertEqual(self.state(saved)["next"]["label"], "Resume work")


class StableIdTests(Folders):
    def record(self):
        local.allow(str(self.game))
        record = {"job_id": "j1", "type": "feature-plan", "plan": {"tasks": [{"title": "a", "references": ["DAoC"]}, {"title": "b"}]}}
        references.add(record, [self.ref()])
        return record

    def test_a_renamed_reference_is_still_the_one_its_task_needs(self):
        record = self.record()
        rid = record["reference_artifacts"][0]["id"]
        oversight.approve(record, "person")
        references.update(record, rid, name="Game files")
        self.assertEqual(record["plan"]["tasks"][0]["references"], [rid])
        self.assertEqual([len(local.needed(record, n)) for n in (1, 2)], [1, 0])
        self.assertTrue(oversight._covers_now(record["plan_approval"], record, None))

    def test_another_folder_with_the_same_name_is_not_confused_with_it(self):
        record = self.record()
        references.add(record, [self.ref("Air", "/Users/me/Old/DAoC")])
        first, second = record["reference_artifacts"]
        self.assertEqual(record["plan"]["tasks"][0]["references"], [first["id"]])
        self.assertIn(first, local.needed(record, 1))
        self.assertIn(second, local.needed(record, 2))  # no task names it, so every task needs it

    def test_prompts_give_the_id(self):
        ref = self.record()["reference_artifacts"][0]
        self.assertIn(ref["id"], local.prompt_line(ref))
        self.assertEqual(local.named_in(local.prompt_line(ref), self.project), [self.game])

    def test_work_for_another_computer_offers_to_continue_there(self):
        record = {"job_id": "j1", "type": "quick-fix", "status": "human-needed", "last_error": "Task 1: needs it", "stopped_for_reference": True}
        references.add(record, [self.ref("Air", "/Users/me/Games/Other")])
        shown = server.job_state(record, self.project)
        self.assertEqual(shown["next"], {"action": "continue_on", "label": "Continue on Air", "params": {"computer": "Air", "then": "resume"}})
        local.allow(str(self.game))
        references.locate(record, record["reference_artifacts"][0]["id"], self.ref())
        self.assertEqual(server.job_state(record, self.project)["next"]["label"], "Resume work")


class UploadsFollowTheJobTests(TwoComputers):
    PATH = ".orchestrator/ui/uploads/20261215-101010-abcdef-notes.md"

    def setUp(self):
        super().setUp()
        self.file = self.root["studio"] / self.PATH
        self.file.parent.mkdir(parents=True)
        self.file.write_text("spawn table")
        self.ref = {"path": self.PATH, "name": "notes.md", "type": "text_reference"}
        self.sha = hashlib.sha256(b"spawn table").hexdigest()

    def take(self):
        server.import_remote_job(self.root["laptop"], {"job": self.remote_entry(), "source_machine_name": "Studio"})
        return self.read_job("laptop")[0]

    def test_an_upload_arrives_with_the_job_and_is_stored_once(self):
        self.job("studio", reference_artifacts=[self.ref])
        self.job("studio", "job-2", reference_artifacts=[self.ref])
        self.sync("studio")
        self.assertEqual(state_ref.files(self.root["studio"], state_ref.fetched(self.root["studio"]), job_files.FILES_DIR), [f"job-files/{self.sha}"])
        self.sync("laptop")
        taken = self.take()
        self.assertEqual((self.root["laptop"] / self.PATH).read_text(), "spawn table")
        self.assertEqual(job_files.missing(self.root["laptop"], taken), "")
        self.assertEqual(self.sync("studio")["outcome"], "idle")

    def test_one_not_sent_yet_is_explained_then_comes_with_a_later_sync(self):
        self.job("studio", reference_artifacts=[self.ref])
        with patch.object(job_files, "to_share", return_value={}):
            self.sync("studio")
        self.sync("laptop")
        said = job_files.missing(self.root["laptop"], self.take())
        self.assertIn("attached on Studio, hasn't arrived here yet", said)
        self.sync("studio")
        self.sync("laptop")
        self.assertTrue((self.root["laptop"] / self.PATH).is_file())

    def test_changed_contents_links_and_other_paths_are_never_written(self):
        laptop = self.root["laptop"]
        head = "any"
        evil = [".orchestrator/project.json", "../x.md", ".orchestrator/ui/uploads/../../x.md", ".orchestrator/ui/uploads/.env", "notes.md",
                "/tmp/x.md", ".orchestrator/output/j/other/x.md"]
        record = {"reference_artifacts": [{"path": p} for p in [*evil, self.PATH]], "attached_files": {p: {"sha256": self.sha} for p in [*evil, self.PATH]}}
        self.assertEqual(job_files.uploads(record), [self.PATH])
        with patch.object(state_ref, "read", return_value=b"tampered"):
            self.assertEqual(job_files.bring(laptop, record, head), [])
        outside = laptop.parent / "outside"
        outside.mkdir()
        (laptop / ".orchestrator" / "ui").mkdir()
        (laptop / ".orchestrator" / "ui" / "uploads").symlink_to(outside)
        with patch.object(state_ref, "read", return_value=b"spawn table"):
            self.assertEqual(job_files.bring(laptop, record, head), [])
        self.assertEqual(list(outside.iterdir()), [])

    def test_nothing_is_sent_for_a_finished_job_or_one_that_is_not_shared(self):
        self.job("studio", status="completed", reference_artifacts=[self.ref])
        self.sync("studio")
        self.assertEqual(state_ref.files(self.root["studio"], state_ref.fetched(self.root["studio"]), job_files.FILES_DIR), [])
        state_ref.set_consent(self.root["studio"], False, "jobs")
        self.job("studio", reference_artifacts=[self.ref])
        self.assertEqual(self.sync("studio")["outcome"], "off")

    def test_a_public_or_unconfirmed_repository_never_gets_files(self):
        self.job("studio", reference_artifacts=[self.ref])
        files = [{self.PATH: {"sha256": self.sha}}]
        record = {"reference_artifacts": [self.ref], "attached_files": files[0], "imported_from_machine": "Studio"}
        for public, sent in ((True, False), (None, False), (False, True)):
            with patch.object(state_ref, "remote_url", return_value="https://github.com/me/app.git"), patch.object(state_ref, "is_public", return_value=public):
                self.assertEqual(bool(job_files.to_share(self.root["studio"], set(), files)), sent)
                self.assertEqual("arrived here yet" in job_files.missing(self.root["laptop"], record), sent)

    def test_a_job_does_not_start_without_its_upload_and_fetches_it_first(self):
        import worker_run
        self.job("studio", reference_artifacts=[self.ref])
        with patch.object(job_files, "to_share", return_value={}):
            self.sync("studio")
        self.sync("laptop")
        self.take()
        laptop = self.root["laptop"]
        path = laptop / ".orchestrator" / "jobs" / "job-1.json"
        with patch.object(worker_run, "ROOT", laptop), patch.object(worker_run, "OUTPUT_DIR", laptop / ".orchestrator" / "output"), \
                patch.object(worker_run, "ssh_machines", return_value=[]), patch.object(worker_run, "warn_overlaps_elsewhere", side_effect=RuntimeError("started")):
            self.assertEqual(worker_run.run_local(path), 2)
            self.sync("studio")
            with self.assertRaisesRegex(RuntimeError, "started"):
                worker_run.run_local(path)
        self.assertEqual((laptop / self.PATH).read_text(), "spawn table")

    def test_a_job_sent_over_ssh_takes_its_uploads(self):
        import schedule_job
        with patch.object(schedule_job, "ROOT", self.root["studio"]), patch.object(schedule_job.subprocess, "run") as run:
            schedule_job.send_uploads({"reference_artifacts": [self.ref, {"path": "docs/a.md"}]}, "air", "/repo")
            self.assertEqual((run.call_args.kwargs["input"], run.call_args.args[0][-1]), (self.PATH, "air:/repo/"))
            self.assertIn("--ignore-existing", run.call_args.args[0])
            run.reset_mock()
            schedule_job.send_uploads({"reference_artifacts": [{"path": "docs/a.md"}]}, "air", "/repo")
            run.assert_not_called()

    def test_a_job_in_its_own_worktree_reads_its_uploads(self):
        import reference_artifacts
        worktree = self.root["studio"].parent / "worktree"
        worktree.mkdir()
        with patch.object(reference_artifacts, "ROOT", worktree), patch.object(reference_artifacts, "OUTPUT_DIR", self.root["studio"] / ".orchestrator" / "output"):
            said = reference_artifacts.reference_context({"job_id": "job-1", "reference_artifacts": [self.ref]})
        self.assertIn("spawn table", said)
        self.assertIn(str(self.file), said)


class AddedDuringARunTests(ServerTestCase):
    def test_it_is_on_the_record_once_the_run_stops(self):
        import worker_run
        path = self.root / ".orchestrator" / "jobs" / "j1.json"
        path.write_text(json.dumps(job(TEXTURES)))
        references.wait(self.root / ".orchestrator", job(TEXTURES), [CLIENT])
        with patch.object(worker_run, "OUTPUT_DIR", self.root / ".orchestrator" / "output"):
            worker_run.keep_added_references(path)
        saved = json.loads(path.read_text())
        self.assertEqual(saved["verification"]["findings"][0]["supplied_by"], saved["reference_artifacts"][0]["id"])
        self.assertEqual(references.waiting(self.root / ".orchestrator", "j1"), [])
