"""Each AI tool and provider shows its maker's own mark, from files that exist, are credited, and carry nothing active."""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from orchestrator import ai_providers, opencode_providers

STATIC = Path(__file__).resolve().parents[1] / 'orchestrator/web/static'
BRANDS = STATIC / 'brands'
NEW_FILES = ['anthropic.svg', 'openai.svg', 'antigravity.svg', 'gemini.svg', 'poolside.svg', 'kilo.svg',
             'opencode.svg', 'meta.svg', 'groq.svg', 'ollama.png', 'openrouter.png']


def icon_map() -> dict:
    js = (STATIC / 'ai-icons.js').read_text()
    block = js[js.index('const FILES = {'):js.index('};', js.index('const FILES = {'))]
    return dict(re.findall(r'"?([\w-]+)"?: "([\w.]+)"', block))


class AiIconTests(unittest.TestCase):
    def test_every_ai_tool_and_provider_has_an_icon_that_exists(self):
        icons = icon_map()
        ids = set(ai_providers.CLIS) | {p['id'] for p in opencode_providers.OPENCODE_PROVIDERS}
        self.assertEqual(sorted(ids - set(icons)), [], 'these have no icon')
        for ident, name in icons.items():
            self.assertTrue((BRANDS / name).is_file(), f'{ident} -> {name}')

    def test_icons_are_svg_unless_the_company_publishes_none(self):
        pngs = {name for name in icon_map().values() if name.endswith('.png')}
        self.assertEqual(pngs, {'ollama.png', 'openrouter.png'})

    def test_every_downloaded_icon_is_credited_to_its_source(self):
        readme = (BRANDS / 'README.md').read_text()
        for name in NEW_FILES:
            self.assertRegex(readme, rf'`{re.escape(name)}` \| https://', name)

    def test_svgs_carry_nothing_active_and_are_real_images(self):
        for name in NEW_FILES:
            path = BRANDS / name
            data = path.read_bytes()
            if name.endswith('.png'):
                self.assertTrue(data.startswith(b'\x89PNG'), name)
                continue
            text = data.decode('utf-8')
            self.assertIn('<svg', text[:400], name)
            self.assertNotRegex(text, r'(?i)<script|\bon\w+\s*=|<foreignObject|javascript:|href="https?:', name)
            self.assertLess(len(data), 40_000, name)

    def test_the_single_colour_mark_takes_its_image_from_the_stylesheet(self):
        css = (STATIC / 'style.css').read_text()
        self.assertLess(css.index('.brand-icon-mask {'), css.index('.brand-icon-github-copilot'), 'must come after the rule that resets the mask')
        self.assertRegex(css, r"\.brand-icon-github-copilot \{ --brand-mask: url\('brands/github\.svg'\)")

    def test_the_page_loads_the_icons_before_the_rows_that_use_them(self):
        html = (STATIC / 'index.html').read_text()
        self.assertLess(html.index('ai-icons.js'), html.index('src="configuration.js"'))
        self.assertIn('AiIcons?.html(sub.id)', (STATIC / 'configuration.js').read_text())  # opencode providers
        self.assertIn('AiIcons?.html(p.id)', (STATIC / 'configuration.js').read_text())  # AI tools
        self.assertIn('AiIcons?.html(p.id)', (STATIC / 'opencode-connect.js').read_text())  # the picker


@unittest.skipUnless(shutil.which('node'), 'Node.js required')
class AiIconsScriptTests(unittest.TestCase):
    def test_markup_for_known_unknown_and_single_colour_marks(self):
        script = """
const assert = require('node:assert/strict');
globalThis.window = globalThis;
require(process.argv[1] + '/ai-icons.js');
const I = globalThis.AiIcons;
assert.match(I.html('claude'), /<img class="brand-icon" src="brands\\/anthropic\\.svg"[^>]* alt="" aria-hidden="true"/);
assert.match(I.html('codex'), /openai\\.svg/);
assert.match(I.html('google'), /gemini\\.svg/);
assert.match(I.html('agy'), /antigravity\\.svg/);
assert.match(I.html('opencode-zen'), /opencode\\.svg/);
assert.match(I.html('github-copilot'), /brand-icon-mask brand-icon-github-copilot/);
assert.doesNotMatch(I.html('github-copilot'), /style=/);
assert.equal(I.html('something-new'), '');
assert.equal(I.html(''), '');
assert.equal(I.html(undefined), '');
"""
        subprocess.run(['node', '-e', script, str(STATIC)], check=True, timeout=10)


if __name__ == '__main__':
    unittest.main()
