"""Files for context on a new job: any job can attach documents, images, data or code, and pick files the project
already has (its documents, and files attached to earlier jobs) from a menu (orchestrator/web/server.py,
new_job_form.py, the New job form in app.js)."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import new_job_form
from orchestrator.web import server as ui
from tests.test_web_ui import make_project

STATIC = Path(__file__).resolve().parents[1] / "orchestrator/web/static"


class UploadKindTests(unittest.TestCase):
    def test_documents_data_and_code_can_be_attached(self):
        for name, kind in (("spec.docx", "document"), ("data.csv", "document"), ("plan.yaml", "document"), ("Match.swift", "document"),
                           ("shot.png", "image"), ("notes.md", "log"), ("mock.pdf", "design")):
            self.assertEqual(new_job_form.upload_kind(name), kind, name)
        self.assertEqual(new_job_form.reference_type("data.csv"), "text_reference")
        self.assertEqual(new_job_form.reference_type("spec.docx"), "file_reference")
        with self.assertRaisesRegex(new_job_form.FormError, "a document or spreadsheet"):
            new_job_form.upload_kind("tool.exe")


class ContextFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_project(self.root)
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "multiplayer.md").write_text("# Multiplayer design\nMatches last 10 minutes.\n")
        self.upload = ui.save_upload(self.root, "lobby-notes.md", b"Earlier notes")

    def tearDown(self):
        self.tmp.cleanup()

    def spec_of(self, argv):
        return Path(argv[argv.index("--spec-file") + 1]).read_text()

    def test_the_menu_lists_the_projects_documents_and_earlier_attachments(self):
        groups = {g["label"]: g["files"] for g in ui.context_files(self.root)["groups"]}
        docs = {f["path"]: f for f in groups["This project's documents"]}
        self.assertEqual((docs["docs/multiplayer.md"]["name"], docs["docs/multiplayer.md"]["source"]), ("Multiplayer design", "project"))
        [earlier] = groups["Attached to earlier jobs"]
        self.assertEqual((earlier["path"], earlier["name"], earlier["source"]), (self.upload["path"], "lobby-notes.md", "upload"))

    def test_a_chosen_project_document_is_referenced_where_it_is(self):
        spec = self.spec_of(ui.build_new_job({"type": "feature", "summary": "Add rematch", "project_files": ["docs/multiplayer.md"]}, self.root))
        self.assertIn("- Multiplayer design (text_reference): `docs/multiplayer.md`", spec)

    def test_only_files_the_menu_offers_can_be_chosen(self):
        for path in ("../outside.md", ".git/config", "src/secret.env", "docs/nope.md"):
            with self.subTest(path), self.assertRaisesRegex(ui.UIError, "isn't one of this project's documents"):
                ui.build_new_job({"type": "feature", "summary": "x", "project_files": [path]}, self.root)

    def test_a_text_file_is_a_file_to_open_except_in_a_bug_report(self):
        feature = self.spec_of(ui.build_new_job({"type": "feature", "summary": "Add rematch", "files": [self.upload["path"]]}, self.root))
        self.assertIn(f"- lobby-notes.md (text_reference): `{self.upload['path']}`", feature)   # the whole file, opened
        self.assertNotIn("### Log:", feature)
        bug = self.spec_of(ui.build_new_job({"type": "bug", "summary": "Seat empty", "files": [self.upload["path"]]}, self.root))
        self.assertIn("### Log: lobby-notes.md", bug)                                           # a bug's log: its end, pasted in

    def test_quick_and_freestyle_jobs_take_files_too(self):
        for job_type in ("quick", "freestyle"):
            argv = ui.build_new_job({"type": job_type, "summary": "Tidy the lobby", "project_files": ["docs/multiplayer.md"]}, self.root)
            text = " ".join(argv) + (self.spec_of(argv) if "--spec-file" in argv else "")
            self.assertIn("docs/multiplayer.md", text, job_type)


class FormTests(unittest.TestCase):
    APP = (STATIC / "app.js").read_text()

    def test_every_kind_of_job_offers_files_and_the_project_menu(self):
        form = self.APP[self.APP.index("pages.new = async"):self.APP.index("const mine = () =>")]
        self.assertIn("${projectFilePickerHtml(contextGroups)}", form)           # in every upload box
        self.assertIn('${contextBox()}', form.split('case "feature"')[1].split('case "design"')[0])
        self.assertEqual(form.split('case "freestyle"')[1].count("${contextBox()}"), 2)  # freestyle and quick change
        submit = self.APP[self.APP.index("const params = { type: st.type"):]
        self.assertIn('files: mine().filter((u) => u.source !== "project").map((u) => u.path)', submit)
        self.assertIn('project_files: mine().filter((u) => u.source === "project").map((u) => u.path)', submit)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_the_menu_groups_the_files_and_names_each(self):
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s) };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function projectFilePickerHtml('), src.indexOf('pages.new = async')), ctx);
console.log(JSON.stringify([ctx.projectFilePickerHtml(JSON.parse(process.argv[2])), ctx.projectFilePickerHtml([])]));
"""
        groups = [{"label": "This project's documents", "files": [{"path": "docs/a.md", "name": "Design", "detail": "docs/a.md", "source": "project"}]},
                  {"label": "Attached to earlier jobs", "files": [{"path": ".orchestrator/ui/uploads/x-n.md", "name": "n.md", "detail": "5 bytes", "size": 5, "source": "upload"}]}]
        html, empty = json.loads(subprocess.run(["node", "-e", script, str(STATIC / "app.js"), json.dumps(groups)], capture_output=True,
                                                text=True, check=True).stdout)
        self.assertIn('<option value="">Add a file from this project…</option>', html)
        self.assertIn('<optgroup label="This project\'s documents"><option value="docs/a.md" data-source="project" data-name="Design">Design · docs/a.md</option>', html)
        self.assertIn('data-source="upload" data-name="n.md" data-size="5">n.md</option>', html)
        self.assertEqual(empty, "")


if __name__ == "__main__":
    unittest.main()
