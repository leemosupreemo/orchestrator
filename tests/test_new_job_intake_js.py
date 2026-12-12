"""The New job page's decisions, run as they are in app.js (the "New job intake logic" section) in Node: which context
each shortcut shows, what is sent, which suggestions are offered, the buttons, and what Continue's answers become.
These replace checks that a line of code exists with checks of what the page does (adaptive intake, all slices)."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"

HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const piece = (start, end) => src.slice(src.indexOf(start), src.indexOf(end, src.indexOf(start)));
const ctx = {};
vm.createContext(ctx);
vm.runInContext([
  piece('function featureSpec(', 'function filePickerContent('),
  piece('const NJ_EXISTING_LOOK =', '\n') + '\n',
  piece('// ---- New job intake logic', '// ---- end New job intake logic'),
  'this.out = (' + process.argv[2] + ')();',
].join('\n'), ctx);
console.log(JSON.stringify(ctx.out));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class NewJobIntakeBehaviourTests(unittest.TestCase):
    def run_js(self, body: str):
        out = subprocess.run(["node", "-e", HARNESS, str(APP), f"() => {{ {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    # ---- Slice 1: one request, shortcuts, context for any job ----------------------------------------------------------

    def test_a_shortcut_is_one_or_none(self):
        got = self.run_js('''return [njTapShortcut("freestyle", "feature"), njTapShortcut("feature", "feature"),
                                     njTapShortcut("feature", "bug"), njTapShortcut("bug", "bug")];''')
        self.assertEqual(got, ["feature", "freestyle", "bug", "freestyle"])

    def test_each_shortcut_shows_its_own_context_and_anything_added_in_screen_order(self):
        got = self.run_js('''return {
            bug: njShownCaps("bug", []), feature: njShownCaps("feature", []), design: njShownCaps("design", []),
            tests: njShownCaps("coverage", []), quick: njShownCaps("quick", []), none: njShownCaps("freestyle", []),
            added: njShownCaps("freestyle", ["look", "logs"]), twice: njShownCaps("feature", ["done", "logs"]) };''')
        self.assertEqual(got["bug"], ["bugs", "repro", "logs"])
        self.assertEqual(got["feature"], ["brief", "done", "constraints"])
        self.assertEqual(got["design"], ["look", "design_link"])
        self.assertEqual(got["tests"], ["test_area", "test_cases", "logs"])
        self.assertEqual((got["quick"], got["none"]), ([], []))
        self.assertEqual(got["added"], ["logs", "look"])                       # the usual order, not the order added
        self.assertEqual(got["twice"], ["brief", "done", "constraints", "logs"])   # the shortcut's own first, no duplicates
        gap = self.run_js('return njShownCaps("coverage", ["details"]);')
        self.assertEqual(gap, ["details", "test_area", "test_cases", "logs"])   # a prefilled brief reads first

    def test_switching_shortcut_keeps_what_was_typed_and_sends_only_whats_on_screen(self):
        got = self.run_js('''
            const v = { summary: "Seat empty after rejoin", repro: "1. Join\\n2. Background", expected: "Seat kept", audience: "Players",
                        outcome: "", acceptance: "Rejoin keeps the seat", constraints: "", details: "", vibe: "existing", customVibe: "",
                        url: "", subsystems: "", test_cases: "" };
            const logs = new Set(["ui/uploads/crash.log"]);
            const asBug = njContextParams(v, njShownCaps("bug", []), logs);
            const asFeature = njContextParams(v, njShownCaps("feature", []), logs);           // switched: repro and logs off screen
            const reAdded = njContextParams(v, njShownCaps("feature", ["repro", "logs"]), logs);  // added back: still typed
            return { asBug, asFeature, reAdded };''')
        self.assertEqual((got["asBug"]["repro"], got["asBug"]["expected"], got["asBug"]["logs"]),
                         ("1. Join\n2. Background", "Seat kept", ["ui/uploads/crash.log"]))
        self.assertNotIn("repro", got["asFeature"])
        self.assertNotIn("logs", got["asFeature"])
        self.assertIn("## Who it's for\nPlayers", got["asFeature"]["spec"])
        self.assertIn("## Acceptance criteria\nRejoin keeps the seat", got["asFeature"]["spec"])
        self.assertEqual(got["reAdded"]["repro"], "1. Join\n2. Background")      # the text survived the switch
        self.assertEqual(got["reAdded"]["logs"], ["ui/uploads/crash.log"])
        self.assertNotIn("Who it's for", got["asBug"]["spec"])                   # a bug sends no feature brief it didn't show

    def test_look_and_links_follow_what_was_chosen(self):
        got = self.run_js('''
            const base = { details: "", audience: "", outcome: "", acceptance: "", constraints: "", url: "  ", subsystems: " ", test_cases: "" };
            return [njContextParams({ ...base, vibe: "existing" }, ["look", "design_link", "test_area"], []),
                    njContextParams({ ...base, vibe: "other", customVibe: "  " }, ["look"], []),
                    njContextParams({ ...base, vibe: "other", customVibe: "Soft UI" }, ["look"], []),
                    njContextParams({ ...base, vibe: "brutalist", url: " https://www.figma.com/design/x " }, ["look", "design_link"], []),
                    njContextParams({ ...base, vibe: "brutalist" }, [], [])];''')
        existing = self.run_js("return NJ_EXISTING_LOOK;")
        self.assertEqual(got[0]["vibe"], existing)
        self.assertNotIn("urls", got[0])                                           # a blank link isn't sent
        self.assertNotIn("subsystems", got[0])
        self.assertEqual(got[1]["vibe"], existing)                                 # "something else" left blank: the project's look
        self.assertEqual(got[2]["vibe"], "Soft UI")
        self.assertEqual((got[3]["vibe"], got[3]["urls"]), ("brutalist", ["https://www.figma.com/design/x"]))
        self.assertEqual(got[4], {"spec": ""})                                    # nothing on screen: nothing extra sent

    # ---- Slice 2: suggestions ------------------------------------------------------------------------------------------

    def test_suggestions_skip_whats_shown_dismissed_or_unknown(self):
        got = self.run_js('''
            const names = { logs: "Logs", repro: "Repro steps and expected result", look: "Look and feel" };
            const s = [{ cap: "logs", reason: "a" }, { cap: "repro", reason: "b" }, { cap: "look", reason: "c" }, { cap: "bugs", reason: "d" }];
            return [njOfferedSuggestions(s, ["logs"], ["look"], names), njOfferedSuggestions(null, [], [], names),
                    njOfferedSuggestions(s, [], new Set(["repro"]), names).map((x) => x.cap)];''')
        self.assertEqual(got[0], [{"cap": "repro", "reason": "b", "name": "Repro steps and expected result"}])
        self.assertEqual(got[1], [])
        self.assertEqual(got[2], ["logs", "look"])                               # "bugs" isn't something Add context offers

    # ---- Slice 3: Continue ---------------------------------------------------------------------------------------------

    def test_buttons_continue_is_optional_and_yolo_skips_it(self):
        got = self.run_js('''return {
            start: njButtons({ yolo: false, refine: null }), yolo: njButtons({ yolo: true, refine: null }),
            reading: njButtons({ yolo: false, refine: { loading: true } }), read: njButtons({ yolo: false, refine: { classification: {} } }),
            failed: njButtons({ yolo: false, refine: { note: "No free AI model is set up" } }) };''')
        self.assertEqual(got["start"], {"continueHidden": False, "createHidden": True, "createLabel": "Create job", "createPrimary": False})
        self.assertEqual(got["yolo"], {"continueHidden": True, "createHidden": False, "createLabel": "Create job", "createPrimary": True})
        self.assertEqual((got["reading"]["createHidden"], got["reading"]["createLabel"]), (False, "Create job"))
        self.assertEqual((got["read"]["continueHidden"], got["read"]["createHidden"], got["read"]["createLabel"]), (True, False, "Create job"))
        self.assertEqual((got["failed"]["createHidden"], got["failed"]["createLabel"]), (False, "Create job"))   # a failed reading: create as written

    def test_answers_become_the_jobs_intake_and_unanswered_ones_are_left_to_the_planner(self):
        got = self.run_js('''
            const refine = { classification: { intent: ["create"] }, summary: "A leaderboard", execution_scope: "production",
              questions: [{ id: "elig", question: "Which attempts count?", options: ["First", "Best"], recommended: "First" },
                          { id: "period", question: "Which period?", options: ["Weekly", "All time"], recommended: "Weekly" },
                          { id: "names", question: "Whose names show?", options: ["All", "Opt-in"], recommended: "Opt-in" },
                          { id: "skip", question: "Unanswered?", options: ["A", "B"], recommended: "A" },
                          { id: "blank", question: "Something else, left blank?", options: ["A", "B"], recommended: "A" }] };
            return [njIntake(null, "freestyle", {}, {}),
                    njIntake(refine, "freestyle", { elig: "Best", period: "__ai", names: "__other", blank: "__other" }, { names: " Friends only ", blank: "  " })];''')
        self.assertIsNone(got[0])                                                 # nothing read: nothing sent
        intake = got[1]["intake"]
        self.assertEqual(intake["answers"], [
            {"id": "elig", "question": "Which attempts count?", "answer": "Best", "chosen": "option"},
            {"id": "period", "question": "Which period?", "answer": "Let AI decide (suggested: Weekly)", "chosen": "ai"},
            {"id": "names", "question": "Whose names show?", "answer": "Friends only", "chosen": "custom"}])
        self.assertEqual((intake["classification"], intake["execution_scope"]), ({"intent": ["create"]}, "production"))

    # ---- Slices 3 and 4: what the job may change -----------------------------------------------------------------------

    def test_an_unsettled_scope_blocks_creating_until_the_person_says(self):
        got = self.run_js('''
            const refine = { classification: { deliverable: "mockup" }, execution_scope: "unclear", questions: [],
              scope_question: { id: "execution_scope", question: "What should this job make?",
                options: [{ value: "production", label: "Change the app" }, { value: "mockup", label: "A mockup only: no app code changed" },
                          { value: "tests", label: "Tests only: no app code changed" }] } };
            return { unsettled: njIntake(refine, "freestyle", {}, {}), mockup: njIntake(refine, "freestyle", { execution_scope: "mockup" }, {}),
                     tests: njIntake(refine, "freestyle", { execution_scope: "tests" }, {}),
                     shortcut: njIntake(refine, "design", {}, {}) };''')
        self.assertEqual(got["unsettled"], {"error": "scope"})                   # skipping questions never settles this
        self.assertEqual(got["mockup"]["intake"]["execution_scope"], "mockup")
        self.assertEqual(got["mockup"]["intake"]["answers"][0],
                         {"id": "execution_scope", "question": "What should this job make?", "answer": "A mockup only: no app code changed", "chosen": "option"})
        self.assertNotIn("title", got["mockup"])
        self.assertEqual(got["tests"]["title"], "Coverage expanding")
        self.assertNotIn("error", got["shortcut"])                               # a shortcut already settled it


if __name__ == "__main__":
    unittest.main()
