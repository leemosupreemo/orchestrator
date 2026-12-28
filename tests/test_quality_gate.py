"""The engineering-quality regression gate against real throwaway Git repositories."""
from __future__ import annotations

import json
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from orchestrator import quality_gate as q


def branchy(name: str, branches: int, indent: str = "") -> str:
    """A function with `branches` if-statements: complexity branches + 1."""
    body = "".join(f"{indent}    if x == {i}:\n{indent}        return {i}\n" for i in range(branches))
    return f"{indent}def {name}(x):\n{body}{indent}    return -1\n"


class GitRepo:
    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files: dict[str, str]) -> None:
        for path, text in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def commit(self, files: dict[str, str], message: str = "change") -> str:
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def close(self) -> None:
        self._tmp.cleanup()


class GateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)
        # Existing debt: a function already over the complexity limit, which the job never touches.
        self.base = self.repo.commit({
            "app/legacy.py": branchy("legacy_dispatch", 30),
            "app/util.py": "def format_label(value):\n    return str(value).strip()\n",
            "app/main.py": "from app.util import format_label\n\n\ndef run():\n    return format_label(1)\n",
            "pyproject.toml": "[project]\nname = \"app\"\n\n[tool.ruff]\nline-length = 100\n",
        }, "base")

    def gate(self, head: str = "HEAD", **kwargs) -> dict:
        return q.evaluate(self.repo.root, self.base, head, **kwargs)

    def ids(self, record: dict) -> list[str]:
        return [f["id"] for f in record["findings"]]


class ExistingDebtTests(GateTestCase):
    def test_untouched_existing_debt_is_not_blamed_on_the_job(self) -> None:
        self.repo.commit({"app/main.py": "from app.util import format_label\n\n\ndef run():\n    return format_label(2)\n"})
        record = self.gate()
        self.assertEqual(record["result"], "passed")
        self.assertEqual(record["blocking"], [])
        self.assertNotIn("complex_function:app/legacy.py:legacy_dispatch", self.ids(record))

    def test_touching_complex_code_without_worsening_it_is_preexisting_and_advisory_free(self) -> None:
        text = branchy("legacy_dispatch", 30).replace("return -1", "return -2")
        self.repo.commit({"app/legacy.py": text})
        record = self.gate()
        found = {f["id"]: f for f in record["findings"]}
        self.assertEqual(found["complex_function:app/legacy.py:legacy_dispatch"]["status"], "preexisting")
        self.assertEqual(record["result"], "passed")


class NewViolationTests(GateTestCase):
    def test_new_complex_function_is_detected_with_location_and_remediation(self) -> None:
        self.repo.commit({"app/rules.py": branchy("score_order", 20)})
        record = self.gate()
        finding = next(f for f in record["findings"] if f["id"] == "complex_function:app/rules.py:score_order")
        self.assertEqual((finding["status"], finding["severity"], finding["line"]), ("new", "medium", 1))
        self.assertEqual(finding["evidence"]["complexity"], 21)
        self.assertTrue(finding["remediation"])
        self.assertEqual(record["result"], "blocked")
        self.assertEqual(record["blocking"], [finding["id"]])

    def test_existing_function_made_more_complex_is_worsened(self) -> None:
        self.repo.commit({"app/util.py": branchy("format_label", 12)})
        record = self.gate()
        finding = next(f for f in record["findings"] if f["id"] == "complex_function:app/util.py:format_label")
        self.assertEqual(finding["status"], "worsened")
        self.assertEqual((finding["evidence"]["complexity_before"], finding["evidence"]["complexity"]), (1, 13))

    def test_methods_are_measured_by_qualified_name(self) -> None:
        self.repo.commit({"app/svc.py": "class Router:\n" + branchy("route", 20, indent="    ")})
        self.assertIn("complex_function:app/svc.py:Router.route", self.ids(self.gate()))

    def test_new_import_cycle_is_detected(self) -> None:
        self.repo.commit({"app/util.py": "from app import main\n\n\ndef format_label(value):\n    return str(value)\n"})
        record = self.gate()
        cycle = next(f for f in record["findings"] if f["kind"] == "import_cycle")
        self.assertEqual(cycle["evidence"]["modules"], ["app.main", "app.util"])
        self.assertEqual(cycle["status"], "new")

    def test_lazy_import_inside_a_function_is_not_a_cycle(self) -> None:
        self.repo.commit({"app/util.py": "def format_label(value):\n    from app import main\n    return str(value)\n"})
        self.assertFalse([f for f in self.gate()["findings"] if f["kind"] == "import_cycle"])

    def test_duplicate_definition_comes_from_cruft_check(self) -> None:
        self.repo.commit({"app/other.py": "def format_label(value):\n    return str(value)\n"})
        finding = next(f for f in self.gate()["findings"] if f["kind"] == "duplicate")
        self.assertEqual((finding["dimension"], finding["status"]), ("duplication", "new"))

    def test_a_definition_moved_to_another_file_is_not_a_duplicate(self) -> None:
        self.repo.commit({"app/util.py": "", "app/labels.py": "def format_label(value):\n    return str(value).strip()\n",
                          "app/main.py": "from app.labels import format_label\n\n\ndef run():\n    return format_label(1)\n"})
        self.assertFalse([f for f in self.gate()["findings"] if f["kind"] == "duplicate"])

    def test_oversized_file_growth_beyond_the_allowance_blocks(self) -> None:
        big = "".join(f"VALUE_{i} = {i}\n" for i in range(1600))
        self.base = self.repo.commit({"app/big.py": big})
        self.repo.commit({"app/big.py": big + "".join(f"EXTRA_{i} = {i}\n" for i in range(120))})
        record = self.gate()
        finding = next(f for f in record["findings"] if f["kind"] == "oversized_file_grew")
        self.assertIn(finding["id"], record["blocking"])


