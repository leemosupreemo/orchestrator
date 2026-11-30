"""Whether working across computers pays off: the success measures on the Analytics page."""
import json
import shutil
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
