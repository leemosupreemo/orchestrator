"""When an AI that ran out is back, waiting jobs go on at once, the one closest to done first, and the person knows the plan."""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import blockers, comeback, dependencies, project_chat, usage_limits
from orchestrator.scripts import model_router

ROOT = Path(__file__).resolve().parents[1]
ZEN, OPEN = "opencode/nemotron-3.5-lightning-free", "openrouter/z-ai/glm-5.3:free"
NOW = 1_800_000_000.0


def job(title: str, done: int = 0, total: int = 0, *, until: float = NOW + 600, **more) -> dict:
    return {"job_id": title, "title": title, "status": "human-needed", "free_only": True, "allowed_models": [ZEN, OPEN],
            "completed_task_indices": list(range(done)), "plan": {"tasks": [{"title": str(n)} for n in range(total)]},
            "blocker": {"kind": "usage_limit", "key": "usage", "until": until, "title": "AI usage limit reached"}, **more}


def listed(*jobs: dict) -> list[tuple[str, dict]]:
    return [(j["job_id"], j) for j in jobs]


class PlanTests(unittest.TestCase):
    def plan(self, *jobs: dict, checks: dict | None = None) -> dict:
        with mock.patch.object(project_chat, "load_checks", return_value=checks or {}):
            return comeback.plan(listed(*jobs), now=NOW) or {}

    def test_it_says_which_tool_is_back_when_and_which_job_goes_first(self):
        checks = {"limit:openrouter": {"family": "openrouter", "until": NOW + 7200},
                  "limit:opencode-zen": {"family": "opencode-zen", "until": NOW + 600, "estimated": True}}
        found = self.plan(job("Coverage", 0, 3), job("Snake", 2, 2), job("Menu", 1, 2), checks=checks)
        self.assertEqual([(t["name"], t["until"] - NOW, t["estimated"]) for t in found["tools"]], [("OpenCode", 600, True), ("OpenRouter", 7200, False)])
        self.assertEqual((found["until"], found["estimated"]), (NOW + 600, True))
        self.assertEqual([(j["title"], j["next"]) for j in found["jobs"]], [("Snake", "final checks"), ("Menu", "task 2 of 2"), ("Coverage", "task 1 of 3")])

    def test_only_tools_the_waiting_jobs_may_use_are_named(self):
        checks = {"limit:claude": {"family": "claude", "until": NOW + 60}, "limit:openrouter": {"family": "openrouter", "until": NOW + 7200}}
        self.assertEqual([t["name"] for t in self.plan(job("Snake"), checks=checks)["tools"]], ["OpenRouter"])

    def test_without_a_known_tool_the_jobs_own_time_is_an_estimate(self):
        found = self.plan(job("Snake", until=NOW + 300))
        self.assertEqual((found["until"], found["estimated"], found["tools"]), (NOW + 300, True, []))

    def test_only_jobs_stopped_by_a_limit_count(self):
        others = (job("a", status="executing"), job("b", paused_by_user={"at": 1}), job("c", moved_to="Mini"), job("d", blocker={"kind": "license"}))
        self.assertIsNone(comeback.plan(listed(*others), now=NOW))

    def test_the_list_home_reads_carries_it_once(self):
        with mock.patch.object(blockers, "is_cleared", return_value=False), mock.patch.object(project_chat, "load_checks", return_value={}):
            rate = job("Menu", blocker={"kind": "usage_limit", "key": "rate", "until": NOW})
            groups = blockers.groups(Path("/p"), listed(job("Snake"), rate))
            self.assertEqual([len((g.get("comeback") or {}).get("jobs", [])) for g in groups], [2, 0])
            self.assertNotIn("comeback", blockers.groups(Path("/p"), listed(job("x", blocker={"kind": "license", "key": "unity"})))[0])

    def test_whether_a_time_was_stated_or_guessed_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(project_chat, "checks_path", return_value=Path(tmp) / "c.json"):
            self.assertTrue(project_chat.record_out_of_usage(ZEN, "Free usage limit reached.")["estimated"])
            self.assertNotIn("estimated", project_chat.record_out_of_usage(ZEN, "Free usage limit reached. Try again in 20 minutes"))
        self.assertIsNone(usage_limits.stated("429 Too Many Requests", NOW))


