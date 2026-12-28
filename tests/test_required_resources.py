"""What only the person can provide is one list (orchestrator/required_resources.py): planning, building and review add to it, it outlives
the plan or review that named it, and the status card, References, the tasks and Verification all say the same from it."""
import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

from orchestrator import acceptance, blockers, living_spec, next_step, oversight, references, required_resources as needs, \
    resource_check as check, resource_recovery as recovery, task_states, verification_status
from orchestrator.web import server
from tests.test_local_references import Folders
from tests.test_web_ui import ServerTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))

CLIENT = {"id": "N-1", "name": "DAoC client folder", "why": "Rebuilds the missing textures.", "kind": "folder", "requirement_ids": ["R-1"]}
SPAWNS = {"id": "N-2", "name": "NPC spawn data", "why": "Shows where NPCs belong.", "kind": "file", "requirement_ids": ["R-2"]}
DEVICE = {"id": "N-3", "name": "Run on a phone", "why": "Shows it works on one.", "kind": "evidence", "requirement_ids": ["R-2"]}
FILE = {"url": "https://x.test/a", "name": "stuff"}


def job(*resources, tasks=None, **more):
    made = {"job_id": "j1", "title": "Camelot", "type": "feature-plan", "status": "human-needed", "raw_input": "Textures and NPCs in place",
            "last_error": "No model could answer: x",
            "spec": {"functional_requirements": [{"id": "R-1", "text": "Textures in place", "provenance": "explicit"},
                                                 {"id": "R-2", "text": "NPCs in place", "provenance": "explicit"}]},
            "plan": {"tasks": tasks or [{"title": "Textures", "requirement_ids": ["R-1"], "resources": ["N-1"]},
                                        {"title": "NPCs", "requirement_ids": ["R-2"], "resources": ["N-2"]}],
                     "required_resources": copy.deepcopy(list(resources))}, **more}
    living_spec.ensure_intent_baseline(made)
    needs.planned(made)
    return made


def names(entries):
    return [n["name"] for n in entries]


def ids(record):
    return {n["name"]: n["id"] for n in needs.everything(record)}


class RecordTests(unittest.TestCase):
    def test_a_new_plan_keeps_what_it_forgot_and_restates_the_rest_under_the_same_id(self):
        record = job(CLIENT, SPAWNS)
        before = ids(record)
        record["plan"] = {"required_resources": [{"id": "x", "name": "Client folder of DAoC", "why": "New reason", "kind": "folder"}],
                          "tasks": [{"title": "T", "resources": ["x", "made up"]}]}
        needs.planned(record)
        needs.planned(record)  # saving twice changes nothing
        self.assertEqual(len(record["required_resources"]), 2)
        self.assertEqual(record["plan"]["tasks"][0]["resources"], [before["DAoC client folder"]])
        self.assertEqual(record["required_resources"][0]["why"], "New reason")
        self.assertIn(before["NPC spawn data"], needs.planning_block(record))

    def test_what_a_review_found_outlives_that_review(self):
        record = job()
        record["verification"] = {"findings": [{"id": "P-1", "kind": "external_prerequisite", "summary": "A spawn dump is required"}]}
        needs.record(record)
        record["verification"] = {"status": "approved", "findings": []}
        needs.planned(record)
        self.assertEqual(names(needs.still_open(record)), ["A spawn dump is required"])
        record["verification"] = {"status": "approved", "resolved_findings": ["P-1: the dump is in the plan now"]}
        needs.planned(record)
        self.assertEqual(needs.still_open(record), [])

    def test_a_review_finding_about_a_listed_one_is_that_one(self):
        record = job(CLIENT, SPAWNS)
        rid = ids(record)["DAoC client folder"]
        record["verification"] = {"findings": [{"id": "P-1", "kind": "external_prerequisite", "summary": "Original art is absent", "resource": rid}]}
        self.assertEqual(len(needs.everything(record)), 2)
        self.assertEqual([p["id"] for p in blockers.unresolved_external_prerequisites(record)], ["P-1"])

    def test_bad_answers_are_dropped_and_an_unknown_kind_is_never_a_file_to_add(self):
        self.assertEqual(needs.read("nonsense"), [])
        self.assertEqual(needs.read([{"why": "no name"}, 4, {"name": "  "}]), [])
        self.assertEqual([n["kind"] for n in needs.read(["A physical iPhone", "An App Store account", "Game client folder", {"name": "Spawn dump", "kind": "?"}])],
                         ["access", "access", "folder", "file"])

    def test_an_older_plan_still_says_what_it_did_without_once_each(self):
        record = {"job_id": "j", "status": "human-needed", "plan": {"tasks": [{"title": "T"}], "assumptions": [
            "No authorized local client source is available to regenerate missing textures in this job; it remains blocked.",
            "No authorized local client source is available to regenerate missing textures in this workspace/job. (No path was given.)",
            "No private spawn dump and no runtime/device evidence are available for NPC verification in this workspace; `.local/x` is absent.",
            "No analytics SDK is available, so events are logged.", "No. Treat it as blocked."]}}
        found = needs.still_open(record)
        self.assertEqual([(n["name"], n["kind"]) for n in found], [("Client source", "folder"), ("Spawn dump", "file"), ("Runtime/device evidence", "evidence")])
        self.assertEqual(found[0]["why"], "Needed to regenerate missing textures.")
        needs.record(record)
        self.assertNotIn("required_resources", record)  # a guess is not put on the record until the person acts on it
        record["status"] = "completed"
        self.assertEqual(needs.still_open(record), [])
        record["status"], record["plan"]["required_resources"] = "human-needed", []
        self.assertEqual(needs.still_open(record), [])  # a plan that says nothing is missing is believed

    def test_waived_proven_optional_and_settled_ones_are_not_asked_for(self):
        record = job(CLIENT, SPAWNS, {"name": "Style guide", "kind": "file", "required": False})
        self.assertEqual(len(needs.still_open(record)), 2)
        record["waived"] = {"R-1": {"reason": "later"}}
        record["outcome_verification"] = [{"id": "R-2", "status": "met"}]
        self.assertEqual(needs.still_open(record), [])


