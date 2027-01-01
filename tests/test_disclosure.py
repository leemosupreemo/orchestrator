"""Every <details> opens and closes smoothly (disclosure.js), except the side panel's."""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"


class DisclosureTests(unittest.TestCase):
    def test_it_is_loaded_before_the_app_and_handles_every_details(self):
        html = (STATIC / "index.html").read_text()
        self.assertIn('<script src="disclosure.js"></script>', html)
        self.assertLess(html.index("disclosure.js"), html.index("app.js"))
        js = (STATIC / "disclosure.js").read_text()
        self.assertIn('document.addEventListener("click", onClick)', js)
        self.assertIn('const SKIP = ".sidebar, .setup-panel, [data-no-animate]"', js)  # the side panel keeps its own motion
        self.assertIn("prefers-reduced-motion: reduce", js)

    def test_inline_content_slides_and_floating_content_fades(self):
        js = (STATIC / "disclosure.js").read_text()
        self.assertIn("(floats(details) ? pop : slide)(details, opening)", js)
        self.assertIn('position === "absolute" || position === "fixed"', js)  # a popover or a menu
        self.assertIn("{ height: `${start}px` }, { height: `${end}px` }", js)

    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_a_menu_closed_from_code_stays_until_its_animation_ends(self):
        script = r"""
const assert = require('node:assert/strict');
let reduced = false, timers = [];
globalThis.matchMedia = () => ({ matches: reduced });
globalThis.getComputedStyle = () => ({ position: 'fixed' });
globalThis.setTimeout = (fn) => timers.push(fn); globalThis.clearTimeout = () => { timers = []; };
require(process.argv[1]);
const make = () => { const heard = {}; const panel = { tagName: 'DIV', classList: { contains: (c) => c === 'more-menu' }, heard,
    addEventListener: (n, f) => { heard[n] = f; }, removeEventListener: (n) => { delete heard[n]; } };
  return { panel, details: { open: true, dataset: {}, style: {}, children: [{ tagName: 'SUMMARY' }, panel], closest: () => null, animate() {} } }; };
let { panel, details } = make();
Disclosure.conceal(details);
assert(details.open && details.dataset.closing === '1');
panel.heard.animationend({ target: {}, animationName: 'menu-row' });          // a row arriving isn't the menu leaving
assert(details.open);
panel.heard.animationend({ target: panel, animationName: 'menu-conceal' });
assert(!details.open && !('closing' in details.dataset) && !timers.length);
({ panel, details } = make());
Disclosure.conceal(details);
Disclosure.toggle(details);                                                   // a tap while it closes opens it again
assert(details.open && !('closing' in details.dataset) && !timers.length);
Disclosure.conceal(details);
timers[0]();                                                                  // no end was ever reported
assert(!details.open);
reduced = true;
({ details } = make());
Disclosure.conceal(details);
assert(!details.open);                                                        // reduce motion: at once
Disclosure.conceal(null);
"""
        subprocess.run(["node", "-e", script, str(STATIC / "disclosure.js")], check=True, timeout=10)

    def test_menus_share_one_reveal_that_reduce_motion_turns_off(self):
        css = (STATIC / "style.css").read_text()
        block = css[css.index("/* Menus drawn by a line of light"):css.index("/* status */")]
        for menu in (".more-menu", ".help-context-menu", ".machine-picker-menu", ".term-menu", ".keybar-more-menu", ".tabbar-create-pop"):
            self.assertIn(menu, block)
        self.assertIn("@media (prefers-reduced-motion: reduce)", block)
        self.assertNotIn("create-reveal", css)

    def test_a_link_or_button_inside_a_summary_still_does_its_own_thing(self):
        js = (STATIC / "disclosure.js").read_text()
        self.assertIn("if (control && control !== summary && summary.contains(control)) return;", js)

    def test_there_is_one_kind_of_drop_down(self):
        """Every <details> is a .fold (the arrow, the quiet title, the slide) or a .more menu. The readiness shield's pop-up is the one exception."""
        other = [f"{path.name}: {tag}" for path in sorted(STATIC.glob("*.js")) if path.name != "disclosure.js"
                 for tag in re.findall(r"<details(?=[\s>$])[^>]*>", path.read_text())
                 if not re.search(r'class="(?:[^"]*\s)?(?:fold|more|home-health-inline)[\s"$]', tag)]
        self.assertEqual(other, [], 'write <details class="fold"><summary>Title</summary>…')
        css = (STATIC / "style.css").read_text()
        self.assertEqual(re.findall(r'(?:details|summary)[^{}\n]*::(?:before|after)[^{}]*\{[^}]*content: "[^"]', css), [], "no other arrow, + or triangle")
        self.assertEqual(len(re.findall(r"rotate\(-45deg\)", css)), 1, "the arrow is drawn once")
        self.assertIn(".fold[open]:not([data-closing]) > summary::after", css)          # it turns as closing starts, not after

    def test_a_cards_heading_is_a_heading_when_the_card_opens_in_place_too(self):
        """Its title is otherwise body-sized, smaller than the cards' beside it."""
        bare = [f"{path.name}: {title[:60]}" for path in sorted(STATIC.glob("*.js"))
                for title in re.findall(r'<summary class="card-h">(.*?)</summary>', path.read_text(), flags=re.S) if not re.search(r"<h[23]\b", title)]
        self.assertEqual(bare, [], 'write <summary class="card-h"><h2>Title</h2></summary>')


if __name__ == "__main__":
    unittest.main()
