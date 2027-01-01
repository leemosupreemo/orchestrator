"""Planning recovery on Home: one reconciliation policy decides what a saved planning request relates to, and Home shows
each actionable item once. Behavioural tests: the policy runs against real files and the server, Home's code runs in Node."""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import pending_requests
from orchestrator.web import server as ui
from tests.test_web_ui import ServerTestCase, UI_HEADERS

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"


class ReconciliationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self.tmp.name)
        (self.runtime / "jobs" / "archive").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, name, data, archived=False):
        folder = self.runtime / "jobs" / ("archive" if archived else "")
        (folder / f"{name}.json").write_text(json.dumps(data))

    def request(self, run_id, params, **kw):
        pending_requests.save(self.runtime, run_id, params)
        return {r["id"]: r for r in pending_requests.unfinished(self.runtime, set(), **kw)}[run_id]

    def test_an_unrelated_request_does_not_match_every_existing_job(self):  # 4
        self.job("a", {"title": "Snake engine", "feature": "engine"})
        self.job("b", {"title": "Leaderboard"})
        shared = [{"job_id": "remote", "machine": "Mac", "title": "Anything"}]
        for params in ({"summary": "Fix the menu"}, {"summary": "Snake engine", "feature": "scores"}):
            with self.subTest(params=params):
                record = self.request("unrelated", params, shared=shared)
                self.assertEqual(record["candidate_job_ids"], [])      # same project and similar wording are no relationship
                self.assertFalse(record["represented"])
                pending_requests.done(self.runtime, "unrelated")

    def test_the_same_feature_or_an_explicit_requirement_is_offered_for_review_never_settled(self):
        self.job("engine", {"feature": "engine"})
        self.job("req", {"requirement_ids": ["R-7"]})
        self.job("other", {"feature": "ui"})
        record = self.request("a", {"summary": "x", "feature": "engine", "requirement_ids": ["R-7"]})
        self.assertEqual(sorted(record["candidate_job_ids"]), ["engine", "req"])
        self.assertFalse(record["represented"])

    def test_exact_request_or_run_lineage_proves_the_request_made_work_even_in_the_archive(self):  # 6
        self.job("done", {"planning_request_id": "root-1"}, archived=True)
        self.job("byrun", {"planning_run_id": "run-2"}, archived=True)
        pending_requests.save(self.runtime, "run-2", {"summary": "x"})
        pending_requests.save(self.runtime, "run-3", {"summary": "y", "_retry_root": "root-1"})
        found = {r["id"]: r for r in pending_requests.unfinished(self.runtime, set())}
        self.assertTrue(found["run-2"]["represented"])
        self.assertTrue(found["run-3"]["represented"])

    def test_wording_alone_never_settles_a_request(self):
        self.job("same-words", {"title": "Build Snake", "summary": "Build Snake"})
        self.assertFalse(self.request("a", {"summary": "Build Snake"})["represented"])

    def test_duplicate_failed_attempts_become_one_entry_and_different_parameters_stay_separate(self):  # 2, 5
        for run_id, at, yolo in (("a", 3, True), ("b", 2, True), ("c", 1, False)):
            pending_requests.save(self.runtime, run_id, {"summary": "Same words", "type": "feature", "yolo": yolo}, now=at)
        entries = pending_requests.consolidate(pending_requests.unfinished(self.runtime, set(), now=4))
        self.assertEqual([[a["id"] for a in e["attempts"]] for e in entries], [["a", "b"], ["c"]])
        self.assertNotEqual(entries[0]["fingerprint"], entries[1]["fingerprint"])
        self.assertEqual(entries[0]["id"], "a")                               # the newest attempt leads, with its own options

    def test_a_retry_keeps_the_request_id_so_attempts_of_one_request_group_even_when_options_changed(self):
        pending_requests.save(self.runtime, "first", {"summary": "x", "yolo": True}, now=1)
        pending_requests.save(self.runtime, "second", {"summary": "x", "yolo": False, "_retry_root": "first"}, now=2)
        [entry] = pending_requests.consolidate(pending_requests.unfinished(self.runtime, set(), now=3))
        self.assertEqual(len(entry["attempts"]), 2)

    def test_unavailable_job_data_never_settles_anything_and_asks_for_review(self):  # 7
        self.job("stale", {"feature": "engine"})
        record = self.request("a", {"summary": "x"}, coverage_known=False)
        self.assertTrue(record["coverage_unknown"])
        self.assertFalse(record["represented"])
        self.assertTrue(pending_requests.get(self.runtime, "a"))              # still saved

    def test_terminal_escapes_and_control_characters_are_removed_from_what_is_kept(self):
        pending_requests.save(self.runtime, "a", {"summary": "Plan \x1b[31mred\x1b[0m"})
        pending_requests.archive_attempt(self.runtime, "a", "\x1b[1mTraceback\x1b[0m\x00 boom\x1b]0;title\x07")
        [receipt] = pending_requests.history(self.runtime)
        self.assertEqual((receipt["summary"], receipt["error"]), ("Plan red", "Traceback  boom"))

    def test_planning_stop_reasons_are_classified_separately_from_unrecoverable_failure(self):
        self.assertEqual(pending_requests.classify_outcome({"result": {"free_ai_exhausted": True}})["status"], "waiting_ai")
        self.assertEqual(pending_requests.classify_outcome(error="Rate limit / quota reached")["status"], "waiting_ai")
        self.assertEqual(pending_requests.classify_outcome(error="Machine is offline")["status"], "waiting_computer")
        self.assertEqual(pending_requests.classify_outcome(error="Invalid JSON from model")["status"], "interrupted")
        self.assertEqual(pending_requests.classify_outcome({"stopped": True, "stop_reason": "user"})["status"], "paused")
        self.assertEqual(pending_requests.classify_outcome({"stopped": True, "stop_reason": "sigterm"})["status"], "interrupted")
        self.assertEqual(pending_requests.classify_outcome(error="Unrecoverable error")["status"], "failed")

    def test_a_run_that_was_cut_off_is_interrupted_whatever_it_was_printing(self):
        noise = "[stderr] docs/design-system.md MISSING\n------\n[stderr]"
        for code in (-15, -9, -1, 137, 143):
            for last in (noise, "Architect asked for a revision", "rate limit retry", "timed out", ""):
                with self.subTest(code=code, last=last):
                    outcome = pending_requests.classify_outcome({"exit_code": code, "error_summary": last}, last)
                    self.assertEqual((outcome["status"], outcome["cut_off"], outcome["auto_resume"]), ("interrupted", True, False))
        restarted = pending_requests.classify_outcome({}, "")                 # nothing recorded: Orchestrator restarted during it
        self.assertEqual((restarted["status"], restarted["cut_off"]), ("interrupted", True))
        self.assertNotIn("AI", restarted["explanation"])
        self.assertEqual(pending_requests.classify_outcome({"exit_code": 1, "error_summary": "No usable plan"})["status"], "failed")
        self.assertFalse(pending_requests.classify_outcome(error="Invalid JSON from model")["cut_off"])
        stopped = {"stopped": True, "stop_reason": "user", "exit_code": -15, "error_summary": "Architect revision"}
        self.assertEqual(pending_requests.classify_outcome(stopped)["status"], "paused")


