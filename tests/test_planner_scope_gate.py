"""The planner's backstop for requests that want no change to the app: the feature planner says what the request asks the
job to make (`execution_scope`); a freestyle job it reads as a mockup, tests or report only, whose scope nobody settled,
waits for the person (even in YOLO), who answers with one of four choices on the job page."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import intake, job_sync
from orchestrator.web import server

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "orchestrator" / "web" / "static" / "app.js"


class GateTests(unittest.TestCase):
    def test_when_a_job_waits(self):
        answered = {"answers": [{"id": "execution_scope", "answer": "Change the app"}]}
        self.assertEqual(intake.planner_scope_gate(True, "report", {}), "report")
        self.assertEqual(intake.planner_scope_gate(True, " Mockup ", None), "mockup")
        self.assertEqual(intake.planner_scope_gate(True, "production", {}), "")
        self.assertEqual(intake.planner_scope_gate(True, "", {}), "")                       # an older planner: no field, no gate
        self.assertEqual(intake.planner_scope_gate(False, "tests", {}), "")                 # a shortcut or a non-freestyle job
        self.assertEqual(intake.planner_scope_gate(True, "tests", answered), "")            # the person already said at intake
        self.assertEqual(intake.planner_scope_gate(True, "tests", {}, settled=True), "")    # or on the job, before a re-plan
        self.assertIn("an answer or report only", intake.scope_gate_question("report"))

    def test_the_planner_is_asked_and_new_job_holds_the_job(self):
        self.assertIn('"execution_scope": "string: production | mockup | tests | report.', (ROOT / "orchestrator" / "prompts" / "planner_feature.md").read_text())
        src = (ROOT / "orchestrator" / "scripts" / "new_job.py").read_text()
        self.assertIn('scope_gate = "" if clarification else intake_gate.planner_scope_gate(', src)
        self.assertIn('job["scope_check"] = {"planner_said": scope_gate', src)
        self.assertIn('job["clarification_asker"] = "scope"', src)
        # after the question loop, so YOLO's automatic answers never reach it
        self.assertGreater(src.index("scope_gate = \"\" if clarification"), src.index("auto_answer(clarification)"))
        self.assertIn("scope_check", job_sync.EXTRA_JOB_FIELDS)


class AnswerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        server.jobs_dir(self.root).mkdir(parents=True)
        self.path = server.jobs_dir(self.root) / "j.json"

    def job(self, **extra):
        job = {"job_id": "j", "title": "Startup", "status": "human-needed", "feature": "boot", "clarification_asker": "scope",
               "human_clarification_question": intake.scope_gate_question("report"),
               "scope_check": {"planner_said": "report", "request": "Why is startup slow?"}, **extra}
        self.path.write_text(json.dumps(job))
        return job

    def answer(self, scope, **extra):
        self.job(**extra)
        out = server.answer_scope(self.path, scope)
        return out, json.loads(self.path.read_text())

    def test_change_the_app_lets_the_plan_go_on_and_a_yolo_job_is_approved(self):
        out, saved = self.answer("production")
        self.assertEqual((out.get("launch"), saved["status"], saved["human_clarification_question"]), (None, "planned", None))
        self.assertEqual(saved["scope_check"]["answer"], "production")
        self.assertEqual(saved["clarification_history"][-1]["asker"], "scope")
        self.assertNotIn("clarification_asker", saved)
        out, _ = self.answer("production", yolo=True)
        self.assertEqual(out["launch"], ("approve", {"job": "j"}))

    def test_a_mockup_or_tests_only_starts_the_right_job_in_its_place(self):
        out, saved = self.answer("mockup", yolo=True)
        action, params = out["launch"]
        self.assertEqual((action, params["type"], params["summary"], params["relation"], params["yolo"], params["feature"], out["archive"]),
                         ("new_job", "design", "Why is startup slow?", {"kind": "supersedes", "job": "j"}, True, "boot", True))
        out, _ = self.answer("tests")
        self.assertEqual((out["launch"][1]["type"], out["launch"][1]["title"]), ("coverage", "Coverage expanding"))

    def test_report_only_goes_to_ask_ai(self):
        out, saved = self.answer("report")
        self.assertEqual((out["ask"], out["archive"], "launch" in out), ("Why is startup slow?", True, False))
        self.assertEqual(saved["scope_check"]["answer"], "report")

    def test_it_is_answered_once_and_only_with_a_choice(self):
        self.answer("production")
        with self.assertRaises(server.UIError):
            server.answer_scope(self.path, "report")
        with self.assertRaises(server.UIError):
            server.answer_scope(self.path, "something")
        self.path.write_text(json.dumps({"job_id": "j"}))
        with self.assertRaises(server.UIError):
            server.answer_scope(self.path, "production")

    def test_the_replacement_is_recorded_as_superseding_it(self):
        self.job()
        params = server.answer_scope(self.path, "mockup")["launch"][1]
        self.assertEqual(server.relation_param(self.root, params["relation"]), {"kind": "supersedes", "job": "j"})
        import inspect
        from orchestrator.web import routes_jobs
        source = inspect.getsource(routes_jobs)
        self.assertIs(routes_jobs._JOB_POST_SUBROUTES.get("scope-answer"), routes_jobs._job_scope_answer_post)
        self.assertIn("if out.pop(\"archive\", False):  # after its replacement started", source)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_the_job_page_offers_the_four_choices_not_a_text_reply(self):
        harness = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s) }; vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('const SCOPE_CHOICES ='), src.indexOf('if (typeof document !== "undefined") document.addEventListener("click", async (e) => {\n  const el = e.target.closest("[data-scope-answer]")')), ctx);
console.log(JSON.stringify(vm.runInContext('scopeAnswerHtml("j")', ctx)));"""
        out = subprocess.run(["node", "-e", harness, str(APP)], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        html = json.loads(out.stdout)
        self.assertEqual([v for v in ("production", "mockup", "tests", "report") if f'data-scope-answer="{v}"' in html], ["production", "mockup", "tests", "report"])
        js = APP.read_text()
        self.assertIn('s.question && job.clarification_asker === "scope" ? scopeAnswerHtml(s.id)', js)
        self.assertIn("if (out.ask) { openAskAi({ prompt: out.ask });", js)


if __name__ == "__main__":
    unittest.main()
