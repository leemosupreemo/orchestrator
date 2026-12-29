"""Adaptive intake slice 2: instant context suggestions from the words of a request (orchestrator/intake.py)."""
import unittest

from orchestrator import intake


def caps(text, **kw):
    return [s["cap"] for s in intake.suggest(text, **kw)["suggestions"]]


class SuggestTests(unittest.TestCase):
    def test_the_reviews_examples(self):
        self.assertEqual(caps("Fix the login crash"), ["logs", "repro"])
        self.assertEqual(caps("The app closes whenever I join a lobby"), ["logs", "repro"])
        self.assertEqual(caps("Make onboarding feel more like Airbnb"), ["look", "design_link"])
        self.assertEqual(caps("Prevent players from exploiting the ranking system"), ["done", "constraints"])
        self.assertEqual(caps("I'm concerned we're introducing regressions with every release"), ["test_area", "test_cases"])

    def test_a_clear_small_change_gets_nothing(self):
        self.assertEqual(caps("Make the button blue"), [])
        self.assertEqual(caps("Change the button colour to blue"), [])        # a colour is no design brief
        self.assertEqual(caps("Rename Foo to Bar everywhere"), [])
        self.assertEqual(intake.suggest("")["suggestions"], [])

    def test_context_already_on_the_page_isnt_suggested_and_there_are_at_most_three(self):
        self.assertEqual(caps("Fix the login crash", shown=["logs"]), ["repro"])
        many = caps("Build a beautiful leaderboard screen; it crashes and the ranking is unfair")
        self.assertEqual(len(many), intake.MAX_SUGGESTIONS)
        self.assertEqual(many, ["logs", "repro", "look"])
        self.assertTrue(all(s["reason"] for s in intake.suggest("Fix the login crash")["suggestions"]))

    def test_several_bugs_are_noticed_outside_the_bug_shortcut(self):
        pasted = "- The lobby crashes when rejoining\n- The seat is missing after backgrounding\n- Chat fails to send on 4G"
        self.assertTrue(intake.suggest(pasted)["several_bugs"])
        self.assertFalse(intake.suggest(pasted, shortcut="bug")["several_bugs"])   # Bug fix splits them already
        self.assertFalse(intake.suggest("- Add a rematch button\n- Add a chat\n- Add friends list and invites to lobbies")["several_bugs"])

    def test_a_new_feature_without_a_product_is_nudged_once(self):
        self.assertTrue(intake.suggest("Build a global leaderboard for photo mode", product_defined=False)["product_nudge"])
        self.assertFalse(intake.suggest("Build a global leaderboard for photo mode", product_defined=True)["product_nudge"])
        self.assertFalse(intake.suggest("Build a leaderboard", product_defined=False, shortcut="feature")["product_nudge"])  # already shown
        self.assertFalse(intake.suggest("Fix the login crash", product_defined=False)["product_nudge"])

    def test_disciplines_can_be_several(self):
        self.assertEqual(intake.suggest("Build a global leaderboard screen that looks modern")["disciplines"], ["engineering", "design"])
        self.assertEqual(intake.suggest("Add tests for checkout")["disciplines"], ["engineering", "testing"])


class PageTests(unittest.TestCase):
    """The New job page asks as the request is typed, shows chips to tap or dismiss, and never adds context by itself."""

    def setUp(self):
        from pathlib import Path
        js = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text()
        self.page = js[js.index("pages.new = async"):js.index("const FEATURE_STATUS")]

    def test_suggestions_are_asked_for_as_the_request_is_typed(self):
        self.assertIn('requestBox?.addEventListener("input", askSuggestions);', self.page)
        self.assertIn('api("new-job/suggest", { method: "POST", body: { text, shortcut: st.type, shown: shown(), product_defined: !undefinedProduct } })', self.page)
        self.assertIn("catch { return; }  // an older server: no suggestions", self.page)

    def test_a_chip_adds_context_only_when_tapped_and_can_be_dismissed(self):
        self.assertIn('if (take) { capture(); st.added.add(take.dataset.njSuggest); await render(); }', self.page)
        self.assertIn('if (dismiss) { st.dismissed.add(dismiss.dataset.njDismiss); showSuggestions(); }', self.page)
        self.assertIn("njOfferedSuggestions(s.suggestions, shown(), st.dismissed, capNames)", self.page)   # behaviour: test_new_job_intake_js
        self.assertIn('data-nj-use-bug>Use Bug fix</button>', self.page)       # several bugs: offered, not switched

    def test_the_product_nudge_follows_the_suggestions_too(self):
        self.assertIn('(st.type === "feature" || st.type === "design" || st.suggest?.product_nudge)', self.page)

    def test_the_server_answers_from_the_rules(self):
        import inspect
        from orchestrator.web import server
        api = inspect.getsource(server.UIHandler._api)
        self.assertIn('parts == ["new-job", "suggest"]', api)
        self.assertIn('text = str(body.get("text") or "")[:20_000]', api)
        self.assertIn("intake.suggest(text,", api)


