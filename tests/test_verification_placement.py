import unittest

from orchestrator.verification_placement import (
    CheckTiming, MachineOffer, WorkerProbe, choose_placement, helper_blockers,
)


def timing(seconds, samples=3):
    return CheckTiming((seconds,) * samples)


def offer(name, *, setup=0, queue=0, a=60, b=60, samples=3):
    checks = {check: timing(seconds, samples) for check, seconds in (("a", a), ("b", b)) if seconds is not None}
    return MachineOffer(name, checks, timing(setup, samples), queue)


class PlacementTests(unittest.TestCase):
    def test_split_shaves_time_from_local_sequence(self):
        result = choose_placement(("a", "b"), offer("pro"), helpers=(offer("air", setup=5),))
        self.assertEqual(result.assignments, ("pro", "air"))
        self.assertEqual(result.seconds, 65)
        self.assertEqual(result.local_seconds, 120)

    def test_setup_queue_and_uncertainty_can_favor_local(self):
        for helper in (offer("air", setup=130), offer("air", queue=125),
                       offer("air", setup=51), offer("air", samples=2), None):
            with self.subTest(helper=helper):
                result = choose_placement(("a", "b"), offer("pro"), helpers=(helper,) if helper else ())
                self.assertEqual(result.assignments, ("pro", "pro"))

    def test_helper_only_capability_wins_even_without_calibration(self):
        result = choose_placement(("a", "b"), offer("pro", b=None), helpers=(offer("air", a=None, samples=0),))
        self.assertEqual(result.assignments, ("pro", "air"))
        self.assertIsNone(result.seconds)
        self.assertEqual(result.reason, "helper_required")

    def test_reports_missing_calibration_separately_from_a_measured_loss(self):
        unknown = choose_placement(("a", "b"), offer("pro"), helpers=(offer("air", samples=2),))
        slow = choose_placement(("a", "b"), offer("pro"), helpers=(offer("air", setup=130),))
        self.assertEqual(unknown.reason, "insufficient_timing")
        self.assertEqual(slow.reason, "owner_preferred")

    def test_no_runner_does_not_invent_an_assignment(self):
        result = choose_placement(("a", "b"), offer("pro", b=None), helpers=(offer("air", b=None),))
        self.assertIsNone(result.assignments)
        self.assertEqual(result.reason, "no_eligible_placement")

    def test_both_checks_on_helper_pay_setup_once(self):
        result = choose_placement(("a", "b"), offer("pro"), helpers=(offer("air", setup=10, a=5, b=5),))
        self.assertEqual(result.assignments, ("air", "air"))
        self.assertEqual(result.seconds, 20)

    def test_helper_needs_project_authorization_and_toolchain_but_no_models(self):
        machine = {"name": "air", "enabled": True, "execution_mode": "ssh", "verification_helper": True}
        probe = WorkerProbe(protocol=1, repository="repo", disk_free_bytes=1000,
                            toolchains={"b": "dotnet 10"}, candidate_available=True)
        request = {"repository": "repo", "minimum_disk_bytes": 100, "expected_toolchains": {"b": "dotnet 10"}}
        self.assertEqual(helper_blockers(machine, ["air"], probe, **request), ())
        self.assertIn("job_policy", helper_blockers(machine, ["local"], probe, **request))
        self.assertIn("project_policy", helper_blockers({**machine, "verification_helper": False}, None, probe, **request))
        stale = WorkerProbe(protocol=0, repository="other", disk_free_bytes=0,
                            toolchains={}, candidate_available=False)
        self.assertEqual(set(helper_blockers(machine, None, stale, **request)),
                         {"protocol", "repository", "disk", "candidate", "toolchain:b"})
        self.assertEqual(helper_blockers(machine, None, None, **request), ("unreachable",))


