"""Tests for project design consistency discovery, generation, and precedence."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from orchestrator import design_system


class TestDesignSystem(unittest.TestCase):
    def test_reuses_existing_conventions_doc_without_creating_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir(parents=True)
            existing = docs / "web-ui-conventions.md"
            existing.write_text("# Web UI Conventions\nUse --bg-card and .btn-primary.\n", encoding="utf-8")

            path, text = design_system.ensure_standard(root)
            self.assertEqual(path, "docs/web-ui-conventions.md")
            self.assertIn("--bg-card", text)
            self.assertFalse((root / "docs/design-system.md").exists())

    def test_generates_standard_from_codebase_tokens_and_components(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static = root / "web" / "static"
            static.mkdir(parents=True)
            (static / "style.css").write_text(
                ":root {\n  --bg-surface: #ffffff;\n  --text-primary: #111111;\n  --radius-md: 8px;\n}\n",
                encoding="utf-8",
            )
            (static / "CardView.tsx").write_text("export function CardView() { return null; }\n", encoding="utf-8")

            job = {"title": "Update CardView layout", "summary": "Adjust card spacing"}
            block = design_system.context_block(root, "builder", job=job)

            generated = root / "docs" / "design-system.md"
            self.assertTrue(generated.exists())
            content = generated.read_text(encoding="utf-8")
            self.assertIn("--bg-surface", content)
            self.assertIn("web/static/style.css", content)
            self.assertIn("web/static/CardView.tsx", content)
            self.assertIn("docs/design-system.md", block)
            self.assertIn("Reuse existing components, tokens, and patterns.", block)

    def test_new_project_establishes_starter_standard_on_first_ui_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {"title": "Create initial settings page", "summary": "Build UI settings screen"}
            planner_block = design_system.context_block(root, "planner", job=job)
            self.assertIn("Identify relevant design conventions and reusable components", planner_block)
            self.assertFalse((root / "docs" / "design-system.md").exists())

            builder_block = design_system.context_block(root, "builder", job=job)
            generated = root / "docs" / "design-system.md"
            self.assertTrue(generated.exists())
            content = generated.read_text(encoding="utf-8")
            self.assertIn("New project:", content)
            self.assertIn("Reuse existing components, tokens, and patterns.", builder_block)

    def test_non_ui_job_is_unaffected_and_does_not_create_standard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job = {
                "title": "Fix database retry backoff",
                "summary": (
                    "Exponential backoff in sync worker\n\n"
                    "## Anything left open\n"
                    "Where the request doesn't say (approach, UX details, naming, libraries), pick the most conventional option."
                ),
            }
            block = design_system.context_block(root, "builder", job=job)

            self.assertEqual(block, "")
            self.assertFalse((root / "docs" / "design-system.md").exists())

    def test_design_precedence_modes(self) -> None:
        mode, _ = design_system.design_precedence({"title": "Add filter pill", "vibe": "Match this project"})
        self.assertEqual(mode, "default")

        mode, _ = design_system.design_precedence({"title": "Polish dashboard", "vibe": "Linear-inspired clean"})
        self.assertEqual(mode, "inspiration")

        mode, _ = design_system.design_precedence({"title": "Implement mockup", "files": ["specs/home.png"]})
        self.assertEqual(mode, "explicit")

        mode, _ = design_system.design_precedence({"type": "design", "title": "Profile screen"})
        self.assertEqual(mode, "default")  # asking for a design supplies none

        mode, _ = design_system.design_precedence({"title": "Redesign settings navigation", "files": ["specs/new.png"]})
        self.assertEqual(mode, "redesign")

    def test_precedence_follows_what_the_material_is_for_not_its_file_type(self) -> None:
        def mode(**job):
            return design_system.design_precedence({"title": "Fix the card", **job})[0]

        # A screenshot or a link on its own is not a specification.
        self.assertEqual(mode(files=["shot.png"]), "default")
        self.assertEqual(mode(urls=["https://example.com/issue/4"]), "default")
        self.assertEqual(mode(reference_artifacts=[{"path": "a.png", "role": "problem"}]), "default")
        # Handed over as a design, or asked to be followed.
        self.assertEqual(mode(reference_artifacts=[{"path": "a.png", "role": "design"}]), "explicit")
        self.assertEqual(mode(external_links=[{"provider": "figma"}]), "explicit")
        self.assertEqual(mode(raw_input="VISION: Build it from https://www.figma.com/design/abc"), "explicit")
        self.assertEqual(mode(raw_input="VISION: Match the attached mockup"), "explicit")
        for request in ("Implement the design", "Implement the approved design", "Build this from the design spec"):
            self.assertEqual(mode(raw_input=f"VISION: {request}"), "explicit", request)
        # Words about design tools or the design standard supply nothing.
        for request in ("Implement Figma sign-in", "Follow the design system", "Build a wireframe editor"):
            self.assertEqual(mode(raw_input=f"VISION: {request}"), "default", request)
        # A direction, not a specification.
        self.assertEqual(mode(raw_input="VISION: x\n\nPREFERRED LOOK AND FEEL: calm and editorial"), "inspiration")
        self.assertEqual(mode(raw_input="DESIGN VISION: x\nPREFERRED VIBE: minimalist"), "default")
        self.assertEqual(mode(summary="Inspired by https://www.figma.com/design/abc"), "inspiration")

    def test_ui_detection_reads_the_request_but_not_attached_logs(self) -> None:
        root = Path("/nonexistent")
        self.assertTrue(design_system.is_ui_job(root, {"raw_input": "VISION: Add a profile dropdown"}))
        logs = "VISION: Retry the sync\n\n## Attachments\n\n### Log: a.log\n```\nview form dialog\n```"
        self.assertFalse(design_system.is_ui_job(root, {"raw_input": logs}))
        self.assertFalse(design_system.is_ui_job(root, {"title": "Retry the sync", "urls": ["https://example.com/4"]}))

    def test_ui_work_gets_the_ux_defaults_and_other_work_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for audience in ("planner", "designer", "builder", "reviewer"):
                block = design_system.context_block(root, audience, job={"title": "Add a profile dropdown"})
                self.assertIn(design_system.ux_defaults(), block, audience)
                self.assertIn("then the UX defaults", block)
            self.assertIn("a preference is not a blocker", block)  # the code reviewer
            self.assertEqual(design_system.context_block(root, "planner", job={"title": "Retry the sync"}), "")

    def test_the_starter_standard_does_not_copy_the_universal_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, text = design_system.ensure_standard(Path(tmp), write=False)
            self.assertIn("Project Decisions", text)
            self.assertNotIn("Escape", text)

    def test_parallel_ensure_standard_is_race_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results: list[tuple[str, str]] = []
            lock = threading.Lock()
            barrier = threading.Barrier(6)

            def worker() -> None:
                barrier.wait()
                res = design_system.ensure_standard(root)
                with lock:
                    results.append(res)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(len(results), 6)
            paths = {p for p, _ in results}
            texts = {t for _, t in results}
            self.assertEqual(paths, {"docs/design-system.md"})
            self.assertEqual(len(texts), 1)
            self.assertTrue((root / "docs" / "design-system.md").exists())

    def test_reviewer_detects_ui_change_from_changed_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir(parents=True)
            (root / "docs" / "design-system.md").write_text("# Project Design System\nUse tokens.\n", encoding="utf-8")

            block = design_system.context_block(
                root,
                "reviewer",
                job={"title": "Cleanup"},
                changed_files=["orchestrator/web/static/app.js"],
            )
            self.assertIn("Flag unjustified deviations, duplicated components", block)
            self.assertIn("docs/design-system.md", block)


if __name__ == "__main__":
    unittest.main()
