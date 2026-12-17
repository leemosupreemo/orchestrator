from __future__ import annotations

from pathlib import Path
from unittest import mock

from orchestrator import blockers, dependencies, machine_fit


def test_collect_dependencies_deduplicates_across_all_sources_and_merges_evidence(tmp_path: Path) -> None:
    job = {
        "blocker": {
            "kind": "license",
            "scope": "machine",
            "key": "unity",
            "title": "Unity license required",
            "detail": "This Mac needs a valid Unity license.",
        },
        "required_resources": [
            {
                "id": "unity-license-req",
                "name": "Unity license",
                "kind": "license",
                "check": "license:unity",
                "why": "Needed to build the Unity player.",
                "found_by": "plan",
                "requirement_ids": ["REQ-1"],
            }
        ],
        "verification": {
            "findings": [
                {
                    "id": "f-unity",
                    "kind": "external_prerequisite",
                    "summary": "No valid Unity license was found",
                    "requirement_ids": ["REQ-2"],
                }
            ]
        },
    }
    environment = {
        "ready": False,
        "manual_items": [
            {"id": "unity-license", "name": "Unity license", "status": "fail", "detail": "No license file."}
        ],
    }

    with mock.patch("orchestrator.build_tools.unity_license_here", return_value=False):
        deps = dependencies.collect_dependencies(job, tmp_path, environment=environment)

    assert len(deps) == 1
    dep = deps[0]
    assert dep["id"] == "license:unity"
    assert dep["scope"] == "computer"
    assert dep["status"] == dependencies.MISSING
    assert set(dep["detected_by"]) == {"execution", "plan", "verification", "preflight"}
    assert dep["requirement_ids"] == ["REQ-1", "REQ-2"]


def test_collect_dependencies_standardized_states_and_include_ready(tmp_path: Path) -> None:
    job = {
        "required_resources": [
            {"id": "r-ready", "name": "Git", "kind": "tool", "check": "command:git", "settled": True},
            {"id": "r-unverified", "name": "Unity license", "kind": "license", "check": "license:unity"},
            {
                "id": "r-resolving",
                "name": "Client source",
                "kind": "folder",
                "supplied_by": ["ref-1"],
            },
        ],
        "reference_artifacts": [{"id": "ref-1", "name": "Client", "kind": "folder"}],
    }

    with mock.patch("orchestrator.build_tools.default_which", return_value=True), \
         mock.patch("orchestrator.build_tools.unity_license_here", return_value=None):
        open_deps = dependencies.collect_dependencies(job, tmp_path)
        all_deps = dependencies.collect_dependencies(job, tmp_path, include_ready=True)

    by_id_open = {d["id"]: d for d in open_deps}
    assert "tool:git" not in by_id_open
    assert by_id_open["license:unity"]["status"] == dependencies.UNVERIFIED
    assert by_id_open["folder:r-resolving"]["status"] == dependencies.RESOLVING

    by_id_all = {d["id"]: d for d in all_deps}
    assert by_id_all["tool:git"]["status"] == dependencies.READY


def test_unknown_external_prerequisite_uses_generic_external_fallback(tmp_path: Path) -> None:
    job = {
        "verification": {
            "findings": [
                {
                    "id": "vpn-access",
                    "kind": "external_prerequisite",
                    "summary": "Corporate VPN connection is required to reach internal artifact feed",
                    "requirement_ids": ["REQ-9"],
                }
            ]
        }
    }

    deps = dependencies.collect_dependencies(job, tmp_path)
    assert len(deps) == 1
    dep = deps[0]
    assert dep["id"] == "external:vpn-access"
    assert dep["kind"] == "external"
    assert dep["scope"] == "project"
    assert dep["status"] == dependencies.UNVERIFIED
    assert dep["action"] == "confirm_prerequisite"
    assert dep["requirement_ids"] == ["REQ-9"]


