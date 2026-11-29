import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import inventory

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                    29699.
Pages active:                                 265728.
Pages inactive:                               264498.
Pages speculative:                               507.
Pages wired down:                             147252.
"Translation faults":                     4788910611.
Swapins:                                      180194.
Swapouts:                                     324936.
"""

OUTPUTS = {
    ("/usr/sbin/sysctl", "-n", "hw.memsize"): "17179869184\n",
    ("/usr/sbin/sysctl", "-n", "hw.ncpu"): "8\n",
    ("/usr/sbin/sysctl", "-n", "hw.perflevel0.physicalcpu"): "4\n",
    ("/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"): "Apple M1\n",
    ("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"): "2\n",
    ("/usr/sbin/sysctl", "-n", "vm.swapusage"): "total = 3072.00M  used = 1683.06M  free = 1388.94M  (encrypted)\n",
    ("/usr/bin/vm_stat",): VM_STAT,
    ("/usr/bin/pmset", "-g"): " sleep                1\n lowpowermode         1\n",
    ("/usr/bin/pmset", "-g", "therm"): "Note: No thermal warning level has been recorded\n",
    ("/usr/bin/pmset", "-g", "batt"): "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t27%; discharging; 2:10 remaining present: true\n",
    ("/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"): '    | |     "HIDIdleTime" = 615753791000\n',
    ("/bin/ps", "-axo", "comm"): "COMM\n/usr/bin/xcodebuild\n/Applications/Unity/Hub/Editor/6000.0/Unity.app/Contents/MacOS/Unity\n"
                                 "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator\nzsh\n",
}


def runner(outputs):
    def run(argv, **_):
        text = outputs.get(tuple(argv))
        if text is None:
            return subprocess.CompletedProcess(argv, 1, "", "unavailable")
        return subprocess.CompletedProcess(argv, 0, text, "")
    return run


class SnapshotTests(unittest.TestCase):
    def take(self, outputs=OUTPUTS, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            return inventory.snapshot(runner(outputs), now=1000.0, loadavg=lambda: (3.5, 2.75, 2.0),
                                      volumes=[Path(tmp)], **kwargs)

    def test_a_mac_reports_hardware_memory_power_and_activity(self):
        s = self.take()
        self.assertEqual(s["hardware"], {"chip": "M1", "cores": 8, "performance_cores": 4, "memory_bytes": 17179869184})
        self.assertEqual(s["memory"]["pressure"], "warning")
        self.assertEqual(s["memory"]["available_bytes"], (29699 + 264498 + 507) * 16384)
        self.assertEqual(s["memory"]["swap_used_bytes"], int(1683.06 * 1024 ** 2))
        self.assertEqual(s["memory"]["swap_total_bytes"], 3072 * 1024 ** 2)
        self.assertEqual(s["cpu"], {"load_1m": 3.5, "load_5m": 2.75})
        self.assertEqual(s["thermal"], "nominal")
        self.assertEqual(s["power"], {"source": "battery", "battery_percent": 27, "low_power_mode": True})
        self.assertEqual(s["idle_seconds"], 615.8)
        self.assertEqual(s["activity"], {"builds": 1, "simulators": 1, "unity_editors": 1, "ollama": 0})
        self.assertEqual(len(s["disk"]), 1)
        self.assertGreater(s["disk"][0]["total_bytes"], 0)

    def test_swapping_is_a_rate_since_the_previous_snapshot(self):
        previous = {"at": 880.0, "memory": {"swapouts": 324936 - 600}}
        self.assertEqual(self.take(previous=previous)["memory"]["swapouts_per_minute"], 300.0)
        self.assertIsNone(self.take()["memory"]["swapouts_per_minute"])  # no previous snapshot: unknown, not zero

    def test_what_the_system_will_not_say_is_unknown_never_a_guess(self):
        s = self.take(outputs={})
        self.assertEqual(s["memory"]["pressure"], "unknown")
        self.assertIsNone(s["memory"]["available_bytes"])
        self.assertIsNone(s["memory"]["swap_used_bytes"])
        self.assertEqual(s["thermal"], "unknown")
        self.assertEqual(s["power"], {"source": "unknown", "battery_percent": None, "low_power_mode": None})
        self.assertIsNone(s["idle_seconds"])
        self.assertEqual(s["activity"], {name: None for name in inventory.ACTIVITY})
        self.assertEqual(s["hardware"]["chip"], "unknown")

    def test_a_speed_limit_or_thermal_warning_reads_as_throttled(self):
        self.assertEqual(inventory.parse_thermal("CPU_Scheduler_Limit \t= 100\nCPU_Speed_Limit \t= 70\n"), "throttled")
        self.assertEqual(inventory.parse_thermal("Thermal warning level: 2\n"), "throttled")
        self.assertEqual(inventory.parse_thermal("CPU_Speed_Limit \t= 100\n"), "nominal")

    def test_a_mac_on_power_without_a_battery(self):
        self.assertEqual(inventory.parse_battery("Now drawing from 'AC Power'\n"), {"source": "ac", "battery_percent": None})

    def test_one_entry_per_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            a.mkdir(), b.mkdir()
            self.assertEqual(len(inventory._volumes([a, b, Path(tmp) / "missing"])), 1)


PROVIDERS = [
    {"id": "claude", "name": "Claude Code", "cli": "claude", "cost": "subscription"},
    {"id": "gemini", "name": "Gemini CLI", "cli": "gemini", "cost": "pay-per-use"},
    {"id": "opencode", "name": "OpenCode", "cli": "opencode", "cost": "free"},
    {"id": "agy", "name": "Antigravity", "cli": "agy", "cost": "free-limited"},
    {"id": "ollama", "name": "Ollama", "cli": "ollama", "cost": "free"},
]


class AiToolTests(unittest.TestCase):
    def test_each_tool_says_whether_it_can_be_used_and_what_kind_of_capacity_it_is(self):
        ai = inventory.ai_tools(PROVIDERS, installed={"claude", "opencode", "agy", "ollama"},
                                ready={"claude", "agy", "ollama", "gemini"}, holds=[], ollama_installed=[], ollama_loaded=[])
        tools = {t["id"]: (t["kind"], t["installed"], t["signed_in"]) for t in ai["tools"]}
        self.assertEqual(tools, {
            "claude": ("paid", True, True),
            "gemini": ("paid", False, False),  # not installed here, whatever else says it's ready
            "opencode": ("free_capped", True, False),
            "agy": ("free_capped", True, True),
            "ollama": ("local", True, True),
        })

    def test_free_tiers_are_never_treated_as_unlimited(self):
        self.assertEqual(inventory.tool_kind({"id": "pool", "cost": "free"}), "free_capped")

    def test_usage_holds_keep_only_what_placement_needs(self):
        hold = {"family": "claude", "model": "claude-opus", "kind": "usage", "until": 5000.0, "at": 1.0,
                "reason": "out of usage until 5pm"}
        ai = inventory.ai_tools(PROVIDERS, set(), set(), [hold], None, None)
        self.assertEqual(ai["holds"], [{"family": "claude", "kind": "usage", "until": 5000.0, "shared": False}])

    def test_local_models_show_what_is_installed_and_what_is_holding_memory(self):
        ai = inventory.ai_tools(PROVIDERS, {"ollama"}, {"ollama"}, [],
                                [{"tag": "qwen3:8b", "size_bytes": 5_000_000_000}],
                                [{"name": "qwen3:8b", "size": 6_000_000_000, "size_vram": 5_500_000_000}])
        self.assertEqual(ai["local_models"], {"serving": True,
                                              "installed": [{"name": "qwen3:8b", "size_bytes": 5_000_000_000}],
                                              "loaded": [{"name": "qwen3:8b", "memory_bytes": 5_500_000_000}]})
        self.assertFalse(inventory.ai_tools(PROVIDERS, set(), set(), [], None, None)["local_models"]["serving"])


class RefreshTests(unittest.TestCase):
    def test_refresh_keeps_the_snapshot_private_and_uses_it_for_the_next_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "inventory.json"
            first = inventory.refresh(file, run=runner(OUTPUTS), ai=lambda: {"tools": []})
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(file.read_text())["memory"]["swapouts"], 324936)
            self.assertEqual(inventory.load(file)["at"], first["at"])
            self.assertEqual(inventory.load(file)["ai"], {"tools": []})
            file.write_text('{"version": 0}')
            self.assertEqual(inventory.load(file), {})  # an older format is ignored, not misread


if __name__ == "__main__":
    unittest.main()


class SummaryTests(unittest.TestCase):
    def test_the_heartbeat_summary_says_what_is_on_offer_without_paths_ids_or_idle_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = inventory.snapshot(runner(OUTPUTS), now=1000.0, loadavg=lambda: (3.5, 2.75, 2.0), volumes=[Path(tmp)])
        current["ai"] = inventory.ai_tools(PROVIDERS, {"claude", "ollama"}, {"claude", "ollama"}, [],
                                           [{"tag": "qwen3:8b", "size_bytes": 5}], [{"name": "qwen3:8b", "size_vram": 2 * 1024 ** 3}],
                                           {"claude": {"id": "pool_" + "a" * 32, "how": "auto"}})
        s = inventory.summary(current)
        self.assertEqual((s["chip"], s["cores"], s["memory_gb"], s["memory_pressure"]), ("M1", 8, 16.0, "warning"))
        self.assertEqual((s["power"], s["battery"], s["low_power"], s["in_use"]), ("battery", 27, True, False))
        self.assertEqual(s["busy"], {"builds": 1, "simulators": 1, "unity_editors": 1})
        self.assertEqual(s["tools"], [{"id": "claude", "kind": "paid", "signed_in": True, "pool": "auto"},
                                      {"id": "ollama", "kind": "local", "signed_in": True, "pool": "local"}])
        self.assertEqual(s["local_models"], {"installed": 1, "loaded_gb": 2.0})
        text = json.dumps(s)
        for leaked in ("pool_", "qwen3", tmp, "idle_seconds", "615"):
            self.assertNotIn(leaked, text)

    def test_no_snapshot_no_summary(self):
        self.assertIsNone(inventory.summary({}))
