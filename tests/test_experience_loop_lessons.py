import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


class ExperienceLoopLessonsTests(unittest.TestCase):
    def test_record_deduplicates_and_retrieves_relevant_lessons(self):
        from orchestrator import experience_loop

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job1 = {"job_id": "j-1", "plan": {"likely_files": ["src/auth.py"]}}
            e1 = experience_loop.record_failure_lesson(
                root, job1, kind="no_op_loop",
                reason="Repeated edits to src/auth.py left test_login failing",
                files=["src/auth.py"], now_iso="2026-12-09T10:00:00Z",
            )
            self.assertEqual(e1["count"], 1)

            # Recording the same pattern again increments count instead of duplicating.
            e2 = experience_loop.record_failure_lesson(
                root, {"job_id": "j-2"}, kind="no_op_loop",
                reason="Repeated edits to src/auth.py left test_login failing",
                files=["src/auth.py"], now_iso="2026-12-09T11:00:00Z",
            )
            self.assertEqual(e2["count"], 2)

            # Add an unrelated single-occurrence lesson.
            experience_loop.record_failure_lesson(
                root, {"job_id": "j-3"}, kind="scope_runaway",
                reason="Unrelated CSS tweak touched 8 files",
                files=["web/styles.css"], now_iso="2026-12-09T11:05:00Z",
            )

            stored = json.loads((root / ".orchestrator" / "lessons.json").read_text(encoding="utf-8"))
            self.assertEqual(len(stored), 2)

            block = experience_loop.relevant_lessons_block(root, files=["src/auth.py"], query="Fix login token")
            self.assertIn("category=prior_lessons", block)
            self.assertIn("src/auth.py", block)
            self.assertIn("seen 2x", block)
            self.assertNotIn("web/styles.css", block)

    def test_summarize_rework_patterns_and_convergence_metrics(self):
        from orchestrator import experience_loop

        jobs = [
            {"status": "human-needed", "rabbit_hole_kind": "scope_runaway", "last_error": "Stopped rabbit hole"},
            {"status": "human-needed", "rabbit_hole_kind": "scope_runaway", "last_error": "Unable to resolve remaining issues"},
            {"status": "completed", "experience_versions": [{"feedback_type": "undo", "regressed": True}]},
        ]
        metrics = experience_loop.compute_convergence_metrics(jobs)
        causes = {c["kind"]: c["count"] for c in metrics["top_rework_causes"]}
        self.assertEqual(causes["scope_runaway"], 2)
        self.assertEqual(causes["correction_exhausted"], 1)
        self.assertEqual(causes["undo"], 1)


if __name__ == "__main__":
    unittest.main()
