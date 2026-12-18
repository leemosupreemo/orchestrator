"""What a job is said to lack is looked for on the computer the job is on now (orchestrator/missing_files.py)."""
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import dependencies, local_references as local, missing_files, required_resources as needs, resource_recovery as recovery
from orchestrator.web import server as ui
from tests.test_dependencies import Project
from tests.test_required_resources import CLIENT, job

DUMP = ".local/baseline/baseline.sql.gz"
NOTES = [f"No private spawn dump is available for NPC verification in this workspace; `{DUMP}` is absent locally. (The dump file is not present.)",
         "No authorized local client source is available to regenerate the missing textures."]


class Here(Project):
    def setUp(self):
        super().setUp()
        missing_files._docs.clear()
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        (self.project / ".gitignore").write_text(".local/\n.orchestrator/\n")
        (self.project / "docs").mkdir()
        self.docs("Nothing here.")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True, capture_output=True)

    def docs(self, text):
        (self.project / "docs" / "notes.md").write_text(text)
        self.git("add", ".")
        self.git("commit", "-qm", "docs", "--allow-empty")
        missing_files._docs.clear()

    def dump(self):
        (self.project / DUMP).parent.mkdir(parents=True, exist_ok=True)
        (self.project / DUMP).write_text("x")

    def old(self, *notes, **more):
        """A job planned on another computer, with a plan that only said what it did without."""
        return {"job_id": "j1", "title": "Camelot Hills", "type": "feature-plan", "status": "human-needed", "imported_from_machine": "Air",
                "plan": {"tasks": [{"title": "Correct the record"}], "assumptions": list(notes or NOTES)}, **more}

    def names(self, record):
        return [n["name"] for n in needs.still_open(record, self.project)]


class LookTests(Here):
    def test_a_file_the_plan_says_is_absent_is_found_where_it_is_here(self):
        record = self.old()
        self.assertEqual(missing_files.look(record, self.project), [])     # absent here too
        self.assertEqual(self.names(record), ["Spawn dump", "Client source"])
        self.dump()
        self.assertEqual(missing_files.look(record, self.project), ["Spawn dump"])
        self.assertEqual(self.names(record), ["Client source"])
        move = recovery.next_move(record, self.project)
        self.assertEqual((move["label"], move["action"]), ("Plan can use what was found", "revise"))
        self.assertIn(f"Spawn dump at `{DUMP}`", move["params"]["change"])   # the planner is told where
        self.assertEqual(missing_files.look(record, self.project), [])

    def test_only_a_file_the_plan_calls_missing_and_git_does_not_have_counts(self):
        self.dump()
        (self.project / "tools.py").write_text("x")
        for note in (f"No spawn dump is available, so the check writes `{DUMP}` again.",                     # says nothing is wrong with that path
                     f"No spawn dump is available; `{DUMP}` and `.local/other/file.gz` are missing.",       # which one isn't clear
                     "No spawn dump is available; `docs/notes.md` is missing.",                             # every computer has it
                     "No spawn dump is available; `.local/baseline` is missing.",                           # a folder isn't a file
                     "No spawn dump is available; `../../private/file.txt` is missing."):
            self.assertEqual(missing_files.look(self.old(note), self.project), [], note)

    def test_an_answer_given_since_has_the_last_word(self):
        record = self.old()
        self.dump()
        missing_files.look(record, self.project)
        rid = next(n["id"] for n in needs.recorded(record) if n["name"] == "Spawn dump")
        needs.conclude(record, rid, {"found": False, "note": "It's for another zone"}, self.project)
        self.assertEqual(missing_files.look(record, self.project), [])
        self.assertIn("Spawn dump", self.names(record))

    def test_a_file_found_only_where_the_job_came_from_is_missing_again(self):
        self.dump()
        record = job({**CLIENT, "name": "Spawn dump", "kind": "file"})
        rid = needs.recorded(record)[0]["id"]
        self.assertEqual(needs.conclude(record, rid, {"found": True, "path": DUMP}, self.project), "found")
        (self.project / DUMP).unlink()
        missing_files.look(record, self.project)
        self.assertEqual(self.names(record), [])                    # the job never moved: not for this to say
        record["imported_from_machine"] = "Air"
        missing_files.look(record, self.project)
        self.assertEqual(self.names(record), ["Spawn dump"])

    def test_one_on_another_branch_is_not_called_missing(self):
        record = job({**CLIENT, "name": "Zone notes", "kind": "file"}, imported_from_machine="Air")
        self.assertEqual(needs.conclude(record, needs.recorded(record)[0]["id"], {"found": True, "path": "docs/notes.md"}, self.project), "found")
        (self.project / "docs" / "notes.md").unlink()
        missing_files.look(record, self.project)
        self.assertEqual(self.names(record), [])


