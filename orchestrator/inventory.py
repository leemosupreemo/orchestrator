"""What this computer can offer right now: the machine half of the compute-placement inventory
(docs/superpowers/specs/2026-11-29-compute-placement-design.md, "Inventory").

Only reads the system; never changes a setting. Every reading is optional: a value macOS won't give (or a computer that
isn't a Mac) is None or "unknown", never a guess, so placement treats it as unknown rather than as fine.

- Memory: the kernel's own pressure level and available (free + inactive + speculative) memory, not a raw free figure,
  plus swap in use and how fast pages are being swapped out since the last snapshot.
- CPU: 1- and 5-minute load against the core count (sustained load is what slows a build).
- Thermal: whether the system has recorded a thermal or CPU speed limit.
- Power and use: on power or battery, battery level, Low Power Mode, and how long the person has been idle.
- Disk: free and total space on each volume work would use (the home folder and temporary files).
- Activity: builds, simulators, Unity editors and Ollama running, since they compete with new work.
- AI tools: each provider's tool, whether it's installed and signed in, what kind of capacity it is (paid, free with a
  cap, local), the usage holds in force, and the local models Ollama has installed and loaded (they take memory).
  Each signed-in tool carries its usage pool (usage_pools): an opaque id shared by computers on the same subscription.

`snapshot` is pure over a runner and the previous snapshot (for rates), so it is easy to test; `refresh` writes it to
`~/.orchestrator/inventory.json`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

Runner = Callable[..., subprocess.CompletedProcess]
VERSION = 1
PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}  # kern.memorystatus_vm_pressure_level
# Processes that compete with new work, by what `ps -axo comm` shows.
ACTIVITY = {
    "builds": re.compile(r"(^|/)(xcodebuild|swift-build|dotnet|gradle|cargo|msbuild)$"),
    "simulators": re.compile(r"Simulator\.app/Contents/MacOS/Simulator$"),
    "unity_editors": re.compile(r"Unity\.app/Contents/MacOS/Unity$"),
    "ollama": re.compile(r"(^|/)ollama$"),
}


def path() -> Path:
    """`inventory.json` in the per-user state folder (~/.orchestrator, or ORCHESTRATOR_USER_STATE_DIR), like the other
    compute placement state, so a helper started with its own state folder reads its own snapshot."""
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "inventory.json"


def _out(run: Runner, argv: list[str]) -> str | None:
    try:
        done = run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _sysctl(run: Runner, name: str) -> str | None:
    text = _out(run, ["/usr/sbin/sysctl", "-n", name])
    return text.strip() if text and text.strip() else None


def _int(text: str | None) -> int | None:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _size(text: str) -> int | None:
    """"1683.06M" -> bytes."""
    match = re.fullmatch(r"([\d.]+)([KMGT]?)", text.strip())
    if not match:
        return None
    return int(float(match.group(1)) * 1024 ** "_KMGT".index(match.group(2) or "_"))


def parse_vm_stat(text: str) -> dict[str, int]:
    """Page counts by name, plus "page_size"."""
    pages: dict[str, int] = {"page_size": 4096}
    if found := re.search(r"page size of (\d+) bytes", text):
        pages["page_size"] = int(found.group(1))
    for line in text.splitlines():
        if found := re.match(r'^"?([^":]+)"?:\s+(\d+)\.?$', line.strip()):
            pages[found.group(1).strip()] = int(found.group(2))
    return pages


def parse_swap(text: str | None) -> tuple[int | None, int | None]:
    """`sysctl vm.swapusage` -> (used, total) bytes."""
    if not text:
        return None, None
    found = {key: _size(value) for key, value in re.findall(r"(total|used) = ([\d.]+[KMGT]?)", text)}
    return found.get("used"), found.get("total")


def parse_battery(text: str | None) -> dict[str, Any]:
    """`pmset -g batt` -> source ("ac", "battery" or "unknown") and battery percent (None without a battery)."""
    if not text:
        return {"source": "unknown", "battery_percent": None}
    source = "ac" if "'AC Power'" in text else "battery" if "'Battery Power'" in text else "unknown"
    found = re.search(r"(\d+)%", text)
    return {"source": source, "battery_percent": int(found.group(1)) if found else None}


def parse_thermal(text: str | None) -> str:
    """`pmset -g therm` -> "nominal", "throttled" or "unknown"."""
    if not text:
        return "unknown"
    limits = [int(v) for v in re.findall(r"(?:CPU_Speed_Limit|CPU_Scheduler_Limit)\s*=\s*(\d+)", text)]
    if any(v < 100 for v in limits) or re.search(r"thermal warning level\s*[:=]\s*[1-9]", text, re.I):
        return "throttled"
    return "nominal"


def parse_low_power(text: str | None) -> bool | None:
    found = re.search(r"^\s*lowpowermode\s+(\d+)", text or "", re.MULTILINE)
    return bool(int(found.group(1))) if found else None


def parse_idle_seconds(text: str | None) -> float | None:
    found = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', text or "")
    return round(int(found.group(1)) / 1e9, 1) if found else None


def parse_activity(text: str | None) -> dict[str, int | None]:
    if text is None:
        return {name: None for name in ACTIVITY}
    commands = [line.strip() for line in text.splitlines()[1:] if line.strip()]
    return {name: sum(1 for c in commands if pattern.search(c)) for name, pattern in ACTIVITY.items()}


def _volumes(paths: list[Path]) -> list[dict[str, Any]]:
    seen: set[int] = set()
    volumes = []
    for candidate in paths:
        try:
            device = os.stat(candidate).st_dev
            usage = shutil.disk_usage(candidate)
        except OSError:
            continue
        if device in seen:
            continue
        seen.add(device)
        volumes.append({"path": str(candidate), "free_bytes": usage.free, "total_bytes": usage.total})
    return volumes


def snapshot(run: Runner = subprocess.run, *, now: float | None = None, previous: dict[str, Any] | None = None,
             loadavg: Callable[[], tuple[float, float, float]] = os.getloadavg,
             volumes: list[Path] | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    total = _int(_sysctl(run, "hw.memsize"))
    pages = parse_vm_stat(_out(run, ["/usr/bin/vm_stat"]) or "")
    has_pages = "Pages free" in pages
    available = (sum(pages.get(k, 0) for k in ("Pages free", "Pages inactive", "Pages speculative")) * pages["page_size"]
                 if has_pages else None)
    swap_used, swap_total = parse_swap(_sysctl(run, "vm.swapusage"))
    swapouts = pages.get("Swapouts")
    rate = None
    before = (previous or {}).get("memory") or {}
    if swapouts is not None and isinstance(before.get("swapouts"), int) and now > (previous or {}).get("at", now):
        rate = round(max(0, swapouts - before["swapouts"]) / ((now - previous["at"]) / 60), 1)
    try:
        load_1m, load_5m, _ = loadavg()
    except OSError:
        load_1m = load_5m = None
    pmset = _out(run, ["/usr/bin/pmset", "-g"])
    return {
        "version": VERSION,
        "at": now,
        "hardware": {
            "chip": (_sysctl(run, "machdep.cpu.brand_string") or "unknown").removeprefix("Apple ").strip(),
            "cores": _int(_sysctl(run, "hw.ncpu")),
            "performance_cores": _int(_sysctl(run, "hw.perflevel0.physicalcpu")),
            "memory_bytes": total,
        },
        "memory": {
            "pressure": PRESSURE_LEVELS.get(_int(_sysctl(run, "kern.memorystatus_vm_pressure_level")) or 0, "unknown"),
            "available_bytes": available,
            "swap_used_bytes": swap_used,
            "swap_total_bytes": swap_total,
            "swapouts": swapouts,
            "swapouts_per_minute": rate,
        },
        "cpu": {"load_1m": None if load_1m is None else round(load_1m, 2),
                "load_5m": None if load_5m is None else round(load_5m, 2)},
        "thermal": parse_thermal(_out(run, ["/usr/bin/pmset", "-g", "therm"])),
        "power": {**parse_battery(_out(run, ["/usr/bin/pmset", "-g", "batt"])), "low_power_mode": parse_low_power(pmset)},
        "idle_seconds": parse_idle_seconds(_out(run, ["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4"])),
        "disk": _volumes(volumes if volumes is not None else [Path.home(), Path(tempfile.gettempdir())]),
        "activity": parse_activity(_out(run, ["/bin/ps", "-axo", "comm"])),
    }


def tool_kind(provider: dict[str, str]) -> str:
    """"local" (runs on this computer), "paid" (a subscription or pay-per-use account) or "free_capped": free tiers are
    treated as having a cap even when it isn't published, so they are never taken as unlimited."""
    if provider.get("id") == "ollama":
        return "local"
    return "paid" if provider.get("cost") in ("subscription", "pay-per-use") else "free_capped"


