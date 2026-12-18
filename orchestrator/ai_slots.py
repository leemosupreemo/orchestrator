"""How many AI calls run at once per subscription, so parallel tasks don't trip a provider's rate limit (compute
placement design, "AI tools and quota pools": concurrency per pool).

Each model family (Claude, Codex, Gemini...) has a few slots on this computer: file locks in
`~/.orchestrator/ai-slots/<family>/<n>.lock`, so a call that crashes frees its slot at once. A call takes a free slot or
waits for one, saying so in the run log; after MAX_WAIT it goes ahead anyway rather than stall a job. When other
computers on the same subscription report calls running (the heartbeat's pool report, `busy.json`), this computer takes
that many fewer slots, never fewer than one. Local models (Ollama) have no slots here: their cost is memory, which
admission.py governs.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import time
from pathlib import Path
from typing import Callable, Iterator

SLOTS = {"claude": 2, "openai": 2, "gemini": 2}  # paid subscriptions
FREE_SLOTS = 1                                   # free tiers (OpenCode, Poolside...) and anything unknown
LOCAL_FAMILIES = frozenset({"ollama", "qwen"})
POLL_SECONDS = 2
MAX_WAIT = 30 * 60


def home() -> Path:
    from orchestrator.project_config import user_state_dir
    return user_state_dir() / "ai-slots"


def family_of(model: str) -> str:
    try:
        from orchestrator.scripts.model_registry import get_model
        meta = get_model(model)
        return str(meta.family) if meta and meta.family else str(model).split("-")[0]
    except Exception:
        return str(model).split("-")[0]


def busy_elsewhere(family: str, base: Path | None = None) -> int:
    """Calls other computers on the same subscription report running now (saved from the heartbeat)."""
    try:
        data = json.loads(((base or home()) / "busy.json").read_text(encoding="utf-8"))
        entry = data.get(family) or {}
        return int(entry.get("count") or 0) if time.time() - float(entry.get("at") or 0) < 60 else 0
    except (OSError, ValueError, AttributeError, TypeError):
        return 0


def save_busy(by_family: dict[str, int], base: Path | None = None) -> None:
    folder = base or home()
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    (folder / "busy.json").write_text(json.dumps({f: {"count": int(n), "at": now} for f, n in by_family.items()}), encoding="utf-8")


def limit(family: str, base: Path | None = None) -> int:
    return max(1, SLOTS.get(family, FREE_SLOTS) - busy_elsewhere(family, base))


def active(base: Path | None = None) -> dict[str, int]:
    """Calls running on this computer now, per family (held slots)."""
    found: dict[str, int] = {}
    for lock in (base or home()).glob("*/*.lock"):
        try:
            with open(lock, "a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            found[lock.parent.name] = found.get(lock.parent.name, 0) + 1
    return found


@contextlib.contextmanager
def slot(model: str, base: Path | None = None, say: Callable[[str], None] = print,
         sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Iterator[None]:
    """Hold one of this subscription's slots while the call runs."""
    family = family_of(model)
    if family in LOCAL_FAMILIES:
        yield
        return
    folder = (base or home()) / family
    folder.mkdir(parents=True, exist_ok=True)
    started, told = clock(), False
    while True:
        for n in range(limit(family, base)):
            handle = open(folder / f"{n}.lock", "a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                continue
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
            return
        if clock() - started > MAX_WAIT:
            say(f"        [ai] Still no free {family} slot after {MAX_WAIT // 60} minutes; going ahead anyway.")
            yield
            return
        if not told:
            say(f"        [ai] {limit(family, base)} {family} call(s) already running on this subscription; waiting for one to finish.")
            told = True
        sleep(POLL_SECONDS)
