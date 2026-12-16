"""The command line other programs use (orchestrator/automation.py): JSON only, exit codes that mean something, no approval assumed."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import automation, cli, run_events
from tests.e2e.harness import DummyProject

FREE = "opencode/nemotron-3-ultra-free"
REQUEST = "Add a long-word bonus: a word with 7 or more letters scores 10 extra points"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / ".orchestrator" / "jobs").mkdir(parents=True)
        env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(self.root / "state"), "ORCHESTRATOR_PROJECT_ROOT": str(self.root)})
        env.start()
        self.addCleanup(env.stop)

    def job(self, **fields):
        path = self.root / ".orchestrator" / "jobs" / "j1.json"
        path.write_text(json.dumps({"job_id": "j1", "title": "Bonus", "type": "feature-plan", **fields}))
        return path

    def call(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch("sys.stdin", io.StringIO(stdin)):
            try:
                code = cli.main([*argv, "--project", str(self.root)])
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class Status(Base):
    def test_a_plan_waiting_for_approval_says_so_and_gives_the_command(self):
        self.job(status="planned", approved=False, plan={"tasks": [{"title": "A"}]})
        code, out, _ = self.call("job", "status", "j1", "--json")
        shown = json.loads(out)
        self.assertEqual((code, shown["finished"], shown["verified"], shown["running"]), (0, False, False, False))
        self.assertEqual(shown["needs"][0]["kind"], "approval")
        self.assertEqual(shown["needs"][0]["command"][:4], ["orchestrator", "script", "--project", str(self.root)])
        self.assertIn(str(self.root / ".orchestrator/jobs/j1.json"), shown["needs"][0]["command"])

    def test_a_question_comes_with_its_own_words(self):
        self.job(status="human-needed", human_clarification_question="Which words count?", clarification_asker="planner", plan={"tasks": []})
        need = json.loads(self.call("job", "status", "j1", "--json")[1])["needs"][0]
        self.assertEqual((need["kind"], need["message"], need["command"][-2:]), ("question", "Which words count?", ["--answer", "ANSWER"]))

    def test_what_is_missing_is_named(self):
        self.job(status="human-needed", last_error="Task 1 can't be built yet.", plan={"tasks": [{"title": "A", "resources": ["RES-1"]}]},
                 required_resources=[{"id": "RES-1", "name": "Word list folder", "why": "The bonus follows it.", "kind": "folder", "required": True}])
        needs = json.loads(self.call("job", "status", "j1", "--json")[1])["needs"]
        self.assertIn({"kind": "reference", "id": "RES-1", "label": "Word list folder", "message": "The bonus follows it.", "resource": "folder"}, needs)

    def test_errors_are_json_too_and_usage_is_its_own_code(self):
        for argv, code, kind in ((("job", "status", "gone"), 1, "error"), (("job", "status", "../x"), 1, "error"),
                                 (("job", "create", "--request", "x", "--yolo"), 2, "usage"), (("job", "create"), 2, "usage"),
                                 (("job", "create", "--request", "x", "--type", "deploy"), 1, "error"),
                                 (("job", "create", "--workflow", "project:gone"), 1, "error")):
            got, out, _ = self.call(*argv, "--json")
            self.assertEqual((got, json.loads(out)["error"]["code"]), (code, kind), argv)

    def test_a_folder_that_is_no_project_is_refused(self):
        os.rename(self.root / ".orchestrator", self.root / "other")
        code, out, _ = self.call("workflows", "--json")
        self.assertEqual(code, 1)
        self.assertIn("orchestrator init", json.loads(out)["error"]["message"])

    def test_the_instructions_that_apply_can_be_read(self):
        (self.root / "AGENTS.md").write_text("Small functions.")
        (self.root / "web").mkdir()
        (self.root / "web" / "AGENTS.md").write_text("Use tokens.")
        shown = json.loads(self.call("instructions", "--file", "web/app.js", "--json")[1])
        self.assertIn("Small functions.", shown["text"])
        self.assertIn("Use tokens.", shown["text"])
        self.assertEqual([p["exists"] for p in shown["personal_files"]], [False, False])
        self.assertNotIn("Use tokens.", json.loads(self.call("instructions", "--json")[1])["text"])


class Creating(Base):
    def test_planning_only_unless_asked_and_a_request_may_come_on_stdin(self):
        seen = {}
        def made(root, params, **kw):
            seen.update(params)
            self.job(status="planned", plan={"tasks": [{"title": "A"}]})
            return "j1"
        with patch.object(automation, "create", made):
            code, out, _ = self.call("job", "create", "--request", "-", "--json", stdin="Fix the crash\nwhen rejoining")
        self.assertEqual((code, json.loads(out)["job"]), (0, "j1"))
        self.assertEqual((seen["summary"], seen["no_dispatch"], seen["yolo"]), ("Fix the crash\nwhen rejoining", True, False))

    def test_a_job_like_an_open_one_is_reported_not_made_twice(self):
        self.job(status="planned", title=REQUEST, plan={"tasks": [{"title": "A"}]})
        with patch("subprocess.Popen") as started:
            code, out, _ = self.call("job", "create", "--request", REQUEST, "--json")
        started.assert_not_called()
        self.assertEqual((code, json.loads(out)["error"]["duplicates"][0]["id"]), (3, "j1"))

    def test_a_long_request_is_kept_whole(self):
        long = "Title\n" + "x" * 30_000
        self.assertEqual(automation._request(long), {"summary": "Title", "spec": long})

    def test_what_the_job_made_itself_say_is_an_event_not_text(self):
        self.assertEqual(run_events.parse(run_events.line("job_created", job_id="j9"))["job_id"], "j9")


class Waiting(Base):
    def follow(self, steps, **kw):
        """`steps`: (seconds from the start, what the job looks like from then on)."""
        now = [0.0]
        def view(root, job_id, full=True):
            return dict([s for at, s in steps if at <= now[0]][-1])
        with patch.object(automation, "view", view):
            return (*automation.wait(self.root, "j1", clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s), **kw), now[0])

    def look(self, running=False, finished=False, group="working", status="executing", verified=False, needs=()):
        return {"job": "j1", "status": status, "running": running, "finished": finished, "state": {"group": group}, "tasks": {}, "branch": None,
                "pull_request": None, "verified": verified, "needs": list(needs)}

    def test_a_gap_between_two_processes_is_not_the_end(self):
        approval = [{"kind": "approval"}]
        seen = []
        ended, shown, at = self.follow([(0, self.look(group="needs_you", status="planned", needs=approval)), (6, self.look(running=True)),
                                        (60, self.look(status="review-needed", group="needs_you", verified=True, needs=approval))], events=seen.append)
        self.assertEqual((ended, shown["verified"]), ("ok", True))
        self.assertGreaterEqual(at, 60 + automation.SETTLE)
        self.assertEqual([e["status"] for e in seen], ["planned", "executing", "review-needed"])

    def test_each_way_to_end_has_its_own_code(self):
        need = [{"kind": "question"}]
        for look, expected in ((self.look(finished=True, group="done", status="completed", verified=True), "ok"),
                               (self.look(finished=True, group="done", status="completed"), "unverified"),
                               (self.look(group="needs_you", status="failed", needs=need), "unverified"),
                               (self.look(group="needs_you", status="human-needed", needs=need), "needs_person")):
            self.assertEqual(self.follow([(0, look)])[0], expected)

    def test_one_waiting_its_turn_or_running_is_waited_for_until_the_timeout(self):
        for look in (self.look(running=True), self.look(needs=[{"kind": "setup"}])):
            ended, _, at = self.follow([(0, look)], timeout=45)
            self.assertEqual(ended, "timeout")
            self.assertGreaterEqual(at, 45)
        self.assertEqual(len(set(automation.EXIT.values())), len(automation.EXIT))


class RealJob(unittest.TestCase):
    """The real planner, builder, checks and reviewer, with a scripted model: from a request on stdin to a verified outcome."""

    def test_another_program_gets_from_a_request_to_the_outcome_without_reading_text(self):
        project = DummyProject([FREE]).create().fake_models("")
        self.addCleanup(project.cleanup)
        (project.root / ".orchestrator" / "workflows.json").write_text(json.dumps({"version": 1, "workflows": [
            {"id": "small", "name": "Small change", "instructions": "Keep the public API as it is.", "updated_at": "2026-12-15T00:00:00Z"}]}))
        planned = project.orchestrator("job", "create", "--request", "-", "--workflow", "project:small", "--type", "feature", "--free", "--json", input=REQUEST)
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr[-3000:])
        shown = json.loads(planned.stdout)
        self.assertEqual(shown["needs"][0]["kind"], "approval", shown)          # made without a person: not approved
        self.assertFalse([c for c in project.llm_calls() if c["role"] == "builder"])
        self.assertEqual(project.job()["workflow"]["name"], "Small change")
        self.assertIn("Keep the public API as it is.", next(c for c in project.llm_calls() if c["role"] == "planner")["prompt"])

        command = shown["needs"][0]["command"]
        for _ in range(3):  # approve, as the caller's person said to
            project.orchestrator(*command[1:])
            waited = project.orchestrator("job", "wait", shown["job"], "--events", "--timeout", "120")
            result = [json.loads(line) for line in waited.stdout.splitlines()][-1]
            if result["verified"] or not result["needs"] or result["needs"][0]["action"] not in ("approve", "schedule", "execute"):
                break
            command = result["needs"][0]["command"]
        self.assertEqual((waited.returncode, result["event"], result["result"], result["verified"]), (0, "result", "ok", True), result)
        self.assertTrue(result["branch"] and result["commit"])


if __name__ == "__main__":
    unittest.main()
