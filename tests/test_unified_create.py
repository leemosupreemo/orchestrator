from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from orchestrator import intake

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"


def _run_node(script: str, *args: str) -> str:
    res = subprocess.run(["node", "-e", script, *args], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    return res.stdout


def test_create_menu_with_and_without_project() -> None:
    if not shutil.which("node"):
        return
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const withProj = CreateComposer.renderCreateMenu({ projectName: 'DAoC Mobile', hasProject: true });
const noProj = CreateComposer.renderCreateMenu({ hasProject: false });
for (const icon of ['#i-jobs', '#i-folder']) if (!withProj.includes(`href="${icon}"`)) throw new Error('the create menu row has no icon: ' + icon);
console.log(JSON.stringify({ withProj, noProj }));
"""
    out = json.loads(_run_node(script, str(STATIC / "html.js"), str(STATIC / "create-composer.js")))
    assert "New job" in out["withProj"]
    assert "#i-jobs" in out["withProj"] and "#i-folder" in out["withProj"]
    assert "New project" in out["withProj"]
    assert "Work on DAoC Mobile" not in out["withProj"]
    assert "Start something new" not in out["withProj"]
    assert "#/new" in out["withProj"]
    assert "#/new-project" in out["withProj"]

    assert "New project" in out["noProj"]
    assert "Import existing code" not in out["noProj"]
    assert "Start something new" not in out["noProj"]
    assert "New job" not in out["noProj"]


def test_override_chips_and_draft_persistence() -> None:
    if not shutil.which("node"):
        return
    script = r"""
require(process.argv[1]);
require(process.argv[2]);
const chipsHtml = CreateComposer.renderOverrideChips([
  { key: 'type', label: 'Design' },
  { key: 'deliverable', label: 'Prototype' },
]);
const cleaned = CreateComposer.cleanDraft({
  draftId: 'd1',
  idempotencyKey: 'idem-1',
  intent: { mode: 'active', targetProjectRoot: '/p/daoc', originalRequest: 'Build character screen' },
  v: { summary: 'Build character screen' },
  type: 'design',
  overrides: { deliverable: 'prototype', designDirection: 'custom' },
  added: ['details'],
  yolo: true,
  free: false,
});
console.log(JSON.stringify({ chipsHtml, cleaned }));
"""
    out = json.loads(_run_node(script, str(STATIC / "html.js"), str(STATIC / "create-composer.js")))
    assert 'data-open-override="type"' in out["chipsHtml"]
    assert 'data-clear-override="deliverable"' in out["chipsHtml"]
    assert "Design" in out["chipsHtml"]
    assert "Prototype" in out["chipsHtml"]
    assert out["cleaned"]["idempotencyKey"] == "idem-1"
    assert out["cleaned"]["overrides"]["deliverable"] == "prototype"
    assert out["cleaned"]["overrides"]["designDirection"] == "custom"


def test_project_mismatch_detection_flags_unrelated_snake_and_allows_related_work(tmp_path: Path) -> None:
    cfg_dir = tmp_path / ".orchestrator"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "project.json").write_text(json.dumps({
        "name": "DAoC Mobile",
        "build_command": "unity -batchmode -quit",
    }), encoding="utf-8")

    mismatch = intake.assess_project_mismatch(tmp_path, "Build a standalone browser Snake game")
    assert mismatch is not None
    assert mismatch["mismatch"] is True
    assert "DAoC Mobile" in mismatch["reason"]

    # Incidental single word ("mobile" or "game") must not suppress mismatch
    mobile_snake = intake.assess_project_mismatch(tmp_path, "Build a standalone mobile Snake game")
    assert mobile_snake is not None and mobile_snake["mismatch"] is True

    assert intake.assess_project_mismatch(tmp_path, "Fix DAoC Mobile login screen") is None
    assert intake.assess_project_mismatch(tmp_path, "Update CamelotHills texture shader in Unity") is None


def test_build_new_job_records_deliverable_design_direction_and_branch(tmp_path: Path) -> None:
    from orchestrator.web import server as ui
    params = {
        "type": "feature",
        "summary": "Build character selection screen",
        "deliverable": "prototype",
        "design_direction": "custom",
        "branch": "feature/char-select",
    }
    argv = ui.build_new_job(params, tmp_path)
    assert "--no-dispatch" not in argv
    fields = params.get("_fields") or {}
    assert fields["deliverable"] == "prototype"
    assert fields["design_direction"] == "custom"
    assert fields["base_branch"] == "feature/char-select"
    assert fields["branch_override"] == "feature/char-select"

    plan_only_params = {"type": "freestyle", "summary": "Plan auth", "deliverable": "plan_only"}
    plan_argv = ui.build_new_job(plan_only_params, tmp_path)
    assert "--no-dispatch" in plan_argv


def test_app_js_wires_mismatch_banner_project_switch_and_submission_fields() -> None:
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    new_job_fn = app[app.index("pages.new = async"):app.index('pages["new-project"] = async')]
    assert new_job_fn.index("let renderMismatchBanner = () => {};") < new_job_fn.index("const askSuggestions = () =>")
    assert "deliverable, design_direction: designDirection" in new_job_fn
    assert "if (st.suggest?.mismatch && !st.mismatchConfirmed)" in new_job_fn
    assert "saveDraft({ root: destRoot" in new_job_fn

    new_proj_fn = app[app.index('pages["new-project"] = async'):]
    assert 'id="np-context-panel"' in new_proj_fn
    assert '$("#np-design-file")?.click()' in new_proj_fn
    assert '>Cancel</a>' not in new_proj_fn
    assert '>Create project</button>' not in new_proj_fn
    assert 'submitStyle: "arrow"' in new_proj_fn
    assert 'submitType: "submit"' in new_proj_fn
    assert 'submitId: "np-continue"' in new_proj_fn
    assert "go.hidden = !hasText;" in new_proj_fn


def test_new_job_inline_project_heading() -> None:
    css = (STATIC / "style.css").read_text()
    assert 'body[data-page="new"] #page-title[data-title="New job"]' in css
    if not shutil.which("node"):
        return
    app = (STATIC / "app.js").read_text()
    start = app.index("  const projectPicker = knownProjects.length")
    script = """
require(process.argv[1]);
require(process.argv[2]);
const esc = String;
const knownProjects = [{root:'/A'}, {root:'/B', name:'Current'}];
const state = {project: knownProjects[1]};
""" + app[start:app.index("  const branches =", start)] + """
console.log(CreateComposer.renderHeroShell({heroHeading:'Ready to create for', headingTarget:projectPicker}));
"""
    html = _run_node(script, str(STATIC / "html.js"), str(STATIC / "create-composer.js"))
    assert html.count('id="nj-project-switch"') == 1
    assert 'Ready to create for <select' in html and '</select> project?</h2>' in html
    assert '<option value="/B" selected>Current</option>' in html


def test_create_sections_fade_quickly_and_respect_reduced_motion() -> None:
    if not shutil.which("node"):
        return
    app = (STATIC / "app.js").read_text()
    fade = app[app.index("function fadeInCreateForm()"):app.index("async function route()")]
    _run_node(fade + """
const assert = require("node:assert/strict");
let reduced = false;
const window = {matchMedia: () => ({matches: reduced})};
const cssToken = name => {assert.equal(name, "--motion-fast"); return ".15s"};
const calls = [];
const visible = {getClientRects:()=>[{}], animate:(frames,opts)=>calls.push({frames,opts})};
const view = {querySelectorAll(selector) {
  assert(selector.includes("#new-job") && selector.includes("#np-describe"));
  return [{getClientRects:()=>[], animate:()=>assert.fail()}, ...Array(5).fill(visible)];
}};
fadeInCreateForm();
assert.deepEqual(calls.map(c=>c.opts.delay), [0,20,40,60,60]);
assert(calls.every(c=>c.opts.duration===150 && c.opts.fill==="backwards"));
assert.deepEqual(calls[0].frames, [{opacity:0}, {opacity:1}]);
reduced = true;
fadeInCreateForm();
assert.equal(calls.length,5);
""")
