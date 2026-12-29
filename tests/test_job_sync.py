"""Jobs shared through the project's repository (phase 2 of docs/state-sync.md): two computers and a real bare remote."""
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestrator import account, job_sync, model_outcomes, state_ref  # noqa: E402
from tests.test_web_ui import ServerTestCase  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class TwoComputers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.remote = base / "remote.git"
        git(base, "init", "-q", "--bare", str(self.remote))
        self.root = {}
        for name in ("studio", "laptop"):
            root = base / name
            root.mkdir()
            git(root, "init", "-q", "-b", "main")
            git(root, "remote", "add", "origin", str(self.remote))
            (root / ".orchestrator" / "jobs" / "archive").mkdir(parents=True)
            state_ref.set_consent(root, True, "jobs")
            self.root[name] = root

    def job(self, name, job_id="job-1", **fields):
        job = {"job_id": job_id, "title": "Make vegetation realistic", "type": "quick-fix", "status": "human-needed",
               "owner_epoch": 1, "updated_at": "2026-11-20T10:00:00", "plan": {"summary": "Denser grass", "tasks": []}, **fields}
        (self.root[name] / ".orchestrator" / "jobs" / f"{job_id}.json").write_text(json.dumps(job))
        return job

    def read_job(self, name, job_id="job-1"):
        for folder in ("jobs", "jobs/archive"):
            path = self.root[name] / ".orchestrator" / folder / f"{job_id}.json"
            if path.exists():
                return json.loads(path.read_text()), folder
        return None, None

    def sync(self, name):
        return job_sync.sync_project(self.root[name], name=name.capitalize())

    def remote_entry(self, job_id="job-1"):
        return json.loads(git(self.remote, "show", f"{state_ref.REF}:jobs/{job_id}.json"))

    def remote_head(self):
        return git(self.remote, "rev-parse", state_ref.REF)


