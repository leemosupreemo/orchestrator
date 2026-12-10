import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
if str(ROOT_DIR / "orchestrator" / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "orchestrator" / "scripts"))


class ContextGroundedDecisionMakingTests(unittest.TestCase):
    def test_1_existing_implementation_discovered_before_proposing_new_one(self):
        from orchestrator import living_spec, reuse_brief

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "orchestrator").mkdir()
            (root / "orchestrator" / "recovery_helper.py").write_text(
                "def recover_interrupted_job(job_id: str) -> bool:\n    return True\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
            plan = {
                "summary": "Create new recovery helper for interrupted jobs",
                "new_files": ["orchestrator/new_recovery.py"],
                "likely_files": ["orchestrator/new_recovery.py"],
                "tasks": [{"title": "Create orchestrator/new_recovery.py", "creates": ["orchestrator/new_recovery.py"], "description": "Add helper to recover interrupted job state"}],
            }
            spec = {"raw_input": "Add helper to recover interrupted job state"}
            # Planner receives reuse candidates via boundaries.planning_block before material implementation decisions.
            from orchestrator import boundaries
            planner_block = boundaries.planning_block(root, "recover interrupted job")
            self.assertIn("recover_interrupted_job", planner_block)

            gaps = living_spec.evaluate_context_grounding(plan, spec, root)
            self.assertTrue(any("recover_interrupted_job" in g for g in gaps), gaps)

            # Unrelated similar name must NOT block an otherwise valid plan editing an existing file.
            valid_plan = {
                "summary": "Update orchestrator/recovery_helper.py",
                "likely_files": ["orchestrator/recovery_helper.py"],
                "tasks": [{"title": "Extend recover_interrupted_job", "files": ["orchestrator/recovery_helper.py"]}],
            }
            self.assertEqual(living_spec.evaluate_context_grounding(valid_plan, spec, root), [])

            # Declaring one legitimate new file must NOT excuse another invalid/missing file reference.
            mixed_plan = {
                "summary": "Create new file orchestrator/new_ok.py and edit missing file",
                "new_files": ["orchestrator/new_ok.py"],
                "likely_files": ["orchestrator/new_ok.py", "orchestrator/missing_bad.py"],
                "tasks": [{"title": "Create new_ok.py", "creates": ["orchestrator/new_ok.py"], "files": ["orchestrator/new_ok.py", "orchestrator/missing_bad.py"]}],
            }
            mixed_gaps = living_spec.evaluate_context_grounding(mixed_plan, spec, root)
            self.assertTrue(any("missing_bad.py" in g for g in mixed_gaps), mixed_gaps)
            self.assertFalse(any("new_ok.py" in g for g in mixed_gaps), mixed_gaps)

    def test_2_and_3_file_or_function_name_and_stale_replacement_require_inspection(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "job_recovery.py").write_text("def resume_job():\n    pass\n", encoding="utf-8")

            # Even if model JSON sets inspected=True or mentions candidate name, without tool_evidence it is NOT observed_fact.
            spec = {
                "evidence": [
                    {"path": "src/old_recovery.py", "kind": "code", "note": "Handles recovery"},
                    {"path": "src/job_recovery.py", "kind": "code", "note": "Mentioned", "inspected": True},
                ],
            }
            verified = living_spec.verify_evidence_paths(spec, root)
            self.assertEqual(len(verified["stale_references"]), 1)
            self.assertFalse(verified["stale_references"][0]["inspected"])
            self.assertEqual(verified["evidence"][0]["status"], "discovered_candidate")
            self.assertFalse(verified["evidence"][0]["inspected"])
            self.assertEqual(verified["assumptions"][-1]["status"], "unverified_candidate")

            # Plan mentioning replacement resume_job without tool_evidence is STILL flagged as ungrounded.
            plan = {"summary": "Replace src/old_recovery.py with resume_job", "tasks": [{"title": "Call resume_job in src/old_recovery.py", "files": ["src/old_recovery.py"]}]}
            gaps = living_spec.evaluate_context_grounding(plan, verified, root)
            self.assertTrue(any("stale path" in g for g in gaps), gaps)

            # An entry nothing marks as a tool observation (a model's own list of files) never establishes it...
            untagged = living_spec.verify_evidence_paths(
                {"evidence": [{"path": "src/job_recovery.py", "kind": "code"}]}, root,
                tool_evidence=[{"files": ["src/job_recovery.py"], "text": "I read src/job_recovery.py", "source": "model_conclusion"}],
            )
            self.assertEqual(untagged["evidence"][0]["status"], "discovered_candidate")
            # ...nor does the model labelling its own evidence as a PRD, architecture note or test.
            labelled = living_spec.verify_evidence_paths(
                {"evidence": [{"path": "src/job_recovery.py", "kind": "prd"}, {"path": "src/job_recovery.py", "kind": "test"}]}, root,
            )
            self.assertTrue(all(e["status"] == "discovered_candidate" and not e["inspected"] for e in labelled["evidence"]))

            # Once a tool event actually records inspecting src/job_recovery.py, it becomes observed_fact.
            verified_obs = living_spec.verify_evidence_paths(
                spec, root,
                tool_evidence=[{"files": ["src/job_recovery.py"], "text": "Running: cat src/job_recovery.py", "source": "tool_observed"}],
            )
            obs_entry = next(e for e in verified_obs["evidence"] if e.get("path") == "src/job_recovery.py")
            self.assertEqual(obs_entry["status"], "observed_fact")
            self.assertTrue(obs_entry["inspected"])

    def test_4_ui_change_retains_surrounding_design_context(self):
        from orchestrator import design_system

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "design-system.md").write_text(
                "# Design\nUse `.btn.primary` and `--accent` tokens.\n",
                encoding="utf-8",
            )
            block = design_system.context_block(
                root, "builder",
                job={"type": "feature", "raw_input": "Update the job hero button layout"},
                changed_files=["orchestrator/web/static/app.js"],
            )
            self.assertIn(".btn.primary", block)

    def test_5_shared_module_change_checks_affected_callers(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "shared.py").write_text("def shared_fn():\n    return 1\n", encoding="utf-8")
            (root / "pkg" / "caller_a.py").write_text("from pkg import shared\n", encoding="utf-8")
            (root / "pkg" / "caller_b.py").write_text("from pkg import shared\n", encoding="utf-8")

            # Even a small 1-task, 1-file edit to a shared module (>= 2 callers) flags caller inspection.
            plan = {
                "summary": "Update shared_fn return value",
                "likely_files": ["pkg/shared.py"],
                "tasks": [{"title": "T1", "files": ["pkg/shared.py"]}],
            }
            gaps = living_spec.evaluate_context_grounding(plan, {}, root)
            self.assertTrue(any("callers" in g for g in gaps), gaps)

    def test_6_and_7_repo_changes_invalidate_stale_observations_and_fallback_separates_facts(self):
        from orchestrator.scripts import llm

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True, capture_output=True)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)

            jobs_dir = root / ".orchestrator" / "jobs"
            jobs_dir.mkdir(parents=True)
            jpath = jobs_dir / "j-cg.json"
            jpath.write_text(json.dumps({"job_id": "j-cg", "plan": {"tasks": [{"title": "T1"}]}}), encoding="utf-8")

            with patch.object(llm, "JOBS_DIR", jobs_dir):
                llm._persist_handoff_checkpoint(
                    "j-cg", root,
                    findings=["Edited src/a.py", "Edited src/b.py"],
                    raw_output='{"confirmed_findings": ["Model thinks src/a.py is safe"]}',
                    reuse_candidates=["helper_b (src/b.py)"],
                    integration_points=["caller_b imports src/b.py"],
                )
                handoff_builder = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=True, independent_review=False)
                self.assertIn("Observed tool evidence:", handoff_builder)
                self.assertIn("Prior model conclusions (unverified", handoff_builder)
                self.assertIn("Reuse candidates:", handoff_builder)
                self.assertIn("Affected integration points:", handoff_builder)

                # Independent reviewer does NOT receive unverified model conclusions.
                handoff_rev = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=False, independent_review=True)
                self.assertIn("Observed tool evidence:", handoff_rev)
                self.assertNotIn("Model thinks src/a.py is safe", handoff_rev)

                # Modifying src/a.py invalidates observations referencing src/a.py while keeping src/b.py valid.
                (root / "src" / "a.py").write_text("x = 99\n", encoding="utf-8")
                handoff_after_dirty = llm.build_handoff([("m1", "timed out")], cwd=root, job_id="j-cg", edits_files=True)
                self.assertNotIn("Edited src/a.py", handoff_after_dirty)
                self.assertIn("Edited src/b.py", handoff_after_dirty)

    def test_8_and_9_and_10_small_localized_change_and_grounded_completion(self):
        from orchestrator import acceptance, living_spec, oversight

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

            # Small localized change (1 task, 1 existing file) does NOT trigger exhaustive caller sweeps.
            plan = {
                "summary": "Return 2 in app.py",
                "likely_files": ["app.py"],
                "tasks": [{"title": "Update return value", "files": ["app.py"]}],
            }
            self.assertEqual(living_spec.evaluate_context_grounding(plan, {}, root), [])

            # Sufficiently grounded and verified job completes with zero gaps.
            job = {
                "job_id": "j-cg-done",
                "status": "review-needed",
                "raw_input": "Return 2 in app.py",
                "spec": {"functional_requirements": [{"id": "FR-1", "text": "Return 2 in app.py", "provenance": "explicit"}]},
                "plan": plan,
            }
            living_spec.ensure_intent_baseline(job)
            job["review_outcome"] = {"verdict": "approve", "criteria": oversight.criteria_fingerprint(job), "reviewed_commit": "c1"}
            job["outcome_verification"] = [{
                "id": "FR-1", "text": "Return 2 in app.py", "status": "met",
                "evidence": "verified by test_app.py:5", "evidence_kind": "observed", "reviewed_commit": "c1",
            }]
            self.assertEqual(acceptance.missing_completion_evidence(job, head="c1"), [])


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _repo(root: Path, files: dict[str, str]) -> None:
    _git(root, "init")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "Test")
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / ".orchestrator").mkdir(exist_ok=True)
    (root / ".gitignore").write_text(".orchestrator/\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")


