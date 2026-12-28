from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchestrator import new_job_form as N  # noqa: E402


class ComposeTests(unittest.TestCase):
    def test_bug_matches_the_terminal_flow(self):
        short, spec = N.compose("bug", {"summary": "Seat empty after rejoin", "repro": "1. Join\n2. Background", "expected": "Seat is kept"})
        self.assertEqual(short, "Seat empty after rejoin")
        self.assertEqual(spec, "SUMMARY: Seat empty after rejoin\n\nREPRO STEPS:\n1. Join\n2. Background\n\nEXPECTED BEHAVIOR:\nSeat is kept")

    def test_optional_bug_fields_may_be_blank(self):
        _, spec = N.compose("bug", {"summary": "Crash"})
        self.assertIn("REPRO STEPS:\n\n", spec)
        self.assertTrue(spec.endswith("EXPECTED BEHAVIOR:\n"))

    def test_design_carries_the_look_and_feel_with_a_default(self):
        self.assertIn("PREFERRED VIBE: glassmorphism", N.compose("design", {"summary": "Profile screen", "vibe": "glassmorphism"})[1])
        self.assertIn(f"PREFERRED VIBE: {N.DEFAULT_VIBE}", N.compose("design", {"summary": "Profile screen"})[1])
        self.assertTrue(N.compose("design", {"summary": "Profile screen", "vibe": "Cyberpunk, neon"})[1].startswith("DESIGN VISION: Profile screen"))

    def test_any_job_carries_the_other_kinds_context_once(self):
        # Adaptive intake slice 1: context is added to a job whatever its shortcut, and lands where its spec has no place for it.
        _, spec = N.compose("feature", {"summary": "Rematch", "repro": "1. Finish a match", "expected": "A rematch button",
                                        "vibe": "match this project's existing look", "subsystems": "Lobby", "test_cases": "Both accept"})
        for section in ("VISION: Rematch", "REPRO STEPS:\n1. Finish a match", "EXPECTED BEHAVIOR:\nA rematch button",
                        "PREFERRED LOOK AND FEEL: match this project's existing look", "AREA TO TEST: Lobby", "SPECIFIC TEST CASES:\nBoth accept"):
            self.assertIn(section, spec)
        _, bug = N.compose("bug", {"summary": "Crash", "repro": "1. Join", "vibe": "dark"})
        self.assertEqual(bug.count("REPRO STEPS:"), 1)                          # a bug's own section, not repeated
        self.assertIn("PREFERRED LOOK AND FEEL: dark", bug)
        _, design = N.compose("design", {"summary": "Profile", "vibe": "dark", "test_cases": "Edit saves"})
        self.assertNotIn("PREFERRED LOOK AND FEEL", design)                     # Design has PREFERRED VIBE already
        self.assertIn("SPECIFIC TEST CASES:\nEdit saves", design)
        _, freestyle = N.compose("freestyle", {"summary": "Make onboarding nicer", "vibe": "playful"})
        self.assertTrue(freestyle.endswith("PREFERRED LOOK AND FEEL: playful"))
        self.assertEqual(N.compose("quick", {"summary": "Rename Foo"}), ("Rename Foo", ""))
        self.assertEqual(N.compose("quick", {"summary": "Rename Foo", "expected": "Bar everywhere"})[1], "EXPECTED BEHAVIOR:\nBar everywhere")

    def test_coverage_and_feature(self):
        self.assertEqual(N.compose("coverage", {"summary": "Lobby", "subsystems": "Seat service"})[1], "COVERAGE FOCUS: Lobby\n\nSUBSYSTEMS: Seat service")
        self.assertIn("SUBSYSTEMS: Lobby", N.compose("coverage", {"summary": "Lobby"})[1])
        _, spec = N.compose("coverage", {"summary": "Lobby", "test_cases": "TC-1: Rejoin\nTC-4: Seat timeout", "details": "Verify network recovery"})
        self.assertIn("COVERAGE FOCUS: Lobby", spec)
        self.assertIn("SPECIFIC TEST CASES:\nTC-1: Rejoin\nTC-4: Seat timeout", spec)
        self.assertIn("ADDITIONAL DETAILS:\nVerify network recovery", spec)
        _, spec = N.compose("feature", {"summary": "Add rematch", "details": "Either player can ask"})
        self.assertEqual(spec, "VISION: Add rematch\n\nADDITIONAL DETAILS:\nEither player can ask")

    def test_quick_is_just_the_instruction(self):
        self.assertEqual(N.compose("quick", {"summary": "Rename Foo to Bar everywhere\nand update docs"}), ("Rename Foo to Bar everywhere\nand update docs", ""))

    def test_the_title_is_the_first_line_and_capped(self):
        short, _ = N.compose("feature", {"summary": "x" * 600 + "\nsecond"})
        self.assertEqual(len(short), 500)

    def test_freestyle_is_the_request_in_their_own_words(self):
        short, spec = N.compose("freestyle", {"summary": "The lobby feels slow and I want people to find a game faster\nmaybe show who's online"})
        self.assertEqual(short, "The lobby feels slow and I want people to find a game faster")
        self.assertTrue(spec.startswith("REQUEST (in their own words, no job type chosen):\nThe lobby feels slow"))
        self.assertIn("maybe show who's online", spec)

    def test_freestyle_asks_a_question_or_two_when_it_matters_and_stops_after_three_rounds(self):
        first = N.freestyle_note(0)
        self.assertIn("## Freestyle request", first)
        self.assertIn("`clarification_needed`", first)
        self.assertIn("one or two", first)
        self.assertIn("follow-up", first)
        self.assertIn(f"up to {N.FREESTYLE_MAX_ROUNDS}", first)
        done = N.freestyle_note(N.FREESTYLE_MAX_ROUNDS)
        self.assertIn("Don't ask again", done)
        self.assertNotIn("one or two short", done)
        self.assertEqual(N.FREESTYLE_MAX_ROUNDS, 3)

    def test_a_summary_is_required(self):
        for kind in ("bug", "feature", "design", "coverage", "quick", "freestyle"):
            with self.assertRaises(N.FormError):
                N.compose(kind, {"summary": "  "})


class UploadTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual([N.upload_kind(n) for n in ("a.PNG", "b.jpeg", "c.log", "d.txt", "e.fig", "f.pdf", "g.html", "h.ips")],
                         ["image", "image", "log", "log", "design", "design", "design", "log"])

    def test_unsupported_types_are_rejected(self):
        for name in ("run.exe", "script.sh", "archive.zip", "noextension", "x.svg"):
            with self.assertRaises(N.FormError):
                N.upload_kind(name)

    def test_reference_types(self):
        self.assertEqual([N.reference_type(p) for p in ("a.png", "b.html", "c.pdf", "d.md", "e.fig")],
                         ["image_reference", "html_mockup", "pdf_reference", "text_reference", "file_reference"])


class AttachmentsTests(unittest.TestCase):
    def test_empty_is_empty(self):
        self.assertEqual(N.attachments_block([], []), "")

    def test_logs_are_excerpted_from_the_end_and_files_are_listed(self):
        text = "old\n" * 5000 + "THE ERROR"
        block = N.attachments_block([("run.log", text)], [("mock.png", "image_reference", ".orchestrator/ui/uploads/x-mock.png")])
        self.assertIn("THE ERROR", block)
        self.assertIn("(showing the end of the log)", block)
        self.assertLess(len(block), N.LOG_EXCERPT_CHARS + 1000)
        self.assertIn("- mock.png (image_reference): `.orchestrator/ui/uploads/x-mock.png`", block)

    def test_many_logs_are_summarised(self):
        block = N.attachments_block([(f"{i}.log", "x") for i in range(5)], [])
        self.assertEqual(block.count("### Log:"), N.MAX_LOG_BLOCKS)
        self.assertIn("+2 more logs", block)


if __name__ == "__main__":
    unittest.main()