def ai_tools(providers: list[dict[str, str]], installed: set[str], ready: set[str], holds: list[dict[str, Any]],
             ollama_installed: list[dict[str, Any]] | None, ollama_loaded: list[dict[str, Any]] | None,
             pools: dict[str, dict[str, Any]] | None = None, cannot: dict[str, dict[str, list[str]]] | None = None) -> dict[str, Any]:
    """The AI half of the inventory, pure over what was found. `ready` holds the CLIs signed in (or with a saved key);
    Ollama lists are None when its server isn't answering."""
    tools = [{"id": p["id"], "name": p["name"], "cli": p["cli"], "kind": tool_kind(p),
              "installed": p["cli"] in installed, "signed_in": p["cli"] in installed and p["cli"] in ready}
             for p in providers]
    for tool in tools:
        if tool["signed_in"]:
            tool["pool"] = (pools or {}).get(tool["cli"]) or {"id": None, "how": "local" if tool["kind"] == "local" else "unknown"}
            tool.update((cannot or {}).get(tool["cli"]) or {})
    return {
        "tools": tools,
        "holds": [{"family": h.get("family"), "kind": h.get("kind"), "until": h.get("until"), "shared": bool(h.get("shared"))}
                  for h in holds],
        "local_models": {
            "serving": ollama_installed is not None,
            "installed": [{"name": m.get("tag"), "size_bytes": m.get("size_bytes")} for m in ollama_installed or []],
            "loaded": [{"name": m.get("name"), "memory_bytes": m.get("size_vram") or m.get("size")}
                       for m in ollama_loaded or []],
        },
    }


