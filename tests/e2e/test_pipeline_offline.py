"""A real project, end to end, offline.

Runs the real scripts (planner, verifier, builder, test runner, reviewer, scheduler, git, product documents) against a throwaway
project, with a scripted `opencode` CLI standing in for the free model and a fake `gh`. It runs in the normal suite: no network,
no credentials, about a minute. `test_live_free_models.py` is the same journey against real free models.
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.e2e.harness import DummyProject  # noqa: E402

FREE = "opencode/nemotron-3-ultra-free"
SECOND = "opencode/nemotron-3.5-super-vl-free"
SUMMARY = "Add a long-word bonus: a word with 7 or more letters scores 10 extra points"


def project_calls(project: DummyProject, role: str):
    return [c for c in project.llm_calls() if c["role"] == role]


def plan_job(project: DummyProject, kind: str = "feature", summary: str = SUMMARY):
    return project.orchestrator("script", "new_job.py", kind, "--summary", summary, "--branch-mode", "new", "--no-dispatch", "--planner", FREE,
                                "--builder", FREE, "--reviewer", FREE, "--allowed-models", FREE, "--allowed-machines", "local")


def action(project: DummyProject, name: str, *args: str):
    return project.orchestrator("script", "job_actions.py", name, str(project.jobs()[-1]), *args)


class LeftForLaterTests(unittest.TestCase):
    def test_planning_a_left_for_later_job_replaces_it(self):
        project = DummyProject([FREE]).create().fake_models("")
        self.addCleanup(project.cleanup)
        self.assertEqual(plan_job(project).returncode, 0)
        waiting = project.jobs()[-1].with_name("20000101-000000-slice-later.json")
        waiting.write_text(json.dumps({"job_id": waiting.stem, "type": "epic", "status": "backlog", "title": "Later",
                                       "deferred_from": "first"}), encoding="utf-8")
        result = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--replaces", waiting.stem,
                                      "--branch-mode", "new", "--no-dispatch", "--planner", FREE, "--builder", FREE,
                                      "--reviewer", FREE, "--allowed-models", FREE, "--allowed-machines", "local")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(waiting.exists())
        planned = [json.loads(p.read_text(encoding="utf-8")) for p in project.jobs()]
        self.assertEqual([(j["replaces"], j["deferred_from"]) for j in planned if j.get("replaces")], [(waiting.stem, "first")])


class BriefRevisionTests(unittest.TestCase):
    def test_saved_brief_reaches_planner_and_requires_fresh_approval(self):
        project = DummyProject([FREE]).create().fake_models("")
        self.addCleanup(project.cleanup)
        result = plan_job(project)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        path = project.jobs()[-1]
        original = project.job() | {"approved": True}
        path.write_text(json.dumps(original), encoding="utf-8")
        brief = path.with_suffix(".md")
        brief.write_text("# Revised brief\n\nUse the updated boundary case at seven letters.\n", encoding="utf-8")
        result = action(project, "revise", "--brief-file", str(brief))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        prompt = project_calls(project, "planner")[-1]["prompt"]
        self.assertIn("Use the updated boundary case at seven letters.", prompt)
        self.assertEqual(project.job()["status"], "planned")
        self.assertFalse(project.job()["approved"])
        self.assertFalse(project_calls(project, "builder"))


class OfflinePipelineTests(unittest.TestCase):
    """One project, one run through every stage; the tests below look at different parts of what happened."""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create().fake_models("prose_first,concerns_once")
        cls.steps = {}
        p = cls.project
        cls.steps["plan"] = plan_job(p)
        cls.after_plan = p.job()
        cls.steps["accept"] = action(p, "approve")  # the architect raised concerns once; accept its suggestions
        cls.after_accept = p.job()
        cls.steps["approve"] = action(p, "approve")  # approve the plan: schedules and runs build, tests and review
        cls.after_run = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def calls(self, role):
        return [c for c in self.project.llm_calls() if c["role"] == role]

    def explain(self):
        return "\n".join(f"$ {k} (exit {v.returncode})\n{re.sub(chr(27) + r'\[[0-9;?]*[a-zA-Z]', '', v.stdout)[-1500:]}\n{v.stderr[-800:]}" for k, v in self.steps.items())

    # ---- planning
    def test_planning_works_even_when_the_model_first_answers_in_prose(self):
        self.assertEqual(self.steps["plan"].returncode, 0, self.explain())
        self.assertGreaterEqual(len(self.calls("planner")), 2, "the orchestrator did not ask the model to restate its answer as JSON")
        self.assertIn("FORMAT CORRECTION", self.calls("planner")[1]["prompt"])
        self.assertTrue(self.after_plan["plan"]["tasks"])

    def test_the_plan_comes_with_test_cases_and_a_first_slice_that_runs_end_to_end(self):
        plan = self.after_plan["plan"]
        self.assertTrue(plan["test_cases"])
        self.assertFalse(plan.get("test_case_problems"))
        self.assertFalse(plan.get("slice_warnings"))
        self.assertTrue(plan["tasks"][0]["acceptance_criteria"])

    def test_accepting_the_architects_suggestions_replans_and_verifies_once_more(self):
        self.assertEqual(self.after_plan["status"], "human-needed")
        self.assertEqual(self.after_plan["verification"]["status"], "concerns")
        # oversight slice 1: the revision is verified again, once (never unchecked, never an endless loop)
        self.assertEqual(len(self.calls("verifier")), 2, "the revised plan must be verified once more")
        self.assertEqual((self.after_accept["verification"]["status"], self.after_accept["verification"]["round"]), ("approved", 2))
        self.assertEqual(self.after_accept["status"], "planned", self.explain())
        self.assertEqual(self.after_accept["clarification_history"] if "clarification_history" in self.after_accept else [], [])

    # ---- the models
    def test_only_the_allowed_free_model_is_ever_called_and_the_job_keeps_that_through_a_replan(self):
        self.assertTrue(self.project.llm_calls())
        self.assertEqual({c["model"] for c in self.project.llm_calls()}, {FREE})
        for stage in (self.after_plan, self.after_accept, self.after_run):
            self.assertEqual(stage["allowed_models"], [FREE])
            self.assertEqual((stage["planner"], stage["builder"], stage["reviewer"]), (FREE, FREE, FREE))

    # ---- the product documents reach every role
    def test_every_role_is_handed_the_product_documents_in_its_own_form(self):
        for role in ("planner", "verifier", "builder", "reviewer"):
            calls = self.calls(role)
            self.assertTrue(calls, f"{role} never ran\n{self.explain()}")
            self.assertIn("Product context", calls[0]["prompt"], role)
            self.assertIn("No network play", calls[0]["prompt"], f"{role} was not told the non-goals")
        self.assertLess(len(self.calls("builder")[0]["prompt"].split("Product context")[1].split("Brief:")[0]), 6000)

    # ---- reuse
    def test_the_builder_is_told_what_the_project_already_has_and_the_job_records_it(self):
        prompt = self.calls("builder")[0]["prompt"]
        self.assertIn("### EXISTING CODE TO REUSE", prompt, self.explain())
        self.assertIn("wordgame/scoring.py", prompt)
        self.assertLess(prompt.index("### EXISTING CODE TO REUSE"), prompt.index("Brief:"))
        self.assertIn("score", {s["name"] for s in self.after_run["reuse_suggested"]})

    # ---- build, test, review
    def test_the_job_is_built_tested_and_reviewed_onto_a_branch(self):
        self.assertEqual(self.steps["approve"].returncode, 0, self.explain())
        job = self.after_run
        self.assertTrue(job["branch"].startswith("ai/issue-"), job["branch"])
        self.assertEqual(job["status"], "review-needed", self.explain())
        self.assertEqual(job["actual_builder_used"], FREE)
        self.assertIn(("INTENT", "pass"), [(c["check"], c["status"]) for c in job["review_outcome"]["completion_checks"]])
        outcomes = job["model_outcomes"]
        self.assertIn(("builder", "build_checks_passed"), {(e["role"], e["result"]) for e in outcomes})
        self.assertIn(("reviewer", "review_generated"), {(e["role"], e["result"]) for e in outcomes})
        self.assertTrue(all(e["actual_model"] == FREE for e in outcomes))
        self.assertNotEqual(self.project.git("rev-parse", "main"), self.project.git("rev-parse", job["branch"]), "nothing was committed")
        self.assertEqual(self.project.git("log", "--oneline", "main").count("\n"), 0, "main was changed")

    def test_the_change_is_real_and_the_projects_own_tests_pass_on_the_branch(self):
        self.project.git("checkout", "-q", self.after_run["branch"])
        try:
            res = self.project.run_tests()
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Ran 6 tests", res.stderr)  # the three existing tests plus the three written first
        finally:
            self.project.git("checkout", "-q", "main")

    def test_the_quality_gate_judged_the_committed_change_against_its_starting_commit(self):
        gate = self.after_run.get("quality_gate")
        self.assertIsInstance(gate, dict, self.explain())
        self.assertEqual(gate["head"], self.project.git("rev-parse", self.after_run["branch"]))
        self.assertEqual(gate["base"], self.project.git("rev-parse", "main"))
        self.assertIn(gate["result"], ("passed", "advisory"), gate)
        self.assertEqual(gate["dimensions"]["complexity"]["status"], "checked")

    def test_the_diff_is_only_what_the_task_called_for(self):
        changed = set(self.project.git("diff", "--name-only", f"main...{self.after_run['branch']}").splitlines())
        self.assertEqual({c for c in changed if not c.startswith(".orchestrator/")}, {"wordgame/scoring.py", "tests/test_scoring.py"})

    def test_a_draft_pull_request_is_opened_and_the_review_is_recorded(self):
        prs = self.project.gh()["prs"]
        self.assertEqual(len(prs), 1, self.explain())
        pr = next(iter(prs.values()))
        self.assertTrue(pr["isDraft"])
        self.assertEqual(pr["headRefName"], self.after_run["branch"])
        self.assertEqual(self.project.gh()["unsupported"], [], "the orchestrator used a gh command the fake does not know")
        self.assertTrue(self.calls("reviewer"))

    def test_the_reviewer_is_told_what_the_plan_promised(self):
        prompt = self.calls("reviewer")[0]["prompt"]
        self.assertIn("score('abcdefg') includes 10 extra points", prompt)

    def test_model_attempts_and_shadow_comparisons_are_written_during_the_job(self):
        log = self.project.root / ".orchestrator" / "logs" / "model-attempts.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        accepted = {row["call_id"]: row for row in rows if row.get("result") == "response_accepted"}
        comparisons = [row for row in rows if row["kind"] == "shadow"]
        self.assertTrue({"planner", "verifier", "builder", "reviewer"} <= {row["role"] for row in comparisons})
        for row in comparisons:
            self.assertEqual(row["actual_model"], accepted[row["call_id"]]["model"])
            self.assertEqual(row["actual_model"], FREE)


class PlainGitPipelineTests(unittest.TestCase):
    """The same journey without GitHub (code_host "git"): no issue, no pull request, the branch pushed to a plain git
    remote, reviewed from its own diff, then merged on this computer. The fake gh records any call; none may happen."""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create(code_host="git").fake_models("prose_first,concerns_once")
        p = cls.project
        cls.steps = {"plan": plan_job(p)}
        cls.steps["accept"] = action(p, "approve")
        cls.steps["approve"] = action(p, "approve")
        cls.after_run = p.job()
        cls.main_before_merge = p.git("rev-parse", "main")
        cls.steps["merge"] = p.orchestrator("script", "job_actions.py", "merge", str(p.jobs()[-1]), input="\n")

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join(f"$ {k} (exit {v.returncode})\n{re.sub(chr(27) + r'\[[0-9;?]*[a-zA-Z]', '', v.stdout)[-1500:]}\n{v.stderr[-800:]}" for k, v in self.steps.items())

    def test_github_is_never_called(self):
        self.assertEqual(self.project.gh()["calls"], [], self.explain())

    def test_the_job_runs_on_its_own_branch_without_an_issue(self):
        job = self.after_run
        self.assertEqual(job["status"], "review-needed", self.explain())
        self.assertIsNone(job.get("issue_number"))
        self.assertEqual(job["code_host"], "git")
        self.assertRegex(job["branch"], r"^ai/job-[0-9a-f]{6}-")
        self.assertIn(job["job_ref"], job["job_id"])

    def test_the_branch_is_pushed_to_the_remote(self):
        pushed = self.project.git("ls-remote", "--heads", "origin", self.after_run["branch"])
        self.assertIn(self.after_run["branch"], pushed, self.explain())

    def test_the_reviewer_reads_the_branch_diff(self):
        prompt = [c for c in self.project.llm_calls() if c["role"] == "reviewer"][0]["prompt"]
        self.assertIn(f"Branch {self.after_run['branch']} against main", prompt)
        self.assertIn("wordgame/scoring.py", prompt)

    def test_merge_and_complete_merges_on_this_computer_without_pushing_main(self):
        self.assertEqual(self.steps["merge"].returncode, 0, self.explain())
        p = self.project
        self.assertNotEqual(p.git("rev-parse", "main"), self.main_before_merge)
        self.assertIn(self.after_run["branch"], p.git("log", "-1", "--format=%s", "main"))
        self.assertEqual(p.git("rev-parse", "origin/main"), self.main_before_merge, "main must not be pushed for you")
        self.assertEqual(p.jobs(), [], "the job should be archived")


class PlanAnEpicTests(unittest.TestCase):
    """An approved epic waits as a job marked Epic. Planning it (new_job.py --epic, what "Make a plan" runs) makes the real
    feature job, which takes the waiting one's place and keeps the epic's Jira link."""

    @classmethod
    def setUpClass(cls):
        from orchestrator import epics
        cls.epics = epics
        cls.project = DummyProject([FREE]).create(code_host="git").fake_models("prose_first")
        cls.runtime = cls.project.root / ".orchestrator"
        epics.add_suggestions(cls.runtime, {"technique": "list", "features": [
            {"name": "Long-word bonus", "summary": "Reward long words", "requirements": ["A 7-letter word scores 10 extra"], "stories": [],
             "slice": "", "paths": ["wordgame/"], "depends_on": [], "serves": "", "layer": 0}]})
        epic = epics.load(cls.runtime)["epics"][0]
        epics.approve(cls.runtime, [epic["id"]])
        epics.link_jira(cls.runtime, epic["id"], "WORD-3", "https://team.atlassian.net/browse/WORD-3")
        cls.epic = epics.get(cls.runtime, epic["id"])
        cls.waiting = cls.epic["job"]
        cls.step = cls.project.orchestrator(
            "script", "new_job.py", "feature", "--summary", "Long-word bonus: Reward long words", "--branch-mode", "new", "--no-dispatch",
            "--feature", cls.epic["feature"], "--epic", cls.epic["id"], "--planner", FREE, "--builder", FREE, "--reviewer", FREE,
            "--allowed-models", FREE, "--allowed-machines", "local")

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_the_waiting_job_is_replaced_by_the_planned_one_marked_as_the_epics(self):
        self.assertEqual(self.step.returncode, 0, self.step.stdout[-1500:] + self.step.stderr[-800:])
        files = [p.stem for p in self.project.jobs()]
        self.assertNotIn(self.waiting, files)  # the waiting job is gone
        self.assertEqual(len(files), 1, files)
        job = json.loads(self.project.jobs()[0].read_text())
        self.assertEqual((job["epic"], job["feature"]), (self.epic["id"], self.epic["feature"]))
        self.assertEqual(self.epics.get(self.runtime, self.epic["id"])["job"], job["job_id"])
        self.assertNotEqual(job["status"], "backlog")

    def test_the_planned_job_stays_linked_to_the_jira_epic(self):
        job = json.loads(self.project.jobs()[0].read_text())
        self.assertEqual([l["ref"] for l in job.get("external_links") or []], ["WORD-3"])


class FreestyleTests(unittest.TestCase):
    """A freestyle request (no job type chosen) is planned as a feature, and the planner may ask: a question, a follow-up
    once that's answered, then the plan. Each re-plan is shown every question and answer so far."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = DummyProject([FREE]).create().fake_models("asks_twice")
        cls.steps = {"plan": p.orchestrator("script", "new_job.py", "feature", "--freestyle", "--summary", "make long words worth more",
                                            "--branch-mode", "new", "--no-dispatch", "--planner", FREE, "--builder", FREE, "--reviewer", FREE,
                                            "--allowed-models", FREE, "--allowed-machines", "local")}
        cls.first = p.job()
        cls.steps["answer1"] = action(p, "answer", "--answer", "Seven letters or more, 10 points")
        cls.second = p.job()
        cls.steps["answer2"] = action(p, "answer", "--answer", "No, only letters count")
        cls.final = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join(f"$ {k} (exit {v.returncode})\n{v.stdout[-1200:]}\n{v.stderr[-600:]}" for k, v in self.steps.items())

    def test_it_asks_then_follows_up_then_plans(self):
        self.assertEqual([s.returncode for s in self.steps.values()], [0, 0, 0], self.explain())
        self.assertEqual(self.first["status"], "human-needed", self.explain())
        self.assertIn("Which words", self.first["human_clarification_question"])
        self.assertEqual(self.second["status"], "human-needed", self.explain())
        self.assertIn("punctuation", self.second["human_clarification_question"])
        self.assertFalse(self.final.get("human_clarification_question"), self.explain())
        self.assertNotEqual(self.final["status"], "human-needed")
        self.assertEqual([h["answer"] for h in self.final["clarification_history"]], ["Seven letters or more, 10 points", "No, only letters count"])

    def test_it_stays_a_freestyle_job_planned_as_a_feature(self):
        self.assertTrue(self.final.get("freestyle"))
        self.assertEqual(self.final["type"], "feature-plan")

    def test_only_the_plan_that_passes_the_gate_records_a_planner_outcome(self):
        self.assertNotIn("model_outcomes", self.first)
        self.assertNotIn("model_outcomes", self.second)
        entry, = self.final["model_outcomes"]
        self.assertEqual((entry["role"], entry["result"], entry["actual_model"]),
                         ("planner", "plan_gate_passed", FREE))

    def test_every_round_is_told_what_was_already_asked_and_answered(self):
        prompts = [c["prompt"] for c in project_calls(self.project, "planner")]
        self.assertGreaterEqual(len(prompts), 3, self.explain())
        self.assertIn("## Freestyle request", prompts[0])
        self.assertNotIn("**Answer / Decision**", prompts[0])
        self.assertIn("Seven letters or more, 10 points", prompts[1])
        self.assertIn("Seven letters or more, 10 points", prompts[-1])
        self.assertIn("No, only letters count", prompts[-1])
        self.assertIn("asked 2 times", prompts[-1])


