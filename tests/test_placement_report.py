"""Whether working across computers pays off: the success measures on the Analytics page."""
import json
import shutil
import tempfile
import subprocess
import unittest
from pathlib import Path

from orchestrator import placement_report

NOW = 10_000_000.0
APP = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"


def task(job, number, start, seconds, computer="Pro", passed=True):
    return [{"job": job, "task": number, "step": "ai", "attempt": "first", "computer": computer, "at": start, "seconds": seconds / 2,
             "model": "claude-x", "reasoning": "low"},
            {"job": job, "task": number, "step": "test", "ok": passed, "computer": computer, "at": start + seconds / 2, "seconds": seconds / 2}]


class ReportTests(unittest.TestCase):
    def history(self):
        rows = task("j1", 1, NOW - 1000, 100) + task("j1", 2, NOW - 800, 300)                       # 500 s to a result
        rows += task("j2", 1, NOW - 600, 60, passed=False)                                          # no result yet
        rows.append({"job": "j3", "task": 1, "step": "remote", "ok": True, "computer": "Pro", "ran_on": "Mac",
                     "at": NOW - 400, "seconds": 90})
        rows += task("old", 1, NOW - 40 * 86400, 50)                                                # outside the window
        return rows

    def test_the_measures_come_from_what_actually_ran(self):
        r = placement_report.report(self.history(), [], NOW)
        self.assertEqual((r["jobs_with_result"], r["median_to_result"]), (2, 295))  # j1: 500 s; j3's round trip: 90 s
        self.assertEqual((r["tasks_here"], r["tasks_elsewhere"]), (3, 1))
        self.assertEqual(r["by_computer"], {"Pro": 3, "Mac": 1})
        self.assertEqual((r["median_task_here"], r["median_task_elsewhere"]), (100, 90))
        self.assertEqual(r["models"][0]["model"], "claude-x")
        self.assertEqual(r["margin_share"], 0.15)       # too few estimates compared to move it

    def test_nothing_recorded_gives_empty_measures_not_errors(self):
        r = placement_report.report([], [], NOW)
        self.assertEqual((r["median_to_result"], r["tasks_elsewhere"], r["typical_error"]), (None, 0, None))


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class CardTests(unittest.TestCase):
    def card(self, report):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function placementMeasuresHtml('), src.indexOf('function placementLineHtml(')), ctx);
console.log(JSON.stringify(ctx.placementMeasuresHtml(JSON.parse(process.argv[2]))));
"""
        out = subprocess.run(["node", "-e", script, str(APP), json.dumps(report)], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_the_analytics_card_shows_the_measures(self):
        html = self.card(placement_report.report(ReportTests().history(), [], NOW))
        self.assertIn("<h2>Work across computers</h2>", html)
        self.assertIn("Time to a passing result (median)</div><div class=\"v\">4.9m", html)
        self.assertIn("Tasks on other computers</div><div class=\"v\">1 of 4", html)
        self.assertIn("Tasks by computer: Pro: 3 · Mac: 1", html)
        self.assertIn("Saving needed to move work</div><div class=\"v\">15%", html)
        self.assertEqual(self.card(None), "")


if __name__ == "__main__":
    unittest.main()


class WaitSimulationTrialTests(unittest.TestCase):
    def test_waits_count_towards_the_time_to_a_result_and_are_reported(self):
        rows = [{"job": "j", "step": "wait", "reason": "folder", "at": NOW - 900, "seconds": 300}] + task("j", 1, NOW - 900, 100)
        r = placement_report.report(rows, [], NOW)
        self.assertEqual(r["median_to_result"], 400)          # 300 s waiting, then 100 s of work
        self.assertEqual((r["jobs_waited"], r["jobs_started"], r["median_wait"]), (1, 1, 300))

    def test_the_recorded_decisions_are_replayed_as_if_act_had_been_on(self):
        def decision(chosen, here_s, other_s):
            return {"task": 1, "chosen": chosen, "estimates": [{"name": "Pro", "here": True, "seconds": here_s},
                                                               {"name": "Mac", "here": False, "seconds": other_s}]}
        jobs = [{"job_id": "a", "placement": {"decisions": [decision("Mac", 600, 400)]}},
                {"job_id": "b", "placement": {"decisions": [decision("Pro", 400, 390)]}}]
        self.assertEqual(placement_report.simulate(jobs), {"tasks": 2, "would_move": 1, "saving_seconds": 200, "share": 0.2})
        self.assertEqual(placement_report.simulate([]), {"tasks": 0, "would_move": 0, "saving_seconds": 0, "share": None})

    def test_trial_compares_the_jobs_that_acted_with_those_that_didnt(self):
        jobs = [{"job_id": "a", "placement_arm": "act"}, {"job_id": "b", "placement_arm": "explain"},
                {"job_id": "c", "placement_arm": "act"}, {"job_id": "d"}]
        halves = placement_report.trial(jobs, {"a": 300.0, "b": 500.0, "c": 400.0, "d": 100.0})
        self.assertEqual(halves, {"act": {"jobs": 2, "median_to_result": 350}, "explain": {"jobs": 1, "median_to_result": 500}})

    def test_the_card_says_all_three(self):
        report = {**placement_report.report(ReportTests().history(), [], NOW), "jobs_waited": 2, "jobs_started": 5, "median_wait": 120,
                  "if_act": {"tasks": 4, "would_move": 1, "saving_seconds": 200, "share": 0.2},
                  "trial": {"act": {"jobs": 3, "median_to_result": 300}, "explain": {"jobs": 3, "median_to_result": 480}}}
        html = CardTests().card(report)
        self.assertIn("Waiting to start: 2 of 5 jobs waited for the project folder, typically 2.0m.", html)
        self.assertIn("If Act had been on: 1 of 4 decided tasks would have moved, about 3.3m (20%) sooner by the estimates.", html)
        self.assertIn("Trial: jobs that acted reached a passing result in 5.0m (3), jobs that didn't in 8.0m (3).", html)


class OverheadGuardrailTests(unittest.TestCase):
    def rows(self):
        return [
            {"job": "a", "task": 1, "step": "remote", "ok": True, "ran_on": "Mac", "at": NOW - 900, "seconds": 120,
             "remote_setup": 20, "remote_run": 80, "remote_hand_back": 5},
            {"job": "b", "task": 1, "step": "remote", "ok": False, "ran_on": "Mac", "at": NOW - 800, "seconds": 100,
             "remote_setup": 10, "remote_run": 70, "remote_hand_back": 5},
            {"job": "c", "task": 1, "step": "remote", "ok": True, "ran_on": "Mac", "at": NOW - 700, "seconds": 60},  # no timing
            {"job": "d", "task": 1, "step": "remote_fallback", "ok": False, "reason": "not_applied", "ran_on": "Mac", "at": NOW - 600, "seconds": 200},
            {"job": "e", "task": 2, "step": "remote_fallback", "ok": False, "reason": "disk_full", "ran_on": "Mac", "at": NOW - 500, "seconds": 30},
        ] + task("f", 1, NOW - 400, 100) + [
            {"job": "f", "task": 1, "step": "ai", "attempt": "repair", "computer": "Pro", "at": NOW - 300, "seconds": 20}] + task("g", 1, NOW - 200, 50)

    def test_remote_overhead_is_the_round_trip_beyond_the_helpers_run(self):
        o = placement_report.report(self.rows(), [], NOW)["remote_overhead"]
        self.assertEqual(o["median"], 35)                      # 40 and 30: only tasks whose helper sent its timing
        self.assertEqual(o["median_setup"], 15)
        self.assertEqual(o["share"], round(70 / 220, 3))

    def test_the_guardrails_count_lost_work_integration_failures_and_fix_ups(self):
        g = placement_report.report(self.rows(), [], NOW)["guardrails"]
        self.assertEqual((g["remote_attempts"], g["thrown_away"], g["not_applied"], g["disk_full"]), (5, 2, 1, 1))
        self.assertEqual((g["lost_seconds"], g["remote_failing"]), (230, 1))
        self.assertEqual((g["repaired_here"], g["tasks_here"]), (1, 2))

    def test_the_card_shows_overhead_and_flags_lost_work(self):
        html = CardTests().card(placement_report.report(self.rows(), [], NOW))
        self.assertIn("Moving a task costs about 35s beyond the task itself (32% of its round trip; the helper's own setup typically 15s).", html)
        self.assertIn('class="card-b warn-text">Guardrails: 2 of 5 tasks sent to other computers were run again here, losing 3.8m of helper time; '
                      "1 result wouldn't apply here; 1 helper ran out of disk; 1 came back failing; 1 of 2 tasks here needed a fix-up attempt.", html)

    def test_no_guardrail_line_before_anything_has_run(self):
        self.assertNotIn("Guardrails", CardTests().card(placement_report.report(task("f", 1, NOW - 400, 100), [], NOW)))


class PersonJudgedGuardrailTests(unittest.TestCase):
    def jobs(self):
        moved = {"placement": {"decisions": [{"task": 1, "chosen": "Mac", "ran_on": "Mac"}]}}
        return [
            {"job_id": "a", **moved, "final_verification": {"result": "failed"}, "review_outcome": {"needs_changes": True}, "review_fix_attempts": 1},
            {"job_id": "b", **moved, "final_verification": {"result": "passed"}, "review_outcome": {"needs_changes": False}},
            {"job_id": "c", "final_verification": {"result": "reused"},
             "review_outcome": {"needs_changes": True}, "review_fix_attempts": 0},   # still being fixed automatically
            {"job_id": "d", "placement": {"decisions": [{"task": 1, "chosen": "Pro"}]}},  # decided, stayed, never checked
        ]

    def test_regressions_and_unresolved_reviews_are_split_by_whether_work_moved(self):
        g = placement_report.outcome_guardrails(self.jobs())
        self.assertEqual(g["regressions"], {"moved": {"checked": 2, "failed": 1}, "stayed": {"checked": 1, "failed": 0}})
        self.assertEqual(g["review_unresolved"], {"moved": {"checked": 2, "failed": 1}, "stayed": {"checked": 1, "failed": 0}})

    def test_slow_reports_are_kept_and_matched_to_work_running_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            placement_report.report_slow(runtime, "Mac", NOW - 100)         # while Mac ran a remote task
            placement_report.report_slow(runtime, "Mac", NOW - 50_000)      # nothing running then
            placement_report.report_slow(runtime, "Pro", NOW - 40 * 86400)  # outside the window
            (runtime / placement_report.SLOW_FILE).open("a").write("not json\n")
            reports = placement_report.slow_reports(runtime)
        self.assertEqual(len(reports), 3)
        rows = [{"job": "j", "task": 1, "step": "remote", "ran_on": "Mac", "computer": "Pro", "at": NOW - 300, "seconds": 120}]
        self.assertEqual(placement_report.slow_guardrail(reports, rows, NOW), {"Mac": {"reports": 2, "while_working": 1}})
        self.assertEqual(placement_report.slow_reports(Path("/nonexistent")), [])

    def test_the_card_names_them_and_flags_trouble_where_work_moved(self):
        r = placement_report.report([], self.jobs(), NOW, slow=[{"computer": "Mac", "at": NOW - 10}])
        html = CardTests().card({**placement_report.report(ReportTests().history(), [], NOW), "guardrails": r["guardrails"]})
        self.assertIn("tasks passed alone but not together: 1 of 2 jobs that moved work, 0 of 1 that didn't", html)
        self.assertIn("review findings left for you: 1 of 2 jobs that moved work", html)
        self.assertIn("Mac felt slow 1 time (0 while working on a job)", html)
        self.assertIn('class="card-b warn-text">Guardrails:', html)