class IntegrityTests(GateTestCase):
    def test_editing_quality_settings_in_a_shared_manifest_blocks(self) -> None:
        self.repo.commit({"pyproject.toml": "[project]\nname = \"app\"\n\n[tool.ruff]\nline-length = 300\n"})
        record = self.gate()
        self.assertEqual(record["result"], "blocked")
        self.assertEqual(record["blocking"], ["quality_config_changed:pyproject.toml:sections"])

    ESLINT = 'import html from "eslint-plugin-html";\nexport default [{ ignores: ["node_modules/", "**/dist/**"] }, { files: ["**/*.js"], plugins: { html }, rules: { "no-undef": "error" } }];\n'

    def first_eslint(self, text: str = ESLINT, path: str = "eslint.config.mjs", also: dict[str, str] | None = None, project: dict[str, str] | None = None) -> list[str]:
        """What blocks when a job adds ESLint settings to a new project. `project` is what else was there before."""
        self.repo.git("checkout", "-q", "main")
        self.repo.git("reset", "-q", "--hard", self.base)
        start = self.repo.commit({"quality-defaults.json": '{"disabled": []}', "README.md": "New", **(project or {})})
        self.repo.commit({path: text, **(also or {})})
        return q.evaluate(self.repo.root, start, "HEAD")["blocking"]

    def test_the_first_eslint_settings_a_project_asked_for_do_not_block(self) -> None:
        self.assertEqual(self.first_eslint(), [])
        self.assertEqual(self.first_eslint('import js from "@eslint/js";\nexport default [js.configs.recommended];\n', "eslint.config.js"), [])

    def test_eslint_settings_that_leave_something_unchecked_or_change_what_was_there_still_block(self) -> None:
        held = ["quality_config_changed:eslint.config.mjs:config"]
        rules = '{ rules: { "no-undef": "error" } }'
        for name, text in {"a rule off": '[{ rules: { "no-undef": "error", "no-unused-vars": "off" } }]', "a rule at 0": '[{ rules: { "no-undef": "error", "no-unused-vars": [0] } }]',
                           "no rule on": "[]", "code left out": f'[{{ ignores: ["src/**"] }}, {rules}]', "everything left out": f'[{{ ignores: ["**"] }}, {rules}]',
                           "computed ignores": f"[{{ ignores: skipped }}, {rules}]", "ignores built from a list": f'[{{ ignores: ["dist", ...more] }}, {rules}]',
                           "rules kept elsewhere": f'[...(await import("./rules.mjs")).default, {rules}]'}.items():
            with self.subTest(name):
                self.assertEqual(self.first_eslint(f"export default {text};\n"), held)
        for name, project in {"not a project with rules": {"quality-defaults.json": "[]"}, "eslint turned off": {"quality-defaults.json": '{"disabled": ["eslint"]}'},
                              "changed, not created": {"eslint.config.mjs": "export default [];"}, "older settings": {".eslintrc.json": "{}"},
                              "settings in package.json": {"package.json": '{"eslintConfig": {}}'},
                              "the owner protects it": {q.CONFIG_FILE: '{"protected": ["eslint.config.*"]}'}}.items():
            with self.subTest(name):
                self.assertEqual(self.first_eslint(project=project), held)
        self.assertEqual(len(self.first_eslint(also={".eslintignore": "src"})), 2, "a second settings file could undo the first")
        self.assertEqual(self.first_eslint(path="web/eslint.config.mjs"), ["quality_config_changed:web/eslint.config.mjs:config"] if q.protected("web/eslint.config.mjs", []) else [])

    def test_editing_other_manifest_sections_does_not_block(self) -> None:
        self.repo.commit({"pyproject.toml": "[project]\nname = \"app2\"\n\n[tool.ruff]\nline-length = 100\n"})
        self.assertEqual(self.gate()["blocking"], [])

    def test_changing_the_gate_settings_blocks_and_does_not_apply_to_this_job(self) -> None:
        self.repo.commit({q.CONFIG_FILE: json.dumps({"complexity_max": 500}), "app/rules.py": branchy("score_order", 20)})
        record = self.gate()
        self.assertIn(f"quality_config_changed:{q.CONFIG_FILE}:config", record["blocking"])
        self.assertIn("complex_function:app/rules.py:score_order", self.ids(record))  # judged by the baseline's rules

    def test_marking_files_generated_in_the_change_does_not_exempt_them(self) -> None:
        self.repo.commit({".gitattributes": "app/rules.py linguist-generated\n", "app/rules.py": branchy("score_order", 20)})
        record = self.gate()
        self.assertIn("complex_function:app/rules.py:score_order", self.ids(record))
        self.assertIn("quality_config_changed:.gitattributes:exemptions", record["blocking"])

    def test_other_gitattributes_edits_such_as_lfs_tracking_do_not_block(self) -> None:
        self.repo.commit({".gitattributes": "*.psd filter=lfs diff=lfs merge=lfs -text\n"})
        self.assertEqual(self.gate()["blocking"], [])

    def test_a_crash_in_another_dimension_keeps_the_integrity_block(self) -> None:
        deep = "def deep():\n    return " + "+".join(["1"] * 30000) + "\n"
        self.repo.commit({"pyproject.toml": "[project]\nname = \"app\"\n\n[tool.ruff]\nline-length = 300\n",
                          "app/deep.py": deep})
        record = self.gate()
        self.assertIn("quality_config_changed:pyproject.toml:sections", record["blocking"])
        self.assertEqual(record["dimensions"]["integrity"]["status"], "checked")
        self.assertEqual(record["dimensions"]["complexity"]["status"], "error")

    def test_when_integrity_cannot_be_checked_the_gate_fails_closed(self) -> None:
        from unittest import mock
        self.repo.commit({"app/rules.py": "def a():\n    return 1\n"})
        with mock.patch.object(q, "integrity_findings", side_effect=RuntimeError("boom")):
            record = self.gate()
        self.assertEqual(record["dimensions"]["integrity"]["status"], "error")
        self.assertEqual(record["result"], "blocked")
        self.assertTrue(record["blocking"][0].startswith("integrity_unverified:"))
        self.assertEqual(self.gate(accepted=record["blocking"])["blocking"], [])  # a person can let it through

    def test_added_suppressions_are_reported(self) -> None:
        self.repo.commit({"app/main.py": "from app.util import format_label  # noqa: F401\n\n\ndef run():\n    return 1  # type: ignore\n"})
        finding = next(f for f in self.gate()["findings"] if f["kind"] == "suppression_added")
        self.assertEqual((finding["severity"], finding["evidence"]["lines"]), ("medium", [1, 5]))

    def test_suppressions_quoted_in_strings_or_prose_are_not_reported(self) -> None:
        self.repo.commit({"app/main.py": 'HELP = "add # noqa to silence it"\n', "docs/guide.md": "Use `# noqa` sparingly.\n"})
        self.assertFalse([f for f in self.gate()["findings"] if f["kind"] == "suppression_added"])

    def test_accepting_a_blocking_finding_clears_the_block(self) -> None:
        self.repo.commit({"pyproject.toml": "[project]\nname = \"app\"\n\n[tool.ruff]\nline-length = 300\n"})
        record = self.gate(accepted=["quality_config_changed:pyproject.toml:sections"])
        self.assertEqual(record["blocking"], [])
        self.assertEqual(record["counts"]["accepted"], 1)