class ModuleBoundaryContextTests(unittest.TestCase):
    """With module boundaries in the architecture record, every role is told which module owns the request, what it may
    not depend on and what already exists, and the finished job is judged against the rules."""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create().fake_models("")
        (cls.project.root / "docs" / "architecture.json").write_text(json.dumps({
            "stack": {"language": "python"}, "chosen": "Python library", "status": "approved", "version": "1.0",
            "modules": [{"name": "scoring", "responsibility": "Letter points, word scores and bonuses",
                         "paths": ["wordgame/**"], "public": ["wordgame.scoring.score"], "shared": True},
                        {"name": "tests", "responsibility": "The test suite", "paths": ["tests/**"]}],
            "rules": [{"kind": "forbidden", "source": "scoring", "forbidden": ["tests"]}],
            "invariants": ["Word scores are computed only by wordgame.scoring.score."]}))
        cls.project.git("add", "-A")
        cls.project.git("commit", "-q", "-m", "Architecture with module boundaries")
        assert plan_job(cls.project).returncode == 0
        cls.approve_run = action(cls.project, "approve")
        cls.job = cls.project.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_the_planner_is_told_the_owning_module_its_rules_and_what_exists(self):
        prompt = project_calls(self.project, "planner")[0]["prompt"]
        self.assertIn("## Module boundaries (approved", prompt)
        self.assertIn("### Likely owner: scoring", prompt)
        self.assertIn("Must not depend on: tests", prompt)
        self.assertIn("Word scores are computed only by wordgame.scoring.score.", prompt)
        self.assertIn("(wordgame/scoring.py:", prompt)  # the existing score function, before any code is planned

    def test_the_architect_and_the_builder_get_the_boundaries_for_the_planned_files(self):
        for role in ("verifier", "builder"):
            calls = project_calls(self.project, role)
            if calls:
                self.assertIn("### Likely owner: scoring", calls[0]["prompt"], role)
        self.assertTrue(project_calls(self.project, "builder"))

    def test_the_finished_job_was_checked_against_the_rules(self):
        gate = self.job.get("quality_gate") or {}
        self.assertEqual(gate.get("dimensions", {}).get("architecture", {}).get("status"), "checked",
                         (self.approve_run.stdout + self.approve_run.stderr)[-2000:])
        self.assertEqual(gate["blocking"], [])


