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

            # A plan that CREATES a path the spec listed as evidence before it existed (a new product) isn't told it is stale.
            creating = {"summary": "Add the game", "tasks": [{"title": "Create src/old_recovery.py", "creates": ["src/old_recovery.py"], "files": ["src/old_recovery.py"]}]}
            self.assertFalse(any("stale path" in g for g in living_spec.evaluate_context_grounding(creating, verified, root)))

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
                tool_evidence=[{"files": ["src/job_recovery.py"], "text": "Running: cat src/job_recovery.py",
                                "source": "tool_observed", "result": "succeeded"}],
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
        """Commands the provider's stream confirmed succeeded."""
        self.llm._persist_handoff_checkpoint(job_id, self.root, findings=list(lines), inspected=list(lines))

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


def codex_stream(command: str, result: str, output: str = "") -> str:
    """What the Codex CLI prints for one shell tool call: the command, then how it ended, then what it printed."""
    return f"/bin/zsh -lc '{command}' in /work\n {result}:\n{output}"


class AttemptedVersusSucceededInspectionTests(unittest.TestCase):
    """A command that was started, failed, or only appears in the model's own text is not an observation."""

    def capture(self, *chunks):
        import llm

        cap = llm.ToolEventCapture()
        for chunk in chunks:
            cap.feed(chunk)
        return cap

    def test_only_a_command_the_stream_reports_succeeded_is_inspected(self):
        started_only = self.capture("/bin/zsh -lc 'cat pkg/a.py' in /work\n")
        self.assertEqual((started_only.inspected, started_only.reported), ([], []))

        failed = self.capture(codex_stream("cat pkg/missing.py", "exited 1 in 3ms", "cat: pkg/missing.py: No such file or directory\n"))
        self.assertEqual((failed.inspected, failed.reported), ([], []))

        ok = self.capture(codex_stream("cat pkg/a.py", "succeeded in 3ms", "x = 1\n"))
        self.assertEqual(ok.inspected, ["Running: cat pkg/a.py"])

    def test_a_result_arriving_in_a_later_chunk_still_belongs_to_its_command(self):
        cap = self.capture("/bin/zsh -lc 'cat pkg/a.py' in /work\n", " succeeded in 3ms:\nx = 1\n")
        self.assertEqual(cap.inspected, ["Running: cat pkg/a.py"])

    def test_text_a_command_printed_or_a_model_wrote_is_never_evidence(self):
        cap = self.capture(
            codex_stream("cat notes.md", "succeeded in 1ms",
                         "error: pkg/ghost.py not found\nUpdated pkg/ghost.py\nPASS pkg/ghost.py\n"),
            "error: could not read pkg/other.py\n",                       # a failure message
            "Updated the plan to be clearer\n",                           # model narration, not an edit result
            "mcp: server/search started\n",                               # started, never reported
        )
        self.assertEqual(cap.inspected, ["Running: cat notes.md"])
        self.assertEqual(cap.reported, ["Running: cat notes.md"])
        self.assertFalse(any("ghost" in t or "other.py" in t for t in cap.reported + cap.inspected))

    def test_a_successful_existence_check_is_discovery_not_inspection(self):
        for command in ("test -f pkg/a.py", "ls -la pkg/a.py", "stat pkg/a.py", "[ -e pkg/a.py ] && echo yes",
                        "find . -name a.py", "rg --files | head -100", "rg -l shared pkg/a.py", "git ls-files pkg/a.py",
                        "git diff --stat pkg/a.py", "wc -l pkg/a.py", "sed -i 's/a/b/' pkg/a.py", "python3 pkg/a.py"):
            cap = self.capture(codex_stream(command, "succeeded in 1ms"))
            self.assertEqual(cap.inspected, [], command)
            self.assertEqual(len(cap.reported), 1, command)   # still shown to the next model as something that was run

    def test_only_the_part_of_a_command_that_reads_content_counts_and_only_for_its_files(self):
        cap = self.capture(codex_stream("ls pkg/a.py pkg/b.py && test -f pkg/c.py && cat pkg/a.py", "succeeded in 4ms"))
        self.assertEqual(cap.inspected, ["Running: cat pkg/a.py"])
        for command, expected in (
            ("sed -n '1,240p' pkg/a.py", "Running: sed pkg/a.py"),
            ("head -n 20 pkg/a.py pkg/b.py", "Running: head pkg/a.py pkg/b.py"),
            ("rg -n shared pkg/a.py", "Running: rg pkg/a.py"),
            ("git show HEAD:pkg/a.py", "Running: git show pkg/a.py"),
            ("cd pkg && cat a.py 2>&1", "Running: cat a.py"),
        ):
            self.assertEqual(self.capture(codex_stream(command, "succeeded in 1ms")).inspected, [expected], command)

    def test_a_provider_whose_stream_has_no_results_leaves_the_uncertainty(self):
        cap = self.capture("$ cat pkg/a.py\nRunning: cat pkg/b.py\n")
        self.assertEqual(cap.inspected, [])

    def test_grounding_and_spec_evidence_ignore_entries_the_stream_did_not_confirm(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, SHARED)
            entry = {"source": "tool_observed", "files": ["pkg/caller_a.py", "pkg/caller_b.py", "pkg/shared.py"],
                     "text": "Running: cat pkg/caller_a.py pkg/caller_b.py pkg/shared.py"}
            for unconfirmed in ({**entry, "result": "reported"}, dict(entry)):   # recorded as reported, or from before results were kept
                self.assertTrue(living_spec.grounding_gaps(SHARED_PLAN, {}, root, observations=[unconfirmed]))
                spec = living_spec.verify_evidence_paths({"evidence": [{"path": "pkg/shared.py"}]}, root, tool_evidence=[unconfirmed])
                self.assertEqual(spec["evidence"][0]["status"], "discovered_candidate")
            confirmed = {**entry, "result": "succeeded"}
            self.assertEqual(living_spec.grounding_gaps(SHARED_PLAN, {}, root, observations=[confirmed]), [])

    def test_the_real_llm_path_records_only_confirmed_inspection_and_grounding_follows(self):
        import llm

        stream = (
            codex_stream("cat pkg/caller_a.py", "succeeded in 2ms", "from pkg import shared\n")
            + codex_stream("cat pkg/caller_b.py", "exited 1 in 2ms", "cat: pkg/caller_b.py: No such file or directory\n")
            + "/bin/zsh -lc 'cat pkg/shared.py' in /work\n"   # started; the run ended before it reported
        )

        def fake_single(model, prompt, cwd, timeout, role=None, session_id=None, images=None, on_chunk=None, **_options):
            on_chunk(stream)
            return '```json\n{"summary": "done"}\n```'

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, SHARED)
            empty = root / "no-jobs"
            empty.mkdir()
            with patch.object(llm, "JOBS_DIR", empty), patch.object(llm, "INBOX_DIR", empty), \
                 patch.object(llm, "LOGS_DIR", root / "logs"), \
                 patch.object(llm, "_run_llm_single", side_effect=fake_single), \
                 patch.object(llm.AttemptAudit, "recent_cooldowns", return_value={}), \
                 patch.object(llm, "get_prioritized_models", return_value=["claude-opus-4-8"]):
                llm.run_llm("claude-opus-4-8", "plan it", cwd=root, job_id="draft-9", allowed_models=["claude-opus-4-8"])
                seen = llm.current_tool_observations("draft-9", root)

            self.assertEqual([f for o in seen for f in o["files"]], ["pkg/caller_a.py"])
            from orchestrator import living_spec

            gaps = living_spec.grounding_gaps(SHARED_PLAN, {}, root, observations=seen)
            self.assertTrue(any("callers" in g["text"] for g in gaps), gaps)
            # One caller read, one failed, one only started: still short of the two callers shared code needs.
            self.assertEqual(sorted(gaps[0]["inspect"]), ["pkg/caller_b.py"])