class StateTests(ServerTestCase):
    def state(self, record):
        return server.job_state(record, self.root)

    def test_why_it_stopped_and_what_is_missing_are_said_apart(self):
        record = job(CLIENT, SPAWNS, DEVICE, tasks=[{"title": "Independent"}], ai_modified_files=["a", "b", "c", "d", "e"])
        shown = self.state(record)
        self.assertIn("no AI model could finish the last step", shown["reason"])
        self.assertEqual(shown["resources"]["title"], "2 resources needed")  # proof on a device is Verification's, not something to attach
        self.assertIn("DAoC client folder, NPC spawn data.", shown["resources"]["text"])
        self.assertEqual(shown["next"]["action"], "resume")  # there is work that needs neither

    def test_with_nothing_else_to_do_the_button_adds_what_is_missing(self):
        record = job(CLIENT, SPAWNS)
        shown = self.state(record)
        self.assertEqual(shown["next"], {"action": "add_reference", "label": "Add required reference", "params": {"resource": ids(record)["DAoC client folder"]}})
        self.assertIn("no AI model could finish", shown["reason"])
        self.assertNotIn("Resume", shown["reason"])
        record["stopped_for_resource"] = True
        self.assertNotIn("no AI model", self.state(record)["reason"])

    def test_one_supplied_resumes_its_task_and_the_other_is_still_asked_for(self):
        record = job(CLIENT, SPAWNS)
        references.add(record, [{**FILE, "supplies": [ids(record)["DAoC client folder"]]}])
        shown = self.state(record)
        self.assertEqual((shown["next"]["action"], shown["next"]["label"]), ("resume", "Resume work"))
        self.assertIn("Still missing: NPC spawn data", shown["reason"])
        self.assertEqual([t["state"] for t in task_states.compute(record, [])["tasks"]], ["ready", "waiting_prerequisite"])
        references.add(record, [{"url": "https://x.test/b", "name": "more", "supplies": [ids(record)["NPC spawn data"]]}])
        self.assertEqual(self.state(record)["label"], "Ready to continue")

    def test_what_the_plan_did_without_updates_the_plan(self):
        for status in ("human-needed", "planned"):
            record = job(CLIENT, tasks=[{"title": "Write down that textures are missing"}], status=status, last_error="")
            references.add(record, [{**FILE, "supplies": [ids(record)["DAoC client folder"]]}])
            shown = self.state(record)
            self.assertEqual((shown["next"]["action"], shown["next"]["label"]), ("revise", "Update plan"), status)
            recovery.planned(record)
            self.assertNotEqual((self.state(record)["next"] or {}).get("label"), "Update plan")

    def test_removing_it_asks_again(self):
        record = job(CLIENT, SPAWNS)
        references.add(record, [{**FILE, "supplies": [ids(record)["DAoC client folder"]]}])
        references.remove(record, record["reference_artifacts"][0]["id"])
        self.assertEqual(len(needs.still_open(record)), 2)
        self.assertEqual(self.state(record)["next"]["action"], "add_reference")

    def test_finishing_a_smaller_plan_does_not_claim_the_request(self):
        record = job(CLIENT, tasks=[{"title": "Record"}], status="completed")
        self.assertIn("original request isn't fully met", self.state(record)["resources"]["title"])
        self.assertNotIn("resources", self.state(job(status="completed")))

    def test_supplying_proves_nothing(self):
        record = job(CLIENT, SPAWNS, completed_task_indices=[0, 1], status="review-needed", last_error="")
        gaps = acceptance.missing_completion_evidence(record)
        self.assertTrue(gaps)
        for name, rid in ids(record).items():
            references.add(record, [{"url": f"https://x.test/{rid}", "name": name, "supplies": [rid]}])
        self.assertEqual(acceptance.missing_completion_evidence(record), gaps)

    def test_verification_names_what_the_proof_waits_for_instead_of_a_check_that_cannot_help(self):
        record = job(CLIENT, SPAWNS, completed_task_indices=[0, 1], last_error="")
        found = verification_status.summarize(record)
        self.assertEqual((found["state"], found["action"]["action"]), ("blocked", "add_reference"))
        self.assertEqual([r["why"] for r in found["requirements"]], ["Waits for: DAoC client folder", "Waits for: NPC spawn data"])
        self.assertEqual(next_step.decide(self.state(record), found)["next"]["action"], "add_reference")


class PageTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.root / ".orchestrator" / "jobs" / "j1.json"

    def save(self, record):
        self.path.write_text(json.dumps(record))
        return ids(record)

    def saved(self):
        return json.loads(self.path.read_text())

    def test_adding_for_one_links_it_by_id_whatever_it_is_called(self):
        rid = self.save(job(CLIENT, SPAWNS))["NPC spawn data"]
        server.change_references(self.root, "j1", {"urls": ["https://x.test/zzz"], "resource": rid, "share": True})
        record = self.saved()
        self.assertEqual(names(needs.still_open(record)), ["DAoC client folder"])
        self.assertNotIn("supplies", references.of_project(server.runtime_dir(self.root))[0])
        rows = needs.for_page(record, server.job_references(self.root, record, "j1"), self.root)
        self.assertEqual([(r["name"], r["state"], r["tasks"]) for r in rows], [("DAoC client folder", "missing", [1]), ("NPC spawn data", "added", [2])])

    def test_one_already_attached_can_turn_out_to_be_it(self):
        record = job(CLIENT)
        references.add(record, [FILE])
        rid = self.save(record)["DAoC client folder"]
        server.change_references(self.root, "j1", {"urls": [FILE["url"]], "resource": rid})
        self.assertEqual((len(self.saved()["reference_artifacts"]), needs.still_open(self.saved())), (1, []))

    def test_added_during_a_run_it_counts_once_the_run_takes_it_in(self):
        rid = self.save(job(CLIENT))["DAoC client folder"]
        server.change_references(self.root, "j1", {"urls": [FILE["url"]], "resource": rid}, running=True)
        self.assertEqual(len(needs.still_open(self.saved())), 1)
        record, runtime = self.saved(), server.runtime_dir(self.root)
        references.settle(runtime, record, "j1")
        self.assertEqual(needs.still_open(record), [])

    def test_one_reference_can_have_several_and_each_is_linked(self):
        found = self.save(job(CLIENT, SPAWNS))
        server.change_references(self.root, "j1", {"urls": [FILE["url"]], "resources": list(found.values())})
        record = self.saved()
        self.assertEqual(needs.still_open(record), [])
        self.assertEqual([len(needs.suppliers(record, n)) for n in record["required_resources"]], [1, 1])
        rid = record["reference_artifacts"][0]["id"]
        server.change_references(self.root, "j1", {"resources": [found["NPC spawn data"]]}, ref=rid)  # it only had one of them after all
        self.assertEqual(names(needs.still_open(self.saved())), ["DAoC client folder"])

    def test_a_second_reference_joins_the_first_instead_of_replacing_it(self):
        rid = self.save(job(CLIENT))["DAoC client folder"]
        for name in ("a", "b"):
            server.change_references(self.root, "j1", {"urls": [f"https://x.test/{name}"], "resource": rid})
        record = self.saved()
        self.assertEqual(len(needs.suppliers(record, record["required_resources"][0])), 2)
        references.remove(record, record["reference_artifacts"][0]["id"])
        self.assertEqual(needs.still_open(record), [])  # the other one still has it

    def test_something_already_attached_is_used_without_attaching_it_again(self):
        record = job(CLIENT, SPAWNS, external_links=[{"provider": "jira", "ref": "X-1", "url": "https://jira.test/X-1", "title": "Ticket"}])
        references.add(record, [{**FILE, "supplies": [ids(record)["DAoC client folder"]]}])
        found = self.save(record)
        rows = server.job_references(self.root, record, "j1")
        said = server.change_references(self.root, "j1", {"resources": [found["NPC spawn data"]], "use": [rows[0]["id"]]})["message"]
        self.assertEqual((len(self.saved()["reference_artifacts"]), needs.still_open(self.saved())), (1, []))
        self.assertNotIn("Added. The", said)
        server.change_references(self.root, "j1", {"resources": [found["NPC spawn data"]], "use": [rows[1]["id"]]})  # a ticket with no saved copy
        self.assertEqual(len(server.job_references(self.root, self.saved(), "j1")), 2)
        for body in ({"use": [rows[0]["id"]]}, {"use": ["gone"], "resources": [found["NPC spawn data"]]}, {"resources": ["gone"], "urls": ["https://x.test"]}):
            with self.assertRaises(server.UIError):
                server.change_references(self.root, "j1", body)

    def test_two_said_apart_during_a_run_both_count_after_it(self):
        found = self.save(job(CLIENT, SPAWNS))
        for rid in found.values():
            server.change_references(self.root, "j1", {"urls": [FILE["url"]], "resource": rid}, running=True)
        record = self.saved()
        references.settle(server.runtime_dir(self.root), record, "j1")
        self.assertEqual((len(record["reference_artifacts"]), needs.still_open(record)), (1, []))

    def test_nobody_can_dismiss_what_a_job_needs(self):
        rid = self.save(job(CLIENT))["DAoC client folder"]
        for how in ("done", "not_needed"):
            with self.assertRaises(server.UIError):
                server.change_references(self.root, "j1", {"resource": rid, "settle": how})
        record = self.saved()
        record["required_resources"][0]["settled"] = "not_needed"  # as an earlier version let people say
        self.assertEqual(len(needs.still_open(record)), 1)

    def test_the_check_is_a_run_on_the_job_for_something_it_asks_for(self):
        rid = self.save(job(CLIENT))["DAoC client folder"]
        argv = server.ACTIONS["check_resource"].build({"job": "j1", "id": rid, "ask": "need"}, self.root)
        self.assertEqual(argv[-5:], [str(self.path), "--id", rid, "--ask", "need"])
        with self.assertRaises(server.UIError):
            server.ACTIONS["check_resource"].build({"job": "j1", "id": "gone"}, self.root)
        self.assertNotIn("check_resource", server.SIDE_ACTIONS)  # it saves on the job, so nothing else may work on it meanwhile
        self.assertIn("check_resource", server.LOOKING_ACTIONS)