class RecoveryEndpointTests(ServerTestCase):
    def jobs(self):
        folder = ui.jobs_dir(self.root)
        (folder / "archive").mkdir(parents=True, exist_ok=True)
        return folder

    def unfinished(self):
        return self.request("GET", "/api/new-job/unfinished")[1]

    def test_a_later_success_moves_the_earlier_attempts_into_history(self):  # 3
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "first", {"summary": "x", "idempotency_key": "k1"})
        pending_requests.save(runtime, "second", {"summary": "x", "idempotency_key": "k1", "yolo": True})
        (self.jobs() / "made.json").write_text(json.dumps({"job_id": "made", "planning_request_id": "draft:k1"}))
        data = self.unfinished()
        self.assertEqual(data["requests"], [])
        self.assertEqual(sorted(h["id"] for h in data["history"]), ["first", "second"])

    def test_an_archived_job_with_confirmed_lineage_prevents_a_second_job(self):  # 6
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "failed", {"summary": "Build Snake"})
        (self.jobs() / "archive" / "snake.json").write_text(json.dumps({"job_id": "snake", "planning_run_id": "failed", "status": "archived"}))
        with patch.object(ui.job_sync, "shared_jobs", return_value={"jobs": []}):
            response, _ = self.request("POST", "/api/new-job/unfinished/failed/restart", body={"reviewed": True}, headers=UI_HEADERS)
            self.assertEqual(response.status, 409)
            self.assertEqual(self.unfinished()["requests"], [])
        self.assertEqual([r for r in self.server.sessions.list() if r["action"] == "new_job"], [])

    def test_unreadable_shared_jobs_require_a_review_and_settle_nothing(self):  # 7
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "failed", {"summary": "Build Snake"})
        fake = ui.Action("New job", lambda p, r: [sys.executable, "-c", "pass"])
        with patch.object(ui.job_sync, "shared_jobs", side_effect=OSError("offline")), patch.dict(ui.ACTIONS, {"new_job": fake}):
            [entry] = self.unfinished()["requests"]
            self.assertTrue(entry["coverage_unknown"])
            response, _ = self.request("POST", "/api/new-job/unfinished/failed/restart", body={}, headers=UI_HEADERS)
            self.assertEqual(response.status, 409)
            self.assertIsNotNone(pending_requests.get(runtime, "failed"))
            response, _ = self.request("POST", "/api/new-job/unfinished/failed/restart", body={"reviewed": True}, headers=UI_HEADERS)
            self.assertEqual(response.status, 201)

    def test_an_independent_failure_can_be_retried_without_a_review(self):
        runtime = self.root / ".orchestrator"
        (self.jobs() / "other.json").write_text(json.dumps({"job_id": "other", "title": "Build Snake", "feature": "ui"}))
        pending_requests.save(runtime, "failed", {"summary": "Build Snake"})
        fake = ui.Action("New job", lambda p, r: [sys.executable, "-c", "pass"])
        with patch.object(ui.job_sync, "shared_jobs", return_value={"jobs": []}), patch.dict(ui.ACTIONS, {"new_job": fake}):
            [entry] = self.unfinished()["requests"]
            self.assertEqual(entry["candidate_job_ids"], [])
            response, _ = self.request("POST", "/api/new-job/unfinished/failed/restart", body={}, headers=UI_HEADERS)
            self.assertEqual(response.status, 201)

    def test_rapid_repeated_retries_create_at_most_one_planning_session(self):  # 8
        runtime = self.root / ".orchestrator"
        pending_requests.save(runtime, "failed", {"summary": "Build Snake"})
        pending_requests.save(runtime, "failed-too", {"summary": "Build Snake"})          # a duplicate attempt of the same request
        slow = ui.Action("New job", lambda p, r: [sys.executable, "-c", "import time; time.sleep(3)"])
        statuses = []
        def click(run_id):
            response, _ = self.request("POST", f"/api/new-job/unfinished/{run_id}/restart", body={}, headers=UI_HEADERS)
            statuses.append(response.status)
        with patch.object(ui.job_sync, "shared_jobs", return_value={"jobs": []}), patch.dict(ui.ACTIONS, {"new_job": slow}):
            threads = [threading.Thread(target=click, args=(run_id,)) for run_id in ["failed"] * 4 + ["failed-too"] * 2]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(statuses.count(201), 1, statuses)
            self.assertEqual(len([r for r in self.server.sessions.list() if r["action"] == "new_job"]), 1)
            self.assertEqual(self.unfinished()["requests"], [])                            # every attempt was settled with the retry

    def test_remote_plan_can_be_approved_while_offline_and_queued_for_worker(self):
        from orchestrator import job_sync
        (self.jobs() / "remote-1.json").write_text(json.dumps({
            "job_id": "remote-1", "title": "Remote plan", "status": "planned",
            "plan": {"summary": "Do work", "tasks": [{"title": "Step 1"}]},
        }))
        with patch.object(ui.job_sync, "shared_job_record", return_value={"job_id": "remote-1", "status": "planned"}):
            res, body = self.request("POST", "/api/jobs/approve-remote", body={"job": "remote-1"}, headers=UI_HEADERS)
            self.assertEqual(res.status, 200, body)
            self.assertTrue(body["queued"])
        _, listed = self.request("GET", "/api/jobs")
        self.assertIn("remote-1", listed["remote_approvals"])
        events = job_sync.pending_approvals(self.root)
        applied = job_sync.apply_job_approvals(events, roots=[self.root], dispatch=False)
        self.assertEqual(applied, ["remote-1"])
        self.assertTrue(json.loads((self.jobs() / "remote-1.json").read_text())["approved"])
        self.assertEqual(job_sync.pending_approvals(self.root), {})

    def test_project_yolo_switch_persists_approves_eligible_waiting_plans_and_explains_stops(self):
        from orchestrator import oversight
        (self.jobs() / "eligible.json").write_text(json.dumps({
            "job_id": "eligible", "title": "Small plan", "status": "planned",
            "plan": {"summary": "Fix bug", "tasks": [{"title": "Fix", "likely_files": ["a.py"], "acceptance_criteria": ["ok"]}]},
        }))
        (self.jobs() / "blocked.json").write_text(json.dumps({
            "job_id": "blocked", "title": "Needs answer", "status": "planned",
            "human_clarification_question": "Which option?",
        }))
        (self.jobs() / "unreviewed.json").write_text(json.dumps({
            "job_id": "unreviewed", "title": "Needs architect", "status": "planned",
            "verification_required": True,
            "plan": {"summary": "Big", "tasks": [{"title": "T", "likely_files": ["a.py"], "acceptance_criteria": ["ok"]}]},
        }))
        stale_job = {
            "job_id": "stale", "title": "Stale architect", "status": "planned", "verification_required": True,
            "plan": {"summary": "Updated", "tasks": [{"title": "T2", "likely_files": ["a.py"], "acceptance_criteria": ["ok"]}]},
            "verification": {"status": "approved", "fingerprint": "old-digest"},
        }
        (self.jobs() / "stale.json").write_text(json.dumps(stale_job))
        (self.jobs() / "missing-dep.json").write_text(json.dumps({
            "job_id": "missing-dep", "title": "Missing dep", "status": "planned",
            "dependencies": [{"id": "tool:xcode", "name": "Xcode", "status": "missing", "impact": "mandatory"}],
            "plan": {"summary": "Build", "tasks": [{"title": "T", "likely_files": ["a.py"], "acceptance_criteria": ["ok"]}]},
        }))
        _, preview = self.request("GET", "/api/jobs/yolo-preview")
        self.assertEqual([x["id"] for x in preview["starting"]], ["eligible"])
        self.assertEqual(sorted(x["id"] for x in preview["won_start"]), ["blocked", "missing-dep", "stale", "unreviewed"])
        fake = ui.Action("Approve", lambda p, r: [sys.executable, "-c", "pass"], fields=["job"])
        with patch.dict(ui.ACTIONS, {"approve": fake}):
            res, data = self.request("POST", "/api/jobs/yolo-all", body={"on": True}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, data)
        self.assertTrue(data["project_yolo"])
        self.assertEqual([x["id"] for x in data["approved"]], ["eligible"])
        self.assertEqual(sorted(x["id"] for x in data["skipped"]), ["blocked", "missing-dep", "stale", "unreviewed"])
        self.assertTrue(ui.project_yolo(self.root))
        _, state = self.request("GET", "/api/state")
        self.assertTrue(state["project"]["yolo"])
        res, off = self.request("POST", "/api/jobs/yolo-all", body={"on": False}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, off)
        self.assertFalse(off["project_yolo"])
        self.assertFalse(ui.project_yolo(self.root))
        self.assertNotIn("yolo_stop_reason", json.loads((self.jobs() / "blocked.json").read_text()))

    def test_package_swift_yolo_policy_and_raw_log_filtering(self):
        from orchestrator import risk_engine
        from orchestrator.web import run_progress
        spec = {"intent": "Edit target"}
        risk = {"intent_gate_passed": True, "decisions": []}
        negated_plan = {"summary": "Update Swift target", "tasks": [{"title": "Add SnakeUI target with no third-party package",
                                                                     "likely_files": ["Package.swift"], "acceptance_criteria": ["Builds"], "tests": ["t1"]}]}
        self.assertTrue(risk_engine.evaluate_plan_gate(spec, risk, negated_plan, {"status": "approved"}, yolo=True)["auto_pass"])
        unclear_plan = {"summary": "Update Swift target", "tasks": [{"title": "Add Alamofire to Package.swift",
                                                                     "likely_files": ["Package.swift"], "acceptance_criteria": ["Builds"], "tests": ["t1"]}]}
        blocked_unclear = risk_engine.evaluate_plan_gate(spec, risk, unclear_plan, {"status": "approved"}, yolo=True)
        self.assertFalse(blocked_unclear["auto_pass"])
        pkg_plan = {**negated_plan, "adds_third_party_package": True}
        blocked = risk_engine.evaluate_plan_gate(spec, risk, pkg_plan, {"status": "approved"}, yolo=True)
        self.assertFalse(blocked["auto_pass"])
        self.assertIn("third-party package", blocked["stop_reason"])
        self.assertIsNone(run_progress.summarize_activity_line("(no output)"))
        self.assertIsNone(run_progress.summarize_activity_line("?? docs/design-system.md"))
        self.assertIsNone(run_progress.summarize_activity_line("M Package.swift"))
        self.assertIsNone(run_progress.summarize_activity_line("zsh:1: operation not permitted: .orchestrator/output"))
        self.assertIn(b"(no output)", run_progress.filter_persistent_log_chunk(b"(no output)\n"))
        self.assertIn(b"?? docs/design-system.md", run_progress.filter_persistent_log_chunk(b"?? docs/design-system.md\n"))

    def test_part_titles_preserve_text_after_colon_and_repair_story_ids(self):
        from orchestrator import job_parts, living_spec
        parts = living_spec.deferred_parts({
            "plan": {"deferred": ["story-2: Extract NPC spawn data", "Build system: Wire new target"]},
        })
        self.assertEqual([p["title"] for p in parts], ["Extract NPC spawn data", "Build system: Wire new target"])
        self.assertEqual(living_spec.repair_part_title("story-2", "story-2: Extract NPC spawn data"), "Extract NPC spawn data")
        archived = {"job_id": "p2", "title": "story-2", "summary": "story-2: Extract NPC spawn data", "status": "archived"}
        parent = {"job_id": "parent", "status": "decomposed", "subtask_job_ids": ["p2"]}
        out = job_parts.outcome(parent, lambda pid: {"p2": archived}.get(pid))
        self.assertEqual(out["parts"][0]["title"], "Extract NPC spawn data")
        self.assertEqual(out["parts"][0]["label"], "Shelved")

    def test_yolo_and_models_resolve_by_job_id_and_explain_archived_409(self):
        (self.jobs() / "stem-name.json").write_text(json.dumps({
            "job_id": "nokia-snake", "title": "Nokia Snake", "status": "planned",
        }))
        res, body = self.request("POST", "/api/jobs/nokia-snake/yolo", body={"on": True}, headers=UI_HEADERS)
        self.assertEqual(res.status, 200, body)
        self.assertTrue(body["yolo"])
        (self.jobs() / "archive" / "archived-nokia.json").write_text(json.dumps({
            "job_id": "archived-nokia", "title": "Old Nokia", "status": "archived",
        }))
        res_arch, err_arch = self.request("POST", "/api/jobs/archived-nokia/yolo", body={"on": True}, headers=UI_HEADERS)
        self.assertEqual(res_arch.status, 404, err_arch)
        res_free, err_free = self.request("POST", "/api/jobs/archived-nokia/models", body={"free_only": True}, headers=UI_HEADERS)
        self.assertEqual(res_free.status, 404, err_free)