class JobSyncTests(TwoComputers):
    def test_outcomes_survive_a_job_move_through_the_repository(self):
        from orchestrator.web.server import import_remote_job

        job = self.job("studio")
        model_outcomes.record(job, "planner", "chosen", "fallback", "plan_gate_passed")
        self.job("studio", **{model_outcomes.FIELD: job[model_outcomes.FIELD]})
        self.sync("studio")
        entry = self.remote_entry()
        account_entry = account._job_entry(job, "job-1", self.root["studio"], None)
        self.assertNotIn(model_outcomes.FIELD, account_entry)
        self.assertNotIn(model_outcomes.FIELD, account_entry.get("record") or {})
        import_remote_job(self.root["laptop"], {"job": entry, "source_machine_name": "Studio"})
        imported, _ = self.read_job("laptop")
        self.assertEqual(imported[model_outcomes.FIELD], job[model_outcomes.FIELD])

    def test_a_job_marked_complete_before_it_was_built_keeps_its_plan_on_another_computer(self):
        from orchestrator.web.server import import_remote_job

        tasks = [{"title": "First"}, {"title": "Second"}]
        self.job("studio", status="completed", planner="planner-model", completed_task_indices=[0],
                 plan={"summary": "Denser grass", "tasks": tasks, "risks": ["slow"]})
        self.job("studio", job_id="job-2", status="completed", completed_task_indices=[0, 1],
                 plan={"summary": "All built", "tasks": tasks})
        self.sync("studio")
        built = self.remote_entry("job-2")
        self.assertEqual((built["tasks_count"], built["tasks"], built["record"]), (2, [], None))  # finished: counts only
        entry = self.remote_entry()
        self.assertEqual((entry["status"], entry["tasks"]), ("completed", tasks))
        import_remote_job(self.root["laptop"], {"job": entry, "source_machine_name": "Studio"})
        imported, _ = self.read_job("laptop")
        self.assertEqual(imported["plan"]["tasks"], tasks)
        self.assertEqual((imported["plan"]["risks"], imported["planner"]), (["slow"], "planner-model"))
        self.assertEqual(imported["completed_task_indices"], [0])
        account_entry = account._job_entry(self.read_job("studio")[0], "job-1", self.root["studio"], None)
        self.assertEqual(account_entry["tasks"], [])  # the account's snapshot holds no more project content than before

    def test_a_job_is_shared_and_the_other_computer_lists_it_without_taking_it(self):
        self.job("studio")
        self.assertEqual(self.sync("studio")["outcome"], "pushed")
        entry = self.remote_entry()
        self.assertEqual((entry["machine"], entry["title"], entry["summary"]), ("Studio", "Make vegetation realistic", "Denser grass"))
        self.assertEqual(self.sync("laptop")["outcome"], "idle")         # nothing of its own to share
        listed = job_sync.shared_jobs(self.root["laptop"], "Laptop")
        self.assertEqual([j["job_id"] for j in listed["jobs"]], ["job-1"])
        self.assertGreater(listed["synced_at"], 0)
        self.assertEqual(job_sync.shared_jobs(self.root["studio"], "Studio")["jobs"], [])  # never your own

    def test_continue_here_raises_ownership_and_the_old_copy_is_marked_moved_not_overwritten(self):
        self.job("studio")
        self.sync("studio")
        self.job("laptop", owner_epoch=2, imported_from_machine="Studio", imported_at=1795000000)  # Continue here
        self.assertEqual(self.sync("laptop")["outcome"], "pushed")
        self.assertEqual(self.remote_entry()["machine"], "Laptop")
        result = self.sync("studio")
        self.assertEqual(result["moved"], ["job-1"])
        self.assertEqual(self.read_job("studio")[0]["moved_to"], "Laptop")
        self.assertEqual(self.remote_entry()["machine"], "Laptop")   # the stale copy didn't push over the owner's

    def test_a_lower_ownership_number_never_overwrites_the_owners_copy(self):
        self.job("laptop", owner_epoch=3)
        self.sync("laptop")
        self.job("studio", owner_epoch=1, status="debugging", updated_at="2026-11-20T12:00:00")  # newer, but not the owner
        self.sync("studio")
        self.assertEqual((self.remote_entry()["machine"], self.remote_entry()["status"]), ("Laptop", "human-needed"))

    def test_the_owner_s_own_later_changes_replace_its_copy(self):
        self.job("studio")
        self.sync("studio")
        self.job("studio", status="review-needed", updated_at="2026-11-20T11:00:00")
        self.assertEqual(self.sync("studio")["outcome"], "pushed")
        self.assertEqual(self.remote_entry()["status"], "review-needed")

    def test_changes_that_say_nothing_new_are_not_pushed(self):
        self.job("studio")
        self.sync("studio")
        head = self.remote_head()
        self.job("studio", updated_at="2026-11-20T10:05:00")   # touched, nothing else
        self.assertEqual(self.sync("studio")["outcome"], "idle")
        self.assertEqual(self.remote_head(), head)

    def test_archiving_on_one_computer_archives_the_copy_on_the_other(self):
        self.job("studio")
        self.sync("studio")
        self.job("laptop", owner_epoch=0, imported_from_machine="Studio")   # a copy it holds, never continued
        import time
        archived = self.read_job("studio")[0] | {"status": "archived", "restore_status": "human-needed", "archived_at": time.time()}
        (self.root["studio"] / ".orchestrator" / "jobs" / "job-1.json").unlink()
        (self.root["studio"] / ".orchestrator" / "jobs" / "archive" / "job-1.json").write_text(json.dumps(archived))
        self.sync("studio")
        events = json.loads(git(self.remote, "show", f"{state_ref.REF}:{job_sync.EVENTS}"))
        self.assertTrue(events["job-1"]["archived"])
        self.assertEqual(self.sync("laptop")["archived"], ["job-1"])
        self.assertEqual(self.read_job("laptop")[1], "jobs/archive")

    def test_jobs_are_only_shared_after_their_own_yes(self):
        state_ref.set_consent(self.root["studio"], False, "jobs")
        state_ref.set_consent(self.root["studio"], True, "product")   # yes to the requirements is not yes to jobs
        self.job("studio")
        self.assertEqual(self.sync("studio")["outcome"], "off")
        self.assertEqual(job_sync.shared_jobs(self.root["studio"], "Studio"), {"jobs": [], "synced_at": 0})
        self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", "-q", state_ref.REF], cwd=self.remote).returncode, 1)

    def test_jobs_and_product_share_one_ref_without_disturbing_each_other(self):
        from orchestrator import product_sync
        from orchestrator.prd import Prd, replace_section, template
        state_ref.set_consent(self.root["studio"], True, "product")
        Prd(self.root["studio"], self.root["studio"] / ".orchestrator").write(replace_section(template(), "pitch", "Sells shoes."), "you")
        self.job("studio")
        self.assertEqual(product_sync.sync_project(self.root["studio"], name="Studio"), "pushed")
        self.assertEqual(self.sync("studio")["outcome"], "pushed")
        tree = git(self.remote, "ls-tree", "-r", "--name-only", state_ref.REF).split()
        self.assertEqual(sorted(tree), ["jobs/job-1.json", "product/prd.md"])  # no archive events yet, so no events file

    def test_task_scratch_files_are_not_shared_and_state_change_from_building_to_paused_pushes(self):
        from unittest.mock import patch
        from orchestrator.web import server as web_server
        self.job("studio", job_id="job-1", status="executing", worker_pid=999999)
        self.job("studio", job_id="job-1_task_1", status="executing", worker_pid=999999)
        with patch.object(web_server, "worker_alive", return_value=True):
            self.assertEqual(self.sync("studio")["outcome"], "pushed")
            self.assertEqual(self.remote_entry("job-1")["state"]["label"], "Building")
        tree = git(self.remote, "ls-tree", "-r", "--name-only", state_ref.REF).split()
        self.assertEqual(tree, ["jobs/job-1.json"])  # _task_1 scratch file is never shared
        with patch.object(web_server, "worker_alive", return_value=False):
            self.assertEqual(self.sync("studio")["outcome"], "pushed")
            self.assertEqual(self.remote_entry("job-1")["state"]["label"], "Interrupted")

    def test_full_job_context_brief_verification_and_runs_sync_through_repo_not_firestore(self):
        from orchestrator import job_runs
        from orchestrator.web import server as web_server

        studio_rt = self.root["studio"] / ".orchestrator"
        laptop_rt = self.root["laptop"] / ".orchestrator"
        brief_path = studio_rt / "output" / "job-1" / "brief.md"
        brief_path.parent.mkdir(parents=True, exist_ok=True)
        brief_path.write_text("# Feature brief\n\n## Summary\nDenser grass in Camelot Hills.\n", encoding="utf-8")

        job = self.job(
            "studio",
            raw_input="Make Camelot Hills grass denser",
            clarification_asker="architect",
            clarification_asked_at="2026-11-26T12:00:00Z",
            clarification_run_id="20261126-120000-abc123",
            human_clarification_question="Architect raised concerns: Split helper.",
            verification={"status": "concerns", "comments": "Split helper.", "suggested_additions": ["Add dotnet test"]},
            spec={"summary": "Denser flora", "assumptions": ["Camelot Hills only"]},
            risk_assessment={"level": "low"},
            blocker={"kind": "env", "title": "Unity missing", "detail": "Install Unity"},
        )
        job_runs.record(studio_rt, {
            "id": "20261126-120000-abc123",
            "action": "new_job",
            "title": "Plan feature",
            "job": "job-1",
            "started": 1795000000.0,
            "ended": 1795000042.0,
            "exit_code": 0,
            "stopped": False,
            "result": {"headline": "Plan updated — architect review needs attention", "tone": "warn"},
            "machine": "Studio",
        })

        self.assertEqual(self.sync("studio")["outcome"], "pushed")
        entry = self.remote_entry("job-1")

        # Rich fields travel in refs/orchestrator/state, NOT Firestore account._job_entry
        account_entry = account._job_entry(job, "job-1", self.root["studio"], None)
        self.assertNotIn("extra", account_entry)
        self.assertNotIn("brief_md", account_entry)
        self.assertNotIn("runs", account_entry)
        self.assertEqual(entry["verification"]["suggested_additions"], ["Add dotnet test"])
        self.assertEqual(entry["extra"]["raw_input"], "Make Camelot Hills grass denser")
        self.assertEqual(entry["extra"]["clarification_asker"], "architect")
        self.assertIn("Denser grass in Camelot Hills.", entry["brief_md"])
        self.assertEqual(len(entry["runs"]), 1)
        self.assertEqual(entry["runs"][0]["machine"], "Studio")

        # Laptop imports from shared-jobs and keeps full context, brief, and synced run history
        web_server.import_remote_job(self.root["laptop"], {"job": entry, "source_machine_name": "Studio"})
        imported, _ = self.read_job("laptop")
        self.assertEqual(imported["raw_input"], "Make Camelot Hills grass denser")
        self.assertEqual(imported["verification"]["suggested_additions"], ["Add dotnet test"])
        self.assertEqual(imported["clarification_asker"], "architect")
        self.assertEqual(imported["clarification_run_id"], "20261126-120000-abc123")
        self.assertEqual(imported["spec"]["assumptions"], ["Camelot Hills only"])
        self.assertEqual(imported["blocker"]["title"], "Unity missing")
        self.assertIn("Denser grass in Camelot Hills.", (laptop_rt / "output" / "job-1" / "brief.md").read_text(encoding="utf-8"))

        laptop_runs = job_runs.for_job(laptop_rt, "job-1", [])
        self.assertEqual(len(laptop_runs), 1)
        self.assertEqual(laptop_runs[0]["id"], "20261126-120000-abc123")
        self.assertEqual(laptop_runs[0]["machine"], "Studio")
        self.assertEqual(laptop_runs[0]["status"], "succeeded")

        history = {r["id"]: r for r in web_server.run_history(self.root["laptop"])}
        self.assertIn("20261126-120000-abc123", history)
        self.assertTrue(history["20261126-120000-abc123"]["remote_log"])
        self.assertEqual(history["20261126-120000-abc123"]["exit_code"], 0)
        self.assertEqual(history["20261126-120000-abc123"]["machine"], "Studio")

        # Laptop adds a second run and pushes; Studio merges both runs on sync
        job_runs.record(laptop_rt, {
            "id": "20261126-121000-def456",
            "action": "schedule",
            "title": "Build",
            "job": "job-1",
            "started": 1795000600.0,
            "ended": 1795000720.0,
            "exit_code": 0,
            "stopped": False,
            "result": {"headline": "Built cleanly", "tone": "ok"},
            "machine": "Laptop",
        })
        self.assertEqual(self.sync("laptop")["outcome"], "pushed")
        self.assertEqual({r["id"] for r in self.remote_entry("job-1")["runs"]},
                         {"20261126-120000-abc123", "20261126-121000-def456"})
        self.sync("studio")
        self.assertEqual({r["id"] for r in job_runs.for_job(studio_rt, "job-1", [])},
                         {"20261126-120000-abc123", "20261126-121000-def456"})

    def test_multi_hop_move_updates_moved_to_on_original_computer(self):
        self.job("studio", owner_epoch=1)
        self.sync("studio")
        self.job("laptop", owner_epoch=2, imported_from_machine="Studio", imported_at=1795000000)
        self.sync("laptop")
        self.assertEqual(self.sync("studio")["moved"], ["job-1"])
        self.assertEqual(self.read_job("studio")[0]["moved_to"], "Laptop")

        # A third computer takes over with epoch 3: Studio's moved_to should update from Laptop to Mini
        mini = Path(self.tmp.name) / "mini"
        mini.mkdir()
        git(mini, "init", "-q", "-b", "main")
        git(mini, "remote", "add", "origin", str(self.remote))
        (mini / ".orchestrator" / "jobs" / "archive").mkdir(parents=True)
        state_ref.set_consent(mini, True, "jobs")
        (mini / ".orchestrator" / "jobs" / "job-1.json").write_text(json.dumps({
            "job_id": "job-1", "title": "Make vegetation realistic", "type": "quick-fix", "status": "human-needed",
            "owner_epoch": 3, "imported_from_machine": "Laptop", "imported_at": 1795000500,
            "updated_at": "2026-11-20T12:00:00", "plan": {"summary": "Denser grass", "tasks": []},
        }))
        self.assertEqual(job_sync.sync_project(mini, name="Mini")["outcome"], "pushed")
        self.assertEqual(self.sync("studio")["moved"], ["job-1"])
        self.assertEqual(self.read_job("studio")[0]["moved_to"], "Mini")

    def test_completing_and_archiving_preserves_completed_status_across_computers(self):
        self.job("studio", owner_epoch=1)
        self.sync("studio")
        # Laptop took over earlier and still holds an active debugging copy
        self.job("laptop", owner_epoch=2, status="debugging", imported_from_machine="Studio", imported_at=1795000000)
        self.sync("laptop")

        # Studio marks the job completed in its archive (e.g. Mark complete)
        completed_doc = self.read_job("studio")[0] | {
            "status": "completed",
            "restore_status": "human-needed",
            "completed_at": "2026-11-27T21:03:06",
            "archived_at": time.time() - 60,  # an archive older than account.ARCHIVE_WINDOW isn't announced
        }
        (self.root["studio"] / ".orchestrator" / "jobs" / "job-1.json").unlink()
        (self.root["studio"] / ".orchestrator" / "jobs" / "archive" / "job-1.json").write_text(json.dumps(completed_doc))
        self.sync("studio")

        events = json.loads(git(self.remote, "show", f"{state_ref.REF}:{job_sync.EVENTS}"))
        self.assertTrue(events["job-1"]["archived"])
        self.assertTrue(events["job-1"]["completed"])

        # Laptop applies the archive event: its archived copy and pushed shared entry stay `completed`, never downgraded to `archived`
        self.assertEqual(self.sync("laptop")["archived"], ["job-1"])
        laptop_doc, folder = self.read_job("laptop")
        self.assertEqual(folder, "jobs/archive")
        self.assertEqual(laptop_doc["status"], "completed")
        self.assertEqual(laptop_doc["restore_status"], "debugging")
        self.sync("laptop")
        self.assertEqual(self.remote_entry("job-1")["status"], "completed")
        self.assertEqual(self.remote_entry("job-1")["state"]["label"], "Completed")

    def test_newest_check_pictures_and_completed_shared_job_open_on_another_computer(self):
        import os
        from orchestrator.web import server as web_server

        studio_rt = self.root["studio"] / ".orchestrator"
        # Older retry folder (must NOT be pushed) + newest before/after set in _task_2 (MUST be pushed)
        older = studio_rt / "output" / "job-1_task_2" / "vegetation" / "20261127-202000" / "after"
        older.mkdir(parents=True)
        (older / "grassland.png").write_bytes(b"\x89PNG-old")
        os.utime(older / "grassland.png", (1795830000.0, 1795830000.0))

        for side in ("before", "after"):
            d = studio_rt / "output" / "job-1_task_2" / "vegetation" / "20261127-205816" / side
            d.mkdir(parents=True)
            for name in ("grassland.png", "meadow.png"):
                p = d / name
                p.write_bytes(f"\x89PNG-{side}-{name}".encode("utf-8"))
                os.utime(p, (1795834900.0, 1795834900.0))

        brief = studio_rt / "output" / "job-1" / "brief.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text("# Vegetation brief\nGreener grass in Camelot Hills.\n", encoding="utf-8")

        completed_doc = {
            "job_id": "job-1",
            "title": "[World Vegetation] Denser, greener grass",
            "type": "feature-plan",
            "status": "completed",
            "owner_epoch": 1,
            "updated_at": "2026-11-27T21:01:01",
            "completed_at": "2026-11-27T21:03:06",
            "archived_at": time.time() - 60,  # an archive older than account.ARCHIVE_WINDOW isn't announced
            "plan": {"summary": "Tune habitats", "tasks": [{"title": "Tune flora"}]},
        }
        (studio_rt / "jobs" / "archive" / "job-1.json").write_text(json.dumps(completed_doc))
        self.assertEqual(self.sync("studio")["outcome"], "pushed")

        tree = git(self.remote, "ls-tree", "-r", "--name-only", state_ref.REF).split()
        pic_entries = [t for t in tree if t.startswith("job-pictures/")]
        self.assertEqual(len(pic_entries), 4)
        self.assertTrue(all("20261127-205816" in t for t in pic_entries))
        self.assertFalse(any("20261127-202000" in t for t in pic_entries))

        # Laptop never had a local job-1.json: syncing pulls the 4 check pictures and lets #/jobs/job-1 open directly
        self.assertEqual(self.sync("laptop")["outcome"], "idle")
        shared = job_sync.shared_jobs(self.root["laptop"], "Laptop")["jobs"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["status"], "completed")
        self.assertEqual(shared[0]["state"]["label"], "Completed")

        detail = web_server.job_detail(self.root["laptop"], "job-1")
        self.assertTrue(detail["summary"]["archived"])
        self.assertEqual(detail["summary"]["status"], "completed")
        self.assertEqual(detail["summary"]["state"]["label"], "Completed")
        self.assertTrue(any("Greener grass in Camelot Hills." in d.get("text", "") for d in detail["docs"]))
        images = [o for o in detail["outputs"] if o.get("image")]
        self.assertEqual(len(images), 4)
        for img in images:
            resolved = web_server.job_image(self.root["laptop"], img["image"])
            self.assertIsNotNone(resolved)
            self.assertTrue(resolved.is_file())
        self.assertTrue(shared[0]["archived"])

    def test_a_job_on_another_computer_opens_as_the_same_job_page_with_its_real_state(self):
        from orchestrator.web import server as web_server

        verification = {"status": "rejected", "round": 2, "comments": "Plan is grounded but " + "x" * 300,
                        "risks_identified": ["Docs claim a pass that the checks do not show"], "suggested_additions": ["Add a repair task"]}
        self.job("studio", verification_required=True, verification=verification, human_clarification_question="Senior Architect rejected it.",
                 clarification_asker="architect", plan={"summary": "Verify textures", "tasks": [{"title": "Add report"}, {"title": "Fix docs"}]})
        self.sync("studio")
        self.sync("laptop")

        detail = web_server.job_detail(self.root["laptop"], "job-1")
        summary = detail["summary"]
        # one job page: the state is worked out here, by the same rules as for a job stored here
        self.assertFalse(summary["archived"])
        self.assertEqual(summary["status"], "human-needed")
        self.assertEqual((summary["state"]["label"], summary["state"]["next"]["action"]), ("Plan needs correction", "revise"))
        self.assertEqual(summary["state"]["review_findings"]["comments"], verification["comments"])  # whole, not cut
        self.assertNotIn("x" * 50, summary["state"]["reason"])  # the explanation is ours, not the architect's words cut short
        self.assertEqual(len(detail["tasks"]), 2)
        # and it says where it lives and how fresh the copy is, without claiming it is current
        remote = detail["remote"]
        self.assertEqual(remote["machine"], "Studio")
        self.assertGreater(remote["synced_at"], 0)
        self.assertTrue(remote["sharing"])
        self.assertIn("sync_failing", remote)
        self.assertNotIn("_shared_origin", detail["job"])

    def test_a_job_stored_here_has_no_remote_block(self):
        from orchestrator.web import server as web_server

        self.job("studio")
        self.assertIsNone(web_server.job_detail(self.root["studio"], "job-1")["remote"])

    def test_restoring_archived_completed_job_on_one_computer_restores_on_other_computer(self):
        from orchestrator.web import server as web_server

        archived_at = time.time() - 3 * 86400  # an archive older than account.ARCHIVE_WINDOW isn't announced
        for who in ("studio", "laptop"):
            (self.root[who] / ".orchestrator" / "jobs" / "archive" / "job-1.json").write_text(json.dumps({
                "job_id": "job-1",
                "title": "Habitat grounding",
                "type": "feature",
                "status": "completed",
                "owner_epoch": 2,
                "completed_at": "2026-11-27T15:40:30",
                "archived_at": archived_at,
            }))
        self.sync("studio")
        self.sync("laptop")

        # Studio reopens/restores the archived completed job
        web_server.restore_archived_job(self.root["studio"], "job-1", at=archived_at + 86400)
        self.assertEqual(self.sync("studio")["outcome"], "pushed")

        # Laptop brings its copy back out of jobs/archive so both Macs show the same Completed list
        res = self.sync("laptop")
        self.assertIn("job-1", res["archived"])
        laptop_doc, folder = self.read_job("laptop", "job-1")
        self.assertEqual(folder, "jobs")
        self.assertEqual(laptop_doc["status"], "completed")

    def test_same_epoch_status_advance_on_other_computer_marks_stale_local_copy_moved(self):
        from orchestrator.web import server as web_server

        self.job("studio", owner_epoch=2, status="planned", updated_at="2026-11-27T10:00:00")
        self.job("laptop", owner_epoch=2, status="planned", updated_at="2026-11-27T10:00:00")
        self.sync("studio")

        # Laptop runs the job and advances status to review-needed at a newer timestamp
        self.job("laptop", owner_epoch=2, status="review-needed", updated_at="2026-11-27T12:00:00")
        self.assertEqual(self.sync("laptop")["outcome"], "pushed")

        # Before Studio's next write, _load_job_for_read already flags moved_to Laptop once fetched
        state_ref.fetch(self.root["studio"])
        _, preview = web_server._load_job_for_read(self.root["studio"], "job-1")
        self.assertEqual(preview["moved_to"], "Laptop")

        # And Studio's sync round marks its stale copy moved to Laptop instead of staying stuck on planned
        res = self.sync("studio")
        self.assertIn("job-1", res["moved"])
        self.assertEqual(self.read_job("studio")[0]["moved_to"], "Laptop")


