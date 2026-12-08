import json
import tempfile
import unittest
from pathlib import Path

from orchestrator.model_attempts import AttemptAudit


class AttemptAuditTests(unittest.TestCase):
    def test_shadow_uses_comparable_responses_and_ignores_availability(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempts.jsonl"
            for _ in range(3):
                audit = AttemptAudit(path, "builder", "feature-plan", ["first", "second"])
                audit.record("first", "invalid_json", 1.0)
                audit.record("second", "response_accepted", 1.0)
                audit.record("second", "quota", 1.0)
                audit.record("outside", "response_accepted", 1.0)
            other = AttemptAudit(path, "planner", "feature-plan", ["first"])
            other.record("first", "response_accepted", 1.0)
            other = AttemptAudit(path, "builder", "quick-fix", ["first"])
            other.record("first", "response_accepted", 1.0)
            audit = AttemptAudit(path, "builder", "feature-plan", ["first", "second"])
            audit.finish("first")
            comparison = json.loads(path.read_text().splitlines()[-1])
            self.assertEqual(comparison["recommended_model"], "second")
            self.assertEqual(comparison["actual_model"], "first")
            self.assertEqual(comparison["evidence"], {"first": {"accepted": 0, "total": 3},
                                                       "second": {"accepted": 3, "total": 3}})

    def test_thin_evidence_keeps_the_catalog_pick(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = AttemptAudit(Path(tmp) / "attempts.jsonl", "builder", "feature-plan", ["first", "second"])
            self.assertEqual(audit.recommended, "first")
            self.assertEqual(audit.basis, "insufficient_evidence")

    def test_timeout_cooldown_demotes_timed_out_model_and_clears_on_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempts.jsonl"
            audit = AttemptAudit(path, "planner", "feature", ["flint", "iceman"], workspace="/ws/a")
            audit.record("flint", "timeout", 600.0)
            active = AttemptAudit.recent_cooldowns(path, ["flint", "iceman"], workspace="/ws/a")
            self.assertIn("flint", active)
            self.assertNotIn("iceman", active)
            # Different workspace does not inherit /ws/a's cooldown.
            self.assertEqual(AttemptAudit.recent_cooldowns(path, ["flint", "iceman"], workspace="/ws/b"), {})
            # A later accepted response clears the cooldown.
            audit.record("flint", "response_accepted", 12.0)
            self.assertEqual(AttemptAudit.recent_cooldowns(path, ["flint", "iceman"], workspace="/ws/a"), {})

    def test_run_llm_cooldown_prefers_iceman_and_retries_flint_only_if_exhausted(self):
        import sys
        from unittest import mock
        scripts_dir = str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from orchestrator.scripts import llm, model_registry

        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            logs_dir.mkdir(parents=True)
            attempts_path = logs_dir / "model-attempts.jsonl"
            ws = str(Path(tmp).resolve())
            audit = AttemptAudit(attempts_path, "planner", "feature", ["opencode/flint-40b-free", "opencode/iceman-free"], workspace=ws)
            audit.record("opencode/flint-40b-free", "timeout", 600.0)

            flint_meta = model_registry.heuristic_classify("opencode/flint-40b-free", "opencode")
            iceman_meta = model_registry.heuristic_classify("opencode/iceman-free", "opencode")
            model_map = {flint_meta.id: flint_meta, iceman_meta.id: iceman_meta}
            seen = []

            def fake_single(model, prompt, cwd, timeout, **kw):
                seen.append(model)
                return '{"title":"Ok","tasks":[{"title":"T","likely_files":["a.py"]}]}'

            with mock.patch.object(llm, "LOGS_DIR", logs_dir), \
                 mock.patch.object(llm, "_run_llm_single", side_effect=fake_single), \
                 mock.patch.object(llm, "get_all_models", return_value=[flint_meta, iceman_meta]), \
                 mock.patch.object(llm, "get_model", side_effect=lambda mid: model_map.get(mid)), \
                 mock.patch.object(
                     llm,
                     "get_prioritized_models",
                     side_effect=lambda **kw: [
                         m for m in ["opencode/flint-40b-free", "opencode/iceman-free"]
                         if not kw.get("allowed_models") or m in kw["allowed_models"]
                     ],
                 ), \
                 mock.patch.object(llm, "model_usable", return_value=True):
                # Flint is on cooldown -> Iceman is tried first!
                _out, actual, _sid = llm.run_llm(
                    "opencode/flint-40b-free",
                    "Plan it",
                    cwd=Path(tmp),
                    allowed_models=["opencode/flint-40b-free", "opencode/iceman-free"],
                    role="planner",
                    job_type="feature",
                )
                self.assertEqual(actual, "opencode/iceman-free")
                self.assertEqual(seen, ["opencode/iceman-free"])

                # If only Flint is allowed (alternatives exhausted), Flint is still retried.
                seen.clear()
                _out2, actual2, _sid2 = llm.run_llm(
                    "opencode/flint-40b-free",
                    "Plan it",
                    cwd=Path(tmp),
                    allowed_models=["opencode/flint-40b-free"],
                    role="planner",
                    job_type="feature",
                )
                self.assertEqual(actual2, "opencode/flint-40b-free")
                self.assertEqual(seen, ["opencode/flint-40b-free"])

    def test_structured_handoff_persists_on_success_and_invalidates_on_workspace_change(self):
        import sys
        from unittest import mock
        scripts_dir = str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from orchestrator.scripts import llm

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_dir = root / ".orchestrator" / "jobs"
            jobs_dir.mkdir(parents=True)
            job_file = jobs_dir / "j-handoff.json"
            job_file.write_text(json.dumps({"job_id": "j-handoff", "plan": {"tasks": [{"title": "T1"}]}}))

            with mock.patch.object(llm, "_workspace_identity", return_value=(str(root.resolve()), "abc1234")), \
                 mock.patch.object(llm, "_dirty_workspace_files", return_value=set()):
                llm._persist_handoff_checkpoint(
                    "j-handoff",
                    root,
                    succeeded_model="opencode/iceman-free",
                    role="planner",
                    findings=["Inspected orchestrator/scripts/llm.py"],
                    raw_output='{"research_findings":"Confirmed root cause in llm.py","decisions":["Use AttemptAudit cooldown"],"unresolved_questions":["Check retry budget"]}',
                )
                handoff = llm.build_handoff([], cwd=root, job_id="j-handoff", edits_files=False)
            self.assertIn("opencode/iceman-free", handoff)
            self.assertIn("orchestrator/scripts/llm.py", handoff)
            self.assertIn("unverified", handoff.lower())
            self.assertIn("Use AttemptAudit cooldown", handoff)
            self.assertIn("Check retry budget", handoff)

            # Workspace change invalidates workspace-specific file findings.
            with mock.patch.object(llm, "_find_job_file", return_value=job_file), \
                 mock.patch.object(llm, "_workspace_identity", return_value=("/other/workspace", "def5678")), \
                 mock.patch.object(llm, "_dirty_workspace_files", return_value=set()):
                stale_handoff = llm.build_handoff([], cwd=Path("/other/workspace"), job_id="j-handoff", edits_files=False)
            self.assertIn("invalidated because the workspace changed", stale_handoff)

    def test_targeted_plan_correction_is_scoped_and_deterministic(self):
        import sys
        scripts_dir = str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from orchestrator.scripts import new_job

        plan = {
            "title": "Fix zone checks",
            "acceptance_criteria": ["AC-1: verify textures", "AC-2: verify manifest"],
            "tasks": [{"title": "Add texture check", "likely_files": ["tools/zone_acceptance_checks.py"]}],
            "test_cases": [],
        }
        prompt = new_job.build_targeted_correction_prompt(
            plan,
            tc_problems=["AC-1 and AC-2 lack test cases"],
        )
        self.assertIn("TARGETED PLAN CORRECTION", prompt)
        self.assertIn("AC-1 and AC-2 lack test cases", prompt)
        self.assertNotIn("ORIGINAL REQUEST", prompt)

        patched = new_job.apply_targeted_plan_patch(
            plan,
            {"test_cases": [{"title": "Verify textures", "type": "functionality", "covers": ["AC-1", "AC-2"], "tests": ["tests/test_zone.py"]}]},
        )
        self.assertEqual(patched["title"], "Fix zone checks")
        self.assertEqual(len(patched["tasks"]), 1)
        self.assertEqual(len(patched["test_cases"]), 1)

    def test_workspace_file_listing_excludes_worktrees_and_prompt_deduplicates_sections(self):
        import sys
        scripts_dir = str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from orchestrator.scripts import common, llm

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "main.py").write_text("print(1)\n")
            (root / ".worktrees" / "other").mkdir(parents=True)
            (root / ".worktrees" / "other" / "secret.py").write_text("print(2)\n")
            (root / "node_modules" / "pkg").mkdir(parents=True)
            (root / "node_modules" / "pkg" / "index.js").write_text("x\n")

            scoped = common.list_workspace_files(root)
            self.assertEqual(scoped, ["src/main.py"])
            unscoped = common.list_workspace_files(root, include_excluded=True)
            self.assertIn(".worktrees/other/secret.py", unscoped)

        dup = "\n### HANDOFF ###\nSame note\n"
        out = llm._prepare_attempt_prompt("Base prompt" + dup, dup, Path("."), "planner")
        self.assertEqual(out.count("### HANDOFF ###"), 1)
        self.assertIn("### WORKSPACE SCOPE ###", out)
