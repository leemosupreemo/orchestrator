"""Module boundaries (boundaries.py): the map in the architecture record, its fitness function in the quality gate,
the staleness report, and the planning context agents are given."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from orchestrator import architecture, boundaries as b, quality_gate as q
from tests.test_quality_gate import GitRepo

MAP = {
    "modules": [
        {"name": "core", "responsibility": "Scoring rules and word validation", "paths": ["app/core/**"],
         "public": ["app.core.scoring.score"], "shared": True},
        {"name": "web", "responsibility": "HTTP handlers for the leaderboard", "paths": ["app/web/**"]},
        {"name": "cli", "responsibility": "Command line entry point", "paths": ["app/cli.py"]},
    ],
    "rules": [{"kind": "forbidden", "source": "core", "forbidden": ["web"], "why": "core is reused everywhere"}],
    "invariants": ["Scores are computed only in app.core.scoring."],
}


def record(status: str = "approved", bounds: dict | None = None) -> str:
    return json.dumps({"stack": {"language": "python"}, "chosen": "Python app", "status": status, "version": "1.0",
                       **(MAP if bounds is None else bounds)}, indent=2)


class MapTests(unittest.TestCase):
    def test_normalize_drops_and_reports_rules_that_name_unknown_modules(self) -> None:
        bad = {**MAP, "rules": [*MAP["rules"], {"kind": "forbidden", "source": "core", "forbidden": ["nowhere"]},
                                {"kind": "sideways"}]}
        bounds, problems = b.normalize(bad)
        self.assertEqual(len(bounds["rules"]), 1)
        self.assertEqual(len(problems), 2)
        self.assertEqual(bounds["invariants"], [{"id": "I1", "text": "Scores are computed only in app.core.scoring."}])

    def test_the_most_specific_glob_owns_a_file(self) -> None:
        modules = b.normalize({"modules": [{"name": "all", "paths": ["app/*"]}, {"name": "web", "paths": ["app/web/**"]}]})[0]["modules"]
        self.assertEqual(b.owner("app/web/routes.py", modules), "web")
        self.assertEqual(b.owner("app/main.py", modules), "all")
        self.assertIsNone(b.owner("lib/x.py", modules))

    def test_rule_kinds(self) -> None:
        rules = b.normalize({"modules": [{"name": n, "paths": [f"{n}/**"]} for n in "abc"],
                             "rules": [{"kind": "layers", "layers": ["a", "b", "c"]}, {"kind": "independence", "modules": ["b", "c"]}]})[0]["rules"]
        self.assertIsNone(b.violation("a", "c", rules))           # a higher layer uses a lower one
        self.assertEqual(b.violation("c", "a", rules)["kind"], "layers")
        self.assertEqual(b.violation("b", "c", rules)["kind"], "independence")

    def test_draft_starts_from_the_folders_and_decides_no_rules(self) -> None:
        drafted = b.draft(["app/core/scoring.py", "app/web/routes.py", "app/cli.py", "tests/test_x.py", "README.md"])
        self.assertEqual(sorted(m["name"] for m in drafted["modules"]), ["app", "core", "web"])
        self.assertEqual(drafted["rules"], [])


class RecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)
        self.root = self.repo.root
        self.runtime = self.root / ".orchestrator"
        self.runtime.mkdir()

    def test_saving_a_record_never_overwrites_a_hand_written_architecture_page(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / "docs" / "architecture.md").write_text("# Our architecture\n\nWritten by people.\n")
        architecture.skip(self.root, self.runtime)
        self.assertEqual((self.root / "docs" / "architecture.md").read_text(), "# Our architecture\n\nWritten by people.\n")
        self.assertTrue((self.root / architecture.RECORD_PATH).is_file())

    def test_a_generated_page_is_still_regenerated(self) -> None:
        architecture.skip(self.root, self.runtime)
        page = self.root / "docs" / "architecture.md"
        self.assertIn(architecture.GENERATED_DOC_MARK, page.read_text())
        page.write_text(page.read_text() + "\nstale\n")
        architecture.skip(self.root, self.runtime)
        self.assertNotIn("stale", page.read_text())

    def test_a_proposal_that_says_nothing_about_boundaries_keeps_them_and_a_boundary_change_is_listed(self) -> None:
        current = {**json.loads(record("approved")), "version": "1.0"}
        tweak = {"stack": {"language": "python"}, "chosen": "Python app", "summary": "Add a cache"}
        kept = architecture._keep_boundaries(current, tweak)
        self.assertEqual(kept["modules"], MAP["modules"])
        self.assertFalse(any(line.startswith(("Module ", "Rule ", "Invariant "))
                             for line in architecture.what_changed(current, tweak)))
        revised = architecture._keep_boundaries(current, {**tweak, "invariants": []})
        self.assertEqual(revised["rules"], MAP["rules"])
        self.assertEqual(revised["invariants"], [])
        changed = {**current, "rules": [], "modules": MAP["modules"][:2]}
        lines = architecture.what_changed(current, changed)
        self.assertIn("Module removed: cli", lines)
        self.assertTrue(any(line.startswith("Rule removed: core must not depend on web") for line in lines))

    def test_context_block_tells_every_audience_the_rules_and_invariants(self) -> None:
        (self.root / "docs").mkdir()
        (self.root / architecture.RECORD_PATH).write_text(record("approved"))
        block = architecture.context_block(self.root, "reviewer")
        self.assertIn("Rule: core must not depend on web", block)
        self.assertIn("Invariant: Scores are computed only in app.core.scoring.", block)


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = GitRepo()
        self.addCleanup(self.repo.close)
        self.files = {
            "app/__init__.py": "", "app/core/__init__.py": "", "app/web/__init__.py": "",
            "app/core/scoring.py": "def score(word):\n    return len(word)\n",
            "app/core/legacy.py": "from app.web import routes\n",  # an existing violation: debt, not this job's
            "app/web/routes.py": "from app.core.scoring import score\n",
            "app/cli.py": "from app.core.scoring import score\n",
        }

    def base(self, status: str = "approved", bounds: dict | None = None) -> str:
        return self.repo.commit({**self.files, architecture.RECORD_PATH: record(status, bounds)}, "base")

    def gate(self, base: str) -> dict:
        return q.evaluate(self.repo.root, base, "HEAD")

    def test_a_new_forbidden_dependency_blocks_when_the_architecture_is_approved(self) -> None:
        base = self.base()
        self.repo.commit({"app/core/stats.py": "from app.web.routes import score\n"})
        record_ = self.gate(base)
        finding = next(f for f in record_["findings"] if f["kind"] == "boundary_violation" and f["status"] == "new")
        self.assertEqual((finding["severity"], finding["files"]), ("high", ["app/core/stats.py"]))
        self.assertEqual(record_["blocking"], ["boundary_violation:app/core/stats.py:core->web"])

    def test_an_existing_violation_is_not_blamed_on_the_job(self) -> None:
        base = self.base()
        self.repo.commit({"app/core/scoring.py": "def score(word):\n    return len(word.strip())\n"})
        record_ = self.gate(base)
        findings = [f for f in record_["findings"] if f["kind"] == "boundary_violation"]
        self.assertEqual([(f["status"], f["files"]) for f in findings], [("preexisting", ["app/core/legacy.py"])])
        self.assertFalse(record_["blocking"])
        self.assertEqual(record_["dimensions"]["architecture"]["status"], "checked")

    def test_a_working_assumption_reports_without_blocking(self) -> None:
        base = self.base("provisional")
        self.repo.commit({"app/core/stats.py": "from app.web.routes import score\n"})
        finding = next(f for f in self.gate(base)["findings"] if f["kind"] == "boundary_violation")
        self.assertEqual(finding["severity"], "medium")

    def test_no_map_means_unchecked(self) -> None:
        base = self.base(bounds={"modules": [], "rules": [], "invariants": []})
        self.repo.commit({"app/core/stats.py": "from app.web.routes import score\n"})
        self.assertEqual(self.gate(base)["dimensions"]["architecture"]["status"], "unchecked")

    def test_a_job_that_redefines_the_boundaries_is_stopped(self) -> None:
        base = self.base()
        loosened = {**MAP, "rules": []}
        self.repo.commit({architecture.RECORD_PATH: record("approved", loosened),
                          "app/core/stats.py": "from app.web.routes import score\n"})
        record_ = self.gate(base)
        self.assertIn(f"boundaries_changed:{architecture.RECORD_PATH}:boundaries", record_["blocking"])
        self.assertIn("boundary_violation:app/core/stats.py:core->web", record_["blocking"])  # judged by the baseline's rules

    def test_a_job_that_withdraws_the_approval_is_stopped(self) -> None:
        base = self.base()
        self.repo.commit({architecture.RECORD_PATH: record("provisional"),
                          "app/core/stats.py": "from app.web.routes import score\n"})
        record_ = self.gate(base)
        self.assertIn(f"boundaries_changed:{architecture.RECORD_PATH}:approval", record_["blocking"])
        self.assertIn("boundary_violation:app/core/stats.py:core->web", record_["blocking"])  # still the baseline's approval

    def test_a_job_cannot_approve_a_working_assumption(self) -> None:
        base = self.base("provisional")
        self.repo.commit({architecture.RECORD_PATH: record("approved")})
        self.assertIn(f"boundaries_changed:{architecture.RECORD_PATH}:approval", self.gate(base)["blocking"])

    def test_another_forbidden_import_from_the_same_file_worsens_debt(self) -> None:
        base = self.base()
        self.repo.commit({"app/web/bonus.py": "POINTS = 10\n", "app/core/legacy.py":
                          "from app.web import bonus, routes\n"})
        record_ = self.gate(base)
        finding = next(f for f in record_["findings"] if f["kind"] == "boundary_violation")
        self.assertEqual(finding["status"], "worsened")
        self.assertEqual(finding["evidence"]["imports"], ["app/web/bonus.py"])
        self.assertIn(finding["id"], record_["blocking"])

    def test_boundary_rules_can_cover_tests_even_when_only_tests_change(self) -> None:
        bounds = {**MAP, "modules": [*MAP["modules"], {"name": "tests", "paths": ["tests/**"]}],
                  "rules": [{"kind": "forbidden", "source": "tests", "forbidden": ["web"]}]}
        base = self.base(bounds=bounds)
        self.repo.commit({"tests/test_scoring.py": "from app.web import routes\n"})
        self.assertIn("boundary_violation:tests/test_scoring.py:tests->web", self.gate(base)["blocking"])

    def test_unanalyzed_languages_make_the_check_partial(self) -> None:
        base = self.base()
        self.repo.commit({"app/core/stats.py": "x = 1\n", "app/web/view.js": "export const x = 1;\n"})
        dims = self.gate(base)["dimensions"]
        self.assertEqual(dims["architecture"]["status"], "partial")
        self.assertIn(".js", dims["architecture"]["reason"])

    def test_invalid_rules_are_reported_and_valid_rules_still_enforce(self) -> None:
        base = self.base(bounds={**MAP, "rules": [*MAP["rules"], {"kind": "forbidden", "source": "missing",
                                                                 "forbidden": ["web"]}]})
        self.repo.commit({"app/core/stats.py": "from app.web import routes\n"})
        verdict = self.gate(base)
        self.assertIn("boundary_violation:app/core/stats.py:core->web", verdict["blocking"])
        dimension = verdict["dimensions"]["architecture"]
        self.assertEqual(dimension["status"], "partial")
        self.assertIn("unknown modules: missing", dimension["reason"])

    def test_editing_the_rest_of_the_record_does_not_block(self) -> None:
        base = self.base()
        text = json.loads(record("approved"))
        text["summary"] = "A note"
        self.repo.commit({architecture.RECORD_PATH: json.dumps(text)})
        self.assertEqual(self.gate(base)["blocking"], [])


class ReportAndContextTests(unittest.TestCase):
    files = ["app/core/scoring.py", "app/core/legacy.py", "app/web/routes.py", "app/cli.py", "app/stray.py",
             "tests/test_scoring.py"]
    sources = {"app/core/scoring.py": "def score(word):\n    return len(word)\n",
               "app/core/legacy.py": "from app.web import routes\n",
               "app/web/routes.py": "from app.core.scoring import score\n",
               "app/cli.py": "from app.core.scoring import score\n", "app/stray.py": "",
               "tests/test_scoring.py": "from app.core.scoring import score\n"}

    def test_report_shows_drift_without_changing_the_map(self) -> None:
        bounds = b.normalize({**MAP, "modules": [*MAP["modules"], {"name": "ghost", "paths": ["app/ghost/**"]}]})[0]
        result = b.report(bounds, self.files, self.sources)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["unowned"], ["app/stray.py"])  # tests/ is outside the map here: not source anyone owns
        self.assertEqual(result["empty_modules"], ["ghost"])
        self.assertEqual([(v["from"], v["to"]) for v in result["violations"]], [("core", "web")])

    def test_the_context_names_the_owner_its_limits_callers_tests_and_invariants(self) -> None:
        bounds = b.normalize(MAP)[0]
        from orchestrator import import_graph
        graph, paths = import_graph.import_graph(self.sources), b.python_paths(list(self.sources))
        text = b.context(bounds, "Change how scoring rules count long words",
                         edges=b.module_edges(graph, paths, bounds["modules"]),
                         tests=b.tests_by_module(graph, paths, bounds["modules"]),
                         reuse=[{"name": "score", "path": "app/core/scoring.py", "line": 1}])
        self.assertIn("### Likely owner: core", text)
        self.assertIn("Must not depend on: web", text)
        self.assertIn("Used by: cli, web", text)
        self.assertIn("tests/test_scoring.py", text)
        self.assertIn("Scores are computed only in app.core.scoring.", text)
        self.assertIn("`score` (app/core/scoring.py:1)", text)
        self.assertLessEqual(len(text), b.MAX_CONTEXT_CHARS + 2)

    def test_files_the_plan_names_outweigh_words(self) -> None:
        ranked = b.rank_modules(b.normalize(MAP)[0]["modules"], "scoring words", ["app/web/routes.py", "app/web/views.py"])
        self.assertEqual(ranked[0][1], "web")

    def many_invariants(self) -> dict:
        invariants = [f"Rule {n}: audit logging of area{n} changes stays append-only." for n in range(1, 21)]
        invariants[17] = "Exports of leaderboard data never include private player emails."
        return {**b.normalize(MAP)[0], "invariants": [{"id": f"I{n}", "text": t} for n, t in enumerate(invariants, 1)]}

    def test_few_invariants_are_all_shown_in_their_own_order(self) -> None:
        bounds = {**b.normalize(MAP)[0], "invariants": [{"id": "a", "text": "First rule."}, {"id": "b", "text": "Second rule."}]}
        self.assertEqual(b.relevant_invariants(bounds["invariants"], "anything"), ["First rule.", "Second rule."])

    def test_an_invariant_recorded_late_is_shown_to_the_change_it_governs(self) -> None:
        bounds = self.many_invariants()
        text = b.context(bounds, "Add a CSV export of the leaderboard")
        self.assertIn("never include private player emails", text)
        self.assertEqual(text.count("- Rule "), b.MAX_SHOWN_INVARIANTS - 1)
        shown = b.relevant_invariants(bounds["invariants"], "Add a CSV export of the leaderboard")
        self.assertEqual(len(shown), b.MAX_SHOWN_INVARIANTS)
        self.assertEqual(shown, [i["text"] for i in bounds["invariants"] if i["text"] in shown])  # their own order

    def test_files_the_plan_names_also_bring_their_invariants(self) -> None:
        bounds = self.many_invariants()
        shown = b.relevant_invariants(bounds["invariants"], "Tidy up", ["app/leaderboard/exports.py"])
        self.assertIn("Exports of leaderboard data never include private player emails.", shown)

    def test_a_request_matching_nothing_keeps_the_earliest_invariants(self) -> None:
        bounds = self.many_invariants()
        shown = b.relevant_invariants(bounds["invariants"], "zzzz qqqq")
        self.assertEqual(shown, [i["text"] for i in bounds["invariants"][:b.MAX_SHOWN_INVARIANTS]])

    def test_no_map_no_context(self) -> None:
        self.assertEqual(b.context({"modules": []}, "anything"), "")

    def test_plan_files_collects_task_files(self) -> None:
        plan = {"likely_files": ["a.py"], "tasks": [{"likely_files": ["b.py", "a.py"]}, "junk"]}
        self.assertEqual(b.plan_files(plan), ["a.py", "b.py"])


if __name__ == "__main__":
    unittest.main()