class ExistenceChecksDoNotGroundTests(unittest.TestCase):
    def run_stream(self, stream, job_id="draft-7"):
        import llm

        def fake_single(model, prompt, cwd, timeout, role=None, session_id=None, images=None, on_chunk=None, **_options):
            on_chunk(stream)
            return '```json\n{"summary": "done"}\n```'

        with patch.object(llm, "_run_llm_single", side_effect=fake_single), \
             patch.object(llm.AttemptAudit, "recent_cooldowns", return_value={}), \
             patch.object(llm, "get_prioritized_models", return_value=["claude-opus-4-8"]):
            llm.run_llm("claude-opus-4-8", "plan it", cwd=self.root, job_id=job_id, allowed_models=["claude-opus-4-8"])
        return llm.current_tool_observations(job_id, self.root)

    def setUp(self):
        import llm

        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        _repo(self.root, SHARED)
        empty = self.root / "no-jobs"
        empty.mkdir()
        for patcher in (patch.object(llm, "JOBS_DIR", empty), patch.object(llm, "INBOX_DIR", empty),
                        patch.object(llm, "LOGS_DIR", self.root / "logs")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_callers_checked_for_existence_stay_uninspected_until_their_content_is_read(self):
        from orchestrator import living_spec

        exists = (codex_stream("test -f pkg/caller_a.py && ls -la pkg/caller_a.py pkg/caller_b.py", "succeeded in 1ms")
                  + codex_stream("stat pkg/caller_b.py", "succeeded in 1ms"))
        seen = self.run_stream(exists)
        self.assertEqual(seen, [])
        gaps = living_spec.grounding_gaps(SHARED_PLAN, {}, self.root, observations=seen)
        self.assertEqual(sorted(gaps[0]["inspect"]), ["pkg/caller_a.py", "pkg/caller_b.py"])

        # The same callers, actually read: now they are observed and the gap closes.
        read = codex_stream("sed -n '1,80p' pkg/caller_a.py && cat pkg/caller_b.py", "succeeded in 2ms", "from pkg import shared\n")
        seen = self.run_stream(read)
        self.assertEqual(sorted(f for o in seen for f in o["files"]), ["pkg/caller_a.py", "pkg/caller_b.py"])
        self.assertEqual(living_spec.grounding_gaps(SHARED_PLAN, {}, self.root, observations=seen), [])


class TaskLevelFilesTests(unittest.TestCase):
    def test_grounding_reads_task_level_likely_files_and_files_once_each(self):
        from orchestrator import living_spec

        plan = {
            "summary": "Edit things",
            "likely_files": ["./pkg/a.py", "pkg/b.py"],
            "tasks": [
                {"title": "T1", "likely_files": ["pkg/a.py", "/pkg/ghost_one.py"], "files": ["pkg/b.py"]},
                {"title": "T2", "likely_files": ["pkg/ghost_two.py"], "files": ["./pkg/ghost_one.py", "pkg/c.py"]},
                {"title": "T3", "likely_files": "not-a-list", "files": [None, "", 7]},
            ],
        }
        self.assertEqual(
            living_spec._referenced_files(plan, plan["tasks"]),
            ["./pkg/a.py", "pkg/b.py", "/pkg/ghost_one.py", "pkg/ghost_two.py", "pkg/c.py"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            for name in ("a", "b", "c"):
                (root / "pkg" / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
            gaps = living_spec.grounding_gaps(plan, {}, root)
            self.assertEqual([g["kind"] for g in gaps], ["path"])
            text = gaps[0]["text"]
            # Missing files named only at task level are found, each reported once however it was written.
            self.assertIn("ghost_two.py", text)
            self.assertEqual(text.count("ghost_one.py"), 1)

    def test_a_shared_module_named_only_in_a_tasks_likely_files_is_checked(self):
        from orchestrator import living_spec

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _repo(root, SHARED)
            plan = {"summary": "Change the shared function",
                    "tasks": [{"title": "Update shared_fn", "likely_files": ["pkg/shared.py"]}]}
            gaps = living_spec.grounding_gaps(plan, {}, root)
            self.assertTrue(any("callers" in g["text"] for g in gaps), gaps)


class GroundingGapsReachTheBuilderTests(unittest.TestCase):
    GAPS = [
        {"kind": "inspection", "material": True, "inspect": ["pkg/caller_a.py", "pkg/caller_b.py"],
         "text": "Shared module 'pkg/shared.py' has 2 callers (pkg/caller_a.py, pkg/caller_b.py); inspect caller contracts."},
        {"kind": "inspection", "material": False, "inspect": ["orchestrator/dates.py"],
         "text": "Existing candidate(s) with matching functionality found (format_date (orchestrator/dates.py)); inspect before creating duplicates."},
    ]

    def job(self, gaps):
        plan = {"summary": "Change shared_fn", "likely_files": ["pkg/shared.py"], "acceptance_criteria": ["Callers still work"]}
        if gaps is not None:
            plan["grounding_gaps"] = gaps
        return {"job_id": "j-b", "type": "feature-plan", "title": "Change shared_fn", "plan": plan}

    def test_unresolved_gaps_appear_in_the_brief_as_targeted_instructions(self):
        import run_builder

        brief = run_builder.make_brief(self.job(self.GAPS))
        self.assertIn("## Check before building", brief)
        self.assertIn("Before you change the behavior each one affects, read only what it names", brief)
        self.assertIn("inspect caller contracts. (read: pkg/caller_a.py, pkg/caller_b.py)", brief)
        # The hint is kept apart and told never to hold the task up.
        material, _, hints = brief.partition("Hints:")
        self.assertIn("callers", material)
        self.assertNotIn("format_date", material)
        self.assertIn("format_date", hints)
        self.assertIn("Do not stop or ask a question for these", hints)
        self.assertIn("Do not survey the repository", brief)

    def test_a_plan_with_nothing_unresolved_adds_nothing(self):
        import run_builder

        for gaps in (None, []):
            self.assertNotIn("Check before building", run_builder.make_brief(self.job(gaps)))

    def test_the_actual_builder_prompt_carries_the_brief_with_the_gaps(self):
        import run_builder

        captured = {}

        def fake_run_llm(model, prompt, **_kw):
            captured["prompt"] = prompt
            raise RuntimeError("stop after the prompt is built")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job_path = root / "j-b.json"
            job = self.job(self.GAPS)
            job_path.write_text(json.dumps(job), encoding="utf-8")
            with patch.object(run_builder, "run_llm", side_effect=fake_run_llm), \
                 patch.object(run_builder, "OUTPUT_DIR", root / "out"), \
                 patch.object(run_builder, "ROOT", root), \
                 patch.object(run_builder, "require_build_space"), \
                 patch.object(run_builder, "resolve_builder_model", return_value="claude-opus-4-8"):
                with self.assertRaises(RuntimeError):
                    run_builder.run_builder(job_path)
        prompt = captured["prompt"]
        self.assertIn("## Check before building", prompt)
        self.assertLess(prompt.index("### CURRENT TASK ###"), prompt.index("## Check before building"))
        self.assertIn("(read: pkg/caller_a.py, pkg/caller_b.py)", prompt)


if __name__ == "__main__":
    unittest.main()
