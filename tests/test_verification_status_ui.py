"""The verification card on the job page: four words, one reason, one next step, details folded away."""
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"

SCRIPT = r"""
const fs = require('fs');
const assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('function verificationStatusHtml(');
const end = source.indexOf('pages.job = async', start);
assert(start > 0 && end > start, 'the card renderer is in app.js');
const esc = (v) => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const act = (name, params) => `data-action="${name}" data-params="${esc(JSON.stringify(params))}"`;
eval(source.slice(start, end));

const incomplete = { state: 'incomplete', headline: 'Verification incomplete', why: 'Two required checks could not be verified.',
  next: 'Retry verification.', automatic: false, counts: '6 checks passed',
  action: { action: 'final_check', label: 'Retry verification' }, details: ['Requirement FR-1 is unverified.', '<b>raw</b>'] };
let html = verificationStatusHtml(incomplete, 'j1', { primary: true });
assert(html.includes('Verification incomplete') && html.includes('Two required checks could not be verified.'), 'says what and why');
assert(html.includes('Next step: Retry verification.'), 'says what to do next');
assert(html.includes('data-action="final_check"') && html.includes('btn small primary'), 'one recovery action, primary when the hero has none');
assert(html.includes('<details class="fold"><summary class="linklike muted">View verification details'), 'details are folded');
assert(html.indexOf('Requirement FR-1') > html.indexOf('<details'), 'raw reasons live inside the fold');
assert(html.includes('&lt;b&gt;raw&lt;/b&gt;') && !html.includes('<b>raw</b>'), 'details are escaped');
assert(!verificationStatusHtml(incomplete, 'j1', { primary: false }).includes('btn small primary'), 'not primary when the hero already has the primary action');

const verifying = { state: 'verifying', headline: 'Verifying', why: 'Checking that the combined result meets your requirements.',
  next: 'Orchestrator starts it by itself.', automatic: true, counts: '', action: null, details: [] };
html = verificationStatusHtml(verifying, 'j1');
assert(html.includes('class="pill working"') && !html.includes('Next step:') && !html.includes('<button') && !html.includes('<details'), 'a job being handled needs nothing from the person');

const done = { state: 'complete', headline: 'Complete', why: 'All required checks passed.', next: '', automatic: false,
  counts: '8 checks passed · 1 optional check skipped', action: null, details: [] };
html = verificationStatusHtml(done, 'j1');
assert(html.includes('pill done') && html.includes('8 checks passed · 1 optional check skipped') && !html.includes('<button'), 'complete');

const decision = { state: 'decision', headline: 'Decision needed', why: 'One requirement can’t be verified without your decision: Export CSV.',
  next: 'Waive it, or give it a part to build (more work).', automatic: false, counts: '', action: null, details: [] };
assert(verificationStatusHtml(decision, 'j1').includes('Next step: Waive it'), 'a decision names its consequences');
assert(verificationStatusHtml(null, 'j1') === '' && verificationStatusHtml({}, 'j1') === '', 'nothing to say, nothing shown');
"""


class VerificationStatusCardTests(unittest.TestCase):
    def test_the_card_states_what_why_and_next_with_details_folded(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_the_job_page_places_the_card_under_the_hero_and_passes_the_primary_rule(self):
        source = APP.read_text(encoding="utf-8")
        self.assertIn("${verificationStatusHtml(data.verification_status, s.id, { primary: !heroAction })}", source)
        self.assertLess(source.index("</section>`}\n\n      ${verificationStatusHtml("), source.index("${outputPicturesCard(outputs)}"))
        self.assertLess(source.index("function verificationStatusHtml("), source.index("pages.job = async"))


if __name__ == "__main__":
    unittest.main()
