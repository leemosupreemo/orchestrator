import json
import re
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path


class ComputerScreen(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.cards = []
        self.details = 0
        self.card = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "account-machine" in attrs.get("class", "").split():
            self.card = {"text": [], "all_text": [], "visible_actions": [], "hidden_actions": []}
            self.cards.append(self.card)
        if tag == "details" and "open" not in attrs:
            self.details += 1
        if self.card and attrs.get("data-account-action"):
            key = "hidden_actions" if self.details else "visible_actions"
            self.card[key].append(attrs["data-account-action"])

    def handle_endtag(self, tag):
        if tag == "details":
            self.details -= 1
        if tag == "article":
            self.card = None

    def handle_data(self, text):
        if self.card:
            self.card["all_text"].append(text.strip())
        if self.card and not self.details:
            self.card["text"].append(text.strip())


class ComputersLayoutTests(unittest.TestCase):
    def render(self, api_version=2):
        static = Path(__file__).resolve().parents[1] / "orchestrator/web/static"
        script = """
require(process.argv[1]); require(process.argv[2]);
const machines = [
  {id: 'bad', name: 'Laptop', online: true, reachable: true, api_version: Number(process.argv[3]), endpoint: 'https://old.trycloudflare.com'},
  {id: 'good', name: 'Studio', online: true, reachable: true, api_version: 2},
];
const troubleshoot = {machine: machines[0], error: 'Load failed', endpoint: machines[0].endpoint};
process.stdout.write(JSON.stringify({html: Account.renderMachines(machines, {email: 'user@example.com', troubleshoot}),
  help: Account.renderConnectionHelp(machines[0], troubleshoot)}));
"""
        result = subprocess.run(["node", "-e", script, str(static / "html.js"), str(static / "account.js"), str(api_version)],
                                check=True, capture_output=True, text=True)
        out = json.loads(result.stdout)
        self.html, self.help = out["html"], out["help"]
        return ComputerScreen(self.html)

    def test_failed_connection_is_shown_on_only_the_affected_computer(self):
        screen = self.render()
        failed, healthy = screen.cards
        self.assertIn("Connection unavailable", " ".join(failed["text"]))
        self.assertIn("This browser couldn't reach it", " ".join(failed["text"]))
        self.assertNotIn("Make sure Orchestrator is running", " ".join(failed["text"]))
        self.assertNotIn("Online", " ".join(failed["text"]))
        self.assertIn("Connected", " ".join(healthy["text"]))
        self.assertNotIn("Connection unavailable", " ".join(healthy["text"]))
        # Technical help is a dialog away, not on the card.
        self.assertIn("SSH uses a separate connection", self.help)
        self.assertNotIn("SSH uses a separate connection", " ".join(failed["all_text"]))

    def test_each_card_has_one_primary_action_and_one_flat_menu(self):
        screen = self.render()
        failed, healthy = screen.cards
        self.assertEqual(failed["visible_actions"], ["reset-tunnel"])  # the fix for what the status says
        self.assertEqual(healthy["visible_actions"], ["open"])
        for card in screen.cards:
            self.assertIn("remove", card["hidden_actions"])
            self.assertIn("show-settings", card["hidden_actions"])
            self.assertIn("show-details", card["hidden_actions"])
            self.assertEqual(card["hidden_actions"].count("remove"), 1)
        self.assertEqual(failed["hidden_actions"].count("reset-tunnel"), 0)  # not offered twice
        menus = re.findall(r'account-machine-menu">(.*?)</div>', self.html, re.S)
        self.assertEqual(len(menus), 2)
        for menu in menus:
            self.assertNotIn("<details", menu)  # no menu opens another
            self.assertNotIn("<summary", menu)
        self.assertEqual(self.html.count('class="btn small primary"'), 2)  # one per computer, never competing

    def test_update_help_does_not_claim_a_failed_connection_is_online(self):
        screen = self.render(api_version=1)
        failed = screen.cards[0]
        self.assertNotIn("Online", " ".join(failed["all_text"]))
        self.assertIn("pipx install --force", self.help)
        self.assertIn("@web-ui", self.help)