class AdaptiveIntakeFormTests(unittest.TestCase):
    """The New job page (adaptive intake slice 1): one request box, an optional shortcut, context for any job."""
    APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"

    def setUp(self):
        js = self.APP.read_text()
        self.composer = (self.APP.parent / "create-composer.js").read_text()
        self.page = js[js.index("pages.new = async"):js.index("const FEATURE_STATUS")]
        self.combined = self.composer + "\n" + self.page

    def test_the_request_is_drawn_once_and_shortcuts_only_redraw_context(self):
        self.assertIn('field("What would you like to do?"', self.page)
        self.assertEqual(self.page.count('name="summary"'), 1)                    # no per-kind request box
        self.assertIn('$("#nj-fields").innerHTML = gapNote + ids.map(', self.page)   # only the context is redrawn
        self.assertIn('data-nj-menu="reference">Add reference</button>', self.page)   # files, documents, links and text: the shared dialog
        self.assertNotIn("st.uploads", self.page)                                 # one attachment list, not one per kind
        self.assertIn("const mine = () => st.attachments;", self.page)

    def test_context_and_execution_options_are_grouped_with_the_request(self):
        self.assertIn('id="nj-context-menu"', self.page)
        self.assertIn('data-nj-menu="requirements"', self.page)
        self.assertIn('data-nj-menu="design"', self.page)
        self.assertIn('data-nj-menu="logs"', self.page)
        self.assertIn('await uploadFile(file)', self.page)
        self.assertIn('st.v.details = [st.v.details', self.page)
        self.assertLess(self.combined.index('id="nj-mode-toggles"'), self.combined.index('name="yolo"'))
        self.assertIn('nj-toggle-yolo', self.combined)
        self.assertIn('nj-toggle-free', self.combined)
        self.assertNotIn('orchestrator_nj_toggle_seen:', self.page)  # switching gives no message
        self.assertLess(self.page.index('<details class="fold" id="nj-advanced"><summary>Advanced</summary>'), self.page.index('<span>Work type</span>'))

    def test_mode_toggles_share_the_bottom_row_with_submit(self):
        composer = (self.APP.parent / "create-composer.js").read_text()
        footer = composer[composer.index('<div class="nj-entry-footer">'):composer.index('${afterEntryHtml}')]
        self.assertIn('id="nj-mode-toggles"', footer)
        self.assertLess(footer.index('id="nj-mode-toggles"'), footer.index('nj-submit-arrow'))
        self.assertIn('nj-entry-right', footer)

    def test_context_menu_is_not_inside_a_fixed_position_containing_block(self):
        css = (self.APP.parent / "style.css").read_text()
        entry = css.split(".nj-entry {")[1].split("}")[0]
        self.assertNotIn("backdrop-filter", entry)
        self.assertIn(".nj-entry::before", css)
        self.assertIn("backdrop-filter: blur(18px)", css.split(".nj-entry::before {")[1].split("}")[0])

    def test_a_shortcut_is_one_or_none_and_any_context_can_be_added(self):
        # What a tap does and what each shortcut shows: tests/test_new_job_intake_js.py. Here: the page uses them.
        self.assertIn("st.type = njTapShortcut(st.type, r.value);", self.page)
        self.assertIn("const shown = () => njShownCaps(st.type, st.added);", self.page)
        self.assertIn('const more = CAPS.filter(([id, name]) => name && id !== "logs" && !ids.includes(id));', self.page)   # Add context offers the rest
        self.assertIn('data-nj-add-cap="${esc(id)}"', self.page)
        self.assertIn('data-nj-drop-cap="${id}"', self.page)                    # and added context can be removed

    def test_only_context_on_screen_is_sent_and_logs_are_never_ticked_for_you(self):
        self.assertIn("const onScreen = njContextParams(v, shown(), st.logs);  // only the context on screen", self.page)
        self.assertNotIn("st.logs.add(st.recent[0].path)", self.page)
        self.assertIn("recent: probably this problem", self.page)

    def test_design_defaults_to_the_projects_own_look(self):
        js = self.APP.read_text()
        self.assertIn('const NJ_VIBES = [["existing", "Match this project\'s existing look"]', js)
        self.assertIn('vibe: "existing"', self.page)
        self.assertIn('v.vibe === "existing" ? NJ_EXISTING_LOOK', self.APP.read_text())   # behaviour: test_new_job_intake_js

    def test_create_labels_and_standard_prd_dropzone(self):
        index_html = (self.APP.parent / "index.html").read_text()
        self.assertIn('class="tabbar-new"><svg class="icon" aria-hidden="true"><use href="#i-plus"/></svg><span>Create</span></a>', index_html)
        self.assertIn('const pageTitle = () => (st.type === "coverage" ? "New test coverage job" : "New job");', self.page)
        self.assertNotIn("Add details for this job, or import a file.", self.page)
        self.assertIn('id="nj-dialog-ai">Draft with AI</button>', self.page)
        self.assertIn('api("product/draft"', self.page)
        self.assertIn('class="prd-drop upload-drop file-picker" for="nj-dialog-file" id="nj-dialog-drop">${filePickerContent(pickerTitle, pickerTypes, false)}', self.page)
        self.assertIn('dialogDrop.addEventListener("drop"', self.page)
        self.assertIn('nj-submit-arrow', self.combined)
        self.assertIn('<use href="#i-arrow-up"/>', self.combined)
        self.assertIn('go.hidden = !show;', self.page)
        self.assertIn('class="nj-hero"', self.page)
        self.assertIn('Ready to create', self.page)
        self.assertNotIn('nj-connect-pill', self.page)
        self.assertNotIn('nj-kind-menu', self.page)

    def test_codeless_coverage_fast_fails_and_greenfield_snapshot_persists(self):
        new_job_src = (Path(__file__).resolve().parents[1] / "orchestrator/scripts/new_job.py").read_text(encoding="utf-8")
        self.assertIn('if args.job_type == "coverage" and not existing_job and architecture.is_codeless(ROOT):', new_job_src)
        self.assertIn("Workspace snapshot: Greenfield repository", new_job_src)
