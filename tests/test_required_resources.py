"""What only the person can provide is one list (orchestrator/required_resources.py): planning, building and review add to it, it outlives
the plan or review that named it, and the status card, References, the tasks and Verification all say the same from it."""
import copy
import json
import subprocess
import unittest
from pathlib import Path

from orchestrator import acceptance, blockers, living_spec, next_step, oversight, references, required_resources as needs, \
    resource_recovery as recovery, task_states, verification_status
from orchestrator.web import server
from tests.test_local_references import Folders
from tests.test_web_ui import ServerTestCase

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

    def test_the_persons_word_settles_one_but_not_a_reviews(self):
        record = job({"id": "a", "name": "Firebase sign-in", "kind": "access"}, SPAWNS)
        record["verification"] = {"findings": [{"id": "P-1", "kind": "external_prerequisite", "summary": "NPC spawn data is absent"}]}
        found = self.save(record)
        server.change_references(self.root, "j1", {"resource": found["Firebase sign-in"], "settle": "done"})
        self.assertEqual(names(needs.still_open(self.saved())), ["NPC spawn data"])
        for body in ({"resource": found["NPC spawn data"], "settle": "not_needed"}, {"resource": found["Firebase sign-in"], "settle": "anything"}):
            with self.assertRaises(server.UIError):
                server.change_references(self.root, "j1", body)
        with self.assertRaises(server.UIError):
            server.change_references(self.root, "j1", {"resource": "gone", "urls": ["https://x.test"]})
        self.assertEqual(len(blockers.unresolved_external_prerequisites(self.saved())), 1)


class FolderTests(Folders):
    def test_a_folder_says_whether_it_can_be_used_here(self):
        from orchestrator import local_references as local
        local.allow(str(self.game))
        record = job(CLIENT)
        references.add(record, [{**self.ref(), "supplies": [ids(record)["DAoC client folder"]]}])
        page = lambda: needs.for_page(record, references.records(record, self.project, self.project / ".orchestrator"), self.project)[0]["state"]
        self.assertEqual(page(), "available")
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
eval(cut('const REF_ICON', '// The project\'s own: saved once') + cut('const resourcesNeededHtml', 'function recoveryPolicyHtml') + `
const client = { id: 'N-1', name: 'DAoC <client>', why: 'Rebuilds textures.', kind: 'folder', state: 'missing', addable: true, tasks: [2], reference: '', finding: '' };
const ref = { id: 'r1', name: 'stuff', kind: 'file', storage: 'copy', available: true, detail: 'Copy', can: [] };
let html = jobReferencesHtml('j', [], false, 0, [client]);
assert(html.includes('DAoC &lt;client&gt;') && html.includes('Required · Missing') && html.includes('Choose folder') && html.includes('Task 2 waits for it.'), 'shown with nothing attached');
assert(!html.includes('job-refs-empty') && !html.includes('Files, links or notes'), 'the card is not called empty');
html = jobReferencesHtml('j', [ref], false, 0, [client, { ...client, id: 'N-2', name: 'Spawns', state: 'available', reference: 'r1' }]);
assert(html.indexOf('DAoC') < html.indexOf('stuff') && (html.match(/data-resource=/g) || []).length === 1, 'what is missing comes first; what was supplied is only its reference');
assert(html.includes('Required · Copy · Available') && html.includes('For: Spawns'), 'and says what it is for');
html = jobReferencesHtml('j', [], true, 0, [client]);
assert(html.includes('Missing') && !html.includes('<button'), 'a copy of another computer\\'s job only says so');
html = jobReferencesHtml('j', [], false, 0, [{ ...client, kind: 'access', addable: false, finding: 'P-1' }]);
assert(html.includes('confirm_prerequisite') && !html.includes('data-resource-add') && !html.includes('Not needed'), 'a review asked: it is confirmed, and nothing is attached');
assert(resourcesNeededHtml(null) === '' && resourcesNeededHtml({ title: '2 resources needed', text: 'A, B.' }).includes('data-scroll-to="#references"'));
`);
"""


class CardTests(unittest.TestCase):
    def test_references_lists_what_is_missing_first(self):
        app = Path(server.__file__).parent / "static" / "app.js"
        done = subprocess.run(["node", "-e", SCRIPT, str(app)], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
