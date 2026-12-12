"""The verification card on the job page: what was verified, what remains uncertain, what to do next; details folded away."""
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

const blocked = { state: 'blocked', headline: 'Verification blocked', why: 'Multiplayer recovery could not be verified: the test server is unavailable.',
  next: 'Connect the test server. Your implementation is saved.', automatic: false, counts: '24 checks passed',
  tally: { passed: 24, failed: 0, blocked: 1 }, verified: ['Core functionality', 'Existing regression tests'],
  uncertain: [{ name: 'Multiplayer recovery', reason: 'the test server is unavailable' }],
  action: { action: 'retry_verification', label: 'Retry verification' }, details: ['server: docker is not running', '<b>raw</b>'] };
let html = verificationStatusHtml(blocked, 'j1', { primary: true });
assert(html.includes('Verification blocked') && html.includes('the test server is unavailable'), 'says what and why');
assert(html.includes('Passed <strong>24</strong>') && html.includes('Failed <strong>0</strong>') && html.includes('Blocked <strong>1</strong>'), 'tallies');
assert(html.includes('Core functionality, Existing regression tests'), 'what was verified');
assert(html.includes('<strong>Multiplayer recovery</strong>'), 'what remains uncertain');
assert(html.includes('What’s left:') && html.includes('Your implementation is saved'), 'what is left');
assert(html.includes('data-action="retry_verification"') && html.includes('btn small primary') && (html.match(/<button/g) || []).length === 1, 'one recovery action');
assert(html.includes('<details class="fold"><summary class="linklike muted">Technical details'), 'technical details are folded');
assert(html.indexOf('docker is not running') > html.indexOf('<details'), 'raw reasons live inside the fold');
assert(html.includes('&lt;b&gt;raw&lt;/b&gt;') && !html.includes('<b>raw</b>'), 'details are escaped');
assert(!verificationStatusHtml(blocked, 'j1', { primary: false }).includes('btn small primary'), 'not primary when the hero already has the primary action');
assert(html.includes('class="pill attention"'), 'blocked asks for attention');

const tone = (state) => verificationStatusHtml({ state, headline: state, why: 'w', next: '', details: [] }, 'j1').match(/pill (\w+)/)[1];
assert.deepStrictEqual(['verified', 'checking', 'failed', 'incomplete', 'blocked', 'outdated', 'decision'].map(tone),
  ['done', 'working', 'failed', 'attention', 'attention', 'attention', 'attention'], 'tone per state');

const checking = { state: 'checking', headline: 'Checking', why: 'Checking that the combined result meets your requirements.',
  next: 'Orchestrator starts it by itself.', automatic: true, counts: '', action: null, details: [] };
html = verificationStatusHtml(checking, 'j1');
assert(!html.includes('What’s left') && !html.includes('<button') && !html.includes('<details'), 'a job being handled needs nothing from the person');

const verified = { state: 'verified', headline: 'Verified', why: 'All required checks passed.', next: '', automatic: false,
  counts: '8 checks passed · 1 optional check skipped', action: null, details: [] };
html = verificationStatusHtml(verified, 'j1');
assert(html.includes('pill done') && html.includes('8 checks passed · 1 optional check skipped') && !html.includes('<button'), 'verified');
assert(verificationStatusHtml(null, 'j1') === '' && verificationStatusHtml({}, 'j1') === '', 'nothing to say, nothing shown');
assert(html.trim().endsWith('</section>') && (html.match(/<section/g) || []).length === 1, 'well-formed card');
"""


class VerificationStatusCardTests(unittest.TestCase):
    def test_the_card_states_what_was_verified_what_is_uncertain_and_what_to_do(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_the_job_page_places_the_card_under_the_hero_and_passes_the_primary_rule(self):
        source = APP.read_text(encoding="utf-8")
        self.assertIn("${verificationStatusHtml(data.verification_status, s.id, { primary: !heroAction })}", source)
        self.assertLess(source.index("</section>`}\n\n      ${verificationStatusHtml("), source.index("${outputPicturesCard(outputs)}"))
        self.assertLess(source.index("function verificationStatusHtml("), source.index("pages.job = async"))

    def test_the_page_holds_no_second_interpretation_of_whether_a_job_is_verified(self):
        """The card renders what the server derived from the completion gate; it must not decide anything itself."""
        start = APP.read_text(encoding="utf-8")
        body = start[start.index("function verificationStatusHtml("):start.index("pages.job = async")]
        for forbidden in ("missing_completion", "test_status", "outcome_verification", "review_outcome", "verification_setup"):
            self.assertNotIn(forbidden, body)


if __name__ == "__main__":
    unittest.main()