class LookingTests(Folders):
    """What the AI finds is recorded one resource at a time, only as far as it shows where, and proves nothing."""

    def setUp(self):
        super().setUp()
        from orchestrator import local_references as local
        local.allow(str(self.game))
        (self.game / "spawns.csv").write_text("npc,x,y")
        self.record = job(CLIENT, SPAWNS)
        self.ids = ids(self.record)
        self.client, self.spawns = self.ids["DAoC client folder"], self.ids["NPC spawn data"]
        references.add(self.record, [{**self.ref(), "supplies": [self.client, self.spawns]}])
        self.rid = self.record["reference_artifacts"][0]["id"]

    def page(self, record=None):
        record = record or self.record
        return {n["name"]: n for n in needs.for_page(record, references.records(record, self.project, self.project / ".orchestrator"), self.project)}

    def look(self, reply, rid=None, ask="availability"):
        return check.settle(self.record, rid or self.client, check.run(self.record, rid or self.client, ask, "T", lambda prompt: json.dumps(reply), json.loads), self.project)

    def test_each_one_gets_its_own_answer(self):
        said = self.look({"results": [{"id": self.client, "found": False, "note": "Only a launcher"},
                                      {"id": self.spawns, "found": True, "reference": self.rid, "path": "spawns.csv", "note": "Positions"}]})
        self.assertEqual(said, "Not found: DAoC client folder. Only a launcher. Also found: NPC spawn data.")
        page = self.page()
        self.assertEqual((page["DAoC client folder"]["state"], page["NPC spawn data"]["state"]), ("not_found", "available"))
        self.assertEqual(page["DAoC client folder"]["references"], [{"id": self.rid, "state": "not_found"}])
        self.assertEqual(names(needs.still_open(self.record)), ["DAoC client folder"])
        self.assertIn("not found in what was added", recovery.standing(self.record, self.project)["text"])
        references.add(self.record, [{**FILE, "supplies": [self.client]}])  # something nobody has looked in
        self.assertEqual(needs.still_open(self.record), [])
        self.assertEqual([r["state"] for r in self.page()["DAoC client folder"]["references"]], ["not_found", "added"])  # what was seen in the first still stands
        self.assertIn("were added", recovery.next_move(self.record, self.project)["reason"])
        references.remove(self.record, self.rid)
        self.assertEqual(names(needs.still_open(self.record)), ["NPC spawn data"])

    def test_found_takes_a_place_that_exists_in_something_on_the_job(self):
        outside = self.game.parent / "elsewhere.txt"
        outside.write_text("x")
        for claim in ({"reference": self.rid, "path": "nope.csv"}, {"reference": self.rid, "path": str(outside)}, {"reference": self.rid}, {"reference": "made-up", "path": "spawns.csv"},
                      {"reference": "", "path": "../elsewhere.txt"}):
            self.look({"results": [{"id": self.client, "found": True, "note": "There", **claim}]})
            self.assertEqual(self.page()["DAoC client folder"]["state"], "unclear", claim)

    def test_replacing_what_a_reference_points_to_makes_it_unchecked_again(self):
        self.look({"results": [{"id": self.client, "found": True, "reference": self.rid, "path": str(self.game), "note": "Art"}]})
        self.assertEqual(self.page()["DAoC client folder"]["state"], "available")
        references.update(self.record, self.rid, source={"url": "https://x.test/new", "name": "new"})
        self.assertEqual(self.page()["DAoC client folder"]["state"], "added")

    def test_a_folder_only_another_computer_has_is_never_called_empty(self):
        self.record["reference_artifacts"][0]["locations"] = [{"computer": "Air", "path": "/x"}]
        self.look({"results": [{"id": self.client, "found": False, "note": "Nothing there"}]})
        self.assertEqual(needs.verdict(self.record, needs.recorded(self.record)[0])["state"], "unclear")

    def test_it_is_found_in_something_nobody_said_had_it(self):
        record = self.record = job(CLIENT, SPAWNS)
        references.add(record, [self.ref()])
        rid = record["reference_artifacts"][0]["id"]
        text = check.prompt(record, self.client, "availability", "T")
        self.assertIn(self.spawns, text)  # the others are looked for in the same turn
        self.look({"results": [{"id": self.client, "found": False}, {"id": self.spawns, "found": True, "reference": rid, "path": "spawns.csv", "note": "Positions"}]})
        self.assertEqual(self.page()["NPC spawn data"]["references"], [{"id": rid, "state": "available"}])

    def test_finding_it_after_a_plan_did_without_it_updates_the_plan(self):
        self.record["plan"]["tasks"] = [{"title": "Write down that it is missing"}]
        self.look({"results": [{"id": self.client, "found": True, "reference": self.rid, "path": "spawns.csv", "note": "Art"}]})
        self.assertEqual(recovery.next_move(self.record, self.project)["button"], "Update plan")
        gaps = acceptance.missing_completion_evidence({**self.record, "completed_task_indices": [0], "status": "review-needed"})
        self.assertTrue(gaps)

    def test_a_review_holds_the_job_again_when_it_is_not_there(self):
        self.record["verification"] = {"findings": [{"id": "P-1", "kind": "external_prerequisite", "summary": "Client art is absent", "resource": self.client, "supplied_by": self.rid}]}
        self.assertEqual(blockers.unresolved_external_prerequisites(self.record), [])  # an id on its own, as older records have it
        self.look({"results": [{"id": self.client, "found": False}]})
        self.assertEqual(len(blockers.unresolved_external_prerequisites(self.record)), 1)

    def test_a_build_that_cannot_find_it_says_so(self):
        needs.lacked(self.record, [{"name": "NPC spawn data"}], self.record["plan"]["tasks"][1])
        self.assertEqual(self.page()["NPC spawn data"]["state"], "not_found")
        self.assertEqual([t["state"] for t in task_states.compute(self.record, [])["tasks"]], ["ready", "waiting_prerequisite"])

    def test_another_way_settles_nothing_until_a_plan_takes_it_and_keeps_the_requirement(self):
        answer = {"results": [{"id": self.client, "found": False}], "alternative": {"possible": True, "how": "Render them from the models", "meets": ["R-1"]}}
        self.look(answer, ask="need")
        before = copy.deepcopy(self.record["spec"])
        self.assertIn(self.client, [n["id"] for n in needs.still_open(self.record)])
        move = recovery.next_move(self.record, self.project)
        self.assertEqual((move["label"], move["button"]), ("There may be another way", "Update plan"))
        self.assertIn("Keep every requirement", move["params"]["change"])
        self.assertIn("ANOTHER WAY", needs.planning_block(self.record))
        for tasks, gone in (([{"title": "T", "requirement_ids": ["R-2"]}], False), ([{"title": "T", "requirement_ids": ["R-1"]}], True)):
            planned = copy.deepcopy(self.record)
            planned["plan"] = {"tasks": tasks, "required_resources": []}
            needs.planned(planned, self.project)
            self.assertEqual(self.client not in [n["id"] for n in needs.still_open(planned)], gone, tasks)  # a plan that drops the requirement settles nothing
            self.assertEqual(planned["spec"], before)

    def test_a_way_that_does_not_meet_every_requirement_is_not_one(self):
        self.look({"results": [{"id": self.client, "found": False}], "alternative": {"possible": True, "how": "Grey boxes", "meets": []}}, ask="need")
        self.assertEqual(self.page()["DAoC client folder"]["reassessed"], {"possible": False, "how": "Grey boxes"})
        self.assertNotEqual((recovery.next_move(self.record, self.project) or {}).get("label"), "There may be another way")

    def test_an_answer_that_cannot_be_read_changes_nothing(self):
        before = copy.deepcopy(self.record)
        asked = []
        for reply in ("[]", "{}", json.dumps({"results": [{"id": "other", "found": True}]})):
            with self.assertRaises(check.CheckError):
                check.run(self.record, self.client, "availability", "T", lambda prompt: asked.append(prompt) or reply, json.loads)
        self.assertEqual((len(asked), self.record), (6, before))

    def test_a_new_plan_says_for_each_whether_it_found_it(self):
        self.assertIn("SUPPLIED, NOT CHECKED", needs.planning_block(self.record))
        spec = living_spec.normalize({"title": "T", "intent": "i", "functional_requirements": [{"id": "R-1", "text": "x"}], "required_resources": [
            {**CLIENT, "id": self.client, "found": False, "note": "Launcher only"},
            {**SPAWNS, "id": self.spawns, "found": True, "reference": self.rid, "path": "spawns.csv", "note": "Positions"}]}, raw_input="x")
        self.record["plan"] = {"tasks": [{"title": "T"}], "required_resources": spec["required_resources"]}
        needs.planned(self.record, self.project)
        page = self.page()
        self.assertEqual((page["DAoC client folder"]["state"], page["NPC spawn data"]["state"]), ("not_found", "available"))
        self.assertNotIn("plan_lacked", json.dumps(self.record))  # the plan that found it knows

    def test_access_nobody_can_confirm_lets_the_work_try_and_stays_visible(self):
        record = self.record = job({"id": "a", "name": "Firebase sign-in", "kind": "access"}, tasks=[{"title": "T", "resources": ["a"]}])
        rid = ids(record)["Firebase sign-in"]
        self.look({"results": [{"id": rid, "note": "Can't tell from here"}]}, rid)
        self.assertEqual(needs.still_open(record), [])
        self.assertEqual(self.page()["Firebase sign-in"]["state"], "unclear")


