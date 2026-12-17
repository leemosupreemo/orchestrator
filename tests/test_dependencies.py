"""Getting what a job needs comes before its work (orchestrator/dependencies.py): what the project or this computer has is used without
asking, a known missing thing isn't found out again by another attempt, and the work carries on by itself once it's there."""
import json
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import dependencies, local_references as local, references, required_resources as needs, resource_recovery as recovery
from orchestrator.web import server as ui
from tests.test_local_references import Folders
from tests.test_required_resources import CLIENT, SPAWNS, job

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
FFMPEG = {"id": "N-9", "name": "FFmpeg", "why": "Converts sounds.", "kind": "tool", "check": "command:ffmpeg", "requirement_ids": ["R-1"]}


def on_path(*names):
    return mock.patch("orchestrator.build_tools.default_which", lambda tool: tool in names)


class Project(Folders):
    def setUp(self):
        super().setUp()
        self.runtime = self.project / ".orchestrator"
        self.jobs = self.runtime / "jobs"
        self.jobs.mkdir(parents=True)
        local.allow(str(self.game))

    def found(self, record=None):
        """A job whose client folder was added and found."""
        record = record or job(CLIENT, SPAWNS, stopped_for_resource=True)
        rid = needs.recorded(record)[0]["id"]
        references.add(record, [{**self.ref(), "supplies": [rid]}])
        ref = record["reference_artifacts"][0]
        self.assertEqual(needs.conclude(record, rid, {"found": True, "reference": ref["id"], "path": str(self.game / "zones"), "note": "Zone files"}, self.project), "found")
        for entry in needs.recorded(record):
            needs.searched(record, entry)  # the same look covers the rest
        return record


class ReuseTests(Project):
    def test_what_one_job_found_is_there_for_the_next(self):
        first = self.found()
        self.assertEqual(dependencies.remember(first, self.runtime), ["DAoC client folder"])
        self.assertEqual(dependencies.remember(first, self.runtime), [])
        has = references.of_project(self.runtime)[0]["has"]
        self.assertEqual([(h["name"], h["computer"], h["path"]) for h in has], [("DAoC client folder", "Pro", str(self.game / "zones"))])
        self.assertNotIn("supplies", references.of_project(self.runtime)[0])
        self.assertIn("Found to have: DAoC client folder", references.project_index(self.runtime))
        second = job({**CLIENT, "name": "Client folder of DAoC"}, SPAWNS)
        self.assertEqual(dependencies.supply(second, self.project, self.runtime), ["Client folder of DAoC"])
        self.assertEqual([n["name"] for n in needs.still_open(second)], ["NPC spawn data"])
        self.assertEqual(needs.verdict(second, needs.recorded(second)[0])["state"], "found")
        self.assertEqual(dependencies.supply(second, self.project, self.runtime), [])

    def test_one_that_is_gone_or_only_shares_a_word_is_not_used(self):
        dependencies.remember(self.found(), self.runtime)
        for name in ("DAoC spawn table", "Client"):
            self.assertEqual(dependencies.supply(job({**CLIENT, "name": name}), self.project, self.runtime), [], name)
        (self.game / "zones" / "zone000.mpk").unlink()
        (self.game / "zones").rmdir()
        record = job(CLIENT)
        dependencies.supply(record, self.project, self.runtime)
        self.assertIsNone(needs.verdict(record, needs.recorded(record)[0]))  # added, but nobody says it's there
        local.disallow(str(self.game))
        self.assertEqual(dependencies.supply(job(CLIENT), self.project, self.runtime), [])

    def test_one_on_another_computer_says_where_to_go_on(self):
        dependencies.remember(self.found(), self.runtime)
        with mock.patch.object(local, "this_computer", lambda: "Air"):
            record = job(CLIENT, stopped_for_resource=True)
            self.assertEqual(dependencies.supply(record, self.project, self.runtime), ["DAoC client folder"])
            self.assertEqual(recovery.elsewhere(record, self.project)["computer"], "Pro")
            self.assertIsNone(dependencies.waiting(record, self.project))

    def test_nothing_unproven_or_from_an_app_is_kept(self):
        record = job(CLIENT)
        references.add(record, [{**self.ref(), "supplies": [needs.recorded(record)[0]["id"]]}])
        self.assertEqual(dependencies.remember(record, self.runtime), [])
        record = self.found(job(CLIENT))
        record["reference_artifacts"][0]["provider"] = "jira"
        self.assertEqual(dependencies.remember(record, self.runtime), [])