def node(script):
    subprocess.run(["node", "-e", script, str(STATIC)], check=True, timeout=10)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class HomePresentationTests(unittest.TestCase):
    PRELUDE = r"""
const assert = require('node:assert/strict');
require(process.argv[1]+'/html.js');
require(process.argv[1]+'/home-status.js');
const needsYou = j => j.state.group === 'needs_you';
const filters = {needs_you: ['', needsYou], working: ['', j => j.state.group === 'working']};
const plan = {tasks: [{title: 'One'}]};
const approval = (id, extra = {}) => ({id, title: id, state: {group: 'needs_you', label: 'Pending approval', next: {action: 'approve'}}, ...extra});
const derive = (jobs, pending = null, visible) => HomeStatus.derive(jobs, [], [], pending, null, filters, visible ? {visible} : {});
"""

    def test_three_remote_approvals_produce_one_banner_with_availability_once(self):  # 1
        node(self.PRELUDE + r"""
const mac = {id: 'mac', name: 'Studio Mac', online: false};
const jobs = [1, 2, 3].map(n => approval('p' + n, {remote_machine: mac, plan}));
const html = HomeStatus.render(derive(jobs));
assert.equal(html.match(/plans awaiting approval/g).length, 1);
assert.equal(html.match(/home-aggregate-row"/g).length, 1);
assert.equal(html.match(/Studio Mac is offline/g).length, 1);      // not repeated by a separate computer banner
assert(html.includes('Review plans'));
assert(!html.includes('View options'));
""")

    def test_view_options_only_when_there_is_more_than_one_way_forward(self):
        node(self.PRELUDE + r"""
const mac = {id: 'mac', name: 'Mac', online: false};
const noPlan = [1, 2].map(n => approval('q' + n, {remote_machine: mac}));
const html = HomeStatus.render(derive(noPlan));
assert(html.includes('>Review jobs<') && !html.includes('Check computer') && !html.includes('View options') && !html.includes('>Review plans<'));
const dep = {id: 'tool:x', kind: 'tool', name: 'Xcode', scope: 'computer', scope_id: 'Mac', status: 'missing', action: 'install_tool'};
const blocked = (id, machine) => ({id, title: id, remote_machine: machine, dependencies: [dep], state: {group: 'needs_you', label: 'Blocked'}});
assert(HomeStatus.render(derive([blocked('a', mac), blocked('b', mac)])).includes('View options'));
const online = {...mac, online: true};
const shared = HomeStatus.render(derive([blocked('a', online), blocked('b', online)]));
assert(shared.includes('View requirement') && !shared.includes('View options'));
""")

    def test_banners_follow_the_selected_filter(self):  # 9
        node(self.PRELUDE + r"""
const backlog = {id: 'b', title: 'Backlog', state: {group: 'backlog', label: 'Waiting'}};
const jobs = [approval('p1', {plan}), approval('p2', {plan}), backlog];
assert(HomeStatus.render(derive(jobs)).includes('2 plans awaiting approval'));
const inBacklog = derive(jobs, null, j => j.state.group === 'backlog');
assert.equal(inBacklog.approvals.length, 0);
assert.equal(HomeStatus.render(inBacklog), '');
const offline = {id: 'm', name: 'Mac', online: false};
const remote = [1, 2].map(n => ({id: 'r' + n, title: 'r', remote_machine: offline, state: {group: 'working'}}));
assert.equal(HomeStatus.render(derive([...remote, backlog], null, j => j.id === 'b')), '');   // another computer's jobs are out of view
""")

    def test_optional_questions_stay_separate_from_mandatory_blockers(self):  # 10
        node(self.PRELUDE + r"""
const optional = {id: 'q', name: 'Preferred palette', status: 'open', impact: 'optional', action: 'check_again'};
const mandatory = {id: 'm', name: 'Unity license', kind: 'license', status: 'missing', action: 'check_license', scope: 'computer', scope_id: 'Mac'};
const mk = (id, dependencies) => ({id, title: id, dependencies, state: {group: 'needs_you', label: 'Blocked'}});
const only = derive([mk('a', [optional]), mk('b', [optional])]);
assert.deepEqual(only.depsByJob.get('a'), []);                       // an optional question is never a requirement
assert.equal(HomeStatus.render(only), '');
const both = derive([mk('a', [optional, mandatory])]);
assert.deepEqual(both.depsByJob.get('a').map(d => d.id), ['m']);
const row = HomeStatus.row(both, both.jobs[0]);
assert(row.label.includes('Unity license') && !row.action.includes('Preferred palette'));
""")

    def test_duplicate_failures_show_once_and_resolved_attempts_are_left_out(self):  # 2
        node(self.PRELUDE + r"""
const requests = [{id: 'a', summary: 'Build Snake', candidate_job_ids: [], attempts: [{id: 'a', error: '\x1b[31mboom\x1b[0m'}, {id: 'b'}]}];
const home = derive([], {requests, history: [{id: 'old', summary: 'Earlier try', error: 'Traceback (most recent call last)', at: 1}]});
const html = home.recovery.map(r => HomeStatus.planningRow(r)).join('');
assert.equal(HomeStatus.render(home), '');
assert.equal(html.match(/data-planning-request=/g).length, 1);
assert.equal(html.match(/data-op="restart">Retry<\/button>/g).length, 1);
assert(!html.includes('Traceback') && !html.includes('\x1b'));      // technical text is only for the request's dialog
const details = HomeStatus.planningDetails(home.recovery[0]);
assert(!html.includes('boom') && details.includes('boom') && !details.includes('\x1b'));
assert(!JSON.stringify(home).includes('Earlier try'));                 // its job is in the list and its run in Activity: nothing to do about it here
""")

    def test_recovery_follows_what_is_known_about_the_request(self):
        node(self.PRELUDE + r"""
const jobs = [{id: 'engine', title: 'Engine', feature: 'engine', state: {group: 'backlog'}}];
const render = (r, options) => HomeStatus.planningRow(derive(jobs, {requests: [r]}).recovery[0], options);
let html = render({id: 'a', summary: 'x', candidate_job_ids: []});
assert(html.includes('Your request is saved.') && html.includes('data-op="restart">Retry</button>'));
html = render({id: 'a', summary: 'Snake game', candidate_job_ids: [], outcome: {status: 'waiting_ai', headline: 'Waiting for AI availability', explanation: 'Planning will resume automatically when an eligible model becomes available.', auto_resume: true}});
assert(html.includes('Waiting for AI availability') && html.includes('Planning will resume automatically'));
assert(!html.includes('>Retry</button>'));                                           // it starts by itself: nothing to press
for (const [status, action, op] of [['requirement_missing', 'Set up', 'open'], ['needs_input', 'Add details', 'open'], ['interrupted', 'Retry', 'restart'], ['failed', 'Retry', 'restart']]) {
  const r = {id: 'a', summary: 'x', candidate_job_ids: [], error: 'Xcode is not installed', outcome: {status, headline: 'H', explanation: 'Why it stopped.'}};
  html = render(r).replaceAll('&#39;', "'");
  assert(html.includes(`data-op="${op}">${action}</button>`) && html.includes('Why it stopped.'), status);   // what blocks it comes before a retry
}
html = render({id: 'a', summary: 'x', candidate_job_ids: ['engine']});
assert(html.includes('Existing jobs may cover this request.'));
assert(html.includes('data-op="review">Review jobs') && !html.includes('>Retry</button>'));
html = render({id: 'a', summary: 'x', candidate_job_ids: [], active: true});
assert(!html.includes('data-op="restart"') && !html.includes('data-op="review"'));   // already running: nothing to start twice
html = render({id: 'a', summary: 'x', candidate_job_ids: [], coverage_unknown: true});
assert(html.includes('data-op="review"') && !html.includes('>Retry</button>'));
assert(html.includes('href="#/planning/a"'));                                          // opens its detail page
assert(!render({id: 'a', summary: 'x', candidate_job_ids: []}, {canAct: false}).includes('>Retry</button>'));
assert(render({id: 'a', summary: 'A snake game Problem: Having fun Built for: iOS app', candidate_job_ids: []}).includes('job-title">A snake game</span>'));
""")

    def test_version_history_is_succinct_and_strips_internal_prompt_dumps(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const src = fs.readFileSync(process.argv[1] + '/app.js', 'utf8');
const start = src.indexOf('function conciseVersionNote(');
const end = src.indexOf('function jobHeaderActions(', start);
const ctx = {};
vm.createContext(ctx);
vm.runInContext(src.slice(start, end), ctx);
const dump = "Changing approach — the previous attempt wasn't making progress. Trim the change for \"Serves...\". New files the plan didn't mention: - .build/debug Reviewer feedback: **B-1**";
assert.equal(ctx.conciseVersionNote({ version: '2', feedback_type: 'fundamental_rethink', feedback: dump }), 'Changing approach');
assert.equal(ctx.conciseVersionNote({ version: '0.1', feedback_type: 'initial_prototype', summary: 'S'.repeat(160) }), 'Initial plan');
assert.equal(ctx.conciseVersionNote({ version: '0.2', feedback_type: 'behavior_change', feedback: 'Keep score visible. More details follow.' }), 'Keep score visible.');
assert(src.includes('["Version history", `data-href="#/jobs/${encodeURIComponent(s.id)}/versions"`'));
assert(src.includes('pages["job-versions"] = async'));
"""
        node(script)

    def test_archived_parts_stay_collapsed_by_default(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const source = fs.readFileSync(process.argv[1] + '/app.js', 'utf8');
const ctx = {HOME_GROUP_DEPTH: 4, homeParentId: j => j.parent || null, homeNeedsYou: j => j.needs === true};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf('function homeGroups('), source.indexOf('// ---- end Home grouping')), ctx);
const root = {id: 'root', title: 'Root', state: {}};
const archivedPart = {id: 'p1', parent: 'root', archived: true, needs: true, state: {}};
const livePart = {id: 'p2', parent: 'root', needs: true, state: {}};
let [group] = ctx.homeGroups([root], [root, archivedPart]);
assert.equal(group.attention, 0);
assert.equal(ctx.homeGroupOpen(group, 'needs_you', null), false);
[group] = ctx.homeGroups([root], [root, archivedPart, livePart]);
assert.equal(ctx.homeGroupOpen(group, 'all', null), true);             // a live part that needs you still opens its group
assert.equal(ctx.homeGroupOpen(group, 'all', {root: false}), false);   // and a person's own choice wins
"""
        node(script)

    def test_unfinished_requests_are_never_part_of_the_notice_above_the_jobs(self):
        node(self.PRELUDE + r"""
const requests = [{id: 'a', summary: 'x', candidate_job_ids: []}, {id: 'b', summary: 'y', candidate_job_ids: [], fingerprint: 'f'}];
const html = HomeStatus.render(derive([approval('p1', {plan}), approval('p2', {plan})], {requests}));
assert(html.includes('2 plans awaiting approval'));
assert(!html.includes('Retry planning') && !html.includes('home-shared-more'));
""")

    def test_remote_plans_can_be_reviewed_and_approved_while_machine_is_offline(self):
        script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const dir = process.argv[1];
const src = fs.readFileSync(dir + '/app.js', 'utf8');
const calls = [], toasts = [];
const okBtn = { textContent: '', disabled: false };
const bodyEl = { querySelectorAll: (sel) => sel === 'input' ? [] : sel === 'input:checked' ? [{}, {}] : [] };
const ctx = {
  esc: (s) => String(s ?? ''),
  state: { you: { role: 'owner' } },
  current: { page: 'home' },
  $: (sel) => sel === '#dialog-body' ? bodyEl : sel === '#dialog-ok' ? okBtn : sel === '#dialog' ? { open: false, close: () => {} } : null,
  api: async (path, opts) => { calls.push([path, opts]); return { ok: true, queued: true }; },
  formDialog: async (title, html) => {
    assert.equal(title, 'Review plans');
    assert(html.includes('name="plan0"') && html.includes('name="plan1"'));
    assert(html.includes('Approved jobs will start when a suitable computer is available.'));
    return { plan0: 'on', plan1: 'on' };
  },
  runAction: async () => true,
  toast: (m) => toasts.push(m),
  refreshState: async () => {},
  route: async () => {},
};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('async function reviewHomePlans'), src.indexOf('function jobHeaderActions')), ctx);
const mac = { id: 'm1', name: 'Leemos MacBook Pro', online: false };
const jobs = ['r1', 'r2'].map(id => ({
  id, title: 'Plan ' + id, remote_machine: mac, summary: 'Sync summary',
  tasks: [{ title: 'Task 1' }], state: { group: 'needs_you', label: 'Pending approval' },
}));
ctx.reviewHomePlans(jobs, () => true).then(() => {
  assert.deepEqual(calls.map(c => [c[0], c[1].body.job]), [
    ['jobs/approve-remote', 'r1'],
    ['jobs/approve-remote', 'r2'],
  ]);
  assert(toasts.some(t => t.includes('Approved. Will start when a suitable computer is available.')));
}).catch(e => { console.error(e); process.exit(1); });
"""
        node(script)


class PlanCheckReasonTests(unittest.TestCase):
    def reason(self, **plan):
        from orchestrator import risk_engine
        spec = {"decisions": []}
        plan = {"tasks": [{"title": "Show the enemies on the game screen", "acceptance_criteria": ["Enemies are visible"]}], **plan}
        return risk_engine.evaluate_plan_gate(spec, risk_engine.evaluate(spec), plan, {"status": "approved"}, yolo=True)["stop_reason"]

    def test_a_plan_held_by_its_checks_says_which_problem_was_found(self):
        uncovered = "These acceptance criteria are not covered by any test case (list them in a case's `covers`):\n- Enemies dive"
        self.assertEqual(self.reason(test_case_problems=[uncovered]),
                         "Check before approving: These acceptance criteria are not covered by any test case.")
        layered = [{"title": "Set up the schema", "acceptance_criteria": []}, {"title": "Show the screen", "acceptance_criteria": ["Visible"]}]
        self.assertEqual(self.reason(tasks=layered, test_case_problems=[uncovered]),
                         "Check before approving: The first task only prepares foundations (and 2 more).")


if __name__ == "__main__":
    unittest.main()