LEADERBOARD = """Sure! {"summary": "A global leaderboard for photo mode", "classification": {"intent": ["create"],
 "disciplines": ["engineering", "design", "astrology"], "deliverable": "working product", "scope": "feature", "complexity": "medium",
 "risk": "medium", "ambiguity": "assumptions needed"}, "execution_scope": "production",
 "suggested_context": [{"cap": "look", "reason": "It should look good"}, {"cap": "teleport", "reason": "?"}, {"cap": "logs", "reason": "x"}],
 "questions": [
  {"id": "Ranking Eligibility", "question": "Which attempts count toward the ranking?", "options": ["First attempt", "Best attempt", "All attempts"],
   "recommended": "First attempt", "why": "Memorised retries would otherwise rank", "impact": "low", "reversibility": "easy"},
  {"id": "period", "question": "What time period should rankings cover?", "options": ["Weekly", "All time"], "recommended": "Monthly",
   "impact": "high", "reversibility": "easy"},
  {"id": "colour", "question": "Which button colour?", "options": ["Blue", "Green"], "recommended": "Blue", "impact": "low", "reversibility": "easy"},
  {"id": "one", "question": "Only one option?", "options": ["Yes"], "impact": "high"}
 ]} Hope that helps."""


class InterpretTests(unittest.TestCase):
    def test_the_reading_is_checked_and_only_questions_that_matter_are_kept(self):
        out = intake.parse_interpretation(LEADERBOARD, shown=["logs"])
        self.assertEqual(out["classification"]["disciplines"], ["engineering", "design"])      # unknown values dropped
        self.assertEqual(out["classification"]["deliverable"], "working product")
        self.assertEqual([c["cap"] for c in out["suggested_context"]], ["look"])                # unknown and already shown dropped
        self.assertEqual([q["id"] for q in out["questions"]], ["ranking_eligibility", "period"])  # cosmetic and one-option gone
        self.assertEqual(out["questions"][0]["recommended"], "First attempt")
        self.assertEqual(out["questions"][1]["recommended"], "Weekly")                          # not an option: the first one
        self.assertIsNone(out["scope_question"])                                               # production: nothing to settle

    def test_an_unclear_scope_must_be_settled_unless_a_shortcut_did(self):
        reply = '{"classification": {}, "execution_scope": "mockup", "questions": []}'
        self.assertEqual(intake.parse_interpretation(reply)["scope_question"]["id"], "execution_scope")
        self.assertEqual(intake.parse_interpretation('{"execution_scope": "banana"}')["execution_scope"], "unclear")
        for shortcut, scope in (("design", "mockup"), ("coverage", "tests"), ("feature", "production"), ("bug", "production")):
            out = intake.parse_interpretation(reply, shortcut=shortcut)
            self.assertEqual((out["execution_scope"], out["scope_question"]), (scope, None))

    def test_a_reply_without_json_is_an_error_the_page_can_fall_back_from(self):
        with self.assertRaises(intake.IntakeError):
            intake.parse_interpretation("I think you want a leaderboard.")
        with self.assertRaises(intake.IntakeError):
            intake.parse_interpretation("[1, 2]")

    def test_the_prompt_never_asks_for_a_plan_and_names_the_capabilities(self):
        prompt = intake.interpret_prompt("Build a leaderboard", shortcut="freestyle", shown=["logs"], attachments=["prd.md"])
        self.assertIn("Do NOT plan", prompt)
        self.assertIn("prd.md", prompt)
        self.assertIn("design_link", prompt)

    def test_free_only_uses_hosted_free_models_when_there_are_any(self):
        self.assertEqual(intake.prefer_hosted(["deepseek", "opencode/beam-free", "gemma3:4b", "opencode/iceman-free"]),
                         ["opencode/beam-free", "opencode/iceman-free"])                  # hosted only, when there are any
        self.assertEqual(intake.prefer_hosted(["deepseek", "gemma3:4b"]), ["deepseek", "gemma3:4b"])

    def test_the_prompts_example_is_valid_json(self):
        import json
        prompt = intake.interpret_prompt("x")
        example = prompt[prompt.index("{", prompt.index("shaped exactly like this example")):]
        self.assertEqual(json.loads(example)["execution_scope"], "production")

    def test_answers_reach_the_planner_as_already_asked(self):
        seen = intake.clean_intake({"classification": {"intent": ["create"], "deliverable": "working product", "scope": "galaxy"},
                                    "answers": [{"id": "elig", "question": "Which attempts count?", "answer": "First attempt", "chosen": "option"},
                                                {"id": "period", "question": "Which period?", "answer": "Let AI decide (suggested: Weekly)", "chosen": "ai"},
                                                {"question": "", "answer": "x"}],
                                    "execution_scope": "production", "evil": "x"})
        self.assertEqual(seen["classification"], {"intent": ["create"], "deliverable": "working product"})
        self.assertEqual(len(seen["answers"]), 2)
        self.assertNotIn("evil", seen)
        block = intake.answers_block(seen)
        self.assertIn("ANSWERED BEFORE PLANNING (don't ask these again):\n- Which attempts count? → First attempt", block)
        self.assertIn("FIRST READING OF THE REQUEST (provisional", block)
        history = intake.clarification_entries(seen, "2026-11-30T23:00:00")
        self.assertEqual([(h["asker"], h["auto"]) for h in history], [("intake", False), ("intake", True)])


