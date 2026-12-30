"""A provider that refuses a key: the refusal is recognised even when its CLI exits 0, the card says what the provider said, links to
how to fix it, and a job moves on to its other models."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))

import llm  # noqa: E402
from model_router import ModelRole  # noqa: E402
from orchestrator import project_chat as pc  # noqa: E402

STATIC = ROOT / "orchestrator" / "web" / "static"
ALIBABA = "alibaba-token-plan/glm-5.1"
SAID = "Error: Invalid API-key provided. For details, see: https://www.alibabacloud.com/help/en/model-studio/error-code#apikey-error"


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(pc, "checks_path", lambda: Path(self.tmp.name) / "checks.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        pc._CHECKS_MEMO = None


class SilentRefusalTests(unittest.TestCase):
    def test_a_refusal_printed_with_exit_zero_is_a_failure(self):
        self.assertEqual(llm.silent_refusal(0, "", f"\n> build · glm-5.1\n\n{SAID}\n"), SAID)
        self.assertEqual(llm.silent_refusal(0, SAID, ""), SAID)

    def test_it_is_recognised_as_a_rejected_key(self):
        self.assertEqual(llm.is_unusable_model_error(SAID), (True, True))

    def test_a_real_answer_is_never_taken_for_one(self):
        self.assertEqual(llm.silent_refusal(0, "Here is the plan.\nError: Invalid API-key provided", ""), "")
        self.assertEqual(llm.silent_refusal(0, "ok", SAID), "")

    def test_tool_noise_and_other_exit_codes_are_left_alone(self):
        self.assertEqual(llm.silent_refusal(0, "", "Error: could not read file x.txt"), "")
        self.assertEqual(llm.silent_refusal(1, "", SAID), "")
        self.assertEqual(llm.silent_refusal(0, "", ""), "")


class HelpLinkTests(Isolated):
    def test_the_providers_own_page_is_preferred(self):
        self.assertEqual(pc.help_url_for(ALIBABA, SAID), "https://www.alibabacloud.com/help/en/model-studio/error-code#apikey-error")

    def test_a_trailing_full_stop_is_not_part_of_the_link(self):
        self.assertEqual(pc.help_url_for("openrouter/x", "see https://example.com/keys."), "https://example.com/keys")

    def test_a_known_provider_falls_back_to_its_key_page(self):
        self.assertEqual(pc.help_url_for("openrouter/x/y:free", "401"), "https://openrouter.ai/settings/keys")

    def test_an_unknown_provider_has_none_and_plain_http_is_never_taken(self):
        self.assertEqual(pc.help_url_for("acme/m", "401"), "")
        self.assertEqual(pc.help_url_for("acme/m", "see http://example.com/keys"), "")

    def test_a_rejection_keeps_what_the_provider_said_and_where_to_fix_it(self):
        for model in (ALIBABA, "alibaba-token-plan/glm-5"):
            pc.record_model_failure(model, SAID, key_rejected=True)
        problem = next(p for p in pc.provider_problems() if p["provider"] == "alibaba-token-plan")
        self.assertIn("Invalid API-key provided", problem["detail"])
        self.assertTrue(problem["help_url"].startswith("https://www.alibabacloud.com/"))

    def test_an_older_record_still_gets_the_known_key_page(self):
        for model in ("openrouter/a", "openrouter/b"):
            pc.record_check(model, False, pc.KEY_REJECTED)
        problem = next(p for p in pc.provider_problems() if p["provider"] == "openrouter")
        self.assertEqual(problem["help_url"], "https://openrouter.ai/settings/keys")
        self.assertEqual(problem["detail"], "")

    def test_a_non_rejection_stores_no_link(self):
        pc.record_model_failure("acme/m", "model not found")
        self.assertNotIn("help_url", pc.load_checks()["acme/m"])


class JobsMoveOnTests(Isolated):
    FIRST, SECOND = "openrouter/google/gemma-4-31b-it:free", "opencode/nemotron-3-ultra-free"  # one tool (OpenCode), two providers, each with its own key

    def run_job(self, replies, models=None):
        used = []

        def fake(model, prompt, cwd, timeout, role=None, session_id=None, images=None, **_o):
            used.append(model)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        models = models or [self.FIRST, self.SECOND]
        with patch.object(llm, "get_prioritized_models", return_value=models), \
             patch.object(llm, "model_usable", return_value=True), patch.object(llm, "runnable_here", return_value=True), \
             patch.object(llm, "_auth_fallback_models", return_value=[]), patch.object(llm, "_run_llm_single", side_effect=fake):
            return llm.run_llm(models[0], "REVIEW IT", allowed_models=models, role=ModelRole.REVIEWER), used

    def test_a_refused_key_records_the_reason_and_the_job_uses_its_other_model(self):
        refused = RuntimeError(f"{self.FIRST} failed (code 0):\n{SAID}")
        (text, model, _), used = self.run_job([refused, "Looks fine."])
        self.assertEqual((text, model, used), ("Looks fine.", self.SECOND, [self.FIRST, self.SECOND]))
        check = pc.load_checks()[self.FIRST]
        self.assertEqual(check["reason"], pc.KEY_REJECTED)
        self.assertIn("Invalid API-key provided", check["detail"])
        self.assertTrue(check["help_url"].startswith("https://www.alibabacloud.com/"))


    def test_one_providers_bad_key_does_not_switch_off_the_tools_other_providers(self):
        refused = RuntimeError(f"{self.FIRST} failed (code 0):\n{SAID}")
        (_, model, _), used = self.run_job([refused, "Looks fine."], models=[self.FIRST, self.SECOND])
        self.assertEqual(used, [self.FIRST, self.SECOND])

    def test_the_same_providers_other_models_are_not_asked_with_the_same_key(self):
        refused = RuntimeError(f"{self.FIRST} failed (code 0):\n{SAID}")
        (_, model, _), used = self.run_job([refused, "Looks fine."], models=[self.FIRST, "openrouter/google/gemma-4-26b-a4b-it:free", self.SECOND])
        self.assertEqual(used, [self.FIRST, self.SECOND])


class CardTests(unittest.TestCase):
    SRC = (STATIC / "configuration.js").read_text(encoding="utf-8")

    def test_the_card_says_what_the_provider_said_and_links_to_the_fix(self):
        card = self.SRC[self.SRC.index("its API key was rejected</strong>"):][:2400]
        self.assertIn("data-ai-detail", card)
        self.assertIn("How to fix", card)
        self.assertIn("rel=\"noopener noreferrer\"", card)
        self.assertIn("/^https:\\/\\//.test(x.help_url", card, "only an https page is linked")

    def test_the_card_no_longer_says_a_job_fails(self):
        self.assertNotIn("fails the same way", self.SRC)
        self.assertIn("moves on to its other allowed models", self.SRC)


if __name__ == "__main__":
    unittest.main()
