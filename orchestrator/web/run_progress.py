"""Summarize the worker's phase and LLM lifecycle messages for the live UI."""
from __future__ import annotations

import json
import math
import re
import time
from typing import Callable

MODEL_QUOTA = re.compile(r"⏸️\s+(\S+) (?:is (out of (?:usage|requests for now)[^.]*?)|ran out of usage)\.")


_ACTIVITY_NOISE_RE = re.compile(
    r"^(?:"
    r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*(?:Thinking|Working|Waiting)|"
    r"Thinking\s*\(Active stderr\)|"
    r"\[waiting\]|"
    r"\[Stall Notice\]|"
    r"💡\s*\[Duration Notice\]|"
    r"👉\s*If it appears stuck|"
    r"hook:\s*(?:PreToolUse|PostToolUse|SessionStart|Stop)\b|"
    r"Running LLM\b|"
    r"\[output\]\s*Received\b|"
    r"⏸️\s+\S+ (?:is out of|ran out of)\b|"
    r"<<<|"
    r"Attempting fallback|"
    r"exec$|"
    r"codex$|"
    r"tokens used$|"
    r"[\d,]+$|"
    r"[-─═=*_~·•\s]+$|"
    r"Filesystem\s+Size\s+Used|"
    r"/dev/disk\S+\s+|"
    r"\[exited(?:\s+with code -?\d+)?\]$|"
    r"\(no output\)$|"
    r"\?\?\s+\S+|"
    r"[MADRCU?!]{1,2}\s+\S+|"
    r"(?:zsh|bash|sh):\d+:\s*|"
    r"(?:\[\d+/\d+\]\s*)?updating (?:github )?issue\b"
    r")",
    re.I,
)
_SHELL_CMD_RE = re.compile(r"^(?:/bin/)?(?:zsh|bash|sh)\s+-\w*c\s+(.+?)(?:\s+in\s+/\S+)?$")
_UNITY_IMPORTING_RE = re.compile(r"^Importing\s+'GUID:\s*[0-9a-f]+\s*-\s*Path:\s*([^']+)'?", re.I)
_UNITY_IMPORTED_RE = re.compile(r"^Imported\s+'GUID:\s*[0-9a-f]+'\s*->", re.I)
_MCP_EVENT_RE = re.compile(r"^mcp:\s*([^/\s]+/)?([^\s(]+)\s+(started|\(completed\))", re.I)


def shell_command(raw_line: str) -> str | None:
    """The whole command a shell-wrapper activity line runs ("/bin/zsh -lc 'cat a.py' in /work" -> "cat a.py"), with the
    wrapper's quoting undone and nothing cut short; None for any other line."""
    import shlex

    match = _SHELL_CMD_RE.match(raw_line.strip())
    if not match:
        return None
    arg = match[1].strip()
    try:
        parts = shlex.split(arg)
    except ValueError:
        parts = []
    return parts[0] if len(parts) == 1 else arg.strip('"').strip("'").strip()


def summarize_activity_line(raw_line: str) -> str | None:
    """Turn a raw worker/agent output line into a short human-readable activity update, or None if it is spinner/noise."""
    line = raw_line.strip()
    if not line or "(Ctrl-C to cancel" in line:
        return None
    if line.lower().startswith("[stderr]"):
        line = line[8:].strip()
    if not line:
        return None
    line = re.sub(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]+\s*", "", line).strip()
    if not line or _ACTIVITY_NOISE_RE.search(line) or _UNITY_IMPORTED_RE.match(line):
        return None
    if mcp := _MCP_EVENT_RE.match(line):
        if "completed" in mcp[3].lower():
            return None
        return f"MCP: {mcp[2]}"[:160]
    if imp := _UNITY_IMPORTING_RE.match(line):
        return f"Importing {imp[1].strip()}"[:160]
    if cmd := _SHELL_CMD_RE.match(line):
        inner = cmd[1].strip().strip('"').strip("'").strip()
        if inner:
            return f"Running: {re.sub(r'\s+', ' ', inner)}"[:160]
    line = re.sub(r"^(?:==>\s*|[-•*]\s+)", "", line).strip()
    if not line or _ACTIVITY_NOISE_RE.search(line):
        return None
    return re.sub(r"\s+", " ", line)[:160]


_SUBPHASE_RULES = (
    (re.compile(r"\b(?:pytest|xcodebuild|swift\s+test|npm\s+test|dotnet\s+test|gradle|unity)\b", re.I), "Running tests & build"),
    (re.compile(r"\b(?:edit_file|write_file|apply_patch|patch)\b|^(?:Updated|Created|Edited)\s+", re.I), "Editing files"),
    (re.compile(r"\b(?:read_file|rg|grep|cat|head|tail|find|ls|git\s+(?:status|diff|log))\b", re.I), "Reading codebase"),
    (re.compile(r"^(?:Running:|MCP:)\s*", re.I), "Running tools"),
)


def _ai_subphase(summary: str) -> str | None:
    for pattern, label in _SUBPHASE_RULES:
        if pattern.search(summary):
            return label
    return None


_BORDER_LINE_RE = re.compile(r"^[-─═=]{12,}$")
_PERSISTENT_NOISE_RE = re.compile(
    r"^(?:"
    r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s*(?:Thinking|Working|Waiting|Generating)|"
    r"Ctrl-C to (?:abort|cancel)\s*\|"
    r")",
    re.I,
)


