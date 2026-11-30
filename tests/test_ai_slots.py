"""How many AI calls run at once per subscription (ai_slots)."""
import fcntl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import ai_slots


class SlotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.family = patch.object(ai_slots, "family_of", lambda model: model.split("-")[0])
        self.family.start()

    def tearDown(self):
        self.family.stop()
        self.tmp.cleanup()

    def test_a_subscription_runs_its_limit_at_once_and_a_further_call_waits(self):
        said, waits = [], []
        with ai_slots.slot("claude-opus", self.base), ai_slots.slot("claude-sonnet", self.base):
            self.assertEqual(ai_slots.active(self.base), {"claude": 2})
            clock = iter([0, 1, 2, 3, ai_slots.MAX_WAIT + 10])
            with ai_slots.slot("claude-haiku", self.base, say=said.append, sleep=waits.append, clock=lambda: next(clock)):
                pass
        self.assertIn("2 claude call(s) already running", said[0])
        self.assertIn("going ahead anyway", said[-1])                  # never stalls a job for good
        self.assertEqual(ai_slots.active(self.base), {})               # all released

    def test_free_tiers_get_one_slot_and_local_models_none(self):
        self.assertEqual(ai_slots.limit("opencode", self.base), 1)
        self.assertEqual(ai_slots.limit("claude", self.base), 2)
        with ai_slots.slot("ollama-qwen", self.base), ai_slots.slot("ollama-llama", self.base):
            self.assertEqual(ai_slots.active(self.base), {})             # no slots: admission governs their memory

    def test_calls_running_on_other_computers_take_slots_but_never_the_last(self):
        ai_slots.save_busy({"claude": 1}, self.base)
        self.assertEqual(ai_slots.limit("claude", self.base), 1)
        ai_slots.save_busy({"claude": 5}, self.base)
        self.assertEqual(ai_slots.limit("claude", self.base), 1)
        with patch.object(ai_slots.time, "time", return_value=time.time() + 120):
            self.assertEqual(ai_slots.limit("claude", self.base), 2)     # an old report doesn't count

    def test_a_waiting_call_starts_as_soon_as_a_slot_frees(self):
        order = []
        release = threading.Event()

        def holder(name):
            with ai_slots.slot(name, self.base):
                order.append(f"start {name}")
                release.wait(5)
        threads = [threading.Thread(target=holder, args=(f"claude-{n}",)) for n in range(2)]
        for t in threads:
            t.start()
        while len(order) < 2:
            time.sleep(0.01)
        late = threading.Thread(target=lambda: (ai_slots.slot("claude-late", self.base, sleep=lambda s: time.sleep(0.02)).__enter__(), order.append("start late")))
        late.start()
        time.sleep(0.1)
        self.assertNotIn("start late", order)
        release.set()
        late.join(5)
        self.assertIn("start late", order)


if __name__ == "__main__":
    unittest.main()
