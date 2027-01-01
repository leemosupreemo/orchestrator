"""Saved ways of doing a job (orchestrator/workflows.py): chosen on New job, they become part of the request and nothing else."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import workflows
from orchestrator.web import server as web

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"
MINE = {"name": "Tidy the docs", "summary": "Docs match the code", "instructions": "Compare docs with code.", "verification": ["Links work"], "type": "freestyle"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "app"
        (self.root / ".orchestrator").mkdir(parents=True)
        env = patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp.name) / "state")})
        env.start()
        self.addCleanup(env.stop)


class Saving(Base):
    def test_one_is_saved_found_edited_and_deleted(self):
        workflows.save(self.root, "project", MINE)
        self.assertEqual(workflows.find(self.root, "project:tidy-the-docs")["verification"], ["Links work"])
        with self.assertRaisesRegex(workflows.WorkflowError, "already a workflow"):
            workflows.save(self.root, "project", MINE)
        workflows.save(self.root, "project", {**MINE, "summary": "Newer"}, replace=True)
        self.assertEqual(workflows.find(self.root, "tidy-the-docs")["summary"], "Newer")
        workflows.delete(self.root, "project", "tidy-the-docs")
        with self.assertRaises(workflows.WorkflowError):
            workflows.find(self.root, "project:tidy-the-docs")
        workflows.save(self.root, "project", MINE)  # a deleted name can be used again

    def test_personal_ones_stay_on_this_computer_and_are_the_owners(self):
        workflows.save(self.root, "personal", MINE)
        self.assertIsNone(workflows.sync(self.root, None))
        self.assertNotIn("personal", {w["scope"] for w in workflows.available(self.root, personal=False)})

    def test_what_is_too_long_or_unusable_is_refused_in_words_not_cut(self):
        for bad, said in (({**MINE, "instructions": "x" * 9000}, "under 8000"), ({**MINE, "name": ""}, "name"), ({**MINE, "name": "!!!"}, "letter"),
                          ({**MINE, "tools": ["x"] * 13}, "at most 12"), ({**MINE, "type": "deploy"}, "kind of job"), ("text", "name")):
            with self.assertRaisesRegex(workflows.WorkflowError, said):
                workflows.save(self.root, "project", bad)
        self.assertEqual(workflows.stored(self.root, "project"), [])

    def test_a_damaged_file_is_never_overwritten(self):
        path = self.root / ".orchestrator" / workflows.FILE
        path.write_text("{oops")
        with self.assertRaisesRegex(workflows.WorkflowError, "nothing was saved"):
            workflows.save(self.root, "project", MINE)
        self.assertIsNone(workflows.sync(self.root, workflows.dump([{**workflows.clean(MINE), "updated_at": "2026-12-15"}])))
        self.assertEqual(path.read_text(), "{oops")

    def test_a_key_pasted_into_one_is_removed_before_it_is_shared(self):
        saved = workflows.save(self.root, "project", {**MINE, "instructions": "Use api_key = 'abcdefgh12345678'"})
        self.assertNotIn("abcdefgh12345678", json.dumps(saved))


class Sharing(Base):
    def test_computers_agree_whatever_order_they_sync_in_and_a_deletion_stays_deleted(self):
        other = self.root.parent / "other"
        (other / ".orchestrator").mkdir(parents=True)
        workflows.save(self.root, "project", MINE)
        shared = workflows.sync(self.root, None)
        self.assertIsNone(workflows.sync(other, shared))
        self.assertEqual(workflows.find(other, "project:tidy-the-docs")["name"], "Tidy the docs")
        workflows.delete(other, "project", "tidy-the-docs")
        shared = workflows.sync(other, shared)
        self.assertIsNone(workflows.sync(self.root, shared))
        self.assertEqual([w for w in workflows.available(self.root) if w["scope"] == "project"], [])

    def test_damaged_shared_state_changes_nothing_here(self):
        workflows.save(self.root, "project", MINE)
        for raw in (b"{oops", b"[]", b'{"workflows": [{"id": "x"}, 3]}', b"\xff"):
            self.assertIsNotNone(workflows.sync(self.root, raw))
            self.assertEqual(len(workflows.stored(self.root, "project")), 1)


class Skills(Base):
    def put(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text)

    def test_a_projects_skills_are_offered_to_every_provider(self):
        self.put(".claude/skills/changelog/SKILL.md", "---\nname: Changelog\ndescription: Write the changelog\n---\nList what changed.")
        self.put(".claude/skills/deploy/SKILL.md", "---\nname: Deploy check\n---\nRun the script.")
        self.put(".claude/skills/deploy/check.sh", "true")
        self.put(".claude/skills/broken/SKILL.md", "no header")
        found = {w["id"]: w for w in workflows.available(self.root) if w["scope"] == "skill"}
        self.assertEqual(set(found), {"changelog", "deploy"})
        self.assertEqual(found["changelog"]["instructions"], "List what changed.")
        self.assertIn(".claude/skills/deploy/SKILL.md", found["deploy"]["instructions"])  # followed in place: it has files beside it

    def test_a_link_out_of_the_project_is_not_followed(self):
        outside = self.root.parent / "elsewhere"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: Out\n---\nsecret")
        (self.root / ".claude/skills").mkdir(parents=True)
        (self.root / ".claude/skills/out").symlink_to(outside)
        self.assertNotIn("out", [w["id"] for w in workflows.available(self.root)])


class Using(Base):
    def spec(self, argv):
        return Path(argv[argv.index("--spec-file") + 1]).read_text()

    def test_the_job_gets_the_text_and_remembers_which_version_it_used(self):
        workflows.save(self.root, "project", MINE)
        params = {"type": "freestyle", "summary": "Only the API pages", "workflow": "project:tidy-the-docs"}
        argv = web.build_new_job(params, self.root)
        for said in ("Only the API pages", "## Workflow: Tidy the docs", "Compare docs with code.", "### Done when\n- Links work"):
            self.assertIn(said, self.spec(argv))
        self.assertEqual(params["_fields"]["workflow"]["id"], "tidy-the-docs")
        before = params["_fields"]["workflow"]["version"]
        workflows.save(self.root, "project", {**MINE, "instructions": "Different."}, replace=True)
        web.build_new_job(params, self.root)
        self.assertNotEqual(params["_fields"]["workflow"]["version"], before)

    def test_a_workflow_chooses_the_kind_of_work_and_never_starts_or_approves_anything(self):
        for given, planner in (("freestyle", "bug"), ("feature", "feature")):  # a kind the person chose stays
            argv = web.build_new_job({"type": given, "workflow": "builtin:fix-crashes"}, self.root)
            self.assertEqual(argv[argv.index("new_job.py") + 1], planner)
            self.assertNotIn("--yolo", argv)

    def test_one_that_is_gone_says_so(self):
        with self.assertRaisesRegex(web.UIError, "no workflow called"):
            web.build_new_job({"summary": "x", "workflow": "project:gone"}, self.root)

    def test_every_built_in_one_is_valid_and_can_be_planned(self):
        for w in workflows.BUILTIN:
            self.assertEqual({k: v for k, v in workflows.clean(w).items()}, w)
            web.build_new_job({"type": "freestyle", "workflow": f"builtin:{w['id']}"}, self.root)

    def test_a_finished_job_becomes_one_to_edit(self):
        job = {"job_id": "j", "title": "Tidy docs", "type": "feature-plan", "raw_input": "Compare docs.\n\n## Attachments\n\n### Log: x",
               "plan": {"acceptance_criteria": ["Links work", {"text": "No dead pages"}], "test_cases": [{"title": "Link check"}]}}
        made = workflows.from_job(job)
        self.assertEqual((made["instructions"], made["deliverables"], made["verification"]), ("Compare docs.", ["Links work", "No dead pages"], ["Link check"]))
        self.assertEqual(workflows.save(self.root, "project", made)["from_job"], "j")


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class Page(unittest.TestCase):
    def run_js(self, body):
        script = f"""globalThis.esc = (x) => String(x ?? "").replace(/[&<>"]/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}})[c]);
require({json.dumps(str(STATIC / "workflows.js"))}); const W = globalThis.Workflows;
const list = [{{scope:"builtin",id:"a",name:"A"}},{{scope:"project",id:"b",name:"<B>",summary:"x"}}];
console.log(JSON.stringify({body}))"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_menu_has_one_row_and_the_list_says_what_each_is_for(self):
        self.assertEqual(self.run_js("W.menuHtml(list)").count("<button"), 1)
        html = self.run_js("W.pickerHtml(list, 'project:b')")
        self.assertLess(html.index("This project"), html.index("Built in"))
        self.assertNotIn("<B>", html)
        self.assertIn("<span>x</span>", html)                                 # in view, not only on hover: phones have none
        self.assertEqual(html.count('aria-current="true"'), 1)
        self.assertIn('data-workflow-pick="manage"', html)
        self.assertEqual(self.run_js("[W.menuHtml([]), W.chipHtml(list, 'project:gone'), W.chipHtml(list, '')]"), ["", "", ""])

    def test_choosing_one_closes_the_list_and_closing_it_chooses_nothing(self):
        script = f"""globalThis.esc = String; require({json.dumps(str(STATIC / "workflows.js"))});
const assert = require("node:assert/strict"); let click = null, tapped = "builtin:a";
const body = {{ addEventListener: (_, f) => {{ click = f; }}, removeEventListener: () => {{ click = null; }} }};
globalThis.document = {{ querySelector: (s) => (s === "#dialog-body" ? body : {{ close() {{}} }}) }};
globalThis.formDialog = async () => {{ if (tapped) click({{ target: {{ closest: () => ({{ dataset: {{ workflowPick: tapped }} }}) }} }}); return tapped ? null : {{}}; }};
(async () => {{
  const list = [{{ scope: "builtin", id: "a", name: "A" }}];
  assert.equal(await Workflows.pick(list), "builtin:a");
  tapped = "manage"; assert.equal(await Workflows.pick(list), "manage");
  tapped = ""; assert.equal(await Workflows.pick(list), null);
  assert.equal(click, null);
}})().catch((e) => {{ console.error(e); process.exit(1); }});"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_new_job_has_one_add_button(self):
        app = (STATIC / "app.js").read_text()
        menu = app[app.index("const contextMenuHtml = `<details"):app.index("const afterEntryHtml")]
        self.assertEqual(menu.count("<summary"), 1)
        self.assertLess(menu.index("Workflows.menuHtml(workflows)"), menu.index("</details>"))

    def test_only_saved_ones_can_be_edited_or_deleted(self):
        html = self.run_js("W.listHtml(list)")
        self.assertEqual((html.count('op="edit"'), html.count('op="delete"'), html.count('op="copy"')), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
