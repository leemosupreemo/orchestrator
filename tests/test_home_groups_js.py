"""Outcome-first A.3: Home groups a job with its parts. Runs app.js's "Home grouping" section and homeGroupHtml in Node:
which rows make a group, part order and depth, completed and archived parts staying in their group, a part whose job
isn't here, needs-you rolling up to the outcome, what starts open, and that the toggle sits outside the row's link."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "app.js"

HARNESS = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = { esc: (s) => String(s), ago: () => '2m ago', encodeURIComponent };
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('// ---- Home grouping'), src.indexOf('// ---- end Home grouping')), ctx);
vm.runInContext(src.slice(src.indexOf('function ownPartHtml('), src.indexOf('function ownPartOf(')), ctx);
vm.runInContext(src.slice(src.indexOf('function homeGroupHtml('), src.indexOf('// Opening or closing a group')), ctx);
vm.runInContext('function jobSwipeRow(j, o = {}) { return `<a class="job-table-row" href="#/jobs/${j.id}">[${j.title}|${o.note || ""}]</a>`; }', ctx);
vm.runInContext('this.out = (' + process.argv[2] + ')();', ctx);
console.log(JSON.stringify(ctx.out));
"""

# Home's rows: mp has parts p2 (needs you), p3 (complete, finished), p4 (archived) and p2 has its own part p2a.
ROWS = r"""
const row = (id, extra = {}) => ({ id, title: id.toUpperCase(), updated: 1, state: { group: 'working', label: 'Building' }, ...extra });
const mp = row('mp', { outcome: { done: 1, required: 4, complete: false } });
const p2 = row('p2', { part_of: { id: 'mp', number: 2 }, state: { group: 'needs_you', label: 'Needs review' } });
const p3 = row('p3', { part_of: { id: 'mp', number: 3 }, state: { group: 'done', label: 'Complete' } });
const p4 = { id: 'p4', title: 'P4', archived: true, status: 'completed', outcome: 'Completed', parent: 'mp', number: 4, updated: 1 };
const p2a = row('p2a', { part_of: { id: 'p2', number: 2 } });
const solo = row('solo');
const orphan = row('orphan', { part_of: { id: 'elsewhere', title: 'A job on the Air', number: 2 } });
const all = [solo, p3, p2a, p2, mp, orphan, p4];
"""


