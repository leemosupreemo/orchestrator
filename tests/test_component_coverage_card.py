"""The Tests page's coverage by component: a percentage only where lines were measured, a plain file count where all that's known is that
a test mentions the file, the explanation behind an "i", and grouping as a secondary control."""
import json
import re
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"
APP = (STATIC / "app.js").read_text()


def between(start: str, end: str) -> str:
    i = APP.index(start)
    return APP[i:APP.index(end, i)]


class ComponentCardTests(unittest.TestCase):
    def render(self, *components, role="owner"):
        source = between("// How tested a component is.", "// The checks Orchestrator found in the project")
        data = {"platforms": {"measured_at": 1, "platforms": [{"name": "docs", "paths": ["docs"], "label": "Other", "lines": 104, "files": 1, "tests": 0,
                "tested_files": 0, "untested_files": 0, "gaps": [], "languages": [{"name": "Python"}], **c} for c in components]}}
        script = (f"require({json.dumps(str(STATIC / 'html.js'))});const esc="
                  "v=>String(v??''),ago=()=>'2h ago',plural=(n,w)=>n+' '+w+(n===1?'':'s'),infoPopover=(i,l,h)=>'<i>'+h+'</i>';"
                  f"const state={{you:{{role:{json.dumps(role)}}}}};{source};console.log(componentCoverageHtml({json.dumps(data)}))")
        return subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout

    def test_an_estimate_is_a_file_count_never_a_percentage_or_a_bar(self):
        html = self.render({"name": "daoc-bot", "files": 1, "tested_files": 1, "percent": 100})
        shown = html[html.index('class="plat"'):]
        self.assertIn("<strong>1/1 file</strong>", shown)
        self.assertIn("referenced by tests", shown)
        for wrong in ("%", "plat-bar", "0 tests"):
            self.assertNotIn(wrong, shown)

    def test_measured_lines_come_first_and_say_how_much_of_the_component_they_cover(self):
        html = self.render({"files": 60, "tested_files": 9, "untested_files": 51, "gaps": [{"path": "a.py", "lines": 9}],
                            "measured": {"percent": 72, "covered": 72, "lines": 100, "files": 3, "gaps": [{"path": "b.py", "lines": 50, "uncovered": 28}]}})
        self.assertIn("72%", html)
        self.assertIn("of lines run by tests, in 3 of 60 files", html)
        self.assertNotIn("9/60", html)
        self.assertLess(html.index("b.py"), html.index("Files missing test references (51)"))
        self.assertIn("The 1 largest are shown.", html)
        for path in ("a.py", "b.py"):                          # the icon names its file, and the list says what it does
            self.assertIn(f'aria-label="Add tests for {path}"', html)
        self.assertNotIn(">Add tests<", html)
        self.assertEqual(html.count("opens a new job to write tests for that file."), 2)

    def test_nothing_is_repeated_and_the_explanation_is_in_the_header_not_a_footer(self):
        html = self.render({})
        header, body = html.split('<div class="card-b', 1)
        self.assertIn("Test coverage by component", header)
        self.assertIn("is an estimate", header)
        self.assertIn('aria-label="Edit groups"', header)   # an icon still says what it is
        self.assertEqual(re.sub(r"<[^>]*>", " ", body).split(), "stack gap-16\"> docs 104 lines · Python 0/1 file referenced by tests".split())

    def test_only_an_owner_can_edit_groups(self):
        self.assertNotIn("Edit groups", self.render({}, role="member"))

    def test_the_explanation_opens_on_a_tap(self):
        tip = between("const infoPopover =", "document.addEventListener")
        for bit in ("popovertarget=", " popover ", 'aria-label="${esc(label)}"'):
            self.assertIn(bit, tip)


class GroupsDialogTests(unittest.TestCase):
    dialog = between("async function editPlatforms(", "function collectPlatforms(")

    def test_it_says_that_grouping_only_affects_reporting(self):
        self.assertIn('formDialog("Manage component groups"', self.dialog)
        self.assertIn("Grouping only changes how test numbers are shown, not your code or how tests run.", self.dialog)

    def test_the_columns_are_labelled_and_the_buttons_say_what_they_do(self):
        for bit in (">Name<", ">What it is<", "Folders it covers, separated by commas", "Add a group", "To remove a group, clear its name.",
                    "Go back to automatic groups, found from your folders"):
            self.assertIn(bit, self.dialog)

    def test_the_labels_line_up_with_the_row_and_are_hidden_on_phones(self):
        css = (STATIC / "style.css").read_text()
        row = re.search(r"\.plat-edit-row \{ display: grid; grid-template-columns: ([^;]+);", css).group(1)
        head = re.search(r"\.plat-edit-head \{ display: grid; grid-template-columns: ([^;]+);", css).group(1)
        self.assertEqual(row, head)
        self.assertRegex(css, r"@media \(max-width: 640px\) \{[^\n]*\.plat-edit-head \{ display: none; \}")

    def test_what_the_dialog_collects_is_unchanged(self):
        self.assertIn('name="reset"', self.dialog)
        self.assertIn("platformRowHtml(", self.dialog)
        self.assertIn('id="platform-add-row"', self.dialog)

    def test_the_user_guide_uses_the_new_name(self):
        guide = (STATIC / "docs" / "user-guide.md").read_text()
        self.assertIn("**Edit groups**", guide)
        self.assertNotIn("how it's split", guide)


if __name__ == "__main__":
    unittest.main()
