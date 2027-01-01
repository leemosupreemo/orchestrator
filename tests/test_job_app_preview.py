"""The job page's link to the app it built: shown only when there is something to open."""
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static"

SCRIPT = r"""
const assert = require("node:assert/strict"), fs = require("fs");
require(process.argv[1] + "/html.js");
const src = fs.readFileSync(process.argv[1] + "/app.js", "utf8");
const esc = Html.escape, ago = () => "4 min ago";
eval(src.slice(src.indexOf("function jobAppPreviewHtml("), src.indexOf("// `saidAbove`:")) + "\nglobalThis.draw = jobAppPreviewHtml;");
const job = {branch: "ai/game", built: true, computer: "Mac <1>"};
const live = {url: "http://localhost:5173/"}, hosted = {url: "https://demo--game.web.app", at: 1, expires: "2999-01-01T00:00:00Z"};
const at = (p, j = {}) => draw(p && {branch: "ai/game", ...p}, {...job, ...j});

// Nothing to open: nothing is drawn, not even a disabled button.
assert.equal(at(null), "");
assert.equal(at({}), "");
assert.equal(at({live}, {built: false}), "");
assert.equal(at({live, branch: "main"}), "");
assert.equal(draw({live, branch: ""}, {...job, branch: ""}), "");
assert.equal(at({hosted: {...hosted, expires: "2001-01-01T00:00:00Z"}}), "");
assert.equal(at({hosted: {...hosted, url: "javascript:alert(1)"}}), "");

// Live wins over a published link, and opens the app's own preview page.
const running = at({live, hosted});
assert.match(running, /href="#\/preview"/);
assert.match(running, /Running now on Mac &lt;1&gt;/);
assert.doesNotMatch(running, /web\.app|target=/);

// A published link opens in a new tab, and says when it is behind the branch.
const current = at({hosted, hosted_current: true});
assert.match(current, /href="https:\/\/demo--game\.web\.app" target="_blank" rel="noopener"/);
assert.match(current, /Latest build · published 4 min ago/);
assert.match(at({hosted, hosted_current: false}), /Older build/);
assert.match(at({hosted: {...hosted, expires: undefined}, hosted_current: true}), /Open preview/);

// The status card keeps the page's one filled button.
assert.doesNotMatch(running + current, /\bprimary\b/);
"""


class JobAppPreviewTests(unittest.TestCase):
    def test_it_is_drawn_only_when_the_app_can_be_opened(self):
        out = subprocess.run(["node", "-e", SCRIPT, str(STATIC)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_it_sits_above_the_steps(self):
        app = (STATIC / "app.js").read_text()
        layout = app[app.index('<div class="job-layout"><div class="job-top">'):]
        self.assertLess(layout.index("${appPreviewHtml}"), layout.index("${jobPhasesHtml("))


if __name__ == "__main__":
    unittest.main()
