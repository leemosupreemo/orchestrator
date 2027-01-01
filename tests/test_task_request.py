"""Adding a task is a revision of the job's plan for a step the job needs (orchestrator/task_request.py): asked for in the person's words,
checked against what the job is for, never started by itself, and never lost."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import job_runs, task_request
from orchestrator.web import server as ui

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
import job_actions  # noqa: E402

APP = ROOT / "orchestrator" / "web" / "static" / "app.js"
YES, NO = ({"belongs": answer, "why": "It proves the result."} for answer in (True, False))


class AddTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "j1.json"
        self.save({"job_id": "j1", "title": "Lobby", "type": "feature-plan", "status": "human-needed", "yolo": True, "raw_input": "Seats stay taken after a reload",
                   "plan": {"tasks": [{"title": "Keep the seat"}]}, "completed_task_indices": []})
        self.scripts = []
        patch = mock.patch.object(job_actions, "run_script", side_effect=lambda name, args: self.scripts.append((name, args)) or self.code)
        patch.start()
        self.addCleanup(patch.stop)
        self.code = 0

    def save(self, job):
        self.path.write_text(json.dumps(job))

    def job(self):
        return json.loads(self.path.read_text())

    def add(self, *answers, text="Test it on a slow network", **more):
        replies = [json.dumps(a) if isinstance(a, dict) else a for a in answers]
        return job_actions.add_task(self.path, text, llm=lambda prompt: replies.pop(0), **more)

    def test_a_step_the_job_needs_revises_its_plan_and_starts_nothing(self):
        with mock.patch.object(job_actions, "_maybe_auto_schedule_yolo") as carry_on:
            self.assertEqual(self.add(YES), 0)
        carry_on.assert_not_called()  # not even a YOLO job
        (name, args), = self.scripts
        self.assertEqual(name, "new_job.py")
        self.assertIn("--no-dispatch", args)
        self.assertIn("--corrective", args)  # the approved requirements are kept
        self.assertIn("Test it on a slow network", args[args.index("--feedback") + 1])
        self.assertNotIn("task_request", self.job())

    def test_separate_work_leaves_the_plan_alone_until_the_person_decides(self):
        before = self.job()
        self.assertEqual((self.add(NO), self.scripts), (0, []))
        asked = self.job().pop("task_request")
        self.assertEqual((asked["text"], asked["belongs"], asked["why"]), ("Test it on a slow network", False, "It proves the result."))
        self.assertEqual({k: v for k, v in self.job().items() if k != "task_request"}, before)
        self.assertEqual(self.add(anyway=True), 0)
        self.assertNotIn("--corrective", self.scripts[0][1])  # more than was asked for at first, so the requirements may grow

    def test_an_answer_nobody_can_read_or_a_failed_plan_keeps_the_request(self):
        self.assertEqual((self.add("no idea", "still none"), self.scripts), (1, []))
        self.assertIsNone(self.job()["task_request"]["belongs"])
        self.code = 1
        self.assertEqual(self.add("what?", YES), 1)  # asked twice, then the planner failed
        self.assertEqual(self.job()["task_request"]["text"], "Test it on a slow network")

    def test_a_finished_job_or_an_empty_step_is_refused(self):
        self.assertEqual(self.add(text=""), 1)
        self.save({**self.job(), "status": "completed"})
        self.assertEqual((self.add(YES), self.scripts), (1, []))

    def test_the_question_has_what_the_job_is_for(self):
        text = task_request.prompt(self.job(), "Add sounds")
        for part in ("Seats stay taken after a reload", "Keep the seat", "Add sounds"):
            self.assertIn(part, text)


class ServerTests(unittest.TestCase):
    def test_the_action_passes_the_words_on_and_refuses_a_finished_job(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            jobs = ui.jobs_dir(root)
            jobs.mkdir(parents=True)
            ui.write_json_file(jobs / "j1.json", {"status": "planned"})
            build = ui.ACTIONS["add_task"].build
            self.assertEqual(build({"job": "j1", "request": "More"}, root)[-3:], [str((jobs / "j1.json")), "--request", "More"])
            self.assertEqual(build({"job": "j1", "request": "More", "anyway": True}, root)[-1], "--anyway")
            with self.assertRaises(ui.UIError):
                build({"job": "j1", "request": " "}, root)
            ui.write_json_file(jobs / "j1.json", {"status": "completed"})
            with self.assertRaises(ui.UIError):
                build({"job": "j1", "request": "More"}, root)
        self.assertEqual(job_runs.kind("add_task"), ("Adding a task", "plan"))


SCRIPT = r"""
const fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const cut = (from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));
const esc = (v) => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
require(require('path').join(require('path').dirname(process.argv[1]), 'html.js'));
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
const runSeconds = () => '', ago = () => '', RUN_STATUS = { succeeded: ['Finished', 'done'], unknown: ['?', 'neutral'] };
eval(cut('function taskStanding(', 'pages.job = ') + cut('const JOB_RUNS_SHOWN', '// Extract a short 1-sentence').replaceAll('const ', 'var '));
const job = { started: true }, at = (more) => { const r = taskStanding({ job, ...more }); return [r.label, r.note].filter(Boolean).join(': '); };
assert.equal(at({ done: true }), 'Complete');
assert.equal(at({ at: 'running' }), 'Running');
assert.equal(at({ at: 'ready' }), 'Queued');
assert.equal(at({ at: 'ready', job: {} }), 'Not started');
assert.equal(at({ at: 'waiting_task', waitingOn: ['Task 2'] }), 'Queued: After task 2');
assert.equal(at({ at: 'waiting_prerequisite', waitingOn: ['Client source'] }), 'Blocked: Waiting for Client source');
assert.equal(at({ at: 'ready', current: true, job: { started: true, blocked: 'Waiting on required resources' } }), 'Blocked: Waiting on required resources');
assert.equal(at({ at: 'ready', current: true, job: { started: true, failed: true } }), 'Failed');
assert.equal(at({ at: 'ready', current: true, job: { started: true, paused: true } }), 'Queued: Paused');
let html = taskRequestHtml('j', { text: 'Add <sounds>', why: 'Another feature.', belongs: false });
assert(html.includes('Add &lt;sounds>') && !html.includes('Create related job') && html.includes('Add to this job anyway') && html.includes('Another feature.'));
html = taskRequestHtml('j', { text: 'x', belongs: null });
assert(html.includes('Try again') && !html.includes('related job') && taskRequestHtml('j', null) === '');
const runs = [{ id: 'r1', label: 'Build', status: 'succeeded', task_attempts: { j: { t1: { status: 'incomplete', detail: 'Missing <planned> test' } } } }, { id: 'r2', label: 'Planning', status: 'succeeded' }];
const tasks = [{ key: 't1', title: 'Keep the seat', runs: ['r1'] }, { key: 't2', title: 'Later', runs: [] }];
html = jobRunsCard(runs, {}, '', { tasks, job: 'j' });
assert(html.includes('r1') && html.includes('r2') && html.includes('>Keep the seat</option>') && !html.includes('>Later</option>') && !html.includes('Needs verification'), 'every run, and a way to show one task');
html = jobRunsCard(runs, {}, '', { tasks, only: 't1', job: 'j' });
assert(html.includes('#/runs/r1') && !html.includes('#/runs/r2') && html.includes('Needs verification') && html.includes('Missing &lt;planned>'), 'only its runs, each with how the task went');
assert(html.includes('Keep the seat · 1 run<') && html.includes('data-clear-runs-filter>Show all runs</button>'), 'says which task it is filtered to, with a way out');
assert(!jobRunsCard(runs, {}).includes('<select'));
require(require('path').join(require('path').dirname(process.argv[1]), 'run-progress.js'));
const history = Array.from({length: 11}, (_, i) => ({
  id: 'try' + i, action: i === 10 ? 'new_job' : 'revise', phase: 'plan', label: 'Planning',
  exit_code: 0, status: 'succeeded', launch_settings: {yolo: true}, seconds: 30,
  headline: "Plan couldn't pass review (nothing built yet)"
}));
html = jobRunsCard(history, {});
assert(html.includes('11 planning attempts') && html.includes('Failed') && !html.includes('Finished'));
assert.equal((html.match(/data-run-row=/g) || []).length, 11);
const view = globalThis.RunProgressView;
assert.equal(view.runActivity({exit_code: 0, result: {plan_outcome: 'failed'}}), 'failed');
assert.equal(view.runActivity({exit_code: 0, result: {plan_outcome: 'resource'}}), 'blocked');
assert.equal(view.runActivity({exit_code: 0, result: {plan_outcome: 'review'}}), 'input');
history[2].corrective = false;
assert.equal(view.historyGroups(history).length, 2);
history[4].launch_settings.yolo = false;
assert.equal(view.historyGroups(history).length, 4);
const first = history[0], previous = history[1];
const linked = { ...first, recovery_of_run_id: previous.id, corrective: true };
assert.equal(view.historyGroups([linked, previous]).length, 1);
assert.equal(view.historyGroups([linked, history[3]]).length, 2);
assert.equal(view.historyGroups([linked, {...previous, phase: 'build'}]).length, 2);
assert.equal(view.historyGroups([linked, {...previous, side: true}]).length, 2);
assert.equal(view.runActivity({...first, running: true}), 'thinking');
assert.equal(view.runActivity({...first, stopped: true}), 'paused');
eval(cut('function runOutcome(', 'function runRecovery('));
const ended = { ...first, result: { headline: first.headline, details: ['Architect review: Missing restart test'] } };
const failure = runOutcome(ended, {kind:'next'}, null, {}, {decision:true});
assert.equal(failure.heading, 'Planning failed');
assert.equal(failure.detail, 'Architect review: Missing restart test');
assert.equal(failure.tone, 'failed');
const old = runOutcome(ended, {kind:'completed'}, null, {});
assert(old.historical && old.tone === '' && old.job.label === 'Job complete');
assert.equal(old.heading, 'Planning failed');
// A later attempt is still running: this one failed all the same, and keeps its red.
const again = runOutcome(ended, {kind:'active'}, null, {});
assert(again.historical && again.tone === 'failed');
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_each_task_says_where_it_stands_and_history_can_show_one(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
