"""Outcome-first workstream B (intake gaps 16-19): a report-only request goes to Ask AI and is never a job; the New job
draft survives a reload; bugs split from one report each get their own evidence; and intake's success measures."""
import inspect
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import intake, job_sync
from orchestrator.web import server

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"


class ReportOnlyTests(unittest.TestCase):
    def test_report_is_a_scope_the_person_can_choose_and_the_reading_can_suggest(self):
        self.assertIn("report", [o["value"] for o in intake.SCOPE_QUESTION["options"]])
        self.assertIn("report (it asks to investigate", intake.interpret_prompt("Why is startup slow?"))
        read = intake.parse_interpretation(json.dumps({"summary": "Why startup is slow", "classification": {"intent": ["investigate"], "deliverable": "report"},
                                                       "execution_scope": "report"}))
        self.assertEqual(read["execution_scope"], "report")
        self.assertIsNotNone(read["scope_question"])                           # the person still says so: nothing is assumed

    def test_only_the_persons_answer_routes_to_report_and_the_server_never_makes_it_a_job(self):
        said = {"execution_scope": "report", "answers": [{"id": "execution_scope", "answer": "An answer or report only"}]}
        self.assertEqual(intake.route("freestyle", said)["type"], "report")
        self.assertEqual(intake.route("freestyle", {"execution_scope": "report"})["type"], "freestyle")   # a reading alone doesn't
        self.assertEqual(intake.route("bug", said)["type"], "bug")                                        # a shortcut wins
        self.assertIn('if job_type == "report":', inspect.getsource(server.build_new_job))


