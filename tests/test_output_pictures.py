"""Pictures a job's checks save in its output folder show on the job page (a project check such as a before/after capture)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))
sys.path.insert(0, str(PACKAGE_ROOT / "orchestrator" / "scripts"))

from orchestrator.web import server as ui  # noqa: E402

APP = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"


class OutputPicturesTests(unittest.TestCase):
    def test_the_job_lists_its_pictures_and_the_server_serves_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / ".orchestrator" / "jobs"
            jobs.mkdir(parents=True)
            (jobs / "job-1.json").write_text(json.dumps({"job_id": "job-1", "title": "Greener grass", "status": "review-needed"}))
            shots = root / ".orchestrator" / "output" / "job-1" / "vegetation" / "20261127-120000" / "after"
            shots.mkdir(parents=True)
            (shots / "meadow.png").write_bytes(b"\x89PNG")
            (shots.parent / "report.md").write_text("Nothing got worse.")
            outputs = {o["path"]: o for o in ui.job_detail(root, "job-1")["outputs"]}
            picture = outputs["output/job-1/vegetation/20261127-120000/after/meadow.png"]
            self.assertEqual(picture["image"], ".orchestrator/output/job-1/vegetation/20261127-120000/after/meadow.png")
            self.assertNotIn("image", outputs["output/job-1/vegetation/20261127-120000/report.md"])
            self.assertEqual(ui.job_image(root, picture["image"]), (shots / "meadow.png").resolve())

            # Screenshots saved in per-task output folders (<job_id>_task_N) from earlier runs are also discovered
            task_shots = root / ".orchestrator" / "output" / "job-1_task_2" / "vegetation" / "20261127-205816" / "after"
            task_shots.mkdir(parents=True)
            (task_shots / "grassland.png").write_bytes(b"\x89PNG")
            task_outputs = {o["path"]: o for o in ui.job_detail(root, "job-1")["outputs"]}
            task_pic = task_outputs["output/job-1_task_2/vegetation/20261127-205816/after/grassland.png"]
            self.assertEqual(task_pic["image"], ".orchestrator/output/job-1_task_2/vegetation/20261127-205816/after/grassland.png")
            self.assertEqual(ui.job_image(root, task_pic["image"]), (task_shots / "grassland.png").resolve())

    def test_the_page_shows_the_newest_set_with_before_beside_after(self):
        script = r"""
const fs = require('fs'), assert = require('assert');
const code = fs.readFileSync(process.argv[1], 'utf8');
const start = code.indexOf('function outputPicturesCard(');
eval(code.slice(start, code.indexOf('\n}', start) + 2));
globalThis.esc = (s) => String(s);
const o = (p) => ({path: 'output/job-1/' + p, image: '.orchestrator/output/job-1/' + p});
const html = outputPicturesCard([  // newest first, as the server lists them
  o('vegetation/2/after/meadow.png'), o('vegetation/2/before/meadow.png'), o('vegetation/2/after/grassland.png'),
  o('vegetation/2/before/grassland.png'), o('vegetation/1/after/grassland.png'), {path: 'output/job-1/test.log'}]);
const titles = [...html.matchAll(/<figcaption>([^<]+)</g)].map((m) => m[1]);
assert.deepStrictEqual(titles, ['Before · grassland', 'After · grassland', 'Before · meadow', 'After · meadow']);
assert(!html.includes('vegetation/1/'), 'an older run is not shown');
assert(html.includes('data-auth-src="job-image?path='));
assert(html.includes('class="img-expand-badge"'));
assert(html.includes('#i-expand'));
assert.strictEqual(outputPicturesCard([{path: 'output/job-1/test.log'}]), '');
"""
        result = subprocess.run(["node", "-e", script, str(APP)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        app_src = APP.read_text()
        self.assertIn("${outputPicturesCard(outputs)}", app_src)
        job_page = app_src[app_src.index("pages.job = async"):app_src.index("pages.activity = async")]
        self.assertLess(job_page.index('id="job-hero"'), job_page.index("${outputPicturesCard(outputs)}"))
        self.assertLess(job_page.index("${outputPicturesCard(outputs)}"), job_page.index("${jobRunsCard("))

    def test_pictures_load_together_with_a_spinner_and_are_downloaded_once(self):
        script = r"""