class ComputerTests(Project):
    def test_a_program_is_looked_for_each_time_and_offered_to_install(self):
        record = job(FFMPEG, tasks=[{"title": "Sounds", "resources": ["N-9"]}], stopped_for_resource=True)
        with on_path():
            shown = needs.for_page(record, [])[0]
            self.assertEqual((shown["state"], shown["addable"]), ("missing", False))
            with mock.patch("orchestrator.build_tools.describe_tool", return_value={"id": "ffmpeg", "name": "FFmpeg", "installable": True}), \
                    mock.patch("orchestrator.build_tools.is_valid_install_id", return_value=True):
                self.assertEqual(needs.for_page(record, [])[0]["install"]["id"], "ffmpeg")
            state = ui.job_state(record, self.project)
            self.assertIsNone(state["next"])  # trying again can't help
            self.assertIn("carries on by itself", state["reason"])
            self.assertIsNone(dependencies.waiting(record, self.project))
        with on_path("ffmpeg"):
            self.assertEqual(needs.still_open(record), [])
            self.assertEqual(needs.for_page(record, [])[0]["state"], "ready")
            self.assertEqual(dependencies.waiting(record, self.project), {"action": "resume"})

    def test_a_license_that_is_there_may_still_be_refused(self):
        entry = needs.read([{"name": "Unity license", "kind": "license", "check": "license:unity"}])[0]
        with mock.patch("orchestrator.build_tools.unity_license_in_env", return_value=False), \
                mock.patch("orchestrator.build_tools._ask_unity", return_value=None):
            for files, state in (([], "absent"), ([Path("x")], "unclear")):
                with mock.patch("orchestrator.build_tools.unity_license_files", return_value=files):
                    self.assertEqual(needs.here_now(entry), state)

    def test_an_ai_cannot_have_a_command_run_or_an_odd_address_shown(self):
        read = lambda **more: needs.read([{"name": "Thing", "kind": "tool", **more}])[0]
        for bad in ("command:rm -rf /", "command:../x", "command:$(id)", "sh"):
            self.assertNotIn("check", read(check=bad), bad)
        for bad in ("http://a.example", "javascript:alert(1)", "https://user:pw@a.example/x", "https://localhost/x", "https://a.example/\"><b"):
            self.assertNotIn("source", read(source={"url": bad}), bad)
        self.assertEqual(read(source={"url": "https://a.example/get", "note": " Needs  an account "})["source"], {"url": "https://a.example/get", "note": "Needs an account"})


class NoRepeatTests(Project):
    def single(self):
        record = job(type="bug-fix", tasks=[])
        record["plan"]["tasks"] = []
        needs.lacked(record, [{"name": "DAoC client folder", "kind": "folder"}])
        return record

    def test_a_job_is_not_tried_again_for_something_still_missing(self):
        record = self.single()
        self.assertIn("DAoC client folder", dependencies.stopped(record))
        self.assertTrue(recovery.standing(record)["waits"])
        needs.planned(record)
        self.assertEqual(dependencies.stopped(record), "")  # a new plan is worth one attempt
        self.assertEqual(len(needs.still_open(record)), 1)

    def test_neither_a_run_nor_a_fix_asks_an_ai(self):
        import debug_job
        import worker_run
        record = self.single()
        with mock.patch.object(worker_run, "ROOT", self.project), mock.patch.object(worker_run, "OUTPUT_DIR", self.runtime / "output"):
            self.assertIn("isn't tried again", worker_run.look_for_dependencies(record))
        path = self.jobs / "j1.json"
        path.write_text(json.dumps({**record, "status": "debugging", "debug_phase": "propose", "iteration": 1, "max_iterations": 8}))
        with mock.patch.object(debug_job, "ROOT", self.project), mock.patch.object(debug_job, "OUTPUT_DIR", self.runtime / "output"), \
                mock.patch.object(debug_job, "run_propose") as ask:
            debug_job.run_debug_iteration(path, manual=True)
        ask.assert_not_called()
        saved = json.loads(path.read_text())
        self.assertEqual((saved["status"], saved["iteration"], saved["stopped_for_resource"]), ("human-needed", 1, True))