class InterpretWiringTests(unittest.TestCase):
    def setUp(self):
        import inspect
        from pathlib import Path
        from orchestrator.web import server
        self.api = inspect.getsource(server.UIHandler._api)
        self.build = inspect.getsource(server.build_new_job)
        root = Path(__file__).resolve().parents[1]
        self.new_job = (root / "orchestrator/scripts/new_job.py").read_text()
        js = (root / "orchestrator/web/static/app.js").read_text()
        self.composer = (root / "orchestrator/web/static/create-composer.js").read_text()
        self.page = js[js.index("pages.new = async"):js.index("const FEATURE_STATUS")]

    def test_the_server_reads_in_the_background_and_keeps_free_only(self):
        self.assertIn('parts == ["new-job", "interpret"]', self.api)
        self.assertIn("allow = intake.prefer_hosted([m.id for m in get_free_models() if m.id in ready])", self.api)
        self.assertIn("prompt + intake.REMINDER", self.api)                     # one retry when the reply can't be read
        self.assertIn('"unavailable": "No free AI model is set up', self.api)
        self.assertIn("self._model_call(root, prompt, timeout=90, allow=allow)", self.api)

    def test_answers_go_into_the_spec_and_the_job(self):
        self.assertIn("intake_mod.answers_block(intake_seen)", self.build)
        self.assertIn('argv += ["--intake-file", str(intake_file)]', self.build)
        self.assertIn('asked_so_far = (existing_job or {}).get("clarification_history") or intake_history', self.new_job)
        self.assertIn('job["intake"] = intake_seen', self.new_job)

    def test_the_page_offers_continue_and_skip_and_yolo_skips_refinement(self):
        self.assertIn('id="nj-create" hidden>Create job</button>', self.page)
        self.assertIn('id="${esc(submitId)}" aria-label="${esc(submitTitle)}"', self.composer)
        self.assertIn("njButtons({ yolo: selectedMode(form()?.elements.yolo), refine: st.refine })", self.page)   # behaviour: test_new_job_intake_js
        self.assertIn("Create it as written: planning works the same as before.", self.page)   # a failed reading falls back

    def test_skipping_questions_never_settles_what_the_job_may_change(self):
        self.assertIn('toast("Say what this job should make first: change the app, a mockup, or tests.", "warning")', self.page)
        self.assertNotIn('params.type = "design"', self.page)                    # the server routes it (slice 4)
        self.assertIn("const read = njIntake(st.refine, st.type, picked, own);", self.page)   # behaviour: test_new_job_intake_js
        self.assertIn('if (read?.error === "scope") {', self.page)


