"""A run's output as a timeline of steps, for the run page.

The worker prints a lot: phase headers (`===== PLANNING =====`), numbered steps (`[2/4] Updating job status...`), model
calls (`Running LLM (claude-sonnet-4-6, timeout=600s)` ... `[output] Received 5120 chars in 34.2s`), and everything the
tools it runs print in between. Read top to bottom that's a wall of terminal text. This turns it into the few steps a
person cares about, each with a plain title, how long it took, whether it worked, the model calls made during it, and
its own output to open when they want the detail.

It only reads lines the worker prints on purpose (the same ones RunProgress reads); anything else is output that belongs
to the step it appears in. Fed as the output arrives, so the page follows a live run; or fed a saved log afterwards, when
there are no times to tell.
"""
from __future__ import annotations

import json
import re
import time
from collections import deque
from typing import Any

from orchestrator import job_runs
from orchestrator import run_events
from orchestrator.project_scan import redact
from orchestrator.web.run_progress import MODEL_QUOTA, RunProgress, _ACTIVITY_NOISE_RE, summarize_activity_line

MAX_STEPS = 200
MAX_LINES_PER_STEP = 400
MAX_LINE_CHARS = 400
MAX_STRUCTURED_EVENTS = 500
MAX_CONTROL_EVENTS = 2000  # kept apart from the model calls so a long run can't push them out
_NOISE_LINE_RE = re.compile(r"^(?:Ctrl-C to abort\s*\||[-─]{8,}|[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]+\s*$)", re.I)


def _provider_for(model: str) -> str:
    low = (model or "").lower()
    if low.startswith("opencode/") or "opencode" in low:
        return "opencode"
    if low.startswith("claude"):
        return "claude"
    if low.startswith("gpt-") or "codex" in low:
        return "codex"
    if low.startswith("gemini"):
        return "gemini"
    if ":" in low or any(k in low for k in ("deepseek", "qwen", "llama", "nemotron", "ollama")):
        return "ollama"
    return "unknown"

ANSI = RunProgress.ANSI
# What kind of work a step is, for its icon: the first that matches its title wins.
KINDS = [
    ("plan", r"\bplan(?! gate)|architect|design|investigat|research|spec|synthesiz|ambiguity|risk|intent gate|replan|feedback impact"),
    ("review", r"\breview|pull request|preview"),
    ("git", r"\bgit\b|branch|commit|merge|push|pull\b|revert"),
    ("test", r"\btest|coverage|verif|check|plan gate"),
    ("build", r"\bbuild|compil|archiv|install|deliver|distribut"),
    ("model", r"\bwaiting for|working with ai|thinking|agent"),
    ("code", r"\bimplement|writ|chang|fix|task|step|refin|refactor|consolidat"),
]
# What the worker says became of a stage (`[progress]`), as a step's status. Moving on to the next step only means this one ended.
OUTCOMES = {"complete": "done", "fail": "failed", "skip": "skipped"}
STAGE_KINDS = {"implement": "code", "verify": "test", "acceptance": "test"}  # a stage whose step has another kind's name
_SAYS_NOTHING = re.compile(r"(?:the )?(?:build|tests?|checks?) failed\.?", re.I)
FAILURE = re.compile(r"^(?:❌|✗|✘|Error:|ERROR\b|FAILED\b|Traceback \(most recent call last\))|\bfatal:", re.I)


def kind_of(title: str) -> str:
    lowered = title.lower()
    return next((kind for kind, pattern in KINDS if re.search(pattern, lowered)), "run")


def plain_title(text: str) -> str:
    """"Preparing git branch: ai/job-3-login..." → "Preparing git branch: ai/job-3-login"; first letter capital."""
    text = re.sub(r"\s+", " ", text).strip().rstrip(".…").strip()
    if sum(c.isupper() for c in text) > max(3, sum(c.islower() for c in text)):
        text = text.lower()  # the worker shouts its headers: "ADD LOGIN PAGE" reads as "Add login page"
    return (text[:1].upper() + text[1:])[:160] if text else ""


