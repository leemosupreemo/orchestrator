"""Advisory fit for direct Ollama text inference. Never grants tool access."""
import json
from statistics import median
from urllib.parse import urlsplit

from orchestrator import inventory, private_files

GIB = 1024**3


def location(url):
    name = urlsplit(url).hostname
    if name in ("localhost", "127.0.0.1", "::1"):
        return "local"
    return "cloud" if name in ("ollama.com", "api.ollama.com") else "remote"


def record(tag, event):
    """Passive benchmark. Persist only recent output speeds, never prompt content."""
    count, duration = event.get("eval_count"), event.get("eval_duration")
    if not all(isinstance(x, int) and x > 0 for x in (count, duration)) or count < 16:
        return

    def append(data):
        data[tag] = (data.get(tag, []) + [round(count * 1e9 / duration, 2)])[-12:]

    private_files.update_json(inventory.path().with_name("ollama-speed.json"), append)


def speeds():
    try:
        data = json.loads(inventory.path().with_name("ollama-speed.json").read_text())
        return {k: median(v) for k, v in data.items() if isinstance(v, list) and len(v) >= 3
                and all(isinstance(x, (int, float)) and x > 0 for x in v)}
    except (OSError, ValueError, AttributeError):
        return {}


def rank(items, specs, reserve, role="chat", context=8192):
    if role not in ("chat", "reasoning", "coding"):
        return [], "Direct Ollama models cannot edit files or run commands."
    ram = specs.get("ram_gb")
    if not ram:
        return [], "Couldn’t check memory on this computer."
    if specs.get("pressure") in ("critical", "warning") or specs.get("swapping"):
        return [], "Memory is under pressure. Check again when other work finishes."
    budget = min(ram * GIB * .7, specs.get("available_bytes") if specs.get("available_bytes") is not None else ram * GIB * .5)
    if specs.get("building"):
        budget -= 2 * GIB
    history = speeds()
    ranked = []
    for m in items:
        if role == "coding" and not m["coding"]:
            continue
        size = m["size_bytes"]
        disk = specs.get("free_bytes")
        if not m["installed"] and (disk is None or disk - size < reserve):
            continue
        # Conservative working set estimate, including a context buffer.
        need = size * 1.15 + context * 128 * 1024
        if ram < m["min_ram_gb"] or need > budget:
            continue
        speed = history.get(m["tag"])
        coding = m.get("livecodebench_v6")
        reasoning = m.get("gpqa_diamond")
        evidence = {"coding": coding, "reasoning": reasoning,
                    "chat": (coding + reasoning) / 2 if coding is not None and reasoning is not None else None}
        benchmark = evidence[role]
        # Missing evidence gets a conservative prior, never a fabricated benchmark.
        quality = benchmark / 100 if benchmark is not None else .45
        throughput = min(speed / 40, 1) if speed else min(1, 3 * GIB / size)
        score = .45 * quality + .30 * (1 - need / budget) + .20 * throughput + .05 * bool(speed)
        ranked.append(dict(m, benchmark=benchmark, score=round(score, 4), tokens_per_second=speed))
    ranked.sort(key=lambda m: (m["installed"], m["score"]), reverse=True)
    return ranked, "" if ranked else "No curated model fits the current memory and storage budget."
