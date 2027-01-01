"""A run's page is a diagnostic view of one attempt. What it offers to do about the job comes from the job's own state, the same
recommendation the job page shows, and only while that run is the one to recover from. Run through the real page functions."""
import json
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"

PRELUDE = r"""
const fs = require('fs'), path = require('path');
const dir = process.argv[1];
const source = fs.readFileSync(path.join(dir, 'app.js'), 'utf8');
for (const name of ['planMade', 'splitJobTitle', 'runHeader', 'runFailureGuidance', 'plainRunError', 'runDuration', 'runLaunchSettings',
                    'runRecovery', 'planReviewStop', 'runRecoveryHtml', 'runRecoveryGuidance', 'runOutcome', 'runSays', 'whatFailed', 'startNeeds', 'startNeedsTitle', 'startNeedsActionsHtml', 'failedToStart', 'sameState', 'jobNow', 'runMeta', 'skippedModelReason', 'skippedModelsHtml', 'modelList', 'runCallsText', 'runFacts', 'technicalHtml', 'runNoticeHtml', 'runCardHtml', 'renderStructuredIssues', 'diskAtLimit', 'runDiskSpaceHtml', 'runStatus']) {
  const start = source.indexOf(`function ${name}(`);
  const end = source.indexOf('\n}', start) + 2;
  eval(source.slice(start, end).replace(`function ${name}`, `globalThis.${name} = function`));
}
require(path.join(dir, 'html.js'));
globalThis.window = globalThis;
require(path.join(dir, 'run-progress.js'));
globalThis.esc = Html.escape;
globalThis.attrJSON = (o) => esc(JSON.stringify(o));
globalThis.plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
globalThis.act = (action, params) => `data-action="${action}" data-params='${JSON.stringify(params || {})}'`;
globalThis.stoppingRuns = new Set();
globalThis.runPill = () => '';
globalThis.ToolConnect = { providerFromText: () => ({ id: 'codex', label: 'Codex' }) };
globalThis.current = { page: 'run' };
globalThis.state = { jobs: [], you: { role: 'owner' } };
Date.now = () => 1000000;

// The job as its page sees it: failed by run r2, which is its latest; r1 is an earlier attempt.
const jobData = (over = {}) => ({
  job: { status: 'human-needed', interrupted_run: { run_id: 'r2', action: 'execute' }, ...(over.job || {}) },
  summary: { state: { label: 'Needs a fix', group: 'needs_you', next: { action: 'debug', label: 'Fix issues', params: { feedback: 'x' } }, ...(over.state || {}) },
             ...(over.summary || {}) },
  runs: over.runs || [],
  job_runs: over.job_runs || [{ id: 'r2', side: false }, { id: 'r1', side: false }],
  ...(over.top || {}),
});
const failed = (id, error, extra = {}) => ({ id, job: 'job-1', action: 'execute', running: false, exit_code: 1, started: 100, ended: 200,
  title: 'Build', error_summary: error, progress: {}, ...extra });
const actions = (html) => [...html.matchAll(/data-action="([a-z_]+)"/g)].map((m) => m[1]);
"""


