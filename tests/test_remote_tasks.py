"""Plan tasks run on a helper and come back as checked, applied changes (compute placement milestone 4)."""
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
from orchestrator import remote_tasks, verification_candidate as candidate
from orchestrator.scripts import task_worker
from orchestrator.verification_placement import PROTOCOL_VERSION
from orchestrator.verification_transport import repository_identity

from tests import test_verification_candidate as candidate_tests
from tests.test_verification_candidate import git

FAKE_AI = [sys.executable, "-c",
           "import json, sys, time, pathlib\n"
           "view = pathlib.Path(sys.argv[1]); spec = json.loads(view.read_text())\n"
           "time.sleep(float(spec.get('sleep', 0)))\n"
           "pathlib.Path('feature.txt').write_text(spec['write'])\n"
           "view.with_suffix('.result.json').write_text(json.dumps({'build_ok': True, 'test_ok': True,\n"
           "    'files_touched': ['feature.txt'], 'task_output': {'summary': 'Added the feature', 'secret': 'x' * 5000}}))\n",
           "{view}"]


class HelperTaskWorkerTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp

    def call(self, wire):
        out = subprocess.run([sys.executable, "-m", "orchestrator.scripts.task_worker", str(self.helper)],
                             input=json.dumps(wire), text=True, capture_output=True, check=True, timeout=60,
                             env={**os.environ, "ORCHESTRATOR_REMOTE_TASK_COMMAND": json.dumps(FAKE_AI)})
        return json.loads(out.stdout)

    def wire(self, operation, attempt, **fields):
        return {"protocol": PROTOCOL_VERSION, "repository": repository_identity(self.owner), "operation": operation,
                "attempt": attempt, **fields}

    def wait(self, attempt, until=("finished", "unavailable", "cancelled"), seconds=40):
        deadline = time.time() + seconds
        while time.time() < deadline:
            reply = self.call(self.wire("task-status", attempt))
            if reply["status"] in until:
                return reply
            time.sleep(0.3)
        self.fail(f"attempt {attempt} still {reply}")

    def start(self, attempt, view, snapshot, ref):
        return self.call(self.wire("task-start", attempt, ref=ref, owner_epoch=3, task_view=view,
                                   candidate={"commit": snapshot.commit, "tree": snapshot.tree}))

    def test_a_task_runs_there_and_its_changes_come_back_as_a_commit_on_the_starting_code(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        attempt = "a" * 32
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            first = self.start(attempt, {"write": "built remotely"}, snapshot, ref)
            self.assertIn(first["status"], ("reserved", "running"))
            self.assertEqual(self.start(attempt, {"write": "ignored"}, snapshot, ref)["attempt"], attempt)  # same attempt: no second run
            done = self.wait(attempt)
        self.assertEqual((done["status"], done["build_ok"], done["files_touched"], done["base"]), ("finished", True, ["feature.txt"], self.base))
        self.assertEqual(done["task_output"], {"summary": "Added the feature"})        # trimmed: only the summary travels
        self.assertNotIn("task_view", done)
        self.assertEqual(set(done["timing"]), {"setup", "run", "hand_back"})          # where the helper's time went
        self.assertTrue(all(v >= 0 for v in done["timing"].values()))
        git(self.owner, "fetch", "-q", "origin", done["result_ref"])
        self.assertEqual(git(self.owner, "rev-parse", f"{done['result_commit']}^"), self.base)
        self.assertEqual(git(self.owner, "show", f"{done['result_commit']}:feature.txt"), "built remotely")

    def test_asking_as_the_task_finishes_does_not_lose_its_ending(self):
        attempt = "f" * 32
        task_worker.write(attempt, {"attempt": attempt, "status": "running"})
        read = task_worker.read

        def finishes_right_after(asked):
            record = read(asked)
            with patch.object(task_worker, "read", read):
                task_worker.update(asked, status="finished", result_commit="c0ffee")
            return record

        for ask in (task_worker.status, task_worker.cancel):
            with patch.object(task_worker, "read", side_effect=[finishes_right_after(attempt), read(attempt)]):
                self.assertEqual(ask({"attempt": attempt})["status"], "finished")
            kept = read(attempt) or {}
            self.assertEqual((kept.get("status"), kept.get("result_commit")), ("finished", "c0ffee"))
            task_worker.write(attempt, {"attempt": attempt, "status": "running"})

    def test_a_task_whose_attached_file_is_not_there_is_handed_back(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        view = {"write": "x", "reference_artifacts": [{"path": ".orchestrator/ui/uploads/notes.md", "name": "notes.md"}]}
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            self.start("d" * 32, view, snapshot, ref)
            done = self.wait("d" * 32)
            self.assertEqual(done["status"], "unavailable")
            self.assertIn("notes.md isn't on this computer", done["reason"])
            upload = self.helper / ".orchestrator" / "ui" / "uploads" / "notes.md"
            upload.parent.mkdir(parents=True)
            upload.write_text("spawns")
            self.start("e" * 32, view, snapshot, ref)
            self.assertEqual(self.wait("e" * 32)["status"], "finished")

    def test_a_task_the_owner_stops_asking_about_or_cancels_is_stopped(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            cancelled = "b" * 32
            self.start(cancelled, {"write": "x", "sleep": 30}, snapshot, ref)
            self.wait(cancelled, until=("running",))
            self.assertEqual(self.call(self.wire("task-cancel", cancelled))["status"], "cancelled")
            forgotten = "c" * 32
            self.start(forgotten, {"write": "x", "sleep": 30}, snapshot, ref)
            self.wait(forgotten, until=("running",))
            task_worker.update(forgotten, lease_until=time.time() - 1)   # the owner went quiet
            deadline = time.time() + 20
            while (task_worker.read(forgotten) or {}).get("status") == "running" and time.time() < deadline:
                time.sleep(0.2)
            time.sleep(0.5)  # let the supervisor finish; it must not overwrite the reason
            record = task_worker.read(forgotten)
        self.assertEqual(record["status"], "unavailable")
        self.assertIn("stopped asking", record["reason"])

    def test_a_late_helper_result_after_ownership_moves_is_not_applied(self):
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        before = git(self.owner, "status", "--porcelain")
        epoch, messages, lost = [3], [], []

        def transport(_machine, wire):
            if wire["operation"] == "task-start":
                reply = self.call(wire)
                self.wait(wire["attempt"], until=("running",))
                epoch[0] = 4  # the job moved while this attempt was executing
                return reply
            return self.wait(wire["attempt"])

        with patch.object(remote_tasks, "_call", side_effect=transport), \
             patch.object(remote_tasks, "RemoteLease") as lease:
            lease.return_value.__enter__.return_value.granted = True
            result = remote_tasks.run(self.owner, {"name": "helper"}, {"write": "late result", "sleep": 1},
                                      job_id="j", task_number=2, compute="low", epoch=lambda: epoch[0],
                                      asker="owner", snapshot=snapshot, sleep=lambda _: None, say=messages.append,
                                      lost=lambda reason, _: lost.append(reason))
        self.assertIsNone(result)
        self.assertEqual(lost, ["set_aside"])
        self.assertTrue(any("moved to another computer" in msg for msg in messages), messages)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD"), self.base)
        self.assertEqual(git(self.owner, "status", "--porcelain"), before)

    def test_compound_helper_loss_quota_and_unresolved_review_preserve_checkpoint(self):
        """A helper finishes after a disconnect and takeover; quota and review still govern recovery."""
        from orchestrator import blockers, private_files
        from orchestrator.scripts import job_actions

        (self.owner / "checkpoint.txt").write_text("task one verified\n")
        git(self.owner, "add", "checkpoint.txt")
        git(self.owner, "commit", "-qm", "Checkpoint task one")
        checkpoint = git(self.owner, "rev-parse", "HEAD")
        snapshot = candidate.Candidate(checkpoint, git(self.owner, "rev-parse", "HEAD^{tree}"))
        path = self.root / "job.json"
        finding = {"id": "arch-1", "kind": "technical_deficiency", "summary": "The outcome still needs verification"}
        free_model = "opencode/nemotron-3-ultra-free"
        job = {"job_id": "compound", "title": "Two tasks", "type": "feature-plan", "status": "executing",
               "owner_epoch": 3, "completed_task_indices": [0], "task_commits": {"0": checkpoint},
               "free_only": True, "allowed_models": [free_model], "allowed_machines": ["recovery-machine"],
               "plan": {"tasks": [{"title": "Task one"}, {"title": "Task two"}]},
               "verification": {"status": "concerns", "findings": [finding]}}
        private_files.write_json(path, job)
        calls, messages, lost = [], [], []

        def transport(_machine, wire):
            calls.append(wire["operation"])
            if wire["operation"] == "task-start":
                reply = self.call(wire)
                self.wait(wire["attempt"], until=("running",))
                return reply
            if calls.count("task-status") == 1:
                def take_over(current):
                    current["owner_epoch"] = 4
                    current["status"] = "human-needed"
                    blockers.record(current, {"kind": "usage_limit", "scope": "machine", "key": "usage",
                                              "title": "AI usage limit reached", "detail": "Quota hit"})
                    return current
                private_files.update_json(path, take_over)
                return {"status": "unreachable"}
            return self.wait(wire["attempt"])

        with patch.object(remote_tasks, "_call", side_effect=transport), \
             patch.object(remote_tasks, "RemoteLease") as lease:
            lease.return_value.__enter__.return_value.granted = True
            result = remote_tasks.run(self.owner, {"name": "disconnected"}, {"write": "stale", "sleep": 1},
                                      job_id="compound", task_number=2, compute="low",
                                      epoch=lambda: json.loads(path.read_text())["owner_epoch"], asker="owner",
                                      snapshot=snapshot, sleep=lambda _: None, say=messages.append,
                                      lost=lambda reason, _: lost.append(reason))
        self.assertIsNone(result)
        self.assertEqual((calls.count("task-start"), lost), (1, ["set_aside"]))
        self.assertTrue(any("moved to another computer" in msg for msg in messages), messages)
        self.assertEqual(git(self.owner, "rev-parse", "HEAD"), checkpoint)
        self.assertFalse((self.owner / "feature.txt").exists())

        # An eligible recovery machine cannot bypass the active quota. Once it clears,
        # the existing recovery action sends the unresolved technical finding to planning.
        machines = self.owner / ".orchestrator" / "config" / "machines.json"
        private_files.write_json(machines, {"machines": [{"name": "wrong-machine", "execution_mode": "local"}]})
        with patch.object(job_actions, "ROOT", self.owner), patch.object(job_actions, "run_script", return_value=0) as run, \
             patch.object(job_actions, "_maybe_auto_schedule_yolo", return_value=0), \
             patch("orchestrator.project_setup.models_ready_here", return_value=["claude-opus-4-8"]) as ready, \
             patch("orchestrator.project_chat.load_checks", return_value={}), \
             patch("orchestrator.project_chat.out_of_usage", return_value=False), \
             patch.object(blockers, "is_cleared", return_value=False):
            self.assertEqual(job_actions.confirm_prerequisite(path), 0)
            run.assert_not_called()
            with patch.object(blockers, "is_cleared", return_value=True):
                self.assertEqual(job_actions.confirm_prerequisite(path), 0)  # wrong computer
                run.assert_not_called()
                private_files.write_json(machines, {"machines": [{"name": "recovery-machine", "execution_mode": "local"}]})
                self.assertEqual(job_actions.confirm_prerequisite(path), 0)  # only a disallowed model is ready
                run.assert_not_called()
                ready.return_value = [free_model]
                self.assertEqual(job_actions.confirm_prerequisite(path), 0)
            self.assertEqual(run.call_args.args[0], "new_job.py")
            self.assertIn("The outcome still needs verification", " ".join(run.call_args.args[1]))

        saved = json.loads(path.read_text())
        self.assertEqual(saved["completed_task_indices"], [0])
        self.assertEqual(saved["task_commits"]["0"], checkpoint)
        self.assertEqual(saved["verification"]["findings"], [finding])
        self.assertEqual((saved["allowed_models"], saved["allowed_machines"]), ([free_model], ["recovery-machine"]))
        self.assertNotEqual(saved["status"], "completed")
        self.assertEqual(git(self.owner, "show", f"{checkpoint}:checkpoint.txt"), "task one verified")

    def test_another_project_or_version_is_refused(self):
        wrong = {**self.wire("task-start", "d" * 32), "repository": "0" * 64}
        self.assertEqual(self.call(wrong)["reason"], "Not the same project here.")
        old = {**self.wire("task-status", "d" * 32), "protocol": 0}
        self.assertIn("version", self.call(old)["reason"])
        self.assertEqual(self.call({**self.wire("task-status", "../x")})["reason"], "Malformed task attempt.")


class AcceptanceTests(unittest.TestCase):
    OK = {"status": "finished", "attempt": "a" * 32, "base": "b" * 40, "files_touched": ["f"], "result_commit": "c" * 40}

    def test_only_this_attempt_on_this_code_for_a_job_still_here_is_accepted(self):
        self.assertEqual(remote_tasks.accepted(self.OK, "a" * 32, "b" * 40, 3, 3), "")
        self.assertIn("another attempt", remote_tasks.accepted(self.OK, "z" * 32, "b" * 40, 3, 3))
        self.assertIn("different code", remote_tasks.accepted(self.OK, "a" * 32, "e" * 40, 3, 3))
        self.assertIn("moved to another computer", remote_tasks.accepted(self.OK, "a" * 32, "b" * 40, 3, 4))
        self.assertIn("no commit", remote_tasks.accepted({**self.OK, "result_commit": None}, "a" * 32, "b" * 40, 3, 3))
        self.assertIn("unavailable", remote_tasks.accepted({**self.OK, "status": "unavailable"}, "a" * 32, "b" * 40, 3, 3))


class HelperChoiceTests(unittest.TestCase):
    AIR = {"name": "Mac", "execution_mode": "ssh", "enabled": True, "task_helper": True}
    JOB = {"placement": {"decisions": [{"task": 1, "chosen": "Mac"}, {"task": 2, "chosen": "Pro"}]}}

    def test_a_task_goes_to_a_helper_only_in_act_mode_when_chosen_and_opted_in(self):
        self.assertEqual(remote_tasks.helper_for(self.JOB, 1, [self.AIR], "Pro"), self.AIR)
        self.assertIsNone(remote_tasks.helper_for(self.JOB, 2, [self.AIR], "Pro"))              # chosen here
        self.assertIsNone(remote_tasks.helper_for(self.JOB, 1, [{**self.AIR, "task_helper": False}], "Pro"))
        self.assertIsNone(remote_tasks.helper_for({**self.JOB, "allowed_machines": ["local"]}, 1, [self.AIR], "Pro"))


class ApplyTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp

    def helper_commit(self, text, parent=None):
        """What a helper's task worker leaves: a commit on the starting code, pushed to a result ref."""
        git(self.helper, "fetch", "-q", "origin")
        git(self.helper, "checkout", "-q", "--detach", parent or self.base)
        (self.helper / "feature.txt").write_text(text)
        git(self.helper, "add", "feature.txt")
        git(self.helper, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "remote")
        commit = git(self.helper, "rev-parse", "HEAD")
        ref = f"{candidate.RESULT_PREFIX}{int(time.time())}-{'a' * 32}"
        git(self.helper, "push", "-q", "origin", f"{commit}:{ref}")
        return ref, commit

    def test_the_helpers_changes_are_applied_here_as_a_patch(self):
        ref, commit = self.helper_commit("from the helper")
        self.assertEqual(remote_tasks.apply_result(self.owner, self.base, ref, commit), ["feature.txt"])
        self.assertEqual((self.owner / "feature.txt").read_text(), "from the helper")
        self.assertEqual(git(self.owner, "rev-parse", "HEAD"), self.base)        # applied, not committed: the job commits it

    def test_a_result_not_built_on_the_starting_code_or_that_clashes_is_refused_untouched(self):
        ref, commit = self.helper_commit("x")
        with self.assertRaises(RuntimeError):
            remote_tasks.apply_result(self.owner, "1" * 40, ref, commit)
        (self.owner / "feature.txt").write_text("this computer's own change")    # the patch can't apply on top of this
        with self.assertRaises(subprocess.CalledProcessError):
            remote_tasks.apply_result(self.owner, self.base, ref, commit)
        self.assertEqual((self.owner / "feature.txt").read_text(), "this computer's own change")


class RunTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp
    MACHINE = {"name": "Mac", "execution_mode": "ssh", "enabled": True, "task_helper": True}

    class Lease:
        granted, reason = True, ""

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

    def run_task(self, replies, epoch=lambda: 3, lease=None):
        calls, said = [], []
        self.lost = []

        def call(machine, wire, timeout=60):
            calls.append(wire["operation"])
            reply = replies(wire)
            return reply
        with patch.object(remote_tasks, "_call", side_effect=call), \
             patch.object(remote_tasks, "RemoteLease", lease or self.Lease):
            result = remote_tasks.run(self.owner, self.MACHINE, {"write": "x"}, job_id="j", task_number=1, compute="medium",
                                      epoch=epoch, asker="Pro", sleep=lambda s: None, say=said.append,
                                      lost=lambda reason, seconds: self.lost.append((reason, seconds)))
        return result, calls, said

    def test_a_finished_task_is_applied_and_its_result_ref_deleted(self):
        apply = ApplyTests.helper_commit

        def replies(wire):
            if wire["operation"] == "task-start":
                self.attempt, self.started = wire["attempt"], wire
                return {"status": "reserved"}
            ref, commit = apply(self, "built on the helper", parent=self.started["candidate"]["commit"])
            return {"status": "finished", "attempt": self.attempt, "base": self.started["candidate"]["commit"],
                    "build_ok": True, "test_ok": True, "files_touched": ["feature.txt"], "result_ref": ref, "result_commit": commit,
                    "task_output": {"summary": "done"}}
        result, calls, said = self.run_task(replies)
        self.assertEqual((result["files"], result["machine"], result["build_ok"]), (["feature.txt"], "Mac", True))
        self.assertEqual((self.owner / "feature.txt").read_text(), "built on the helper")
        self.assertEqual(calls, ["task-start", "task-status"])
        self.assertEqual(self.lost, [])
        self.assertGreaterEqual(result["seconds"], 0)
        self.assertEqual(git(self.owner, "ls-remote", "origin", candidate.RESULT_PREFIX + "*"), "")
        self.assertEqual(git(self.owner, "ls-remote", "origin", candidate.REF_PREFIX + "*"), "")

    def test_a_refused_lease_or_a_job_that_moved_runs_the_task_here(self):
        class Refused(self.Lease):
            granted, reason = False, "Memory is nearly full on this computer."
        result, calls, said = self.run_task(lambda wire: {"status": "reserved"}, lease=Refused)
        self.assertIsNone(result)
        self.assertEqual(calls, [])
        self.assertIn("can't take it now (Memory is nearly full", said[-1])
        self.assertEqual(self.lost, [])                                  # nothing started, nothing lost

        def finished(wire):
            if wire["operation"] == "task-start":
                self.attempt, self.base_sent = wire["attempt"], wire["candidate"]["commit"]
                return {"status": "reserved"}
            return {"status": "finished", "attempt": self.attempt, "base": self.base_sent, "files_touched": []}
        epochs = iter([3, 4])
        result, _, said = self.run_task(finished, epoch=lambda: next(epochs))
        self.assertIsNone(result)
        self.assertIn("moved to another computer", said[-1])
        self.assertEqual([reason for reason, _ in self.lost], ["set_aside"])

    def test_a_task_that_never_finishes_is_cancelled_and_runs_here(self):
        with patch.object(remote_tasks, "DEFAULT_TIMEOUT", 0), patch("time.monotonic", side_effect=[0, 0] + [10_000] * 8):
            result, calls, said = self.run_task(lambda wire: {"status": "running"})
        self.assertIsNone(result)
        self.assertEqual(calls[-1], "task-cancel")
        self.assertIn("didn't finish in time", said[-1])
        self.assertEqual(self.lost, [("timed_out", 10_000)])

    def test_a_result_that_wont_apply_is_an_integration_failure_and_runs_here(self):
        def replies(wire):
            if wire["operation"] == "task-start":
                self.attempt, self.base_sent = wire["attempt"], wire["candidate"]["commit"]
                return {"status": "reserved"}
            return {"status": "finished", "attempt": self.attempt, "base": self.base_sent, "build_ok": True, "test_ok": True,
                    "files_touched": ["x"], "result_ref": "refs/orchestrator/results/missing", "result_commit": "0" * 40,
                    "timing": {"setup": 1, "run": 2, "hand_back": 3}}
        result, _, said = self.run_task(replies)
        self.assertIsNone(result)
        self.assertIn("couldn't be applied here", said[-1])
        self.assertEqual([reason for reason, _ in self.lost], ["not_applied"])

    def test_the_helpers_timing_comes_back_with_the_result(self):
        apply = ApplyTests.helper_commit

        def replies(wire):
            if wire["operation"] == "task-start":
                self.attempt, self.started = wire["attempt"], wire
                return {"status": "reserved"}
            ref, commit = apply(self, "built", parent=self.started["candidate"]["commit"])
            return {"status": "finished", "attempt": self.attempt, "base": self.started["candidate"]["commit"],
                    "build_ok": True, "test_ok": True, "result_ref": ref, "result_commit": commit,
                    "timing": {"setup": 4, "run": 50.5, "hand_back": 2, "secret": "x", "bad": "y"}}
        result, _, _ = self.run_task(replies)
        self.assertEqual(result["timing"], {"setup": 4.0, "run": 50.5, "hand_back": 2.0})   # only known, numeric parts


if __name__ == "__main__":
    unittest.main()


class TaskPolicyTests(unittest.TestCase):
    def test_tasks_need_task_helpers_and_checks_need_verification_helpers(self):
        from orchestrator.verification_transport import helper_policy_blocker, task_policy_blocker
        task_only = {"name": "Mac", "execution_mode": "ssh", "enabled": True, "task_helper": True}
        check_only = {"name": "Mac", "execution_mode": "ssh", "enabled": True, "verification_helper": True}
        self.assertIsNone(task_policy_blocker(task_only, None))
        self.assertEqual(task_policy_blocker(check_only, None), "project_policy")
        self.assertEqual(helper_policy_blocker(task_only, None), "project_policy")
        self.assertEqual(task_policy_blocker(task_only, ["local"]), "job_policy")


class HelperCleanupTests(unittest.TestCase):
    setUp = candidate_tests.CandidateTests.setUp

    def test_the_task_files_go_when_the_task_ends(self):
        worker = HelperTaskWorkerTests("run")
        worker.root, worker.owner, worker.helper, worker.base = self.root, self.owner, self.helper, self.base
        snapshot = candidate.Candidate(self.base, git(self.owner, "rev-parse", "HEAD^{tree}"))
        with candidate.publish(self.owner, "origin", snapshot) as ref:
            worker.start("e" * 32, {"write": "x"}, snapshot, ref)
            self.assertEqual(worker.wait("e" * 32)["status"], "finished")
        remote_views = self.helper / ".orchestrator" / "jobs" / "remote"
        self.assertEqual(sorted(p.name for p in remote_views.glob("*")) if remote_views.exists() else [], [])

    def test_finished_attempts_are_forgotten_after_a_week_but_running_ones_never(self):
        task_worker.write("1" * 32, {"status": "finished"})
        task_worker.write("2" * 32, {"status": "running"})
        task_worker.write("3" * 32, {"status": "finished"})
        week_ago = time.time() - 8 * 86400
        for attempt in ("1" * 32, "2" * 32):
            os.utime(task_worker._path(attempt), (week_ago, week_ago))
        self.assertEqual(task_worker.prune(), 1)
        self.assertIsNone(task_worker.read("1" * 32))
        self.assertIsNotNone(task_worker.read("2" * 32))   # still running: kept however old
        self.assertIsNotNone(task_worker.read("3" * 32))   # finished recently: kept