class RouteTests(unittest.TestCase):
    """Slice 4: the server picks the planner. A person's choice wins; the reading only sends a plain fix to the bug planner."""
    FIX = {"classification": {"intent": ["fix"], "deliverable": "code", "disciplines": ["engineering"]}, "execution_scope": "production"}

    def test_a_shortcut_always_wins(self):
        for shortcut in ("feature", "bug", "design", "coverage", "quick"):
            r = intake.route(shortcut, self.FIX)
            self.assertEqual((r["type"], r["chosen_by"]), (shortcut, "person"))

    def test_a_plain_fix_is_planned_as_a_bug_fix_and_says_why(self):
        r = intake.route("freestyle", self.FIX)
        self.assertEqual((r["type"], r["chosen_by"]), ("bug", "reading"))
        self.assertIn("bug fix", r["reason"])

    def test_the_reading_never_grants_a_nonproduction_or_quick_job(self):
        for seen in ({"execution_scope": "mockup", "classification": {"intent": ["create"], "deliverable": "mockup"}},
                     {"execution_scope": "tests", "classification": {"intent": ["improve"], "disciplines": ["testing"]}},
                     {"classification": {"intent": ["fix"], "deliverable": "code", "disciplines": ["engineering", "design"]}, "execution_scope": "production"},
                     {"classification": {"intent": ["fix", "create"], "deliverable": "code"}, "execution_scope": "production"},
                     {"classification": {"intent": ["create"], "scope": "atomic change", "complexity": "low"}, "execution_scope": "production"},
                     {}):
            self.assertEqual(intake.route("freestyle", seen)["type"], "freestyle", seen)

    def test_the_persons_answer_makes_a_mockup_or_tests_job(self):
        said = [{"id": "execution_scope", "question": "What should this job make?", "answer": "A mockup only"}]
        self.assertEqual(intake.route("freestyle", {"execution_scope": "mockup", "answers": said})["type"], "design")
        self.assertEqual(intake.route("freestyle", {"execution_scope": "tests", "answers": said})["type"], "coverage")

    def test_the_route_is_kept_on_the_job_and_checked(self):
        kept = intake.clean_intake({"route": {"type": "bug", "chosen_by": "reading", "reason": "Read as a fix."}})
        self.assertEqual(kept["route"], {"type": "bug", "chosen_by": "reading", "reason": "Read as a fix."})
        self.assertNotIn("route", intake.clean_intake({"route": {"type": "rm -rf"}}))

    def test_the_server_routes_before_composing_and_the_job_page_says_why(self):
        import inspect
        from pathlib import Path
        from orchestrator.web import server
        build = inspect.getsource(server.build_new_job)
        self.assertLess(build.index('intake_seen["route"] = intake_mod.route(job_type, intake_seen)'), build.index("new_job_form.compose(job_type"))
        js = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text()
        self.assertIn("${intakeRouteHtml(job)}", js)
        self.assertIn("const r = job?.intake?.route;", js)


class DecidedKindTests(unittest.TestCase):
    """A request typed without a type is named by what planning decided. It never changes what the job may do."""

    def test_the_plan_says_and_the_reading_is_the_next_best(self):
        fix = {"classification": {"intent": ["fix"], "disciplines": ["engineering"]}}
        for plan, seen, kind in (({"inferred_job_type": "Quick"}, fix, "quick"), ({"inferred_job_type": "epic"}, fix, "bug"), (None, fix, "bug"),
                                 ({}, {"classification": {"intent": ["create"], "disciplines": ["testing"]}}, "coverage"),
                                 ({}, {"classification": {"intent": ["improve"], "disciplines": ["design"]}}, "design"),
                                 ({}, {"classification": {"intent": ["improve"], "disciplines": ["design", "engineering"]}}, "feature"),
                                 ({}, {"classification": {"intent": ["investigate"]}}, ""), ({}, None, "")):
            self.assertEqual(intake.decided_kind(plan, seen), kind, (plan, seen))

    def test_it_is_kept_as_the_jobs_tag_and_a_new_plan_may_correct_it(self):
        job = {"type": "feature-plan"}
        intake.tag_kind(job, {"inferred_job_type": "bug"}, None)
        self.assertEqual(job, {"type": "feature-plan", "tag": "kind:bug"})  # planned, and allowed, what it was
        intake.tag_kind(job, {}, None)
        self.assertEqual(job["tag"], "kind:bug", "a plan that doesn't say keeps what was known")
        intake.tag_kind(job, {"inferred_job_type": "design"}, None)
        self.assertEqual(job["tag"], "kind:design")
        other = {"tag": "improve_orchestrator"}
        intake.tag_kind(other, {"inferred_job_type": "bug"}, None)
        self.assertEqual(other["tag"], "improve_orchestrator")
        manual = {"tag": "kind:design", "kind_manual": True}
        intake.tag_kind(manual, {"inferred_job_type": "bug"}, None)
        self.assertEqual(manual["tag"], "kind:design", "a type chosen by hand is never overwritten by a new plan")


class RouteBuildTests(unittest.TestCase):
    """build_new_job with a reading: the route decides the planner the CLI is started with."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / ".orchestrator").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def argv(self, params):
        from orchestrator.web import server
        return server.build_new_job(params, self.root)

    def test_a_fix_read_by_continue_starts_the_bug_planner_and_keeps_the_route(self):
        import json
        from pathlib import Path
        argv = self.argv({"type": "freestyle", "summary": "Fix the login crash", "intake": {**RouteTests.FIX, "answers": []}})
        self.assertEqual(argv[argv.index("new_job.py") + 1], "bug")
        self.assertNotIn("--freestyle", argv)
        seen = json.loads(Path(argv[argv.index("--intake-file") + 1]).read_text())
        self.assertEqual(seen["route"]["chosen_by"], "reading")

    def test_without_a_reading_nothing_changes(self):
        argv = self.argv({"type": "freestyle", "summary": "Fix the login crash"})
        self.assertEqual(argv[argv.index("new_job.py") + 1], "feature")
        self.assertIn("--freestyle", argv)
        self.assertNotIn("--intake-file", argv)


if __name__ == "__main__":
    unittest.main()
