import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import inventory, usage_pools

SECRET = bytes(range(32))
OTHER_ACCOUNT_SECRET = bytes(range(1, 33))
ORG = "org-4f1c-not-a-real-id"


def claude(status):
    def run(argv, **_):
        if argv[:3] == ["claude", "auth", "status"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")
        return subprocess.CompletedProcess(argv, 1, "", "")
    return run


SIGNED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "orgId": ORG}


class PoolIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def pool(self, cli, run=claude(SIGNED_IN), secret=SECRET):
        return usage_pools.pools([cli], run, self.home, secret)[cli]

    def write(self, rel, data):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_the_same_subscription_on_two_computers_gets_the_same_pool(self):
        first, second = self.pool("claude"), self.pool("claude")
        self.assertEqual(first["how"], "auto")
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(first["id"].startswith("pool_"))

    def test_different_subscriptions_sign_in_types_and_orchestrator_accounts_are_different_pools(self):
        base = self.pool("claude")["id"]
        other_org = self.pool("claude", claude({**SIGNED_IN, "orgId": "org-other"}))["id"]
        api_console = self.pool("claude", claude({**SIGNED_IN, "authMethod": "console"}))["id"]
        bedrock = self.pool("claude", claude({**SIGNED_IN, "apiProvider": "bedrock"}))["id"]
        other_account = self.pool("claude", secret=OTHER_ACCOUNT_SECRET)["id"]
        self.assertEqual(len({base, other_org, api_console, bedrock, other_account}), 5)

    def test_switching_accounts_moves_the_computer_to_the_new_pool(self):
        before = self.pool("claude")["id"]
        after = self.pool("claude", claude({**SIGNED_IN, "orgId": "org-switched"}))["id"]
        self.assertNotEqual(before, after)
        self.assertEqual(self.pool("claude", claude({"loggedIn": False}))["how"], "unknown")

    def test_codex_with_chatgpt_is_identified_and_an_api_key_is_not(self):
        self.write(".codex/auth.json", {"auth_mode": "chatgpt", "tokens": {"account_id": "acct-1"}})
        self.assertEqual(self.pool("codex")["how"], "auto")
        self.write(".codex/auth.json", {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-not-real"})
        self.assertEqual(self.pool("codex"), {"id": None, "how": "unknown"})

    def test_gemini_and_antigravity_on_one_google_account_are_separate_products(self):
        self.write(".gemini/settings.json", {"security": {"auth": {"selectedType": "oauth-personal"}}})
        self.write(".gemini/google_accounts.json", {"active": "person@example.com"})
        gemini, agy = self.pool("gemini"), self.pool("agy")
        self.assertEqual((gemini["how"], agy["how"]), ("auto", "auto"))
        self.assertNotEqual(gemini["id"], agy["id"])
        self.write(".gemini/settings.json", {"security": {"auth": {"selectedType": "gemini-api-key"}}})
        self.assertEqual(self.pool("gemini")["how"], "unknown")

    def test_unidentifiable_tools_are_unknown_and_local_models_have_no_pool(self):
        self.assertEqual(self.pool("opencode"), {"id": None, "how": "unknown"})
        self.assertEqual(self.pool("ollama"), {"id": None, "how": "local"})

    def test_without_the_account_secret_nothing_is_read_or_guessed(self):
        calls = []
        def run(argv, **_):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "")
        self.assertEqual(usage_pools.pools(["claude"], run, self.home)["claude"], {"id": None, "how": "unknown"})
        self.assertEqual(calls, [])

    def test_the_secret_is_private_and_must_be_256_bits(self):
        usage_pools.store_secret(SECRET, self.home)
        path = usage_pools.secret_path(self.home)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(usage_pools.load_secret(self.home), SECRET)
        with self.assertRaises(ValueError):
            usage_pools.store_secret(b"short", self.home)
        path.write_text("abcd")
        self.assertIsNone(usage_pools.load_secret(self.home))
        self.assertEqual(len(usage_pools.new_secret()), 32)

    def test_the_inventory_carries_pools_but_never_the_account_ids_behind_them(self):
        self.write(".gemini/settings.json", {})
        self.write(".gemini/google_accounts.json", {"active": "person@example.com"})
        providers = [{"id": "claude", "name": "Claude", "cli": "claude", "cost": "subscription"},
                     {"id": "gemini", "name": "Gemini", "cli": "gemini", "cost": "pay-per-use"},
                     {"id": "opencode", "name": "OpenCode", "cli": "opencode", "cost": "free"}]
        pools = usage_pools.pools(["claude", "gemini", "opencode"], claude(SIGNED_IN), self.home, SECRET)
        ai = inventory.ai_tools(providers, {"claude", "gemini"}, {"claude", "gemini"}, [], None, None, pools)
        text = json.dumps(ai)
        for raw in (ORG, "person@example.com", SECRET.hex()):
            self.assertNotIn(raw, text)
        by_cli = {t["cli"]: t for t in ai["tools"]}
        self.assertEqual(by_cli["claude"]["pool"]["how"], "auto")
        self.assertNotIn("pool", by_cli["opencode"])  # not installed or signed in: no pool to report


if __name__ == "__main__":
    unittest.main()
