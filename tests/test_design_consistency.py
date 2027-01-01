"""The design system has one authority for its numbers (style.css) and one rendering for each repeated pattern. These tests keep the
documentation from drifting from the CSS and a repeated control from being drawn twice."""
import json
import html
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "orchestrator/web/static"
CSS = (STATIC / "style.css").read_text(encoding="utf-8")
APP = (STATIC / "app.js").read_text(encoding="utf-8")
DOC = (ROOT / "docs/web-ui-conventions.md").read_text(encoding="utf-8")
REFERENCE = (ROOT / "docs/web-ui-reference.md").read_text(encoding="utf-8")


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
        self.assertNotRegex(DOC + REFERENCE, r"min-height: [34][0-9]px", "say var(--control-*), not a number that can drift")

    def test_the_superseded_type_spec_says_so(self):
        spec = (ROOT / "docs/superpowers/specs/2026-11-07-web-ui-type-and-alignment-design.md").read_text(encoding="utf-8")
        self.assertIn("Superseded values", spec)
        self.assertIn("style.css", spec)


class OnePatternOneRenderingTests(unittest.TestCase):
    def test_action_row_layout_is_shared(self):
        self.assertIn("Html.actionRow", DOC)
        self.assertIn("Html.actionRow", REFERENCE)
        for marker in ("function automatedChecksHtml(", "const gapsHtml = gaps.length", "const machineRow =", 'id="preflight-list"'):
            start = APP.index(marker)
            self.assertIn("Html.actionRow(", APP[start:start + 3500])
        self.assertNotIn("#automated-checks .item", CSS)
        self.assertNotIn(".docs-gaps .item", CSS)
        row = CSS.split(".item.action-row {", 1)[1].split("}", 1)[0]
        self.assertIn("align-items: center", row)
        self.assertIn("minmax(0, 1fr) auto", row)
        self.assertIn(".action-row-details { grid-column: 1 / -1", CSS)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_row_escapes_title_and_omits_empty_slots(self):
        subprocess.run(["node", "-e", """
require(process.argv[1]);
const assert = require('node:assert/strict');
const simple = Html.actionRow({title:'A & <B>'});
assert(simple.includes('A &amp; &lt;B&gt;'));
assert(!simple.includes('class="side"') && !simple.includes('action-row-details'));
const row = Html.actionRow({title:'Build', action:'Run', overflow:'Menu', details:'Command', wideAction:true});
assert(row.includes('wide-action'));
assert(row.includes('<div class="side">RunMenu</div>'));
assert(row.indexOf('RunMenu') < row.indexOf('Command'));
""", str(STATIC / "html.js")], check=True, timeout=10)

    def test_the_documented_patterns_name_helpers_that_exist(self):
        section = DOC[DOC.index("## Canonical component patterns"):DOC.index("## Actions")]
        for helper in re.findall(r"`(\w+)`", section):
            if helper.startswith(("run", "job")) and helper[0].islower() and not helper.startswith("job-"):
                self.assertIn(f"function {helper}(", APP, f"{helper} is documented as a pattern's renderer but is not defined")

    def test_a_repeated_control_is_drawn_once_and_handled_once(self):
        self.assertEqual(APP.count("data-job-yolo"), 0, "a job has no switches on its page: they are on New job and in the Job settings dialog")
        self.assertEqual(APP.count("data-job-free"), 0)
        self.assertEqual(APP.count("<span>Free AI only</span>"), 0, "Home has no project-wide switch")
        self.assertNotIn("executionSelect(", APP)
        self.assertIn("Html.executionSwitches(", APP)
        self.assertNotIn("<span>Free</span>", APP, "one name for the switch")

    def test_the_conventions_do_not_ask_for_a_generic_rerun_on_a_jobs_run_page(self):
        for line in (DOC + REFERENCE).splitlines():
            if "#i-refresh" in line and "rerun" in line.lower():
                self.assertIn("no job", line, "a rerun icon is only for a run that belongs to no job: " + line[:120])

    def test_the_audit_names_every_area_and_its_states(self):
        section = REFERENCE[REFERENCE.index("## Design audit coverage"):]
        for area in ("Home", "Job detail", "Run detail", "New job", "Product", "Configuration", "Machines", "Tests and verification",
                     "Activity", "Git and delivery", "Dialogs and notifications"):
            self.assertRegex(section, rf"\| {re.escape(area)} \|", area)
        self.assertIn("historical (the job has moved on)", section, "a failed run is a state to capture, not only the default job page")
        self.assertIn("360, 430 and 1440", section)