class MeasureTests(unittest.TestCase):
    def test_measures_are_bounded_and_only_known_fields_are_kept(self):
        got = intake.clean_measures({"seconds_to_create": 1e9, "questions_shown": -3, "continue_used": 1, "draft_restored": 0,
                                     "reading": {"seconds": "12.34", "attempts": 2, "free_only": True}, "secret": "x"})
        self.assertEqual(got, {"seconds_to_create": 86400.0, "questions_shown": 0.0, "continue_used": True, "draft_restored": False,
                               "reading": {"seconds": 12.3, "attempts": 2.0, "free_only": True}})
        self.assertEqual(intake.clean_measures("nope"), {})

    def test_the_summary_counts_repeated_questions_and_reroutes(self):
        jobs = [
            {"type": "feature", "intake_measures": {"seconds_to_create": 40, "continue_used": True, "questions_answered": 1,
                                                    "reading": {"seconds": 8, "attempts": 2, "free_only": True}},
             "intake": {"route": {"type": "freestyle", "chosen_by": "default"},
                        "answers": [{"question": "Which attempts count toward the ranking?", "answer": "Best"}]},
             "clarification_history": [{"question": "Which attempts should count toward the weekly ranking?", "asker": "planner"},
                                       {"question": "Which attempts count toward the ranking?", "asker": "intake"},
                                       {"question": "Should the leaderboard reset on Mondays?", "asker": "planner"}]},
            {"type": "bug-fix", "intake_measures": {"seconds_to_create": 100}, "intake": {"route": {"type": "freestyle", "chosen_by": "default"}}},
            {"type": "bug-fix", "intake_measures": {"seconds_to_create": 20}, "intake": {"route": {"type": "bug", "chosen_by": "person"}}},
            {"type": "feature"},                                                 # made before measures: not counted
        ]
        got = intake.measures(jobs)
        self.assertEqual((got["jobs"], got["median_seconds_to_create"], got["continue_used"], got["questions_answered"]), (3, 40, 1, 1))
        self.assertEqual(got["repeated_questions"], 1)                     # the planner asked the ranking question again
        self.assertEqual(got["rerouted"], 1)                               # routed as freestyle (feature) by default, became a bug fix
        self.assertEqual((got["median_reading_seconds"], got["readings_retried"], got["readings_free"]), (8, 1, 1))
        self.assertEqual(intake.measures([])["jobs"], 0)

    def test_the_measures_are_recorded_on_the_job_and_travel(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "j.json"
            path.write_text(json.dumps({"job_id": "j", "title": "T"}))
            server.record_fields(path, {"intake_measures": {"seconds_to_create": 5}, "follow_up_to": "j", "status": "completed"})
            self.assertEqual(json.loads(path.read_text()), {"job_id": "j", "title": "T", "intake_measures": {"seconds_to_create": 5}})
        self.assertIn("intake_measures", job_sync.EXTRA_JOB_FIELDS)
        from orchestrator.web import routes_projects
        source = inspect.getsource(server)
        routes_src = inspect.getsource(routes_projects)
        self.assertIn('"relation", "measures"', source)
        self.assertIs(routes_projects._EXACT_ROUTES.get(("GET", ("new-job", "measures"))), routes_projects._new_job_measures)
        self.assertIn('"cost": {"seconds"', routes_src)


HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s), URLSearchParams };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function njIntake('), src.indexOf('// ---- end New job intake logic')), ctx);
vm.runInContext('this.out = (' + process.argv[2] + ')();', ctx);
console.log(JSON.stringify(ctx.out));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def js(self, body):
        out = subprocess.run(["node", "-e", HARNESS, str(APP), f"() => {{ {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_choosing_report_only_asks_ai_instead_of_making_a_job(self):
        got = self.js("""const refine = { classification: { intent: ['investigate'] }, questions: [],
                           scope_question: { question: 'What should this job make?', options: [{ value: 'report', label: 'An answer or report only' }] } };
            return [njIntake(refine, 'freestyle', { execution_scope: 'report' }, {}), njIntake(refine, 'freestyle', {}, {})];""")
        self.assertEqual(got, [{"ask": True}, {"error": "scope"}])
        js = APP.read_text()
        self.assertIn('openAskAi({ prompt: [v.summary, v.details]', js)

    def test_a_draft_comes_back_unless_a_link_prefills_the_form_or_it_is_old(self):
        got = self.js("""const now = 10 * 86400000, saved = { v: { summary: 'Rematch button', details: '', vibe: 'existing', x: 3 }, type: 'feature', added: ['details', 1], at: now - 1000 };
            const q = (s) => new URLSearchParams(s);
            return [njDraftRestore(saved, q(''), now), njDraftRestore(saved, q('summary=x'), now), njDraftRestore(saved, q('related=a'), now),
                    njDraftRestore({ ...saved, at: now - 8 * 86400000 }, q(''), now), njDraftRestore({ ...saved, v: { summary: ' ', vibe: 'existing' } }, q(''), now),
                    njDraftRestore('junk', q(''), now)];""")
        self.assertEqual(got[0], {"v": {"summary": "Rematch button", "details": "", "vibe": "existing"}, "type": "feature", "added": ["details"], "at": 864000000 - 1000})
        self.assertEqual(got[1:], [None, None, None, None, None])
        js = APP.read_text()
        self.assertIn('form().addEventListener("input", () => { capture(); saveDraft(); });', js)
        self.assertIn("onSuccess: dropDraft", js)

    def test_each_split_bug_starts_with_the_evidence_it_names_or_all_when_none_is_named(self):
        got = self.js("""const params = { summary: 'x', logs: ['ui/logs/crash-login.log'], files: ['ui/uploads/cart.png'], project_files: [], urls: ['https://figma.com/f'],
                                         links: [{ ref: 'ABC-1', title: 'Jira' }], measures: { a: 1 } };
            const bugs = [{ summary: 'Login crashes', repro: 'see crash-login.log' }, { summary: 'Cart total is wrong', expected: 'like cart.png' }];
            const items = njEvidenceItems(params), starts = njBugEvidence(bugs, items);
            const p0 = njBugParams(params, bugs[0], items, starts[0]);
            return [items.map((i) => i.name), starts, p0.logs, p0.files, p0.urls, p0.links, p0.measures, p0.summary, p0.repro];""")
        self.assertEqual(got[0], ["crash-login.log", "cart.png", "https://figma.com/f", "ABC-1"])
        self.assertEqual(got[1], [[0, 2, 3], [1, 2, 3]])                  # named items go to their bug; unnamed ones to both
        self.assertEqual(got[2:], [["ui/logs/crash-login.log"], [], ["https://figma.com/f"], [{"ref": "ABC-1", "title": "Jira"}], {"a": 1},
                                   "Login crashes", "see crash-login.log"])
        self.assertIn("njBugParams(params, bug, items, bug.ticked)", APP.read_text())

    def test_measures_on_create_and_the_summary(self):
        from orchestrator import intake
        got = self.js("""const st = { openedAt: 1000, draftRestored: true, refine: { classification: {}, questions: [{}, {}], scope_question: {}, cost: { seconds: 4, attempts: 1 } } };
            return [njMeasures(st, { intake: { answers: [{}] } }, 31000), njMeasures({ openedAt: 0 }, null, 2000)];""")
        self.assertEqual(got[0], {"seconds_to_create": 30, "continue_used": True, "questions_shown": 3, "questions_answered": 1,
                                  "draft_restored": True, "reading": {"seconds": 4, "attempts": 1}})
        self.assertEqual(got[1]["continue_used"], False)
        empty_summary = intake.measures([])
        self.assertEqual(empty_summary["jobs"], 0)
        summary = intake.measures([
            {"intake_measures": got[0], "intake": {"answers": [{"question": "Which ranking rule?", "answer": "Best"}]},
             "clarification_history": [{"question": "Which ranking rule applies?", "answer": "Best", "asker": "planner"}]},
            {"intake_measures": {"seconds_to_create": 125, "continue_used": True}},
            {"intake_measures": {"seconds_to_create": 200, "continue_used": False}},
        ])
        self.assertEqual((summary["jobs"], summary["median_seconds_to_create"], summary["continue_used"], summary["repeated_questions"]),
                         (3, 125, 2, 1))
        self.assertIn("params.measures = njMeasures(st, read);", APP.read_text())


if __name__ == "__main__":
    unittest.main()
