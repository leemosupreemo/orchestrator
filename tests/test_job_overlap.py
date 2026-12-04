"""Overlap checks between jobs on different computers."""
import unittest
class ElsewhereOverlapTests(unittest.TestCase):
    """Jobs on the owner's other computers that change the same files (compute placement milestone 5)."""
    JOB = {"title": "Tune the flora", "status": "planned",
           "plan": {"tasks": [{"likely_files": ["DaocUnity/Assets/Flora.cs", "docs/flora.md"]}]}}

    def entry(self, **changes):
        base = {"job_id": "j-air", "machine": "Mac", "title": "Rework grass density", "status": "executing",
                "tasks": [{"likely_files": ["DaocUnity/Assets/Flora.cs"]}], "record": {}, "active_run": {"step": "build"}}
        return {**base, **changes}

    def test_a_job_on_another_computer_changing_the_same_files_is_found_with_where_and_whether_it_runs(self):
        from orchestrator import job_overlap
        [found] = job_overlap.elsewhere_overlaps("j-pro", self.JOB, [self.entry()])
        self.assertEqual((found["id"], found["computer"], found["running"], found["files"]),
                         ("j-air", "Mac", True, ["DaocUnity/Assets/Flora.cs"]))
        [idle] = job_overlap.elsewhere_overlaps("j-pro", self.JOB, [self.entry(active_run=None)])
        self.assertFalse(idle["running"])

    def test_files_it_already_changed_and_the_plans_own_list_count(self):
        from orchestrator import job_overlap
        entry = self.entry(tasks=[], record={"ai_modified_files": ["docs/flora.md"], "plan_extra": {"likely_files": []}})
        self.assertEqual(job_overlap.elsewhere_overlaps("j-pro", self.JOB, [entry])[0]["files"], ["docs/flora.md"])

    def test_finished_archived_or_moved_jobs_elsewhere_dont_count(self):
        from orchestrator import job_overlap
        for change in ({"status": "completed"}, {"archived": True}, {"moved_to": "Pro"}):
            with self.subTest(change):
                self.assertEqual(job_overlap.elsewhere_overlaps("j-pro", self.JOB, [self.entry(**change)]), [])



class ElsewhereOnThePageTests(unittest.TestCase):
    def test_the_job_page_names_the_other_computer(self):
        import json, shutil, subprocess
        from pathlib import Path
        if not shutil.which("node"):
            self.skipTest("Node.js required")
        app = Path(__file__).resolve().parents[1] / "orchestrator/web/static/app.js"
        script = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {esc: (s) => String(s), attrJSON: (v) => JSON.stringify(v)};
vm.createContext(ctx);
vm.runInContext(src.slice(src.indexOf('function overlapAdviceHtml('), src.indexOf('function meceCoverageHtml(')), ctx);
console.log(JSON.stringify(ctx.overlapAdviceHtml([{id: 'j-air', title: 'Rework grass', files: ['Flora.cs'], count: 1, running: true, computer: 'Mac'}])));
"""
        html = json.loads(subprocess.run(["node", "-e", script, str(app)], capture_output=True, text=True, check=True).stdout)
        self.assertIn('Rework grass</a> on Mac is building and changes the same files', html)


class ServerElsewhereTests(unittest.TestCase):
    def test_shared_jobs_are_read_once_per_fetched_state_and_problems_show_nothing(self):
        from pathlib import Path
        from unittest.mock import patch
        from orchestrator.web import server
        server._shared_jobs_cache.clear()
        job = {"title": "Tune", "status": "planned", "plan": {"tasks": [{"likely_files": ["Flora.cs"]}]}}
        entry = {"job_id": "j-air", "machine": "Mac", "title": "Other", "status": "executing", "tasks": [{"likely_files": ["Flora.cs"]}]}
        with patch("orchestrator.state_ref.fetched", return_value="head-1"), \
             patch("orchestrator.product_sync.computer_name", return_value="Pro"), \
             patch("orchestrator.job_sync.shared_jobs", return_value={"jobs": [entry]}) as shared:
            self.assertEqual(server.elsewhere_overlaps(Path("/p"), "j-pro", job)[0]["computer"], "Mac")
            server.elsewhere_overlaps(Path("/p"), "j-pro", job)
            self.assertEqual(shared.call_count, 1)                       # cached until new shared state arrives
        with patch("orchestrator.state_ref.fetched", side_effect=OSError("no git")):
            self.assertEqual(server.elsewhere_overlaps(Path("/p"), "j-pro", job), [])


if __name__ == "__main__":
    unittest.main()