class ExemptionTests(GateTestCase):
    def test_baseline_exclusions_and_generated_files_are_skipped(self) -> None:
        self.base = self.repo.commit({q.CONFIG_FILE: json.dumps({"exclude": ["app/gen/*"]}),
                                      ".gitattributes": "app/proto/* linguist-generated\n",
                                      "app/c.py": "# @generated by a tool\n"})
        self.repo.commit({"app/gen/a.py": branchy("generated_one", 20), "app/proto/b.py": branchy("generated_two", 20),
                          "app/c.py": "# @generated by a tool\n" + branchy("generated_three", 20),
                          "vendor/lib.py": branchy("vendored_one", 20)})
        record = self.gate()
        self.assertFalse([f for f in record["findings"] if f["kind"] == "complex_function"])
        self.assertEqual(record["exempt"], ["app/c.py", "app/gen/a.py", "app/proto/b.py", "vendor/lib.py"])

    def test_tests_are_not_scored_for_complexity(self) -> None:
        self.repo.commit({"tests/test_rules.py": branchy("test_many_cases", 20)})
        self.assertFalse([f for f in self.gate()["findings"] if f["kind"] == "complex_function"])


class ReportingTests(GateTestCase):
    def test_identical_inputs_give_identical_output(self) -> None:
        self.repo.commit({"app/rules.py": branchy("score_order", 20), "app/main.py": "x = 1  # noqa\n"})
        self.assertEqual(json.dumps(self.gate(), sort_keys=True), json.dumps(self.gate(), sort_keys=True))

    def test_unsupported_languages_are_unchecked_not_passed(self) -> None:
        self.repo.commit({"web/app.js": "function scoreOrder(x) { return x; }\n"})
        record = self.gate()
        self.assertEqual(record["dimensions"]["complexity"]["status"], "unchecked")
        self.assertIn(".js", record["dimensions"]["complexity"]["reason"])
        self.assertEqual(record["dimensions"]["lint"]["status"], "unchecked")

    def test_mixed_languages_are_partial(self) -> None:
        self.repo.commit({"web/app.js": "function scoreOrder(x) { return x; }\n", "app/rules.py": "def a():\n    return 1\n"})
        self.assertEqual(self.gate()["dimensions"]["complexity"]["status"], "partial")

    def test_configured_analyzer_compares_actual_diagnostics(self) -> None:
        from orchestrator.test_commands import ExtraTestCommand
        script = ("from pathlib import Path; import sys; "
                  "n=Path('app/main.py').read_text().count('warning'); "
                  "print('app/main.py:10:1: Q01 warning\\n'*n, end=''); sys.exit(bool(n))")
        self.base = self.repo.commit({"app/main.py": "# warning\n"})
        self.repo.commit({"app/main.py": "# warning\n# warning\n"})
        tool = ExtraTestCommand("demo-lint", f"python3 -c \"{script}\"", new_violations_only=True)
        record = self.gate(analyzers=[tool])
        self.assertEqual(record["dimensions"]["lint"]["status"], "checked", record)
        self.assertEqual(record["dimensions"]["lint"]["checks"][0]["baseline"], 1)
        self.assertEqual(record["dimensions"]["lint"]["checks"][0]["result"], 2)
        finding = next(item for item in record["findings"] if item["kind"] == "analyzer_regression")
        self.assertEqual(finding["status"], "worsened")
        self.assertIn(finding["id"], record["blocking"])

    def test_structured_analyzer_normalizes_snapshot_paths_and_reports_severity_growth(self) -> None:
        from orchestrator.test_commands import ExtraTestCommand
        self.base = self.repo.commit({"web/main.ts": "1\n", "eslint_demo.py": """import json
from pathlib import Path

path = Path("main.ts").resolve()
level = int(path.read_text())
print(json.dumps([{"filePath": str(path), "messages": [
    {"ruleId": "demo-rule", "message": "Demo finding", "line": level + 4, "column": 3, "severity": level}
]}]))
"""})
        self.repo.commit({"web/main.ts": "2\n"})
        tool = ExtraTestCommand("demo", "python3 ../eslint_demo.py", cwd="web", new_violations_only=True)
        result = self.gate(analyzers=[tool])
        finding = next(item for item in result["findings"] if item["kind"] == "analyzer_regression")
        self.assertEqual((finding["status"], finding["files"], finding["line"]), ("worsened", ["web/main.ts"], 6))
        self.assertEqual(finding["evidence"]["rule"], "demo-rule")
        self.assertEqual(finding["evidence"]["column"], 3)
        self.assertEqual(finding["evidence"]["analyzer_severity"], "error")
        self.assertIn(finding["id"], result["blocking"])

    def test_unavailable_analyzer_is_reported(self) -> None:
        from orchestrator.test_commands import ExtraTestCommand
        tool = ExtraTestCommand("missing", "false", requires=("command:orchestrator-does-not-exist",))
        report = self.gate(analyzers=[tool])["dimensions"]["lint"]
        self.assertEqual(report["status"], "unchecked")
        self.assertIn("blocked", report["checks"][0]["reason"])

    def test_unparsable_python_is_an_error_not_a_pass(self) -> None:
        self.repo.commit({"app/broken.py": "def broken(:\n"})
        self.assertEqual(self.gate()["dimensions"]["complexity"]["status"], "error")

    def test_gitattributes_diff_disabled_does_not_hide_regressions(self) -> None:
        self.base = self.repo.commit({"app/rules.py": "def simple(x):\n    return x\n"})
        self.repo.commit({".gitattributes": "*.py -diff\n", "app/rules.py": branchy("complex_fn", 21)})
        record = self.gate()
        self.assertEqual(record["result"], "blocked")
        self.assertIn("complex_function", {f["kind"] for f in record["findings"]})

    def test_missing_commits_are_an_error_that_blocks(self) -> None:
        record = q.evaluate(self.repo.root, "0" * 40, "HEAD")
        self.assertEqual(record["result"], "error")
        self.assertEqual(len(record["blocking"]), 1)

    def test_git_failure_is_an_error_not_a_pass(self) -> None:
        def broken(root, args, stdin=None, timeout=60.0):
            if args[0] == "cat-file":
                return 1, b""
            return q._run_git(root, args, stdin, timeout)
        self.repo.commit({"app/rules.py": "def a():\n    return 1\n"})
        record = q.evaluate(self.repo.root, self.base, "HEAD", run=broken)
        self.assertEqual(record["result"], "error")
        self.assertIn("cat-file", record["error"])
        self.assertTrue(record["blocking"])

    def test_bad_settings_are_reported_and_ignored(self) -> None:
        config, problems = q.load_settings(json.dumps({"complexity_max": "lots", "surprise": 1}))
        self.assertEqual(config["complexity_max"], q.DEFAULTS["complexity_max"])
        self.assertEqual(len(problems), 2)

    def test_analyzer_implementation_is_a_protected_input(self) -> None:
        from orchestrator.test_commands import ExtraTestCommand
        self.base = self.repo.commit({"tools/lint.py": "raise SystemExit(1)\n"})
        self.repo.commit({"tools/lint.py": "raise SystemExit(0)\n"})
        record = self.gate(analyzers=[ExtraTestCommand("lint", "python3 tools/lint.py")])
        self.assertIn("quality_config_changed:tools/lint.py:config", record["blocking"])
        self.assertEqual(record["dimensions"]["lint"]["status"], "unchecked")

    def test_a_failed_git_diff_cannot_appear_clean(self) -> None:
        def broken(root, args, stdin=None, timeout=60.0):
            if args[0] == "diff":
                return 1, b""
            return q._run_git(root, args, stdin, timeout)
        self.assertEqual(self.gate(run=broken)["result"], "error")

    def test_answering_the_hold_accepts_its_findings_with_the_reason(self) -> None:
        job = {"quality_gate": {"blocking": ["b:x:y", "a:x:y"], "head": "abc"},
               "quality_hold": {"head": "abc", "blocking": ["b:x:y", "a:x:y"]}}
        self.assertEqual(q.accept(job, "Only one", "t1", ["a:x:y"]), ["a:x:y"])
        self.assertNotIn("answered", job["quality_hold"])  # something still blocks
        self.assertEqual(q.accept(job, "The new rule is intended", "t2"), ["a:x:y", "b:x:y"])
        self.assertEqual(job["quality_accepted"], ["a:x:y", "b:x:y"])
        self.assertEqual(job["quality_hold"]["answered"], "t2")
        self.assertEqual(job["quality_justifications"][-1]["reason"], "The new rule is intended")
        self.assertTrue(q.rejects("Revert it please"))
        self.assertFalse(q.rejects("It is needed for the new linter"))