class ModuleBoundaryHoldTests(unittest.TestCase):
    def test_an_approved_boundary_violation_holds_the_job_before_review(self):
        project = DummyProject([FREE]).create().fake_models("break_boundary")
        self.addCleanup(project.cleanup)
        (project.root / "wordgame" / "delivery.py").write_text('DELIVERY_LABEL = "Delivered"\n')
        (project.root / "docs" / "architecture.json").write_text(json.dumps({
            "stack": {"language": "python"}, "chosen": "Python library", "status": "approved", "version": "1.0",
            "modules": [{"name": "scoring", "paths": ["wordgame/**"]},
                        {"name": "delivery", "paths": ["wordgame/delivery.py"]}],
            "rules": [{"kind": "forbidden", "source": "scoring", "forbidden": ["delivery"]}],
        }))
        project.git("add", "-A")
        project.git("commit", "-qm", "Approve module boundaries")
        project.git("push", "-q", "origin", "main")
        plan = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new",
                                    "--no-dispatch", "--yolo", "--planner", FREE, "--builder", FREE, "--reviewer", FREE,
                                    "--allowed-models", FREE, "--allowed-machines", "local")
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        run = action(project, "approve")
        job = project.job()
        self.assertEqual(job["status"], "human-needed", run.stdout + run.stderr)
        self.assertIn("boundary_violation:wordgame/scoring.py:scoring->delivery", job["quality_gate"]["blocking"])
        self.assertFalse(project_calls(project, "reviewer"))
        self.assertFalse(project.gh()["prs"])


