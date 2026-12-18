"""The compute placement fields of the heartbeat, end to end: real `account.heartbeat` calls through the real control
plane, between two of one owner's computers (milestones 1, 3 and 5)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import account, ai_slots, fleet, usage_pools
from tests import test_control_plane as plane_tests

cp = plane_tests.cp
POOL = "pool_" + "a" * 32
AI = {"tools": [{"cli": "claude", "kind": "paid", "signed_in": True, "installed": True, "pool": {"id": POOL, "how": "auto"}}],
      "holds": []}


def families(cli):
    return {"claude": {"claude"}}.get(cli, set())


class PlacementHeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.plane = cp.ControlPlane(cp.MemoryStore())
        case = plane_tests.PlaneCase("setUp")
        case.plane, case.assertEqual = self.plane, self.assertEqual
        self.machines = {name: dict(zip(("machine_id", "machine_secret"), case.pair(name=name))) for name in ("Pro", "Air")}
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

        def call(path, body=None, machine=None):
            status, reply = self.plane.handle("POST", f"/cp/{path}", {"authorization": f"Machine {machine['machine_id']}:{machine['machine_secret']}"},
                                              body or {}, plane_tests.verify_user)
            if status != 200:
                raise account.AccountError(reply.get("error", "error"), status)
            return reply
        self.patch = patch.object(account, "call", side_effect=call)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def beat(self, name, **fields):
        return account.heartbeat(self.machines[name], f"https://{name.lower()}.example.com", **fields)

    def test_both_computers_get_one_secret_and_a_usage_hold_on_one_reaches_the_other(self):
        pro = self.beat("Pro", pools=usage_pools.report({}, True, families))
        air = self.beat("Air", pools=usage_pools.report({}, True, families))
        self.assertEqual(pro["pools"]["secret"], air["pools"]["secret"])
        held = {**AI, "holds": [{"family": "claude", "kind": "usage", "until": self.plane.now() + 3600}]}
        self.beat("Pro", pools=usage_pools.report(held, False, families))
        reply = self.beat("Air", pools=usage_pools.report(AI, False, families))
        recorded = []
        usage_pools.apply_reply(reply["pools"], AI, self.home, families, lambda *a: recorded.append(a))
        self.assertEqual([(family, name) for family, _, name in recorded], [("claude", "Pro")])

    def test_calls_running_on_one_take_a_slot_on_the_other(self):
        self.beat("Pro", pools=usage_pools.report(AI, False, families, active={"claude": 1}))
        reply = self.beat("Air", pools=usage_pools.report(AI, False, families, active={}))
        busy = usage_pools.busy_by_family(reply["pools"], AI, families)
        self.assertEqual(busy, {"claude": 1})
        ai_slots.save_busy(busy, self.home)
        self.assertEqual(ai_slots.limit("claude", self.home), 1)

    def test_what_each_computer_offers_its_role_and_the_fleet_reach_the_other(self):
        summary = {"at": self.plane.now(), "chip": "M3", "cores": 8, "memory_gb": 16.0, "memory_pressure": "normal",
                   "tools": [{"id": "claude", "kind": "paid", "signed_in": True, "pool": "auto"}], "local_models": {"installed": 0}}
        self.beat("Air", inventory=summary)
        status, _ = self.plane.handle("POST", "/cp/machines/role", {"authorization": "Bearer alice-token"},
                                      {"machine_id": self.machines["Air"]["machine_id"], "role": "dedicated"}, plane_tests.verify_user)
        self.assertEqual(status, 200)
        self.assertEqual(self.beat("Air")["role"], "dedicated")
        reply = self.beat("Pro", fleet=True)
        fleet.save(reply["fleet"], file=self.home / "fleet.json")
        [air] = fleet.load(self.home / "fleet.json")["computers"]
        self.assertEqual((air["name"], air["online"], air["inventory"]["chip"]), ("Air", True, "M3"))
        stored = json.dumps(self.plane.store.data)
        for private in ("claude auth", "orgId", "@example.com/"):
            self.assertNotIn(private, stored)

    def test_a_computer_that_sends_none_of_this_is_unaffected(self):
        reply = self.beat("Pro")
        self.assertNotIn("pools", reply)
        self.assertNotIn("fleet", reply)
        self.assertEqual(reply["role"], "personal")


if __name__ == "__main__":
    unittest.main()


class ComputeHeartbeatTests(unittest.TestCase):
    """compute_heartbeat: the heartbeat's placement fields out, and what a reply changes here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict("os.environ", {"ORCHESTRATOR_USER_STATE_DIR": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_outgoing_reports_pools_the_offer_and_whether_the_fleet_is_due(self):
        import time
        from orchestrator import compute_heartbeat, inventory
        fresh = {"at": time.time(), "hardware": {"cores": 10},
                 "ai": {**AI, "tools": [{**t, "id": "claude-code"} for t in AI["tools"]]}}  # as inventory.gather_ai writes it
        with patch.object(inventory, "load", return_value=fresh), patch.object(usage_pools, "load_secret", return_value=b"x" * 32), \
             patch.object(usage_pools, "families_of", side_effect=families), patch.object(inventory, "refresh") as refresh:
            out = compute_heartbeat.outgoing()
        self.assertEqual(out["pools"]["ids"], [POOL])
        self.assertEqual(out["inventory"]["cores"], 10)
        self.assertTrue(out["fleet"])                       # nothing saved yet
        refresh.assert_not_called()                          # the inventory is fresh

    def test_outgoing_never_fails_a_heartbeat(self):
        from orchestrator import compute_heartbeat, inventory
        with patch.object(inventory, "load", side_effect=OSError("gone")):
            self.assertEqual(compute_heartbeat.outgoing(), {"pools": None, "inventory": None, "fleet": False})

    def test_incoming_keeps_the_fleet_the_role_and_shared_holds(self):
        from orchestrator import admission, compute_heartbeat, inventory
        reply = {"fleet": [{"id": "m2", "name": "Air", "online": True, "inventory": {"cores": 8}}], "role": "dedicated",
                 "pools": {"holds": {POOL: {"until": 9e9, "name": "Air"}}, "busy": {POOL: 2}}}
        with patch.object(inventory, "load", return_value={"ai": AI}), patch.object(usage_pools, "families_of", side_effect=families), \
             patch.object(usage_pools, "save_manual", return_value=False), \
             patch("orchestrator.project_chat.record_shared_hold") as hold:
            held = compute_heartbeat.incoming(reply)
        self.assertEqual(held, ["claude"])
        hold.assert_called_once()
        self.assertEqual(fleet.load()["computers"][0]["name"], "Air")
        self.assertEqual(admission.role(), "dedicated")
        self.assertEqual(ai_slots.busy_elsewhere("claude"), 2)
        self.assertEqual(compute_heartbeat.incoming("not a reply"), [])
