"""Work goes to a model that can do it here, on every path that chooses one (orchestrator/capability_checks.py)."""
import contextlib
import io
import json
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "orchestrator" / "scripts"))
import llm
import model_registry
import model_router
from model_registry import ModelCapability, ModelMetadata, ModelTier

from orchestrator import blockers, capability_checks, job_scope, project_setup, task_states

BUILDER, REVIEWER = model_router.ModelRole.BUILDER, model_router.ModelRole.REVIEWER


def model(mid, family, cli, cost, tier=ModelTier.HIGH):
    return ModelMetadata(id=mid, family=family, tier=tier, capabilities=[ModelCapability.CODING], cost_factor=cost, required_clis=[cli])


PAID, FREE, FREE2, TEXT = (model("paid-1", "claude", "claude", 5.0), model("opencode/free-1", "opencode", "opencode", 0.0),
                           model("opencode/free-2", "opencode", "opencode", 0.0), model("local-text", "ollama", "ollama", 0.0))


class Routing(unittest.TestCase):
    models = [PAID, FREE, FREE2, TEXT]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        ids = [m.id for m in self.models]
        by_id = {m.id: m for m in self.models}
        for module in (model_registry, model_router, llm):
            for name, value in (("get_all_models", lambda: list(self.models)), ("get_model", by_id.get), ("model_usable", lambda m: True),
                                ("runnable_here", lambda m: True), ("cli_is_available", lambda cli: True)):
                if hasattr(module, name):
                    self.start(patch.object(module, name, value))
        self.start(patch.object(llm, "LOGS_DIR", self.tmp))
        self.start(patch.object(llm, "_out_of_usage", return_value=None))
        self.start(patch.object(project_setup, "models_ready_here", return_value=ids))
        self.start(patch.object(capability_checks, "default_path", return_value=self.tmp / "checks.json"))
        self.start(patch.object(capability_checks, "setup_of", side_effect=lambda m: self.setup))
        self.start(patch.object(job_scope, "sandbox_tool", return_value="/sandbox"))
        self.start(patch("orchestrator.project_chat.record_model_failure"))
        self.setup = "v1"

    def start(self, patched):
        self.addCleanup(patched.stop)
        return patched.start()

    def run_llm(self, first, answers, **options):
        """(result or the error, the models asked in order, what was printed)."""
        asked = []

        def single(mid, prompt, *a, **k):
            asked.append(mid)
            self.prompt = prompt
            answer = answers.get(mid, '{"ok": true}')
            if isinstance(answer, Exception):
                raise answer
            return answer
        out = io.StringIO()
        with patch.object(llm, "_run_llm_single", side_effect=single), contextlib.redirect_stdout(out):
            try:
                result = llm.run_llm(first, "Do it", cwd=self.tmp, **options)
            except RuntimeError as exc:
                result = exc
        return result, asked, out.getvalue()

    # --- declared

    def test_a_text_only_first_choice_never_gets_building_work(self):
        result, asked, _ = self.run_llm("local-text", {}, role=BUILDER, allowed_models=["local-text", "opencode/free-1"])
        self.assertEqual((asked, result[1]), (["opencode/free-1"], "opencode/free-1"))

    def test_nothing_is_sent_when_no_allowed_model_can_build(self):
        result, asked, _ = self.run_llm("local-text", {}, role=BUILDER, allowed_models=["local-text"])
        self.assertIsInstance(result, capability_checks.NoCapableModel)
        self.assertEqual(asked, [])
        self.assertIn("change files", str(result))
        self.assertIn("local-text can't", str(result))
        self.assertIn("opencode/free-1", str(result))  # what would help

    # --- observed

    def test_a_model_whose_service_refuses_tools_is_asked_once(self):
        refusal = RuntimeError("Error: opencode/free-1 does not support tools")
        order = dict(role=BUILDER, allowed_models=["opencode/free-1", "opencode/free-2"])
        _, asked, _ = self.run_llm("opencode/free-1", {"opencode/free-1": refusal}, **order)
        self.assertEqual(asked, ["opencode/free-1", "opencode/free-2"])
        _, asked, _ = self.run_llm("opencode/free-1", {"opencode/free-1": refusal}, **order)
        self.assertEqual(asked, ["opencode/free-2"])
        rows = [json.loads(line) for line in (self.tmp / "model-attempts.jsonl").read_text().splitlines()]
        self.assertEqual([r["result"] for r in rows if r["kind"] == "attempt"], ["incapable", "response_accepted", "response_accepted"])

    def test_when_every_model_turns_out_unable_the_job_is_told_so(self):
        refusal = RuntimeError("Error: No endpoints found that support tool use.")
        result, asked, _ = self.run_llm("opencode/free-1", {"opencode/free-1": refusal, "opencode/free-2": refusal}, role=BUILDER,
                                        allowed_models=["opencode/free-1", "opencode/free-2"])
        self.assertEqual(len(asked), 2)
        self.assertIsInstance(result, capability_checks.NoCapableModel)

    # --- the person's own list of models, and what one task asks

    def test_a_list_the_person_chose_is_never_left_and_one_filled_in_may_be(self):
        fail = RuntimeError("Error: server exploded")
        for automatic in (True, False):
            self.job(allowed_models=["paid-1"], models_automatic=automatic)
            _, asked, _ = self.run_llm("paid-1", {"paid-1": fail}, role=BUILDER, job_id="job-1", allowed_models=["paid-1"])
            self.assertEqual(len(set(asked)) > 1, automatic)
        with patch.object(llm, "_find_job_file", return_value=None):   # nothing to say what it is: it's a limit
            _, asked, _ = self.run_llm("paid-1", {"paid-1": fail}, role=BUILDER, allowed_models=["paid-1"])
        self.assertEqual(set(asked), {"paid-1"})

    def test_what_a_task_asks_holds_for_every_model_that_stands_in(self):
        capability_checks.note_lacking(FREE, ("vision",), "no images")
        fail = RuntimeError("Error: server exploded")
        self.start(patch.object(llm, "_automatic_models", frozenset(["opencode/free-1", "opencode/free-2"])))
        _, asked, _ = self.run_llm("opencode/free-1", {"opencode/free-2": fail}, role=BUILDER, also_needs=frozenset({"vision"}),
                                   allowed_models=["opencode/free-1", "opencode/free-2"])
        self.assertNotIn("opencode/free-1", asked)
        self.assertEqual(asked[0], "opencode/free-2")

    def test_a_record_says_what_its_work_asks(self):
        from orchestrator import task_profile
        job = {"reference_artifacts": [{"id": "r1", "name": "look.png"}], "plan": {"tasks": [{"title": "A"}, {"title": "B", "references": ["look.png"]}]}}
        self.assertEqual(task_profile.job_needs(job), {"vision"})              # one model does the whole job
        self.assertEqual(task_profile.job_needs({**job, "task_needs": []}), frozenset())   # the record of task A alone

    def test_a_note_ends_when_the_tool_changes_or_a_day_passes(self):
        capability_checks.note_lacking(FREE, ("file_edit",), "refused", now=1000.0)
        self.assertEqual(capability_checks.noted_lacking(FREE, now=1001.0), {"file_edit": "refused"})
        self.assertEqual(capability_checks.noted_lacking(FREE, now=1000.0 + capability_checks.NOTED_FOR), {})
        self.setup = "v2"
        self.assertEqual(capability_checks.noted_lacking(FREE, now=1001.0), {})

    def test_a_passing_problem_is_not_taken_for_a_missing_ability(self):
        for text in ("You've hit your usage limit", "Not logged in", "Error: overloaded", "timed out", "tool call failed: file not found"):
            self.assertEqual(capability_checks.refused(text), (), text)
        self.assertEqual(capability_checks.refused("No endpoints found that support image input"), ("vision",))

    # --- images, permissions

    def test_a_model_opencode_gives_no_images_never_gets_a_screenshot_whatever_our_own_list_says(self):
        shot = self.tmp / "shot.png"
        shot.write_bytes(b"png")
        with patch.object(FREE, "capabilities", [ModelCapability.CODING, ModelCapability.VISION]), \
             patch.object(model_registry, "read_provider_cache", return_value={"opencode_images": {FREE.id: False, FREE2.id: True}}):
            self.assertEqual(capability_checks.lacks(FREE, {"vision"}), {"vision"})
            self.assertEqual(capability_checks.lacks(FREE2, {"vision"}), frozenset())
            self.assertIn("vision", model_registry.abilities(FREE2))
            _, asked, _ = self.run_llm(FREE.id, {}, role=REVIEWER, images=[shot], allowed_models=[FREE.id, FREE2.id])
            self.assertEqual(asked, [FREE2.id])
            _, asked, _ = self.run_llm(FREE.id, {}, role=REVIEWER, allowed_models=[FREE.id, FREE2.id])
            self.assertEqual(asked, [FREE.id], "it still does work without pictures")

    def test_images_go_to_a_model_that_may_see_them(self):
        _, asked, _ = self.run_llm("local-text", {}, role=REVIEWER, images=[Path("/a.png")], allowed_models=["local-text", "opencode/free-1"])
        self.assertEqual(asked, ["opencode/free-1"])

    def test_without_a_sandbox_a_tool_that_cannot_be_held_is_not_chosen(self):
        with patch.object(job_scope, "sandbox_tool", return_value=None):
            _, asked, _ = self.run_llm("opencode/free-1", {}, role=BUILDER, allowed_models=["opencode/free-1", "paid-1"])
            self.assertEqual(asked, ["paid-1"])
            result, asked, _ = self.run_llm("opencode/free-1", {}, role=BUILDER, allowed_models=["opencode/free-1"])
        self.assertEqual(asked, [])
        self.assertIn("bubblewrap", str(result))

    # --- Free AI mode

    def job(self, **fields):
        path = self.tmp / "job-1.json"
        path.write_text(json.dumps({"job_id": "job-1", **fields}))
        self.start(patch.object(llm, "_find_job_file", return_value=path))

    def test_a_free_job_never_reaches_a_paid_model(self):
        self.job(free_only=True)
        fail = RuntimeError("Error: server exploded")
        for options in ({}, {"allowed_models": ["opencode/free-1", "paid-1"]}):  # no list at all, and one that names a paid model
            result, asked, _ = self.run_llm("paid-1", {"opencode/free-1": fail, "opencode/free-2": fail}, role=BUILDER, job_id="job-1", **options)
            self.assertIsInstance(result, RuntimeError)
            self.assertNotIn("paid-1", asked)
            self.assertIn("opencode/free-1", asked)

    def test_a_free_job_with_nothing_capable_says_so_and_suggests_only_free(self):
        self.job(free_only=True)
        result, asked, _ = self.run_llm("local-text", {}, role=BUILDER, job_id="job-1", allowed_models=["local-text", "paid-1"])
        self.assertEqual(asked, [])
        self.assertIn("free AI only", str(result))
        self.assertIn("opencode/free", str(result))
        self.assertNotIn("paid-1", str(result))

    # --- a model without tools is given what it needs

    def test_a_text_only_reviewer_is_given_the_files_it_would_have_opened(self):
        from orchestrator import project_lookup
        self.job()
        found = project_lookup.Found(block="#### a.py\n1: x", evidence=[{"path": "a.py", "lines": "1-1", "sha": "s"}])
        with patch.object(llm, "ROOT", self.tmp), patch.object(project_lookup, "look", return_value=found) as look, \
             patch.object(llm, "_persist_handoff_checkpoint") as kept:
            _, asked, _ = self.run_llm("local-text", {}, role=REVIEWER, raw=True, job_id="job-1", allowed_models=["local-text"])
            self.assertEqual(asked, ["local-text"])
            self.assertIn("FROM THE PROJECT'S FILES", self.prompt)
            self.assertIn("Read a.py lines 1-1", kept.call_args.kwargs["inspected"])  # kept for the next model
            look.reset_mock()
            self.run_llm("opencode/free-1", {}, role=REVIEWER, raw=True, job_id="job-1", allowed_models=["opencode/free-1"])
            look.assert_not_called()  # it can look for itself

    def cloud_is_out_of_usage(self):
        """The free cloud models can read files but have used their allowance until it resets."""
        from orchestrator import project_chat
        here = lambda m: not m.id.startswith("opencode/")  # noqa: E731
        self.start(patch.object(model_router, "runnable_here", here))
        self.start(patch.object(model_router, "model_usable", here))
        hold = {"family": "opencode-zen", "kind": "usage", "until": time.time() + 3600}
        held = lambda mid, *a, **k: hold if mid.startswith("opencode/") else None  # noqa: E731
        self.start(patch.object(project_chat, "out_of_usage", side_effect=held))
        self.start(patch.object(project_chat, "load_checks", return_value={"limit:opencode": hold}))
        self.start(patch.object(llm, "_out_of_usage", side_effect=held))
        return hold

    def test_a_local_model_reviews_when_the_ones_that_can_read_files_are_out_of_usage(self):
        self.job()
        self.cloud_is_out_of_usage()
        _, asked, _ = self.run_llm("opencode/free-1", {}, role=REVIEWER, raw=True, job_id="job-1", allowed_models=["opencode/free-1", "local-text"])
        self.assertEqual(asked, ["local-text"])

    def test_with_only_used_up_models_the_review_waits_for_them(self):
        self.job()
        hold = self.cloud_is_out_of_usage()
        result, asked, _ = self.run_llm("opencode/free-1", {}, role=REVIEWER, job_id="job-1", allowed_models=["opencode/free-1"])
        self.assertEqual(asked, [])
        waiting = blockers.detect(f"The review couldn't run. {result}")
        self.assertEqual(waiting["kind"], "usage_limit")
        self.assertAlmostEqual(waiting["until"], hold["until"], delta=60)

    # --- other computers, other tasks

    def test_a_helper_needs_a_tool_the_job_may_use(self):
        job = {"allowed_models": ["opencode/free-1", "local-text"]}
        tools = lambda *ids: [{"id": i, "signed_in": True} for i in ids]  # noqa: E731
        self.assertEqual(capability_checks.computer_lacks(job, "Air", tools("opencode")), "")
        self.assertIn("is free and can build", capability_checks.computer_lacks(job, "Air", tools("claude", "ollama")))
        self.assertEqual(capability_checks.computer_lacks({}, "Air", tools("claude")), "")
        self.assertIn("Air", capability_checks.computer_lacks({"free_only": True}, "Air", tools("claude")))
        self.assertEqual(capability_checks.computer_lacks(job, "Air", None), "")  # it hasn't said: nothing to judge by

    def test_a_helper_that_saw_its_tool_cannot_do_the_task_is_not_sent_it(self):
        job = {"allowed_models": ["opencode/free-1"]}
        air = [{"id": "opencode", "signed_in": True, "cannot": [], "cannot_free": ["vision"]}]
        self.assertEqual(capability_checks.computer_lacks(job, "Air", air), "")
        self.assertIn("look at images", capability_checks.computer_lacks(job, "Air", air, {"vision"}))
        self.assertIn("Air", capability_checks.computer_lacks(job, "Air", [{**air[0], "cannot_free": ["safe_limits"]}]))

    def test_a_computer_reports_what_its_tools_cannot_do_without_naming_models(self):
        capability_checks.note_lacking(FREE, ("vision",), "no images")
        self.assertEqual(capability_checks.tools_cannot(["opencode"])["opencode"], {"cannot": [], "cannot_free": []})   # the other one still can
        capability_checks.note_lacking(FREE2, ("vision",), "no images")
        self.assertEqual(capability_checks.tools_cannot(["opencode"])["opencode"], {"cannot": ["vision"], "cannot_free": ["vision"]})

    def test_only_the_tasks_nothing_can_do_wait(self):
        capability_checks.note_lacking(FREE, ("vision",), "no images")
        job = {"allowed_models": [FREE.id], "reference_artifacts": [{"id": "r1", "name": "look.png"}],
               "plan": {"tasks": [{"title": "A", "likely_files": ["a.py"]}, {"title": "B", "likely_files": ["b.py"], "references": ["look.png"]},
                                  {"title": "C", "likely_files": ["c.py"]}]}}
        waits = capability_checks.task_blocks(job)
        self.assertEqual([w["tasks"] for w in waits], [[1]])
        self.assertIn("look at images", waits[0]["summary"])
        split = task_states.partition_ready_and_blocked(job, waits)
        self.assertIn(1, split["blocked"])
        self.assertIn(0, split["ready"])
        self.assertIn(2, split["ready"])
        self.assertEqual(capability_checks.task_blocks({**job, "completed_task_indices": [1]}), [])

    # --- what the person is told, and when it carries on

    def test_the_job_is_held_with_the_reason_and_released_when_a_model_can(self):
        result, _, _ = self.run_llm("local-text", {}, role=BUILDER, allowed_models=["local-text"])
        blocker = blockers.detect(f"Traceback...\nRuntimeError: {result}\n")
        self.assertEqual((blocker["kind"], blocker["title"]), ("capability", "No allowed AI model can do this step"))
        self.assertTrue(blocker["detail"].startswith(blockers.NO_CAPABLE_MODEL))
        self.assertIsNone(blockers.is_cleared(blocker, self.tmp))  # it depends on the job
        for able in (False, True):
            with patch("orchestrator.opencode_providers.has_available_route", return_value=able):
                self.assertIs(blockers.is_cleared(blocker, self.tmp, job={"job_id": "j"}), able)

    def test_standing_tells_the_four_apart(self):
        with patch.object(model_registry, "cli_is_available", return_value=False):
            self.assertEqual(capability_checks.standing(PAID, []), capability_checks.NOT_INSTALLED)
        with patch.object(model_registry, "cli_is_available", return_value=True), patch("orchestrator.project_chat.is_model_blocked", return_value=False), \
             patch("orchestrator.project_chat.out_of_usage", return_value=None):
            self.assertEqual(capability_checks.standing(PAID, []), capability_checks.NOT_SIGNED_IN)
            self.assertEqual(capability_checks.standing(PAID, [PAID.id]), capability_checks.OPERATIONAL)
            with patch.object(model_registry, "model_usable", return_value=False):
                self.assertEqual(capability_checks.standing(PAID, [PAID.id]), capability_checks.NOT_OFFERED)


class BuilderReports(unittest.TestCase):
    def test_only_a_refusal_counts_against_the_model(self):
        from orchestrator import builder_check
        self.assertTrue(builder_check.writes_refused("All edits were denied by the permission mode."))
        self.assertFalse(builder_check.writes_refused("It was already done, so no files were changed."))


if __name__ == "__main__":
    unittest.main()