class LanguageAwareQualityTests(unittest.TestCase):
    def test_structured_analyzer_regression_holds_the_production_job(self):
        project = DummyProject([FREE]).create().fake_models()
        self.addCleanup(project.cleanup)
        config_path = project.root / ".orchestrator" / "project.json"
        config = json.loads(config_path.read_text())
        config["test_commands"] = [{"name": "ruff-format-fixture", "command": "python3 ./structured_lint.py",
                                    "new_violations_only": True}]
        config_path.write_text(json.dumps(config))
        (project.root / "structured_lint.py").write_text("""from pathlib import Path
import json

source = Path("wordgame/scoring.py").resolve()
findings = []
for line, code in enumerate(source.read_text().splitlines(), 1):
    if code.startswith("LONG_WORD_BONUS ="):
        findings.append({"filename": str(source), "code": "TEST001", "message": "Flag the new constant",
                         "location": {"row": line, "column": 1}, "severity": "error"})
print(json.dumps(findings))
raise SystemExit(bool(findings))
""")
        project.git("add", "structured_lint.py")
        project.git("commit", "-qm", "Configure the lint fixture")
        project.git("push", "-q", "origin", "main")
        plan = plan_job(project)
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        run = action(project, "approve")
        job = project.job()
        self.assertEqual(job["status"], "human-needed", run.stdout + run.stderr)
        gate = job["quality_gate"]
        finding = next(item for item in gate["findings"] if item["kind"] == "analyzer_regression")
        self.assertIn(finding["id"], gate["blocking"])
        self.assertEqual(finding["evidence"]["rule"], "TEST001")
        self.assertEqual(finding["files"], ["wordgame/scoring.py"])
        self.assertFalse(project_calls(project, "reviewer"))
        self.assertFalse(project.gh()["prs"])


class CodeHealthSupervisionTests(unittest.TestCase):
    def test_structural_growth_prompts_the_architect_before_the_next_task(self):
        project = DummyProject([FREE]).create().fake_models("two_tasks,quality_regression,code_health_stop")
        self.addCleanup(project.cleanup)
        plan = plan_job(project)
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        job = project.job()
        job["plan"]["tasks"][1]["depends_on"] = ["T1"]
        project.jobs()[-1].write_text(json.dumps(job))
        run = action(project, "approve")
        job = project.job()
        self.assertEqual(job["status"], "human-needed", run.stdout + run.stderr)
        self.assertEqual(job["completed_task_indices"], [0], run.stdout + run.stderr)
        self.assertEqual(len(project_calls(project, "code_health")), 1)
        self.assertIn("legacy_lookup", project_calls(project, "code_health")[0]["prompt"])
        self.assertFalse(project_calls(project, "reviewer"))
        self.assertFalse(project.gh()["prs"])


class QualityGateHoldTests(unittest.TestCase):
    """A builder that loosens the project's linter is stopped before anything is pushed or reviewed, even in YOLO; the
    person's answer accepts it with a reason and the job carries on from the gate without building again."""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create().fake_models("weaken_checks")
        assert cls.project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new",
                                        "--no-dispatch", "--yolo", "--planner", FREE, "--builder", FREE, "--reviewer", FREE,
                                        "--allowed-models", FREE, "--allowed-machines", "local").returncode == 0
        cls.held_run = action(cls.project, "approve")
        cls.held = cls.project.job()
        cls.calls_when_held = list(cls.project.llm_calls())
        cls.answered_run = action(cls.project, "answer", "--answer", "We are adopting a wider line length on purpose")
        cls.done = cls.project.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return (self.held_run.stdout + self.held_run.stderr)[-2500:] + "\n----\n" + (self.answered_run.stdout + self.answered_run.stderr)[-2500:]

    def test_the_job_stops_for_a_person_before_any_pull_request_or_review(self):
        self.assertTrue(self.held.get("yolo") or self.held.get("is_yolo"), "the job should be a YOLO job")
        self.assertEqual(self.held["status"], "human-needed", self.explain())
        self.assertEqual(self.held["clarification_asker"], "quality_gate")
        self.assertIn("ruff.toml", self.held["human_clarification_question"])
        self.assertEqual(self.held["quality_gate"]["blocking"], ["quality_config_changed:ruff.toml:config"])
        self.assertNotIn("reviewer", {c["role"] for c in self.calls_when_held})
        self.assertIsNone(self.held.get("pr_url"))

    def test_the_answer_accepts_it_with_the_reason_and_the_job_carries_on_to_review(self):
        self.assertEqual(self.done["status"], "review-needed", self.explain())
        self.assertEqual(self.done["quality_accepted"], ["quality_config_changed:ruff.toml:config"])
        self.assertEqual(self.done["quality_justifications"][-1]["reason"], "We are adopting a wider line length on purpose")
        self.assertNotIn("quality_hold", self.done)
        self.assertEqual(self.done["quality_gate"]["blocking"], [])
        self.assertIn("reviewer", {c["role"] for c in self.project.llm_calls()})

    def test_the_builder_is_not_called_again_after_the_answer(self):
        builder_calls = lambda calls: [c for c in calls if c["role"] == "builder"]
        self.assertEqual(len(builder_calls(self.project.llm_calls())), len(builder_calls(self.calls_when_held)), self.explain())


class StructuralQualityJobTests(unittest.TestCase):
    def run_job(self, behavior, *, legacy=False):
        project = DummyProject([FREE]).create().fake_models(behavior)
        self.addCleanup(project.cleanup)
        if legacy:
            source = project.root / "wordgame" / "scoring.py"
            body = "".join(f"    if value == {index}:\n        return {index}\n" for index in range(20))
            source.write_text(source.read_text() + "\n\ndef legacy_lookup(value):\n" + body + "    return None\n")
            project.git("add", "wordgame/scoring.py")
            project.git("commit", "-qm", "Seed existing technical debt")
            project.git("push", "-q", "origin", "main")
        plan = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new",
                                    "--no-dispatch", "--yolo", "--planner", FREE, "--builder", FREE, "--reviewer", FREE,
                                    "--allowed-models", FREE, "--allowed-machines", "local")
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        run = action(project, "approve")
        return project, project.job(), run.stdout + run.stderr

    def test_structural_regression_stops_the_job_before_review_even_in_yolo(self):
        project, job, output = self.run_job("quality_regression")
        self.assertEqual(job["status"], "human-needed", output)
        self.assertIn("complex_function:wordgame/scoring.py:legacy_lookup", job["quality_gate"]["blocking"])
        self.assertFalse(project_calls(project, "reviewer"))
        self.assertFalse(project.gh()["prs"])

    def test_simplifying_existing_debt_is_measured_and_reaches_review(self):
        project, job, output = self.run_job("quality_improvement", legacy=True)
        self.assertEqual(job["status"], "review-needed", output)
        gate = job["quality_gate"]
        self.assertEqual(gate["blocking"], [])
        improvement = next(item for item in gate["improvements"] if item["symbol"] == "legacy_lookup")
        self.assertEqual((improvement["complexity_before"], improvement["complexity_after"]), (21, 2))
        self.assertTrue(project_calls(project, "reviewer"))


