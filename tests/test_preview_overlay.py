"""The live preview's opening message names the computer it opens on, and says nothing more."""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"

SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const source = fs.readFileSync(process.argv[1], 'utf8');
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const context = { esc, state: JSON.parse(process.argv[2]) };
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('function previewUrlForm('), source.indexOf('// The Preview page:')), context);
console.log(JSON.stringify(vm.runInContext('previewOverlayHtml("remote", {})', context)));
"""


class PreviewOverlayTests(unittest.TestCase):
    def overlay(self, state):
        done = subprocess.run(["node", "-e", SCRIPT, str(APP), json.dumps(state)], capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_it_names_the_computer_and_has_no_smaller_text(self):
        html = self.overlay({"project": {"computer": {"name": "MacBook-Air-6"}}})
        self.assertIn("Opening the live preview on MacBook-Air-6…", html)
        self.assertNotIn("this device", html)
        self.assertNotIn("private link", html)
        self.assertNotIn("<p", html, "no second line under the heading")

    def test_a_name_is_shown_as_text_not_markup(self):
        html = self.overlay({"project": {"computer": {"name": "<b>Mac</b>"}}})
        self.assertIn("&lt;b&gt;Mac&lt;/b&gt;", html)
        self.assertNotIn("<b>Mac", html)

    def test_without_a_name_it_says_this_computer(self):
        self.assertIn("on this computer…", self.overlay({"project": {}}))

    def test_the_other_messages_keep_their_explanations(self):
        script = SCRIPT.replace('previewOverlayHtml("remote", {})', 'previewOverlayHtml("starting", {})')
        done = subprocess.run(["node", "-e", script, str(APP), "{}"], capture_output=True, text=True, timeout=30)
        self.assertIn("can take a few minutes", json.loads(done.stdout))


if __name__ == "__main__":
    unittest.main()
