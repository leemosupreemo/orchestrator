"""The Ask AI chat's send button: an up arrow with no text, a square while it is thinking (to stop), on the same row as the
question box at the far right. Sending and stopping are one button, so only its icon and accessible name change."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"


def ask_ai_source() -> str:
    app = (STATIC / "app.js").read_text()
    return app[app.index("function openAskAi("):]


class AskAiButtonMarkupTests(unittest.TestCase):
    def form(self) -> str:
        source = ask_ai_source()
        start = source.index('<form class="ask-ai-form">')
        return source[start:source.index("</form>", start)]

    def test_the_question_box_and_the_button_are_one_row(self):
        form = self.form()
        row = form[form.index('<div class="ask-ai-compose">'):]
        row = row[:row.index("</div>")]
        self.assertIn("<textarea", row)
        self.assertIn('type="submit"', row)
        self.assertLess(row.index("<textarea"), row.index('type="submit"'))  # the button follows the box: to its right

    def test_the_button_is_an_up_arrow_with_no_text_and_a_name_for_screen_readers(self):
        form = self.form()
        button = form[form.index("<button"):form.index("</button>") + len("</button>")]
        self.assertIn('href="#i-arrow-up"', button)
        self.assertIn('aria-label="Send"', button)
        self.assertIn('title="Send"', button)
        self.assertEqual(re.sub(r"<[^>]+>", "", button).strip(), "")  # nothing but the icon

    def test_the_hint_is_under_the_row_not_beside_the_button(self):
        form = self.form()
        self.assertLess(form.index('class="ask-ai-compose"'), form.index("ask-ai-status"))
        self.assertNotIn("clarify-reply-actions", form)

    def test_stopping_changes_the_icon_not_the_text(self):
        source = ask_ai_source()
        self.assertNotIn('send.textContent = "Stop"', source)
        self.assertNotIn('send.textContent = "Send"', source)
        self.assertIn("sendMode(true);", source)
        self.assertIn("sendMode(false);", source)

    def test_the_icons_exist_in_the_page_sprite(self):
        html = (STATIC / "index.html").read_text()
        self.assertRegex(html, r'<symbol id="i-arrow-up"')
        self.assertRegex(html, r'<symbol id="i-stop"')

    def test_the_css_puts_the_button_inside_the_field_at_its_bottom_right(self):
        css = (STATIC / "style.css").read_text()
        compose = re.search(r"\.ask-ai-compose \{([^}]*)\}", css).group(1)
        for bit in ("position: relative", "border: 1px solid", "border-radius: var(--r-lg)"):
            self.assertIn(bit, compose)  # the field's own border and rounding: the box the button sits in
        send = re.search(r"\.ask-ai-send \{([^}]*)\}", css).group(1)
        for bit in ("position: absolute", "right: var(--space-2)", "bottom: var(--space-2)", "border-radius: 50%"):
            self.assertIn(bit, send)
        text = re.search(r"\.ask-ai-form \.ask-ai-compose textarea \{([^}]*)\}", css).group(1)
        self.assertIn("border: 0", text)  # one border around both, not a box inside a box
        self.assertIn("padding: var(--space-3) calc(32px", text)  # the words stop short of the button
        self.assertIn(".ask-ai-send.is-stop", css)


class AskAiPageTests(unittest.TestCase):
    def test_chat_uses_the_standard_page_header_and_keeps_export(self):
        source = ask_ai_source()
        page = source[source.index("function askAiPage("):source.index("async function wireAskAi(")]
        self.assertIn('titleHtml: homeProjectTitle(project)', page)
        self.assertIn('data-ask-ai-export="copy"', page)
        self.assertIn('data-ask-ai-export="download"', page)
        self.assertIn('<section class="ask-ai-box" aria-label="Ask AI">', page)
        self.assertNotIn('showModal', page)
        self.assertIn('const pages = { "ask-ai": askAiPage };', source)

    def test_chat_has_a_back_destination_and_project_switch_keeps_the_chat_route(self):
        source = (STATIC / "app.js").read_text()
        self.assertIn('"setup", "ask-ai", "tests"].includes(r.page)) return "#/"', source)
        self.assertIn('current.page === "ask-ai" ? "#/ask-ai"', source)
        self.assertIn('listeners.abort(); activeRun?.controller.abort();', source)


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class AskAiSendModeTests(unittest.TestCase):
    """sendMode, the function that turns the arrow into the square and back, run against a stand-in button."""

    def run_modes(self) -> dict:
        source = ask_ai_source()
        start = source.index("const sendMode = (stopping) => {")
        function = source[start:source.index("\n  };", start) + len("\n  };")]
        script = r"""
const make = () => { const attrs = {}; const use = {href: '#i-arrow-up', setAttribute(k, v) { this.href = v; }};
  return {title: 'Send', classes: new Set(), attrs, use, setAttribute(k, v) { attrs[k] = v; },
    classList: {toggle: (name, on) => { on ? button.classes.add(name) : button.classes.delete(name); }}, querySelector: () => use}; };
const button = make(); const send = button;
""" + function + r"""
const state = () => ({stopping: button.classes.has('is-stop'), label: button.attrs['aria-label'], title: button.title, icon: button.use.href});
const out = {};
sendMode(true); out.stopping = state();
sendMode(false); out.sending = state();
sendMode(true); sendMode(true); out.twice = state();
console.log(JSON.stringify(out));
"""
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_square_means_stop_and_the_arrow_means_send(self):
        out = self.run_modes()
        self.assertEqual(out["stopping"], {"stopping": True, "label": "Stop", "title": "Stop", "icon": "#i-stop"})
        self.assertEqual(out["sending"], {"stopping": False, "label": "Send", "title": "Send", "icon": "#i-arrow-up"})

    def test_asking_for_the_same_mode_twice_changes_nothing_more(self):
        out = self.run_modes()
        self.assertEqual(out["twice"], out["stopping"])


class AskAiClearTests(unittest.TestCase):
    """The trash-can clear button is removed from the Ask AI header."""

    def test_no_trash_can_clear_button_in_ask_ai(self):
        source = ask_ai_source()
        self.assertNotIn("data-ask-ai-clear", source)
        self.assertNotIn("ask-ai-clear", source)


class AskAiClearServerTests(unittest.TestCase):
    def test_clearing_removes_only_the_project_conversation(self):
        import tempfile
        from orchestrator import project_chat
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".orchestrator").mkdir()
            project_chat._save(root, [{"role": "user", "text": "hi", "tier": "free"}])
            other = project_chat.thread_path(root).parent / "job-1.json"
            other.write_text("{}")
            project_chat.clear(root)
            self.assertEqual(project_chat.messages(root), [])
            self.assertTrue(other.exists())
            project_chat.clear(root)  # clearing an empty chat is fine


if __name__ == "__main__":
    unittest.main()
