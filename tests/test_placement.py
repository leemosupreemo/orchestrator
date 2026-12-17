import unittest

from orchestrator import placement

NOW = 10_000.0
TOOLS = [{"id": "claude", "kind": "paid", "signed_in": True}]
HEAVY = {"task": 1, "compute": "high"}
LIGHT = {"task": 2, "compute": "low"}


def computer(name, here=False, **inventory):
    return {"name": name, "here": here, "online": True, "helper": True, "readiness": "warm" if not here else "ready",
            "inventory": {"at": NOW - 10, "cores": 8, "memory_pressure": "normal", "disk_free_gb": 100, "power": "ac",
                          "busy": {"builds": 0}, "tools": TOOLS, **inventory}}


def history(name, seconds, compute="high", n=3):
    rows = []
    for i in range(n):
        rows += [{"computer": name, "compute": compute, "task": 1, "job": f"j{i}", "step": "ai", "seconds": seconds / 2},
                 {"computer": name, "compute": compute, "task": 1, "job": f"j{i}", "step": "build", "seconds": seconds / 2}]
    return rows


class PlacementTests(unittest.TestCase):
    def test_with_nothing_else_it_stays_here(self):
        d = placement.decide(HEAVY, [computer("Pro", here=True)], [], NOW)
        self.assertEqual((d["chosen"], d["reason"]), ("Pro", "Here: no other computer can take it."))

    def test_a_busy_home_sends_heavy_work_to_a_ready_helper(self):
        pro = computer("Pro", here=True, busy={"builds": 2})
        air = {**computer("Air"), "readiness": "ready"}
        d = placement.decide(HEAVY, [pro, air], history("Pro", 900) + history("Air", 900), NOW)
        self.assertEqual(d["chosen"], "Air")
        self.assertIn("Air would finish about", d["reason"])
        self.assertEqual([e["name"] for e in d["estimates"]], ["Pro", "Air"])

    def test_small_savings_and_unmeasured_guesses_dont_move_work(self):
        pro, air = computer("Pro", here=True), {**computer("Air"), "readiness": "ready"}
        d = placement.decide(LIGHT, [pro, air], [], NOW)
        self.assertEqual(d["chosen"], "Pro")
        self.assertIn("wouldn't be enough faster", d["reason"])

    def test_a_cold_first_unity_import_outweighs_a_faster_helper(self):
        pro = computer("Pro", here=True, cores=8)
        mini = {**computer("Mini", cores=24), "readiness": "prepared"}
        d = placement.decide(HEAVY, [pro, mini], [], NOW)
        self.assertEqual(d["chosen"], "Pro")
        mini_estimate = next(e for e in d["estimates"] if e["name"] == "Mini")
        self.assertEqual(mini_estimate["parts"]["setup"], 1800)

    def test_each_computer_that_cant_help_says_why(self):
        cases = {
            "offline": ({"online": False}, "is offline"),
            "stale": ({"inventory": {"at": NOW - 3600}}, "hasn't reported"),
            "not a helper": ({"helper": False}, "isn't set up to help with this project"),
            "battery": ({"inventory": {**computer("x")["inventory"], "power": "battery"}}, "on battery"),
            "cold": ({"readiness": "cold"}, "isn't ready"),
            "no tool": ({"inventory": {**computer("x")["inventory"], "tools": [{"kind": "local", "signed_in": True}]}}, "no AI coding tool"),
            "memory": ({"inventory": {**computer("x")["inventory"], "memory_pressure": "critical"}}, "nearly full"),
            "disk": ({"inventory": {**computer("x")["inventory"], "disk_free_gb": 4}}, "15 GB"),
        }
        for label, (change, words) in cases.items():
            with self.subTest(label):
                air = {**computer("Air"), **change}
                d = placement.decide(HEAVY, [computer("Pro", here=True), air], [], NOW)
                self.assertEqual(d["chosen"], "Pro")
                self.assertEqual(len(d["excluded"]), 1)
                self.assertIn(words, d["excluded"][0]["why"])

    def test_measurements_replace_the_guess_once_there_are_three(self):
        pro = computer("Pro", here=True)
        guess = placement.estimate(pro, HEAVY, history("Pro", 120, n=2))
        measured = placement.estimate(pro, HEAVY, history("Pro", 120, n=3))
        self.assertFalse(guess["measured"])
        self.assertEqual((measured["measured"], measured["parts"]["execution"]), (True, 120))
        repairs = [{**r, "attempt": "repair"} for r in history("Pro", 120, n=3)]
        self.assertFalse(placement.estimate(pro, HEAVY, repairs)["measured"])  # repair turns aren't first attempts

    def test_more_cores_shorten_only_the_build_half_of_a_guess(self):
        eight = placement.estimate(computer("A", here=True, cores=8), HEAVY, [])["parts"]["execution"]
        sixteen = placement.estimate(computer("B", here=True, cores=16), HEAVY, [])["parts"]["execution"]
        self.assertEqual((eight, sixteen), (900, 675))


if __name__ == "__main__":
    unittest.main()