class RunPageRecoveryTests(unittest.TestCase):
    def run_node(self, body):
        result = subprocess.run(["node", "-e", PRELUDE + body, str(STATIC)], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_a_run_of_no_job_explains_its_error_and_keeps_the_original_under_details(self):
        top, details = self.run_node(r"""
const r = { id: 'n1', action: 'new_job', running: false, exit_code: 1, started: 100, ended: 100, title: 'New job', progress: {},
  error_summary: 'json.decoder.JSONDecodeError: settings.json is empty: line 1 column 1 (char 0)' };
console.log(JSON.stringify([runStatus(r), runStatus(r, null, null, { info: true })]));
""")
        self.assertIn("settings.json is empty. Check that file", top)
        self.assertNotIn("JSONDecodeError", top)
        self.assertNotIn("Run details", top)
        self.assertIn("JSONDecodeError", details)

    def test_a_start_that_failed_says_so_and_not_that_the_job_is_planned(self):
        got = self.run_node(r"""
const planned = (top = {}) => jobData({ job: { status: 'planned', interrupted_run: null }, top,
  state: { label: 'Planned', tone: '', reason: "Start building when you're happy with the plan.", next: { action: 'schedule', label: 'Start', params: {} } } });
const show = (error, data) => runStatus(failed('r2', error), null, data);
const dep = (project) => ({ dependencies: [{ id: 'capability:free-ai', name: 'Free AI model', action: 'free_ai', status: 'missing', params: { project },
  reason: 'This job is set to free AI only, and MacBook-Air-6 has no free model ready to build with.' }], prerequisites: [{ id: 'capability:free-ai', name: 'Free AI model' }] });
console.log(JSON.stringify([show('KeyError: x', planned()), show('RuntimeError: No eligible machines available for scheduling.', planned()),
  show('RuntimeError: No eligible machines available for scheduling.', planned(dep(false))), show('Not started: x', planned(dep(true))),
  ...['choose_computer', 'start_failed'].map((action) => show('KeyError: x', planned({ dependencies: [{ id: 'capability:x', name: 'X', action, status: 'missing', params: {}, reason: 'MacBook-Air-6: it is full.' }] })))]));
""")
        for html in got:
            self.assertNotIn("Planned", html)
            self.assertNotIn("happy with the plan", html)
            self.assertNotIn(">Start<", html)
        other, no_computer, free, project, computers, crashed = got
        self.assertIn("MacBook-Air-6: it is full.", computers)
        self.assertLess(computers.index("Try again"), computers.index("Check computers"), "the main action is on the right")
        self.assertIn("Orchestrator hit a fault in its own code", crashed)
        self.assertIn("Try again", crashed)
        self.assertIn("The build didn&#39;t start", other.replace("n't", "n&#39;t"))
        self.assertIn("Orchestrator hit a fault in its own code", other)
        self.assertIn("Try again", other)
        self.assertIn("Review job", no_computer)
        self.assertNotIn('data-action="schedule"', no_computer + free + project)
        self.assertIn("No free AI ready", free)
        self.assertIn("MacBook-Air-6 has no free model ready", free)
        self.assertIn("tone-attention", free)
        self.assertIn("data-use-paid-ai", free)
        self.assertNotIn("data-use-paid-ai", project, "the project's own limit can't be lifted from the job")
        self.assertLess(free.index("Use paid AI"), free.index("Connect free AI"), "the main action is on the right")

    def test_a_failed_build_or_test_run_of_a_job_fixes_that_job(self):
        """It used to open a new bug job with no link to this one, beside a job whose own page offered Run fix."""
        got = self.run_node(r"""
const data = jobData({ state: { label: 'Tests failing', tone: 'failed', reason: "Tests didn't pass on the last attempt. Add guidance below (optional) or click Run fix to try again.",
  next: { action: 'debug', label: 'Run fix', params: {} } } });
const tests = failed('r2', '', { action: 'test', result: { headline: '2 tests failed', tone: 'bad', details: ['testScore', 'testBoard'] } });
const build = failed('r2', "Board.swift:14: error: cannot find 'Cell' in scope", { action: 'build' });
console.log(JSON.stringify([runStatus(tests, null, data), runStatus(build, null, data), runStatus({ ...tests, job: '' }, null, null)]));
""")
        for html in got[:2]:
            self.assertIn('data-action="debug"', html)
            self.assertNotIn('data-action="new_job"', html)
            self.assertNotIn("guidance below", html, "there is no box for it on this page")
        self.assertIn("2 tests failed: testScore, testBoard.", got[0])
        self.assertIn("cannot find &#39;Cell&#39; in scope", got[1])
        self.assertIn('data-action="new_job"', got[2], "a test run of no job has nothing to fix but by a new one")

    def test_the_rule_for_every_situation_a_job_can_be_in(self):
        got = self.run_node(r"""
const kind = (run, data) => runRecovery(run, data).kind;
const r2 = { id: 'r2', job: 'job-1', running: false }, r1 = { id: 'r1', job: 'job-1', running: false };
console.log(JSON.stringify({
  interrupted: runRecovery(r2, jobData()),
  older: kind(r1, jobData()),
  completed: kind(r2, jobData({ job: { status: 'completed' } })),
  archived: kind(r2, jobData({ summary: { archived: true } })),
  done: kind(r2, jobData({ state: { group: 'done' } })),
  moved: kind(r2, jobData({ job: { moved_to: 'Air' } })),
  remote: kind(r2, jobData({ top: { remote: { machine: 'Air' } } })),
  active: runRecovery(r1, jobData({ runs: [{ id: 'r9', running: true }] })),
  unknown: kind(r2, null),
  noNext: kind(r2, jobData({ state: { next: null } })),
  standalone: kind({ id: 'b1', action: 'build', running: false }, null),
  stillRunning: kind({ ...r2, running: true }, jobData()),
  notOnRecord: kind({ id: 'old', job: 'job-1', running: false }, jobData()),
  errandsIgnored: kind(r2, jobData({ job_runs: [{ id: 'preview', side: true }, { id: 'r2', side: false }] })),
}));""")
        self.assertEqual(got["interrupted"]["kind"], "next")
        self.assertEqual((got["interrupted"]["action"], got["interrupted"]["label"]), ("debug", "Fix issues"))
        self.assertEqual(got["older"], "superseded")
        self.assertEqual((got["completed"], got["archived"], got["done"]), ("completed", "completed", "completed"))
        self.assertEqual((got["moved"], got["remote"]), ("moved", "moved"))
        self.assertEqual((got["active"]["kind"], got["active"]["runId"]), ("active", "r9"))
        self.assertEqual(got["unknown"], "unknown", "no mutating action until the job's state is loaded")
        self.assertEqual(got["noNext"], "none")
        self.assertEqual((got["standalone"], got["stillRunning"]), ("standalone", "standalone"))
        self.assertEqual(got["notOnRecord"], "next", "a run that isn't on record can't be judged older; the server still checks it")
        self.assertEqual(got["errandsIgnored"], "next", "an errand beside the job does not make the work run older")

    def test_a_failed_run_that_is_current_offers_the_jobs_own_next_step_not_a_replay_of_itself(self):
        got = self.run_node(r"""
globalThis.state.jobs = [];
const html = runStatus(failed('r2', 'fatal: compilation error in main.swift'), null, jobData());
console.log(JSON.stringify({ acts: actions(html), html }));""")
        self.assertEqual(got["acts"].count("debug"), 1, "the job's Fix issues")
        self.assertNotIn("execute", got["acts"], "not a replay of the run's own action")
        self.assertIn('"recovery_of":"r2"', got["html"], "started as a recovery of this run, so the server can check it is still the one")
        self.assertIn('"job":"job-1"', got["html"])
        self.assertIn("compilation error in main.swift", got["html"], "the diagnosis stays")

    def test_an_older_run_that_ran_out_of_ai_usage_says_so_once_and_links_to_the_models(self):
        """Reported: "The AI provider won't take more requests for now", "A later run has taken over" and Resolve requirements, which opened a dialog."""
        html = self.run_node(r"""
console.log(JSON.stringify(runStatus(failed('r1', 'You have hit the usage limit for today'), null,
  jobData({ state: { label: 'Waiting for an AI', free_ai_exhausted: true, next: { action: 'resume', label: 'Resume' } } }))));""")
        self.assertIn("The AI ran out of usage", html)
        self.assertIn("This run stopped because of it.", html)
        self.assertIn('href="#/config/ai">Manage AI models</a>', html)
        for gone in ("won't take more", ">Set up<", "open-requirements-modal", "taken over"):
            self.assertNotIn(gone, html)

    def test_a_project_kept_to_free_models_is_not_told_to_use_paid_ones(self):
        said = self.run_node(r"""
const job = { free_only: true }, state = { free_ai_exhausted: true };
console.log(JSON.stringify([RunProgressView.aiWaitText(state, job), RunProgressView.aiWaitText(state, job, true)]));""")
        self.assertEqual(said, ["Connect more, or turn off Free AI only in this job's settings.", "Connect another free model."])

    def test_a_job_that_saved_a_task_for_a_stronger_ai_says_which_and_what_resume_does(self):
        said = self.run_node(r"""
const job = { free_only: true, blocker: { needs: 'Task 3 needs a stronger AI', tools: ['Claude', 'Codex'], until: 4102444800 } };
console.log(JSON.stringify([RunProgressView.aiWaitHeadline(job, true), RunProgressView.aiWaitText({ auto_resume_enabled: true }, job),
  RunProgressView.aiWaitText({}, job), RunProgressView.aiWaitHeadline({}, true), RunProgressView.aiWaitHeadline({}, false)]));""")
        self.assertEqual(said[0], "Task 3 needs a stronger AI.")
        self.assertRegex(said[1], r"^It carries on by itself when Claude or Codex is back, around .+\. Resume to build with the AI available now instead\.$")
        self.assertEqual(said[2:], ["It carries on by itself when Claude or Codex is back. Resume to build with the AI available now instead.",
                                    "Your free AI models are out of usage.", ""])

    def test_the_same_failure_on_an_older_runs_page_offers_no_action_only_the_way_to_the_job(self):
        got = self.run_node(r"""
const cases = {};
for (const [name, error] of Object.entries({
  generic: 'fatal: compilation error in main.swift', quota: 'You have hit the usage limit for today',
  lock: "fatal: Unable to create '/repo/.git/index.lock': File exists", thinking: 'thinking: model active, deep reasoning',
  signin: 'OAuth access token has expired. Please re-authenticate to continue',
})) {
  const html = runStatus(failed('r1', error), null, jobData());
  cases[name] = { acts: actions(html), recover: /data-recover=|data-auto-recover|data-rerun-action|data-attempt-fix/.test(html),
                  view: html.includes('Open job'), moved: /This is an older run/.test(html) };
}
console.log(JSON.stringify(cases));""")
        for name, case in got.items():
            self.assertEqual(case["acts"], [], f"{name}: an older run's page starts nothing")
            self.assertFalse(case["recover"], f"{name}: and starts no environment or git recovery either")
            self.assertTrue(case["view"] and case["moved"], f"{name}: it says the job moved on and links to it")

    def test_environment_fixes_on_the_current_run_carry_on_with_the_jobs_next_step(self):
        got = self.run_node(r"""
const lock = runStatus(failed('r2', "fatal: Unable to create '/repo/.git/index.lock': File exists"), null, jobData());
const quota = runStatus(failed('r2', 'You have hit the usage limit for today'), null, jobData());
const thinking = runStatus(failed('r2', 'thinking: model active, deep reasoning'), null, jobData());
console.log(JSON.stringify({ lock, quota, thinking }));""")
        self.assertIn('data-recover="git-unlock-index"', got["lock"], "the environment fix itself is still offered")
        self.assertIn('data-rerun-action="debug"', got["lock"], "and goes on with the job's next step, not this run's action")
        self.assertIn("recovery_of", got["lock"])
        self.assertNotIn('data-rerun-action="execute"', got["lock"])
        self.assertIn('data-action="debug"', got["quota"])
        self.assertIn("Try again", got["quota"])
        self.assertIn('data-auto-recover="5" data-action="debug"', got["thinking"])

    def test_the_api_key_form_continues_with_the_jobs_next_step_and_is_absent_from_an_older_run(self):
        got = self.run_node(r"""
const error = 'Error: missing api key for the provider';
const current = runStatus(failed('r2', error), null, jobData());
const older = runStatus(failed('r1', error), null, jobData());
const nothingNext = runStatus(failed('r2', error), null, jobData({ state: { next: null } }));
console.log(JSON.stringify({ current, older, nothingNext }));""")
        form = got["current"]
        self.assertIn("inline-apikey-form", form)
        self.assertIn('data-rerun-action="debug"', form)
        self.assertIn("recovery_of", form)
        self.assertNotIn('data-rerun-action="execute"', form)
        self.assertNotIn("inline-apikey-form", got["older"], "an older run offers no form that restarts the job")
        self.assertNotIn("data-rerun-action", got["nothingNext"], "a job with no next step is not restarted by replaying the run")
        self.assertIn("Open job", got["nothingNext"])

    def test_a_finished_job_or_one_on_another_computer_or_with_a_run_going_offers_only_a_link(self):
        got = self.run_node(r"""
const view = (data) => { const html = runStatus(failed('r2', 'fatal: compilation error'), null, data); return { acts: actions(html), html }; };
console.log(JSON.stringify({
  completed: view(jobData({ job: { status: 'completed' } })),
  moved: view(jobData({ job: { moved_to: 'MacBook Air' } })),
  active: view(jobData({ runs: [{ id: 'r9', running: true }] })),
  unknown: view(null),
}));""")
        for name, case in got.items():
            self.assertEqual(case["acts"], [], f"{name}: nothing that changes the job")
        self.assertIn("Job complete", got["completed"]["html"])
        self.assertIn("Open remote job", got["moved"]["html"])
        self.assertIn('href="#/runs/r9"', got["active"]["html"])
        self.assertIn("View progress", got["active"]["html"])
        self.assertIn('>Job now</a>', got["active"]["html"])  # one button, and "Job now" is the way to the job
        self.assertIn("Checking where the job stands", got["unknown"]["html"])

    def test_a_successful_runs_next_step_is_the_jobs_and_only_while_it_is_current(self):
        got = self.run_node(r"""
const ok = (id, data) => runStatus({ id, job: 'job-1', action: 'debug', running: false, exit_code: 0, started: 100, ended: 200, title: 'Fix',
  progress: {}, result: { headline: 'Tests still failing', tone: 'warn', next: { action: 'debug', label: 'Run fix again', params: { stale: true } } } }, null, data);
const current = ok('r2', jobData({ state: { next: { action: 'merge', label: 'Merge', params: {} } } }));
const older = ok('r1', jobData());
const alone = runStatus({ id: 'x', action: 'build', running: false, exit_code: 0, started: 100, ended: 200, title: 'Build', progress: {},
  result: { headline: 'Built with warnings', tone: 'warn', next: { action: 'add_tests', label: 'Add tests', params: {} } } }, null, null);
console.log(JSON.stringify({ current, older, alone }));""")
        self.assertIn('data-action="merge"', got["current"], "the job's own next step, not the label the run carried")
        self.assertNotIn("stale", got["current"])
        self.assertNotIn('data-action="debug"', got["older"])
        self.assertIn("Open job", got["older"])
        self.assertIn('data-action="add_tests"', got["alone"], "a run that belongs to no job keeps its own next step")

    def test_a_stopped_run_with_no_job_state_offers_nothing_to_resume_until_the_job_is_loaded(self):
        got = self.run_node(r"""
const stopped = { id: 'r2', job: 'job-1', action: 'execute', running: false, stopped: true, stop_reason: 'user', ended: 1700000000, progress: {} };
const unknown = runStatus(stopped, null, null);
const known = runStatus(stopped, null, { state: { label: 'Paused by you', reason: 'Saved.', paused_by_user: { run_id: 'r2' }, next: { action: 'resume', label: 'Resume job' } } });
const noNext = runStatus(stopped, null, { state: { label: 'Paused by you', reason: 'Saved.', paused_by_user: { run_id: 'r2' } } });
console.log(JSON.stringify({ unknown, known, noNext }));""")
        self.assertEqual(sorted(set(__import__("re").findall(r'data-action="([a-z_]+)"', got["unknown"]))), [])
        self.assertIn("Checking where the job stands", got["unknown"])
        self.assertIn('data-action="resume"', got["known"])
        self.assertIn('"recovery_of":"r2"', got["known"])
        self.assertNotIn("data-action", got["noNext"], "it no longer guesses a step from the run's own action")
        self.assertIn("Open job", got["noNext"])

    def test_every_finished_run_of_a_job_reads_the_jobs_state_not_only_a_stopped_one(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        refresh = app[app.index("function updateRunStatus("):][:4200]
        self.assertIn("refreshRunJob(r, container, targetJob);", refresh)
        self.assertIn("refreshRunJob(r, container, targetJob, { every: 10000 });", refresh, "and again while the page stays open")
        self.assertNotIn("targetJob && r.stopped &&", refresh)


class RunMessagingTests(RunPageRecoveryTests.__bases__[0]):
    """The run says what happened to that attempt; the job says where it stands and what happens next."""

    def run_node(self, body):
        result = subprocess.run(["node", "-e", PRELUDE + body, str(STATIC)], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def card(self, run, data, extra=""):
        return self.run_node(extra + f"console.log(JSON.stringify(runStatus({run}, null, {data})));")

    def assertText(self, text, html, msg=None):
        self.assertIn(text, html.replace("&#39;", "'").replace("&#x27;", "'"), msg)

    @staticmethod
    def outside_details(html):
        import re
        return re.sub(r"<details.*?</details>", "", html, flags=re.S)

    def test_scenario_1_a_usage_limit_is_an_interruption_and_the_job_says_what_to_do(self):
        html = self.card("failed('r2', 'You have hit the usage limit for today')",
                         "jobData({ state: { label: 'Waiting on AI', reason: 'Completed work is saved.', next: { action: 'resume', label: 'Continue job', params: {} } } })")
        self.assertIn("The AI ran out of usage", html)
        self.assertNotIn("Job now", html, "the job is where this run left it: nothing to add")
        self.assertIn("Completed work is saved.", html, "the job's own words, from its own record")
        self.assertNotRegex(html, r">Failed<", "an exhausted quota is not a failure")
        self.assertEqual(html.count('data-action="resume"'), 1, "one primary action")

    def test_quota_failure_shows_manage_ai_immediately_even_before_job_cache_refreshes(self):
        # Right when a run ends from quota exhaustion, the cached job snapshot from while it was running has state.next = null (recovery.kind = 'none').
        html = self.card("failed('r2', 'Not asked: OpenCode is out of usage (9 models); its limit resets at 8:21 PM.')",
                         "jobData({ state: { label: 'Verifying', next: null } })")
        self.assertIn("The AI ran out of usage", html)
        self.assertIn('href="#/config/ai"', html)
        self.assertIn("Manage AI models", html)
        app = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        finish_fn = app[app.index("async function finishRunStatus("):app.index("const RUN_STEP_ICONS")]
        self.assertIn("refreshRunJob(run, container, targetJob)", finish_fn)

    def test_scenario_2_tests_that_failed_are_named_and_the_detail_is_collapsed(self):
        run = "failed('r2', 'AssertionError: expected 3 got 4 in test_scoring.py', { result: { headline: '2 tests failed', tone: 'bad', details: ['test_scoring', 'test_bonus'] } })"
        data = "jobData({ state: { label: 'Needs a fix' } })"
        html = self.card(run, data)
        info = self.run_node(f"console.log(JSON.stringify(runStatus({run}, null, {data}, {{ info: true }})));")
        self.assertEqual(self.outside_details(html).lower().count("tests failed"), 1, "said once, with the count")
        self.assertNotIn("Needs a fix", html, "the button says that")
        self.assertIn('data-action="debug"', html)
        self.assertNotRegex(html, r"<details[^>]* open")
        self.assertNotIn("AssertionError", html, "raw output belongs behind the info button")
        self.assertIn("AssertionError: expected 3 got 4", info)

    def test_scenario_3_verification_that_could_not_run_is_blocked_not_failed(self):
        html = self.card("failed('r2', 'connection refused: the test server is not running', { action: 'retry_verification' })",
                         "jobData({ state: { label: 'Verification blocked', reason: 'Start the server before retrying.', next: { action: 'retry_verification', label: 'Verify', params: {} } } })")
        self.assertIn("Verification blocked", html)
        self.assertIn("Start the server before retrying.", html)
        self.assertIn('data-action="retry_verification"', html)
        self.assertIn("Verify", html)
        self.assertNotRegex(html, r">Failed<")

    def test_scenario_4_a_later_run_going_makes_an_older_failure_history_with_a_link_to_the_live_one(self):
        html = self.card("failed('r1', 'You have hit the usage limit for today')", "jobData({ runs: [{ id: 'r9', running: true }] })")
        self.assertIn("The AI ran out of usage", html)
        self.assertIn("Running now", html)
        self.assertIn("A later attempt is in progress.", html)
        self.assertIn('href="#/runs/r9"', html)
        self.assertNotIn("data-action", html, "nothing here starts anything")
        self.assertNotRegex(html, r'class="status-card[^"]*tone-(failed|attention)', "history is not an alarm")

    def test_scenario_5_a_failure_the_job_has_since_got_past_is_history_not_a_blocker(self):
        html = self.card("failed('r1', 'AssertionError: expected 3 got 4', { result: { headline: '3 tests failed', tone: 'bad', details: ['a', 'b', 'c'] } })",
                         "jobData({ job: { status: 'completed' } })")
        self.assertIn("3 tests failed", html)
        self.assertIn("Job complete", html)
        self.assertIn("It finished after this run.", html)
        self.assertIn('href="#/jobs/job-1"', html)
        self.assertNotIn("data-action", html)
        self.assertNotRegex(html, r'class="status-card[^"]*tone-(failed|attention)')

    def test_scenario_6_a_run_that_completed_does_not_say_the_job_did(self):
        html = self.card("{ id: 'r2', job: 'job-1', action: 'execute', running: false, exit_code: 0, started: 100, ended: 200, title: 'Build', progress: {}, result: { headline: 'Implementation finished', tone: 'ok' } }",
                         "jobData({ job: { status: 'executing' }, state: { label: 'Awaiting verification', group: 'working', next: { action: 'retry_verification', label: 'Verify', params: {} } } })")
        self.assertIn("Implementation finished", html)
        self.assertNotIn("Job complete", html, "an exit code never says the job is done")
        bare = self.card("{ id: 'r2', job: 'job-1', action: 'execute', running: false, exit_code: 0, started: 100, ended: 200, title: 'Build', progress: {} }",
                         "jobData({ job: { status: 'executing' }, state: { label: 'Awaiting verification', group: 'working' } })")
        self.assertIn("Awaiting verification", bare, "an exit-0 run with outstanding verification reports the job state, never that the job is complete")
        self.assertNotIn("Job complete", bare)
        self.assertNotIn("Job execution complete", bare)
        self.assertNotIn("Job execution complete", html)
        self.assertIn("Awaiting verification", html)
        self.assertEqual(html.count('data-action="retry_verification"'), 1)

    def test_a_plan_sent_back_says_what_was_already_tried(self):
        import shutil
        import subprocess
        app = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
        source = app[app.index("function planReviewStop("):app.index("function sameState(")]
        script = r"""
const assert = require('node:assert/strict');
const esc = (s) => String(s).replace(/</g, '&lt;'), plural = (n, w, many = `${w}s`) => `${n} ${n === 1 ? w : many}`;
""" + source + r"""
const stop = (review_stop, job = {}, said = {}) => planReviewStop({ state: { label: "Plan couldn't pass review", review_stop, reason: 'No AI has usage left.', next: { action: 'revise', label: 'Retry planning' },
  review_findings: { comments: 'Thin.', risks: ['A risk'], suggestions: ['Test <ties>'], ...said } } }, { yolo: true, plan: { tasks: [{}, {}] }, ...job });
const tries = (n) => ({ verification: { recovery: { attempts: Array(n).fill({}) } } });
assert.equal(stop('budget').title, 'Plan needs 1 fix');
assert.equal(stop('budget').sentence, 'Nothing is built yet. Select Retry and the AI will fix this, then build if the new plan passes.');
assert.doesNotMatch(stop('budget').html, /YOLO/, 'Retry gives its automatic fixes back, so having used them up changes nothing');
assert.match(stop('revision_failed').html, /didn't return a usable plan/);
assert.match(stop('verification_unavailable').html, /didn't back this up/);
assert.match(stop('exhausted', tries(1)).html, /YOLO already tried once\./);
assert.match(stop('budget', tries(2)).html, /YOLO already tried 2 times\./);
assert.doesNotMatch(stop('exhausted').html, /YOLO/, 'nothing is claimed that is not known');
assert.match(stop('budget').html, /<li>Test &lt;ties><\/li>/);
assert.doesNotMatch(stop('budget').html, /A risk/, 'what is asked for comes before why');
assert.match(stop('budget', {}, { suggestions: [] }).html, /<li>A risk/);
// in plain words when the review gave them; each problem once, the technical wording and findings only in the notes
const review = { plain_problems: ['Ties are never checked.', 'Nobody says who starts.'], findings: [{ kind: 'technical_deficiency', summary: 'TC-07 omits ties.' }] };
const plain = stop('budget', { verification: review }, { suggestions: ['Test <ties>', 'Name the starter'] });
const [shown, notes] = plain.html.split('<details');
assert.equal(plain.title, 'Plan needs 2 fixes');
assert.match(shown, /Ties are never checked/);
assert.doesNotMatch(shown, /Test &lt;ties>|TC-07|Thin/);
assert.match(notes, /Test &lt;ties>[^]*Name the starter[^]*TC-07 omits ties/);
assert.doesNotMatch(notes, /Thin|never checked/, 'the summary repeats the findings');
const mine = stop('', { yolo: false });
assert.doesNotMatch(mine.html, /YOLO/);
assert.match(mine.sentence, /You approve the new plan before anything is built/);
assert.deepEqual([stop('resource').title, stop('resource').sentence], ["Plan couldn't pass review", 'No AI has usage left.']);
assert.match(stop('budget', { completed_tasks: [0] }).sentence, /^1 of 2 tasks built\. Select Retry/);
assert.equal(planReviewStop({ state: { next: { action: 'approve' }, review_findings: {} } }, {}), null);
assert.equal(planReviewStop(undefined, undefined), null);
"""
        if not shutil.which("node"):
            self.skipTest("node is required")
        subprocess.run(["node", "-e", script], check=True, timeout=10)

    def test_only_what_can_be_an_error_is_shown_as_one(self):
        got = self.run_node(r"""
const text = RunProgressView.errorText;
console.log(JSON.stringify({ noise: text('[stderr] docs/x.md MISSING\n------\n  [stderr] \n======\n'),
  real: text('-----\nBoard.swift:14: error: no Cell\n    ^~~~\n-----'), tool: text('[stderr] Error: invalid key\n[stderr] reading files'),
  cut: [-15, -1, 137, 143].map((exit_code) => RunProgressView.cutShort({ exit_code })), not: [0, 1, null].map((exit_code) => RunProgressView.cutShort({ exit_code })) }));""")
        self.assertEqual(got, {"noise": "", "real": "Board.swift:14: error: no Cell\n    ^~~~", "tool": "[stderr] Error: invalid key",
                               "cut": [True] * 4, "not": [False] * 3})

    def test_the_vocabulary_for_each_way_a_run_can_end(self):
        got = self.run_node(r"""
const data = jobData({ state: { label: 'Waiting', next: { action: 'resume', label: 'Resume job', params: {} } } });
const user = runStatus({ id: 'r2', job: 'job-1', action: 'execute', running: false, stopped: true, stop_reason: 'user', progress: {} }, null, data);
const unrecorded = runStatus({ id: 'r2', job: 'job-1', action: 'execute', running: false, exit_code: -15, progress: {} }, null, data);
const lost = runStatus(failed('r2', 'ssh: connection lost to MacBook-Air'), null, data);
const unknown = runStatus({ id: 'r2', job: 'job-1', action: 'execute', running: false, exit_code: 3, progress: {} }, null, data);
const build = runStatus(failed('r2', 'error: cannot find type Foo in scope', { action: 'build', job: 'job-1' }), null, data);
console.log(JSON.stringify({ user, unrecorded, lost, unknown, build }));""")
        self.assertIn("Stopped by you", got["user"])
        self.assertIn("Run interrupted", got["unrecorded"])
        self.assertText("It stopped before it finished, and no error was recorded.", got["unrecorded"], "an unknown reason is said to be interrupted cleanly")
        self.assertIn("Connection lost", got["lost"])
        self.assertIn("Run failed", got["unknown"])
        self.assertText("The cause isn't recorded.", got["unknown"])
        self.assertIn("Build failed", got["build"])
        for name, html in got.items():
            self.assertNotIn("Job complete", html, name)

    def test_work_is_called_saved_only_when_the_run_recorded_it(self):
        got = self.run_node(r"""
const data = jobData({ state: { label: 'Paused', next: { action: 'resume', label: 'Resume job', params: {} } } });
const base = { id: 'r2', job: 'job-1', action: 'execute', running: false, stopped: true, stop_reason: 'user', progress: {} };
console.log(JSON.stringify({ saved: runStatus({ ...base, result: { partial: true } }, null, data), plain: runStatus(base, null, data) }));""")
        self.assertIn("Your changes are saved.", got["saved"])
        self.assertNotIn("saved", got["plain"].lower())

    def test_a_run_of_no_job_keeps_its_own_wording_and_has_no_job_line(self):
        html = self.run_node(r"""console.log(JSON.stringify(runStatus({ id: 'b1', action: 'build', running: false, exit_code: 1, started: 100, ended: 200,
  title: 'Build', progress: {}, error_summary: 'error: cannot find type Foo in scope' }, null, null)));""")
        self.assertNotIn("Job now", html)
        self.assertNotIn("run-outcome", html)

    def test_a_blocked_run_says_what_blocks_it_whether_work_is_saved_and_what_to_do_once_each(self):
        shown, info = self.run_node(r"""
const run = failed('r2', '[task-owner] {"job": "job-1", "machine": "x"}\nNo valid Unity Editor license found',
  { started: 100, ended: 2920, progress: { step: 1, total: 1, pct: 50, machines: ['MacBook-Air-6'], models: ['flint'] } });
const data = jobData({ job: { ai_modified_files: ['A.cs'] }, state: { label: 'Unity license required', blocker_kind: 'license',
  reason: "This computer needs a valid Unity Editor license to build this project.", steps: ['Open Unity Hub on this computer and add a license.', 'second'],
  next: { action: 'retry_blocked', label: 'Try again', params: {} } } });
console.log(JSON.stringify([runStatus(run, null, data), runStatus(run, null, data, { info: true })]));""")
        order = ["Unity license required", "MacBook-Air-6 needs a valid Unity Editor license", "How to resolve", "Open Unity Hub on MacBook-Air-6", "Your changes are saved.", "Try again"]
        self.assertEqual([shown.count(text) for text in order], [1] * len(order), shown)
        self.assertNotIn("data-run-machines", shown)
        self.assertNotIn("47m", shown)
        self.assertIn("<dt>Machine</dt><dd><span data-run-machines>MacBook-Air-6</span></dd>", info)
        self.assertIn("<dt>Duration</dt><dd><span data-run-elapsed>47m 0s</span></dd>", info)

    def test_run_details_pluralizes_machines_and_omits_bare_exit_code_error_details(self):
        card, info = self.run_node(r"""
const run = failed('r3', '', { started: 100, ended: 101, progress: { machines: ['MacBook-Air-6', 'Mac-Mini'], models: ['gpt-6.3-astra'] } });
console.log(JSON.stringify([runStatus(run, null, jobData()), runStatus(run, null, jobData(), { info: true })]));""")
        self.assertNotIn("run-status-details", card)
        self.assertIn("<dt>Machines</dt><dd><span data-run-machines>MacBook-Air-6, Mac-Mini</span></dd>", info)
        self.assertIn("<dt>Duration</dt><dd><span data-run-elapsed>1s</span></dd>", info)
        self.assertNotIn("Exit code: 1", info)
        self.assertNotIn("Error details", info)

    def test_quick_status_card_hides_internal_events_and_shows_missing_requirements(self):
        shown, info = self.run_node(r"""
const run = {
  id: 'run-20261217-abc',
  job: 'job-1',
  action: 'execute',
  running: false,
  stopped: true,
  started: 1000,
  ended: 1001,
  stop_reason: 'heartbeat_timeout',
  last_line: '[run-event] {"type":"ownership_released","run_id":"run-20261217-abc"}\nOwnership acquired by Leemos-MacBook-Pro\nHeartbeat timeout after 30s',
  progress: { machines: ['Leemos-MacBook-Pro'] },
};
const data = jobData({
  state: {
    label: 'Waiting for 2 requirements',
    blocker_kind: 'requirements',
    missing_requirements: ['Unity license', 'Client source'],
    next: null,
  },
});
console.log(JSON.stringify([runStatus(run, null, data), runStatus(run, null, data, { info: true })]));""")
        self.assertIn("Blocked · 2 requirements missing", shown)
        self.assertIn("Unity license", shown)
        self.assertIn("Client source", shown)
        self.assertIn(">Set up</button>", shown)
        self.assertNotIn("Leemos-MacBook-Pro", shown)
        self.assertIn("Leemos-MacBook-Pro", info)  # kept behind the info button
        for internal in ("ownership", "Ownership", "Heartbeat", "heartbeat", "[run-event]", "run-20261217-abc", "Job now", "Open job"):
            self.assertNotIn(internal, shown)
        self.assertIn("Heartbeat timeout after 30s", info)  # preserved behind the info button

    def test_waiting_for_an_ai_links_to_job_instead_of_opening_requirements_modal(self):
        shown = self.run_node(r"""
const run = {
  id: 'run-old-quota',
  job: 'job-1',
  action: 'execute',
  running: false,
  exit_code: 1,
  started: 1000,
  ended: 1001,
  error_summary: 'Free usage limit reached',
};
const data = jobData({
  job_runs: [{ id: 'run-newer' }, { id: 'run-old-quota' }],
  state: {
    label: 'Waiting for an AI',
    free_ai_exhausted: true,
    next: null,
  },
});
console.log(JSON.stringify(runStatus(run, null, data)));""")
        self.assertIn('<span class="muted">Job now</span> <strong>Waiting for an AI</strong>', shown)
        self.assertIn('href="#/jobs/job-1"', shown)
        self.assertIn(">Open job</a>", shown)
        self.assertNotIn("Resolve requirements", shown)
        self.assertNotIn("open-requirements-modal", shown)

    def test_exit_zero_with_outstanding_prerequisites_shows_blocked_never_completed(self):
        html = self.run_node(r"""
const run = {
  id: 'run-20261217-exit0',
  job: 'job-1',
  action: 'execute',
  running: false,
  exit_code: 0,
  started: 1000,
  ended: 1001,
  last_line: '[run-event] {"type":"ownership_released","run_id":"run-20261217-exit0"}\nOwnership acquired by Leemos-MacBook-Pro',
  progress: { machines: ['Leemos-MacBook-Pro'] },
};
const data = jobData({
  top: {
    prerequisites: [
      { id: 'environment', name: 'Unity license' },
      { id: 'res-client', name: 'Client source' },
    ],
    required_resources: [
      { id: 'res-client', name: 'Client source', state: 'missing', why: 'Required to regenerate missing textures.' },
    ],
  },
  state: {
    label: 'Blocked',
    group: 'needs_you',
    blocker_kind: 'license',
    next: null,
  },
});
console.log(JSON.stringify(runStatus(run, null, data)));""")
        shown = self.outside_details(html)
        self.assertIn("Blocked · 2 requirements missing", shown)
        self.assertIn("Unity license", shown)
        self.assertIn("Client source", shown)
        self.assertIn("Required to regenerate missing textures.", shown)
        self.assertIn("Resolve ›", shown)
        self.assertIn("Locate files ›", shown)
        self.assertIn('href="#/checkup#computer-readiness"', shown)
        self.assertIn('href="#/jobs/job-1?locate=res-client#references"', shown)
        self.assertIn('data-action="open-requirements-modal"', shown)
        self.assertNotIn("tone-done", html)
        self.assertNotIn("Run completed", shown)
        for internal in ("[run-event]", "Ownership", "run-20261217-exit0"):
            self.assertNotIn(internal, shown)

        # Resolving one blocker preserves the remaining blocker
        one_left = self.run_node(r"""
const run = { id: 'run-20261217-exit0', job: 'job-1', action: 'execute', running: false, exit_code: 0, started: 1000, ended: 1001, progress: {} };
const data = jobData({
  top: {
    prerequisites: [{ id: 'res-client', name: 'Client source' }],
    required_resources: [{ id: 'res-client', name: 'Client source', state: 'missing', why: 'Required to regenerate missing textures.' }],
  },
  state: { label: 'Blocked', group: 'needs_you', next: null },
});
console.log(JSON.stringify(runStatus(run, null, data)));""")
        self.assertIn("Blocked · 1 requirement missing", one_left)
        self.assertIn("Client source", one_left)
        self.assertNotIn("Unity license", one_left)

        # Older connected computer without `prerequisites` falls back to open `required_resources`
        older_machine = self.run_node(r"""
const run = { id: 'run-20261217-old', job: 'job-1', action: 'execute', running: false, exit_code: 0, started: 1000, ended: 1001, progress: {} };
const data = jobData({
  top: {
    required_resources: [{ id: 'res-client', name: 'Client source', state: 'missing', why: 'Required to regenerate missing textures.' }],
  },
  state: { label: 'Blocked', group: 'needs_you', next: null },
});
console.log(JSON.stringify(runStatus(run, null, data)));""")
        self.assertIn("Blocked · 1 requirement missing", older_machine)
        self.assertIn("Client source", older_machine)
        self.assertIn("Locate files ›", older_machine)
        self.assertIn(">Set up</button>", older_machine)

        # While job status is loading (jobData is null), never prematurely show Run completed
        loading_html = self.run_node(r"""
const run = { id: 'run-loading', job: 'job-1', action: 'execute', running: false, exit_code: 0, started: 1000, ended: 1001, progress: {} };
console.log(JSON.stringify(runStatus(run, null, null)));""")
        self.assertIn("Checking job status", loading_html)
        self.assertNotIn("tone-done", loading_html)
        self.assertNotIn("Run completed", loading_html)
        self.assertIn('class="status-card run-status tone-attention', html, "something to set up is not a failure")

    def test_the_card_is_drawn_again_from_the_job_when_the_job_moves_on(self):
        got = self.run_node(r"""
for (const name of ['runJobSignature', 'refreshRunJob']) {
  const start = source.indexOf(`function ${name}(`);
  eval(source.slice(start, source.indexOf('\n}', start) + 2).replace(`function ${name}`, `globalThis.${name} = function`));
}
const drawn = []; let now = 1000; Date.now = () => now;
const stage = { queue: [], reply: null };
globalThis.api = () => Promise.resolve(stage.reply);
globalThis.setRunStatusHtml = (c, html, o) => drawn.push([html, o]);
globalThis.wireRunGuidance = () => {};
globalThis.runStatus = Object.assign((r, vc, data) => `card:${data.job.status}`, { _jobCache: new Map() });
const container = {}, r = { id: 'r1' };
(async () => {
  const wait = () => new Promise((ok) => setTimeout(ok, 0));
  runStatus._jobCache.set('j', { job: { status: 'blocked' } });
  stage.reply = { job: { status: 'blocked' } };
  refreshRunJob(r, container, 'j', { every: 10000 }); await wait();           // nothing changed: nothing redrawn
  const unchanged = drawn.length;
  now += 5000; stage.reply = { job: { status: 'executing' } };
  refreshRunJob(r, container, 'j', { every: 10000 }); await wait();           // too soon: not asked
  const tooSoon = drawn.length;
  now += 6000;
  refreshRunJob(r, container, 'j', { every: 10000 }); await wait();           // the job moved on: card and action drawn again together
  console.log(JSON.stringify({ unchanged, tooSoon, drawn, cached: runStatus._jobCache.get('j').job.status }));
})();""")
        self.assertEqual((got["unchanged"], got["tooSoon"]), (0, 0))
        self.assertEqual(len(got["drawn"]), 1)
        self.assertEqual(got["drawn"][0][0], "card:executing")
        self.assertEqual(got["cached"], "executing")


class JobComputersTests(unittest.TestCase):
    def test_a_moved_job_says_why_it_moved(self):
        src = (STATIC / "app.js").read_text(encoding="utf-8")
        start, end = src.index("function movedHereHtml("), src.index("// What a hand-off may start there:")
        script = """
globalThis.esc = (v) => String(v ?? "").replace(/</g, "&lt;");
eval(process.argv[1] + ";globalThis.movedHereHtml = movedHereHtml;");
console.log(JSON.stringify([
  movedHereHtml({handovers: [{from: "Air", why: "Air doesn't have a Unity license."}]}), movedHereHtml({})]));"""
        out = json.loads(subprocess.run(["node", "-e", script, src[start:end]], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, ["Moved here: Air doesn't have a Unity license.", ""])


class StatusCardTests(unittest.TestCase):
    """Html.statusCard: one order for every state, and nothing left behind by a part that isn't there."""

    def card(self, parts):
        script = f"require({json.dumps(str(STATIC / 'html.js'))}); process.stdout.write(Html.statusCard({json.dumps(parts)}));"
        return subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

    def test_every_part_has_its_place(self):
        html = self.card({"foot": "FOOT", "actions": "ACT", "fix": "FIX", "note": "NOTE", "why": ["WHY", ""], "title": "TITLE", "meta": "META", "body": "BODY", "extra": "EXTRA", "tone": "failed"})
        order = ["TITLE", "WHY", "BODY", "How to resolve", "FIX", "NOTE", "ACT", "META", "EXTRA", "FOOT"]
        self.assertEqual(sorted(order, key=html.index), order)

    def test_what_is_empty_or_blank_is_not_drawn(self):
        html = self.card({"title": "T", "why": ["", " "], "body": "\n   \n", "note": "", "foot": " "})
        for part in ("status-body", "status-fix", "status-next", "status-foot", "<p"):
            self.assertNotIn(part, html)

    def test_all_primary_actions_stay_in_bottom_right_status_actions_and_normalize_labels(self):
        for label in ("Resume", "Resume run", "Resume planning", "Resume debugging", "Resume verification", "Retry verification", "Retry planning"):
            html = self.card({
                "title": "Tests passed, task not done",
                "why": ["Task 1 made no code changes after 2 retries."],
                "actions": f'<button type="button" class="btn small primary" data-action="resume">{label}</button>',
            })
            title_row = html[html.index('class="status-title-row"'):html.index("</div>", html.index('class="status-title-row"'))]
            actions_row = html[html.index('class="status-actions"'):]
            expected = "Retry" if label.startswith("Retry") or label == "Resume verification" else "Resume"
            self.assertNotIn(f">{expected}</button>", title_row, label)
            self.assertIn(f">{expected}</button>", actions_row, label)

        # Play icon inside a primary Resume button is stripped on normalization, corner utility stays in title row, action stays in status-actions.
        with_icon_and_corner = self.card({
            "title": "Stopped by you",
            "corner": '<button type="button" class="btn small ghost" data-copy-failure>Copy</button>',
            "actions": '<button type="button" class="btn small primary" data-action="resume"><svg class="icon"><use href="#i-play"/></svg> Resume planning</button>',
        })
        title_row = with_icon_and_corner[with_icon_and_corner.index('class="status-title-row"'):with_icon_and_corner.index("</div>", with_icon_and_corner.index('class="status-title-row"'))]
        actions_row = with_icon_and_corner[with_icon_and_corner.index('class="status-actions"'):]
        self.assertIn("data-copy-failure", title_row)
        self.assertNotIn(">Resume</button>", title_row)
        self.assertIn(">Resume</button>", actions_row)
        self.assertNotIn("#i-play", with_icon_and_corner)

        # Secondary + primary buttons stay together in .status-actions.
        secondary = self.card({
            "title": "AI limit reached",
            "actions": '<button type="button" class="btn small" data-action="resume">Resume run</button><button type="button" class="btn small primary" data-action="connect">Connect AI</button>',
        })
        title_row = secondary[secondary.index('class="status-title-row"'):secondary.index("</div>", secondary.index('class="status-title-row"'))]
        self.assertNotIn("Resume", title_row)
        self.assertIn('class="status-actions"', secondary)
        self.assertIn(">Resume</button>", secondary)

    def test_no_page_draws_its_own(self):
        for script in STATIC.glob("*.js"):
            if script.name != "html.js":
                self.assertNotRegex(script.read_text(encoding="utf-8"), r'class="[^"]*\b(status-card|job-hero|run-status)\b[ "]', script.name)


class RunCardLayoutTests(unittest.TestCase):
    """The card's regions: the run's facts, the job's settings, the one action. The action is contextual; the settings are persistent."""

    def test_the_action_row_is_at_the_bottom_right_on_every_screen(self):
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        self.assertIn(".status-actions { display: flex; align-items: center; justify-content: flex-end;", css)
        self.assertNotRegex(css, r"\.status-actions \{ flex-direction: column")

    def test_the_fix_action_is_called_fix_issues_everywhere(self):
        root = STATIC.parents[1]
        for path in ("run_result.py", "scripts/worker_run.py"):
            self.assertNotIn("Run another fix", (root / path).read_text(encoding="utf-8"), path)
        self.assertIn('"label": "Fix issues"', (root / "run_result.py").read_text(encoding="utf-8"))

    def test_the_fix_button_is_not_part_of_the_settings_group(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        component = app[app.index("function runLaunchSettings("):app.index("function wireKeychainUnlock(")]
        self.assertNotIn("btn", component, "the group holds persistent settings only")
        card = app[app.index("function runCardHtml("):app.index("function sameState(")]
        self.assertNotIn('fold("settings"', card)


if __name__ == "__main__":
    unittest.main()