def filter_persistent_log_chunk(chunk: bytes, state: dict | None = None) -> bytes:
    """Strip spinner frames, repeated terminal borders, and blank-line floods from persistent log files."""
    if not chunk:
        return b""
    st = state if isinstance(state, dict) else {}
    pending = st.get("pending", b"")
    lines = (pending + chunk).replace(b"\r", b"\n").split(b"\n")
    st["pending"] = lines.pop()  # preserve full incomplete diagnostic lines without truncation
    last_blank = bool(st.get("last_blank", False))
    last_border = str(st.get("last_border", ""))
    kept: list[str] = []
    for raw in lines:
        clean = RunProgress.ANSI.sub(b"", raw).decode("utf-8", "replace").strip()
        if not clean:
            if not last_blank:
                kept.append("")
                last_blank = True
            continue
        if "(Ctrl-C to cancel" in clean or _PERSISTENT_NOISE_RE.match(clean):
            continue
        if _BORDER_LINE_RE.match(clean):
            if clean == last_border:
                continue
            last_border = clean
        else:
            last_border = ""
        last_blank = False
        kept.append(raw.decode("utf-8", "replace"))
    st["last_blank"] = last_blank
    st["last_border"] = last_border
    if not kept:
        return b""
    return ("\n".join(kept) + "\n").encode("utf-8")


def checking(progress: dict | None) -> bool:
    """Whether a run is checking the work right now (building, testing or reviewing it), from a snapshot of its progress.
    It goes by the step the run's page names, so the two can't disagree; a builder trying the tests itself is still building."""
    return (progress or {}).get("label") in {RunProgress.LABELS[phase] for phase in RunProgress.CHECK_PHASES}


