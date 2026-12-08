from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "orchestrator" / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orchestrator.quality import (  # noqa: E402
    AnalyzerAvailability,
    InterventionLevel,
    QualityStatus,
    build_reuse_context,
    capture_baseline,
    evaluate_candidate,
    format_reuse_context_markdown,
)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(repo: Path, files: dict[str, str]) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


@pytest.fixture
def evidence_env(tmp_path, monkeypatch):
    ev_dir = tmp_path / "trusted_evidence"
    monkeypatch.setenv("ORCHESTRATOR_EVIDENCE_DIR", str(ev_dir))
    return ev_dir


def test_reuse_context_discovers_existing_implementations_callers_and_tests(tmp_path):
    repo = _init_repo(tmp_path / "reuse_repo", {
        ".orchestrator/architecture.json": json.dumps({
            "version": "1.0",
            "modules": [
                {
                    "name": "billing",
                    "paths": ["src/billing"],
                    "responsibilities": "Invoice and tax calculations",
                    "public_interfaces": ["src/billing/api.py"],
                    "forbidden_dependencies": ["ui"],
                },
                {
                    "name": "ui",
                    "paths": ["src/ui"],
                    "responsibilities": "HTTP and CLI views",
                },
            ],
            "invariants": ["All tax calculations must use billing.api.calculate_tax"],
        }),
        "src/billing/__init__.py": "",
        "src/billing/api.py": "def calculate_tax(amount: float, region: str) -> float:\n    '''Compute regional sales tax.'''\n    return amount * 0.1\n",
        "src/ui/checkout.py": "from src.billing.api import calculate_tax\n\ndef render_total(x: float) -> float:\n    return calculate_tax(x, 'US')\n",
        "tests/test_billing.py": "from src.billing.api import calculate_tax\n\ndef test_tax():\n    assert calculate_tax(10, 'US') == 1.0\n",
    })

    ctx = build_reuse_context(repo, "Add regional tax calculation to checkout", likely_files=["src/ui/checkout.py"])
    assert ctx["has_approved_architecture"] is True
    assert any(m["name"] == "ui" for m in ctx["owning_modules"])
    assert any(i["symbol"] == "calculate_tax" for i in ctx["relevant_implementations"])
    assert "src/ui/checkout.py" in ctx["existing_callers"]
    assert "tests/test_billing.py" in ctx["existing_tests"]
    md = format_reuse_context_markdown(ctx)
    assert "calculate_tax" in md
    assert "All tax calculations must use billing.api.calculate_tax" in md