@unittest.skipUnless(shutil.which("node"), "Node.js required")
class HomeGroupTests(unittest.TestCase):
    def run_js(self, body):
        out = subprocess.run(["node", "-e", HARNESS, str(APP), f"() => {{ {ROWS} {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_a_job_and_its_parts_are_one_group_in_part_order_with_depth(self):
        got = self.run_js("return homeGroups([solo, p2, mp, p2a], all).map((g) => [g.root.id, g.members.map((m) => [m.job.id, m.depth]), g.attention]);")
        self.assertEqual(got, [
            ["solo", [], 0],
            ["mp", [["p2", 1], ["p2a", 2], ["p3", 1]], 1],          # one group, not four rows; nested part under its job (archived parts live on the job page)
        ])

    def test_a_part_needing_you_brings_its_whole_outcome_into_the_needs_you_view(self):
        got = self.run_js("const g = homeGroups([p2], all); return [g.length, g[0].root.id, g[0].attention, homeGroupOpen(g[0], 'needs_you', {})];")
        self.assertEqual(got, [1, "mp", 1, True])

    def test_completed_parts_stay_in_their_group_and_archived_parts_move_to_the_job_page(self):
        got = self.run_js("return homeGroups([mp], all)[0].members.map((m) => m.job.id);")
        self.assertIn("p3", got)
        self.assertNotIn("p4", got)

    def test_a_part_whose_job_isnt_here_is_grouped_under_a_stand_in(self):
        got = self.run_js("const g = homeGroups([orphan], all)[0]; return [g.root.id, g.root.title, g.root.placeholder, g.members.length];")
        self.assertEqual(got, ["elsewhere", "A job on the Air", True, 1])

    def test_a_loop_of_parents_doesnt_hang_or_repeat(self):
        got = self.run_js('''const a = row('a', { part_of: { id: 'b', number: 1 } }), b = row('b', { part_of: { id: 'a', number: 1 } });
            const g = homeGroups([a, b], [a, b]); return g.map((x) => [x.root.id, x.members.map((m) => m.job.id)]);''')
        self.assertEqual(len(got), 1)                                             # one group, each row once
        self.assertEqual(len(got[0][1]), 1)

    def test_what_starts_open(self):
        got = self.run_js('''const [g] = homeGroups([mp], all), quiet = { root: { id: 'q' }, members: [{}], attention: 0 };
            return [homeGroupOpen(g, 'all', {}), homeGroupOpen(quiet, 'all', {}), homeGroupOpen(g, 'all', { mp: false }), homeGroupOpen(quiet, 'all', { q: true })];''')
        self.assertEqual(got, [True, False, False, True])                        # attention opens it; the person's choice wins

    def test_the_group_row_says_progress_and_attention_and_its_toggle_is_outside_the_link(self):
        html = self.run_js("return homeGroupHtml(homeGroups([mp], all)[0], { open: false });")
        self.assertIn("[MP|1 needs you]", html)
        head = html[html.index('class="job-group-head"'):html.index('class="job-group-parts"')]
        self.assertLess(head.index("<button"), head.index("<a "))                 # a button beside the link, not in it
        self.assertIn('aria-expanded="false"', head)
        self.assertIn('class="job-group-parts" id="home-group-mp" hidden', html)
        self.assertIn("[Part 2 · P2|]", html)                                    # a part says which part it is
        self.assertNotIn("Part 4 · P4", html)                                     # archived parts live on the job page, not Home
        self.assertIn('style="--depth:2"', html)                                  # p2a, nested under p2
        css = (Path(__file__).resolve().parents[1] / "orchestrator" / "web" / "static" / "style.css").read_text()
        toggle_rule = css[css.index(".job-group-toggle {"):css.index(".job-group-toggle:hover")]
        self.assertIn("right: var(--space-1);", toggle_rule)
        self.assertNotIn("left: var(--space-1);", toggle_rule)

    def test_a_parts_row_drops_the_planners_tag_after_its_number(self):
        script = HARNESS.replace("const ctx = {", "require(require('path').dirname(process.argv[1]) + '/home-status.js');\nconst ctx = { HomeStatus,")
        body = "const part = row('p', { title: '[Gameplay] Enemy formations', part_of: { id: 'mp', number: 2 } }); return homeGroupHtml(homeGroups([mp], [mp, part])[0], { open: true });"
        out = subprocess.run(["node", "-e", script, str(APP), f"() => {{ {ROWS} {body} }}"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("[Part 2 · Enemy formations|]", json.loads(out.stdout))

    def test_the_part_the_job_builds_itself_has_a_row_beside_the_others(self):
        html = self.run_js("return homeGroupHtml(homeGroups([mp], all)[0], { open: true });")
        self.assertLess(html.index('<div class="job-title">Part 1</div>'), html.index("Part 2"))
        self.assertIn("Part 1 · Core</div><div class=\"job-meta\">Built</div>", self.run_js("return ownPartHtml({ title: 'Core', label: 'Built' });"))
        self.assertIn('<a class="job-table-row" href="#/jobs/mp">', html)
        self.assertNotIn(">Part 1</div>", self.run_js("return homeGroupHtml(homeGroups([solo], all)[0]);"))

    def test_a_standalone_job_is_just_its_row(self):
        html = self.run_js("return homeGroupHtml(homeGroups([solo], all)[0]);")
        self.assertEqual(html, '<a class="job-table-row" href="#/jobs/solo">[SOLO|]</a>')


class HomeGroupWiringTests(unittest.TestCase):
    def test_home_groups_its_lists_and_counts_outcomes(self):
        js = APP.read_text()
        home = js[js.index("pages.home = async"):js.index("function jobHeaderActions")]
        self.assertIn("const filteredGroups = homeGroups(filteredJobs, groupPool);", home)
        self.assertIn("homeGroups(listed(fn), groupPool).length + requestsIn(key).length + planningRunsIn(key).length;  // outcomes, not rows", home)
        self.assertIn("isFinished(j) && !inActiveGroup.has(j.id));  // a finished part shows in its job's group", home)
        self.assertIn('list.querySelectorAll("[hidden]:not(.job-group-parts):not(.home-job-details)")', js)   # Show all doesn't open collapsed groups

    def test_archived_entries_say_which_job_they_belong_to(self):
        import inspect
        from orchestrator.web import server
        source = inspect.getsource(server.archived_jobs)
        self.assertIn('{"parent": parent}', source)
        self.assertIn('item["number"] = numbered.get(item["id"])', source)


if __name__ == "__main__":
    unittest.main()