class ManyChecksTests(unittest.TestCase):
    """More than two checks, more than one helper."""

    def offer(self, name, seconds, setup=5, checks=("a", "b", "c")):
        from orchestrator.verification_placement import CheckTiming, MachineOffer
        return MachineOffer(name, {c: CheckTiming((seconds,) * 3) for c in checks}, CheckTiming((setup,) * 3))

    def test_three_checks_spread_over_three_computers(self):
        from orchestrator.verification_placement import choose_placement
        placement = choose_placement(("a", "b", "c"), self.offer("local", 60, setup=0), helpers=(self.offer("air", 60), self.offer("mini", 60)))
        self.assertEqual(sorted(placement.assignments), ["air", "local", "mini"])
        self.assertEqual((placement.seconds, placement.local_seconds, placement.reason), (65, 180, "faster_finish"))

    def test_a_check_only_a_helper_can_run_goes_there(self):
        from orchestrator.verification_placement import choose_placement
        placement = choose_placement(("a", "b", "c"), self.offer("local", 60, setup=0, checks=("a", "b")),
                                     helpers=(self.offer("air", 60),))
        self.assertEqual(placement.reason, "helper_required")
        self.assertEqual(placement.assignments[2], "air")

    def test_many_checks_are_assigned_greedily_and_still_beat_the_baseline(self):
        from orchestrator import verification_placement as vp
        checks = tuple(f"c{i}" for i in range(8))
        helpers = tuple(self.offer(n, 60, checks=checks) for n in ("h1", "h2", "h3"))
        placement = vp.choose_placement(checks, self.offer("local", 60, setup=0, checks=checks), helpers=helpers)
        self.assertGreater(4 ** 8, vp.MAX_ARRANGEMENTS)             # too many to compare one by one
        self.assertEqual(placement.reason, "faster_finish")
        self.assertLessEqual(placement.seconds, 2 * 60 + 5)          # eight checks over four computers: two rounds
        self.assertEqual(len(set(placement.assignments)), 4)

    def test_two_helpers_with_one_name_are_refused(self):
        from orchestrator.verification_placement import choose_placement
        with self.assertRaises(ValueError):
            choose_placement(("a",), self.offer("local", 1), helpers=(self.offer("air", 1), self.offer("air", 1)))


class ParallelCheckConfigTests(unittest.TestCase):
    def errors(self, flags):
        from types import SimpleNamespace
        from orchestrator import test_commands
        config = SimpleNamespace(test_commands=[{"name": f"c{i}", "command": f"run {i}", "parallel_verify": flag}
                                                for i, flag in enumerate(flags)],
                                 backend_test_command=None, verification_mode="observe", test_command="main")
        return test_commands.from_config(config)[1]

    def test_two_to_eight_adjacent_checks_may_be_split(self):
        self.assertEqual(self.errors([True, True]), [])
        self.assertEqual(self.errors([False, True, True, True, False]), [])
        self.assertTrue(self.errors([True, False, True]))   # not adjacent
        self.assertTrue(self.errors([True]))                # only one
        self.assertTrue(self.errors([True] * 9))            # more than eight


class CalibrationTests(unittest.TestCase):
    """Timings are recorded automatically, so placement learns from what actually ran."""

    def test_each_run_adds_samples_per_machine_and_check_and_keeps_the_latest_twenty(self):
        import json
        import tempfile
        from pathlib import Path
        from orchestrator import verification
        from orchestrator.test_commands import ExtraTestCommand
        commands = [ExtraTestCommand("a", "run a", parallel_verify=True), ExtraTestCommand("other", "x")]
        digest = verification.command_digest(commands[0])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            for i in range(25):
                verification.calibrate(runtime, "air", commands, [{"name": "a", "status": "passed", "seconds": i},
                                                                   {"name": "other", "status": "passed", "seconds": 1}], [2.5])
            verification.calibrate(runtime, "air", commands, [{"name": "a", "status": "blocked", "seconds": 99}])
            data = json.loads((runtime / "config" / "verification-timings.json").read_text())
        self.assertEqual(data["air"][digest], list(range(5, 25)))      # the newest twenty, blocked run ignored
        self.assertEqual(len(data["air"]["setup"]), 20)
        self.assertNotIn("other", json.dumps(data))                     # only checks that can be split

    def test_a_broken_timings_file_is_replaced_not_fatal(self):
        import tempfile
        from pathlib import Path
        from orchestrator import verification
        from orchestrator.test_commands import ExtraTestCommand
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            (runtime / "config").mkdir()
            (runtime / "config" / "verification-timings.json").write_text("{broken")
            verification.calibrate(runtime, "local", [ExtraTestCommand("a", "x", parallel_verify=True)],
                                   [{"name": "a", "status": "failed", "seconds": 3}])
            self.assertIn('"local"', (runtime / "config" / "verification-timings.json").read_text())
