"""Which computer can do a job (machine_fit), and a job moving to one that can: two computers and a real bare remote."""
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
from orchestrator import account, blockers, build_tools, fleet, job_sync, machine_fit, state_ref, wip_backup  # noqa: E402
from orchestrator.web import server as srv  # noqa: E402

UNITY = "/Applications/Unity/Hub/Editor/6000.1.1f1/Unity.app/Contents/MacOS/Unity"
BUILD = '"${UNITY_PATH:-' + UNITY + '}" -batchmode -projectPath Game -quit'
NEEDS = ["unity:6000.1.1f1", machine_fit.LICENSE]
AI = [{"id": "claude", "kind": "paid", "signed_in": True}]


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Computers(unittest.TestCase):
    """"air" has the editor and no license; "pro" has both. `on(name)` is being that computer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.remote = self.base / "remote.git"
        git(self.base, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.root, self.licensed, self.online = {}, {"pro"}, {"air", "pro"}
        self.unity_says = None
        build_tools._asked_unity.clear()
        for name in ("air", "pro"):
            root = self.root[name] = self.base / name
            git(self.base, "clone", "-q", str(self.remote), str(root))
            git(root, "config", "user.email", "t@example.com")
            git(root, "config", "user.name", "T")
            git(root, "checkout", "-q", "-B", "main")
            (self.base / f"state-{name}").mkdir()
            if name == "air":
                (root / "a.txt").write_text("one\n")
                (root / ".gitignore").write_text(".orchestrator/\n")
                git(root, "add", ".")
                git(root, "commit", "-qm", "first")
                git(root, "push", "-q", "origin", "main")
            else:
                git(root, "fetch", "-q")
                git(root, "reset", "-q", "--hard", "origin/main")
            (root / ".orchestrator" / "jobs").mkdir(parents=True)
            (root / ".orchestrator" / "project.json").write_text(json.dumps({"build_command": BUILD, "test_command": "dotnet test"}))
            state_ref.set_consent(root, True, "jobs")
        machine_fit._problems.clear()
        machine_fit._records.clear()

    @contextlib.contextmanager
    def on(self, name):
        folder = self.base / f"state-{name}"
        license_file = folder / "license.xml"
        if name in self.licensed and not license_file.exists():
            license_file.write_text("x")
            os.utime(license_file, (1000, 1000))
        other = "pro" if name == "air" else "air"
        (folder / "fleet.json").write_text(json.dumps({"at": time.time(), "computers": [
            {"id": f"m-{other}", "name": other, "online": other in self.online, "inventory": {"at": time.time(), "tools": AI}}]}))
        with mock.patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(folder)}), \
                mock.patch.object(account, "load_machine", return_value={"machine_id": f"m-{name}", "name": name}), \
                mock.patch.object(build_tools, "default_which", return_value=True), \
                mock.patch.object(build_tools, "unity_editors", return_value=["6000.1.1f1"]), \
                mock.patch.object(build_tools, "check_toolchain_versions", return_value=[]), \
                mock.patch.object(build_tools, "check_platform_sdks", return_value=[]), \
                mock.patch.object(build_tools, "unity_license_in_env", return_value=False), \
                mock.patch.object(build_tools, "_ask_unity", side_effect=lambda: self.unity_says), \
                mock.patch.object(build_tools, "unity_license_files", side_effect=lambda home=None: [license_file] if license_file.exists() else []):
            yield self.root[name]

    def path(self, name):
        return self.root[name] / ".orchestrator" / "jobs" / "job-1.json"

    def read(self, name):
        return json.loads(self.path(name).read_text())

    def job(self, name="air", **fields):
        job = {"job_id": "job-1", "title": "Denser grass", "type": "feature", "status": "human-needed", "owner_epoch": 1, "updated_at": "2026-12-16T10:00:00",
               "plan": {"summary": "Grass", "tasks": [{"title": "One"}, {"title": "Two"}]}, "completed_task_indices": [0],
               "blocker": {**blockers.unity_license(), "detected_at": time.time()}, **fields}
        self.path(name).write_text(json.dumps(job))
        return job

    def sync(self, name):
        with self.on(name) as root:
            job_sync.sync_project(root, name=name)

    def server(self, running=()):
        starts = []
        sessions = SimpleNamespace(running_job_ids=lambda: set(running),
                                   start=lambda action, title, argv, *a, **k: starts.append(action) or SimpleNamespace())
        fake = SimpleNamespace(sessions=sessions, child_env=dict, audit=mock.Mock(), _state_sync_wake=mock.Mock(), starts=starts)
        fake._start_taken_over = lambda root, now: srv.UIServer._start_taken_over(fake, root, now)
        return fake

    def place(self, name, running=()):
        server = self.server(running)
        with self.on(name) as root, contextlib.redirect_stdout(None):
            started = srv.UIServer.place_jobs(server, root)
        return started, server

    def state(self, name="air"):
        with self.on(name) as root:
            return srv.job_state(self.read(name), root)


class WhichComputerTests(Computers):
    def test_a_unity_build_needs_that_unity_and_a_license_and_a_design_needs_neither(self):
        with self.on("air") as root:
            self.assertEqual(machine_fit.requirements({}, root), ["unity:6000.1.1f1", "dotnet", machine_fit.LICENSE])
            self.assertEqual(machine_fit.requirements({"type": "design"}, root), [])
            with mock.patch.dict(os.environ, {"UNITY_PATH": "/elsewhere/Unity"}):  # kept elsewhere here: still the same need everywhere
                self.assertIn("unity:6000.1.1f1", machine_fit.requirements({}, root))

    def test_what_the_job_was_found_to_need_counts_too(self):
        with self.on("air") as root:
            (root / ".orchestrator" / "project.json").write_text("{}")
            self.assertEqual(machine_fit.requirements({}, root), [])
            wants = {"required_resources": [{"id": "r", "name": "FFmpeg", "kind": "tool", "check": "command:ffmpeg"}]}
            self.assertEqual(machine_fit.requirements(wants, root), ["ffmpeg"])
            self.assertEqual(machine_fit.requirements({"last_blocker": {"kind": "license"}}, root), [machine_fit.LICENSE])  # a script hides Unity

    def test_missing_found_proven_and_refused_licenses_are_told_apart(self):
        with self.on("air") as root:
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "missing")
        with self.on("pro") as root:
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "installed")
            machine_fit.build_passed(root)
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "works")
            machine_fit.learn(machine_fit.LICENSE, False)
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "refused")
            os.utime(self.base / "state-pro" / "license.xml", (time.time() + 5,) * 2)  # activated again
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "installed")

    def test_a_license_file_unity_no_longer_accepts_is_not_a_license(self):
        with self.on("pro") as root:
            machine_fit.build_passed(root)
            self.unity_says = False                      # lapsed since: the file is still there
            build_tools._asked_unity.clear()
            self.assertEqual(machine_fit.facts_here(root)[machine_fit.LICENSE], "missing")
            job = {"job_id": "job-1", "status": "approved"}
            stopped = machine_fit.blocker_here(job, root)    # before any AI, with no other computer to take it
            self.assertEqual(stopped["kind"], "license")
            self.assertIs(blockers.is_cleared({**stopped, "detected_at": 10.0}, root), False)
            self.unity_says = True                       # activated again
            build_tools._asked_unity.clear()
            self.assertIsNone(machine_fit.blocker_here(job, root))
            self.assertIs(blockers.is_cleared({**stopped, "detected_at": 10.0}, root), True)

    def test_a_computer_says_what_it_has_once_and_never_its_account_id(self):
        self.sync("pro")
        head = git(self.remote, "rev-parse", state_ref.REF)
        self.sync("pro")
        self.assertEqual(git(self.remote, "rev-parse", state_ref.REF), head)
        key = hashlib.sha256(b"m-pro").hexdigest()[:16]
        said = git(self.remote, "show", f"{state_ref.REF}:computers/{key}.json")
        self.assertEqual(json.loads(said)["facts"][machine_fit.LICENSE], "installed")
        self.assertNotIn("m-pro", said)
        self.assertNotIn(str(self.base), said)

    def test_each_computer_is_able_unable_offline_or_unknown(self):
        with self.on("air") as root:
            here, pro = machine_fit.computers({}, root)
            self.assertEqual((here["can"], here["why"]), (False, "Doesn't have a Unity license"))
            self.assertEqual((pro["can"], pro["why"]), (False, "Hasn't said what it has for this project"))
        self.sync("pro")
        self.sync("air")
        with self.on("air") as root:
            pro = machine_fit.computers({}, root)[1]
            self.assertEqual((pro["can"], pro["ready"], pro["has"]), (True, True, "Unity 6000.1.1f1 installed · .NET SDK installed · Unity license found"))
            self.assertEqual(machine_fit.computers({"allowed_machines": ["air"]}, root)[1]["why"], "Not one of the computers this job may use")
        self.online.discard("pro")
        with self.on("air") as root:
            pro = machine_fit.computers({}, root)[1]
            self.assertEqual((pro["can"], pro["ready"], pro["why"]), (True, False, "Offline"))

    def test_a_computer_that_can_run_the_job_keeps_it(self):
        self.sync("air")
        with self.on("pro") as root:
            self.assertIsNone(machine_fit.elsewhere({}, root))
            self.assertIsNone(machine_fit.blocker_here({}, root))

    def test_a_refused_license_stops_the_job_only_while_another_computer_can_take_it(self):
        self.licensed.add("air")
        with self.on("air") as root:
            machine_fit.learn(machine_fit.LICENSE, False)
            self.assertIsNone(machine_fit.blocker_here({}, root))   # nobody else: the person may try again
        self.sync("pro")
        self.sync("air")
        with self.on("air") as root:
            self.assertEqual(machine_fit.blocker_here({}, root)["kind"], "license")


class SwitchingTests(Computers):
    def setUp(self):
        super().setUp()
        self.sync("pro")
        self.job()
        self.sync("air")

    def test_the_job_carries_on_at_the_computer_that_can_with_its_work_and_one_owner(self):
        air = self.root["air"]
        git(air, "checkout", "-qb", "ai/grass")
        (air / "done.txt").write_text("task one\n")
        git(air, "add", "done.txt")
        git(air, "commit", "-qm", "task one")
        (air / "a.txt").write_text("half of task two\n")
        self.job(branch="ai/grass", base_branch="main", ai_modified_files=["a.txt", "done.txt"])

        self.assertEqual(self.place("air")[0], [])
        self.assertEqual(self.read("air")["handover"]["to"], "pro")
        shown = self.state()
        self.assertEqual((shown["label"], shown["group"], shown["next"]), ("Switching computers", "working", None))
        self.assertEqual(shown["reason"], "air doesn't have a Unity license. Continuing on pro instead. Completed work is kept.")
        self.sync("air")
        self.sync("pro")
        started, server = self.place("pro")
        self.assertEqual((started, len(server.starts)), (["job-1"], 1))

        job, pro = self.read("pro"), self.root["pro"]
        self.assertEqual(job["completed_task_indices"], [0])
        self.assertEqual((git(pro, "branch", "--show-current"), (pro / "done.txt").read_text(), (pro / "a.txt").read_text()),
                         ("ai/grass", "task one\n", "half of task two\n"))
        self.assertNotIn("handover", job)
        self.assertNotIn("blocker", job)
        self.assertEqual((job["handovers"][0]["from"], job["handovers"][0]["why"]), ("air", "air doesn't have a Unity license."))
        self.assertEqual(self.place("pro")[0], [])      # taken once
        self.sync("pro")
        self.sync("air")
        self.assertEqual(self.read("air")["moved_to"], "pro")
        self.assertEqual(self.place("air")[0], [])

    def test_a_job_waits_for_the_computer_that_has_it_and_moves_when_it_is_back(self):
        self.online.discard("pro")
        self.place("air")
        self.assertNotIn("handover", self.read("air"))
        shown = self.state()
        self.assertEqual((shown["label"], shown["next"]), ("Waiting for computer", None))
        self.assertEqual(shown["reason"], "air doesn't have a Unity license. pro has what it needs but is offline. The job carries on there when it reconnects.")
        self.assertNotIn("steps", shown)                 # never asked for a license another computer has
        self.job(required_resources=[{"id": "r", "name": "Unity license", "kind": "license", "check": "license:unity", "required": True}])
        shown = self.state()
        self.assertEqual((shown["label"], shown["tone"], shown.get("issues"), shown.get("resources")), ("Waiting for computer", "attention", None, None))
        self.online.add("pro")
        self.place("air")
        self.assertEqual(self.read("air")["handover"]["to"], "pro")

    def test_with_no_computer_that_has_it_the_person_is_told_what_to_do(self):
        self.licensed.clear()
        (self.base / "state-pro" / "license.xml").unlink()
        self.sync("pro")
        self.sync("air")
        self.place("air")
        shown = self.state()
        self.assertEqual((shown["label"], shown["blocker_kind"]), ("Unity license required", "license"))
        self.assertIn("Open Unity Hub, sign in, and activate a license under Settings → Licenses.", shown["steps"][0])

    def test_work_that_cannot_leave_this_computer_holds_the_job_and_says_so(self):
        self.job(branch="main", base_branch="main")
        (self.root["air"] / "b.txt").write_text("x")
        git(self.root["air"], "add", "b.txt")
        git(self.root["air"], "commit", "-qm", "only here")
        before = git(self.remote, "rev-parse", "main")
        self.place("air")
        self.assertNotIn("handover", self.read("air"))
        self.assertEqual(git(self.remote, "rev-parse", "main"), before)  # the project's own branch is never pushed to
        shown = self.state()
        self.assertEqual((shown["label"], shown["next"]["action"], shown["next"]["params"]["computer"]), ("Needs another computer", "continue_on", "pro"))
        self.assertIn("aren't on the project's remote yet", shown["reason"])

    def test_a_paused_job_a_running_one_and_another_kind_of_stop_stay(self):
        for fields, running in (({"paused_by_user": {"at": time.time()}}, ()), ({}, ("job-1",)),
                                ({"blocker": {"kind": "sign_in", "scope": "machine", "key": "x"}}, ())):
            with self.subTest(fields=fields, running=running):
                self.job(**fields)
                self.place("air", running)
                self.assertNotIn("handover", self.read("air"))

    def test_a_run_still_going_there_is_waited_for(self):
        self.place("air")
        self.sync("air")
        self.sync("pro")
        with mock.patch.object(srv.controller_lease, "takeover_conflict", return_value={"run_id": "r"}):
            self.assertEqual(self.place("pro")[0], [])
        self.assertFalse(self.path("pro").exists())
        self.assertEqual(self.place("pro")[0], ["job-1"])

    def test_a_computer_that_lost_what_it_had_leaves_the_job_and_it_is_offered_again(self):
        self.place("air")
        self.sync("air")
        self.sync("pro")
        with self.on("pro"):
            machine_fit.learn(machine_fit.LICENSE, False)
        self.assertEqual(self.place("pro")[0], [])
        self.assertFalse(self.path("pro").exists())
        job = self.read("air")
        job["handover"]["at"] -= machine_fit.HANDOVER_WAIT + 1      # nobody took it
        self.path("air").write_text(json.dumps(job))
        self.place("air")
        job = self.read("air")
        self.assertNotIn("handover", job)
        self.assertEqual(list(job["handover_declined"]), [hashlib.sha256(b"m-pro").hexdigest()[:16]])

    def test_interrupted_after_bringing_it_over_it_is_started_at_the_next_round(self):
        self.place("air")
        self.sync("air")
        self.sync("pro")
        with mock.patch.object(srv.UIServer, "_start_taken_over", return_value=[]):
            self.place("pro")
        self.assertIn("handover", self.read("pro"))
        self.assertEqual(self.place("pro")[0], ["job-1"])

    def test_the_moves_of_one_job_are_limited(self):
        self.job(handovers=[{}] * machine_fit.MAX_HANDOVERS)
        self.place("air")
        self.assertNotIn("handover", self.read("air"))


class WorkerTests(Computers):
    """The worker and the scheduler ask the same rule, YOLO or not."""

    def pause(self, name, blocker, **fields):
        import worker_run
        job = self.job(name, **fields)
        job.pop("blocker")
        with self.on(name) as root, mock.patch.object(worker_run, "ROOT", root), mock.patch.object(worker_run, "OUTPUT_DIR", root / ".orchestrator" / "output"), \
                mock.patch.object(worker_run, "update_issue_status"), mock.patch.object(worker_run, "send_notifications") as told, contextlib.redirect_stdout(None):
            gate = worker_run.missing_build_tool_blocker(job)
            worker_run.pause_on_blocker(self.path(name), job, gate or blocker, None)
        return gate, told, self.read(name)

    def test_a_job_is_stopped_before_any_ai_and_offered_without_bothering_the_person(self):
        self.sync("pro")
        self.sync("air")
        for yolo in (False, True):
            gate, told, job = self.pause("air", None, yolo=yolo)
            self.assertEqual((gate["kind"], job["status"], job["handover"]["to"]), ("license", "human-needed", "pro"))
            told.assert_not_called()

    def test_alone_it_pauses_and_tells_the_person(self):
        gate, told, job = self.pause("air", None)
        self.assertEqual(gate["kind"], "license")
        self.assertNotIn("handover", job)
        told.assert_called_once()

    def test_the_scheduler_never_picks_a_computer_that_lacks_it_however_well_it_scores(self):
        import schedule_job
        local, helper = {"name": "air", "execution_mode": "local"}, {"name": "studio", "execution_mode": "ssh", "ssh_target": "studio"}
        facts = {"unity:6000.1.1f1": "installed", "dotnet": "installed", machine_fit.LICENSE: "works"}
        with self.on("air") as root, mock.patch.object(schedule_job, "ROOT", root), mock.patch.object(schedule_job, "probe_machine", return_value={}), \
                mock.patch.object(schedule_job, "choose_model", return_value="m"), mock.patch("model_registry.get_model", return_value=None), \
                mock.patch.object(schedule_job, "score_machine", side_effect=lambda machine, *a, **k: (900 if machine is local else 1, [])), \
                mock.patch("orchestrator.workspace_readiness.remote", return_value={"facts": facts}), contextlib.redirect_stdout(None):
            self.assertIs(schedule_job.choose_machine_and_model({}, {}, [local, helper])[0], helper)
            facts[machine_fit.LICENSE] = "refused"
            with self.assertRaisesRegex(RuntimeError, "Unity license"):
                schedule_job.choose_machine_and_model({}, {}, [local, helper])


class KeepSafeTests(Computers):
    def test_work_is_only_called_safe_once_another_computer_could_get_it(self):
        air = self.root["air"]
        self.assertEqual(wip_backup.keep_safe(air, "job-1", {}), (None, ""))                       # nothing started
        git(air, "checkout", "-qb", "ai/x")
        job = {"branch": "ai/x", "ai_modified_files": ["a.txt"], "status": "human-needed"}
        (air / "a.txt").write_text("changed\n")
        saved, why = wip_backup.keep_safe(air, "job-1", job)
        self.assertEqual((bool(saved["commit"]), why), (True, ""))
        self.assertEqual(git(self.remote, "rev-parse", "ai/x"), git(air, "rev-parse", "ai/x"))
        self.assertEqual(wip_backup.keep_safe(air, "job-1", {**job, "wip_backup": saved}), (None, ""))  # already there
        git(air, "remote", "set-url", "origin", str(self.base / "gone.git"))
        (air / "a.txt").write_text("changed again\n")
        self.assertIn("couldn't be backed up", wip_backup.keep_safe(air, "job-1", {**job, "wip_backup": saved})[1])


if __name__ == "__main__":
    unittest.main()