class CheckRunTests(ServerTestCase):
    def test_the_run_saves_what_was_found_and_a_failure_changes_nothing(self):
        import job_actions
        path = self.root / ".orchestrator" / "jobs" / "j1.json"
        record = job(CLIENT)
        path.write_text(json.dumps(record))
        rid = ids(record)["DAoC client folder"]

        def fail(_prompt):
            raise RuntimeError("No model could answer")
        self.assertEqual(job_actions.check_resource(path, rid, llm=fail), 1)
        self.assertEqual(json.loads(path.read_text()), record)
        self.assertEqual(job_actions.check_resource(path, rid, llm=lambda p: json.dumps({"results": [{"id": rid, "found": False, "note": "Not here"}]})), 0)
        self.assertEqual(json.loads(path.read_text())["required_resources"][0]["checked"]["state"], "absent")


class FolderTests(Folders):
    def test_a_folder_says_whether_it_can_be_used_here(self):
        from orchestrator import local_references as local
        local.allow(str(self.game))
        record = job(CLIENT)
        references.add(record, [{**self.ref(), "supplies": [ids(record)["DAoC client folder"]]}])
        page = lambda: needs.for_page(record, references.records(record, self.project, self.project / ".orchestrator"), self.project)[0]["state"]
        self.assertEqual(page(), "added")  # it can be opened, but nobody has looked for this in it
        local.disallow(str(self.game))
        self.assertEqual(page(), "unavailable")


