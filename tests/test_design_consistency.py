"""The design system has one authority for its numbers (style.css) and one rendering for each repeated pattern. These tests keep the
documentation from drifting from the CSS and a repeated control from being drawn twice."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "orchestrator/web/static"
CSS = (STATIC / "style.css").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")
DOC = (ROOT / "docs/web-ui-conventions.md").read_text(encoding="utf-8")


def css_value(token: str) -> str:
    match = re.search(rf"^\s*{re.escape(token)}:\s*([0-9.]+)(?:px)?\s*;", CSS, re.M)
    if not match:
        raise AssertionError(f"{token} has no plain number in style.css")
    return match.group(1)


class DocumentedValuesMatchTheCssTests(unittest.TestCase):
    def table_row(self, label):
        row = next((line for line in DOC.splitlines() if line.startswith(f"| {label} |")), None)
        self.assertIsNotNone(row, f"conventions has a {label} row")
        return row

    def check(self, label):
        documented = re.findall(r"`(--[a-z0-9-]+)`\s+(\d+)", self.table_row(label))
        self.assertTrue(documented, label)
        for token, value in documented:
            self.assertEqual(value, css_value(token), f"{token}: conventions says {value}, style.css says {css_value(token)} (style.css is the authority)")

    def test_spacing(self):
        self.check("Spacing")

    def test_type_sizes(self):
        self.check("Type size")

    def test_type_weights(self):
        self.check("Type weight")

    def test_radii(self):
        self.check("Radius")

    def test_control_heights(self):
        self.check("Control height")

    def test_no_hand_written_control_height_in_the_conventions(self):
        self.assertNotRegex(DOC, r"min-height: 3[0-9]px", "say var(--control-*), not a number that can drift")

    def test_the_superseded_type_spec_says_so(self):
        spec = (ROOT / "docs/superpowers/specs/2026-11-07-web-ui-type-and-alignment-design.md").read_text(encoding="utf-8")
        self.assertIn("Superseded values", spec)
        self.assertIn("style.css", spec)


class OnePatternOneRenderingTests(unittest.TestCase):
    def test_the_documented_patterns_name_helpers_that_exist(self):
        section = DOC[DOC.index("## Canonical component patterns"):DOC.index("## Keeping the system consistent")]
        for helper in re.findall(r"`(\w+)`", section):
            if helper.startswith(("run", "job")) and helper[0].islower() and not helper.startswith("job-"):
                self.assertIn(f"function {helper}(", APP, f"{helper} is documented as a pattern's renderer but is not defined")

    def test_a_repeated_control_is_drawn_once_and_handled_once(self):
        self.assertEqual(APP.count('data-job-yolo="'), 1, "the YOLO switch has one rendering, shared by the job page and the run card")
        self.assertEqual(APP.count('data-job-free="'), 1)
        self.assertEqual(APP.count('"[data-job-yolo], [data-job-free]"'), 1, "and one listener")
        self.assertEqual(APP.count("<span>Free AI only</span>"), 1)
        self.assertNotIn("<span>Free</span>", APP, "one name for the switch")

    def test_the_conventions_do_not_ask_for_a_generic_rerun_on_a_jobs_run_page(self):
        for line in DOC.splitlines():
            if "#i-refresh" in line and "rerun" in line.lower():
                self.assertIn("no job", line, "a rerun icon is only for a run that belongs to no job: " + line[:120])

    def test_the_audit_names_every_area_and_its_states(self):
        section = DOC[DOC.index("## Design audit coverage"):]
        for area in ("Home", "Job detail", "Run detail", "New job", "Product", "Configuration", "Machines", "Tests and verification",
                     "Activity", "Git and delivery", "Dialogs and notifications"):
            self.assertRegex(section, rf"\| {re.escape(area)} \|", area)
        self.assertIn("historical (the job has moved on)", section, "a failed run is a state to capture, not only the default job page")
        self.assertIn("360, 430 and 1440", section)


class DividerTests(unittest.TestCase):
    def test_lines_between_things_use_the_divider_colour_in_both_themes(self):
        css = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertNotRegex(css, r"border-(?:top|bottom|left|right): 1px solid var\(--border\)")
        self.assertEqual(css.count("--divider: #"), css.count("--border: #"))  # every theme that sets one sets both


if __name__ == "__main__":
    unittest.main()
