"""The Preview card at the top of a job's page: shown only when there is something that opens, and honest about what it is."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.scripts import web_preview

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000_000
HOSTED = {"url": "https://x.web.app", "at": 1, "expires": "2099-01-01T00:00:00Z"}
SHOTS = {"capture_status": "captured", "screen_list": [{"file": "phone.png", "width": 390}, {"file": "dark.png", "width": 1440, "dark": True}, {"file": "wide.png", "width": 1440}]}
PARTS = [{"id": "a", "number": 1, "own": True, "state": "building"}, {"id": "b", "number": 2, "state": "waiting"}]


@unittest.skipUnless(shutil.which("node"), "node is required")
class CardTests(unittest.TestCase):
    def card(self, preview=None, **more):
        app = (ROOT / "orchestrator/web/static/app.js").read_text(encoding="utf-8")
        code = app[app.index("function jobPreviewOf("):app.index("// Jobs looked at without a preview")]
        p = {"branch": "ai/x", "branch_exists": True, "live": None, "hosted": None, "hosted_current": False, **(preview or {})}
        job = {"id": "j", "branch": "ai/x", "tasksDone": 3, "tasksTotal": 3, "now": NOW, **more}
        script = (f"require({json.dumps(str(ROOT / 'orchestrator/web/static/html.js'))});\n"
                  "const esc = Html.escape, plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`, ago = () => '4 min ago';\n" + code
                  + f"const p = jobPreviewOf({json.dumps(p)}, {json.dumps(job)}); console.log(JSON.stringify([p, jobPreviewHtml(p)]));")
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_nothing_is_shown_without_something_that_opens(self):
        for preview, job in (({}, {}), ({"hosted": HOSTED}, {"tasksDone": 0}), ({"hosted": HOSTED, "branch": "main"}, {}), ({"hosted": HOSTED}, {"branch": ""}),
                             ({"hosted": {**HOSTED, "expires": "2020-01-01T00:00:00Z"}}, {"owner": False}), ({}, {"ux": {**SHOTS, "capture_status": "missing"}})):
            with self.subTest(preview=preview, job=job):
                self.assertEqual(self.card(preview, **job), [None, ""])

    def test_the_freshest_thing_that_opens_wins(self):
        live = {"url": "http://127.0.0.1:5/"}
        self.assertEqual(self.card({"live": live, "hosted": HOSTED})[0]["href"], live["url"])
        self.assertEqual(self.card({"live": live, "hosted": HOSTED}, here=False)[0]["href"], HOSTED["url"], "another device can't open this computer's address")
        self.assertEqual(self.card({"live": live}, here=False)[0]["href"], "#/preview")
        starts, html = self.card({}, ux=SHOTS)
        self.assertEqual((starts["href"], starts["says"]), ("#/preview", "Starts when you open it"))
        self.assertIn("ux-screens/job/j/wide.png", html)
        self.assertIn('href="#/preview" aria-label="Open preview"', html)  # the same tab: a new one lands on Home

    def test_it_says_what_is_in_it_and_how_fresh_it_is(self):
        current = {"hosted": HOSTED, "hosted_current": True}
        self.assertEqual(self.card(current, parts=PARTS)[0]["says"], "Includes Part 1 of 2 · Built 4 min ago")
        self.assertIn("Includes some of Part 1 of 2", self.card(current, parts=PARTS, tasksDone=1)[0]["says"])
        self.assertIn("1 of 3 tasks built", self.card(current, tasksDone=1)[0]["says"])
        tags = [self.card(current)[0]["tag"], self.card(current, building=True)[0]["tag"], self.card({"hosted": HOSTED})[0]["tag"], self.card({"hosted": HOSTED}, publishing=True)[0]["tag"]]
        self.assertEqual(tags, ["", "Updating", "Older build", "Updating"])

    def test_an_expired_link_is_never_opened(self):
        card, html = self.card({"hosted": {**HOSTED, "expires": "2020-01-01T00:00:00Z"}})
        self.assertTrue(card["rebuild"])
        self.assertIn('data-rebuild-preview="ai/x">Rebuild preview</button>', html)
        self.assertNotIn(HOSTED["url"], html)


class PublishedLinkTests(unittest.TestCase):
    def test_a_link_counts_only_once_it_opens(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.status = 200
        with mock.patch.object(web_preview.time, "sleep"), mock.patch.object(web_preview.urllib.request, "urlopen", side_effect=[OSError("404"), reply]):
            self.assertTrue(web_preview.answers("https://x.web.app"))
        with mock.patch.object(web_preview.time, "sleep"), mock.patch.object(web_preview.urllib.request, "urlopen", side_effect=OSError("404")) as asked:
            self.assertFalse(web_preview.answers("https://x.web.app"))
            self.assertEqual(asked.call_count, 5)


if __name__ == "__main__":
    unittest.main()