class PlannerTests(unittest.TestCase):
    def test_a_spec_keeps_the_list_only_when_the_planner_gave_one(self):
        raw = {"title": "T", "intent": "i", "functional_requirements": [{"id": "R-1", "text": "x"}]}
        self.assertNotIn("required_resources", living_spec.normalize(dict(raw), raw_input="x"))
        self.assertEqual(living_spec.normalize({**raw, "required_resources": []}, raw_input="x")["required_resources"], [])
        self.assertEqual(names(living_spec.normalize({**raw, "required_resources": [CLIENT]}, raw_input="x")["required_resources"]), ["DAoC client folder"])

    def test_supplying_or_listing_one_does_not_undo_an_approval(self):
        record = job(CLIENT)
        oversight.approve(record, "person")
        references.add(record, [{**FILE, "supplies": [ids(record)["DAoC client folder"]]}])
        self.assertTrue(oversight._covers_now(record["plan_approval"], record, None))


SCRIPT = r"""
const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const cut = (from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));
const esc = (v) => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const act = (name, params) => `data-action="${name}" data-params="${esc(JSON.stringify(params))}"`;
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`, formatBytes = String;
const state = {};
const installToolButtonHtml = (tool) => tool ? `<button data-install-tool="${tool.id}">Install ${tool.name}…</button>` : '';
eval(cut('const REF_ICON', '// The project\'s own: saved once') + cut('// What a reference has, of what', '// The one Add reference dialog') + `
const client = { id: 'N-1', name: 'DAoC <client>', why: 'Rebuilds textures.', kind: 'folder', state: 'missing', addable: true, tasks: [2], references: [], finding: '', note: '', reassessed: null };
const ref = { id: 'r1', name: 'stuff', kind: 'file', storage: 'copy', available: true, detail: 'Copy', can: ['edit'] };
let html = requirementsHtml('j', [], [client]);
assert(html.includes('DAoC &lt;client&gt;') && html.includes('is-missing') && html.includes('Missing:') && html.includes('data-resource-add') && html.includes('Task 2 waits for it.'), 'shown with nothing attached');
assert(!html.includes('data-resource-use'), 'there is nothing to reuse');
assert(requirementsHtml('j', [], []) === '' && !jobReferencesHtml('j', [], false, 0, [client]).includes('data-resource='), 'said in one place');
assert(html.includes('>Find alternative<') && !html.includes('Check availability') && !html.includes('Update plan') && !html.includes('Not needed'), 'it is looked for by itself; the person adds it or asks for another way');
html = requirementsHtml('j', [], [{ ...client, reassessed: { possible: true, how: 'Redraw them' } }], { otherWay: { change: 'x', corrective: true } });
assert(html.includes('Another way: Redraw them') && html.includes('data-action="revise"') && !html.includes('Find alternative'), 'what was found is under the resource, with the way to use it');
const all = [client, { ...client, id: 'N-2', name: 'Spawns', state: 'available', references: [{ id: 'r1', state: 'available' }] }, { ...client, id: 'N-3', name: 'Maps', state: 'not_found', note: 'No maps', references: [{ id: 'r1', state: 'not_found' }] }];
html = requirementsHtml('j', [ref], all);
assert((html.match(/data-resource=/g) || []).length === 2, 'what is missing or was not found');
const row = jobReferencesHtml('j', [ref], false, 0, all);
assert(row.includes('Spawns · ') && row.includes('>Found<') && row.includes('Maps · ') && row.includes('Not found here'), 'a reference says everything it is said to have, each with its own answer');
assert((html.match(/data-resource-use/g) || []).length === 1, 'only what could still be in something attached offers to use it');
const found = { ...client, here: { path: '/Users/me/<x>', folder: true, allow: '/Users/me/<x>' } };
html = requirementsHtml('j', [], [found]);
assert(html.includes('/Users/me/&lt;x&gt;') && html.includes('data-resource-here=') && html.includes('data-resource-add'), 'offered where it is, beside adding another');
state.you = { role: 'member' };
assert(!requirementsHtml('j', [], [found]).includes('data-resource-here=') && requirementsHtml('j', [], [{ ...found, here: { ...found.here, allow: '' } }]).includes('data-resource-here='), 'only an owner allows a folder');
state.you = null;
html = requirementsHtml('j', [], [client], { readOnly: true });
assert(html.includes('Missing:') && !html.includes('<button'), 'a copy of another computer\\'s job only says so');
html = requirementsHtml('j', [], [{ ...client, kind: 'access', addable: false, finding: 'P-1', reassessed: { possible: false, how: 'It signs the build' } }]);
assert(html.includes('confirm_prerequisite') && !html.includes('data-resource-add') && html.includes('Still needed: It signs the build'), 'a review asked: it is confirmed, and nothing is attached');
html = requirementsHtml('j', [], [{ ...client, source: { url: 'https://www.darkageofcamelot.com/download', note: 'Needs an account' } },
  { ...client, id: 'N-4', kind: 'tool', name: 'FFmpeg', addable: false, install: { id: 'ffmpeg', name: 'FFmpeg' } }, { ...client, id: 'N-5', name: 'Unity', state: 'ready', confirmed: false }]);
assert(html.includes('Get it from darkageofcamelot.com') && html.includes('rel="noopener noreferrer"') && html.includes('Needs an account'), 'where to get it, and on what terms');
assert(html.includes('Can be installed') && html.includes('data-install-tool="ffmpeg"') && html.includes('is-met') && html.includes('On this computer (not confirmed yet)') && (html.match(/is-missing/g) || []).length === 2, 'each with its own status and way on');
html = requirementsHtml('j', [], [client, { ...client, id: 'N-6', name: 'Maps', state: 'added', references: [{ id: 'r1', state: 'added' }] }], { blocked: [{ title: 'Unity license required', why: 'No eligible computer has a valid license.', how: ['Open Unity Hub'], actions: '<button>Check license</button>' }] });
assert((html.match(/is-missing/g) || []).length === 2 && html.includes('>Unity license<') && html.includes('Check license') && html.includes('Added, not checked yet') && !html.includes('tone-failed'), 'what stopped the job is one row among them');
html = requirementsHtml('j', [], [client], { blocked: [{ title: 'Unity license required', why: 'x', how: ['y'], actions: '<button>Check license</button>', met: true }] });
assert(html.includes('is-met') && !html.includes('Check license') && html.includes('data-resource-add'), 'one that is there is ticked off while the other still asks');
assert(containsHtml([]) === '' && (containsHtml([{ id: 'a', name: 'A', checked: true }, { id: 'b', name: 'B' }]).match(/ checked/g) || []).length === 1, 'asked only when the job needs something');
const verbose = { ...client, name: 'No game source, package manifest, or test tooling exists in the repo (verified by repo listing/git files); coverage cannot be measured.', why: '', tasks: [] };
html = requirementsHtml('j', [], [verbose]);
assert(!html.includes('verified by repo listing'), 'strips internal AI audit parentheticals');
assert(html.includes('No game source, package manifest, or test tooling exists in the repo.') && html.includes('Coverage cannot be measured.'), 'splits multi-clause finding into plain headline + secondary line');
assert(html.indexOf('>Find alternative<') < html.indexOf('data-resource-add'), 'primary action sits last on the right');
`);
"""


class CardTests(unittest.TestCase):
    def test_references_lists_what_is_missing_first(self):
        app = Path(server.__file__).parent / "static" / "app.js"
        done = subprocess.run(["node", "-e", SCRIPT, str(app)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_requirements_are_flat_inside_status_cards(self):
        css = (Path(server.__file__).parent / "static" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".status-card .requirements,\n.status-card .dep-list {\n  border: 0;\n  border-radius: 0;\n  background: none;", css)
        self.assertIn(".status-card .requirements > .item:only-child > .requirement-icon.is-missing {\n  display: none;", css)
        self.assertIn("user-select: none", css[css.index(".sr-only"):css.index(".sr-only") + 200])


if __name__ == "__main__":
    unittest.main()
