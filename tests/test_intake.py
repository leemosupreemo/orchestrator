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
        self.assertIn('$("#nj-request-box")?.addEventListener("input", askSuggestions);', self.page)
        self.assertIn('api("new-job/suggest", { method: "POST", body: { text, shortcut: st.type, shown: shown(), product_defined: !undefinedProduct } })', self.page)
        self.assertIn("catch { return; }  // an older server: no suggestions", self.page)

    def test_a_chip_adds_context_only_when_tapped_and_can_be_dismissed(self):
        self.assertIn('if (take) { capture(); st.added.add(take.dataset.njSuggest); await render(); }', self.page)
        self.assertIn('if (dismiss) { st.dismissed.add(dismiss.dataset.njDismiss); showSuggestions(); }', self.page)
        self.assertIn("!on.has(x.cap) && !st.dismissed.has(x.cap)", self.page)
        self.assertIn('data-nj-use-bug>Use Bug fix</button>', self.page)       # several bugs: offered, not switched

    def test_the_product_nudge_follows_the_suggestions_too(self):
        self.assertIn('(st.type === "feature" || st.type === "design" || st.suggest?.product_nudge)', self.page)

    def test_the_server_answers_from_the_rules(self):
        import inspect
        from orchestrator.web import server
        api = inspect.getsource(server.UIHandler._api)
        self.assertIn('parts == ["new-job", "suggest"]', api)
        self.assertIn("intake.suggest(str(body.get(\"text\") or \"\")[:20_000]", api)


if __name__ == "__main__":
    unittest.main()
