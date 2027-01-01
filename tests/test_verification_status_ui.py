"""The verification card on the job page: what was verified, what remains uncertain, what to do next; details folded away."""
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"

SCRIPT = r"""
const fs = require('fs');
const assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const start = source.indexOf('const REQUIREMENT_STATUS = {');
const end = source.indexOf('pages.job = async', start);
assert(start > 0 && end > start, 'the card renderer is in app.js');
const esc = (v) => String(v ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const act = (name, params) => `data-action="${name}" data-params="${esc(JSON.stringify(params))}"`;
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`, outcomeButton = () => '';
eval(source.slice(start, end));

const blocked = { state: 'blocked', headline: 'Verification blocked', why: 'Multiplayer recovery could not be verified: the test server is unavailable.',
  next: 'Connect the test server. Your implementation is saved.', automatic: false, counts: '24 checks passed',
  tally: { passed: 24, failed: 0, blocked: 1 }, verified: ['Core functionality', 'Existing regression tests'],
  uncertain: [{ name: 'Multiplayer recovery', reason: 'the test server is unavailable' }],
  action: { action: 'retry_verification', label: 'Verify' }, details: ['server: docker is not running', '<b>raw</b>'] };
let html = verificationStatusHtml(blocked, 'j1');
assert(html.includes('<h3>Verification</h3>') && html.includes('>Blocked<') && html.includes('the test server is unavailable'), 'says what and why');
assert(html.includes('id="verification-checks-list"') && html.includes('>Blocked</span> <span>Multiplayer recovery') && html.includes('>Passed</span> <span>Core functionality</span>'), 'single unified list of checks with statuses');
assert(html.indexOf('Multiplayer recovery') < html.indexOf('Core functionality'), 'blocked/failed checks appear before passed ones');
assert(!html.includes('<button') && !html.includes('Connect the test server'), 'the card reports; what to do is the header\'s');
assert(!html.includes('docker is not running') && !html.includes('<summary>Details</summary>'), 'no Details section');
assert(html.includes('class="pill attention"'), 'blocked asks for attention');

const Html = { button: ({label, attrs}) => `<button ${attrs}>${label}</button>`, showMore: (target, count, { attrs = '' } = {}) => `<button data-show-all="${target}" ${attrs}>Show ${count} more</button>` };
const wait = { ...blocked, why: "Checks run once the job can continue.", lacking: [{ name: "Game files <source>" }], uncertain: [], outcomes: [
  { label: "Improve coverage", status: "blocked", conditions: [{ text: "Improve coverage", status: "blocked" },
    { text: "Measure coverage", status: "not_implemented" }] }] };
const repeated = { state: 'incomplete', headline: 'Verification incomplete', why: 'A check is missing.', details: [] };
assert(verificationStatusHtml(repeated, 'j1', false, 'Built.').includes('A check is missing.'));
assert(!verificationStatusHtml(repeated, 'j1', false, 'Everything is built. A check is missing.').includes('A check is missing.'), 'the status card said it');
html = verificationStatusHtml(wait, 'j1', true);
assert(html.includes("test results and code review") && html.includes("Waiting for Game files &lt;source&gt;."));
assert(!html.includes("As a whole") && !html.includes("0 of 1 passed") && !html.includes('href="#needed"'));
assert(html.indexOf('data-scroll-to="#needed"') > 0 && html.indexOf("View requirements") < html.indexOf("What needs checking"));
assert(html.includes("Measure coverage") && !html.includes(" open>"));
assert(!verificationStatusHtml(wait, 'j1').includes('View requirements'));
const handler = new Function("e", "document", "window", "location", "setTimeout",
  source.slice(source.indexOf('  const scrollTo = e.target.closest("[data-scroll-to]")'), source.indexOf('  const stop = e.target.closest("[data-stop]")', source.indexOf('  const scrollTo = e.target.closest("[data-scroll-to]")'))));
const location = { hash: "#/jobs/coverage" };
let focused = false, scrolled = false;
const element = { focus: () => focused = true, scrollIntoView: () => scrolled = true, classList: {add() {}} };
for (const target of [element, null]) {
  handler({target: {closest: () => ({ dataset: {scrollTo: "#needed"}, classList: {contains: () => false} })}},
          { querySelector: sel => sel === "#needed" ? target : null }, { matchMedia: () => ({ matches: true }) }, location, () => {});
  assert.strictEqual(location.hash, "#/jobs/coverage");
}
assert(focused && scrolled);
const row = (id, status, why = '') => ({ id, text: `Condition <${id}>`, status, why });
const outcomes = [{ id: 'R-1', label: 'The record is right', status: 'failed', conditions: [row('R-1', 'verified'), row('AC-1', 'failed', 'A row says PASS')] },
  { id: 'R-2', label: 'The gate holds', status: 'verified', conditions: [{ ...row('R-2', 'verified'), evidence: 'test_gate passed' }] }];
html = verificationStatusHtml({ state: 'incomplete', headline: 'Verification incomplete', why: 'w', outcomes, details: [] }, 'j1');
assert(html.includes('1 of 2 passed'), 'outcomes are counted, not conditions');
const summary = html.match(/<summary>.*?<\/summary>/)[0];
assert(summary.includes('The record is right') && summary.includes('A row says PASS') && !summary.includes('Condition'), 'the outcome and why it failed; its wording is inside');
assert(html.includes('Evidence: test_gate passed') && html.includes('Condition &lt;AC-1&gt;') && !html.includes(' open>'), 'the rest opens on request');

const todo = [{ ...outcomes[0], part: 2, status: 'not_implemented', conditions: [row('R-1', 'not_implemented')] }];
html = verificationStatusHtml({ state: 'pending', headline: '0 of 4 completed', why: '', check_part: 1, verified: ['App eslint'], outcomes: todo, details: [] }, 'j1');
assert(html.includes('>0 of 4 completed<') && html.includes('<span class="verification-part">Part 1</span><span class="pill done">Passed</span> <span>App eslint</span>') && html.includes('<span class="verification-part">Part 2</span><span class="pill neutral">Pending</span>') && !html.includes('<p>') && !/incomplete|failed/i.test(html), 'multi-part work shows X of Y completed and leading Part N column without verbose prose');
html = verificationStatusHtml({ state: 'planned', headline: 'Not started', why: 'w', outcomes: todo, details: [] }, 'j1');
assert(html.includes('1 requirement to check when it\'s built') && html.indexOf('<details') < html.indexOf('The record is right'), 'on request while planning');
html = verificationStatusHtml({ state: 'verified', headline: 'Verified', why: 'w', outcomes: [outcomes[1]], limitations: ['Textures are not proven'], details: [] }, 'j1');
assert(!html.includes('waiver'), 'nothing was waived');
assert(html.includes('The gate holds') && html.includes('Known limitations') && html.includes('Textures are not proven'), 'what passing does not mean');
const many = Array.from({ length: 30 }, (_, i) => ({ id: `R-${i}`, label: `Rule ${i}`, status: i ? 'unverified' : 'needs_review', conditions: [] }));
html = verificationStatusHtml({ state: 'incomplete', headline: 'Verification incomplete', why: 'w', outcomes: [...many, { ...outcomes[1] }, { id: 'W', label: 'Later', status: 'waived', conditions: [] }], details: [] }, 'j1');
assert(html.includes('data-show-all="verification-checks-list"') && />Show \d+ more<\/button>/.test(html), 'long list cuts off with a Show more button at the bottom');
assert(html.indexOf('Rule 0') < html.indexOf('The gate holds') && html.indexOf('The gate holds') < html.indexOf('Rule 1<'), 'issues first, then passed, then pending');
assert(html.includes(' hidden '), 'items past cutoff start hidden');
setVerificationExpanded('j1', true);
assert(!verificationStatusHtml({ state: 'incomplete', headline: 'Verification incomplete', why: 'w', outcomes: [...many, { ...outcomes[1] }], details: [] }, 'j1').includes('data-show-all="verification-checks-list"'), 'expanded state persists across redraws');
setVerificationExpanded('j1', false);
const long = 'The gate holds; every symlink is refused', cut = { id: 'R-3', label: 'The gate holds', text: long, status: 'not_implemented', conditions: [{ id: 'R-3', text: long, status: 'not_implemented', why: '' }] };
const times = (s) => html.split(s).length - 1;
html = outcomesHtml([cut], 'j1');
assert(times(long) === 1 && html.includes(`<span class="when-open">${long}</span>`) && !html.includes('<li>'), 'it opens into its wording, not a copy under it');
html = outcomesHtml([{ ...cut, status: 'verified', conditions: [{ ...cut.conditions[0], status: 'verified', evidence: 'test_gate passed' }] }], 'j1');
assert(times(long) === 1 && html.includes('Evidence: test_gate passed'), 'what is new is still listed');
html = outcomesHtml([{ ...cut, conditions: [...cut.conditions, row('AC-1', 'not_implemented')] }], 'j1');
assert(times('<li>') === 1 && !html.includes('As a whole'), 'the heading has already said it');
html = outcomesHtml([{ ...cut, status: 'failed', conditions: [...cut.conditions, row('AC-1', 'failed')] }], 'j1');
assert(times(long) === 1 && html.includes('As a whole') && html.includes('Condition &lt;AC-1&gt;'), 'beside its criteria it keeps its own status');
html = outcomesHtml([{ ...cut, text: cut.label, conditions: [{ ...cut.conditions[0], text: cut.label }] }], 'j1');
assert(!html.includes('<details') && times(cut.label) === 1, 'nothing more to show, nothing to open');
assert.strictEqual(plainReason('- [AC-21] Not met. `.build/*` artifacts remain committed (B-2, M-1).'), '.build/* artifacts remain committed.');
assert.strictEqual(plainReason('- [AC-23] Not met. See B-2/M-1.'), '', 'a reference alone says nothing here');
assert.strictEqual(plainReason('A row says PASS (UTF-8 file)'), 'A row says PASS (UTF-8 file)', 'ordinary words are left alone');
const accepted = [{ ...outcomes[1], waived: 1, conditions: [row('R-2', 'verified'), row('AC-2', 'waived', 'Later')] }, { ...outcomes[0], waived: 1 }];
html = verificationStatusHtml({ state: 'incomplete', headline: 'Verification incomplete', why: 'w', outcomes: accepted, details: [] }, 'j1');
assert(html.indexOf('>Failed<') < html.indexOf('>Passed with waiver<') && (html.match(/with waiver/g) || []).length === 1, 'a waiver shows without opening; a failure stays one');
html = verificationStatusHtml({ state: 'incomplete', headline: 'Verification incomplete', why: 'w', requirements: [row('AC-1', 'failed', 'x')] }, 'j1');
assert(html.includes('Condition &lt;AC-1&gt;'), 'a computer on an older version still shows its requirements');

const tone = (state) => verificationStatusHtml({ state, headline: state, why: 'w', next: '', details: [] }, 'j1').match(/pill (\w+)/)[1];
assert.deepStrictEqual(['verified', 'checking', 'failed', 'incomplete', 'blocked', 'outdated', 'decision'].map(tone),
  ['done', 'working', 'failed', 'attention', 'attention', 'attention', 'attention'], 'tone per state');

const checking = { state: 'checking', headline: 'Checking', why: 'Checking that the combined result meets your requirements.',
  next: 'Orchestrator starts it by itself.', automatic: true, counts: '', action: null, details: [] };
html = verificationStatusHtml(checking, 'j1');
assert(!html.includes('What’s left') && !html.includes('<button') && !html.includes('<details'), 'a job being handled needs nothing from the person');

// While a run checks the work, the unified list shows live checking statuses directly.
const partly = { state: 'incomplete', headline: 'Verification incomplete', why: 'Old reason', next: 'Retry', details: [],
  outcomes: [{ id: 'R-1', label: 'The snake moves', status: 'unverified', conditions: [row('R-1', 'unverified')] },
    { id: 'R-2', label: 'It restarts', status: 'verified', conditions: [row('R-2', 'verified')] },
    { id: 'R-3', label: 'It scores', status: 'failed', conditions: [row('R-3', 'failed', 'No score')] }] };
const on = (label, more = {}) => ({ running: true, progress: { label }, ...more });
html = verificationStatusHtml(partly, 'j1');
assert(html.includes('id="verification-checks-list"') && html.includes('>Pending<') && html.includes('>Passed<') && html.includes('>Failed<'));
html = verificationStatusHtml(liveVerification(partly, on('Running tests')), 'j1');
assert(html.includes('pill working">Checking') && html.includes('Now running the tests.') && !html.includes('Old reason'));
assert(html.includes('data-requirement-status="checking"') && !html.includes('>Pending<'));
assert(html.includes('data-requirement-status="failed"') && html.includes('>Passed<'), 'what is settled keeps its result');
html = verificationStatusHtml(liveVerification({ ...partly, outcomes: [partly.outcomes[0]] }, on('Reviewing changes')), 'j1');
assert(html.includes('Now reviewing the work against these requirements.') && html.includes('data-requirement-status="checking"'));
for (const run of [undefined, on('Implementing changes'), on('Running tests', { waiting: true }), { running: true }])
  assert.strictEqual(liveVerification(partly, run), partly, 'a run doing something else checks nothing');
for (const state of ['pending', 'planned', 'verified', 'blocked', 'decision'])
  assert.strictEqual(liveVerification({ ...partly, state }, on('Running tests')).state, state);
assert.strictEqual(liveVerification(null, on('Running tests')), null);
assert.strictEqual(partly.outcomes[0].status, 'unverified', 'the job itself is not changed');

const verified = { state: 'verified', headline: 'Verified', why: 'All required checks passed.', next: '', automatic: false,
  counts: '8 checks passed · 1 optional check skipped', verified: ['App eslint'], action: null, details: [] };
html = verificationStatusHtml(verified, 'j1');
assert(html.includes('pill done') && html.includes('>Passed</span> <span>App eslint</span>') && !html.includes('<button'), 'verified');
assert(verificationStatusHtml(null, 'j1') === '' && verificationStatusHtml({}, 'j1') === '', 'nothing to say, nothing shown');
assert(html.trim().endsWith('</section>') && (html.match(/<section/g) || []).length === 1, 'well-formed card');

const rawPrereq = 'No game source, package manifest, or test tooling exists in the repo (verified by repo listing/git files); coverage cannot be measured or improved until the parallel “[Web] Nokia Snake Style game” job lands index.html/package.json. Blocks the measurable-coverage part of R-1.';
const noisyBlocked = {
  state: 'blocked',
  headline: 'Verification blocked',
  why: rawPrereq,
  outcomes: [{ id: 'R-1', label: 'Improve test coverage toward 100%', status: 'blocked', conditions: [{ id: 'R-1', text: 'Improve test coverage toward 100%', status: 'blocked', why: rawPrereq }] }],
  lacking: [{ name: rawPrereq, why: '' }],
  details: [`Unresolved external prerequisite: ${rawPrereq}.`],
};
const standaloneHtml = verificationStatusHtml(noisyBlocked, 'j1');
assert.strictEqual((standaloneHtml.match(/No game source/g) || []).length, 1, 'prerequisite text appears once, not four times');
assert(!standaloneHtml.includes('verified by repo listing') && !standaloneHtml.includes('Blocks the measurable-coverage'), 'AI audit and spec-ID noise stripped');
assert(!standaloneHtml.includes("Can't be proven without") && !standaloneHtml.includes('<details class="fold"><summary>Details</summary>'), 'redundant lacking line and empty details fold omitted');
const underHeroHtml = verificationStatusHtml({ ...noisyBlocked, why: 'Checks run once the job can continue.', lacking: [], hideBlockedReasons: true }, 'j1');
assert(underHeroHtml.includes('Checks run once the job can continue.') && !underHeroHtml.includes('No game source'), 'hero prerequisite is never repeated in verification card');
"""