class LivingPrdTests(unittest.TestCase):
    """When a job finishes the worker asks whether it changes the product requirements, and keeps them true."""

    def run_job(self, behaviour: str, auto_update: bool = True, with_prd: bool = True):
        from orchestrator import prd
        project = DummyProject([FREE]).create(with_product_docs=with_prd).fake_models(behaviour)
        self.addCleanup(project.cleanup)
        doc = prd.Prd(project.root, project.root / ".orchestrator")
        if not auto_update:
            doc.set_auto_update(False)
        self.before = doc.read()
        self.assertEqual(plan_job(project).returncode, 0)
        self.output = action(project, "approve").stdout
        return project, doc

    def prd_calls(self, project):
        return [c for c in project.llm_calls() if c["role"] == "prd"]

    def test_a_job_that_changes_the_product_updates_the_document_keeps_the_words_and_says_so(self):
        project, doc = self.run_job("prd_update")
        job = project.job()
        self.assertEqual(job["status"], "review-needed", self.output[-1500:])
        self.assertTrue(job["prd_checked"])
        text = doc.read()
        self.assertIn("Players can ask for a rematch after any game", text)
        self.assertIn("A tiny word-scoring library", text)  # the person's pitch is untouched
        self.assertIn("No network play: this is a library only", text)  # and so is Not this
        self.assertEqual([h["source"] for h in doc.history()], ["auto", "earlier"])
        self.assertEqual(doc.history()[0]["job"], job["job_id"])
        self.assertEqual(doc.notice()["summary"], "Added the rematch feature this job built")
        self.assertIn("Updated the product requirements", self.output)
        doc.revert(doc.history()[1]["id"])  # and the person can take it back
        self.assertEqual(doc.read(), self.before)

    def test_the_model_is_given_the_document_and_what_the_job_decided_and_only_the_allowed_model_is_used(self):
        project, doc = self.run_job("prd_update")
        calls = self.prd_calls(project)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["model"], FREE)
        self.assertIn("A tiny word-scoring library", calls[0]["prompt"])
        self.assertIn("Long-word bonus", calls[0]["prompt"])  # what the job did
        self.assertEqual({c["model"] for c in project.llm_calls()}, {FREE})

    def test_no_change_needed_means_no_new_version_and_no_announcement(self):
        project, doc = self.run_job("")
        self.assertEqual(len(self.prd_calls(project)), 1)
        self.assertEqual(doc.read(), self.before)
        self.assertEqual(doc.history(), [])
        self.assertIsNone(doc.notice())
        self.assertTrue(project.job()["prd_checked"])
        self.assertIn("No change needed", self.output)

    def test_a_project_with_no_prd_still_runs_adds_no_context_and_never_makes_one_up(self):
        project, doc = self.run_job("prd_update", with_prd=False)
        job = project.job()
        self.assertEqual(job["status"], "review-needed", self.output[-1500:])
        self.assertFalse(doc.exists())
        self.assertEqual(self.prd_calls(project), [])  # nothing written yet, so nothing to keep true
        self.assertFalse(job.get("prd_checked"))  # and it will be checked once there is something to check
        for role in ("planner", "builder", "reviewer"):
            self.assertNotIn("## Product context (source of truth", project_calls(project, role)[0]["prompt"], role)

    def test_an_agentic_model_asked_about_the_document_cannot_write_it_directly(self):
        # It writes the file itself and then says "no change": with no scratch folder the document would be silently replaced, with no version.
        project, doc = self.run_job("writes_files")
        self.assertEqual(len(self.prd_calls(project)), 1)  # a refused write isn't a reason to ask other models
        self.assertEqual(doc.read(), self.before)
        self.assertEqual(doc.history(), [])
        self.assertEqual(project.git("status", "--porcelain"), "")

    def test_switched_off_the_model_is_never_asked_and_nothing_changes(self):
        project, doc = self.run_job("prd_update", auto_update=False)
        self.assertEqual(self.prd_calls(project), [])
        self.assertEqual(doc.read(), self.before)
        self.assertEqual(project.job()["status"], "review-needed")

    def test_an_edit_that_guts_the_document_is_refused_and_the_job_still_finishes(self):
        project, doc = self.run_job("prd_gut")
        self.assertEqual(doc.read(), self.before)
        self.assertIsNone(doc.notice())
        self.assertEqual(doc.history(), [])
        self.assertEqual(project.job()["status"], "review-needed")
        self.assertIn("emptied Pitch", self.output)


class ReadOnlyModelCallTests(unittest.TestCase):
    """The web app's "just answer me" model calls (chat, Help me, Import, Draft) must not be able to change the project."""

    def test_an_agentic_model_asked_for_an_answer_works_in_the_scratch_folder_and_writes_nothing(self):
        import tempfile
        project = DummyProject([FREE]).create(with_product_docs=False).fake_models("writes_files")
        self.addCleanup(project.cleanup)
        with tempfile.TemporaryDirectory() as scratch:
            res = project.orchestrator("script", "job_chat_run.py", "--model", FREE, "--cwd", scratch, "--timeout", "60", input="Say hello")
            self.assertEqual(res.returncode, 0, res.stderr[-600:])
            self.assertIn("<<<ORCHESTRATOR-REPLY>>>", res.stdout)
            self.assertEqual([Path(c["cwd"]).resolve() for c in project.llm_calls()], [Path(scratch).resolve()])
            self.assertFalse((Path(scratch) / "docs").exists(), "a question may not write, even there")
        self.assertFalse((project.root / "docs" / "product" / "prd.md").exists(), "the model changed the project")
        self.assertEqual(project.git("status", "--porcelain"), "")