class OutsideTests(Here):
    def entry(self, name="Client source", kind="folder"):
        return {"id": "N-1", "name": name, "kind": kind}

    def setUp(self):
        super().setUp()
        local.disallow(str(self.game))
        self.client = self.home / "Downloads" / "DAoC-Client" / "app"
        self.client.mkdir(parents=True)

    def test_a_folder_the_docs_name_is_offered_and_not_used(self):
        self.assertIsNone(missing_files.elsewhere_here(self.entry(), self.project))
        self.docs(f"Run `tool --client-root {self.client} --out x`.\n")
        self.assertEqual(missing_files.elsewhere_here(self.entry(), self.project), {"path": str(self.client), "folder": True, "allow": str(self.client)})
        self.assertEqual(local.folders(), [])                       # only the person allows it
        record = self.old()
        self.assertEqual(dependencies.supply(record, self.project, self.runtime), [])
        self.assertIn("Client source", self.names(record))
        local.allow(str(self.client))
        self.assertEqual(missing_files.elsewhere_here(self.entry(), self.project)["allow"], "")

    def test_nothing_is_offered_that_is_gone_private_another_kind_or_about_something_else(self):
        (self.home / ".ssh" / "client").mkdir(parents=True)
        for path in (self.home / "Downloads" / "gone-client", self.home / ".ssh" / "client", self.project / "client", self.home / "Games" / "DAoC"):
            self.docs(f"See `{path}`.\n")
            self.assertIsNone(missing_files.elsewhere_here(self.entry(), self.project), path)
        self.docs(f"See `{self.client}`.\n")
        self.assertIsNone(missing_files.elsewhere_here(self.entry(kind="file"), self.project))
        self.assertIsNone(missing_files.elsewhere_here(self.entry(kind="access"), self.project))


class ServiceTests(Here):
    def setUp(self):
        super().setUp()
        self.server = SimpleNamespace(sessions=SimpleNamespace(running_job_ids=lambda: set(), start=lambda key, *a, **k: self.started.append(key) or SimpleNamespace()),
                                      _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())
        self.started = []

    def save(self, record):
        ui.write_json_file(self.jobs / "j1.json", record)

    def read(self):
        return ui.read_json_file(self.jobs / "j1.json")

    def test_a_job_brought_here_is_looked_at_by_itself_and_builds_nothing(self):
        self.dump()
        blocker = {"kind": "license", "key": "unity", "title": "Unity license required", "detected_at": time.time()}
        self.save(self.old(blocker=blocker))
        with mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True):
            ui.UIServer.continue_supplied_jobs(self.server, self.project)
        self.assertEqual(self.started, ["check_resource"])  # an AI looks for the rest, read-only
        self.assertIn("Spawn dump", [n["name"] for n in needs.recorded(self.read()) if (n.get("checked") or {}).get("state") == "found"])
        with mock.patch("orchestrator.blockers.is_cleared", return_value=True):
            shown = ui.job_state(self.read(), self.project)
            self.assertEqual((shown["label"], shown["next"]["action"]), ("Plan can use what was found", "revise"))
            with mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True):
                self.assertEqual(ui.UIServer.resume_cleared_jobs(self.server, self.project, force=True), [])  # not the old plan

    def test_a_job_moved_away_is_left_alone(self):
        self.dump()
        self.save(self.old(moved_to="Air"))
        before = json.dumps(self.read(), sort_keys=True)
        ui.UIServer.continue_supplied_jobs(self.server, self.project)
        self.assertEqual(json.dumps(self.read(), sort_keys=True), before)

    def test_a_run_stops_for_the_plan_once_when_it_was_made_without_what_is_here(self):
        import worker_run
        self.dump()
        record = self.old()
        with mock.patch.object(worker_run, "ROOT", self.project), mock.patch.object(worker_run, "OUTPUT_DIR", self.runtime / "output"):
            self.assertIn("This plan was made without “Spawn dump”", worker_run.look_for_dependencies(record))
            self.assertEqual(worker_run.look_for_dependencies(record), "")      # the person chose to go on with it


if __name__ == "__main__":
    import unittest
    unittest.main()
