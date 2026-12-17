"""An open page loads itself again once a newer version is published, at a moment that interrupts nothing (page-version.js)."""
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.test_web_ui import ServerTestCase

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"
SCRIPT = r"""
const assert = require('assert'), PageVersion = require(process.argv[1]);
(async () => {
  const MIN = 60e3;
  let t = 100 * MIN, version = 'a', busy = false, reloads = 0, at = 0;
  const page = PageVersion.create({ fetchVersion: async () => { if (version === null) throw new Error('offline'); return version; }, busy: () => busy,
    reload: () => { reloads += 1; }, last: { get: () => at, set: (v) => { at = v; } }, now: () => t });
  await page.check({ hidden: true });
  t += 6 * MIN; await page.check({ hidden: true });
  assert.equal(reloads, 0, 'the same version');
  version = null; t += 6 * MIN; await page.check({ hidden: true });
  version = ''; t += 6 * MIN; await page.check({ hidden: true });
  assert.equal(reloads, 0, 'a version nobody can tell is not a new one');
  version = 'b'; t += 6 * MIN; page.touched(); await page.check();
  assert.equal(reloads, 0, 'not while the page is being used');
  busy = true; await page.check({ hidden: true }); page.leaving();
  assert.equal(reloads, 0, 'not with something typed or open');
  busy = false; assert(page.leaving()); assert.equal(reloads, 1);
  t += 6 * MIN; await page.check({ hidden: true });
  assert.equal(reloads, 1, 'not again right away');
  t += 6 * MIN; await page.check();
  assert.equal(reloads, 2, 'left alone for a while is free too');
  const doc = (fields, open = false) => ({ querySelector: () => open, activeElement: null, querySelectorAll: () => fields });
  assert(!PageVersion.unsaved(doc([{ type: 'text', value: 'x', defaultValue: 'x' }, { type: 'checkbox', value: 'on', defaultValue: '' }])));
  assert(PageVersion.unsaved(doc([{ type: 'textarea', value: 'half a note', defaultValue: '' }])) && PageVersion.unsaved(doc([], true)));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class PageTests(unittest.TestCase):
    def test_it_reloads_only_for_a_new_version_and_never_over_unsaved_work(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(STATIC / "page-version.js")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ServerVersionTests(ServerTestCase):
    def test_this_computers_page_is_told_the_version_the_server_started_with(self):
        self.server._boot_commit = "abc123"
        response, body = self.request("GET", "/version.txt")
        self.assertEqual((response.status, body if isinstance(body, str) else body.decode()), (200, "abc123"))


if __name__ == "__main__":
    unittest.main()
