"""Outcome-first A.4: related work that isn't part of a job (found in, follow-up to, supersedes), a part's trail and what
it inherits, and a job with parts labelling its own plan, tasks and changes as Part 1."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_lineage, job_sync
from orchestrator.web import server

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"


class RelationTests(unittest.TestCase):
    def test_links_out_then_the_jobs_naming_it(self):
        me = {"job_id": "t", "follow_up_to": "old", "supersedes": "t"}            # a link to itself isn't related work
        others = [{"job_id": "bug", "discovered_in": "t"}, {"job_id": "next", "follow_up_to": "t"}, {"job_id": "new", "supersedes": "t"},
                  {"job_id": "x", "follow_up_to": "other"}]
        got = [(r["id"], r["relation"], r["direction"]) for r in job_lineage.related(me, others)]
        self.assertEqual(got, [("old", "Follow-up to", "out"), ("bug", "Found here", "in"), ("next", "Follow-up", "in"),
                               ("new", "Superseded by", "in")])

    def test_a_job_found_by_another_is_not_its_part(self):
        self.assertEqual(job_lineage.parent_id({"parent_job_id": "p", "discovered_in": "p"}), "")
        self.assertEqual(job_lineage.parent_id({"parent_job_id": "p"}), "p")

    def test_the_links_travel_between_computers(self):
        for field in ("discovered_in", "follow_up_to", "supersedes"):
            self.assertIn(field, job_sync.EXTRA_JOB_FIELDS)


class InheritsTests(unittest.TestCase):
    JOBS = {
        "game": {"job_id": "game", "title": "Multiplayer", "story": {"id": "s1"}, "deferred_job_ids": ["lobby"],
                 "spec": {"non_goals": [{"text": "No voice chat"}], "constraints": ["Free servers only"]}},
        "lobby": {"job_id": "lobby", "title": "Lobby", "parent_job_id": "game", "story": {"id": "s2"}, "deferred_job_ids": ["x", "invite"],
                  "spec": {"functional_requirements": [{"id": "R-2", "text": "Invite a friend"}], "non_goals": ["No voice chat", "No ranked play"]}},
        "invite": {"job_id": "invite", "title": "Invite", "parent_job_id": "lobby", "story": {"covers": ["R-2", "R-9"]}},
    }

    def test_trail_top_first_with_numbers_and_everything_inherited(self):  # each job builds its own Part 1
        got = job_lineage.inherits(self.JOBS["invite"], self.JOBS.get)
        self.assertEqual([(t["id"], t["number"]) for t in got["trail"]], [("game", 2), ("lobby", 3)])
        self.assertEqual(got["owns"], [{"id": "R-2", "text": "Invite a friend"}, {"id": "R-9", "text": ""}])
        self.assertEqual(got["non_goals"], ["No voice chat", "No ranked play"])      # from every job above, nearest first, once each
        self.assertEqual(got["constraints"], ["Free servers only"])

    def test_a_missing_parent_ends_the_trail_and_a_job_that_isnt_a_part_has_none(self):
        got = job_lineage.inherits({"job_id": "o", "parent_job_id": "gone"}, {}.get)
        self.assertEqual(got["trail"], [{"id": "gone", "title": "gone", "number": None, "missing": True}])
        self.assertIsNone(job_lineage.inherits({"job_id": "solo"}, {}.get))


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = server.jobs_dir(self.root)
        (self.jobs / "archive").mkdir(parents=True)

    def save(self, job, archived=False):
        (self.jobs / ("archive" if archived else "") / f"{job['job_id']}.json").write_text(json.dumps(job))

    def test_a_defect_bug_job_shows_as_related_work_not_as_a_part(self):
        self.save({"job_id": "tests", "title": "Audit tests", "status": "completed", "production_defects": [{"summary": "CRLF"}]})
        self.save({"job_id": "bug", "title": "CRLF is not a line break", "status": "backlog"})
        with mock.patch.object(server, "saved_integrations", return_value={}):
            server.link_defect_job(self.root, "tests", 0, self.jobs / "bug.json")
        bug = json.loads((self.jobs / "bug.json").read_text())
        summary = server.with_parts({"id": "bug", "state": {"group": "working"}}, bug, self.root)
        self.assertNotIn("part_of", summary)                                  # not "Part of Audit tests"
        self.assertIsNone(server.part_inherits(self.root, bug))
        tests_job = json.loads((self.jobs / "tests.json").read_text())
        related = server.related_work(self.root, tests_job)
        self.assertEqual([(r["id"], r["relation"], r["title"], r["found"]) for r in related],
                         [("bug", "Found here", "CRLF is not a line break", True)])
        self.assertEqual([r["relation"] for r in server.related_work(self.root, bug)], ["Found in"])

    def test_a_follow_up_to_a_finished_job_leaves_it_finished_and_lists_archived_and_absent_ones(self):
        self.save({"job_id": "done", "title": "Login", "status": "completed"}, archived=True)
        self.save({"job_id": "fu", "title": "Remember me", "status": "planning", "follow_up_to": "done", "supersedes": "elsewhere"})
        rel = server.related_work(self.root, json.loads((self.jobs / "fu.json").read_text()))
        self.assertEqual([(r["relation"], r["found"], r["label"]) for r in rel],
                         [("Follow-up to", True, "Completed"), ("Supersedes", False, "Not on this computer")])
        done = json.loads((self.jobs / "archive" / "done.json").read_text())
        self.assertEqual(done["status"], "completed")
        self.assertEqual([r["relation"] for r in server.related_work(self.root, done)], ["Follow-up"])


HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s), encodeURIComponent };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// Related work (job_lineage.RELATIONS'), src.indexOf('// ---- end job page links')), ctx);
vm.runInContext('this.out = (' + process.argv[2] + ')();', ctx);
console.log(JSON.stringify(ctx.out));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def js(self, body):
        out = subprocess.run(["node", "-e", HARNESS, str(APP), f"() => {{ {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_related_work_lists_each_link_with_its_state_and_says_it_isnt_counted(self):
        html = self.js("""return relatedWorkHtml([{ id: 'b', relation: 'Found here', title: 'CRLF', found: true, label: 'Planning', tone: 'working' },
                                                 { id: 'z', relation: 'Superseded by', title: 'z', found: false, label: 'Not on this computer', tone: 'neutral' }]);""")
        self.assertIn("<h2>Related work</h2>", html)
        self.assertIn("Not part of this job's outcome", html)
        self.assertIn('Found here</span> · <a href="#/jobs/b">CRLF</a>', html)
        self.assertIn('Superseded by</span> · z</span>', html)                  # not here: no link
        self.assertIn('<span class="pill working">Planning</span>', html)
        self.assertEqual(self.js("return relatedWorkHtml([]);"), "")

    def test_the_trail_names_the_part_and_each_job_above(self):
        html = self.js("return partTrailHtml([{ id: 'game', title: 'Multiplayer', number: 2 }, { id: 'lobby', title: 'Lobby', number: 3 }]);")
        self.assertEqual(html, '<span>Part 3 of <a href="#/jobs/lobby">Lobby</a> · in <a href="#/jobs/game">Multiplayer</a></span>')

    def test_what_a_part_inherits(self):
        html = self.js("return inheritsHtml({ owns: [{ id: 'R-2', text: 'Invite a friend' }], non_goals: ['No voice chat'], constraints: [] });")
        self.assertIn("From the job this is part of", html)
        self.assertIn("R-2 · Invite a friend", html)
        self.assertIn("No voice chat", html)
        self.assertNotIn("Constraints", html)
        self.assertEqual(self.js("return inheritsHtml({ owns: [], non_goals: [], constraints: [] });"), "")

    def test_a_job_with_parts_nests_its_own_tasks_under_part_1_when_present(self):
        from tests.test_job_parts import PartsPageTests
        helper = PartsPageTests()
        live_parts = {
            "headline": "In progress · 0 of 2 parts complete",
            "parts": [
                {"id": "mp", "job_id": "mp", "number": 1, "title": "Play a match", "state": "building", "label": "Building", "own": True},
                {"id": "p2", "job_id": "p2", "number": 2, "title": "Rejoin", "state": "waiting", "label": "Waiting for Part 1"},
            ],
            "requirements": [],
        }
        html = helper.render_job_page(live_parts, tasks=[{"title": "Implement match loop"}])
        self.assertIn("Part 1 · Play a match", html)
        self.assertIn('class="part-own-tasks"', html)
        self.assertIn("Implement match loop", html)
        no_parts_html = helper.render_job_page(None, tasks=[{"title": "Standalone task"}])
        self.assertNotIn('class="part-own-tasks"', no_parts_html)
        self.assertIn("Standalone task", no_parts_html)

    def test_the_job_page_uses_them(self):
        js = APP.read_text()
        page = js[js.index("pages.job = async"):]
        for bit in ("${inheritsHtml(data.inherits)}", "${relatedWorkHtml(data.related)}", "partTrailHtml(data.inherits.trail)",
                    "part-own-tasks", "decomposedListHtml", "id=\"results-section\""):
            self.assertIn(bit, page)


if __name__ == "__main__":
    unittest.main()


class RequiredPartTests(unittest.TestCase):
    """Gap 14: newly found work is asked "needed for this outcome, or a follow-up?"; needed amends the scope on record."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name)
        (self.runtime / "jobs").mkdir()

    def test_which_jobs_can_take_a_new_part_and_why_not(self):
        from orchestrator import living_spec
        ok = {"job_id": "a", "status": "executing", "type": "feature"}
        self.assertEqual(living_spec.part_refusal(self.runtime, ok), "")
        self.assertIn("stays finished", living_spec.part_refusal(self.runtime, {**ok, "status": "completed"}))
        self.assertIn("stays finished", living_spec.part_refusal(self.runtime, {**ok, "archived": True}))
        self.assertIn("tests-only", living_spec.part_refusal(self.runtime, {**ok, "type": "coverage"}))
        for jid, above in (("top", None), ("mid", "top")):
            (self.runtime / "jobs" / f"{jid}.json").write_text(json.dumps({"job_id": jid, **({"parent_job_id": above} if above else {})}))
        self.assertIn("levels down", living_spec.part_refusal(self.runtime, {**ok, "parent_job_id": "mid"}))

    def test_a_needed_part_adds_a_requirement_on_record_and_owns_it(self):
        from orchestrator import job_parts, living_spec
        job = {"job_id": "a", "title": "Lobby", "status": "executing",
               "spec": {"functional_requirements": [{"id": "R-1", "text": "Join"}, {"id": "R-3", "text": "Leave"}]},
               "outcome_verification": {"result": "passed"}}
        before = job_parts.fingerprint(job)
        pid = living_spec.add_required_part(self.runtime, job, "Private lobbies", "Private lobbies\nOnly friends can join")
        part = json.loads((self.runtime / "jobs" / f"{pid}.json").read_text())
        added = job["spec"]["functional_requirements"][-1]
        self.assertEqual((added["id"], added["text"], added["added_by"]), ("R-4", "Private lobbies", "person"))
        self.assertEqual(job["story"]["covers"], ["R-1", "R-3"])              # the job becomes its own Part 1
        self.assertEqual(job_parts.numbers(job), {"a": 1, pid: 2})
        self.assertEqual((part["parent_job_id"], part["story"]["covers"], part["depends_on"], part["status"]), ("a", ["R-4"], ["a"], "backlog"))
        self.assertTrue(part["story"]["id"].startswith("part-"))
        self.assertIn("decided it is needed", part["description"])
        self.assertNotEqual(job_parts.fingerprint(job), before)                # its final check is no longer current

    def test_a_job_whose_own_part_is_built_doesnt_make_the_new_part_wait(self):
        from orchestrator import living_spec
        job = {"job_id": "a", "status": "completed", "story": {"id": "s", "covers": []}, "deferred_job_ids": ["p2"]}
        pid = living_spec.add_required_part(self.runtime, job, "More", "More")
        self.assertNotIn("depends_on", json.loads((self.runtime / "jobs" / f"{pid}.json").read_text()))
        self.assertEqual(job["deferred_job_ids"], ["p2", pid])


class RelationParamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = server.jobs_dir(self.root)
        self.jobs.mkdir(parents=True)
        (self.jobs / "a.json").write_text(json.dumps({"job_id": "a", "title": "Lobby", "status": "completed"}))

    def test_only_known_links_to_jobs_that_exist(self):
        self.assertEqual(server.relation_param(self.root, {"kind": "follow_up_to", "job": "a"}), {"kind": "follow_up_to", "job": "a"})
        self.assertIsNone(server.relation_param(self.root, None))
        for bad in ({"kind": "parent_job_id", "job": "a"}, {"kind": "follow_up_to", "job": "../a"}, {"kind": "follow_up_to", "job": "gone"}):
            with self.assertRaises(server.UIError):
                server.relation_param(self.root, bad)

    def test_the_new_job_gets_its_link_and_the_finished_one_is_unchanged(self):
        (self.jobs / "b.json").write_text(json.dumps({"job_id": "b", "title": "Remember me"}))
        server.record_fields(self.jobs / "b.json", {"follow_up_to": "a"})
        self.assertEqual(json.loads((self.jobs / "b.json").read_text())["follow_up_to"], "a")
        self.assertEqual(json.loads((self.jobs / "a.json").read_text()), {"job_id": "a", "title": "Lobby", "status": "completed"})
        info = server.relate_info(self.root, "a")
        self.assertEqual((info["title"], "stays finished" in info["part_refusal"]), ("Lobby", True))

    def test_wiring(self):
        import inspect
        from orchestrator.web import routes_jobs
        self.assertIn('fields[relation["kind"]] = relation["job"]', inspect.getsource(server.build_new_job))
        source = inspect.getsource(server)
        jobs_source = inspect.getsource(routes_jobs)
        self.assertIn('"intake", "relation", "measures"', source)
        self.assertIn("fields=params.get(\"_fields\") if key == \"new_job\" else None", source)
        self.assertIs(routes_jobs._JOB_POST_SUBROUTES.get("parts"), routes_jobs._job_parts_post)
        self.assertIn("living_spec.part_refusal(srv.runtime_dir(root), job)", jobs_source)


