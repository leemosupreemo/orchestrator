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


def test_dependency_impact_classification_and_ui_unified_list(tmp_path: Path) -> None:
    import json
    import shutil
    import subprocess

    job = {
        "blocker": {
            "kind": "license",
            "scope": "machine",
            "key": "unity",
            "title": "Unity license required",
            "detail": "Required to build and test the project.",
        },
        "plan": {
            "tasks": [
                {"id": "t1", "title": "Textures", "resources": ["res-client"]},
                {"id": "t2", "title": "NPCs", "resources": ["res-spawn"]},
                {"id": "t3", "title": "Spawn check", "resources": ["res-spawn"]},
                {"id": "t4", "title": "Docs", "resources": []},
            ]
        },
        "required_resources": [
            {"id": "res-client", "name": "Client source", "kind": "folder", "why": "Required to regenerate missing textures.", "stopped_work": True},
            {"id": "res-spawn", "name": "Spawn dump", "kind": "file", "why": "Required to verify NPC placement."},
        ],
    }
    with mock.patch("orchestrator.build_tools.unity_license_here", return_value=False):
        deps = dependencies.collect_dependencies(job, tmp_path, computer_name="Leemos MacBook Pro")

    assert [d["name"] for d in deps] == ["Unity license required", "Client source", "Spawn dump"]
    assert deps[0]["impact"] == "job"
    assert deps[0]["impact_label"] == "Blocker"
    assert deps[1]["impact"] == "job"
    assert deps[2]["impact"] == "tasks"
    assert deps[2]["impact_label"] == "Blocks 2 tasks"

    if not shutil.which("node"):
        return
    app_js = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js").read_text(encoding="utf-8")
    html_js = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "html.js").read_text(encoding="utf-8")
    script = r"""
const fs=require('fs'),vm=require('vm');
const htmlJs=process.argv[1], appSrc=fs.readFileSync(process.argv[2],'utf8'), deps=JSON.parse(process.argv[3]);
require(htmlJs);
const ctx={esc:Html.escape,state:{you:{role:'owner'}},location:{hash:''},act:(a,p)=>`data-action="${a}"`,requirementIcon:()=>'',DEPENDENCY_STATE_LABELS:{missing:'Missing',unverified:'Unverified',resolving:'Resolving',ready:'Ready'},openResource:()=>true};
vm.createContext(ctx);
const s1=appSrc.indexOf('function prerequisitesLeft('), e1=appSrc.indexOf('\n// Everything the job needs', s1);
vm.runInContext(appSrc.slice(s1,e1), ctx);
const data={
  dependencies:deps,
  resolved_dependencies:[{id:'tool:git',name:'Git',status:'ready'}],
  required_resources:[
    {id:'res-client',name:'Client source',addable:true,why:'Required to regenerate missing textures.',references:[]},
    {id:'res-spawn',name:'Spawn dump',addable:true,why:'Required to verify NPC placement.',references:[]},
  ],
  computers:[
    {name:'Leemos MacBook Pro',here:true,online:true,ready:false,why:'Missing license',facts:{license:'missing'}},
    {name:'MacBook Air',here:false,online:true,ready:true,why:'',facts:{license:'works'}},
  ],
  references:[],
};
const left=ctx.prerequisitesLeft(data,{});
if(!left[0].impact_label) throw new Error('prerequisitesLeft stripped impact_label');
const res=ctx.unifiedDependenciesHtml(data,{},{jobId:'j1',job:{},state:{}});
// Also verify Use MacBook Air appears when no project-scoped blockers remain:
const onlyLic=ctx.unifiedDependenciesHtml({dependencies:[deps[0]],computers:data.computers,required_resources:[],references:[]},{},{jobId:'j1',job:{},state:{}});
console.log(JSON.stringify({res,onlyLic}));
"""
    proc = subprocess.run(
        ["node", "-e", script, html_js if len(html_js) < 200 else str(Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "html.js"),
         str(Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"), json.dumps(deps)],
        capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    out = parsed["res"]
    assert out["count"] == 3
    assert "Blocker" in out["html"]
    assert "Blocks 2 tasks" in out["html"]
    assert "Missing license" in out["html"]
    assert "Available" in out["html"]
    assert "Use MacBook Air" not in out["html"]  # Client source & Spawn dump still missing
    assert "Use MacBook Air" in parsed["onlyLic"]["html"]  # Only license missing -> switch allowed
    assert "Locate files" in out["html"]
    assert "Check license" in out["html"]
    assert "Resolved (1)" in out["html"]
    assert "Needed by some tasks only" not in out["html"]
    assert "Technical details" not in out["html"]
    assert 'data-dep-id="license:unity" open>' not in out["html"]
    assert blockers.unity_license()["detail"] == "An active Unity license is required to build this project."


def test_dependency_applicability_excludes_unity_and_dotnet_for_standalone_web_job(tmp_path: Path) -> None:
    import json
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "project.json").write_text(json.dumps({
        "build_command": "unity -batchmode -quit",
        "test_command": "dotnet test",
    }), encoding="utf-8")

    snake_job = {
        "job_id": "snake-web",
        "title": "Build standalone Snake game",
        "plan": {
            "tasks": [
                {"id": "t1", "title": "Canvas game", "files": ["snake/index.html", "snake/game.js", "snake/style.css"]},
                {"id": "t2", "title": "Tests", "files": ["snake/game.test.js"], "test_command": "node --test snake/game.test.js"},
            ]
        },
    }
    reqs = machine_fit.requirements(snake_job, tmp_path)
    assert "node" in reqs
    assert "unity" not in reqs
    assert "license:unity" not in reqs
    assert "dotnet" not in reqs

    unity_env = {
        "ready": False,
        "manual_items": [{"id": "unity-license", "name": "Unity license", "status": "fail"}],
    }
    deps = dependencies.collect_dependencies(snake_job, tmp_path, environment=unity_env)
    assert deps == []

    # A job touching Unity assets still requires Unity and its license
    unity_job = {
        "job_id": "unity-shader",
        "title": "Update water shader",
        "plan": {"tasks": [{"id": "t1", "title": "Shader", "files": ["Assets/Shaders/Water.shader"]}]},
    }
    unity_reqs = machine_fit.requirements(unity_job, tmp_path)
    assert "unity" in unity_reqs
    assert "license:unity" in unity_reqs


def test_mandatory_project_checks_are_preserved_even_for_unrelated_jobs(tmp_path: Path) -> None:
    import json
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "project.json").write_text(json.dumps({
        "build_command": "unity -batchmode -quit",
        "test_commands": [{"command": "python3 scripts/check_policy.py", "mandatory": True}],
    }), encoding="utf-8")

    docs_job = {
        "job_id": "docs-only",
        "title": "Update README",
        "plan": {"tasks": [{"id": "t1", "title": "Docs", "files": ["README.md"]}]},
    }
    reqs = machine_fit.requirements(docs_job, tmp_path)
    assert "python3" in reqs
    assert "unity" not in reqs
    assert "license:unity" not in reqs


def test_snake_likely_files_new_files_assets_and_packages_do_not_trigger_unity(tmp_path: Path) -> None:
    import json
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    cfg = {
        "build_command": "unity -batchmode -quit",
        "test_command": "dotnet test",
    }
    (cfg_dir / "project.json").write_text(json.dumps(cfg), encoding="utf-8")

    # Original Snake planner output uses likely_files / new_files and generic web assets/ or packages/ folders
    snake_job = {
        "job_id": "snake-28",
        "title": "Build Snake game",
        "test_command_override": "node --test snake/game.test.js",
        "plan": {
            "likely_files": ["web-snake/assets/logo.png", "assets/styles.css", "packages/frontend/index.js"],
            "new_files": ["snake/index.html", "snake/game.js", "snake/game.test.js"],
            "tasks": [{"id": "t1", "title": "Implement Snake", "likely_files": ["snake/game.js"]}],
        },
    }
    reqs = machine_fit.requirements(snake_job, tmp_path)
    assert "node" in reqs
    assert "unity" not in reqs
    assert "license:unity" not in reqs
    assert "dotnet" not in reqs

    # Execution assessment skips Unity build and dotnet test, keeping Node verification
    exec_plan = dependencies.assess_execution_commands(
        snake_job, cfg, cfg["build_command"], cfg["test_command"], root=tmp_path
    )
    assert exec_plan["run_build"] is False
    assert exec_plan["run_project_test"] is False


def test_existing_snake_job_paused_for_unity_clears_obsolete_blocker_on_reassessment(tmp_path: Path) -> None:
    import json
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "project.json").write_text(json.dumps({"build_command": "unity -batchmode -quit"}), encoding="utf-8")

    snake_job = {
        "job_id": "snake-28",
        "blocker": {"kind": "license", "scope": "machine", "key": "unity", "title": "Unity license required"},
        "plan": {"likely_files": ["snake/index.html", "snake/game.js"], "tasks": [{"id": "t1", "likely_files": ["snake/game.js"]}]},
    }
    cleared = dependencies.reassess_obsolete_blocker(snake_job, tmp_path)
    assert cleared is True
    assert "blocker" not in snake_job
    assert snake_job["obsolete_blocker"]["key"] == "unity"


def test_unknown_job_scope_falls_back_conservatively_to_project_requirements(tmp_path: Path) -> None:
    import json
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "project.json").write_text(json.dumps({"build_command": "unity -batchmode -quit"}), encoding="utf-8")

    unknown_job = {"job_id": "unknown-1", "title": "Investigate issue"}
    reqs = machine_fit.requirements(unknown_job, tmp_path)
    assert "unity" in reqs
    assert "license:unity" in reqs