class BlockedJobRecoveryTests(unittest.TestCase):
    """A job blocked by something outside the code, then cleared, carries on by itself and still lands.

    While the builder works, a process takes the project's git lock and keeps it. The work is built and its tests pass, but it
    can't be committed: the job must pause as blocked (not start AI fix attempts), say what blocks it, and keep the finished
    work. Once the lock is let go and cleared, the server's own resume (what runs with no browser open) commits that work
    without building it again, and the job goes on to its pull request."""

    @classmethod
    def setUpClass(cls):
        import os
        import signal
        import subprocess
        from types import SimpleNamespace
        from orchestrator import blockers
        from orchestrator.web import server as ui
        cls.project = p = DummyProject([FREE]).create().fake_models("hold_git_lock")
        plan_job(p)
        cls.blocked_run = action(p, "approve")  # approving the plan runs the build, its tests and the commit
        cls.blocked = p.job()
        cls.state = ui.job_state(cls.blocked, p.root)
        lock = p.root / ".git" / "index.lock"
        cls.cleared_before = blockers.is_cleared(cls.blocked.get("blocker") or {}, p.root)
        holder = p.llm_state.parent / "lock-holder.pid"
        if holder.exists():  # the other git command finishes and lets go; its lock file stays behind, as they do
            try:
                os.kill(int(holder.read_text()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
        old = lock.stat().st_mtime - 60 if lock.exists() else 0
        if lock.exists():
            os.utime(lock, (old, old))
        cls.lock_cleared = blockers.clear_git_lock(p.root)
        # The server's notifier loop: the same method, with its runs started as the server would, here run to the end.
        cls.resume_runs = []

        def start(key, title, argv, root, env, logs, **kw):
            cls.resume_runs.append(subprocess.run(argv, cwd=root, env={**p.env(), **(env or {}), "ORCHESTRATOR_NONINTERACTIVE": "1"}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600))
            return SimpleNamespace()

        server = SimpleNamespace(sessions=SimpleNamespace(running_job_ids=lambda: set(), start=start), _publishing_jobs=set(),
                                 child_env=lambda: {}, audit=SimpleNamespace(record=lambda *a, **k: None))
        cls.resumed = ui.UIServer.resume_cleared_jobs(server, p.root)
        cls.finished = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        runs = [self.blocked_run] + [r for r in self.resume_runs]
        return "\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-2000:] + r.stderr[-800:] for r in runs)

    def test_the_job_pauses_as_blocked_instead_of_starting_fix_attempts(self):
        self.assertEqual(self.blocked["status"], "human-needed", self.explain())
        self.assertEqual((self.blocked.get("blocker") or {}).get("kind"), "git_lock", self.explain())
        self.assertNotIn("debug_phase", self.blocked)
        self.assertEqual(len([c for c in self.project.llm_calls() if c["role"] == "debugger"]), 0)

    def test_it_says_what_blocks_it_and_keeps_the_finished_work(self):
        self.assertEqual(self.state["label"], "Blocked")
        self.assertTrue(self.state["steps"])
        self.assertIn("wordgame/scoring.py", (self.blocked.get("passed_uncommitted") or {}).get("files", []), self.explain())
        self.assertFalse(self.cleared_before)  # checked, not assumed: the lock was still there

    def test_once_cleared_the_server_resumes_it_by_itself(self):
        self.assertTrue(self.lock_cleared)
        self.assertEqual(self.resumed, [self.project.jobs()[-1].stem])
        self.assertEqual(self.resume_runs[0].returncode, 0, self.explain())

    def test_the_work_is_committed_without_building_it_again(self):
        self.assertEqual(len([c for c in self.project.llm_calls() if c["role"] == "builder"]), 1, self.explain())
        branch = self.finished["branch"]
        changed = self.project.git("diff", "--name-only", f"main...{branch}").split()
        self.assertIn("wordgame/scoring.py", changed, self.explain())
        self.assertNotIn("passed_uncommitted", self.finished)
        self.assertNotIn("blocker", self.finished)

    def test_it_goes_on_to_its_pull_request_and_the_projects_tests_pass(self):
        self.assertEqual(self.finished["status"], "review-needed", self.explain())
        self.assertTrue(self.finished.get("pr_number"), self.explain())
        self.project.git("checkout", "-q", self.finished["branch"])
        try:
            self.assertEqual(self.project.run_tests().returncode, 0)
        finally:
            self.project.git("checkout", "-q", "main")


class MissingResourceTests(unittest.TestCase):
    """A job that can't be built without a folder only the person has. Nothing is built and no AI is asked while it is missing; the service
    looks at what is added by itself and carries the job on only when the folder really has it; and the next job that needs it isn't
    held up at all. The planner, the look, the builder and the checks are the real scripts."""

    @classmethod
    def setUpClass(cls):
        import os
        import subprocess
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator import local_references, references, required_resources
        from orchestrator.web import server as ui
        cls.project = p = DummyProject([FREE]).create().fake_models("needs_reference")
        here = mock.patch.dict(os.environ, p.env())
        here.start()
        cls.addClassCleanup(p.cleanup)
        cls.addClassCleanup(here.stop)
        cls.output = []
        looks = []

        def start(key, title, argv, root, env, logs, **kw):
            looks.append(key)
            run = subprocess.run(argv, cwd=root, env={**p.env(), **(env or {}), "ORCHESTRATOR_NONINTERACTIVE": "1"}, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
            cls.output.append(run)
            return SimpleNamespace()

        server = SimpleNamespace(sessions=SimpleNamespace(running_job_ids=lambda: set(), start=start), _publishing_jobs=set(),
                                 child_env=lambda: {}, audit=SimpleNamespace(record=lambda *a, **k: None))

        def service(times=3):
            looks.clear()
            for _ in range(times):
                ui.UIServer.continue_supplied_jobs(server, p.root)
            return {"did": list(looks), "job": p.job(), "asked": [c["role"] for c in p.llm_calls()], "state": ui.job_state(p.job(), p.root)}

        def add(name, *files):
            folder = p.base / name
            folder.mkdir()
            for f in files:
                (folder / f).write_text("abcdefg\n")
            local_references.allow(str(folder))
            path, record = p.jobs()[-1], p.job()
            rid = required_resources.recorded(record)[0]["id"]
            where = {"computer": local_references.this_computer(), "path": str(folder), "folder": True}
            references.add(record, [{**local_references.record(where, p.root), "supplies": [rid]}])
            path.write_text(json.dumps(record), encoding="utf-8")

        cls.output += [plan_job(p), action(p, "approve")]
        cls.missing = service()
        add("holiday-photos", "beach.txt")
        cls.wrong = service()
        add("word-lists", "licensed-words.txt")
        cls.right = service()
        cls.kept = references.of_project(p.root / ".orchestrator")
        cls.before_second = len(p.llm_calls())
        cls.output += [plan_job(p)]
        cls.second_plan = p.job()
        cls.output += [action(p, "approve")]
        cls.second = p.job()
        cls.second_calls = [c["role"] for c in p.llm_calls()[cls.before_second:]]

    def explain(self):
        return "\n-----\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-1800:] + r.stderr[-800:] for r in self.output)

    def test_while_it_is_missing_nothing_is_built_and_no_ai_is_asked(self):
        self.assertEqual(self.missing["job"]["status"], "human-needed", self.explain())
        self.assertNotIn("builder", self.missing["asked"], self.explain())
        self.assertEqual(self.missing["did"], [])
        self.assertEqual(self.missing["state"]["next"]["action"], "add_reference")

    def test_a_folder_without_it_is_looked_at_once_and_starts_nothing(self):
        self.assertEqual(self.wrong["did"], ["check_resource"], self.explain())
        self.assertNotIn("builder", self.wrong["asked"])
        self.assertEqual(self.wrong["job"]["status"], "human-needed")

    def test_the_folder_that_has_it_carries_the_job_to_review_by_itself(self):
        self.assertEqual(self.right["did"], ["check_resource", "resume"], self.explain())
        self.assertEqual(self.right["job"]["status"], "review-needed", self.explain())
        self.assertIn("builder", self.right["asked"])
        branch = self.right["job"]["branch"]
        self.assertIn("wordgame/scoring.py", self.project.git("diff", "--name-only", f"main...{branch}").split())

    def test_the_project_keeps_only_the_folder_that_had_it(self):
        self.assertEqual([[h["name"] for h in r.get("has") or []] for r in self.kept], [["Licensed word list folder"]], self.explain())

    def test_the_next_job_gets_it_without_asking_or_looking_again(self):
        self.assertEqual(self.second_plan["required_resources"][0]["checked"]["state"], "found", self.explain())
        self.assertNotIn("other", self.second_calls)
        self.assertEqual(self.second["status"], "review-needed", self.explain())


class ParallelJobTests(unittest.TestCase):
    """Jobs at once: with another job holding the project folder and the project allowing two jobs at once, a job builds
    alongside it in its own checkout (parallel_jobs.py) instead of waiting. The project folder is never touched, the job's
    branch is real and passes the project's tests, and merging it removes its checkout."""

    @classmethod
    def setUpClass(cls):
        from orchestrator import folder_lock
        cls.project = p = DummyProject([FREE]).create(code_host="git").fake_models("prose_first")
        machines = p.root / ".orchestrator" / "config" / "machines.json"  # Jobs at once: this computer's max_concurrent_jobs
        data = json.loads(machines.read_text())
        data["machines"][0]["max_concurrent_jobs"] = 2
        machines.write_text(json.dumps(data, indent=2))
        cls.folder_before = (p.git("branch", "--show-current"), p.git("status", "--porcelain"), p.git("rev-parse", "HEAD"))
        with folder_lock.hold(p.root, job="other-job", title="Another job"):  # another job is building in the project folder
            cls.plan_run = plan_job(p)
            cls.build_run = action(p, "approve")
            cls.folder_during = (p.git("branch", "--show-current"), p.git("status", "--porcelain"), p.git("rev-parse", "HEAD"))
        cls.built = p.job()
        cls.worktree = Path(cls.built.get("worktree") or "/nonexistent")
        cls.worktree_existed = cls.worktree.is_dir()
        branch = cls.built.get("branch") or "missing"
        cls.branch_changes = p.git("diff", "--name-only", f"main...{branch}", check=False).split()
        import os
        import subprocess
        import sys as _sys
        cls.branch_tests = subprocess.run([_sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=cls.worktree, capture_output=True,
                                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}).returncode if cls.worktree_existed else 1
        cls.branch_has_bonus = cls.worktree_existed and "LONG_WORD_BONUS" in (cls.worktree / "wordgame" / "scoring.py").read_text()
        cls.merge = p.orchestrator("script", "job_actions.py", "merge", str(p.jobs()[-1]), input="\n")

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-2500:] + r.stderr[-800:] for r in (self.plan_run, self.build_run, self.merge))

    def test_it_builds_alongside_in_its_own_checkout_instead_of_waiting(self):
        self.assertTrue(self.worktree_existed, self.explain())
        self.assertFalse(str(self.worktree).startswith(str(self.project.root)))
        self.assertIn("builds alongside it, in its own checkout", self.build_run.stdout, self.explain())
        self.assertNotIn("Waiting for", self.build_run.stdout)
        self.assertEqual(self.built["status"], "review-needed", self.explain())

    def test_the_project_folder_is_never_touched(self):
        self.assertEqual(self.folder_during, self.folder_before)

    def test_its_branch_is_real_and_passes_the_projects_tests(self):
        self.assertIn("wordgame/scoring.py", self.branch_changes, self.explain())
        self.assertTrue(self.branch_has_bonus)  # the tests below ran against the job's own work, in its checkout
        self.assertEqual(self.branch_tests, 0)

    def test_merging_it_removes_its_checkout_and_lands_the_work(self):
        self.assertEqual(self.merge.returncode, 0, self.explain())
        self.assertFalse(self.worktree.exists())
        self.assertIn("LONG_WORD_BONUS", (self.project.root / "wordgame" / "scoring.py").read_text())
        self.assertEqual(self.project.run_tests().returncode, 0)


class YoloAutorespondTests(unittest.TestCase):
    """A YOLO job whose planner and builder each stop to ask a question finishes by itself: Orchestrator answers for the
    person (common.autorespond), and each answer is kept marked as automatic."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = DummyProject([FREE]).create().fake_models("planner_asks,builder_asks")
        cls.plan_run = p.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new", "--no-dispatch", "--yolo",
                                      "--planner", FREE, "--builder", FREE, "--reviewer", FREE, "--allowed-models", FREE, "--allowed-machines", "local")
        cls.planned = p.job()
        cls.build_run = action(p, "approve")
        cls.built = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-2500:] + r.stderr[-600:] for r in (self.plan_run, self.build_run))

    def test_the_planners_question_is_answered_and_planning_carries_on(self):
        self.assertTrue(self.planned.get("plan", {}).get("tasks"), self.explain())
        self.assertNotEqual(self.planned.get("status"), "human-needed", self.explain())
        self.assertIn("YOLO autoresponse: the planner asked", self.plan_run.stdout)

    def test_the_builders_question_is_answered_and_the_job_finishes(self):
        self.assertEqual(self.built.get("status"), "review-needed", self.explain())
        self.assertIn("YOLO autoresponse (", self.build_run.stdout)
        self.assertEqual(len([c for c in self.project.llm_calls() if c["role"] == "builder"]), 2)  # asked once, then built

    def test_each_answer_is_kept_marked_as_automatic(self):
        auto = [(h.get("asker"), h["question"]) for h in self.built.get("clarification_history", []) if h.get("auto")]
        self.assertEqual(auto, [("planner", "Should punctuation count towards the seven letters?"),
                                ("builder", "Which colour should the bonus badge be?")], self.explain())


class YoloFinishesThePlanTests(unittest.TestCase):
    """A plan whose review keeps asking about how a test is set up. The reported run stopped for the person after three reviews."""

    def plan(self, behaviour, *flags, models=(FREE,)):
        project = DummyProject(list(models)).create().fake_models(behaviour)
        self.addCleanup(project.cleanup)
        run = project.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new", "--no-dispatch", *flags,
                                   "--planner", FREE, "--builder", FREE, "--reviewer", FREE, "--allowed-models", ",".join(models), "--allowed-machines", "local")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return project, project.job(), run.stdout

    def test_builder_details_skip_replanning_and_become_review_criteria(self):
        project, job, said = self.plan("builder_details", "--yolo")
        self.assertEqual(len(project_calls(project, "planner")), 1, said)
        self.assertEqual(job["verification"]["planning_budget"]["delegated"], 2, said)
        run = action(project, "approve")
        self.assertEqual(project.job()["status"], "review-needed", run.stdout[-3000:] + run.stderr)
        self.assertIn("AC-DETAIL-", project_calls(project, "reviewer")[-1]["prompt"])

    def test_small_job_uses_another_ai_once_then_hands_test_details_to_the_builder(self):
        project, job, said = self.plan("test_details,two_planners", "--yolo", models=(FREE, SECOND))
        self.assertEqual((job["status"], job["human_clarification_question"]), ("planned", None), said)
        self.assertEqual((job["verification"]["status"], job["verification"]["reviewed_as"], job["verification"]["round"]), ("approved", "concerns", 2))
        self.assertEqual(job["verification"]["planning_budget"]["corrections"], 1)
        self.assertEqual([c["model"] for c in project_calls(project, "planner")], [FREE, SECOND], said)
        run = action(project, "approve")
        self.assertEqual(project.job()["status"], "review-needed", run.stdout[-3000:] + run.stderr)
        for role in ("builder", "reviewer"):
            prompt = project_calls(project, role)[-1]["prompt"]
            self.assertIn("### TEST DETAILS TO SETTLE ###", prompt, role)
            self.assertIn("must assert the full score", prompt, role)
            self.assertIn("exact seven-letter word", prompt, role)

    def test_a_problem_with_the_app_still_stops_it(self):
        _, job, said = self.plan("test_details,real_gap", "--yolo")
        self.assertEqual((job["status"], job["verification"]["status"]), ("human-needed", "concerns"), said)
        self.assertNotIn("builder_notes", job["verification"])

    def test_without_yolo_the_person_approves_the_plan_with_the_details_on_it(self):
        project, job, said = self.plan("test_details")
        self.assertEqual((job["status"], bool(job.get("approved")), job["risk_assessment"]["auto_pass"]), ("planned", False, False), said)
        self.assertEqual(len(job["verification"]["builder_notes"]), 2)
        self.assertEqual(len(project_calls(project, "planner")), 1)


class PersistentExecutionTests(unittest.TestCase):
    """A job that isn't YOLO, whose builder first asks permission and then ends without writing anything, still finishes by
    itself (persistent execution slices 1 and 2): the permission question is answered without stopping, and the early stop
    is carried on with its reason. Nothing here needs the person."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = DummyProject([FREE]).create().fake_models("builder_asks_permission,builder_stops_early")
        cls.plan_run = p.orchestrator("script", "new_job.py", "feature", "--summary", SUMMARY, "--branch-mode", "new", "--no-dispatch",
                                      "--planner", FREE, "--builder", FREE, "--reviewer", FREE, "--allowed-models", FREE, "--allowed-machines", "local")
        cls.build_run = action(p, "approve")
        cls.built = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def explain(self):
        return "\n".join(re.sub(chr(27) + r"\[[0-9;?]*[a-zA-Z]", "", r.stdout)[-3000:] + r.stderr[-600:] for r in (self.plan_run, self.build_run))

    def test_it_finishes_without_the_person(self):
        self.assertEqual(self.built.get("status"), "review-needed", self.explain())
        self.assertEqual(len([c for c in self.project.llm_calls() if c["role"] == "builder"]), 3)   # asked, stopped, built

    def test_the_permission_question_was_answered_without_stopping(self):
        routed = [h for h in self.built.get("clarification_history", []) if h.get("routed")]
        self.assertEqual([(h["routed"], h["asker"]) for h in routed], [("permission", "builder")], self.explain())
        self.assertNotIn("YOLO autoresponse", self.build_run.stdout)

    def test_the_early_stop_was_carried_on_with_its_reason(self):
        self.assertEqual(self.built.get("continuations"), 1, self.explain())
        builder_prompts = [c["prompt"] for c in self.project.llm_calls() if c["role"] == "builder"]
        self.assertIn("### CONTINUE THIS TASK (attempt 1) ###", builder_prompts[-1])
        self.assertIn("score() or a new helper", builder_prompts[-1])


class TaskCheckpointTests(unittest.TestCase):
    """Each finished task is its own commit, so the latest one can be undone."""

    @classmethod
    def setUpClass(cls):
        cls.project = DummyProject([FREE]).create().fake_models("two_tasks")
        p = cls.project
        plan_job(p)
        first = action(p, "approve")
        cls.output = first.stdout + action(p, "approve").stdout
        cls.job = p.job()

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_each_task_is_committed_by_itself_and_recorded(self):
        self.assertEqual(self.job["completed_task_indices"], [0, 1], self.output[-1500:])
        self.assertEqual(sorted(self.job["task_commits"]), ["0", "1"])
        subjects = self.project.git("log", "--format=%s", f"main..{self.job['branch']}").splitlines()
        self.assertTrue(any("task 1/2" in s for s in subjects), subjects)
        self.assertTrue(any("task 2/2" in s for s in subjects), subjects)
        self.assertEqual(self.project.git("show", "--name-only", "--format=", self.job["task_commits"]["1"]).strip(), "README.md")

    def test_the_jobs_changed_files_still_cover_every_task(self):
        files = set(self.job["ai_modified_files"]) | set(self.job["ai_untracked_files"])
        self.assertTrue({"wordgame/scoring.py", "tests/test_scoring.py", "README.md"} <= files, files)

    def test_one_worker_run_records_its_two_tasks(self):
        from orchestrator.web.run_timeline import RunTimeline

        timeline = RunTimeline()
        timeline.feed(self.output.encode())
        ids = {task["run_history_id"] for task in self.job["plan"]["tasks"]}
        self.assertEqual(len(ids), 2)
        self.assertEqual(timeline.task_refs[self.job["job_id"]], ids)
        attempts = timeline.task_attempts[self.job["job_id"]]
        self.assertEqual(set(attempts), ids)
        self.assertTrue(all(attempt["status"] == "passed" for attempt in attempts.values()))
        self.assertTrue(all("Changed " in attempt["detail"] for attempt in attempts.values()), attempts)

    def test_the_latest_task_can_be_undone_and_the_earlier_one_stays(self):
        from orchestrator import task_revert
        self.project.git("checkout", "-q", self.job["branch"])
        try:
            job = json.loads(json.dumps(self.job))
            task_revert.revert_latest(self.project.root, job, 1)
            self.assertNotIn("score a 10 point bonus", (self.project.root / "README.md").read_text())
            self.assertIn("LONG_WORD_BONUS", (self.project.root / "wordgame" / "scoring.py").read_text())
            self.assertEqual(job["completed_task_indices"], [0])
            self.assertEqual(self.project.run_tests().returncode, 0)
        finally:
            self.project.git("reset", "-q", "--hard", self.job["task_commits"]["1"])
            self.project.git("checkout", "-q", "main")


class CombinedCheckTests(unittest.TestCase):
    """Two jobs of one feature that each pass alone but break the project's tests together."""

    @classmethod
    def setUpClass(cls):
        cls.project = p = DummyProject([FREE]).create()
        base = p.git("rev-parse", "main")
        scoring = (p.root / "wordgame" / "scoring.py").read_text()
        # Job 1 changes what 'tea' scores (and its own test agrees); job 2 adds a test that relies on the old value.
        p.git("checkout", "-q", "-b", "ai/one", base)
        (p.root / "wordgame" / "scoring.py").write_text(scoring.replace('"aeioulnrst"', '"aeioulnrs"').replace('"dg"', '"dgt"'))
        tests = (p.root / "tests" / "test_scoring.py").read_text()
        (p.root / "tests" / "test_scoring.py").write_text(tests.replace('score("tea"), 3)', 'score("tea"), 4)').replace('score("t-e!"), 2)', 'score("t-e!"), 3)'))
        p.git("commit", "-q", "-am", "job one")
        p.git("checkout", "-q", "-b", "ai/two", base)
        (p.root / "tests" / "test_extra.py").write_text("import unittest\nfrom wordgame.scoring import score\n\nclass Extra(unittest.TestCase):\n    def test_tea_is_three(self):\n        self.assertEqual(score('tea'), 3)\n")
        p.git("add", "-A")
        p.git("commit", "-q", "-m", "job two")
        p.git("checkout", "-q", "main")
        rt = p.root / ".orchestrator"
        (rt / "jobs").mkdir(exist_ok=True)
        (rt / "features.json").write_text(json.dumps({"features": [{"id": "word-score", "name": "Word score", "status": "in-progress", "paths": [], "depends_on": []}]}))
        for n, b in ((1, "ai/one"), (2, "ai/two")):
            (rt / "jobs" / f"20261001-000000-feature-{n}.json").write_text(json.dumps({"job_id": f"20261001-000000-feature-{n}", "status": "review-needed", "title": f"Job {n}", "type": "feature-plan", "branch": b, "feature": "word-score"}))
        cls.verify = p.orchestrator("script", "verify_integration.py", "word-score")
        # The same two jobs, as the plan being built (Build the plan): the plan's own check, as its progress card runs it
        from orchestrator import features as feature_store, plan_run
        plan_run.start(rt, ["word-score"], feature_store.load(rt), auto_approve=False)
        cls.plan_id = plan_run.load(rt)["id"]
        cls.verify_plan = p.orchestrator("script", "verify_integration.py", "--plan")

    @classmethod
    def tearDownClass(cls):
        cls.project.cleanup()

    def test_each_branch_passes_alone(self):
        for b in ("ai/one", "ai/two"):
            self.project.git("checkout", "-q", b)
            try:
                self.assertEqual(self.project.run_tests().returncode, 0, b)
            finally:
                self.project.git("checkout", "-q", "main")

    def test_together_they_fail_and_the_result_says_so(self):
        self.assertEqual(self.verify.returncode, 1, self.verify.stdout[-800:])
        result = json.loads((self.project.root / ".orchestrator" / "integration" / "word-score.json").read_text())
        self.assertEqual((result["status"], sorted(result["merged"])), ("test-failed", ["ai/one", "ai/two"]))
        self.assertIn("test_tea_is_three", result["test"]["tail"])

    def test_the_plan_is_checked_as_a_whole_and_a_failing_combination_is_never_offered_to_testers(self):
        self.assertEqual(self.verify_plan.returncode, 1, self.verify_plan.stdout[-800:])
        result = json.loads((self.project.root / ".orchestrator" / "integration" / "plan.json").read_text())
        self.assertEqual((result["status"], sorted(result["merged"])), ("test-failed", ["ai/one", "ai/two"]))
        self.assertNotIn("branch", result)
        self.assertEqual(self.project.git("branch", "--list", f"integration/plan-{self.plan_id}"), "")

    def test_the_checkout_is_untouched(self):
        self.assertEqual(self.project.git("branch", "--show-current"), "main")
        self.assertEqual(self.project.git("status", "--porcelain"), "")
        self.assertEqual(self.project.git("worktree", "list").count("\n"), 0)


class BuilderTestCommandTests(unittest.TestCase):
    """The worker checks which tests the builder ran before it counts a task as done."""

    def run_with(self, behaviour: str):
        project = DummyProject([FREE]).create().fake_models(behaviour)
        self.addCleanup(project.cleanup)
        self.assertEqual(plan_job(project).returncode, 0)
        self.output = action(project, "approve").stdout
        return project, project.job()

    def test_running_the_whole_suite_is_accepted(self):
        # The builder prompt asks for "the complete repository test command"; that covers every planned test.
        project, job = self.run_with("full_suite")
        self.assertEqual(job["status"], "review-needed", job.get("last_error"))
        self.assertEqual(job["completed_task_indices"], [0])

    def test_running_only_an_unrelated_test_makes_the_worker_run_the_projects_tests(self):
        project, job = self.run_with("narrow_tests")
        self.assertIn("The AI ran a narrower set of tests", self.output)  # never counted on the unrelated test alone
        self.assertEqual(job["status"], "review-needed", job.get("last_error"))
        self.assertEqual(job["completed_task_indices"], [0])


if __name__ == "__main__":
    unittest.main()
