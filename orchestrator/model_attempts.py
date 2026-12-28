"""Local model response history and shadow recommendations for jobs."""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

HISTORY_BYTES = 256 * 1024
MIN_RESPONSES = 3
SCORED_RESULTS = {"response_accepted", "invalid_json"}
TIMEOUT_COOLDOWN_SECONDS = 15 * 60
SLOW_RESPONSE_SECONDS = 180.0  # 3+ minutes for one call: try faster eligible models first for a while
COOLING = {"timeout", "provider_busy"}   # it may well answer later, so others are asked first for a while, in every stage and job


def _parse_iso_ts(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


RULED_OUT = {"incapable", "auth", "unavailable"}   # failures of a model that couldn't have done the work, whatever it was asked
SUMMARY_BYTES = 16 * 1024 * 1024


def _rows(path: Path, limit: int) -> list[dict]:
    try:
        with path.open("rb") as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - limit)
            stream.seek(start)
            if start:
                stream.readline()
            lines = stream.read(limit).splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict) and row.get("kind") == "attempt":
            found.append(row)
    return found


def summary(path: Path) -> dict:
    """What choosing models cost here: attempts by models that couldn't do the work (`incapable`), attempts that could have been
    avoided by ruling a model out first (those, and ones signed out or not offered), and each job's tokens over all its attempts.
    A call whose provider reported its tokens counts as reported; the rest are estimated from the characters sent and received."""
    rows = _rows(path, SUMMARY_BYTES)
    tokens: dict[str, int] = {}
    for row in rows:
        used = row.get("usage") if isinstance(row.get("usage"), dict) else {}
        if row.get("job_id"):
            whole = used.get("provider_tokens") if used.get("provider_calls") and used.get("provider_calls") == used.get("calls") else None
            spent = whole if whole is not None else int(used.get("est_input_tokens") or 0) + int(used.get("est_output_tokens") or 0)
            job = re.sub(r"_(?:task_\d+|final)$", "", str(row["job_id"]))  # a task's and the final check's calls are the job's
            tokens[job] = tokens.get(job, 0) + spent
    return {"attempts": len(rows), "incapable": sum(1 for r in rows if r.get("result") == "incapable"),
            "avoidable": sum(1 for r in rows if r.get("result") in RULED_OUT), "tokens_by_job": tokens}


class AttemptAudit:
    def __init__(self, path: Path, role: str, job_type: str, candidates: list[str], *,
                 job_id: str | None = None, requested_model: str | None = None,
                 workspace: str | None = None):
        self.path = path
        self.context = {"call_id": uuid4().hex, "role": role, "job_type": job_type}
        if job_id:
            self.context["job_id"] = job_id
        if requested_model:
            self.context["requested_model"] = requested_model
        if workspace:
            self.context["workspace"] = workspace
        self.evidence = self._evidence(candidates)
        self.recommended = candidates[0] if candidates else None
        self.basis = "insufficient_evidence"
        if self.recommended and self.evidence[self.recommended]["total"] >= MIN_RESPONSES:
            comparable = [model for model in candidates if self.evidence[model]["total"] >= MIN_RESPONSES]
            # Start with a neutral prior, and keep catalog order on ties.
            self.recommended = max(comparable, key=lambda model:
                                   (self.evidence[model]["accepted"] + 1) / (self.evidence[model]["total"] + 2))
            self.basis = "response_acceptance"

    def _evidence(self, candidates):
        counts = {model: {"accepted": 0, "total": 0} for model in candidates}
        try:
            with self.path.open("rb") as stream:
                start = max(0, stream.seek(0, os.SEEK_END) - HISTORY_BYTES)
                stream.seek(start)
                if start:
                    stream.readline()
                lines = stream.read(HISTORY_BYTES).splitlines()
        except OSError:
            return counts
        for line in lines:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("kind") != "attempt":
                continue
            model, result = event.get("model"), event.get("result")
            if (event.get("role") == self.context["role"] and event.get("job_type") == self.context["job_type"]
                    and isinstance(model, str) and model in counts and isinstance(result, str) and result in SCORED_RESULTS):
                counts[model]["total"] += 1
                counts[model]["accepted"] += result == "response_accepted"
        return counts

    def _append(self, **fields):
        row = {**self.context, "at": datetime.now(timezone.utc).isoformat(), **fields}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(row) + "\n").encode())
            finally:
                os.close(fd)
        except OSError:
            pass  # A failure to record evidence must not stop a job.

    def record(self, model: str, result: str, elapsed: float, *, format_retry: bool = False, usage: dict | None = None):
        """`usage`: what was sent and received across this attempt's calls. `est_*` are estimates from characters;
        `provider_tokens` is present only when the provider reported it (for `provider_calls` of the calls)."""
        self._append(kind="attempt", model=model, result=result, elapsed_seconds=round(elapsed, 3),
                     format_retry=format_retry, **({"usage": usage} if usage and usage.get("calls") else {}))

    def finish(self, actual: str | None):
        self._append(kind="shadow", recommended_model=self.recommended, actual_model=actual, basis=self.basis,
                     evidence={model: counts for model, counts in self.evidence.items() if counts["total"]})

    @classmethod
    def recent_cooldowns(
        cls,
        path: Path,
        candidates: list[str],
        *,
        cooldown_seconds: float = TIMEOUT_COOLDOWN_SECONDS,
        slow_seconds: float = SLOW_RESPONSE_SECONDS,
        workspace: str | None = None,
        now: float | None = None,
    ) -> dict[str, dict]:
        """Return candidate models that timed out, refused repeatedly, or took too long (`slow_seconds`) a moment ago,
        cleared by a newer fast accepted response."""
        if not candidates or cooldown_seconds <= 0:
            return {}
        try:
            with path.open("rb") as stream:
                start = max(0, stream.seek(0, os.SEEK_END) - HISTORY_BYTES)
                stream.seek(start)
                if start:
                    stream.readline()
                lines = stream.read(HISTORY_BYTES).splitlines()
        except OSError:
            return {}

        current = datetime.now(timezone.utc).timestamp() if now is None else now
        candidate_set = set(candidates)
        latest: dict[str, dict] = {}
        for line in lines:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("kind") != "attempt":
                continue
            model = event.get("model")
            result = event.get("result")
            if not isinstance(model, str) or model not in candidate_set:
                continue
            ts = _parse_iso_ts(event.get("at"))
            if ts is None or (current - ts) > cooldown_seconds:
                continue
            if result == "response_accepted":
                elapsed = float(event.get("elapsed_seconds") or 0.0)
                if slow_seconds > 0 and elapsed >= slow_seconds:
                    latest[model] = {
                        "until": ts + cooldown_seconds,
                        "at": ts,
                        "reason": "slow",
                        "elapsed": elapsed,
                        "workspace": str(event.get("workspace") or ""),
                    }
                else:
                    latest.pop(model, None)
            elif result in COOLING:
                latest[model] = {
                    "until": ts + cooldown_seconds,
                    "at": ts,
                    "reason": result,
                    "workspace": str(event.get("workspace") or ""),
                }
        return {m: info for m, info in latest.items() if info["until"] > current}