class WorkerIntegrationTests(GateTestCase):
    """worker_run.run_quality_gate: the shared completion path every job passes through."""

    def run_gate(self, job: dict) -> dict:
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
        import worker_run as worker
        settings = SimpleNamespace(root=self.repo.root, test_commands=[{"name": "ruff", "command": "ruff check .",
                                                                         "new_violations_only": True}])
        with patch.multiple(worker, ROOT=self.repo.root, PROJECT_CONFIG=settings):
            return worker.run_quality_gate(job, "main")

    def test_it_blocks_structural_regressions_and_ignores_forged_job_state(self) -> None:
        self.repo.git("checkout", "-q", "-b", "ai/job")
        head = self.repo.commit({"app/rules.py": branchy("score_order", 20)})
        job = {"quality_base": head, "quality_accepted": ["complex_function:app/rules.py:score_order"],
               "quality_gate": {"version": q.VERSION, "head": head, "result": "passed"}}
        record = self.run_gate(job)
        self.assertIs(job["quality_gate"], record)
        self.assertEqual((record["base"], record["head"], record["result"]), (self.base, head, "blocked"))

    def test_between_task_measurement_cannot_authorize_completion(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        job = {"job_id": "preview", "branch": "main"}
        settings = SimpleNamespace()
        with patch.object(q, "user_state_dir", return_value=self.repo.root / ".orchestrator"):
            q.pin(self.repo.root, job, "main", settings)
            preview = q.runtime_result(self.repo.root, job, "main", settings, final=False)
            self.assertEqual(preview["result"], "passed")
            self.assertEqual(q.hold_reason(self.repo.root, job), "The engineering quality check hasn't run on this work yet.")  # not a failure
            self.assertTrue(q.completion_blocked(self.repo.root, job))
            self.assertEqual(q.runtime_result(self.repo.root, job, "main", settings)["result"], "passed")
            self.assertFalse(q.completion_blocked(self.repo.root, job))

    def test_an_owner_approval_is_only_valid_for_the_evaluated_commit(self) -> None:
        from unittest.mock import patch

        self.repo.git("checkout", "-q", "-b", "ai/job")
        self.repo.commit({"pyproject.toml": "[tool.ruff]\nline-length = 300\n"})
        job = {"job_id": "j1"}
        with patch.object(q, "user_state_dir", return_value=self.repo.root / ".orchestrator"):
            first = self.run_gate(job)
            self.assertEqual(first["result"], "blocked")
            self.assertIn("found something to settle: ", q.hold_reason(self.repo.root, job))  # and it names what
            self.assertFalse(q.accept(job, "   ", "t1", root=self.repo.root))
            self.assertTrue(q.accept(job, "Adopt wider lines", "t2", root=self.repo.root))
            self.assertEqual(self.run_gate(job)["result"], "passed")
            self.assertFalse(q.completion_blocked(self.repo.root, job))
            q.reset_approval(self.repo.root, job)
            self.assertTrue(q.completion_blocked(self.repo.root, job))
            self.assertEqual(self.run_gate(job)["result"], "blocked")
            self.assertTrue(q.accept(job, "Approve only the 300 limit", "t3", root=self.repo.root))
            self.repo.commit({"pyproject.toml": "[tool.ruff]\nline-length = 400\n"})
            self.assertEqual(self.run_gate(job)["result"], "blocked")

    def test_only_a_change_to_the_tests_a_person_must_judge_stops_the_job_and_it_says_which(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        self.repo.git("checkout", "-q", "-b", "job")
        self.repo.commit({"Package.swift": "// swift-tools-version:5.9\n"})
        runtime = self.repo.root / ".orchestrator"
        runtime.mkdir()
        policy = runtime / "project.json"
        config = SimpleNamespace(root=self.repo.root, runtime_dir=runtime)
        lint = [{"name": "lint", "command": "swiftlint"}]
        for n, (before, after, said) in enumerate((
            ({"test_command": None}, {"test_command": "swift test", "backend_test_command": None}, ""),   # what it runs anyway, written down
            ({"test_command": "swift test"}, {"test_command": "swift test", "test_commands": [], "verification_mode": "off"}, ""),
            ({"test_command": None}, {"test_command": "echo ok"}, "test command was none, now echo ok"),   # could stand in for the real tests
            ({"test_command": "swift test"}, {"test_command": None}, "test command was swift test, now none"),
            ({"test_command": "swift test", "test_commands": lint}, {"test_command": "swift test"}, "extra checks was lint (swiftlint), now none"),
        )):
            with self.subTest(after), patch.object(q, "user_state_dir", return_value=runtime):
                job = {"job_id": f"j{n}", "branch": "job"}
                policy.write_text(json.dumps(before))
                q.pin(self.repo.root, job, "main", config)
                policy.write_text(json.dumps(after))
                record = q.runtime_result(self.repo.root, job, "main", config)
                self.assertEqual(bool(record["blocking"]), bool(said))
                self.assertEqual(q.completion_blocked(self.repo.root, job), bool(said))
                if said:
                    self.assertIn(said, q.hold_question(record))

    def test_an_answer_is_a_refusal_only_when_it_says_so(self) -> None:
        for answer, refused in (("revert", True), ("Undo it", True), ("no, put it back", True), ("Not a problem, keep it", False), ("Now correct", False), ("Keep it", False)):
            self.assertEqual(q.rejects(answer), refused, answer)

    def test_approval_cannot_authorize_another_runtime_policy_at_the_same_head(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        self.repo.git("checkout", "-q", "-b", "job")
        runtime = self.repo.root / ".orchestrator"
        runtime.mkdir()
        policy = runtime / "project.json"
        policy.write_text('{"test_command":"test"}')
        config = SimpleNamespace(root=self.repo.root, runtime_dir=runtime)
        job = {"job_id": "j1", "branch": "job"}
        with patch.object(q, "user_state_dir", return_value=runtime):
            q.pin(self.repo.root, job, "main", config)
            self.assertTrue(q.completion_blocked(self.repo.root, job))
            policy.write_text('{"test_command":"replacement A"}')
            job["quality_gate"] = q.runtime_result(self.repo.root, job, "main", config)
            self.assertTrue(q.accept(job, "Approved policy A", "t1", root=self.repo.root))
            self.assertEqual(q.runtime_result(self.repo.root, job, "main", config)["result"], "passed")
            policy.write_text('{"test_command":"replacement B"}')
            self.assertTrue(q.completion_blocked(self.repo.root, job))
            self.assertEqual(q.runtime_result(self.repo.root, job, "main", config)["result"], "blocked")


class MeasurementTests(unittest.TestCase):
    def test_complexity_counts_decisions_but_not_nested_functions(self) -> None:
        source = textwrap.dedent("""
            def outer(a, b):
                if a and b:
                    return [x for x in a if x]
                def inner():
                    if a:
                        return 1
                return 0
        """)
        funcs = q.python_functions(source)
        self.assertEqual(funcs["outer"]["complexity"], 1 + 1 + 1 + 2)   # if, and, comprehension with one condition
        self.assertEqual(funcs["outer.inner"]["complexity"], 2)

    def test_quality_sections(self) -> None:
        self.assertEqual(q.quality_sections("[tool.ruff]\nx = 1\n[project]\nname='a'\n[flake8]\nmax=1\n"),
                         {"[tool.ruff]": "x = 1", "[flake8]": "max=1"})


if __name__ == "__main__":
    unittest.main()