class VerificationStatusCardTests(unittest.TestCase):
    def test_the_card_states_what_was_verified_what_is_uncertain_and_what_to_do(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_the_job_page_places_the_card_under_the_hero(self):
        source = APP.read_text(encoding="utf-8")
        self.assertIn('} : liveVerification(data.verification_status, activeRun), asRemote ? "" : s.id, heroHtml.includes(', source)  # what blocks it is said once, in the hero
        self.assertIn("${heroHtml}\n      <div id=\"job-optional-question-slot\"></div>\n\n      ${verificationHtml}", source)  # what it can't be done without is in the hero itself
        self.assertIn('const verificationHtml = moreAboutPlanHtml && data.verification_status?.state === "planned" ? "" : verificationStatusHtml(', source)
        self.assertLess(source.index("      ${verificationHtml}"), source.index("${outputPicturesCard(outputs)}"))
        self.assertLess(source.index("function verificationStatusHtml("), source.index("pages.job = async"))

    def test_the_page_holds_no_second_interpretation_of_whether_a_job_is_verified(self):
        """The card renders what the server derived from the completion gate; it must not decide anything itself."""
        start = APP.read_text(encoding="utf-8")
        body = start[start.index("function verificationStatusHtml("):start.index("pages.job = async")]
        for forbidden in ("missing_completion", "test_status", "outcome_verification", "review_outcome", "verification_setup"):
            self.assertNotIn(forbidden, body)


if __name__ == "__main__":
    unittest.main()