SHARED = {
    "pkg/__init__.py": "",
    "pkg/shared.py": "def shared_fn():\n    return 1\n",
    "pkg/caller_a.py": "from pkg import shared\n",
    "pkg/caller_b.py": "from pkg import shared\n",
}
SHARED_PLAN = {
    "summary": "Change shared_fn's return value; update caller_a.py and caller_b.py accordingly",
    "likely_files": ["pkg/shared.py"],
    "tasks": [{"title": "Update shared_fn", "files": ["pkg/shared.py"],
               "description": "Callers pkg/caller_a.py and pkg/caller_b.py are updated to match"}],
}


class GroundedDiscoveryTests(unittest.TestCase):
    """Grounding rests on current tool observations from this planning attempt, never on what a plan or model says."""

    def setUp(self):
        import llm
        import new_job

        self.llm, self.new_job = llm, new_job
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        empty_jobs = self.root / "no-jobs"
        empty_jobs.mkdir()
        for patcher in (patch.object(llm, "JOBS_DIR", empty_jobs), patch.object(llm, "INBOX_DIR", empty_jobs),
                        patch.object(new_job, "ROOT", self.root)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def observe(self, job_id, *lines):
        self.llm._persist_handoff_checkpoint(job_id, self.root, findings=list(lines))

    def check(self, plan, job_id="draft-1", spec=None):
        return self.new_job.grounding_check(plan, spec, job_id)

    def test_fresh_observations_reach_a_new_jobs_planning_and_corrective_paths(self):
        _repo(self.root, SHARED)
        # A new job has no job file yet: its planning evidence lives in the draft checkpoint.
        gaps, before = self.check(SHARED_PLAN)
        self.assertTrue(any("callers" in g["text"] for g in gaps), gaps)
        self.assertEqual({g["kind"] for g in gaps}, {"inspection"})
        self.assertEqual(sorted(gaps[0]["inspect"]), ["pkg/caller_a.py", "pkg/caller_b.py"])

        # The unchanged snapshot is recognizably unchanged, so it is not judged a second time.
        self.assertEqual(self.check(SHARED_PLAN)[1], before)

        # The corrective revision inspects the callers; the very next check sees it and the gap is gone.
        self.observe("draft-1", "Running: cat pkg/caller_a.py", "Running: cat pkg/caller_b.py")
        gaps, after = self.check(SHARED_PLAN)
        self.assertEqual(gaps, [])
        self.assertNotEqual(after, before)

    def test_naming_a_caller_or_a_file_is_not_inspecting_it(self):
        _repo(self.root, SHARED)
        # SHARED_PLAN names both callers in its summary and task text; that never establishes a look at them.
        self.assertTrue(self.check(SHARED_PLAN)[0])
        # A model's own claims (conclusions, a self-reported file list) are not observations either.
        self.llm._persist_handoff_checkpoint(
            "draft-1", self.root,
            raw_output=json.dumps({"confirmed_findings": ["pkg/caller_a.py and pkg/caller_b.py are fine"],
                                   "tasks": [{"likely_files": ["pkg/caller_a.py", "pkg/caller_b.py"]}]}),
        )
        self.assertEqual(self.llm.current_tool_observations("draft-1", self.root), [])
        self.assertTrue(self.check(SHARED_PLAN)[0])
        # One caller looked at is not enough for shared code; two is.
        self.observe("draft-1", "Running: cat pkg/caller_a.py")
        self.assertTrue(self.check(SHARED_PLAN)[0])
        self.observe("draft-1", "Running: cat pkg/caller_b.py")
        self.assertEqual(self.check(SHARED_PLAN)[0], [])

    def test_a_provider_with_no_inspection_evidence_keeps_the_uncertainty_without_blocking(self):
        _repo(self.root, SHARED)
        gaps, _ = self.check(SHARED_PLAN)
        # Unverified discovery is carried on the plan; only a missing path is a defect worth asking the person about.
        self.assertTrue(gaps)
        self.assertTrue(all(g["kind"] == "inspection" for g in gaps))
        missing, _ = self.check({"summary": "Edit it", "likely_files": ["pkg/nope.py"], "tasks": [{"title": "T", "files": ["pkg/nope.py"]}]})
        self.assertEqual([g["kind"] for g in missing], ["path"])

    def test_stale_observations_cannot_authorize_a_decision(self):
        _repo(self.root, SHARED)
        self.observe("draft-1", "Running: cat pkg/caller_a.py", "Running: cat pkg/caller_b.py")
        self.assertEqual(self.check(SHARED_PLAN)[0], [])

        # A caller changes after it was inspected: that observation no longer counts, the other still does.
        (self.root / "pkg" / "caller_a.py").write_text("from pkg import shared\nshared.shared_fn()\n", encoding="utf-8")
        remaining = self.llm.current_tool_observations("draft-1", self.root)
        self.assertEqual([f for o in remaining for f in o["files"]], ["pkg/caller_b.py"])
        gaps, _ = self.check(SHARED_PLAN)
        self.assertTrue(any("callers" in g["text"] for g in gaps), gaps)
        self.assertEqual(gaps[0]["inspect"], ["pkg/caller_a.py"])

        # A new revision invalidates everything observed at the old one.
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-m", "caller_a changed")
        self.assertEqual(self.llm.current_tool_observations("draft-1", self.root), [])

        # Re-inspecting refreshes only what is needed.
        self.observe("draft-1", "Running: cat pkg/caller_a.py", "Running: cat pkg/caller_b.py")
        self.assertEqual(self.check(SHARED_PLAN)[0], [])

    def test_spec_evidence_status_follows_current_observations(self):
        _repo(self.root, SHARED)
        spec = {"evidence": [{"path": "pkg/shared.py", "kind": "code"}]}
        plan = {"summary": "x", "likely_files": ["pkg/shared.py"], "tasks": [{"title": "T", "files": ["pkg/shared.py"]}]}
        self.check(plan, spec=spec)
        self.assertEqual(spec["evidence"][0]["status"], "discovered_candidate")
        self.observe("draft-1", "Running: cat pkg/shared.py")
        self.check(plan, spec=spec)
        self.assertEqual(spec["evidence"][0]["status"], "observed_fact")
        (self.root / "pkg" / "shared.py").write_text("def shared_fn():\n    return 2\n", encoding="utf-8")
        self.check(plan, spec=spec)
        self.assertEqual(spec["evidence"][0]["status"], "discovered_candidate")

    def test_existing_functionality_is_considered_before_a_duplicate_helper_in_an_existing_or_new_file(self):
        _repo(self.root, {
            "orchestrator/recovery_helper.py": "def recover_interrupted_job(job_id):\n    return True\n",
            "orchestrator/other.py": "def unrelated():\n    return 1\n",
        })
        in_existing_file = {
            "summary": "Handle interrupted jobs",
            "likely_files": ["orchestrator/other.py"],
            "tasks": [{"title": "Add a helper", "files": ["orchestrator/other.py"],
                       "description": "Add helper to recover interrupted job state"}],
        }
        gaps, _ = self.check(in_existing_file)
        self.assertTrue(any("recover_interrupted_job" in g["text"] for g in gaps), gaps)
        self.assertEqual(gaps[0]["inspect"], ["orchestrator/recovery_helper.py"])

        in_new_file = {
            "summary": "Create new recovery helper for interrupted jobs",
            "new_files": ["orchestrator/new_recovery.py"],
            "likely_files": ["orchestrator/new_recovery.py"],
            "tasks": [{"title": "Create orchestrator/new_recovery.py", "creates": ["orchestrator/new_recovery.py"],
                       "description": "Add helper to recover interrupted job state"}],
        }
        self.assertTrue(any("recover_interrupted_job" in g["text"] for g in self.check(in_new_file)[0]))

        # Once the candidate has actually been looked at, the planner may extend, replace or create: no further gap.
        self.observe("draft-1", "Running: cat orchestrator/recovery_helper.py")
        self.assertEqual(self.check(in_existing_file)[0], [])
        self.assertEqual(self.check(in_new_file)[0], [])

    def test_an_unrelated_name_does_not_block_valid_work(self):
        _repo(self.root, {
            "orchestrator/recovery_helper.py": "def recover_interrupted_job(job_id):\n    return True\n",
            "orchestrator/dates.py": "def format_date(d):\n    return str(d)\n",
            "orchestrator/other.py": "def unrelated():\n    return 1\n",
        })
        plan = {
            "summary": "Show invoice totals",
            "likely_files": ["orchestrator/other.py"],
            "tasks": [{"title": "Add a helper", "files": ["orchestrator/other.py"],
                       "description": "Add helper to format invoice totals"}],
        }
        # `format` matches format_date by one word only: a hint at most, never a block.
        self.assertEqual(self.check(plan)[0], [])

    def test_a_small_localized_change_reads_nothing_broad(self):
        files = {f"mods/m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(40)}
        files["app.py"] = "def run():\n    return 1\n"
        _repo(self.root, files)
        plan = {"summary": "Return 2 in app.py", "likely_files": ["app.py"],
                "tasks": [{"title": "Update return value", "files": ["app.py"], "description": "Change run() to return 2"}]}
        from orchestrator import import_graph, reuse_brief

        with patch.object(reuse_brief, "index", side_effect=AssertionError("no repository-wide definition scan")), \
             patch.object(import_graph, "import_graph", wraps=import_graph.import_graph) as graph:
            self.assertEqual(self.check(plan)[0], [])
        # The only source read is the target itself: nothing imports it, so no other file is opened.
        self.assertTrue(all(len(c.args[0]) <= 1 for c in graph.call_args_list), graph.call_args_list)

    def test_callers_are_found_among_candidates_not_by_reading_the_whole_tree(self):
        files = dict(SHARED)
        files.update({f"mods/m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(40)})
        _repo(self.root, files)
        from orchestrator import import_graph

        with patch.object(import_graph, "import_graph", wraps=import_graph.import_graph) as graph:
            self.assertTrue(self.check(SHARED_PLAN)[0])
        # shared.py plus the two files that name it: three sources, however large the project is.
        self.assertEqual([len(c.args[0]) for c in graph.call_args_list], [3])

    def test_a_resolved_gap_does_not_open_another_correction_cycle(self):
        import common

        _repo(self.root, SHARED)
        budget: dict = {}
        gaps, snapshot = self.check(SHARED_PLAN)
        self.assertTrue(gaps)
        common.start_correction_attempt(budget, kind="replan", blocking_ids=[g["text"] for g in gaps])
        self.observe("draft-1", "Running: cat pkg/caller_a.py", "Running: cat pkg/caller_b.py")  # the targeted inspection
        refreshed, refreshed_snapshot = self.check(SHARED_PLAN)
        self.assertNotEqual(refreshed_snapshot, snapshot)
        self.assertEqual(refreshed, [])
        common.record_correction_iteration(budget, kind="replan", blocking_ids=[g["text"] for g in refreshed])
        # Nothing is left to correct, so nothing asks for another attempt.
        self.assertEqual(self.check(SHARED_PLAN)[0], [])


if __name__ == "__main__":
    unittest.main()