class InstructionTests(unittest.TestCase):
    """What the AIs are told matches what is read from them."""

    def test_planners_and_builders_are_offered_every_kind_and_the_checks(self):
        prompts = Path(__file__).resolve().parents[1] / "orchestrator" / "prompts"
        for name in ("planner_feature", "planner_spec", "planner_bug", "builder_bug", "builder_infra", "builder_feature_task"):
            text = (prompts / f"{name}.md").read_text(encoding="utf-8")
            offered = next(set(m.split("|")) for m in re.findall(r'"kind": "([a-z|]+)"', text) if "folder" in m)
            self.assertEqual(offered, set(needs.KINDS), name)
            self.assertIn('"check": "command:', text, name)
        for name in ("planner_feature", "planner_spec", "planner_bug"):
            self.assertIn(needs.UNITY_LICENSE, (prompts / f"{name}.md").read_text(encoding="utf-8"), name)


class CarryOnTests(Project):
    def setUp(self):
        super().setUp()
        self.started = []
        self.server = SimpleNamespace(
            sessions=SimpleNamespace(running_job_ids=lambda: set(), start=lambda key, title, argv, *a, **k: self.started.append((key, argv)) or SimpleNamespace()),
            _publishing_jobs=set(), child_env=lambda: {}, audit=mock.Mock())
        permitted = mock.patch("orchestrator.scripts.model_router.local_machine_permitted", return_value=True)
        permitted.start()
        self.addCleanup(permitted.stop)

    def save(self, record):
        ui.write_json_file(self.jobs / "j1.json", record)

    def look(self):
        return ui.UIServer.continue_supplied_jobs(self.server, self.project)

    def test_what_was_added_is_looked_at_once_then_the_job_resumes(self):
        record = job(CLIENT, stopped_for_resource=True)
        self.save(record)
        self.assertEqual(self.look(), [])  # still missing
        rid = needs.recorded(record)[0]["id"]
        references.add(record, [{**self.ref(), "supplies": [rid]}])
        self.save(record)
        self.assertEqual((self.look(), self.look()), (["j1"], []))
        self.assertEqual([k for k, _ in self.started], ["check_resource"])
        seen = ui.read_json_file(self.jobs / "j1.json")
        for found, then in ((False, []), (None, []), (True, ["j1"])):
            again = json.loads(json.dumps(seen))
            needs.conclude(again, rid, {"found": found, "reference": again["reference_artifacts"][0]["id"], "path": "zones", "note": "n"}, self.project)
            self.save(again)
            self.assertEqual(self.look(), then, found)
        self.assertEqual(self.started[-1][0], "resume")
        self.assertEqual(self.look(), [])  # once an hour at most

    def test_a_job_waiting_for_the_person_or_stopped_for_something_else_is_left_alone(self):
        for more in ({"paused_by_user": {"at": 1}}, {"human_clarification_question": "Which?"}, {"moved_to": "Air"}, {"stopped_for_resource": False},
                     {"status": "planned"}, {"blocker": {"kind": "tool", "key": "x"}}):
            self.save({**self.found(), **more})
            self.assertEqual(self.look(), [], more)

    def test_the_person_is_told_whether_adding_it_starts_anything(self):
        for stopped in (True, False):
            record = job(CLIENT, stopped_for_resource=stopped)
            self.save(record)
            rid = needs.recorded(record)[0]["id"]
            message = ui.change_references(self.project, "j1", {"urls": ["https://x.test/client"], "resources": [rid]})["message"]
            (self.assertIn if stopped else self.assertNotIn)("carries on by itself", message)

    def test_another_jobs_find_carries_this_one_on(self):
        self.save(job(CLIENT, stopped_for_resource=True))
        dependencies.remember(self.found(), self.runtime)
        self.assertEqual(self.look(), ["j1"])
        self.assertEqual([k for k, _ in self.started], ["resume"])


if __name__ == "__main__":
    unittest.main()
