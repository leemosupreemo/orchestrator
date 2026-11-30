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