class ResumeTests(unittest.TestCase):
    def test_a_limit_is_tried_again_sooner_than_other_blockers_and_slower_each_time(self):
        limit = {"kind": "usage_limit", "auto_resumed_at": NOW}
        waits = [next(m for m in range(1, 61) if blockers.due_for_auto_resume({**limit, "auto_resumes": n}, NOW + m * 60)) for n in range(1, 8)]
        self.assertEqual(waits, [5, 10, 20, 40, 60, 60, 60])
        self.assertFalse(blockers.due_for_auto_resume({"kind": "license", "auto_resumed_at": NOW}, NOW + 3000))

    def test_coming_straight_back_counts_and_real_work_starts_over(self):
        again = job("Snake", blocker=None, last_blocker={"kind": "usage_limit", "key": "usage", "auto_resumed_at": NOW, "auto_resumes": 2})
        blockers.record(again, {"kind": "usage_limit", "key": "usage"}, now=NOW + 60)
        self.assertEqual(again["blocker"]["auto_resumes"], 3)
        blockers.record(again, {"kind": "usage_limit", "key": "usage"}, now=NOW + 3600)
        self.assertEqual(again["blocker"]["auto_resumes"], 1)
        first = job("Menu", blocker=None)
        blockers.record(first, {"kind": "usage_limit", "key": "usage"}, now=NOW)
        self.assertNotIn("auto_resumes", first["blocker"])

    def test_the_job_closest_to_done_goes_first_but_never_holds_the_others_up(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(blockers, "is_cleared", return_value=True), \
                mock.patch.object(dependencies, "collect_dependencies", return_value=[]):
            root, now = Path(tmp), time.time()
            (root / ".orchestrator/jobs").mkdir(parents=True)
            snake, coverage = job("Snake", 1, 1, until=now - 5), job("Coverage", 0, 3, until=now - 5)

            def saved(*jobs):
                for j in jobs:
                    (root / f".orchestrator/jobs/{j['job_id']}.json").write_text(json.dumps(j))
            saved(snake, coverage)
            self.assertEqual(dependencies.can_auto_resume(snake, root), (True, ""))
            self.assertEqual(dependencies.can_auto_resume(coverage, root), (False, "“Snake” goes first"))
            self.assertEqual(dependencies.can_auto_resume(coverage, root, force=True), (True, ""), "a person's choice isn't held back")
            snake["blocker"]["auto_resumed_at"] = now  # it was started
            saved(snake)
            self.assertEqual(dependencies.can_auto_resume(coverage, root), (True, ""))
            stuck, late = job("Snake", 1, 1, until=now - 300), job("Coverage", 0, 3, until=now - 300)
            saved(stuck, late)
            self.assertEqual(dependencies.can_auto_resume(late, root), (True, ""), "Snake couldn't start: its turn is over")

    def test_an_ai_connected_since_brings_back_a_job_whose_models_nobody_chose(self):
        with mock.patch("orchestrator.project_setup.models_ready_here", return_value=[OPEN]), mock.patch.object(project_chat, "load_checks", return_value={}), \
                mock.patch.object(model_router, "local_machine_permitted", return_value=True), \
                mock.patch.object(model_router, "get_prioritized_models", side_effect=lambda **kw: list(kw["allowed_models"] or [])):
            route = lambda **more: model_router.job_has_eligible_route(ROOT, job("Snake", allowed_models=[ZEN], **more))
            self.assertTrue(route(models_automatic=True))
            self.assertFalse(route())


class NewsTests(unittest.TestCase):
    def start(self, blocker: dict) -> list[str]:
        """The titles of the notifications sent when a run of a job stopped by `blocker` starts."""
        sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
        worker_run = importlib.import_module("worker_run")
        stopped = {"job_id": "j1", "title": "Snake", "status": "human-needed", "moved_to": None, "blocker": blocker}
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        with mock.patch.object(worker_run, "ROOT", Path(project.name)), mock.patch.object(worker_run, "read_json", return_value=stopped), \
                mock.patch.object(worker_run, "remove_task_views"), \
                mock.patch.object(worker_run, "write_json"), mock.patch.object(worker_run, "update_issue_status"), mock.patch.object(worker_run, "gh_comment"), \
                mock.patch.object(dependencies, "can_auto_resume", return_value=(True, "")), \
                mock.patch.object(worker_run, "prepare_git_branch", side_effect=RuntimeError("No model could answer. Last error: usage limit reached")), \
                mock.patch.object(worker_run, "send_notifications") as sent:
            try:
                worker_run.execute_job(Path("j1.json"), resume=True)
            except Exception:
                pass
        return [call.args[1] for call in sent.call_args_list]

    def test_the_person_hears_that_work_restarted_and_not_about_every_try(self):
        limit = {"kind": "usage_limit", "key": "usage", "auto_resumed_at": time.time()}
        first = self.start(dict(limit))
        self.assertEqual(first[0], "Back to work: an AI is available again")
        self.assertIn("Job Paused: waiting for an AI", first, "it stopped again, so what was said is put right")
        self.assertEqual(self.start({**limit, "auto_resumes": 2}), [])
        self.assertNotIn("Back to work: an AI is available again", self.start({**limit, "auto_resumed_at": time.time() - 5000}), "a person tapped Resume")


class HomeTests(unittest.TestCase):
    def test_home_says_the_plan_in_two_short_lines(self):
        script = """
const assert = require("node:assert"); globalThis.window = globalThis;
require("ROOT/orchestrator/web/static/html.js"); require("ROOT/orchestrator/web/static/home-status.js");
const now = new Date(2026, 11, 29, 23, 0).getTime(), s = now / 1000, text = (p) => HomeStatus.comebackRow(p, now).replace(/<[^>]+>/g, " ").replace(/\\s+/g, " ").trim();
const snake = {title: "Snake <x>", next: "final checks"}, cover = {title: "Coverage", next: ""};
const zen = {name: "OpenCode", until: s + 1800, estimated: true}, open = {name: "OpenRouter", until: s + 61200, estimated: false};
assert.equal(text({until: zen.until, estimated: true, tools: [zen, open], jobs: [snake, cover]}).replace(/\\u202f/g, " "),
  "Work resumes around 11:30 PM OpenCode is back first, then OpenRouter at Wed 4:00 PM. Starts with Snake &lt;x&gt; (final checks), then Coverage.");
assert.equal(text({until: s - 5, estimated: false, tools: [open], jobs: [cover]}), "Work resumes shortly Waiting for OpenRouter. Carries on with Coverage.");
assert(text({until: zen.until, tools: [], jobs: [snake, cover, cover, cover]}).endsWith("then Coverage and 2 more."));
assert.equal(HomeStatus.comebackRow(null), ""); assert.equal(HomeStatus.comebackRow({jobs: []}), "");
""".replace("ROOT", str(ROOT))
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual((done.returncode, done.stderr), (0, ""))



class SaidToTheMinuteTests(unittest.TestCase):
    def test_a_reset_later_in_this_minute_is_not_tomorrow(self):
        from datetime import datetime

        from orchestrator import usage_limits
        now = datetime(2026, 12, 31, 2, 34, 10).timestamp()
        self.assertEqual(usage_limits.until("limit resets at 2:34 AM", now), now + 50)
        self.assertEqual(usage_limits.until("limit resets at 2:35 AM", now), now + 50)
        self.assertEqual(usage_limits.until("limit resets at 2:33 AM", now), now - 70 + 24 * 3600, "that one is over, so it is tomorrow's")


if __name__ == "__main__":
    unittest.main()