class RulebookTests(unittest.TestCase):
    """The conventions are handed to the AI reviewer cut at a fixed length, so a rule past that point is a rule nobody applies."""

    def test_the_reviewer_reads_every_rule(self):
        from orchestrator import ux_review
        path, text = ux_review.conventions_text(ROOT)
        self.assertEqual(path, "docs/web-ui-conventions.md")
        self.assertEqual(text, DOC, "the conventions are longer than the reviewer is given: move detail to docs/web-ui-reference.md")

    def test_builders_get_the_ten_rules_and_the_components(self):
        from orchestrator import design_system
        self.assertLess(DOC.index("## Actions"), design_system.MAX_CONTEXT_CHARS, "builders are given only the start of this file")

    def test_the_ten_rules_come_first(self):
        first = DOC[DOC.index("\n## "):].split("\n## ")[1]
        self.assertEqual(re.findall(r"^(\d+)\. \*\*", first, re.M), [str(n) for n in range(1, 11)])

    def test_settled_rules_are_not_contradicted(self):
        for wrong, settled in {
            r"primary (?:one )?first": "the main action comes last",
            r"rows carry no buttons": "a Home row has at most one button, when the job needs something",
            r"\| Last modified \| yes": "a Home row has no date",
            r"\*\*Project status\*\* card": "that card is part of the Jobs list now",
            r"\*\*Version history\*\*[^\n]*folds along the bottom": "version history has its own page",
        }.items():
            self.assertNotRegex(DOC + REFERENCE, wrong, settled)

    def test_every_token_and_class_it_names_exists(self):
        for token in set(re.findall(r"`(--[a-z0-9-]+)`", DOC + REFERENCE)):
            self.assertRegex(CSS, rf"(?m){re.escape(token)}:", token)
        for name in set(re.findall(r"`\.(t-[a-z]+)`", DOC)):
            self.assertIn(f".{name} ", CSS, name)

    def test_the_two_files_point_at_each_other(self):
        self.assertIn("(web-ui-reference.md)", DOC)
        self.assertIn("(web-ui-conventions.md)", REFERENCE)


class DividerTests(unittest.TestCase):
    def test_lines_between_things_use_the_divider_colour_in_both_themes(self):
        css = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
        self.assertNotRegex(css, r"border-(?:top|bottom|left|right): 1px solid var\(--border\)")
        self.assertEqual(css.count("--divider: #"), css.count("--border: #"))  # every theme that sets one sets both