NJ_HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s) };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function njRelatedHtml('), src.indexOf('// ---- end New job intake logic')), ctx);
vm.runInContext('this.out = (' + process.argv[2] + ')();', ctx);
console.log(JSON.stringify(ctx.out));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class NewJobQuestionTests(unittest.TestCase):
    def js(self, body):
        out = subprocess.run(["node", "-e", NJ_HARNESS, str(APP), f"() => {{ {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_the_question_is_asked_only_when_it_could_be_a_part_and_must_be_answered(self):
        got = self.js("""const open = { id: 'a', title: 'Lobby', part_refusal: '' }, done = { id: 'd', title: 'Login', part_refusal: "It's finished." };
            return [njRelation(null, null), njRelation(open, null), njRelation(open, 'part'), njRelation(open, 'follow_up'), njRelation(done, null),
                    njRelatedHtml(open), njRelatedHtml(done), njRelatedHtml(null)];""")
        self.assertEqual(got[:5], [None, {"error": "related"}, {"part": True}, {"relation": {"kind": "follow_up_to", "job": "a"}},
                                   {"relation": {"kind": "follow_up_to", "job": "d"}}])
        self.assertIn("Is this needed for “Lobby” to be done?", got[5])
        self.assertIn('value="part"', got[5])
        self.assertIn('value="follow_up"', got[5])
        self.assertNotIn("checked", got[5])                                   # never chosen for the person
        self.assertEqual(got[6], '<div class="notice" data-nj-related>A follow-up to “Login”. It\'s finished.</div>')
        self.assertEqual(got[7], "")

    def test_the_pages_offer_it(self):
        js = APP.read_text()
        self.assertIn('["Create related job…", `data-related-job="${esc(s.id)}"`', js)
        self.assertIn("${njRelatedHtml(st.related)}", js)
        self.assertIn("&related=${encodeURIComponent(job.job_id)}", js)       # Left for later: Make a separate job