class RunTimeline:
    def __init__(self, clock=time.time) -> None:
        self._clock = clock
        self._pending = b""
        self._next_id = 0
        self.steps: list[dict[str, Any]] = []
        self._lines: dict[int, deque] = {}
        self._calls: list[dict[str, Any]] = []  # model calls waiting for an answer, oldest first
        self._in_runner = False                  # inside a build or test run, whose own [i/n] counters aren't steps
        self._worker = (0, 0)                    # the worker's own [n/total] count, which still counts inside a runner
        self.task_refs: dict[str, set[str]] = {}
        self.task_attempts: dict[str, dict[str, dict]] = {}
        self.structured_events: deque[dict[str, Any]] = deque(maxlen=MAX_STRUCTURED_EVENTS)
        self.control_events: deque[dict[str, Any]] = deque(maxlen=MAX_CONTROL_EVENTS)  # who controls the job, how tasks were handed out and taken in
        self._open("Starting", timed=True)

    def _record_event(self, action: str, *, timed: bool = True, duration: float | None = None,
                      model: str = "", role: str = "", outcome: str = "", summary: str = "",
                      error: str = "", job_id: str = "", task_id: str = "") -> None:
        ev: dict[str, Any] = {
            "timestamp": round(self._clock(), 3) if timed else None,
            "action": action,
        }
        if duration is not None:
            ev["duration"] = duration
        if job_id:
            ev["job_id"] = job_id
        if task_id:
            ev["task_id"] = task_id
        if role:
            ev["role"] = role
        if model:
            ev["model"] = model
            ev["provider"] = _provider_for(model)
        if outcome:
            ev["outcome"] = outcome
        if summary:
            ev["summary"] = redact(summary)[:240]
        if error:
            ev["error"] = redact(error)[:300]
        self.structured_events.append(ev)

    def _record_run_event(self, event: dict[str, Any], timed: bool) -> None:
        """An ownership or task-handling event the worker reported (run_events.py), kept as it was said, with the text redacted."""
        ev: dict[str, Any] = {"timestamp": round(float(event["at"]), 3) if timed and isinstance(event.get("at"), (int, float)) else None,
                              "action": str(event["event"])}
        for key, value in event.items():
            if key in ("event", "at"):
                continue
            ev[key] = redact(value)[:300] if isinstance(value, str) else value
        self.control_events.append(ev)

    # ------------------------------------------------------------------ steps

    def _open(self, title: str, timed: bool = True, of: str = "") -> dict[str, Any]:
        now = self._clock() if timed else None
        if self.steps:
            last = self.steps[-1]
            if last["status"] == "running":  # the run moved on: it ended as the worker said, else it is taken as done
                last["status"] = last["outcome"] or "done"
                last["ended"] = now
            if last["title"] == "Starting" and not self._lines.get(last["id"]):
                self.steps.pop()  # nothing happened before the first real step
        step = {"id": self._next_id, "title": title, "of": of, "kind": kind_of(title), "status": "running",
                "started": now, "ended": None, "events": [], "errors": 0, "lines": 0, "last": "", "recent": [], "stage": "", "outcome": "", "reason": ""}
        self._next_id += 1
        self.steps.append(step)
        self._lines[step["id"]] = deque(maxlen=MAX_LINES_PER_STEP)
        while len(self.steps) > MAX_STEPS:
            gone = self.steps.pop(0)
            self._lines.pop(gone["id"], None)
        return step

    def _stage_event(self, meta: dict[str, Any]) -> None:
        """What the worker says about a stage, on the step it is about: the one it started in, unless that one's outcome was said and the run
        has moved on, or else the step going on now. A stage that is skipped never started."""
        event, stage = str(meta.get("event") or ""), str(meta.get("stage") or "")
        if event == "start" and stage:
            self.current.update(stage=stage, outcome="", reason="")  # tried again in the same step: only the last try counts
            return
        outcome = "blocked" if event == "fail" and meta.get("blocked") is True else OUTCOMES.get(event)
        if not outcome:
            return
        step = None if event == "skip" and not self.current["stage"] else next(
            (s for s in reversed(self.steps) if s["stage"] == stage and (s is self.current or not s["outcome"])), None)
        if step is None and not self.current["stage"] and self.current["kind"] == STAGE_KINDS.get(stage, stage):
            step = self.current
        if step is None:
            return
        reason = " ".join(str(meta.get("reason") or "").split())[:120]
        step.update(outcome=outcome, reason="" if _SAYS_NOTHING.fullmatch(reason) else redact(reason))
        if step["status"] != "running":
            step["status"] = outcome

    @property
    def current(self) -> dict[str, Any]:
        return self.steps[-1]

    # ------------------------------------------------------------------ reading output

    def feed(self, chunk: bytes, timed: bool = True) -> None:
        lines = (self._pending + chunk).replace(b"\r", b"\n").split(b"\n")
        self._pending = lines.pop()[-16384:]
        for raw in lines:
            self.line(ANSI.sub(b"", raw).decode("utf-8", "replace").rstrip(), timed)

    def line(self, text: str, timed: bool = True) -> None:
        line = text.strip()
        if not line:
            return
        if event := run_events.parse(line):
            self._record_run_event(event, timed)
            return
        if attempt := job_runs.parse_task_attempt(line):
            job, task_id, outcome = attempt
            self.task_refs.setdefault(job, set()).add(task_id)
            self.task_attempts.setdefault(job, {})[task_id] = outcome
            self._record_run_event({"event": "task_attempt", "at": self._clock(), "job_id": job, "task_id": task_id,
                                    "outcome": outcome["status"], "summary": outcome["detail"]}, timed)
            return
        if marker := job_runs.parse_task_marker(line):
            job, ids = marker
            self.task_refs.setdefault(job, set()).update(ids)
            return
        header = re.fullmatch(r"=+\s*(.*?)\s*=+", line)
        if header:
            self._header(re.sub(r"^[^\w]+", "", header[1]).strip(), timed)
            return
        if said := re.fullmatch(r"\[progress\]\s*(\{.*\})", line):
            try:
                meta = json.loads(said[1])
            except ValueError:
                meta = None
            if isinstance(meta, dict):
                self._stage_event(meta)
            return
        spec_line = re.fullmatch(r"\[spec\]\s*(\{.*\})", line)
        if spec_line:
            try:
                spec_meta = json.loads(spec_line[1])
                if isinstance(spec_meta, dict) and spec_meta.get("stage"):
                    stage = str(spec_meta["stage"]).strip()
                    depth = str(spec_meta.get("depth") or "").strip()
                    self.current["last"] = f"{stage} ({depth} input)" if depth else stage
            except ValueError:
                pass
            return
        gate_line = re.fullmatch(r"\[gate\]\s*(\{.*\})", line)
        if gate_line:
            try:
                gate_meta = json.loads(gate_line[1])
                if isinstance(gate_meta, dict) and gate_meta.get("state"):
                    self.current["last"] = str(gate_meta["state"]).strip()
            except ValueError:
                pass
            return
        exp_line = re.fullmatch(r"\[experience\]\s*(\{.*\})", line)
        if exp_line:
            try:
                exp_meta = json.loads(exp_line[1])
                if isinstance(exp_meta, dict):
                    ver = str(exp_meta.get("version") or "").strip()
                    ver = (ver if ver.startswith("v") else f"v{ver}") if ver else ""
                    imp = str(exp_meta.get("impact") or exp_meta.get("feedback_type") or "").strip()
                    parts = [p for p in (ver, imp) if p]
                    if parts:
                        self.current["last"] = " · ".join(parts)
            except ValueError:
                pass
            return
        numbered = re.fullmatch(r"\[(\d+)/(\d+)\]\s*(.+)", line)
        n, total = (int(numbered[1]), int(numbered[2])) if numbered else (0, 0)
        worker_step = numbered and 0 < n <= total and (
            not self._in_runner or (total == self._worker[1] and n > self._worker[0]))
        if worker_step:
            self._worker, self._in_runner = (n, total), False
            title = plain_title(numbered[3])
            step = self.current
            if title and title != step["title"]:
                if not step["lines"] and not step["events"] and not step["stage"] and not step["outcome"]:
                    step.update(title=title, kind=kind_of(title), of=f"{n} of {total}")  # the header just before said it less exactly
                else:
                    self._open(title, timed, of=f"{n} of {total}")
            return
        if cli_step := self._cli_step(line, text, timed):
            return
        self._model_event(line, timed)
        step = self.current
        safe_text = redact(text[:MAX_LINE_CHARS])
        is_failure = bool(FAILURE.search(line))
        if not is_failure and (_ACTIVITY_NOISE_RE.search(line) or _NOISE_LINE_RE.match(line)):
            return
        lines_buf = self._lines[step["id"]]
        if not lines_buf or lines_buf[-1] != safe_text:
            lines_buf.append(safe_text)
            step["lines"] += 1
        if is_failure:
            step["errors"] += 1
            self._record_event("error", timed=timed, summary=step["title"], error=safe_text, outcome="failed")
        if summary := summarize_activity_line(line):
            step["last"] = redact(summary)
            recent = step["recent"]
            if not recent or recent[-1] != step["last"]:
                recent.append(step["last"])
                if len(recent) > 3:
                    del recent[:-3]
            if re.search(r"^(?:Updated|Created|Edited)\s+|\b(?:edit_file|write_file|apply_patch)\b", summary, re.I):
                self._record_event("file_change", timed=timed, summary=summary)
            elif re.search(r"^(?:Running:|MCP:)\s*", summary, re.I):
                self._record_event("tool_call", timed=timed, summary=summary)
            elif "Attempting fallback" in line or "retry" in line.lower():
                self._record_event("retry", timed=timed, summary=summary)

    def _cli_step(self, line: str, raw_text: str, timed: bool) -> bool:
        """Recognize milestone lines printed by direct CLI commands (e.g. `orchestrator server start|stop|restart`)."""
        if re.fullmatch(r"(?:Start|Stop|Restart)\s+.+?\s*…", line):
            self._open(plain_title(line), timed)
            return True
        if docker_start := re.fullmatch(r"Docker isn't running:\s*starting\s+(.+?)\s*…", line):
            self._open(plain_title(f"Starting {docker_start[1]}"), timed)
            return True
        if line == "Waiting for every service to be up and healthy …":
            self._open("Waiting for services to be healthy", timed)
            return True
        if terminal := re.fullmatch(r"(Done|Not done):\s*(.+)", line):
            step = self._open(plain_title(line), timed)
            self._lines[step["id"]].append(raw_text[:MAX_LINE_CHARS])
            step["lines"] += 1
            if terminal[1] == "Not done":
                step["errors"] += 1
            else:
                step["status"] = "done"
                step["ended"] = self._clock() if timed else None
            return True
        return False

    def _header(self, title: str, timed: bool) -> None:
        task = re.fullmatch(r"(?:SUB[- ]TASK|STEP)\s*(\d+)/(\d+)(?::\s*(.*))?", title, re.I)
        if task:
            name = plain_title(task[3] or "") or f"Step {task[1]}"
            self._in_runner = False
            self._open(name, timed, of=f"{task[1]} of {task[2]}")["kind"] = "code"  # a task of the plan: writing code
            return
        phase, _, detail = title.partition(":")
        key = phase.strip().replace("_", " ").upper()
        label = RunProgress.LABELS.get(key) or plain_title(phase.lower())
        if not label:
            return
        self._in_runner = key in {"BUILDING", "TESTING", "COVERAGE", "MEASURING CODE COVERAGE"}
        if key == "COMPLETE":
            self.finish(0, timed)
            return
        name = f"{label}: {plain_title(detail)}" if detail.strip() else label
        if name != self.current["title"]:
            self._open(plain_title(name), timed)

    def _model_event(self, line: str, timed: bool) -> None:
        now = self._clock() if timed else None
        start = re.search(r"Running LLM \(([^,)]+)(?:.*?\brole=([a-zA-Z_]+))?", line)
        if start:
            model = start[1].strip()
            role = (start[2] or "").strip()
            event = {"model": model, "status": "running", "started": now, "seconds": None, "reason": ""}
            self.current["events"].append(event)
            self._calls.append(event)
            self._record_event("llm_start", timed=timed, model=model, role=role, summary=self.current["title"])
            return
        done = re.search(r"\[output\] Received (\d+) chars in ([\d.]+)s", line)
        if done and self._calls:
            event = self._calls.pop(0)
            dur = round(float(done[2]))
            event.update(status="done", seconds=dur)
            self._record_event("llm_end", timed=timed, duration=float(done[2]), model=event["model"], outcome="done",
                               summary=f"Received {done[1]} chars")
            return
        failed = re.match(r"⚠️\s+(\S+) (?:failed \((.*)|timed out)", line)
        quota = MODEL_QUOTA.match(line)
        if outcome := quota or failed:
            model = outcome[1]
            event = next((e for e in self._calls if e["model"] == model), None)
            status = "quota" if quota else "failed"
            reason = (quota[2] or "out of usage") if quota else RunProgress._reason(failed[2] or "", line)
            dur = round(now - event["started"]) if (event and now and event["started"]) else None
            if event:
                self._calls.remove(event)
                event.update(status=status, reason=reason, seconds=dur)
            elif quota and self.current["events"] and self.current["events"][-1]["model"] == model and self.current["events"][-1]["status"] == "done":
                # The CLI may report the size of its output before reporting that the output was a quota error.
                self.current["events"][-1].update(status=status, reason=reason)
            else:
                self.current["events"].append({"model": model, "status": status, "started": now, "seconds": None, "reason": reason})
            self._record_event("llm_error", timed=timed, duration=dur, model=model, outcome=status, error=reason)

    def finish(self, exit_code: int | None, timed: bool = True) -> None:
        """The run ended: the last step ended as the worker said, or failed when the run did."""
        if not self.steps:
            return
        step = self.current
        cut_short = exit_code is not None and (exit_code < 0 or exit_code in (129, 130, 137, 143))  # as RunProgressView.cutShort
        ended_badly = exit_code not in (0, None) and not cut_short
        if step["status"] == "running":
            said = step["outcome"]
            step["status"] = said if said in ("failed", "blocked") else "stopped" if cut_short else "failed" if ended_badly else said or "done"
            step["ended"] = self._clock() if timed else None
        elif ended_badly and not any(s["status"] in ("failed", "blocked") for s in self.steps):
            step["status"] = "failed"  # it said it was done, then the run failed after all
        if len(self.steps) == 1 and step["title"] == "Starting" and step["lines"] > 0:
            step["title"] = "Started" if cut_short else "Failed" if ended_badly else "Done"
        for event in self._calls:
            event["status"] = "failed" if exit_code else "done"
        self._calls = []

    # ------------------------------------------------------------------ for the page

    def view(self, running: bool = True) -> dict[str, Any]:
        now = self._clock()
        steps = []
        for s in self.steps:
            if s["title"] == "Starting" and s["lines"] <= 2 and len(self.steps) > 1:
                continue  # just the "Context: …" line before the first real step
            seconds = None
            if s["started"] is not None:
                seconds = round((s["ended"] or (now if running else s["started"])) - s["started"])
            events = [{**{k: e[k] for k in ("model", "status", "reason")},
                       "seconds": e["seconds"] if e["seconds"] is not None or not e["started"] else round(now - e["started"])}
                      for e in s["events"]]
            steps.append({"id": s["id"], "title": s["title"], "of": s["of"], "kind": s["kind"], "status": s["status"],
                          "seconds": seconds, "events": events, "lines": s["lines"], "errors": s["errors"], "last": s["last"],
                          "reason": s["reason"] if s["status"] != "running" else "",
                          "recent": list(s["recent"])})
        return {"steps": steps, "running": running}

    def lines(self, step_id: int) -> list[str]:
        return list(self._lines.get(step_id, []))

    def diagnostics(self, running: bool = True) -> dict[str, Any]:
        """Machine-readable structured execution history for diagnostics downloads and supervising agents."""
        return {
            "running": running,
            "steps": self.view(running=running)["steps"],
            "events": list(self.structured_events),
            "run_events": list(self.control_events),
            "task_refs": {k: sorted(v) for k, v in self.task_refs.items()},
        }


def from_log(text: str, exit_code: int | None = None) -> RunTimeline:
    """A saved run's timeline, from its log (no times: the log doesn't record when each line came)."""
    timeline = RunTimeline()
    timeline.steps[0]["started"] = None
    for line in text.splitlines():
        clean = ANSI.sub(b"", line.encode()).decode("utf-8", "replace")
        if re.fullmatch(r"\[exited(?: with code (-?\d+))?\]", clean.strip()):
            match = re.search(r"code (-?\d+)", clean)
            exit_code = int(match[1]) if match else 0
            continue
        timeline.line(clean, timed=False)
    # No closing line: the run was cut off (Orchestrator or the computer restarted), so its last step isn't done.
    timeline.finish(-1 if exit_code is None else exit_code, timed=False)
    return timeline