class HandWrittenMarkupOnlyGoesDownTests(unittest.TestCase):
    """Markup written by hand where a shared pattern exists, counted across the page scripts. These are ceilings, never targets."""
    SLACK = 10  # lower a ceiling once this many are gone, so the room can't be used up again
    CEILINGS = {  # what: (how it is written, how many there are, what to use instead)
        "inline styles": (r'style="', 18, "a class in style.css that uses the tokens"),
        "buttons": (r'class="btn\b', 769, "Html.button (html.js)"),
        "cards": (r'class="card[ "]', 193, "Html.statusCard for the state of a job or run, or a card the page already has"),  # +1 #home-creation-prompt, +4 pages.planning detail page, +1 #job-preview-card (a result to open, not a state)
        "notices": (r'class="notice\b', 82, "Html.statusCard, or a line in the card it is about"),
    }

    def test_button_labels_are_three_words_at_most(self):
        """One to three words on a button, and on a dialog's main button. The card or dialog around it says the rest."""
        label = re.compile(r'class="btn\b[^>]*>(?:\s*<svg.*?</svg>|<span>)*\s*([^<$`]+)<|(?:okLabel|cancelLabel|label): "([^"]+)", (?:tone|href|attrs)|>`, "([^".]+)"[,)]')
        for p in sorted(STATIC.glob("*.js")):
            for m in label.finditer(p.read_text(encoding="utf-8")):
                words = [w for w in html.unescape(m[1] or m[2] or m[3]).replace('">', "}>").split("}>")[-1].split() if re.search(r"\w", w)]
                self.assertLessEqual(len(words), 3, f"{p.name}: “{' '.join(words)}”")

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_a_dialog_with_nothing_to_cancel_has_one_button(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        script = """const els={}; const el=(s)=>els[s]??={classList:{add(){},remove(){}},addEventListener(){},querySelector(){},blur(){},focus(){},open:true};
const $=(s)=>/textarea|dialog-close/.test(s)?null:el(s), document={};
""" + app[app.index("function formDialog("):app.index("const globalDialog")] + """
const out=[["OK"],["Close"],["Close",{cancelLabel:"Close"}],["Got it"],["Delete job"],["Done",{cancelLabel:"Close"}]].map(([ok,o])=>{formDialog("T","",ok,o);return els["#dialog-cancel"].hidden});
const classes=[{danger:true},{danger:false}].map((o)=>{formDialog("T","","Stop job",o);return [els["#dialog-cancel"].className,els["#dialog-ok"].className]});
console.log(JSON.stringify({out,classes}));"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        got = json.loads(out.stdout or "null")
        self.assertEqual(got["out"], [True, True, True, True, False, False], out.stderr)
        self.assertEqual(got["classes"], [["btn", "btn danger"], ["btn danger", "btn primary"]], out.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_a_confirmation_has_the_name_of_the_button_that_opened_it(self):
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        script = """const asked=[], esc=String, state={actions:{resume:{title:"Retry job",confirm:"c"},distribute:{title:"Distribute build for testing",confirm:"c"}}};
const formDialog=async(title,body,ok)=>{asked.push([title,ok]);return null};
""" + app[app.index("async function runAction("):app.index("\nfunction formDialog(")] + """
(async()=>{ await runAction("resume",{},{button:{textContent:" Resume run "}}); await runAction("resume",{}); await runAction("distribute",{},{button:{textContent:""}});
await runAction("resume",{},{button:{textContent:"Start this whole job again"}}); console.log(JSON.stringify(asked)); })();"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(json.loads(out.stdout or "null"), [["Resume run", "Resume run"], ["Retry job", "Retry job"],
                         ["Distribute build for testing", "Continue"], ["Retry job", "Retry job"]], out.stderr)

    def test_no_new_hand_written_markup(self):
        scripts = [p for p in sorted(STATIC.glob("*.js")) if p.name != "html.js"]
        text = "".join(re.sub(r"(?m)^\s*//.*$", "", p.read_text(encoding="utf-8")) for p in scripts)
        for what, (pattern, ceiling, instead) in self.CEILINGS.items():
            with self.subTest(what):
                found = len(re.findall(pattern, text))
                self.assertLessEqual(found, ceiling, f"{found - ceiling} more hand-written {what} than before. Use {instead}. If no shared "
                                     "pattern fits, raise the ceiling in the same commit and say why.")
                self.assertGreater(found, ceiling - self.SLACK, f"There are only {found} hand-written {what} now. Lower the ceiling to {found}.")

    def test_the_button_helper_escapes_its_text_and_keeps_its_hooks(self):
        script = """require(process.argv[1]); const b = globalThis.Html.button;
console.log(JSON.stringify([b({label: "<Go>", tone: "primary", attrs: 'data-x="1"'}), b({label: "Open", href: "#/a?b=1&c=2"}), b({label: "Wait", why: "A run is going"})]));"""
        out = subprocess.run(["node", "-e", script, str(STATIC / "html.js")], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [
            '<button type="button" class="btn small primary" data-x="1">&lt;Go&gt;</button>',
            '<a class="btn small" href="#/a?b=1&amp;c=2">Open</a>',
            '<button type="button" class="btn small" disabled data-why="A run is going">Wait</button>',
        ])

    def test_pressed_state_tokens_cover_buttons_icons_and_chevrons(self):
        for token in ("--press-scale", "--press-icon-scale", "--press-glow", "--press-inset", "--press-surface"):
            self.assertIn(token, CSS, f"missing pressed-state token {token} in style.css")
        self.assertIn(':where(button, [role="button"]):not(:disabled):not([aria-disabled="true"]):active', CSS)
        self.assertIn('.btn.icon-only:active:not(:disabled):not([aria-disabled="true"])', CSS)
        self.assertIn(':where(details > summary, .fold > summary, .dep-row-summary, .run-step-head):active', CSS)
        self.assertIn(':where(.fold > summary, details > summary):active::after', CSS)
        # Ensure existing custom button :active blocks don't clobber the pressed-state tokens.
        for selector in (".dialog-close-btn:active", ".sso-btn:active", ".home-new-job-btn:active",
                         ".back-link:active:not(:disabled)", ".home-health-trigger:active", ".ask-ai-btn:active"):
            m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
            self.assertIsNotNone(m, f"missing {selector} rule in style.css")
            self.assertIn("--press-", m.group(1), f"{selector} should use --press-* design system tokens")
            self.assertNotIn("box-shadow: none", m.group(1), f"{selector} must not strip pressed glow")


if __name__ == "__main__":
    unittest.main()