class RunProgress:
    # These are the headers emitted by common.print_phase, not arbitrary model prose.
    LABELS = {
        "PLANNING": "Planning implementation", "SPEC SYNTHESIS": "Synthesizing feature spec",
        "RISK ASSESSMENT": "Assessing ambiguity & risk", "INTENT GATE": "Evaluating intent gate",
        "EXECUTION PLANNING": "Planning execution tasks", "PLAN GATE": "Validating plan gate",
        "REPLANNING": "Replanning remaining tasks", "PREVIEWING": "Generating interactive preview",
        "ANALYZING FEEDBACK": "Analyzing feedback impact", "REFINING": "Refining from user feedback",
        "REFACTORING": "Consolidating & refactoring", "REVERTING": "Reverting last iteration",
        "SCHEDULING": "Scheduling worker",
        "EXECUTION": "Starting execution", "GIT PREP": "Preparing git branch",
        "STATUS UPDATE": "Updating job status", "INVESTIGATION": "Investigating issue",
        "IMPLEMENTATION": "Implementing changes", "AI THINKING": "Working with AI",
        "BUILDING": "Building project", "TESTING": "Running tests",
        "VERIFICATION": "Verifying changes", "REVIEW": "Reviewing changes",
        "PULL REQUEST": "Creating pull request", "DELIVERY": "Delivering build",
        "EXPORTING": "Exporting job", "CLEANUP": "Cleaning up", "COMPLETE": "Complete",
        "DEBUG LOOP": "Debugging issue", "COVERAGE": "Measuring code coverage",
        "MEASURING CODE COVERAGE": "Measuring code coverage",
    }
    CHECK_PHASES = ("BUILDING", "TESTING", "VERIFICATION", "REVIEW")
    TASK_PHASES = {
        "INVESTIGATION", "IMPLEMENTATION", "AI THINKING", "BUILDING", "TESTING",
        "VERIFICATION", "COVERAGE", "MEASURING CODE COVERAGE",
        "SPEC SYNTHESIS", "RISK ASSESSMENT", "INTENT GATE", "EXECUTION PLANNING",
        "PLAN GATE", "REPLANNING", "PREVIEWING", "ANALYZING FEEDBACK",
        "REFINING", "REFACTORING", "REVERTING",
    }
    AI_SUBPHASES = frozenset({"Working with AI", "Reading codebase", "Editing files", "Running tools", "Running tests & build"})
    SUITE_PHASES = {"Investigating issue", "Implementing changes", "Working with AI", "Running tests", "Verifying changes"} | AI_SUBPHASES
    # A later milestone signals that the work before it finished. These fractions estimate work within a numbered step.
    # Planning's time goes on three AI calls: writing the spec, writing the plan and reviewing it. The checks between them are instant.
    SPEC_WORK, PLAN_WORK, REVIEW_WORK = 0.3, 0.4, 0.3
    SPEC_DONE_LABELS = {"Assessing ambiguity & risk", "Evaluating intent gate", "Planning execution tasks"}
    PLAN_REVIEW = re.compile(r"Verifying with .*\(round (\d+)\)")
    PLAN_CHECK = re.compile(r"(?:Test cases incomplete|looks layered|Targeted plan correction|Context grounding gap)", re.I)
    TASKS_SHARE = 0.6    # of a worker's run: "[4/5]" (the pull request) and "[5/5]" (review) come after the tasks
    PLANNING_SHARE = 0.9  # of a planning run: "[2/3] Creating job" and "[3/3] Scheduling" take seconds
    TASK_MILESTONES = {
        "BUILDING": 0.5, "SKIPPING IOS BUILD": 0.5, "TESTING": 0.75, "SKIPPING TESTS": 0.75, "ACCEPTANCE CHECKS": 0.85, "VERIFICATION": 0.9,
        "REVIEW": 0.95,
    }
    # The headers that say which part of a plan task is running.
    TASK_STAGES = {
        "INVESTIGATION": "investigate",
        "IMPLEMENTATION": "implement",
        "BUILDING": "build",
        "SKIPPING IOS BUILD": "build",
        "TESTING": "test",
        "SKIPPING TESTS": "test",
        "ACCEPTANCE CHECKS": "acceptance",
        "VERIFICATION": "verify",
        "REVIEW": "review",
        "COVERAGE": "coverage",
        "MEASURING CODE COVERAGE": "coverage",
    }
    STAGE_LABELS = {
        "investigate": "Investigate",
        "implement": "Implement",
        "build": "Build",
        "test": "Test",
        "acceptance": "Acceptance checks",
        "verify": "Verify",
        "review": "Review",
        "coverage": "Coverage",
        "spec": "Spec synthesis",
        "intent_gate": "Intent gate",
        "execution_plan": "Execution plan",
        "plan_gate": "Plan gate",
    }
    DEFAULT_TASK_STAGE_ORDER = ("investigate", "implement", "build", "test", "verify", "review")
    # The worker's own "[1/4] Preparing…" lines: setup and wrap-up around the tasks, whose numbers skip and would read as
    # more steps of the same job. They name what is happening without a count.
    WORKER_LINES = (
        (re.compile(r"Preparing (?:current |git )?branch|Manual branch mode"), "Preparing git branch"),
        (re.compile(r"Committing finished work"), "Committing finished work"),
        (re.compile(r"Implementation successful"), "Creating pull request"),
        (re.compile(r"Triggering local AI review"), "Reviewing changes"),
    )
    # A label from before any real work was announced: once a model call starts, say what is being waited on instead.
    IDLE_LABELS = {"", "Scheduling worker", "Starting execution", "Updating job status", "Preparing git branch", "Working with AI"}
    ANSI = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][AB0-2]|[78=>cM])")

    def __init__(self) -> None:
        self._pending = b""
        self.label = ""
        self.task = ""
        self.step: int | None = None
        self.total: int | None = None
        self.typical: Callable[[str], float | None] | None = None  # model -> how long its AI turn usually takes (step_timings)
        self._bookkeeping_fraction = 0.0
        self._bookkeeping: tuple[int, int] | None = None  # the worker's own [n/m] line (commit, pull request) that isn't a step row
        self._review_substep = 0      # 1 during UX pre-review in === REVIEW ===, 2 during [5/5] code review
        self._bookkeeping_activity = 0
        self._tasks_share = 1.0       # TASKS_SHARE once the worker's own "[n/5]" lines show that more follows the tasks
        self.step_fraction = 0.0
        self._step_kind = ""
        self._spec_written = False    # this planning run writes a spec first (a retry reuses the approved one)
        self._review_round = 0        # active plan review round (0 until verification starts)
        self._activity_base = 0.0     # floor for incremental real-activity progress inside the current sub-phase
        self._activity_count = 0      # distinct non-noise tool/activity lines seen in the current sub-phase
        self._planned = False         # these steps began with planning, which is nearly all of the work
        self.step_through: int | None = None  # last task of a batch built in one pass ("Tasks 1-2 of 3")
        self.stage = ""               # "implement" | "build" | "test" while a plan task runs
        self.models: list[str] = []
        self.active: list[str] = []
        self.is_coverage = False
        self.notice = ""
        self.machines: list[str] = []
        self.suites: list[str] = []
        self.suite = 0  # 1-based suite the builder is on; 0 until one is mentioned
        self.calls: list[dict] = []   # model calls in flight, oldest first: {"model", "since", "timeout"}
        self.failed: list[dict] = []  # models tried and given up on, with a short reason: {"model", "reason"}
        self.stall = 0                # minutes the running call has gone without output, as the worker reports it
        self.spec_stage = ""          # current adaptive planning pass (e.g. "Pass A · Spec synthesis", "Pass B · Execution planning")
        self.planning_depth = ""      # "sparse" | "partial" | "detailed"
        self.gate_state = ""          # current gate evaluation status (e.g. "Intent gate passed", "Plan gate · auto-passed")
        self.experience_version = ""  # current prototype/experience version (e.g. "v0.1", "v0.2")
        self.feedback_impact = ""     # classified user feedback impact (e.g. "behavior_change · updating spec & code")
        self.activity = ""            # latest meaningful agent/tool activity line (never clobbered by spinners)
        self.stages: dict[str, dict] = {}   # stage_id -> {"id", "label", "status", "detail", "attempt"}
        self.stage_order: list[str] = []    # ordered stage IDs observed or seeded for the current step/run
        self.retrying = False
        self.retry: dict | None = None
        self.metrics: dict[str, int] = {}   # tests_passed, tests_failed, tests_total, build_targets_done, ...

    def _start_step(self, step: int, total: int, description: str, kind: str, through: int | None = None) -> None:
        self._bookkeeping, self._bookkeeping_fraction, self._review_substep, self._bookkeeping_activity = None, 0.0, 0, 0
        if (step, total, kind) != (self.step, self.total, self._step_kind):
            self.step_fraction = 0.0
            self._spec_written = False
            self._review_round = 0
            self._activity_base = 0.0
            self._activity_count = 0
            self.stages = {}
            self.stage_order = []
            self.retrying = False
            self.retry = None
        self._planned = kind == "planning" or (self._planned and kind == "step")
        self.step, self.total, self._step_kind = step, total, kind
        self.step_through = through
        self.stage = "implement" if kind == "task" else ""
        if kind == "task" and not self.stage_order:
            self._ensure_stage("implement", "running")
        self.task = description.capitalize()
        self.label = self.task or "Running step"
        self.activity = ""

    def _end_steps(self) -> None:
        self.step = self.total = self.step_through = None
        self._step_kind, self.stage, self.step_fraction, self._planned = "", "", 0.0, False
        self._review_round, self._activity_base, self._activity_count = 0, 0.0, 0
        self.stages, self.stage_order = {}, []
        self.retrying, self.retry = False, None

    def _ensure_stage(self, stage_id: str, status: str = "pending", *, label: str = "", detail: str = "", attempt: int | None = None) -> None:
        if not stage_id:
            return
        if stage_id not in self.stage_order:
            self.stage_order.append(stage_id)
        prev = self.stages.get(stage_id) or {"id": stage_id, "label": self.STAGE_LABELS.get(stage_id, stage_id.replace("_", " ").title()), "status": status}
        if label:
            prev["label"] = label
        if detail:
            prev["detail"] = detail[:120]
        if attempt is not None:
            prev["attempt"] = attempt
        # Preserve completed/skipped stages when a retry or fallback occurs.
        if prev.get("status") in ("completed", "skipped") and status in ("pending", "running"):
            self.stages[stage_id] = prev
            return
        prev["status"] = status
        self.stages[stage_id] = prev

    def _transition_stage(self, stage_id: str, status: str = "running", *, label: str = "", detail: str = "", attempt: int | None = None) -> None:
        if status == "running":
            for sid in self.stage_order:
                if sid != stage_id and self.stages.get(sid, {}).get("status") in ("running", "retrying"):
                    self.stages[sid]["status"] = "completed"
        self._ensure_stage(stage_id, status, label=label, detail=detail, attempt=attempt)
        if status in ("running", "retrying"):
            self.stage = stage_id
            if status == "running":
                self.retrying = False
                self.retry = None
        self._recompute_stage_fraction()

    def _recompute_stage_fraction(self) -> None:
        if not self.stage_order:
            return
        done_count = sum(1 for sid in self.stage_order if self.stages.get(sid, {}).get("status") in ("completed", "skipped"))
        if done_count > 0:
            frac = round(min(0.95, done_count / max(len(self.stage_order), 1)), 3)
            self.step_fraction = max(self.step_fraction, frac)

    def _apply_progress_event(self, meta: dict) -> None:
        event = str(meta.get("event") or "").strip().lower()
        stage_id = str(meta.get("stage") or self.stage or "").strip().lower()
        label = str(meta.get("label") or "").strip()[:120]
        detail = str(meta.get("detail") or meta.get("reason") or "").strip()[:120]
        attempt = int(meta["attempt"]) if isinstance(meta.get("attempt"), (int, float)) else None
        for key in ("tests_passed", "tests_failed", "tests_total", "build_targets_done", "build_targets_total",
                    "requirements_verified", "requirements_total", "tasks_done", "tasks_total", "parallel_active"):
            if isinstance(meta.get(key), (int, float)) and meta[key] >= 0:
                self.metrics[key] = int(meta[key])
        fraction = meta.get("fraction")
        if event == "progress" and isinstance(fraction, (int, float)):
            # The worker says how far through the current numbered step it is (a commit made, a branch pushed).
            fraction = max(0.0, min(0.99, float(fraction)))
            if self._bookkeeping:
                self._bookkeeping_fraction = max(self._bookkeeping_fraction, round(fraction, 3))
            elif self.step:
                self._set_min_fraction(fraction)
            if label:
                self.label = label
        elif event == "start" and stage_id:
            self._transition_stage(stage_id, "running", label=label, detail=detail, attempt=attempt)
        elif event == "complete" and stage_id:
            self._ensure_stage(stage_id, "completed", label=label, detail=detail, attempt=attempt)
            self._recompute_stage_fraction()
        elif event == "skip" and stage_id:
            self._ensure_stage(stage_id, "skipped", label=label, detail=detail, attempt=attempt)
            self._recompute_stage_fraction()
        elif event == "fail" and stage_id:
            self._ensure_stage(stage_id, "failed", label=label, detail=detail, attempt=attempt)
            self.retrying, self.retry = False, None
        elif event == "retry":
            self.retrying = True
            prev_attempt = int((self.retry or {}).get("attempt") or 0) + 1
            att = attempt if attempt is not None else prev_attempt
            self.retry = {
                "stage": stage_id or self.stage,
                "model": str(meta.get("model") or "").strip(),
                "attempt": att,
                "reason": detail,
                **({"scheduled": True} if meta.get("scheduled") is True else {}),
            }
            if stage_id:
                self._ensure_stage(stage_id, "retrying", label=label, detail=detail, attempt=att)
        if label and event in ("start", "retry"):
            self.label = label

    def _set_min_fraction(self, value: float, *, reset_activity: bool = True) -> None:
        val = round(max(0.0, min(0.99, value)), 3)
        if val > self.step_fraction:
            self.step_fraction = val
            if reset_activity:
                self._activity_base = val
                self._activity_count = 0

    def _activity_cap(self) -> float | None:
        """Ceiling for real tool/activity nudges inside the current sub-phase so progress never crosses the next milestone."""
        if self._step_kind == "planning":
            if self._review_round > 0:
                return min(0.96, round(self._activity_base + 0.06, 3))
            if self._spec_written and self.step_fraction < self.SPEC_WORK:
                return 0.22
            if self.step_fraction < 0.62:
                return 0.58
            return None
        if self._step_kind == "task":
            if self.stage in ("", "investigate", "implement"):
                return 0.45
            if self.stage == "build":
                return 0.70
            if self.stage == "test":
                return 0.83
            if self.stage == "acceptance":
                return 0.89
        return None

    def _nudge_activity_progress(self) -> None:
        if self._bookkeeping and self._review_substep in (1, 2):
            cap = 0.40 if self._review_substep == 1 else 0.85
            if self._bookkeeping_fraction < cap:
                base = 0.45 if (self._review_substep == 2 and self._bookkeeping_fraction >= 0.45) else 0.0
                self._bookkeeping_activity += 1
                gain = (cap - base) * (1.0 - 0.82 ** self._bookkeeping_activity)
                self._bookkeeping_fraction = max(self._bookkeeping_fraction, round(base + gain, 3))
            return
        cap = self._activity_cap()
        if cap is None or self.step_fraction >= cap:
            return
        if self._activity_base < self.step_fraction and self._activity_count == 0:
            self._activity_base = self.step_fraction
        self._activity_count += 1
        # Asymptotically approaches `cap` as real tool/activity lines arrive (never hits or crosses the next milestone).
        gain = (cap - self._activity_base) * (1.0 - 0.82 ** self._activity_count)
        self._set_min_fraction(self._activity_base + gain, reset_activity=False)

    def _advance_planning(self, label: str) -> None:
        """Reaching a stage counts only what this run finished before it: a retry that starts at the plan has done nothing yet."""
        if self._step_kind != "planning":
            return
        if label == self.LABELS["SPEC SYNTHESIS"]:
            self._spec_written = True
            self._set_min_fraction(0.04)
        elif label == self.LABELS["RISK ASSESSMENT"] and self._spec_written:
            self._set_min_fraction(0.22)
        elif label == self.LABELS["INTENT GATE"] and self._spec_written:
            self._set_min_fraction(0.27)
        elif label == self.LABELS["EXECUTION PLANNING"] and self._spec_written:
            self._set_min_fraction(self.SPEC_WORK)
        elif label in self.SPEC_DONE_LABELS and self._spec_written:
            self._set_min_fraction(self.SPEC_WORK)
        elif label == self.LABELS["PLAN GATE"]:
            self._plan_reviewed(1)

    def _plan_reviewed(self, round_no: int) -> None:
        """The plan is written and review `round_no` of it is starting. Each further round is half of what was left."""
        if self._step_kind == "planning":
            self._review_round = max(self._review_round, round_no)
            total = self.PLAN_WORK + self.REVIEW_WORK + (self.SPEC_WORK if self._spec_written else 0)
            self._set_min_fraction(round(1 - self.REVIEW_WORK / total * 0.5 ** (round_no - 1), 3))

    def feed(self, chunk: bytes) -> None:
        # PTY reads can split a UTF-8 character or ANSI sequence. Decode complete lines only.
        lines = (self._pending + chunk).replace(b"\r", b"\n").split(b"\n")
        self._pending = lines.pop()[-16384:]
        for raw in lines:
            line = self.ANSI.sub(b"", raw).decode("utf-8", "replace").strip()
            if review := self.PLAN_REVIEW.search(line):
                self._plan_reviewed(int(review[1]))
            elif self._step_kind == "planning" and self.PLAN_CHECK.search(line):
                self._set_min_fraction(0.64 if self._spec_written else 0.52)
            elif self._step_kind == "planning" and self._review_round > 0 and ("Re-planning with " in line or "YOLO: revising the plan" in line):
                total = self.PLAN_WORK + self.REVIEW_WORK + (self.SPEC_WORK if self._spec_written else 0)
                next_round = 1 - self.REVIEW_WORK / total * 0.5 ** self._review_round
                self._set_min_fraction((self.step_fraction + next_round) / 2)
            header = re.fullmatch(r"=+\s*(.*?)\s*=+", line)
            if header:
                title = re.sub(r"^[^\w]+", "", header[1]).strip()
                if "COVERAGE" in title.upper():
                    self.is_coverage = True
                task = re.fullmatch(r"(SUB[- ]TASK|STEP)\s*(\d+)(?:-(\d+))?/(\d+)(?::\s*(.*))?", title, re.I)
                if task and 0 < int(task[2]) <= int(task[3] or task[2]) <= int(task[4]):
                    kind = "task" if task[1].upper().startswith("SUB") else "step"
                    self._start_step(int(task[2]), int(task[4]), (task[5] or "").strip(), kind,
                                     int(task[3]) if task[3] else None)
                else:
                    phase, _, detail = title.partition(":")
                    phase = phase.strip().replace("_", " ").upper()
                    if self._step_kind == "task" or (phase in ("REVIEW", "VERIFICATION") and self.stage_order):
                        next_stage = self.TASK_STAGES.get(phase, "")
                        if next_stage:
                            if phase.startswith("SKIPPING "):
                                self._transition_stage(next_stage, "skipped", detail=detail.strip())
                            else:
                                self._transition_stage(next_stage, "running", detail=detail.strip())
                        milestone = self.TASK_MILESTONES.get(phase, 0)
                        if milestone > self.step_fraction:
                            self._set_min_fraction(milestone)
                    if phase in self.LABELS:
                        if phase != "AI THINKING" and not self.active:  # on to something else, so nothing is being retried
                            self.retrying, self.retry = False, None
                        self.label = self.LABELS[phase]
                        self.activity = ""
                        self._advance_planning(self.label)
                        if phase == "SPEC SYNTHESIS":
                            self.spec_stage = "Pass A · Spec synthesis"
                        elif phase == "RISK ASSESSMENT":
                            self.spec_stage = "Pass A · Risk & ambiguity assessment"
                        elif phase == "INTENT GATE":
                            self.gate_state = detail.strip().capitalize() or "Evaluating intent gate"
                        elif phase == "EXECUTION PLANNING":
                            self.spec_stage = "Pass B · Execution planning"
                        elif phase == "PLAN GATE":
                            self.gate_state = detail.strip().capitalize() or "Validating plan gate"
                        elif phase == "REPLANNING":
                            self.spec_stage = "Mid-run replanning"
                        elif phase == "ANALYZING FEEDBACK":
                            self.feedback_impact = detail.strip().capitalize() or "Analyzing feedback impact"
                        elif phase == "REFINING":
                            self.spec_stage = "Experience loop · Refining"
                        elif phase == "REFACTORING":
                            self.spec_stage = "Experience loop · Refactoring"
                        elif phase == "REVERTING":
                            self.spec_stage = "Experience loop · Reverting"
                        if phase not in self.TASK_PHASES and not (phase in ("REVIEW", "VERIFICATION") and self.stage_order):
                            self._end_steps()
                            self.task = detail.strip().capitalize()
                            if phase == "REVIEW" and self._bookkeeping:
                                total = max(self._bookkeeping[1], 5)
                                self._bookkeeping = (total, total)
                                self._bookkeeping_fraction = 0.0
                                self._review_substep = 1
                                self._bookkeeping_activity = 0
            else:
                in_sub_runner = self.is_coverage or self.label in (
                    "Running test suite with coverage",
                    "Running tests",
                    "Building project",
                )
                bracket = re.fullmatch(r"\[(\d+)/(\d+)\]\s*(.*)", line)
                # Inside a plan task, a "[3/10]" is a tool's own count, not the job's.
                if bracket and not in_sub_runner and self._step_kind != "task" and 0 < int(bracket[1]) <= int(bracket[2]):
                    desc = bracket[3].strip()
                    if around := next((label for pattern, label in self.WORKER_LINES if pattern.match(desc)), ""):
                        self._end_steps()
                        self.label, self.task, self.activity = around, "", ""
                        target = (int(bracket[1]), int(bracket[2]))
                        if target[1] == 5:
                            self._tasks_share = self.TASKS_SHARE
                        if around == "Reviewing changes":
                            keep = self._bookkeeping_fraction if (self._bookkeeping == target and self._review_substep == 1 and self._bookkeeping_fraction > 0) else 0.0
                            self._bookkeeping = target
                            self._bookkeeping_fraction = max(keep, 0.45) if keep > 0 else 0.0
                            self._review_substep = 2
                        else:
                            self._bookkeeping = target  # still says how far along the run is
                            self._bookkeeping_fraction = 0.0
                            self._review_substep = 0
                        self._bookkeeping_activity = 0
                        continue
                    kind = "planning" if bracket[1] == "1" and desc.startswith(("Planning ", "Fast-tracking a plan")) else "step"
                    self._start_step(int(bracket[1]), int(bracket[2]), desc, kind)

            prog_line = re.fullmatch(r"\[progress\]\s*(\{.*\})", line)
            if prog_line:
                try:
                    prog_meta = json.loads(prog_line[1])
                    if isinstance(prog_meta, dict):
                        self._apply_progress_event(prog_meta)
                except ValueError:
                    pass

            notice = re.fullmatch(r"\[notice\]\s*(.+)", line)
            if notice:  # a finished run can say it only partly did its job
                self.notice = notice[1].strip()[:400]

            spec_line = re.fullmatch(r"\[spec\]\s*(\{.*\})", line)
            if spec_line:
                try:
                    spec_meta = json.loads(spec_line[1])
                    if isinstance(spec_meta, dict):
                        if spec_meta.get("stage"):
                            self.spec_stage = str(spec_meta["stage"]).strip()[:120]
                        if spec_meta.get("depth"):
                            self.planning_depth = str(spec_meta["depth"]).strip()[:40]
                        if spec_meta.get("label"):
                            self.label = str(spec_meta["label"]).strip()[:120]
                            self._advance_planning(self.label)
                except ValueError:
                    pass

            gate_line = re.fullmatch(r"\[gate\]\s*(\{.*\})", line)
            if gate_line:
                try:
                    gate_meta = json.loads(gate_line[1])
                    if isinstance(gate_meta, dict):
                        if gate_meta.get("state"):
                            self.gate_state = str(gate_meta["state"]).strip()[:120]
                            if self.gate_state.lower().startswith("plan gate"):
                                self._advance_planning(self.LABELS["PLAN GATE"])
                            elif self.gate_state.lower().startswith("intent gate"):
                                self._advance_planning(self.LABELS["INTENT GATE"])
                        if gate_meta.get("label"):
                            self.label = str(gate_meta["label"]).strip()[:120]
                except ValueError:
                    pass

            exp_line = re.fullmatch(r"\[experience\]\s*(\{.*\})", line)
            if exp_line:
                try:
                    exp_meta = json.loads(exp_line[1])
                    if isinstance(exp_meta, dict):
                        if exp_meta.get("version"):
                            ver = str(exp_meta["version"]).strip()
                            self.experience_version = ver if ver.startswith("v") else f"v{ver}"
                        if exp_meta.get("impact") or exp_meta.get("feedback_type"):
                            raw_imp = str(exp_meta.get("impact") or exp_meta.get("feedback_type") or "").strip()
                            self.feedback_impact = raw_imp[:120]
                        if exp_meta.get("stage"):
                            self.spec_stage = str(exp_meta["stage"]).strip()[:120]
                        if exp_meta.get("label"):
                            self.label = str(exp_meta["label"]).strip()[:120]
                except ValueError:
                    pass

            planned = re.fullmatch(r"\[suites\]\s*(\[.*\])", line)
            if planned:  # a coverage plan names the suites it will add
                try:
                    self.suites = [str(x) for x in json.loads(planned[1]) if str(x).strip()]
                except ValueError:
                    pass
                self.suite = 0
            elif self.suites and self.label in self.SUITE_PHASES:
                lowered = line.lower()
                for index in range(len(self.suites) - 1, -1, -1):  # newest mention wins, so later suites override earlier ones
                    name = self.suites[index].replace("\\", "/").rsplit("/", 1)[-1].lower()
                    if len(name) >= 3 and name in lowered:
                        self.suite = index + 1
                        break

            scheduled = re.search(r"\bScheduled \S+ group \S+ to (\S+) using", line)
            if scheduled and scheduled[1] not in self.machines:  # the worker machine(s) the job was handed to
                self.machines.append(scheduled[1])

            failure = re.match(r"⚠️\s+(\S+) (?:failed \((.*)|timed out)", line)
            if failure:
                self.failed = [f for f in self.failed if f["model"] != failure[1]] + [{"model": failure[1], "reason": self._reason(failure[2] or "", line)}]

            stalled = re.search(r"\[Stall Notice\] No output received for (\d+)m", line)
            if stalled:
                self.stall = int(stalled[1])

            start = re.search(r"Running LLM \(([^,)]+)(?:,\s*timeout=(\d+)s)?", line)
            if start:
                if self.retry and self.retry.get("scheduled"):
                    self.retry.pop("scheduled")
                model = start[1].strip()
                self.active.append(model)
                self.calls.append({"model": model, "since": time.time(), "timeout": int(start[2]) if start[2] else 0})
                self.stall = 0
                if model not in self.models:
                    self.models.append(model)
                if self.label in self.IDLE_LABELS or self.label.startswith(("Waiting for ", "Reading the model")):
                    self.label = f"Waiting for {model}"
                if self._step_kind == "planning":
                    if self._review_round > 0:
                        self._nudge_activity_progress()
                    elif self._spec_written and self.step_fraction < self.SPEC_WORK:
                        self._set_min_fraction(0.08)
                    elif self._spec_written and self.step_fraction < 0.36:
                        self._set_min_fraction(0.36)
                    elif not self._spec_written and self.step_fraction < 0.08:
                        self._set_min_fraction(0.08)
                elif self._step_kind == "task" and self.stage in ("", "investigate", "implement"):
                    self._set_min_fraction(0.05)
            elif re.search(r"\[output\] Received \d+ chars in [\d.]+s", line):
                if self.active:
                    self.active.pop(0)
                    if self.calls:
                        self.calls.pop(0)
                self.stall = 0
                self.activity = ""
                if self._step_kind == "planning":
                    if self._review_round > 0:
                        total = self.PLAN_WORK + self.REVIEW_WORK + (self.SPEC_WORK if self._spec_written else 0)
                        next_round = 1 - self.REVIEW_WORK / total * 0.5 ** self._review_round
                        self._set_min_fraction((self.step_fraction + next_round) / 2)
                    elif self._spec_written and self.step_fraction < 0.24:
                        self._set_min_fraction(0.24)
                    elif self.step_fraction < 0.62:
                        self._set_min_fraction(0.62 if self._spec_written else 0.50)
                elif self._bookkeeping and self._review_substep in (1, 2):
                    self._bookkeeping_fraction = max(self._bookkeeping_fraction, 0.45 if self._review_substep == 1 else 0.75)
                    self._bookkeeping_activity = 0
                if not self.active:  # the next model answered: that retry is over
                    self.retrying, self.retry = False, None
                if self.label.startswith("Waiting for "):
                    self.label = "Reading the model's answer"
            elif outcome := MODEL_QUOTA.match(line) or failure:
                model = outcome[1]
                if model in self.active:
                    self.active.remove(model)
                    call = next((c for c in self.calls if c["model"] == model), None)
                    if call:
                        self.calls.remove(call)
                self.stall = 0
                self.retrying = True
                prev_att = int((self.retry or {}).get("attempt") or 0) + 1
                self.retry = {
                    "stage": self.stage,
                    "model": model,
                    "attempt": prev_att,
                    "reason": "quota" if MODEL_QUOTA.match(line) else self._reason(failure[2] or "", line),
                }
            elif "Attempting fallback..." in line:
                self.retrying = True
                for model in list(self.active):
                    if model in line or line.startswith(f"⚠️  {model} timed out.") or line.startswith(f"⚠️  {model} failed ("):
                        self.active.remove(model)
                        call = next((c for c in self.calls if c["model"] == model), None)
                        if call:
                            self.calls.remove(call)
                        break
            else:
                using_match = re.search(r"(?:using|Consulting)\s+([a-zA-Z0-9_\-\./]+)\.\.\.", line)
                if using_match:
                    model = using_match[1].strip()
                    if model and model not in self.models and ("/" in model or "." in model or any(k in model for k in ("gpt", "claude", "gemini", "qwen", "deepseek", "nemotron", "codex", "llama"))):
                        self.models.append(model)
                if not header and not notice and not prog_line and not spec_line and not gate_line and not exp_line and not planned:
                    summary = summarize_activity_line(line)
                    if summary:
                        if summary != self.activity:
                            self.activity = summary
                            if self.active and not re.match(r"^\[\d+/\d+\]\s", line):
                                self._nudge_activity_progress()
                        if self.label in self.AI_SUBPHASES or self.label.startswith("Waiting for "):
                            if subphase := _ai_subphase(summary):
                                self.label = subphase

    @staticmethod
    def _reason(detail: str, line: str) -> str:
        """Why a model was given up on, in a few words, from the worker's failure line."""
        if "timed out" in line.split("(")[0]:
            return "timed out"
        message = re.search(r'"message":"([^"]+)"', detail)
        if message:
            return message[1].split(". ")[0].rstrip(".")[:140]
        code = re.search(r"code (\d+)", detail)
        if code:
            return "couldn't start (is it installed?)" if code[1] == "127" else f"exited with code {code[1]}"
        return " ".join(detail.rstrip(") ").split())[:140] or "failed"

    def _bookkeeping_percent(self) -> int:
        """"[4/5] Opening the pull request" has no step row of its own, but three of the five are behind it."""
        if not (self._bookkeeping and 0 < self._bookkeeping[0] <= self._bookkeeping[1]):
            return 0
        return max(0, min(99, round((self._bookkeeping[0] - 1 + self._bookkeeping_fraction) / self._bookkeeping[1] * 100)))

    def _compute_percent(self, running: bool) -> int | None:
        if not running:
            return None
        tasks_total = self.metrics.get("tasks_total")
        tasks_done = self.metrics.get("tasks_done")
        if tasks_total and tasks_done is not None:
            within = self.step_fraction if (self.step and self.step > tasks_done) else 0.0
            by_tasks = max(0, min(99, round(((tasks_done + within) / tasks_total) * self._tasks_share * 100)))
            # The worker's own "[4/4] Implementation successful" says the build is behind it, whatever the task count last said
            # (a run that only reviews has built nothing this time, so its count still reads 0).
            return max(by_tasks, self._bookkeeping_percent())
        if self.step and self.total and 0 < self.step <= self.total:
            completed_steps = self.step - 1
            if self._planned and self.total > 1:
                rest = (1 - self.PLANNING_SHARE) / (self.total - 1)
                share = self.step_fraction * self.PLANNING_SHARE if self.step == 1 else self.PLANNING_SHARE + (completed_steps - 1 + self.step_fraction) * rest
                return max(0, min(99, round(share * 100)))
            return max(0, min(99, round(((completed_steps + self.step_fraction) / self.total) * self._tasks_share * 100)))
        if self._bookkeeping and 0 < self._bookkeeping[0] <= self._bookkeeping[1]:
            return self._bookkeeping_percent()
        if self.stage_order:
            done_count = sum(1 for sid in self.stage_order if self.stages.get(sid, {}).get("status") in ("completed", "skipped"))
            if 0 < done_count < len(self.stage_order):
                return max(0, min(95, round((done_count / len(self.stage_order)) * 100)))
        reqs_total = self.metrics.get("requirements_total")
        reqs_done = self.metrics.get("requirements_verified")
        if reqs_total and reqs_done is not None and reqs_done > 0:
            return max(0, min(99, round((reqs_done / reqs_total) * 100)))
        targets_total = self.metrics.get("build_targets_total")
        targets_done = self.metrics.get("build_targets_done")
        if targets_total and targets_done is not None and targets_done > 0:
            # Finishing build targets inside a multi-phase run (tests, acceptance, UX/code review) must not jump to 99%.
            build_pct = round((targets_done / targets_total) * 40)
            if self.stage in ("", "build"):
                return max(0, min(40, build_pct))
            stage_pct = {"test": 50, "acceptance": 65, "verify": 75, "review": 80}.get(self.stage)
            if stage_pct is not None:
                return stage_pct
            return max(0, min(90, build_pct))
        tests_total = self.metrics.get("tests_total")
        tests_passed = self.metrics.get("tests_passed")
        tests_failed = self.metrics.get("tests_failed") or 0
        if tests_total and tests_passed is not None and (tests_passed + tests_failed) > 0:
            test_pct = round(((tests_passed + tests_failed) / tests_total) * 65)
            return max(0, min(65, test_pct))
        return None

    CREEP_CAP = 0.9  # a slow call can't push its step past this: only the step finishing does

    def _creep(self, now: float) -> None:
        """While a model call runs, move the step along by how long that model's calls usually take (never to done, and
        never without a real history to go by): a long call otherwise leaves the bar standing still."""
        if not (self.typical and (self.step or self._bookkeeping) and self.calls):
            return
        call = self.calls[0]
        try:
            expected = self.typical(call["model"])
        except Exception:
            return
        if not expected or expected <= 0:
            return
        age = max(0.0, now - call["since"])
        if self.step:
            self._set_min_fraction(self.CREEP_CAP * (1.0 - math.exp(-age / expected)), reset_activity=False)
        elif self._bookkeeping:
            cap = 0.42 if self._review_substep == 1 else self.CREEP_CAP
            base = 0.45 if (self._review_substep == 2 and self._bookkeeping_fraction >= 0.45) else 0.0
            crept = round(base + (cap - base) * (1.0 - math.exp(-age / expected)), 3)
            self._bookkeeping_fraction = max(self._bookkeeping_fraction, crept)

    def snapshot(self, running: bool = True, *, frozen: bool = False) -> dict:
        active = self.active if running else []
        now = time.time()
        if running and not frozen:
            self._creep(now)
        calls = [{"model": c["model"], "age": int(now - c["since"]), "timeout": c["timeout"]} for c in self.calls] if running else []
        percent = self._compute_percent(running or frozen)
        shown = getattr(self, "_display_percent", None)
        if frozen:
            percent = shown if shown is not None else percent
        elif running and shown is not None and (percent is None or percent < shown):
            percent = shown  # a retry, another model, or a phase reset doesn't drop the bar backwards or to 0%
        self._display_percent = percent
        return {
            "calls": calls,
            "failed": list(self.failed),
            "stall": self.stall if running else 0,
            "percent": percent,
            "indeterminate": bool(running and not frozen and percent is None),
            "retrying": bool(running and self.retrying),
            **({"retry": dict(self.retry)} if running and self.retry else {}),
            **({"stages": [dict(self.stages[sid]) for sid in self.stage_order if sid in self.stages]} if self.stage_order else {}),
            **({"metrics": dict(self.metrics)} if self.metrics else {}),
            **self._base(active),
        }

    def _base(self, active: list[str]) -> dict:
        out = {"label": self.label, "task": self.task, "step": self.step, "total": self.total, "step_fraction": self.step_fraction,
               "step_kind": self._step_kind, "step_through": self.step_through, "stage": self.stage,
               "notice": self.notice, "machines": list(self.machines), "suites": list(self.suites), "suite": self.suite,
               "models": list(self.models), "active_models": list(dict.fromkeys(active)), "agents": len(active)}
        if self.spec_stage:
            out["spec_stage"] = self.spec_stage
        if self.planning_depth:
            out["planning_depth"] = self.planning_depth
        if self.gate_state:
            out["gate_state"] = self.gate_state
        if self.experience_version:
            out["experience_version"] = self.experience_version
        if self.feedback_impact:
            out["feedback_impact"] = self.feedback_impact
        if self.activity:
            out["activity"] = self.activity
        return out
