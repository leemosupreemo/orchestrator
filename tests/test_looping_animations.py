"""A live refresh redraws the page, and a CSS animation on a new element restarts: the progress bar, the spinner and
the orb jumped back to the start every few seconds. Looping animations are locked to the page clock after each redraw."""
import json
import subprocess
import unittest
from pathlib import Path

APP = (Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js").read_text(encoding="utf-8")


class LoopingAnimationTests(unittest.TestCase):
    def test_only_looping_animations_are_locked_to_the_page_clock(self):
        start = APP.index("function keepLoopsSmooth(")
        src = APP[start:APP.index("// True while the person has text selected", start)]
        script = "require(process.argv[1]);\n" + src + """
const make = (iterations) => ({ startTime: null, effect: { getComputedTiming: () => ({ iterations }) } });
const sweep = make(Infinity), spin = make(Infinity), reveal = make(1), bare = { startTime: null };
let asked;
const root = { getAnimations: (options) => { asked = options; return [sweep, spin, reveal, bare]; } };
keepLoopsSmooth(root);
keepLoopsSmooth(null); keepLoopsSmooth({});  // a page or browser without the API is left alone
console.log(JSON.stringify({ sweep: sweep.startTime, spin: spin.startTime, reveal: reveal.startTime, bare: bare.startTime, asked }));
"""
        result = subprocess.run(["node", "-e", script, str(Path(__file__).resolve().parents[1] / "orchestrator/web/static/run-progress.js")], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         {"sweep": 0, "spin": 0, "reveal": None, "bare": None, "asked": {"subtree": True}},
                         "looping ones are locked (including pseudo-elements, via subtree); one-shot ones are not touched")

    def test_every_redraw_of_a_live_page_or_of_the_run_card_keeps_the_loops_smooth(self):
        apply_src = APP[APP.index("function apply(result"):][:600]
        self.assertIn("keepLoopsSmooth(view)", apply_src)
        card_src = APP[APP.index("function setRunStatusHtml("):][:700]
        self.assertIn("keepLoopsSmooth(container)", card_src)


if __name__ == "__main__":
    unittest.main()
