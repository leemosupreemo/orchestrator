"""A blocked job has one status card with everything in its way, and doesn't carry on while any of it is missing: what stopped it
(its blocker) and what else the whole job needs (resource_recovery.holding) count alike."""
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import blockers, build_tools, dependencies, machine_fit, references, required_resources as needs, resource_recovery as recovery
from orchestrator.web import server as ui
from tests.test_dependencies import Project
from tests.test_required_resources import CLIENT, SPAWNS, job

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
LICENSE = {"id": "N-8", "name": "Unity license", "kind": "license", "check": needs.UNITY_LICENSE}
ONE_TASK = [{"title": "Correct the record"}]  # names nothing it needs
WAITS = [{"title": "Textures", "resources": ["N-1"]}]


class Blocked(Project):
    def setUp(self):
        super().setUp()
        self.licensed = False
        for patch in (mock.patch.object(build_tools, "unity_license_here", side_effect=lambda home=None: None if self.licensed else False),
                      mock.patch.object(build_tools, "unity_license_files", side_effect=lambda home=None: [self.project / "license.xml"] if self.licensed else []),
                      mock.patch.object(machine_fit, "computers", return_value=[]), mock.patch.object(machine_fit, "standing", return_value=None),
                      mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.started = []
        self.server = SimpleNamespace(
            sessions=SimpleNamespace(running_job_ids=lambda: set(), start=lambda key, *a, **k: self.started.append(key) or SimpleNamespace()),
            _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())

    def license_there(self):
        self.licensed = True
        (self.project / "license.xml").write_text("x")

    def blocked(self, *resources, tasks=ONE_TASK, **more):
        return job(*resources, tasks=tasks, blocker={**blockers.unity_license(), "detected_at": time.time() - 60}, last_error="", **more)

    def save(self, record):
        ui.write_json_file(self.jobs / "j1.json", record)

    def resume(self):
        return ui.UIServer.resume_cleared_jobs(self.server, self.project, force=True)


class StateTests(Blocked):
    def test_what_stopped_it_and_what_else_it_needs_count_alike(self):
        record = self.blocked({**CLIENT, "requirement_ids": []}, LICENSE)
        shown = ui.job_state(record, self.project)
        self.assertEqual((shown["label"], shown["tone"], shown["requirements"], shown["next"]), ("2 requirements needed", "attention", 2, None))
        self.assertEqual(shown["reason"], "Resolve 2 requirements to continue.")
        self.assertEqual((shown["blocker_title"], shown["blocker_cleared"], len(shown["holding"])), ("Unity license required", False, 1))  # the license once
        self.assertNotIn("issues", shown)

    def test_each_is_ticked_off_by_itself_whichever_comes_first(self):
        record = self.blocked({**CLIENT, "requirement_ids": []})
        self.license_there()
        shown = ui.job_state(record, self.project)
        self.assertEqual((shown["label"], shown["requirements"], shown["blocker_cleared"], shown["next"]), ("DAoC client folder needed", 1, True, None))
        (self.project / "license.xml").unlink()
        self.licensed = False
        shown = ui.job_state(self.found(record), self.project)
        self.assertEqual((shown["label"], shown["requirements"], shown["holding"], shown["next"]), ("Unity license required", 1, [], None))
        self.license_there()
        self.assertEqual(ui.job_state(record, self.project)["next"]["label"], "Update plan")  # it was made without the folder

    def test_what_only_some_tasks_need_holds_only_those(self):
        record = self.blocked(CLIENT, tasks=[{"title": "Textures", "resources": ["N-1"], "likely_files": ["a.cs"]}, {"title": "Notes", "likely_files": ["b.md"]}])
        self.assertEqual(recovery.holding(record, self.project), [])
        self.assertEqual(ui.job_state(record, self.project)["requirements"], 1)
        record["completed_task_indices"] = [1]
        self.assertEqual(len(recovery.holding(record, self.project)), 1)  # nothing else is left to do

    def test_an_ai_out_of_usage_keeps_its_own_ways_on(self):
        record = self.blocked({**CLIENT, "requirement_ids": []})
        record["blocker"] = {"kind": "usage_limit", "title": "Out of usage", "detail": "x", "detected_at": time.time(), "until": time.time() + 999}
        with mock.patch.object(blockers, "is_cleared", return_value=False):
            self.assertNotIn("requirements", ui.job_state(record, self.project))


class CarryOnTests(Blocked):
    def test_a_license_alone_does_not_carry_it_on_while_something_else_is_missing(self):
        record = self.blocked({**CLIENT, "requirement_ids": []}, tasks=WAITS)
        self.save(record)
        self.license_there()
        self.assertEqual((self.resume(), self.started), ([], []))
        self.save(self.found(record))
        self.assertEqual((self.resume(), self.started), (["j1"], ["resume"]))

    def test_what_is_missing_is_searched_for_once_wherever_the_job_is(self):
        record = self.blocked({**CLIENT, "requirement_ids": []})
        look = lambda: ui.UIServer.continue_supplied_jobs(self.server, self.project)
        self.save(record)
        self.assertEqual(look(), [])  # planning just looked
        for change in (lambda r: references.add(r, [{"url": "https://x.test/a", "name": "stuff"}]),
                       lambda r: r["required_resources"][0].update(searched={**needs._where(r), "computer": "Air"}, looked_by_itself={**needs._where(r), "computer": "Air"})):
            change(record)
            self.save(record)
            self.assertEqual((look(), look()), (["j1"], []))
            record = ui.read_json_file(self.jobs / "j1.json")
            self.assertEqual(dependencies.waiting({**record, "required_resources": [{**record["required_resources"][0], "looked_by_itself": None}]}, self.project)["ask"], "need")
            needs.searched(record, record["required_resources"][0])
        self.assertEqual(self.started, ["check_resource", "check_resource"])

    def test_what_is_added_while_blocked_is_looked_at_then_waits_for_the_license(self):
        record = self.blocked({**CLIENT, "requirement_ids": []}, tasks=WAITS)
        references.add(record, [{**self.ref(), "supplies": [needs.recorded(record)[0]["id"]]}])
        self.save(record)
        look = lambda: ui.UIServer.continue_supplied_jobs(self.server, self.project)
        self.assertEqual((look(), look(), self.started), (["j1"], [], ["check_resource"]))
        self.license_there()
        self.assertEqual(self.resume(), [])  # nobody has said yet that it is the right thing
        saved = ui.read_json_file(self.jobs / "j1.json")
        needs.conclude(saved, needs.recorded(saved)[0]["id"], {"found": True, "reference": saved["reference_artifacts"][0]["id"], "path": "zones", "note": "n"}, self.project)
        self.save(saved)
        self.assertEqual(look(), [])
        self.assertEqual(self.resume(), ["j1"])

    def test_the_worker_refuses_too_and_changes_nothing(self):
        import worker_run
        record = self.blocked({**CLIENT, "requirement_ids": []})
        self.save(record)
        before = (self.jobs / "j1.json").read_text()
        with mock.patch.object(worker_run, "ROOT", self.project), mock.patch.object(worker_run, "note_automatic_models"), \
                mock.patch.object(worker_run, "remove_task_views"), mock.patch.object(worker_run, "prepare_git_branch") as begin:
            worker_run._execute_job(self.jobs / "j1.json", resume=True)
        begin.assert_not_called()
        self.assertEqual((self.jobs / "j1.json").read_text(), before)

    def test_moved_to_a_computer_with_a_license_it_still_waits_for_the_rest(self):
        record = self.blocked({**CLIENT, "requirement_ids": []})
        record["handover"] = {"to": "Pro", "to_key": machine_fit.this_key(), "from": "Air", "why": "No license.", "at": time.time()}
        self.save(record)
        self.assertEqual(ui.UIServer._start_taken_over(self.server, self.project, set()), [])
        saved = ui.read_json_file(self.jobs / "j1.json")
        self.assertNotIn("blocker", saved)
        self.assertTrue(saved["stopped_for_resource"])
        shown = ui.job_state(saved, self.project)
        self.assertNotEqual((shown["next"] or {}).get("action"), "resume")
        self.assertEqual((ui.UIServer.continue_supplied_jobs(self.server, self.project), self.started), ([], []))


class CheckTests(Blocked):
    def check(self):
        handler = SimpleNamespace(_resume_cleared_jobs=lambda root, force=False: self.resume())
        return ui.UIHandler._check_requirement(handler, self.project, "j1")

    def test_check_license_says_what_it_found_and_carries_on_only_when_that_was_all(self):
        record = self.blocked({**CLIENT, "requirement_ids": []}, tasks=WAITS)
        self.save(record)
        said = self.check()
        self.assertFalse(said["cleared"])
        self.assertIn("still has no valid license", said["message"])
        self.license_there()
        said = self.check()
        self.assertEqual((said["cleared"], said["resumed"]), (True, False))
        self.assertIn("Still missing: DAoC client folder", said["message"])
        self.save(self.found(record))
        self.assertEqual(self.check()["resumed"], True)


if __name__ == "__main__":
    unittest.main()