class LessonSyncTests(TwoComputers):
    """What went wrong and what worked travels through the repository with the jobs, merged by problem."""

    def learn(self, name, job_id, **kw):
        from orchestrator import experience_loop
        kw.setdefault("kind", "no_op_loop")
        kw.setdefault("reason", "Repeated edits to src/auth.py left test_login failing")
        kw.setdefault("files", ["src/auth.py"])
        job = {"job_id": job_id, "correction_budget": {"total_attempts": 2, "history": [
            {"is_baseline": True, "unmet_ids": ["R-2"], "blocking_ids": [], "failing_tests": ["test_login"]}]}}
        return experience_loop.record_failure_lesson(self.root[name], job, now_iso="2026-12-09T10:00:00+00:00", **kw)

    def lessons(self, name):
        from orchestrator import experience_loop
        return experience_loop.stored_lessons(self.root[name])

    def test_a_lesson_learned_on_one_computer_reaches_the_other(self):
        self.learn("studio", "j-1")
        self.sync("studio")
        self.assertEqual(self.lessons("laptop"), [])
        self.sync("laptop")
        got = self.lessons("laptop")
        self.assertEqual([(e["category"], e["jobs"], e["files"]) for e in got], [("ineffective_attempts", ["j-1"], ["src/auth.py"])])

    def test_the_same_problem_learned_on_both_computers_is_one_lesson_with_both_jobs_and_the_resolution(self):
        from orchestrator import experience_loop
        self.learn("studio", "j-1")
        self.learn("laptop", "j-2")                                   # before either has synced: neither may overwrite the other
        experience_loop.confirm_recovery(self.root["laptop"], {"job_id": "j-2", "touched_files": ["src/auth.py"]})
        self.sync("studio")
        self.sync("laptop")
        self.sync("studio")
        for name in ("studio", "laptop"):
            got = self.lessons(name)
            self.assertEqual(len(got), 1, name)
            self.assertEqual((sorted(got[0]["jobs"]), got[0]["count"]), (["j-1", "j-2"], 2), name)
            self.assertEqual(got[0]["resolution"]["job"], "j-2", name)
        again = self.remote_head()
        self.sync("studio")
        self.sync("laptop")
        self.assertEqual(self.remote_head(), again)                    # nothing new: nothing pushed

    def learn_with(self, name, job_id, tests, reason, steps=None):
        from orchestrator import experience_loop
        history = [{"kind": "baseline", "is_baseline": True, "unmet_ids": ["R-2"], "blocking_ids": [], "failing_tests": tests}]
        job = {"job_id": job_id, "touched_files": ["src/auth.py"], "correction_budget": {"total_attempts": 1, "history": history}}
        experience_loop.record_failure_lesson(self.root[name], job, kind="no_op_loop", reason=reason, files=["src/auth.py"],
                                              now_iso="2026-12-09T10:00:00+00:00")
        return job

    def test_different_problems_that_share_a_file_and_a_requirement_number_stay_apart_across_computers(self):
        self.learn_with("studio", "j-1", ["test_login"], "Edits to src/auth.py left test_login failing")
        self.learn_with("laptop", "j-2", ["test_logout"], "Edits to src/auth.py left test_logout failing")
        for name in ("studio", "laptop", "studio"):
            self.sync(name)
        for name in ("studio", "laptop"):
            self.assertEqual(sorted(e["symbols"] for e in self.lessons(name)), [["test_login"], ["test_logout"]], name)

    def test_a_remedy_found_on_one_computer_reaches_the_other_without_becoming_a_claim_about_other_jobs(self):
        from orchestrator import experience_loop
        job = self.learn_with("studio", "j-1", ["test_login"], "Edits to src/auth.py left test_login failing")
        self.learn_with("laptop", "j-2", ["test_login"], "Edits to src/auth.py left test_login failing")
        job["correction_budget"]["history"].append({"kind": "debug", "is_baseline": False, "unmet_ids": [], "blocking_ids": [],
                                                    "failing_tests": [], "verified_ids": ["R-2"], "progressed": True})
        experience_loop.confirm_recovery(self.root["studio"], job, now_iso="2026-12-10T09:00:00+00:00")
        experience_loop.confirm_recovery(self.root["laptop"], {"job_id": "j-2"}, now_iso="2026-12-11T09:00:00+00:00")   # recovered, no remedy
        for name in ("studio", "laptop", "studio", "laptop"):
            self.sync(name)
        for name in ("studio", "laptop"):
            (entry,) = self.lessons(name)
            self.assertEqual((entry["resolution"]["status"], entry["resolution"]["job"]), ("remedied", "j-1"), name)
            self.assertEqual(entry["local"], {"j-1": ["R-2"], "j-2": ["R-2"]}, name)

    def test_syncing_does_not_inflate_counts_or_lose_what_the_other_side_already_had(self):
        self.learn("studio", "j-1")
        self.learn("laptop", "j-9", kind="scope_runaway", reason="Touched nine unplanned files", files=["web/app.css"])
        for _ in range(3):
            self.sync("studio")
            self.sync("laptop")
        for name in ("studio", "laptop"):
            self.assertEqual(sorted((e["category"], e["count"]) for e in self.lessons(name)),
                             [("ineffective_attempts", 1), ("unnecessary_complexity", 1)], name)

    def test_damaged_shared_lessons_do_not_stop_the_round_and_are_repaired_by_the_next_push(self):
        from orchestrator import experience_loop
        self.learn("studio", "j-1")
        for raw in (b"{not json", b'{"lessons": "nope"}', b"[1, 2]", b"\xff\xfe"):
            self.assertEqual(job_sync._remote_lessons(self.root["studio"], None), [])
            base = Path(self.tmp.name) / "scratch"
            base.mkdir(exist_ok=True)
            head = state_ref.commit(self.root["studio"], None, {job_sync.LESSONS: raw}, "damaged", "Test")
            self.assertEqual(job_sync._remote_lessons(self.root["studio"], head), [], raw)
        self.assertEqual(self.sync("studio")["outcome"], "pushed")
        self.assertEqual([e["jobs"] for e in experience_loop.merge_lessons(json.loads(git(self.remote, "show", f"{state_ref.REF}:lessons.json"))["lessons"])],
                         [["j-1"]])

    def test_only_the_lesson_fields_are_shared_never_logs_or_secrets(self):
        self.learn("studio", "j-1", reason="Retried with token=abcdefghijklmnop1234 against src/auth.py")
        path = self.root["studio"] / ".orchestrator" / "lessons.json"
        data = json.loads(path.read_text())
        data["lessons"][0]["raw_log"] = "SECRET MODEL CONVERSATION"
        path.write_text(json.dumps(data))
        self.sync("studio")
        shared = git(self.remote, "show", f"{state_ref.REF}:lessons.json")
        self.assertNotIn("SECRET MODEL CONVERSATION", shared)
        self.assertNotIn("abcdefghijklmnop1234", shared)

    def test_nothing_is_shared_without_the_projects_consent(self):
        self.learn("studio", "j-1")
        state_ref.set_consent(self.root["studio"], False, "jobs")
        self.sync("studio")
        self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", state_ref.REF], cwd=self.remote, capture_output=True).returncode != 0, True)

    def test_projects_stay_apart(self):
        self.learn("studio", "j-1")
        other = Path(self.tmp.name) / "elsewhere"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        from orchestrator import experience_loop
        self.assertEqual(experience_loop.stored_lessons(other), [])


class SharedJobsApiTests(ServerTestCase):
    def test_the_web_app_can_ask_for_shared_jobs(self):
        res, data = self.request("GET", "/api/shared-jobs")
        self.assertEqual((res.status, data), (200, {"jobs": [], "synced_at": 0}))

    def test_home_reads_shared_jobs_first(self):
        app = (ROOT / "orchestrator" / "web" / "static" / "app.js").read_text()
        self.assertIn('[...sharedItems, ...homeRemoteSnaps.snaps]', app)
        self.assertIn('await api("shared-jobs")', app)
        self.assertNotIn("Stop sharing jobs", app)


if __name__ == "__main__":
    unittest.main()
