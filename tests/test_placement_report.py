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
class PlacementFeedbackUiTests(unittest.TestCase):
    def render_line(self, decision, computers=None):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function placementLineHtml('), src.indexOf('const JOB_RUNS_SHOWN')), ctx);
const input = JSON.parse(process.argv[2]);
console.log(JSON.stringify(ctx.placementLineHtml(input.decision, input.computers)));
"""
        out = subprocess.run(
            ["node", "-e", script, str(APP), json.dumps({"decision": decision, "computers": computers or []})],
            capture_output=True, text=True, check=True,
        )
        return json.loads(out.stdout)

    def test_live_placement_feedback_shows_chosen_computer_runner_up_and_exclusions(self):
        html = self.render_line(
            {
                "task": 1,
                "chosen": "Mac",
                "reason": "Faster idle helper.",
                "estimates": [
                    {"name": "Mac", "here": False, "seconds": 180},
                    {"name": "Pro", "here": True, "seconds": 360},
                ],
                "excluded": [{"name": "Mini", "why": "Mini lacks Xcode."}],
            },
            computers=[{"name": "Mac", "can": True}, {"name": "Pro", "can": True}],
        )
        self.assertIn("Where it runs", html)
        self.assertIn("Would run best on Mac (about 3 min). Faster idle helper.", html)
        self.assertIn("Here: about 6 min.", html)
        self.assertIn("Mini lacks Xcode.", html)
        # Never recommends a computer that cannot currently run the job
        self.assertEqual(
            self.render_line(
                {"task": 1, "chosen": "Mac", "estimates": [{"name": "Mac", "seconds": 180}, {"name": "Pro", "seconds": 360}]},
                computers=[{"name": "Mac", "can": False}],
            ),
            "",
        )
        self.assertEqual(self.render_line(None), "")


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

    def test_the_report_includes_waits_simulation_and_trial_together(self):
        rows = [{"job": "j", "step": "wait", "reason": "folder", "at": NOW - 900, "seconds": 120}] + ReportTests().history()
        def decision(chosen, here_s, other_s):
            return {"task": 1, "chosen": chosen, "estimates": [{"name": "Pro", "here": True, "seconds": here_s},
                                                               {"name": "Mac", "here": False, "seconds": other_s}]}
        jobs = [
            {"job_id": "j1", "placement_arm": "act", "placement": {"decisions": [decision("Mac", 600, 400)]}},
            {"job_id": "j3", "placement_arm": "explain", "placement": {"decisions": [decision("Pro", 400, 390)]}},
        ]
        report = placement_report.report(rows, jobs, NOW)
        self.assertGreaterEqual(report["jobs_waited"], 1)
        self.assertEqual(report["median_wait"], 120)
        self.assertEqual(report["if_act"], {"tasks": 2, "would_move": 1, "saving_seconds": 200, "share": 0.2})
        self.assertEqual((report["trial"]["act"]["jobs"], report["trial"]["explain"]["jobs"]), (1, 1))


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

    def test_report_exposes_overhead_and_lost_work_guardrails(self):
        r = placement_report.report(self.rows(), [], NOW)
        self.assertEqual((r["remote_overhead"]["median"], r["remote_overhead"]["median_setup"], r["remote_overhead"]["share"]), (35, 15, 0.318))
        g = r["guardrails"]
        self.assertEqual((g["thrown_away"], g["remote_attempts"], g["lost_seconds"]), (2, 5, 230))
        self.assertEqual((g["not_applied"], g["disk_full"], g["remote_failing"], g["repaired_here"], g["tasks_here"]), (1, 1, 1, 1, 2))

    def test_empty_guardrails_when_no_remote_or_repair_failures_occurred(self):
        g = placement_report.report(task("f", 1, NOW - 400, 100), [], NOW)["guardrails"]
        self.assertEqual((g["remote_attempts"], g["thrown_away"], g["repaired_here"]), (0, 0, 0))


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
            with (runtime / placement_report.SLOW_FILE).open("a", encoding="utf-8") as fh:
                fh.write("not json\n")
            reports = placement_report.slow_reports(runtime)
        self.assertEqual(len(reports), 3)
        rows = [{"job": "j", "task": 1, "step": "remote", "ran_on": "Mac", "computer": "Pro", "at": NOW - 300, "seconds": 120}]
        self.assertEqual(placement_report.slow_guardrail(reports, rows, NOW), {"Mac": {"reports": 2, "while_working": 1}})
        self.assertEqual(placement_report.slow_reports(Path("/nonexistent")), [])

    def test_report_combines_outcome_and_slow_guardrails(self):
        r = placement_report.report([], self.jobs(), NOW, slow=[{"computer": "Mac", "at": NOW - 10}])
        g = r["guardrails"]
        self.assertEqual(g["regressions"], {"moved": {"checked": 2, "failed": 1}, "stayed": {"checked": 1, "failed": 0}})
        self.assertEqual(g["review_unresolved"], {"moved": {"checked": 2, "failed": 1}, "stayed": {"checked": 1, "failed": 0}})
        self.assertEqual(g["slow"], {"Mac": {"reports": 1, "while_working": 0}})
