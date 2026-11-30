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

    def test_gemini_is_identified_by_its_google_sign_in_but_antigravity_is_not_guessed_from_it(self):
        self.write(".gemini/settings.json", {"security": {"auth": {"selectedType": "oauth-personal"}}})
        self.write(".gemini/google_accounts.json", {"active": "person@example.com"})
        self.assertEqual(self.pool("gemini")["how"], "auto")
        self.assertEqual(self.pool("agy"), {"id": None, "how": "unknown"})  # its own sign-in may be another account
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


class SharingTests(unittest.TestCase):
    POOL = "pool_" + "c" * 32
    AI = {"tools": [{"cli": "claude", "pool": {"id": POOL, "how": "auto"}},
                    {"cli": "opencode", "pool": {"id": None, "how": "unknown"}}],
          "holds": []}

    @staticmethod
    def families(cli):
        return {"claude": {"claude"}, "codex": {"openai"}}.get(cli, set())

    def test_the_report_carries_pool_ids_and_only_this_computers_own_usage_holds(self):
        ai = {**self.AI, "holds": [
            {"family": "claude", "kind": "usage", "until": 900.0},
            {"family": "claude", "kind": "rate", "until": 950.0},           # a passing rate limit stays local
            {"family": "claude", "kind": "usage", "until": 990.0, "shared": True},  # came from elsewhere: not echoed
            {"family": "openai", "kind": "usage", "until": 800.0},          # no pool for it here
        ]}
        self.assertEqual(usage_pools.report(ai, True, self.families),
                         {"ids": [self.POOL], "holds": {self.POOL: 900.0}, "want_secret": True, "active": {}})

    def test_a_shared_hold_holds_every_family_of_the_matching_tool(self):
        recorded = []
        with tempfile.TemporaryDirectory() as tmp:
            held = usage_pools.apply_reply({"holds": {self.POOL: {"until": 5000.0, "name": "Pro"},
                                                      "pool_" + "d" * 32: {"until": 5000.0}}},
                                           self.AI, Path(tmp), self.families, lambda *a: recorded.append(a))
        self.assertEqual(held, ["claude"])
        self.assertEqual(recorded, [("claude", 5000.0, "Pro")])

    def test_the_secret_arrives_once_and_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            usage_pools.apply_reply({"secret": SECRET.hex()}, {}, home, self.families, lambda *a: None)
            self.assertEqual(usage_pools.load_secret(home), SECRET)
            usage_pools.apply_reply({"secret": OTHER_ACCOUNT_SECRET.hex()}, {}, home, self.families, lambda *a: None)
            self.assertEqual(usage_pools.load_secret(home), SECRET)


class SharedHoldTests(unittest.TestCase):
    def test_a_shared_hold_keeps_a_longer_local_one_and_is_marked_shared(self):
        from unittest.mock import patch
        from orchestrator import project_chat
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(project_chat, "checks_path", lambda: Path(tmp) / "model_checks.json"):
            hold = project_chat.record_shared_hold("claude", 5000.0, "Pro", now=1000.0)
            self.assertTrue(hold["shared"])
            self.assertIn("Pro", hold["reason"])
            self.assertEqual(project_chat.usage_holds(now=1000.0)[0]["until"], 5000.0)
            self.assertEqual(project_chat.record_shared_hold("claude", 3000.0, "Air", now=1000.0)["until"], 5000.0)
            self.assertIsNone(project_chat.record_shared_hold("claude", 500.0, "Air", now=1000.0))


class ManualGroupTests(unittest.TestCase):
    GROUP = "pool_" + "e" * 32

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_tool_grouped_by_hand_uses_the_groups_pool(self):
        self.assertTrue(usage_pools.save_manual({"manual": {"agy": self.GROUP}}, self.home))
        found = usage_pools.pools(["agy", "opencode"], claude(SIGNED_IN), self.home, SECRET)
        self.assertEqual(found["agy"], {"id": self.GROUP, "how": "manual"})
        self.assertEqual(found["opencode"], {"id": None, "how": "unknown"})
        self.assertEqual(usage_pools.manual_path(self.home).stat().st_mode & 0o777, 0o600)

    def test_a_detected_subscription_wins_over_a_hand_made_group(self):
        usage_pools.save_manual({"manual": {"claude": self.GROUP}}, self.home)
        self.assertEqual(usage_pools.pools(["claude"], claude(SIGNED_IN), self.home, SECRET)["claude"]["how"], "auto")

    def test_an_empty_reply_clears_the_groups_and_only_changes_count(self):
        usage_pools.save_manual({"manual": {"agy": self.GROUP}}, self.home)
        self.assertFalse(usage_pools.save_manual({"manual": {"agy": self.GROUP}}, self.home))  # unchanged
        self.assertFalse(usage_pools.save_manual({"holds": {}}, self.home))                    # no word on groups
        self.assertEqual(usage_pools.load_manual(self.home), {"agy": self.GROUP})
        self.assertTrue(usage_pools.save_manual({"manual": {}}, self.home))
        self.assertEqual(usage_pools.load_manual(self.home), {})

    def test_malformed_groups_are_ignored(self):
        usage_pools.save_manual({"manual": {"agy": "not-a-pool", "../x": self.GROUP, "pool": self.GROUP}}, self.home)
        self.assertEqual(usage_pools.load_manual(self.home), {"pool": self.GROUP})

    def test_a_hand_made_group_is_reported_so_holds_are_shared(self):
        ai = {"tools": [{"cli": "agy", "pool": {"id": self.GROUP, "how": "manual"}}],
              "holds": [{"family": "gemini", "kind": "usage", "until": 700.0}]}
        report = usage_pools.report(ai, False, lambda cli: {"gemini"} if cli == "agy" else set())
        self.assertEqual(report, {"ids": [self.GROUP], "holds": {self.GROUP: 700.0}, "want_secret": False, "active": {}})



class SharedActivityTests(unittest.TestCase):
    POOL = "pool_" + "f" * 32
    AI = {"tools": [{"cli": "claude", "pool": {"id": POOL, "how": "auto"}}], "holds": []}

    @staticmethod
    def families(cli):
        return {"claude": {"claude"}}.get(cli, set())

    def test_calls_running_here_are_reported_per_pool(self):
        report = usage_pools.report(self.AI, False, self.families, active={"claude": 2, "openai": 1})
        self.assertEqual(report["active"], {self.POOL: 2})

    def test_calls_running_elsewhere_become_counts_per_family(self):
        self.assertEqual(usage_pools.busy_by_family({"busy": {self.POOL: 1, "pool_" + "0" * 32: 5}}, self.AI, self.families),
                         {"claude": 1})
        self.assertEqual(usage_pools.busy_by_family({}, self.AI, self.families), {})