def test_taken_over_preserves_project_scoped_blockers_and_clears_movable_machine_blockers() -> None:
    project_blocked = {
        "blocker": {"kind": "git_lock", "scope": "project", "key": "git", "title": "Git is locked"},
        "required_resources": [{"id": "client-src", "name": "Client source", "kind": "folder"}],
    }
    machine_fit.taken_over(project_blocked)
    assert project_blocked["blocker"]["kind"] == "git_lock"
    assert len(project_blocked["required_resources"]) == 1

    machine_blocked = {
        "blocker": {"kind": "license", "scope": "machine", "key": "unity", "title": "Unity license required"},
    }
    machine_fit.taken_over(machine_blocked)
    assert "blocker" not in machine_blocked
    assert "last_blocker" not in machine_blocked


def test_env_item_identity_normalizes_auth_license_and_tool() -> None:
    assert dependencies.env_item_identity({"id": "gh-auth"}) == ("auth", "github")
    assert dependencies.env_item_identity({"id": "gh-access"}) == ("permission", "github")
    assert dependencies.env_item_identity({"id": "gh"}) == ("tool", "gh")
    assert dependencies.env_item_identity({"binary": "gh"}) == ("tool", "gh")
    assert dependencies.env_item_identity({"id": "unity-license"}) == ("license", "unity")
    assert dependencies.env_item_identity({"binary": "xcodebuild"}) == ("tool", "xcodebuild")


def test_multi_computer_scope_id_keeps_separate_computer_states(tmp_path: Path) -> None:
    job = {"job_id": "j-multi"}
    environment = {
        "ready": False,
        "manual_items": [
            {"id": "unity-license", "name": "Unity license", "status": "fail", "computer": "MacBook Air"},
            {"id": "unity-license", "name": "Unity license", "status": "ok", "computer": "MacBook Pro"},
        ],
    }
    deps = dependencies.collect_dependencies(job, tmp_path, environment=environment, include_ready=True)
    by_scope_id = {d["scope_id"]: d for d in deps}
    assert by_scope_id["MacBook Air"]["status"] == dependencies.MISSING
    assert by_scope_id["MacBook Pro"]["status"] == dependencies.READY


def test_contradictory_evidence_uses_strictest_missing_status(tmp_path: Path) -> None:
    job = {
        "required_resources": [
            {"id": "r-1", "name": "Unity license", "kind": "license", "check": "license:unity"}
        ]
    }
    environment = {
        "ready": False,
        "manual_items": [{"id": "unity-license", "name": "Unity license", "status": "fail", "computer": "local"}],
    }
    with mock.patch("orchestrator.build_tools.unity_license_here", return_value=None):
        deps = dependencies.collect_dependencies(job, tmp_path, environment=environment)
    assert len(deps) == 1
    assert deps[0]["status"] == dependencies.MISSING


def test_can_auto_resume_blocks_unverified_after_bounded_attempt_and_blocks_missing_deps(tmp_path: Path) -> None:
    # Unverified simulator blocker: first attempt allowed (bounded), second blocked
    job_unverified = {
        "blocker": {"kind": "simulator", "scope": "machine", "key": "xcode", "title": "Simulator", "detected_at": 1.0}
    }
    with mock.patch("orchestrator.blockers.due_for_auto_resume", return_value=True), \
         mock.patch("orchestrator.blockers.is_cleared", return_value=None):
        ok, _ = dependencies.can_auto_resume(job_unverified, tmp_path)
        assert ok is True
        job_unverified["blocker"]["unverified_resume_attempts"] = 1
        ok2, reason2 = dependencies.can_auto_resume(job_unverified, tmp_path)
        assert ok2 is False
        assert "bounded" in reason2.lower()

    # Cleared blocker still cannot auto-resume if another mandatory dependency is missing
    job_with_missing = {
        "blocker": {"kind": "git_lock", "scope": "project", "key": "git", "title": "Git lock", "detected_at": 1.0},
        "required_resources": [{"id": "client", "name": "Client source", "kind": "folder", "required": True}],
    }
    with mock.patch("orchestrator.blockers.due_for_auto_resume", return_value=True), \
         mock.patch("orchestrator.blockers.is_cleared", return_value=True):
        ok3, reason3 = dependencies.can_auto_resume(job_with_missing, tmp_path)
        assert ok3 is False
        assert "Client source" in reason3