def _ollama(endpoint: str) -> list[dict[str, Any]] | None:
    import urllib.error
    import urllib.request
    from orchestrator.ollama_models import _normalize_host
    try:
        with urllib.request.urlopen(f"{_normalize_host(None)}/api/{endpoint}", timeout=2) as reply:
            models = json.loads(reply.read().decode("utf-8", errors="replace")).get("models")
    except (OSError, ValueError, AttributeError, urllib.error.URLError):
        return None
    if endpoint == "tags":
        return [{"tag": m.get("name"), "size_bytes": m.get("size")} for m in models or [] if isinstance(m, dict)]
    return [m for m in models or [] if isinstance(m, dict)]


def gather_ai() -> dict[str, Any]:
    """Read this computer's AI tools now (sign-in checks are cached for a minute by the setup checklist)."""
    from orchestrator import ai_providers, project_chat, setup_checklist, usage_pools
    search = ai_providers.tool_path()
    installed = {p["cli"] for p in ai_providers.PROVIDERS if shutil.which(p["cli"], path=search)}
    ready = set(setup_checklist.ready_llm_providers({}))
    try:
        holds = project_chat.usage_holds()
    except (OSError, ValueError):
        holds = []
    return ai_tools(ai_providers.PROVIDERS, installed, ready, holds, _ollama("tags"), _ollama("ps"),
                    usage_pools.pools(sorted(installed & ready)), _cannot(installed & ready))


def _cannot(clis: set[str]) -> dict[str, dict[str, list[str]]]:
    from orchestrator import capability_checks
    try:
        return capability_checks.tools_cannot(sorted(clis))
    except Exception as exc:  # the rest of the report still goes; without this part another computer judges by the tools alone
        print(f"Couldn't work out what the AI tools here can do: {exc}", file=sys.stderr)
        return {}


def load(file: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads((file or path()).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("version") == VERSION else {}
    except (OSError, ValueError):
        return {}


def refresh(file: Path | None = None, run: Runner = subprocess.run,
            ai: Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Take a snapshot now, keep it in `inventory.json` (readable by this user only), and return it."""
    file = file or path()
    current = {**snapshot(run, previous=load(file)), "ai": (ai or gather_ai)()}
    from orchestrator import private_files
    private_files.write_json(file, current, indent=2)
    return current


if __name__ == "__main__":
    print(json.dumps(refresh(), indent=2))


def summary(current: dict[str, Any]) -> dict[str, Any] | None:
    """The short form the heartbeat sends, for the person's other computers and the Computers page: what this computer
    can offer, without paths, account ids, model names or how long the person has been away (only whether it's in use)."""
    if not current.get("at"):
        return None
    hardware, memory, power = current.get("hardware") or {}, current.get("memory") or {}, current.get("power") or {}
    ai = current.get("ai") or {}
    gb = lambda value: round(value / 1024 ** 3, 1) if isinstance(value, (int, float)) else None
    disks = [d.get("free_bytes") for d in current.get("disk") or [] if isinstance(d.get("free_bytes"), int)]
    idle = current.get("idle_seconds")
    rate = memory.get("swapouts_per_minute")
    loaded = [m.get("memory_bytes") or 0 for m in (ai.get("local_models") or {}).get("loaded") or []]
    return {
        "at": current["at"],
        "chip": hardware.get("chip"), "cores": hardware.get("cores"), "memory_gb": gb(hardware.get("memory_bytes")),
        "memory_pressure": memory.get("pressure"), "available_gb": gb(memory.get("available_bytes")),
        "swapping": None if rate is None else rate > 100,
        "load": (current.get("cpu") or {}).get("load_5m"), "thermal": current.get("thermal"),
        "power": power.get("source"), "battery": power.get("battery_percent"), "low_power": power.get("low_power_mode"),
        "in_use": None if idle is None else idle < 300,
        "disk_free_gb": gb(min(disks)) if disks else None,
        "busy": {k: v for k, v in (current.get("activity") or {}).items() if k != "ollama"},
        "tools": [{"id": t["id"], "kind": t["kind"], "signed_in": t["signed_in"], "pool": (t.get("pool") or {}).get("how"),
                   **{k: t[k] for k in ("cannot", "cannot_free") if t.get(k)}}
                  for t in ai.get("tools") or [] if t.get("installed")],
        "local_models": {"installed": len((ai.get("local_models") or {}).get("installed") or []),
                         "loaded_gb": gb(sum(loaded)) if loaded else 0.0},
    }
