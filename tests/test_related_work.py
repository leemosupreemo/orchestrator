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

    def test_a_job_with_parts_labels_its_own_work_part_1_but_not_in_a_preview(self):
        got = self.js("""return [ownPartLabel({ parts: [{ own: true, number: 1 }, { number: 2 }] }),
                               ownPartLabel({ preview: true, parts: [{ own: true, number: 1 }] }), ownPartLabel(null)];""")
        self.assertEqual(got, ["Part 1 · ", "", ""])

    def test_the_job_page_uses_them(self):
        js = APP.read_text()
        page = js[js.index("pages.job = async"):]
        for bit in ("${inheritsHtml(data.inherits)}", "${relatedWorkHtml(data.related)}", "partTrailHtml(data.inherits.trail)",
                    "<h2>${esc(ownPart)}Tasks</h2>", "<h2>${esc(ownPart)}Changes</h2>", "`${ownPart}The plan`"):
            self.assertIn(bit, page)


if __name__ == "__main__":
    unittest.main()