const fs = require('fs'), assert = require('assert');
const code = fs.readFileSync(process.argv[1], 'utf8');
const start = code.indexOf('async function hydrateAuthImages');
const end = code.indexOf('\n}', code.indexOf('function imagePlaceholder')) + 2;
const asked = [], answers = [], marks = [];
globalThis.getBackendUrl = () => ''; globalThis.getToken = () => 't';
globalThis.fetch = (url) => { asked.push(url); return new Promise((resolve) => answers.push(resolve)); };
globalThis.URL = { createObjectURL: (b) => 'blob:' + b, revokeObjectURL: () => {} };
globalThis.document = { createElement: () => { const m = { setAttribute() {}, removeAttribute() {}, remove() { m.gone = true; } }; marks.push(m); return m; } };
const image = (src) => { const classes = new Set();
  return { dataset: { authSrc: src }, src: '', classes, after() {},
    parentElement: { classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c) } } }; };
const page = (...imgs) => ({ querySelectorAll: () => imgs });
const ok = (body) => ({ ok: true, blob: async () => body });
eval(code.slice(start, end) + `
(async () => {
  const a = image('job-image?path=a&v=1'), b = image('job-image?path=b&v=1');
  const first = hydrateAuthImages(page(a, b));
  assert.strictEqual(asked.length, 2, 'both are asked for at once');
  assert(a.classes.has('img-loading') && marks[0].className.includes('spinner'));
  answers[0](ok('A')); answers[1]({ ok: false, status: 404 });
  await first;
  assert.strictEqual(a.src, 'blob:A');
  assert(marks[0].gone && !a.classes.has('img-loading'));
  assert(b.classes.has('img-failed') && marks[1].textContent.includes('HTTP 404'));
  const again = image('job-image?path=a&v=1'), retried = image('job-image?path=b&v=1');
  const second = hydrateAuthImages(page(again, retried));
  assert.strictEqual(again.src, 'blob:A', 'a redraw shows it at once');
  assert.strictEqual(marks.length, 3, 'with no spinner for it');
  assert.strictEqual(asked.length, 3, 'only the failed one is asked for again');
  answers[2](ok('B')); await second;
  assert.strictEqual(retried.src, 'blob:B');
  const changed = image('job-image?path=a&v=2'); hydrateAuthImages(page(changed));
  assert.strictEqual(asked.length, 4, 'a changed picture is downloaded again');
  console.log('done');
})();`);
"""
        result = subprocess.run(["node", "-e", script, str(APP)], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("done", result.stdout)

    def test_project_checks_are_told_where_the_jobs_output_goes(self):
        import run_build_and_tests as rbt
        with tempfile.TemporaryDirectory() as tmp, patch.object(rbt, "OUTPUT_DIR", Path(tmp)), \
             patch.object(rbt, "run_main_build_and_tests", return_value=(False, False)), \
             patch.dict(os.environ, {}, clear=False):
            rbt.run_build_and_tests({"job_id": "job-1"}, Path(tmp) / "summary.md")
            self.assertEqual(os.environ[rbt.OUTPUT_DIR_ENV], str((Path(tmp) / "job-1").resolve()))
            rbt.run_build_and_tests({"job_id": "job-1_task_2", "task_of": "job-1"}, Path(tmp) / "summary.md")
            self.assertEqual(os.environ[rbt.OUTPUT_DIR_ENV], str((Path(tmp) / "job-1").resolve()))  # a task's pictures are its job's

    def test_a_tasks_view_knows_its_job(self):
        source = (PACKAGE_ROOT / "orchestrator" / "scripts" / "worker_run.py").read_text()
        self.assertIn("task_job['task_of'] = job['job_id']", source)
        self.assertIn('t_job["task_of"] = job["job_id"]', source)


if __name__ == "__main__":
    unittest.main()
