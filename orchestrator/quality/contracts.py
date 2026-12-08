from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


POLICY_VERSION = "1.0.0"


class QualityStatus(StrEnum):
    PASSED = "passed"
    ADVISORY = "advisory"
    REMEDIATION_REQUIRED = "remediation_required"
    BLOCKED = "blocked"
    INCOMPLETE = "incomplete"
    NOT_APPLICABLE = "not_applicable"


class InterventionLevel(StrEnum):
    ADVISORY = "advisory"
    REMEDIATION_REQUIRED = "remediation_required"
    BLOCKING = "blocking"


class FindingClassification(StrEnum):
    NEWLY_INTRODUCED = "newly_introduced"
    WORSENED = "worsened"
    EXISTING_UNCHANGED = "existing_unchanged"
    IMPROVED = "improved"
    RESOLVED = "resolved"
    UNCHECKED = "unchecked"


class Provenance(StrEnum):
    DETERMINISTIC = "deterministic"
    HEURISTIC = "heuristic"
    LLM = "llm"


class AnalyzerAvailability(StrEnum):
    CONFIGURED_AVAILABLE = "configured_available"
    CONFIGURED_UNAVAILABLE = "configured_unavailable"
    SUPPORTED_NOT_CONFIGURED = "supported_not_configured"
    UNSUPPORTED = "unsupported"
    NOT_APPLICABLE = "not_applicable"


class AnalyzerExecutionOutcome(StrEnum):
    OK = "ok"
    VIOLATION = "violation"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNREADABLE = "unreadable"
    NOT_APPLICABLE = "not_applicable"


@dataclass
class Finding:
    finding_id: str
    rule: str
    tool: str
    severity: str  # "info", "warning", "error", "critical"
    level: str     # InterventionLevel value
    file: str
    line: int | None = None
    symbol: str | None = None
    evidence: str = ""
    provenance: str = Provenance.DETERMINISTIC.value
    classification: str = FindingClassification.NEWLY_INTRODUCED.value
    explanation: str = ""
    recommended_action: str = ""
    metric_value: float | None = None
    non_waivable: bool = False
    identity_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Finding:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class AnalyzerStatus:
    name: str
    availability: str
    outcome: str
    required: bool = False
    version: str | None = None
    config_source: str | None = None
    message: str = ""
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AnalyzerStatus:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass
class QualityBaseline:
    job_id: str
    repo_root: str
    baseline_commit: str
    baseline_tree_hash: str
    policy_version: str
    architecture_version: str
    captured_at: str
    scope: list[str] = field(default_factory=list)
    analyzers: list[AnalyzerStatus] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    measurements: dict[str, Any] = field(default_factory=dict)
    policy_snapshot: dict[str, str] = field(default_factory=dict)
    unavailable_checks: list[str] = field(default_factory=list)
    unsupported_checks: list[str] = field(default_factory=list)
    integrity_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["analyzers"] = [a.to_dict() for a in self.analyzers]
        data["findings"] = [f.to_dict() for f in self.findings]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QualityBaseline:
        analyzers = [AnalyzerStatus.from_dict(a) for a in data.get("analyzers", [])]
        findings = [Finding.from_dict(f) for f in data.get("findings", [])]
        kwargs = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and k not in {"analyzers", "findings"}}
        return cls(**kwargs, analyzers=analyzers, findings=findings)


@dataclass
class QualityResult:
    status: str
    headline: str
    baseline_commit: str
    evaluated_commit: str
    evaluated_tree_hash: str
    policy_version: str
    evaluated_at: str
    analyzer_coverage: list[AnalyzerStatus] = field(default_factory=list)
    new_findings: list[Finding] = field(default_factory=list)
    worsened_findings: list[Finding] = field(default_factory=list)
    existing_relevant_debt: list[Finding] = field(default_factory=list)
    improved_findings: list[Finding] = field(default_factory=list)
    resolved_findings: list[Finding] = field(default_factory=list)
    exceptions: list[dict[str, Any]] = field(default_factory=list)
    recommended_remediation: list[str] = field(default_factory=list)
    scope: list[str] = field(default_factory=list)
    part_results: list[dict[str, Any]] = field(default_factory=list)
    incomplete_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["analyzer_coverage"] = [a.to_dict() for a in self.analyzer_coverage]
        data["new_findings"] = [f.to_dict() for f in self.new_findings]
        data["worsened_findings"] = [f.to_dict() for f in self.worsened_findings]
        data["existing_relevant_debt"] = [f.to_dict() for f in self.existing_relevant_debt]
        data["improved_findings"] = [f.to_dict() for f in self.improved_findings]
        data["resolved_findings"] = [f.to_dict() for f in self.resolved_findings]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QualityResult:
        kwargs = {
            k: v for k, v in data.items()
            if k in cls.__dataclass_fields__
            and k not in {
                "analyzer_coverage", "new_findings", "worsened_findings",
                "existing_relevant_debt", "improved_findings", "resolved_findings",
            }
        }
        return cls(
            **kwargs,
            analyzer_coverage=[AnalyzerStatus.from_dict(a) for a in data.get("analyzer_coverage", [])],
            new_findings=[Finding.from_dict(f) for f in data.get("new_findings", [])],
            worsened_findings=[Finding.from_dict(f) for f in data.get("worsened_findings", [])],
            existing_relevant_debt=[Finding.from_dict(f) for f in data.get("existing_relevant_debt", [])],
            improved_findings=[Finding.from_dict(f) for f in data.get("improved_findings", [])],
            resolved_findings=[Finding.from_dict(f) for f in data.get("resolved_findings", [])],
        )


def summarize_quality_result(result: dict[str, Any] | QualityResult | None) -> dict[str, Any] | None:
    """Return a compact, UI/CLI-ready summary of an authoritative quality result."""
    if not result:
        return None
    data = result.to_dict() if isinstance(result, QualityResult) else result
    status = data.get("status", QualityStatus.INCOMPLETE.value)
    if status in {QualityStatus.PASSED.value, QualityStatus.NOT_APPLICABLE.value}:
        default_banner = "Engineering quality passed"
    elif status == QualityStatus.INCOMPLETE.value:
        default_banner = "Engineering quality check incomplete"
    else:
        default_banner = "Engineering quality needs attention"

    new_findings = data.get("new_findings", [])
    worsened = data.get("worsened_findings", [])
    blocking_count = sum(1 for f in new_findings + worsened if f.get("level") == InterventionLevel.BLOCKING.value)
    remediation_count = sum(1 for f in new_findings + worsened if f.get("level") == InterventionLevel.REMEDIATION_REQUIRED.value)
    advisory_count = sum(1 for f in new_findings + worsened if f.get("level") == InterventionLevel.ADVISORY.value)

    return {
        "status": status,
        "banner": default_banner,
        "headline": data.get("headline") or default_banner,
        "baseline_commit": data.get("baseline_commit"),
        "evaluated_commit": data.get("evaluated_commit"),
        "evaluated_tree_hash": data.get("evaluated_tree_hash"),
        "policy_version": data.get("policy_version"),
        "counts": {
            "blocking": blocking_count,
            "remediation_required": remediation_count,
            "advisory": advisory_count,
            "existing_relevant_debt": len(data.get("existing_relevant_debt", [])),
            "improved": len(data.get("improved_findings", [])),
            "resolved": len(data.get("resolved_findings", [])),
        },
        "actionable_findings": (new_findings + worsened)[:25],
        "analyzer_coverage": data.get("analyzer_coverage", []),
        "recommended_remediation": data.get("recommended_remediation", []),
        "incomplete_reasons": data.get("incomplete_reasons", []),
    }