def test_forbidden_dependency_and_private_interface_bypass_block_completion(tmp_path, evidence_env):
    repo = _init_repo(tmp_path / "arch_repo", {
        "pyproject.toml": "[project]\nname='arch'\n",
        ".orchestrator/architecture.json": json.dumps({
            "version": "1.0",
            "enforce_acyclic": True,
            "modules": [
                {
                    "name": "presentation",
                    "paths": ["app/ui"],
                    "forbidden_dependencies": ["persistence"],
                },
                {
                    "name": "domain",
                    "paths": ["app/domain"],
                    "public_interfaces": ["app/domain/service.py"],
                },
                {
                    "name": "persistence",
                    "paths": ["app/db"],
                },
            ],
        }),
        "app/__init__.py": "",
        "app/ui/__init__.py": "",
        "app/ui/view.py": "def show():\n    return 'ok'\n",
        "app/domain/__init__.py": "",
        "app/domain/service.py": "def run():\n    return 1\n",
        "app/domain/_internal.py": "def secret():\n    return 2\n",
        "app/db/__init__.py": "",
        "app/db/store.py": "def save():\n    return True\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-arch"
    capture_baseline(repo, "job-arch", output_dir=out_dir)

    # Introduce forbidden presentation -> persistence import AND private module bypass
    (repo / "app/ui/view.py").write_text(
        "from app.db.store import save\nfrom app.domain._internal import secret\n\ndef show():\n    return save() and secret()\n",
        encoding="utf-8",
    )
    res = evaluate_candidate(repo, "job-arch", output_dir=out_dir)
    assert res.status == QualityStatus.BLOCKED.value
    rules = {f.rule for f in res.new_findings}
    assert "forbidden_dependency_direction" in rules
    assert "private_module_bypass" in rules


def test_dependency_cycle_and_unvalidated_rule_advisory(tmp_path, evidence_env):
    repo = _init_repo(tmp_path / "cycle_repo", {
        "pyproject.toml": "[project]\nname='cyc'\n",
        ".orchestrator/architecture.json": json.dumps({
            "version": "1.0",
            "enforce_acyclic": True,
            "modules": [
                {"name": "mod_a", "paths": ["pkg/a"], "validated": False, "forbidden_dependencies": ["mod_b"]},
                {"name": "mod_b", "paths": ["pkg/b"], "validated": False},
            ],
        }),
        "pkg/__init__.py": "",
        "pkg/a/__init__.py": "",
        "pkg/a/one.py": "def f1():\n    return 1\n",
        "pkg/b/__init__.py": "",
        "pkg/b/two.py": "def f2():\n    return 2\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-cyc"
    capture_baseline(repo, "job-cyc", output_dir=out_dir)

    # Create a -> b -> a cycle (and a -> b violates unvalidated rule)
    (repo / "pkg/a/one.py").write_text("from pkg.b.two import f2\n\ndef f1():\n    return f2()\n", encoding="utf-8")
    (repo / "pkg/b/two.py").write_text("from pkg.a.one import f1\n\ndef f2():\n    return f1()\n", encoding="utf-8")

    res = evaluate_candidate(repo, "job-cyc", output_dir=out_dir)
    assert res.status == QualityStatus.ADVISORY.value
    forbidden = next(f for f in res.new_findings if f.rule == "forbidden_dependency_direction")
    assert forbidden.level == InterventionLevel.ADVISORY.value
    assert any(f.rule == "dependency_cycle" and f.level == InterventionLevel.ADVISORY.value for f in res.new_findings)

    # When modules are validated=True (with authorized architecture change), cycle becomes blocking
    arch_data = json.loads((repo / ".orchestrator/architecture.json").read_text(encoding="utf-8"))
    for mod in arch_data["modules"]:
        mod["validated"] = True
    (repo / ".orchestrator/architecture.json").write_text(json.dumps(arch_data), encoding="utf-8")
    res_val = evaluate_candidate(
        repo, "job-cyc", output_dir=out_dir,
        exceptions=[{"rule": "unauthorized_policy_change", "approved_by": "human"}],
    )
    assert res_val.status == QualityStatus.BLOCKED.value
    assert any(f.rule == "dependency_cycle" and f.level == InterventionLevel.BLOCKING.value for f in res_val.new_findings)


def test_unauthorized_architecture_change_is_blocked(tmp_path, evidence_env):
    repo = _init_repo(tmp_path / "tamper_arch", {
        "pyproject.toml": "[project]\nname='tamper'\n",
        ".orchestrator/architecture.json": json.dumps({"version": "1.0", "modules": []}),
        "app.py": "def ok():\n    return 1\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-tamper"
    capture_baseline(repo, "job-tamper", output_dir=out_dir)

    (repo / ".orchestrator/architecture.json").write_text(json.dumps({"version": "2.0", "modules": []}), encoding="utf-8")
    res = evaluate_candidate(repo, "job-tamper", output_dir=out_dir)
    assert res.status == QualityStatus.BLOCKED.value
    assert any(f.rule == "unauthorized_policy_change" for f in res.new_findings)


def test_small_project_without_architecture_file_not_burdened(tmp_path, evidence_env):
    repo = _init_repo(tmp_path / "small_repo", {
        "pyproject.toml": "[project]\nname='small'\n",
        "util.py": "def helper_sum(a: int, b: int) -> int:\n    return a + b\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-small"
    capture_baseline(repo, "job-small", output_dir=out_dir)
    res = evaluate_candidate(repo, "job-small", output_dir=out_dir)
    assert res.status == QualityStatus.PASSED.value
    arch_st = next(a for a in res.analyzer_coverage if a.name == "architecture_fitness")
    assert arch_st.availability == AnalyzerAvailability.NOT_APPLICABLE.value

    ctx = build_reuse_context(repo, "helper sum")
    assert ctx["has_approved_architecture"] is False
    assert any(i["symbol"] == "helper_sum" for i in ctx["relevant_implementations"])


def test_run_builder_receives_architectural_and_reuse_context(tmp_path):
    import run_builder

    repo = _init_repo(tmp_path / "builder_ctx", {
        "pyproject.toml": "[project]\nname='bctx'\n",
        "helpers.py": "def format_slug(name: str) -> str:\n    return name.lower()\n",
    })
    out_root = repo / ".orchestrator" / "output"
    jobs_dir = repo / ".orchestrator" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_path = jobs_dir / "job-bctx.json"
    job_path.write_text(json.dumps({
        "job_id": "job-bctx",
        "issue_number": 1,
        "title": "Format slug in CLI",
        "type": "feature",
        "status": "executing",
        "builder": "codex",
        "plan": {"summary": "Reuse format_slug helper", "likely_files": ["helpers.py"], "acceptance_criteria": []},
    }), encoding="utf-8")

    captured_prompts: list[str] = []

    def fake_llm(_model, prompt, **_kwargs):
        captured_prompts.append(prompt)
        return json.dumps({"action": "patch", "summary": "done"}), "codex", "sess-1"

    with patch.object(run_builder, "ROOT", repo), \
         patch.object(run_builder, "OUTPUT_DIR", out_root), \
         patch.object(run_builder, "run_llm", side_effect=fake_llm), \
         patch.object(run_builder, "run_build_and_tests", return_value=(True, True)):
        run_builder.run_builder(job_path)

    assert len(captured_prompts) == 1
    assert "### Architectural & Reuse Context" in captured_prompts[0]
    assert "format_slug" in captured_prompts[0]


def test_from_pkg_import_submod_and_swift_symbols_and_camelcase(tmp_path, evidence_env):
    repo = _init_repo(tmp_path / "pkg_submod", {
        "pyproject.toml": "[project]\nname='submod'\n",
        ".orchestrator/architecture.json": json.dumps({
            "version": "1.0",
            "modules": [
                {"name": "ui", "paths": ["app/ui"]},
                {"name": "domain", "paths": ["app/domain"], "public_interfaces": ["app/domain/service.py"]},
            ],
        }),
        "app/__init__.py": "",
        "app/ui/__init__.py": "",
        "app/ui/page.py": "def view():\n    return 1\n",
        "app/domain/__init__.py": "",
        "app/domain/service.py": "def run():\n    return 1\n",
        "app/domain/_internal.py": "def secret():\n    return 2\n",
        "Sources/OrderHandler.swift": "public struct OrderHandler {\n    public func processOrder() {}\n}\n",
    })
    out_dir = repo / ".orchestrator" / "output" / "job-submod"
    capture_baseline(repo, "job-submod", output_dir=out_dir)

    # `from app.domain import _internal` even though app/domain/__init__.py exists
    (repo / "app/ui/page.py").write_text("from app.domain import _internal\n\ndef view():\n    return _internal.secret()\n", encoding="utf-8")
    res = evaluate_candidate(repo, "job-submod", output_dir=out_dir)
    assert res.status == QualityStatus.BLOCKED.value
    assert any(f.rule == "private_module_bypass" for f in res.new_findings)

    # CamelCase + Swift symbol discovery
    ctx = build_reuse_context(repo, "Update OrderHandler to validate items")
    syms = {i["symbol"] for i in ctx["relevant_implementations"]}
    assert "OrderHandler" in syms
    assert "processOrder" in syms
