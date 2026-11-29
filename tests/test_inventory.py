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


class RefreshTests(unittest.TestCase):
    def test_refresh_keeps_the_snapshot_private_and_uses_it_for_the_next_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "inventory.json"
            first = inventory.refresh(file, run=runner(OUTPUTS))
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(file.read_text())["memory"]["swapouts"], 324936)
            self.assertEqual(inventory.load(file)["at"], first["at"])
            file.write_text('{"version": 0}')
            self.assertEqual(inventory.load(file), {})  # an older format is ignored, not misread


if __name__ == "__main__":
    unittest.main()