class CandidateTests(unittest.TestCase):
    def test_this_computer_and_the_owners_others_with_who_may_help(self):
        fleet = [{"name": "Air", "online": True, "inventory": {"cores": 8}},
                 {"name": "Mini", "online": False, "inventory": {}},
                 {"name": "pro", "online": True, "inventory": {}}]  # this computer under another case: not twice
        found = placement.candidates("Pro", {"cores": 8}, fleet, {"air": "warm"})
        self.assertEqual([(c["name"], c["here"], c["helper"], c["readiness"]) for c in found],
                         [("Pro", True, True, "ready"), ("Air", False, True, "warm"), ("Mini", False, False, None)])


import json  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
from pathlib import Path  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PlacementLineTests(unittest.TestCase):
    def line(self, decision, computers=()):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function placementLineHtml('), end = src.indexOf('const TASK_ATTEMPT');
const ctx = {esc: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')};
vm.createContext(ctx); vm.runInContext(src.slice(start, end), ctx);
console.log(JSON.stringify(ctx.placementLineHtml(...JSON.parse(process.argv[2]))));
"""
        out = subprocess.run(["node", "-e", script, str(APP), json.dumps([decision, list(computers)])], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_the_task_says_where_it_would_run_and_why_others_were_left_out(self):
        decision = placement.decide(HEAVY, [computer("Pro", here=True), {**computer("Air"), "helper": False}], [], NOW)
        html = self.line(decision)
        self.assertIn("Where it runs", html)
        self.assertIn("Would run best on Pro (about", html)
        self.assertIn("Air isn't set up to help with this project.", html)

    def test_a_computer_that_cannot_run_the_job_is_never_recommended(self):
        decision = placement.decide(HEAVY, [computer("Pro", here=True), {**computer("Air"), "helper": False}], [], NOW)
        self.assertEqual(self.line(decision, [{"name": "Pro", "can": False}]), "")
        self.assertIn("Would run best on Pro", self.line(decision, [{"name": "Pro", "can": True}]))

    def test_a_task_that_ran_on_a_helper_says_so(self):
        decision = placement.decide(HEAVY, [computer("Pro", here=True), {**computer("Air"), "helper": False}], [], NOW)
        self.assertIn("Ran on Mac.", self.line({**decision, "ran_on": "Mac"}))
        self.assertNotIn("Would run best", self.line({**decision, "ran_on": "Mac"}))

    def test_the_runner_up_is_named_with_its_estimate(self):
        air = {**computer("Air"), "readiness": "ready"}
        decision = placement.decide(HEAVY, [computer("Pro", here=True), air], [], NOW)
        html = self.line(decision)
        self.assertIn("Would run best on Pro (about", html)
        self.assertIn("On Air: about", html)
        ran = self.line({**decision, "chosen": "Air", "ran_on": "Air"})
        self.assertIn("Here: about", ran)

    def test_nothing_is_said_when_there_was_nothing_to_weigh(self):
        self.assertEqual(self.line(placement.decide(HEAVY, [computer("Pro", here=True)], [], NOW)), "")
        self.assertEqual(self.line(None), "")


class CriticalOrderTests(unittest.TestCase):
    def test_the_task_others_wait_on_starts_first_then_the_longest(self):
        tasks = [{"title": "Docs"}, {"title": "Data model"}, {"title": "API", "depends_on": [2]}, {"title": "Screen", "depends_on": ["API"]}]
        profiles = [{"task": 1, "compute": "high"}, {"task": 2, "compute": "low"}, {"task": 3, "compute": "medium"}, {"task": 4, "compute": "medium"}]
        # Data model is short but API and Screen wait on it: 240 + 480 + 480 beats the 900 of Docs.
        self.assertEqual(placement.critical_order(tasks, [0, 1], profiles), [1, 0])

    def test_without_dependencies_the_longest_goes_first_and_ties_keep_plan_order(self):
        tasks = [{"title": "a"}, {"title": "b"}, {"title": "c"}]
        profiles = [{"task": 1, "compute": "low"}, {"task": 2, "compute": "high"}, {"task": 3, "compute": "low"}]
        self.assertEqual(placement.critical_order(tasks, [0, 1, 2], profiles), [1, 0, 2])
        self.assertEqual(placement.critical_order(tasks, [2, 0], None), [0, 2])

    def test_a_dependency_cycle_doesnt_loop_forever(self):
        tasks = [{"title": "a", "depends_on": [2]}, {"title": "b", "depends_on": [1]}]
        self.assertEqual(sorted(placement.critical_order(tasks, [0, 1])), [0, 1])


class AffinityTests(unittest.TestCase):
    def test_a_helper_that_just_built_this_job_is_counted_warm(self):
        air = {**computer("Air"), "readiness": "prepared"}
        recent = [{"job": "j1", "computer": "Air", "at": NOW - 600, "step": "build", "task": 1, "seconds": 30}]
        cold = placement.estimate(air, HEAVY, [], "j1", NOW)
        warm = placement.estimate(air, HEAVY, recent, "j1", NOW)
        self.assertEqual((cold["parts"]["setup"], cold["affinity"]), (1800, False))
        self.assertEqual((warm["parts"]["setup"], warm["affinity"]), (60, True))
        self.assertFalse(placement.estimate(air, HEAVY, recent, "another job", NOW)["affinity"])
        stale = [{**recent[0], "at": NOW - 7 * 3600}]
        self.assertFalse(placement.estimate(air, HEAVY, stale, "j1", NOW)["affinity"])

    def test_affinity_can_tip_the_decision(self):
        pro = computer("Pro", here=True, busy={"builds": 3})
        air = {**computer("Air"), "readiness": "prepared"}
        recent = [{"job": "j1", "computer": "Air", "at": NOW - 600, "step": "build", "task": 1, "seconds": 30}]
        self.assertEqual(placement.decide(HEAVY, [pro, air], [], NOW, "j1")["chosen"], "Pro")
        self.assertEqual(placement.decide(HEAVY, [pro, air], recent, NOW, "j1")["chosen"], "Air")



@unittest.skipUnless(shutil.which("node"), "Node.js required")
class WholeJobLineTests(unittest.TestCase):
    def line(self, job):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function placementLineHtml('), src.indexOf('const TASK_ATTEMPT')), ctx);
console.log(JSON.stringify(ctx.wholeJobPlacementHtml(JSON.parse(process.argv[2]))));
"""
        out = subprocess.run(["node", "-e", script, str(APP), json.dumps(job)], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_a_job_without_tasks_says_where_it_ran_under_its_status(self):
        decision = placement.decide(HEAVY, [computer("Pro", here=True), {**computer("Air"), "helper": False}], [], NOW)
        decision["task"] = 1
        self.assertIn("Ran on Mac.", self.line({"plan": {}, "placement": {"decisions": [{**decision, "ran_on": "Mac"}]}}))
        self.assertIn("Would run best on Pro", self.line({"plan": {}, "placement": {"decisions": [decision]}}))

    def test_a_plan_shows_it_per_task_instead(self):
        self.assertEqual(self.line({"plan": {"tasks": [{"title": "a"}]}, "placement": {"decisions": [{"task": 1, "ran_on": "Mac"}]}}), "")


class ConfidenceTests(unittest.TestCase):
    def runs(self, name, seconds):
        rows = []
        for i, total in enumerate(seconds):
            rows.append({"computer": name, "compute": "high", "task": 1, "job": f"j{i}", "step": "build", "seconds": total})
        return rows

    def test_agreeing_measurements_are_confident_and_scattered_ones_are_not(self):
        pro = computer("Pro", here=True)
        steady = placement.estimate(pro, HEAVY, self.runs("Pro", [100, 110, 95, 105]))
        scattered = placement.estimate(pro, HEAVY, self.runs("Pro", [30, 600, 40, 900, 35]))
        self.assertEqual((steady["measured"], steady["confident"]), (True, True))
        self.assertEqual((scattered["measured"], scattered["confident"]), (True, False))
        self.assertFalse(placement.estimate(pro, HEAVY, [])["confident"])

    def test_scattered_history_needs_twice_the_saving_before_work_moves(self):
        pro = computer("Pro", here=True)
        air = {**computer("Air"), "readiness": "ready"}
        # Here about 205 s; the Air about 165 s with setup and handoff: a 40 s saving clears the normal 31 s margin but
        # not the doubled 62 s one an unconfident estimate needs.
        steady = self.runs("Pro", [200, 205, 195, 200]) + self.runs("Air", [130, 135, 125, 130])
        scattered = self.runs("Pro", [200, 205, 195, 200]) + self.runs("Air", [10, 400, 130, 20, 350])
        self.assertEqual(placement.decide(HEAVY, [pro, air], steady, NOW)["chosen"], "Air")
        self.assertEqual(placement.decide(HEAVY, [pro, air], scattered, NOW)["chosen"], "Pro")


class ReworkTests(unittest.TestCase):
    def history(self, name, repairs):
        rows = []
        for i, seconds in enumerate(repairs):
            rows += [{"computer": name, "job": f"j{i}", "task": 1, "step": "ai", "attempt": "first", "seconds": 10, "at": i * 10},
                     {"computer": name, "job": f"j{i}", "task": 1, "step": "ai", "attempt": "repair", "seconds": seconds / 2, "at": i * 10 + 1},
                     {"computer": name, "job": f"j{i}", "task": 1, "step": "test", "seconds": seconds / 2, "at": i * 10 + 2}]
        return rows

    def test_expected_repairs_are_added_once_both_the_rate_and_the_repair_time_are_known(self):
        pro = computer("Pro", here=True)
        history = self.history("Pro", [200, 200, 200])
        self.assertEqual(placement.repair_seconds(history, "Pro"), 200)
        self.assertEqual(placement.estimate(pro, HEAVY, history, first_time=0.75)["parts"]["rework"], 50)   # a quarter of 200
        self.assertEqual(placement.estimate(pro, HEAVY, history)["parts"]["rework"], 0)                     # no rate yet
        self.assertEqual(placement.estimate(pro, HEAVY, self.history("Pro", [200, 200]), first_time=0.5)["parts"]["rework"], 0)
