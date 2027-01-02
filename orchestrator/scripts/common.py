#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT.parent))

from orchestrator.project_config import PROJECT_CONFIG
from orchestrator.test_results import parse_dotnet_output

# Runs started from the web app have a pseudo-terminal (so output streams with colours and progress), which makes
# sys.stdin.isatty() true. Nobody is at that terminal, though: the web app sets this, and every question must then go
# to the app (a job's Answer card, a form) instead of waiting for keys that will never come.
NONINTERACTIVE_ENV = "ORCHESTRATOR_NONINTERACTIVE"


def web_run() -> bool:
    """Started from the web app: nobody will type anything, whatever stdin looks like."""
    return os.environ.get(NONINTERACTIVE_ENV) == "1"


def interactive() -> bool:
    """A person is at a terminal to answer prompts. (Piped input, as tests and scripts use, isn't a person.)"""
    return not web_run() and sys.stdin.isatty()


def _plain(text: object) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", str(text or "")).strip()


def no_terminal_answer(prompt: object = "") -> str:
    """What a prompt gets in a run nobody can type into. "Press Enter to continue" pauses return at once; anything else
    behaves like closed input (EOFError, which prompts already treat as "pause and ask later"), after saying why."""
    text = _plain(prompt)
    if re.search(r"\b(tap|press|hit)\s+enter\b", text, re.I):
        return ""
    print(f"\n[{text or 'This step asks for input'}] needs an answer typed in a terminal, which a run started from the "
          "web app can't give. Questions for you appear on the job's page instead.", flush=True)
    raise EOFError("no terminal to answer from")


if os.environ.get(NONINTERACTIVE_ENV) == "1":  # covers every input()/getpass() in the scripts, including older ones
    import builtins
    import getpass as _getpass
    builtins.input = no_terminal_answer
    _getpass.getpass = lambda prompt="Password: ", stream=None: no_terminal_answer(prompt)

ROOT = PROJECT_CONFIG.root
ORCHESTRATOR_DIR = PACKAGE_ROOT
ORCHESTRATOR_RUNTIME_DIR = PROJECT_CONFIG.runtime_dir
CONFIG_DIR = ORCHESTRATOR_RUNTIME_DIR / "config"
JOBS_DIR = ORCHESTRATOR_RUNTIME_DIR / "jobs"
INBOX_DIR = JOBS_DIR / "inbox"
ARCHIVE_DIR = JOBS_DIR / "archive"
LOGS_DIR = ORCHESTRATOR_RUNTIME_DIR / "logs"
OUTPUT_DIR = ORCHESTRATOR_RUNTIME_DIR / "output"
STATE_DIR = ORCHESTRATOR_RUNTIME_DIR / "state"
MACHINE_STATE_DIR = STATE_DIR / "machines"
PROMPTS_DIR = PROJECT_CONFIG.prompts_dir
DOCS_DIR = ROOT / "docs"

# Force line-buffering for stdout/stderr to ensure interactive scripts work well over pipes/subprocesses
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
except:
    pass

for p in [CONFIG_DIR, JOBS_DIR, INBOX_DIR, ARCHIVE_DIR, LOGS_DIR, OUTPUT_DIR, STATE_DIR, MACHINE_STATE_DIR]:
    p.mkdir(parents=True, exist_ok=True)

# Values a secrets file holds before anyone fills it in. Loaded, they'd override a real sign-in: an ANTHROPIC_API_KEY of
# "your_anthropic_api_key_here" makes Claude refuse its claude.ai login with "Invalid API key".
_PLACEHOLDER = re.compile(r"(?:your|my)[_-].*|.*[_-]here|change[_-]?me|replace[_-]?me.*|placeholder|todo|x{3,}|<[^>]*>|\.\.\.|null|none", re.I)


def secret_value_usable(value: str) -> bool:
    """False for an empty value, a placeholder, or one only a shell could work out ($(...), ${...}, $NAME, backticks)."""
    return bool(value) and not _PLACEHOLDER.fullmatch(value) and not re.search(r"\$\(|\$\{|\$[A-Za-z_]|`", value)


def load_secrets():
    """Loads environment variables from .secrets/project-secrets.zsh or .env if present. Placeholders and values that
    need a shell to expand are left out (see secret_value_usable)."""
    secrets_paths = [
        ROOT / ".secrets" / "project-secrets.zsh",
        ORCHESTRATOR_RUNTIME_DIR / ".env",
        ROOT / ".env"
    ]
    for sp in secrets_paths:
        if sp.exists():
            try:
                content = sp.read_text(encoding="utf-8")
                for line in content.splitlines():
                    line = line.strip()
                    if line.startswith("export "):
                        line = line[7:].strip()
                    if "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'\"")
                        if k and k not in os.environ and secret_value_usable(v):
                            os.environ[k] = v
            except Exception:
                pass

load_secrets()

def ensure_keychain_unlocked(prompt_if_missing: bool = False) -> tuple[bool, str]:
    """Ensures macOS login keychain is unlocked using KEYCHAIN_PASSWORD if present or prompting upfront if required."""
    load_secrets()
    pwd = os.environ.get("KEYCHAIN_PASSWORD")
    keychain_path = os.path.expanduser("~/Library/Keychains/login.keychain-db")
    if not os.path.exists(keychain_path):
        keychain_path = os.path.expanduser("~/Library/Keychains/login.keychain")
    
    if pwd:
        res = subprocess.run(
            ["security", "unlock-keychain", "-p", pwd, keychain_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True
        )
        if res.returncode == 0:
            subprocess.run(
                ["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", pwd, keychain_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            return True, "Keychain unlocked successfully using saved KEYCHAIN_PASSWORD."
        else:
            err = res.stderr.strip() or "Invalid password"
            return False, f"Failed to unlock keychain with saved password: {err}"
    
    # Check if already unlocked
    res = subprocess.run(
        ["security", "show-keychain-info", keychain_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True
    )
    if res.returncode == 0:
        return True, "Keychain is already unlocked."
        
    if prompt_if_missing and web_run():
        return False, ("The macOS login keychain is locked. Unlock it on the Mac (log in, or run "
                       "`security unlock-keychain`), then try again.")
    if prompt_if_missing:
        print("\n\033[1;93m🔑 macOS Login Keychain is locked.\033[0m")
        print("\033[90mTo avoid pausing or failing during build archiving/distribution, please enter your keychain password now:\033[0m")
        import getpass
        try:
            input_pwd = getpass.getpass("Keychain Password: ")
        except Exception:
            input_pwd = ""
        
        if input_pwd:
            res = subprocess.run(
                ["security", "unlock-keychain", "-p", input_pwd, keychain_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True
            )
            if res.returncode == 0:
                subprocess.run(
                    ["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", input_pwd, keychain_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                secrets_path = ROOT / ".secrets" / "project-secrets.zsh"
                secrets_path.parent.mkdir(parents=True, exist_ok=True)
                content = secrets_path.read_text(encoding="utf-8") if secrets_path.exists() else ""
                lines = [l for l in content.splitlines() if "KEYCHAIN_PASSWORD=" not in l]
                lines.append(f'export KEYCHAIN_PASSWORD="{input_pwd}"')
                secrets_path.write_text("\n".join(lines) + "\n")
                os.environ["KEYCHAIN_PASSWORD"] = input_pwd
                return True, "Keychain unlocked and password saved for headless builds."
            else:
                return False, "Provided password failed to unlock keychain."
                
    return False, "Keychain is locked and KEYCHAIN_PASSWORD is not configured."

def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")

def format_log_path(path_str: str) -> str:
    """Formats a path string with a timestamp (YYYYMMDD-HHMMSS or YYYY-MM-DD_HH-MM-SS or variants) to be more readable."""
    # Match hyphenated/underscored timestamps: YYYY-MM-DD[-_T]HH-MM-SS or YYYY-MM-DD[-_T]HH:MM:SS
    pattern_sep = r"(\d{4})-(\d{2})-(\d{2})[-_T](\d{2})[-:](\d{2})[-:](\d{2})"
    # Match compact timestamps: YYYYMMDD[-T]HHMMSS
    pattern_compact = r"(\d{4})(\d{2})(\d{2})[-T](\d{2})(\d{2})(\d{2})"
    
    def replacement(m):
        # Format as YYYY-MM-DD HH:MM:SS
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)} {m.group(4)}:{m.group(5)}:{m.group(6)}"
    
    res = re.sub(pattern_sep, replacement, path_str)
    return re.sub(pattern_compact, replacement, res)

def now_iso() -> str:
    return datetime.now().isoformat()


# YOLO autoresponses: in a YOLO job nobody is waiting to answer, so when the planner or builder stops to ask, Orchestrator
# answers for the person (decide from the requirements, the architecture and the code, note the assumption, carry on), up to
# MAX_AUTO_RESPONSES times a job; after that the job pauses for a person, so a model that keeps asking can't loop. Each one is
# kept in the job's clarification history marked "auto", and the job page lists them.
MAX_AUTO_RESPONSES = 3
AUTO_ANSWER = ("Nobody is available to answer (this job runs in YOLO mode), so decide for yourself. Choose the option that best "
               "fits the product requirements, the architecture and the existing code; prefer the smallest change that meets the "
               "goal; write the assumption you made in your summary; and carry on until the task is finished.")
AUTO_CONTINUE = "Yes, carry on and finish the task. Nobody is available to answer (this job runs in YOLO mode)."


def is_yolo_job(job: dict[str, Any]) -> bool:
    return bool(job.get("yolo") or job.get("is_yolo"))


def auto_answer(question: str) -> str:
    """The answer Orchestrator gives a YOLO job's question: "carry on" to a should-I-continue, otherwise decide and note it."""
    low = str(question or "").lower()
    asks_to_continue = re.search(r"\b(?:should i|shall i|do you want me to|would you like me to|may i|can i)\s+(?:continue|proceed|go ahead|keep going|carry on|finish)", low)
    return AUTO_CONTINUE if asks_to_continue else AUTO_ANSWER


def can_autorespond(job: dict[str, Any]) -> bool:
    """A YOLO job that hasn't used up its autoresponses (answers routed by kind, below, don't count against them)."""
    return is_yolo_job(job) and len([e for e in job.get("clarification_history") or []
                                     if isinstance(e, dict) and e.get("auto") and not e.get("routed")]) < MAX_AUTO_RESPONSES


# ---- Questions routed by kind (persistent execution, slice 1: docs/superpowers/specs/2026-12-01-persistent-execution-design.md)
# An agent's question doesn't always need a person. Asking permission to go on, or for someone to test by hand, is answered
# "carry on" (Orchestrator runs the build and tests itself); a technical choice the code can settle is the agent's to make. A
# decision that is high-impact or costly to reverse (risk_engine.classify_decision_risk) always goes to the person, in YOLO
# too. Anything else is as before: the person, or YOLO's autoresponse. Routed answers have their own budget, and a question
# already answered that way goes to the person rather than being answered again.
MAX_ROUTED_ANSWERS = 5
ROUTE_PERMISSION = re.compile(
    r"\b(?:should|shall|may|can|could)\s+i\s+(?:now\s+|then\s+)?(?:continue|proceed|go\s+ahead|start|begin|implement|apply|make\s+(?:these|the|this)|"
    r"keep\s+going|carry\s+on|finish|move\s+on|do\s+(?:that|this|it))"
    r"|\b(?:do|would)\s+you\s+(?:want|like)\s+me\s+to\s+(?:continue|proceed|go\s+ahead|implement|apply|start|finish|carry\s+on|make|do)"
    r"|\blet\s+me\s+know\s+(?:if|whether)\s+(?:i\s+should|you(?:'d|\s+would)\s+like\s+me\s+to)\s+(?:continue|proceed|go\s+ahead)"
    r"|\b(?:is\s+it|would\s+it\s+be)\s+(?:ok|okay|alright|fine)\s+(?:if\s+i|to)\s+(?:proceed|continue|go\s+ahead|implement)"
    r"|\bshall\s+we\s+(?:continue|proceed)|\bready\s+to\s+proceed\b|\bproceed\s+with\s+(?:the\s+)?(?:implementation|changes|plan)\s*\?", re.I)
ROUTE_EVIDENCE = re.compile(
    r"\b(?:can|could|would)\s+you\s+(?:please\s+)?(?:test|try|verify|check|confirm|run|validate)\b"
    r"|\bmanual(?:ly)?\s+(?:test|testing|verification|check|qa)\b|\b(?:test|verify|check)\s+(?:it\s+|this\s+)?manually\b"
    r"|\bplease\s+(?:test|verify|confirm|try\s+it)\b|\bon\s+(?:a|your|the)\s+(?:real\s+)?(?:device|phone|simulator|emulator)\b", re.I)
ROUTE_TECHNICAL = re.compile(
    r"\b(?:which|what)\s+(?:file|files|module|function|method|class|helper|name|naming|library|pattern|approach|test\s+framework|"
    r"data\s+structure|folder|directory)\b|\bshould\s+i\s+(?:use|reuse|create|add|put|name|extract|refactor|split|write)\b"
    r"|\b(?:existing|already\s+exist|current\s+implementation|reuse)\b", re.I)
ROUTED_ANSWERS = {
    "permission": "Yes: carry on and finish the task. You don't need permission to do what the plan asks; stop only if something "
                  "outside the plan or a decision only a person can make comes up.",
    "evidence": "Carry on and finish the task: Orchestrator builds the project and runs its tests when you're done. Write anything "
                "that only a person can check (on a device, by eye) in your summary instead of waiting for it.",
    "technical": "Decide this yourself from the existing code, the approved architecture and the plan: prefer the pattern the code "
                 "already uses and the smallest change that meets the task, note the choice in your summary, and carry on.",
}


def _question_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))[:300]


def route_question(question: str, root: Path | None = None) -> dict[str, Any]:
    """{"kind", "action": continue | decide | ask, "answer", "material"} for an agent's question. Product, authorization,
    privacy, pricing and other high-impact decisions are "product" and always ask the person. A decision that's only costly
    to reverse (a schema, an API) is "architecture": the Senior Architect is asked first (answer_without_person). A
    technical choice is the agent's, told what the repository already has (risk_engine.investigate_decision_in_repo)."""
    from orchestrator import risk_engine
    text = str(question or "")
    risk = risk_engine.classify_decision_risk({"question": text})
    if risk.get("impact") == "high":
        return {"kind": "product", "action": "ask", "answer": "", "material": True}
    if risk.get("reversibility") == "costly":
        return {"kind": "architecture", "action": "ask", "answer": "", "material": True}
    if ROUTE_PERMISSION.search(text):
        return {"kind": "permission", "action": "continue", "answer": ROUTED_ANSWERS["permission"], "material": False}
    if ROUTE_EVIDENCE.search(text):
        return {"kind": "evidence", "action": "continue", "answer": ROUTED_ANSWERS["evidence"], "material": False}
    if ROUTE_TECHNICAL.search(text) or risk.get("resolvable_by") == "repo_inspection":
        answer = ROUTED_ANSWERS["technical"]
        try:  # what the repository already has that bears on it: reuse before inventing
            found = risk_engine.investigate_decision_in_repo({"question": text}, root) if root else None
        except Exception:
            found = None
        if found and found.get("finding"):
            answer += f" {found['finding']}."
        return {"kind": "technical", "action": "decide", "answer": answer, "material": False}
    return {"kind": "question", "action": "ask", "answer": "", "material": False}


def answer_without_person(job: dict[str, Any], question: str, asker: str, *, root: Path | None = None,
                          architect: Callable[[str], dict[str, Any] | None] | None = None) -> str | None:
    """The answer to an agent's question that doesn't need the person (route_question, then YOLO's autoresponse), recorded on
    the job; None when the person must answer. Bounded: MAX_ROUTED_ANSWERS routed answers a job, and never the same question
    twice; a material decision never gets an automatic answer, in YOLO either."""
    route = route_question(question, root)
    history = [e for e in job.get("clarification_history") or [] if isinstance(e, dict)]
    routed = [e for e in history if e.get("routed")]
    seen = {_question_key(e.get("question")) for e in routed}
    fresh = len(routed) < MAX_ROUTED_ANSWERS and _question_key(question) not in seen

    def routed_answer(kind: str, answer: str) -> str:
        record_clarification(job, question, answer)
        job["clarification_history"][-1].update(auto=True, asker=asker, routed=kind)
        print(f"\n↪️  The {asker} asked \"{str(question)[:200]}\" ({kind}): answered without stopping. \"{answer[:120]}…\"\n", flush=True)
        return answer

    if route["action"] != "ask" and fresh:
        return routed_answer(route["kind"], route["answer"])
    if route["kind"] == "architecture" and fresh and architect is not None:
        # costly to reverse but not a product matter: the Senior Architect decides if it can, before the person is asked
        try:
            said = architect(question) or {}
        except Exception as exc:  # no architect, or its reply couldn't be read: the person, as before
            print(f"      - The Senior Architect couldn't be asked ({exc}).", flush=True)
            said = {}
        if said.get("decide") and str(said.get("answer") or "").strip():
            return routed_answer("architect", f"The Senior Architect decided: {str(said['answer']).strip()[:1500]}")
    if route["material"]:
        print(f"\n⏸️  A {route['kind']} decision that is high-impact or costly to reverse: waiting for you.\n", flush=True)
        return None
    return autorespond(job, question, asker) if can_autorespond(job) else None


def autorespond(job: dict[str, Any], question: str, asker: str) -> str:
    """Answers a YOLO job's question for the person, records it (marked auto, with who asked) and returns the answer."""
    answer = auto_answer(question)
    record_clarification(job, question, answer)
    job["clarification_history"][-1].update(auto=True, asker=asker)
    print(f"\n🤖 YOLO autoresponse ({len([e for e in job['clarification_history'] if e.get('auto')])} of {MAX_AUTO_RESPONSES}): "
          f"the {asker} asked \"{str(question)[:200]}\". Answered: \"{answer}\"\n", flush=True)
    return answer


def record_clarification(job: dict[str, Any], question: str, answer: str) -> dict[str, Any]:
    """Records a clarification Q&A entry into the job's persistent history and clears the active question."""
    if not isinstance(job, dict):
        return job
    entry: dict[str, Any] = {
        "question": question.strip() if isinstance(question, str) else str(question),
        "answer": answer.strip() if isinstance(answer, str) else str(answer),
        "timestamp": now_iso(),
    }
    if job.get("clarification_asked_at"):
        entry["asked_at"] = job["clarification_asked_at"]
    if job.get("clarification_run_id"):
        entry["run_id"] = job["clarification_run_id"]
    if job.get("clarification_asker"):
        entry["asker"] = job["clarification_asker"]
    history = job.setdefault("clarification_history", [])
    history.append(entry)
    job["human_clarification_question"] = None
    job.pop("clarification_asked_at", None)
    job.pop("clarification_run_id", None)
    job["last_error"] = None
    job["updated_at"] = now_iso()
    return job


def format_clarification_history(history: list[dict[str, Any]]) -> str:
    """Formats clarification history as markdown for injecting into LLM prompts."""
    if not history:
        return ""
    lines = ["### User Clarifications & Technical Decisions"]
    for idx, item in enumerate(history, 1):
        q = item.get("question", "")
        a = item.get("answer", "")
        lines.append(f"{idx}. **Question**: {q}")
        lines.append(f"   **Answer / Decision**: {a}")
    return "\n".join(lines)


def record_interactive_investigation(
    job: dict[str, Any],
    tool: str,
    cli_key: str,
    duration: str,
    notes: str = "",
    new_commits: list[str] | None = None,
    duration_seconds: int = 0,
) -> dict[str, Any]:
    """Records an interactive AI CLI session and developer notes into the job and persists an investigations markdown log."""
    ts = now_iso()
    new_commits_list = list(new_commits or [])
    notes_clean = notes.strip() if isinstance(notes, str) else ""

    session_entry = {
        "tool": tool,
        "cli_key": cli_key,
        "timestamp": ts,
        "duration": duration,
        "duration_seconds": duration_seconds,
        "notes": notes_clean,
        "new_commits": new_commits_list,
    }
    investigations = job.setdefault("interactive_investigations", [])
    investigations.append(session_entry)

    if notes_clean:
        notes_list = job.setdefault("investigation_notes", [])
        notes_list.append({
            "tool": tool,
            "note": notes_clean,
            "timestamp": ts,
            "commits": new_commits_list,
        })

    # Record into llm_sessions
    import time
    session_id = f"cli-{cli_key}-{int(time.time())}"
    job.setdefault("llm_sessions", []).append({
        "id": session_id,
        "model": tool,
        "timestamp": ts,
        "tool": cli_key,
    })

    job["updated_at"] = ts

    # Write to .orchestrator/output/<job_id>/investigations.md
    job_id = job.get("job_id")
    if job_id:
        out_dir = OUTPUT_DIR / job_id
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            inv_file = out_dir / "investigations.md"

            issue_num = job.get("issue_number", "")
            title = job.get("title", "")

            md_lines = [
                f"# Interactive Investigation Log for Job #{issue_num}: {title}",
                f"**Job ID**: `{job_id}`",
                f"**Updated**: {ts}",
                "",
            ]
            for idx, item in enumerate(investigations, 1):
                i_tool = item.get("tool", "AI CLI")
                i_dur = item.get("duration", "")
                i_ts = item.get("timestamp", "")
                i_notes = item.get("notes", "") or item.get("note", "")
                i_commits = item.get("new_commits", [])

                md_lines.append(f"## Session {idx}: {i_tool} ({i_ts[:16].replace('T', ' ') if i_ts else 'N/A'})")
                if i_dur:
                    md_lines.append(f"- **Duration**: {i_dur}")
                md_lines.append(f"- **Notes / Findings**: {i_notes if i_notes else '(No notes captured)'}")
                if i_commits:
                    md_lines.append(f"- **Commits Made**:")
                    for c in i_commits:
                        md_lines.append(f"  - `{c}`")
                md_lines.append("")

            inv_file.write_text("\n".join(md_lines), encoding="utf-8")
        except Exception:
            pass

    return job


def format_investigation_history(job_or_investigations: dict[str, Any] | list[dict[str, Any]] | None) -> str:
    """Formats interactive investigation sessions and developer notes as markdown for injecting into LLM prompts and briefs."""
    if not job_or_investigations:
        return ""

    if isinstance(job_or_investigations, dict):
        investigations = job_or_investigations.get("interactive_investigations", [])
        notes = job_or_investigations.get("investigation_notes", [])
    elif isinstance(job_or_investigations, list):
        investigations = job_or_investigations
        notes = []
    else:
        return ""

    if not investigations and not notes:
        return ""

    lines = ["### 🔍 Interactive Investigation Findings & CLI Notes"]
    if investigations:
        for idx, inv in enumerate(investigations, 1):
            tool = inv.get("tool") or inv.get("cli_key", "AI CLI")
            ts = inv.get("timestamp", "")
            duration = inv.get("duration", "")
            meta_parts = [tool]
            if duration:
                meta_parts.append(duration)
            if ts:
                meta_parts.append(ts[:16].replace("T", " "))
            header = f"{idx}. **{' | '.join(meta_parts)}**"
            lines.append(header)

            note_content = inv.get("notes") or inv.get("note")
            if note_content:
                lines.append(f"   - **Findings/Notes**: {note_content}")

            commits = inv.get("new_commits", [])
            if commits:
                lines.append(f"   - **Commits Made**:")
                for c in commits:
                    lines.append(f"     - `{c}`")
    elif notes:
        for idx, item in enumerate(notes, 1):
            if isinstance(item, dict):
                tool = item.get("tool", "AI CLI")
                note_text = item.get("note", "")
                ts = item.get("timestamp", "")
                prefix = f"{idx}. **{tool}**"
                if ts:
                    prefix += f" ({ts[:16].replace('T', ' ')})"
                lines.append(f"{prefix}: {note_text}")
                commits = item.get("commits", [])
                if commits:
                    for c in commits:
                        lines.append(f"   - Commit: `{c}`")
            else:
                lines.append(f"{idx}. {item}")

    return "\n".join(lines)


def count_created_tests_in_diff(branch: str | None, base: str = "main") -> int:
    """Counts newly added test methods or @Test functions in the job branch."""
    if not branch:
        return 0
    try:
        res = subprocess.run(
            ["git", "diff", f"{base}...{branch}", "-U0"],
            capture_output=True,
            text=True,
            cwd=str(ROOT)
        )
        if res.returncode != 0:
            return 0
        count = 0
        for line in res.stdout.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                stripped = line[1:].strip()
                # Swift test function, Python test function, or swift-testing @Test
                if (stripped.startswith("func test") or
                    stripped.startswith("func Test") or
                    stripped.startswith("def test_") or
                    stripped.startswith("@Test")):
                    count += 1
        return count
    except Exception:
        return 0


def parse_test_output(test_output_text: str) -> dict[str, Any]:
    """Parses unit test execution output (Swift SPM, xcodebuild, xcbeautify, unittest, pytest) for counts and failures."""
    if not test_output_text:
        return {
            "total_run": 0,
            "passed_count": 0,
            "failed_count": 0,
            "failing_tests": [],
        }

    total = 0
    failed = 0
    failing_tests: list[str] = []

    # 1. Swift SPM / xcodebuild format: 'Executed 14 tests, with 2 failures'
    spm_match = re.search(r"Executed (\d+) tests?, with (\d+) failures?", test_output_text)
    if spm_match:
        total = int(spm_match.group(1))
        failed = int(spm_match.group(2))

    # 1b. dotnet test: 'Failed!  - Failed: 2, Passed: 387, Skipped: 0, Total: 389' (one line per test project)
    if total == 0:
        dotnet = parse_dotnet_output(test_output_text)
        if dotnet:
            total, failed = dotnet["total_run"], dotnet["failed_count"]
            failing_tests.extend(dotnet["failing_tests"])

    # 2. Python unittest / pytest format: 'Ran 55 tests in 1.845s'
    unit_match = re.search(r"Ran (\d+) tests?", test_output_text)
    if unit_match and total == 0:
        total = int(unit_match.group(1))
        fail_match = re.search(r"FAILED \((?:failures=(\d+))?(?:,\s*)?(?:errors=(\d+))?\)", test_output_text)
        if fail_match:
            failed = int(fail_match.group(1) or 0) + int(fail_match.group(2) or 0)

    # 3. Extract individual failing test names
    # Swift / Xcode pattern: Test Case '-[PackageTests.ViewModelTests testMethod]' failed
    for m in re.finditer(r"Test [Cc]ase '(?:-\[)?([^\s'\]]+)(?:\s+([^\s'\]]+))?\]?' failed", test_output_text):
        cls_name = m.group(1)
        mth_name = m.group(2)
        full_name = f"{cls_name}.{mth_name}" if mth_name else cls_name
        parts = full_name.split(".")
        clean_name = ".".join(parts[-2:]) if len(parts) >= 2 else full_name
        if clean_name not in failing_tests:
            failing_tests.append(clean_name)

    # xcbeautify / emoji failing patterns: ✖ -[PackageTests.ViewModelTests testMethod] or ❌ Class.testMethod
    for m in re.finditer(r"(?:✖|❌|Failing)\s+(?:-\[)?([^\s,\]]+)(?:\s+([^\s,\]]+))?\]?", test_output_text):
        cls_name = m.group(1)
        mth_name = m.group(2)
        full_name = f"{cls_name}.{mth_name}" if mth_name else cls_name
        parts = full_name.split(".")
        clean_name = ".".join(parts[-2:]) if len(parts) >= 2 else full_name
        if clean_name not in failing_tests:
            failing_tests.append(clean_name)

    # Swift Testing pattern: Test "testMethod()" failed or ✘ Test "testMethod()" failed
    for m in re.finditer(r'(?:✘\s+)?Test "(?:-\[)?([^"]+)" failed', test_output_text):
        name = m.group(1).replace("()", "").strip()
        parts = name.split(".")
        clean_name = ".".join(parts[-2:]) if len(parts) >= 2 else name
        if clean_name not in failing_tests:
            failing_tests.append(clean_name)

    # Python unittest pattern: FAIL: test_feature (test_file.TestCase)
    for m in re.finditer(r"(?:FAIL|ERROR): ([^\s]+)(?: \(([^\)]+)\))?", test_output_text):
        mth = m.group(1)
        cls_info = m.group(2)
        if cls_info:
            parts = cls_info.split(".")
            if len(parts) >= 2 and parts[-1] == mth:
                cls_name = parts[-2]
            else:
                cls_name = parts[-1]
            name = f"{cls_name}.{mth}"
        else:
            name = mth
        if name not in failing_tests:
            failing_tests.append(name)

    # If failed count wasn't parsed from summary line but failing_tests were found
    if failed == 0 and failing_tests:
        failed = len(failing_tests)
        if total < failed:
            total = failed

    # If total is still 0, count passes from line-by-line matches
    if total == 0:
        pass_count = len(re.findall(r"(?:Test [Cc]ase '?[^\n']+'?\s+passed|✔\s+[^\n]+|Passing\s+[^\n]+|Test \"[^\"]+\" passed)", test_output_text))
        if pass_count > 0 or failed > 0:
            total = pass_count + failed

    passed = max(0, total - failed)

    return {
        "total_run": total,
        "passed_count": passed,
        "failed_count": failed,
        "failing_tests": failing_tests,
    }


def get_job_test_summary(job: dict[str, Any]) -> dict[str, Any]:
    """Derives a comprehensive test metrics summary for a job."""
    branch = job.get("branch")
    base = job.get("base_branch", "main")
    created_count = job.get("created_test_count")
    if created_count is None:
        created_count = count_created_tests_in_diff(branch, base)

    recs = job.get("plan", {}).get("test_recommendations", [])
    planned_count = len(recs) if isinstance(recs, list) else 0

    job_id = job.get("job_id", "")
    out_dir = OUTPUT_DIR / job_id if job_id else None

    # Check cached summary first
    cached = job.get("test_summary")
    if cached and isinstance(cached, dict):
        total_run = cached.get("total_run", 0)
        passed_count = cached.get("passed_count", 0)
        failed_count = cached.get("failed_count", 0)
        failing_tests = list(cached.get("failing_tests", []))
        build_ok = cached.get("build_ok", True)
        tests_ok = cached.get("tests_ok", failed_count == 0)
    else:
        total_run = 0
        passed_count = 0
        failed_count = 0
        failing_tests = []
        build_ok = True
        tests_ok = True

        # Check debug history
        debug_history = job.get("debug_history", [])
        if debug_history:
            last = debug_history[-1]
            res = last.get("result")
            if isinstance(res, dict):
                build_ok = res.get("build_ok", True)
                tests_ok = res.get("tests_ok", True)

        # Parse test.log if available
        if out_dir and out_dir.exists():
            test_log = out_dir / "test.log"
            build_log = out_dir / "build.log"
            if build_log.exists():
                b_text = build_log.read_text(encoding="utf-8", errors="replace")
                if "** BUILD FAILED **" in b_text or ("error:" in b_text and "** BUILD SUCCEEDED **" not in b_text):
                    build_ok = False
            if test_log.exists():
                parsed = parse_test_output(test_log.read_text(encoding="utf-8", errors="replace"))
                total_run = parsed["total_run"]
                passed_count = parsed["passed_count"]
                failed_count = parsed["failed_count"]
                failing_tests = parsed["failing_tests"]
                if job.get("test_status") == "passed" and job.get("already_failing_tests"):
                    failed_count, failing_tests = 0, []  # the log's failures were there before this job (already_failing)
                if failed_count > 0:
                    tests_ok = False

    # Derive overall status
    job_status = job.get("status", "planned")
    if not build_ok or job.get("last_error_type") == "build":
        status_label = "build-failed"
    elif failed_count > 0 or not tests_ok:
        status_label = "failing"
    elif total_run > 0 and failed_count == 0:
        status_label = "passing"
    elif job_status in ["review-needed", "completed"]:
        status_label = "passing"
    elif job_status == "debugging":
        status_label = "failing"
    elif job_status in ["planned", "scheduled", "designing"]:
        status_label = "pending"
    else:
        status_label = "untested"

    return {
        "created_count": created_count,
        "planned_count": planned_count,
        "status": status_label,
        "total_run": total_run,
        "passed_count": passed_count,
        "failed_count": failed_count,
        "failing_tests": failing_tests,
        "build_ok": build_ok,
        "tests_ok": tests_ok,
    }


def analyze_debug_loop_convergence(
    job: dict[str, Any],
    current_test_summary: dict[str, Any] | None = None
) -> dict[str, Any]:
    """
    Analyzes multi-iteration debug history to detect convergence, stagnation,
    and oscillation/ping-pong loops dynamically without relying solely on a fixed iteration cap.
    """
    raw_history = job.get("debug_history", []) if isinstance(job, dict) else []
    if not isinstance(raw_history, list):
        raw_history = []
    reset_at = job.get("debug_convergence_reset_at") if isinstance(job, dict) else 0
    if isinstance(reset_at, int) and not isinstance(reset_at, bool) and 0 < reset_at <= len(raw_history):
        raw_history = raw_history[reset_at:]

    def _is_aborted(entry: dict[str, Any]) -> bool:
        res = entry.get("result")
        return res == "aborted" or (isinstance(res, dict) and bool(res.get("aborted")))

    # Ignore infrastructure-aborted attempts and collapse any corrupted duplicate entries with the same iteration number
    # (keeping the resolved entry over a stale pending duplicate).
    history: list[dict[str, Any]] = []
    seen_iter_pos: dict[int, int] = {}
    for entry in raw_history:
        if not isinstance(entry, dict) or _is_aborted(entry):
            continue
        it = entry.get("iteration")
        if isinstance(it, int) and not isinstance(it, bool):
            if it in seen_iter_pos:
                prev = history[seen_iter_pos[it]]
                if prev.get("result") in ("pending", None) and isinstance(entry.get("result"), dict):
                    history[seen_iter_pos[it]] = entry
                continue
            seen_iter_pos[it] = len(history)
        history.append(entry)

    completed_trials = [t for t in history if t.get("result") not in ("pending", None)]
    
    if not completed_trials and not history:
        return {
            "health": "ready",
            "health_badge": "\033[93m⏳ READY\033[0m",
            "description": "Ready for initial debug attempt",
            "is_stuck": False,
            "failing_tests_delta": 0,
            "stagnant_streak": 0,
            "oscillation_detected": False,
            "recommended_action": "proceed",
        }

    # 1. Track Failing Tests Delta across trials
    failing_counts = []
    failing_sets = []
    for t in completed_trials:
        res = t.get("result")
        if isinstance(res, dict):
            fts = res.get("failing_tests")
            if fts is not None:
                failing_sets.append(set(fts))
                failing_counts.append(len(fts))
            elif res.get("tests_ok") is False:
                failing_counts.append(1)
            elif res.get("tests_ok") is True:
                failing_counts.append(0)
    
    # What the attempts themselves recorded: a summary with no failing-test list says nothing about progress.
    attempt_counts, attempt_sets = list(failing_counts), list(failing_sets)

    if current_test_summary and current_test_summary.get("failing_tests") is not None:
        curr_fts = set(current_test_summary["failing_tests"])
        if not failing_sets or failing_sets[-1] != curr_fts:
            failing_sets.append(curr_fts)
            failing_counts.append(len(curr_fts))

    # 2. Check for Stagnant Failure Streak (same failure set consecutively)
    stagnant_streak = 0
    if len(failing_sets) >= 2:
        last_set = failing_sets[-1]
        for s in reversed(failing_sets[:-1]):
            if s and s == last_set:
                stagnant_streak += 1
            else:
                break

    # 3. Check for Oscillation / Ping-Pong loops (Hypotheses, actions, or diff hashes)
    hypotheses = [
        (
            t.get("iteration") if isinstance(t.get("iteration"), int) and not isinstance(t.get("iteration"), bool) else pos,
            (t.get("hypothesis") or "").strip().lower(),
        )
        for pos, t in enumerate(history, 1)
        if t.get("hypothesis")
    ]
    diff_hashes = [
        t.get("diff_hash")
        for t in completed_trials
        if t.get("diff_hash")
    ]

    oscillation_detected = False
    oscillation_detail = ""
    rabbit_hole_kind: str | None = None
    # Coming back to a hypothesis is only a loop when it is not paying off: fewer failing tests (or a strictly smaller set
    # of them) after the latest attempt means it is making progress, however it is worded.
    improving = len(attempt_counts) >= 2 and (
        attempt_counts[-1] < attempt_counts[-2]
        or (len(attempt_sets) >= 2 and attempt_sets[-1] < attempt_sets[-2])
    )
    if len(hypotheses) >= 2 and not improving:
        latest_iter, latest_hyp = hypotheses[-1]
        for prev_iter, prev_h in hypotheses[:-1]:
            if not latest_hyp or len(latest_hyp) <= 10:
                continue
            shorter, longer = (latest_hyp, prev_h) if len(latest_hyp) <= len(prev_h) else (prev_h, latest_hyp)
            similar = latest_hyp == prev_h or (shorter in longer and len(shorter) >= 0.75 * len(longer))
            if similar:
                oscillation_detected = True
                rabbit_hole_kind = "oscillating_hypothesis"
                oscillation_detail = f"Attempt #{latest_iter} repeated hypothesis from Attempt #{prev_iter}"
                break

    if not oscillation_detected and len(diff_hashes) >= 2:
        latest_hash = diff_hashes[-1]
        if latest_hash and latest_hash == diff_hashes[-2]:
            oscillation_detected = True
            rabbit_hole_kind = "no_op_loop"
            oscillation_detail = f"Attempt #{len(diff_hashes)} produced no code changes compared to Attempt #{len(diff_hashes) - 1}"
        elif len(diff_hashes) >= 3:
            for idx, prev_hash in enumerate(diff_hashes[:-1], 1):
                if latest_hash and latest_hash == prev_hash:
                    oscillation_detected = True
                    rabbit_hole_kind = "identical_code_state"
                    oscillation_detail = f"Attempt #{len(diff_hashes)} produced identical code state to Attempt #{idx}"
                    break

    # 4. Check Convergence Direction
    failing_tests_delta = 0
    if len(failing_counts) >= 2:
        failing_tests_delta = failing_counts[-1] - failing_counts[-2]

    # Check for file churn (3+ consecutive attempts editing the exact same file set without test reduction)
    touched_sets = [
        frozenset(str(f).strip() for f in (t.get("files_touched") or []) if str(f).strip())
        for t in completed_trials
        if isinstance(t.get("files_touched"), list) and t.get("files_touched")
    ]
    file_churn_detected = False
    if not oscillation_detected and len(touched_sets) >= 3 and not improving:
        if touched_sets[-1] == touched_sets[-2] == touched_sets[-3]:
            file_churn_detected = True
            oscillation_detected = True
            rabbit_hole_kind = "file_churn"
            churn_files = ", ".join(sorted(touched_sets[-1])[:3])
            oscillation_detail = f"3 consecutive attempts edited the same file(s) ({churn_files}) without reducing failures"

    # 5. Determine Overall Loop Health
    if oscillation_detected:
        health = "oscillating"
        health_badge = "\033[1;93m🔄 OSCILLATING\033[0m"
        description = f"Loop detected: {oscillation_detail}"
        is_stuck = True
        recommended_action = "prompt_guidance"
    elif stagnant_streak >= 1:
        identical_runs = stagnant_streak + 1
        health = "stagnant"
        health_badge = "\033[1;91m🛑 STAGNANT\033[0m"
        description = f"Failure signature unchanged across {identical_runs} consecutive attempts"
        is_stuck = True
        rabbit_hole_kind = "stagnant_failures"
        recommended_action = "prompt_guidance"
    elif failing_tests_delta < 0:
        health = "converging"
        health_badge = "\033[1;92m📈 CONVERGING\033[0m"
        description = f"Progressing: failing tests reduced ({failing_counts[-2]} -> {failing_counts[-1]})"
        is_stuck = False
        recommended_action = "auto_proceed"
    elif failing_tests_delta > 0:
        health = "diverging"
        health_badge = "\033[1;91m⚠️ DIVERGING\033[0m"
        description = f"Regression detected: failing tests increased ({failing_counts[-2]} -> {failing_counts[-1]})"
        is_stuck = False
        recommended_action = "caution"
    else:
        health = "exploring"
        health_badge = "\033[1;96m🔍 EXPLORING\033[0m"
        description = "Exploring fix proposals"
        is_stuck = False
        recommended_action = "proceed"

    return {
        "health": health,
        "health_badge": health_badge,
        "description": description,
        "is_stuck": is_stuck,
        "failing_tests_delta": failing_tests_delta,
        "stagnant_streak": stagnant_streak,
        "oscillation_detected": oscillation_detected,
        "rabbit_hole_kind": rabbit_hole_kind,
        "recommended_action": recommended_action,
    }


_DEFECT_OR_STANDARD_RE = re.compile(
    r"\b(?:crash|fail|fails|failed|failure|bug|broken|error|exception|missing|absent|omit|omits|omitted|"
    r"bypass|inject|injection|security|auth|unauthenticated|unauthorized|permission|leak|race|deadlock|"
    r"corrupt|regress|regression|unhandled|timeout|overflow|null|none|empty|invalid|mismatch|conflict|"
    r"overwrite|lost|exceeds|infinite|unbounded|stale|unverified|blocked|blocks|cannot|can't|won't|never|"
    r"wrong|requirement|criteria|criterion|acceptance|constraint|non-goal|invariant|standard|quality gate|"
    r"gate|coupling|duplicate|duplicates|duplication|wrong layer|re-?implement(?:s|ed|ing)?|contract|interface|schema|"
    r"atomic|persistence|concurrent|coverage|test|tests|verify|verification|evidence|repair|restore|"
    r"enforce|validate|validation|prevent|breaks|drops|ignores|silently|data loss|untested|false|hang|"
    r"lacks|without|unsupported|unsafe|unprotected|"
    r"redundant|superseded|source of truth|parallel (?:implementation|state|workflow|store|copy|path)|"
    r"already (?:exists|decides|handles|owns|implements))\b",
    re.I,
)
_STYLISTIC_PREFERENCE_RE = re.compile(
    r"\b(?:rename|reformat|formatting|indentation|whitespace|docstring|comment|comments|readability|"
    r"naming|style|stylistic|nit|nitpick|polish|cosmetic|idiomatic|cleaner|prefer|tidy|reorganize|"
    r"wording|typo|prose|could extract|consider extracting|consider splitting|for clarity)\b",
    re.I,
)
_STABLE_ID_CHURN_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "only", "must", "should",
    "still", "missing", "absent", "lacks", "need", "needs", "check", "checks", "verify", "verification",
    "ensure", "issue", "problem", "error", "fail", "fails", "failed", "failure", "instead", "currently",
    "added", "add", "update", "updated", "lines", "line", "found", "reported", "concern", "concerns",
    "blocker", "blockers", "finding", "findings", "remains", "remaining", "unresolved",
}


def classify_finding_materiality(
    text: str,
    *,
    observed_artifacts: set[str] | None = None,
    structured: dict[str, Any] | None = None,
) -> str:
    """Classify a finding as 'material', 'stylistic', or 'unsupported' without introducing a separate taxonomy."""
    if isinstance(structured, dict):
        kind = str(structured.get("kind") or "").strip().lower()
        if kind in ("nonblocking_concern", "optional_improvement"):
            return "stylistic"
    parts = [str(text or "").strip()]
    if isinstance(structured, dict):
        for field in ("summary", "affected_requirement", "defect", "evidence", "material_consequence", "smallest_fix"):
            val = str(structured.get(field) or "").strip()
            if val and val not in parts[0]:
                parts.append(val)
    combined = " ".join(p for p in parts if p).strip()
    if not combined:
        return "unsupported"

    cited_files = re.findall(
        r"[\w./-]+\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|json|md|html|css|sh|ya?ml)",
        combined,
        re.I,
    )
    if observed_artifacts is not None and cited_files:
        norm_obs = {p.lstrip("./") for p in observed_artifacts}
        obs_basenames = {Path(p).name for p in norm_obs}
        if not any(
            cf.lstrip("./") in norm_obs or Path(cf.lstrip("./")).name in obs_basenames
            for cf in cited_files
        ):
            return "unsupported"

    stripped = re.sub(r"\[[A-Za-z]{1,6}-?\d+\]", " ", combined)
    stripped = re.sub(r"^[A-Za-z]{1,6}-\d+\s*[:\-–]\s*", " ", stripped.lstrip("-*• ").strip())
    stripped = re.sub(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|json|md|html|css|sh|ya?ml)(?::\d+)?", " ", stripped, flags=re.I)
    stripped = re.sub(r"\bline\s+\d+(?:-\d+)?\b", " ", stripped, flags=re.I)
    stripped = re.sub(r"`[^`]+`", " ", stripped)
    stripped = re.sub(r"\b[a-zA-Z_]\w*\(\)", " ", stripped)
    meaningful_words = re.findall(r"[a-z]{2,}", stripped.lower())
    if len(meaningful_words) < 2:
        return "unsupported"

    has_material_signal = bool(_DEFECT_OR_STANDARD_RE.search(stripped))
    if not has_material_signal and isinstance(structured, dict):
        if str(structured.get("material_consequence") or "").strip() and (
            str(structured.get("affected_requirement") or "").strip() or str(structured.get("defect") or "").strip()
        ):
            has_material_signal = True
    has_stylistic_signal = bool(_STYLISTIC_PREFERENCE_RE.search(stripped))
    if has_stylistic_signal and not has_material_signal:
        return "stylistic"
    if not has_material_signal:
        return "unsupported"
    return "material"


def stable_finding_key(text: str, explicit_id: str | None = None) -> str:
    """Derive a canonical identity invariant to renamed finding IDs and superficial rewording."""
    clean = str(text or "").strip().lstrip("-*• ").strip()
    req_ids = sorted({m.upper() for m in re.findall(r"\b(?:FR|NFR|AC|CR|REQ)-\d+\b", clean, re.I)})
    files = sorted({
        Path(f).name.lower()
        for f in re.findall(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|json|md|html|css)", clean, re.I)
    })
    body = re.sub(r"\[[A-Za-z]{1,6}-?\d+\]", " ", clean)
    body = re.sub(r"^[A-Za-z]{1,6}-\d+\s*[:\-–]\s*", " ", body)
    body = re.sub(r"[\w./-]+\.(?:py|js|ts|tsx|jsx|swift|cs|go|rs|json|md|html|css)(?::\d+)?", " ", body, flags=re.I)
    body = re.sub(r"\bline(?:s)?\s+\d+(?:-\d+)?\b", " ", body, flags=re.I)
    body_tokens = [w[:5] for w in re.findall(r"[a-z]{3,}", body.lower()) if w not in _STABLE_ID_CHURN_STOP]
    # Keep primary domain stem when bound to req/file so synonym churn or added modifiers keep identity stable.
    max_stems = 1 if (req_ids or files) else 2
    stems = sorted(set(body_tokens), key=lambda s: (-len(s), s))[:max_stems]
    parts: list[str] = []
    if req_ids:
        parts.append("req:" + "+".join(req_ids))
    if files:
        parts.append("file:" + files[0])
    if stems and not req_ids:
        parts.append("topic:" + "-".join(sorted(stems)))
    if parts:
        return "|".join(parts)
    if explicit_id and re.match(r"^(?:FR|NFR|AC|CR|REQ)-\d+$", str(explicit_id).strip(), re.I):
        return f"req:{str(explicit_id).strip().upper()}"
    return f"topic:{clean[:40].lower()}"


MAX_STAGNATIONS = 6


def can_initiate_recovery(job: dict[str, Any]) -> tuple[bool, str]:
    """Whether work that stopped making progress may be given a different approach. Unlike carrying on with a recovery
    already authorized (`can_attempt_correction`), this starts another one, so the single allowance must still be unused
    even while a correction attempt is active."""
    if _correction_budget(job).get("strategy_pivot_used"):
        return False, "The one change of approach has already been used."
    return can_attempt_correction(job, kind="strategy_pivot")


def record_stagnation(job: dict[str, Any], *, kind: str, reason: str, attempted: list[str] | None = None,
                      files: list[str] | None = None) -> dict[str, Any]:
    """Remember an approach that stopped making progress: why, what it kept repeating and which files it left.

    It lives in the correction budget, which travels with the job across resumes, model fallbacks and computers, so a
    later attempt is told what not to repeat and the history never restarts when the model changes."""
    cb = _correction_budget(job)
    entry = {
        "kind": str(kind)[:40],
        "reason": str(reason)[:300],
        "attempted": [str(a)[:160] for a in (attempted or []) if str(a).strip()][:6],
        "files": [str(f)[:200] for f in (files or []) if str(f).strip()][:10],
    }
    items = [x for x in (cb.get("stagnations") or []) if isinstance(x, dict)]
    if entry not in items:
        items.append(entry)
    cb["stagnations"] = items[-MAX_STAGNATIONS:]
    return entry


def stagnation_brief(job: dict[str, Any]) -> str:
    """The approaches that already stopped making progress, for the next attempt's instructions (empty when none)."""
    items = [x for x in ((job.get("correction_budget") or {}).get("stagnations") or []) if isinstance(x, dict)] \
        if isinstance(job, dict) else []
    if not items:
        return ""
    lines = ["Earlier attempts at this job stopped because they were not making progress. Do not repeat them:"]
    for item in items[-3:]:
        said = str(item.get("reason") or "").strip()
        tried = "; ".join(item.get("attempted") or [])
        lines.append(f"- {said}" + (f" (kept repeating: {tried})" if tried else ""))
    lines.append("Take a materially different approach, keep the work already done that is correct, and do not restart.")
    return "\n".join(lines)


MAX_SHARED_RETRIES = 4
MAX_CONTINUATIONS = 2


def _correction_budget(job: dict[str, Any]) -> dict[str, Any]:
    cb = job.get("correction_budget")
    if not isinstance(cb, dict):
        cb = {
            "verification_retries": int(job.get("review_retry_attempts") or 0),
            "correction_attempts": int(job.get("review_fix_attempts") or 0),
            "continuations": int(job.get("continuations") or 0),
            "total_attempts": int(job.get("review_fix_attempts") or 0),
            "strategy_pivot_used": int(job.get("review_fix_attempts") or 0) >= 1,
            "active_attempt": None,
            "history": [],
        }
        job["correction_budget"] = cb
    cb.setdefault("verification_retries", int(job.get("review_retry_attempts") or 0))
    cb.setdefault("correction_attempts", int(job.get("review_fix_attempts") or 0))
    cb.setdefault("continuations", int(job.get("continuations") or 0))
    cb.setdefault("total_attempts", int(cb.get("correction_attempts") or 0))
    cb.setdefault("strategy_pivot_used", False)
    cb.setdefault("active_attempt", None)
    if not isinstance(cb.get("history"), list):
        cb["history"] = []
    return cb


def normalize_branch_mode(branch_mode: str | None) -> str:
    """How a job uses branches: new, current or manual. Accepts the wording of the menus too ("new (creates a new branch
    automatically)"), which older jobs saved as their setting. Anything else comes back as it is, for the caller to refuse."""
    text = str(branch_mode or "new")
    return next((mode for mode in ("current", "manual", "new") if mode in text), text)


# How `living_spec.grounding_gaps` words what it finds.
_FILE_CHECK_FINDING = re.compile(r"(?:Plan references stale path|Referenced path\(s\) not found|Existing candidate\(s\) with|Shared module) ")


def refund_file_check_corrections(job: dict[str, Any]) -> int:
    """Give back the corrections that planning's own file check used to spend, and return how many. It no longer spends any, but a
    job saved before that can have used up its allowance on it, and then what the architect finds is never corrected."""
    cb = job.get("correction_budget")
    if not isinstance(cb, dict) or cb.get("active_attempt") or not isinstance(cb.get("history"), list):
        return 0
    def file_check(h: Any) -> bool:
        ids = h.get("blocking_ids") if isinstance(h, dict) else None
        return bool(ids) and all(_FILE_CHECK_FINDING.match(str(i)) for i in ids)
    spent = sum(1 for h in cb["history"] if file_check(h) and not h.get("is_baseline") and not h.get("resource_interrupted"))
    if not spent:
        return 0
    cb["history"] = [h for h in cb["history"] if not file_check(h)]
    for key in ("correction_attempts", "total_attempts"):
        cb[key] = max(0, int(cb.get(key) or 0) - spent)
    if not cb["total_attempts"]:
        cb["strategy_pivot_used"] = False   # nothing else was tried, so its approach was never changed
    return spent


def adaptive_retry_limit(job: dict[str, Any]) -> int:
    """Normal corrective iteration limit proportional to job complexity/scope, bounded by MAX_SHARED_RETRIES."""
    if not isinstance(job, dict):
        return 3
    comp = str(job.get("complexity") or "").strip().lower()
    jtype = str(job.get("type") or "").strip().lower()
    if comp in ("simple", "small", "low") or jtype in ("quick", "quick-change", "docs", "chore"):
        return 1
    if comp == "medium":
        return 2
    return 3


_ALLOWANCE = ("total_attempts", "correction_attempts", "verification_retries", "continuations", "strategy_pivot_used")


def open_planning_allowance(job: dict[str, Any], *, settled: bool) -> bool:
    """Start a re-plan with its own corrections when what was spent belongs to something else: building, or an earlier plan that
    passed (`settled`). What was spent is set aside in `set_aside` until `close_planning_allowance`. A plan still being corrected
    keeps its count, and an attempt that is open is carried on with, so nothing can go round for ever."""
    cb = job.get("correction_budget")
    if not isinstance(cb, dict) or "set_aside" in cb or isinstance(_correction_budget(job).get("active_attempt"), dict) or not _shared_retries_used(cb):
        return False
    spent = [h for h in cb["history"] if isinstance(h, dict) and not h.get("is_baseline") and not h.get("resource_interrupted")]
    if not settled and spent and spent[-1].get("kind") == "replan":
        return False
    cb["set_aside"] = {k: cb.get(k) for k in _ALLOWANCE}
    cb.update({k: False if k == "strategy_pivot_used" else 0 for k in _ALLOWANCE})
    return True


def close_planning_allowance(job: dict[str, Any]) -> None:
    """Put back what `open_planning_allowance` set aside, and count what planning spent (`earlier_attempts`)."""
    cb = job.get("correction_budget")
    if isinstance(cb, dict) and isinstance(aside := cb.pop("set_aside", None), dict):
        cb["earlier_attempts"] = int(cb.get("earlier_attempts") or 0) + int(cb.get("total_attempts") or 0)
        cb.update(aside)


def _shared_retries_used(cb: dict[str, Any]) -> int:
    return (
        int(cb.get("total_attempts") or 0)
        + int(cb.get("verification_retries") or 0)
        + int(cb.get("continuations") or 0)
    )


def preserve_intent_context(job: dict[str, Any]) -> str:
    """Format an authoritative anchor of the original user intent and all mandatory acceptance criteria."""
    if not isinstance(job, dict):
        return ""
    lines: list[str] = []
    req = str(job.get("user_request") or job.get("raw_input") or job.get("description") or job.get("title") or "").strip()
    if req:
        lines.append(f"Original request: {req}")
    intent = job.get("intent_resolution") if isinstance(job.get("intent_resolution"), dict) else {}
    if intent.get("interpreted_outcome"):
        lines.append(f"Interpreted outcome: {str(intent['interpreted_outcome']).strip()}")

    criteria: list[str] = []
    seen: set[str] = set()

    def _add_items(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, dict):
                cid = str(item.get("id") or "").strip()
                txt = str(item.get("text") or item.get("criterion") or item.get("summary") or "").strip()
                val = f"{cid}: {txt}".strip(": ") if cid and txt else (txt or cid)
            else:
                val = str(item).strip()
            if val and val not in seen:
                seen.add(val)
                criteria.append(val)

    _add_items(job.get("acceptance_criteria"))
    plan = job.get("plan") if isinstance(job.get("plan"), dict) else {}
    _add_items(plan.get("acceptance_criteria"))
    spec = job.get("spec") if isinstance(job.get("spec"), dict) else {}
    _add_items(spec.get("acceptance_criteria"))
    _add_items(job.get("requirements"))
    if criteria:
        lines.append("Mandatory acceptance criteria:")
        lines.extend(f"- {c}" for c in criteria)
    return "\n".join(lines).strip()


def record_correction_baseline(
    job: dict[str, Any],
    *,
    unmet_ids: list[str] | None = None,
    blocking_ids: list[str] | None = None,
    failing_tests: list[str] | None = None,
    verified_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Record the pre-correction baseline before corrective work starts (never consumes budget or assumes progress)."""
    cb = _correction_budget(job)
    entry = {
        "kind": "baseline",
        "is_baseline": True,
        "unmet_ids": sorted({str(x).strip() for x in (unmet_ids or []) if str(x).strip()}),
        "blocking_ids": sorted({str(x).strip() for x in (blocking_ids or []) if str(x).strip()}),
        "failing_tests": sorted({str(x).strip() for x in (failing_tests or []) if str(x).strip()}),
        "verified_ids": sorted({str(x).strip() for x in (verified_ids or []) if str(x).strip()}),
        "progressed": False,
        "resource_interrupted": False,
    }
    cb["history"].append(entry)
    cb["history"] = cb["history"][-12:]
    return entry


def start_correction_attempt(
    job: dict[str, Any],
    *,
    kind: str = "implementation",
    unmet_ids: list[str] | None = None,
    blocking_ids: list[str] | None = None,
    failing_tests: list[str] | None = None,
    verified_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Start or join an authorized logical correction attempt (charges budget once per logical attempt)."""
    cb = _correction_budget(job)
    if kind == "continuation":
        cb["continuations"] = int(cb.get("continuations") or 0) + 1
        return cb
    if kind == "verification":
        if not any(isinstance(h, dict) and not h.get("resource_interrupted") for h in cb["history"]):
            record_correction_baseline(
                job, unmet_ids=unmet_ids, blocking_ids=blocking_ids,
                failing_tests=failing_tests, verified_ids=verified_ids,
            )
        cb["verification_retries"] = int(cb.get("verification_retries") or 0) + 1
        return cb
    if isinstance(cb.get("active_attempt"), dict):
        # Participating in or resuming an already-authorized attempt does not charge another budget slot.
        stages = cb["active_attempt"].setdefault("stages", [])
        if kind not in stages:
            stages.append(kind)
        return cb
    if not any(isinstance(h, dict) and not h.get("resource_interrupted") for h in cb["history"]):
        record_correction_baseline(
            job, unmet_ids=unmet_ids, blocking_ids=blocking_ids,
            failing_tests=failing_tests, verified_ids=verified_ids,
        )
    if kind in ("replan", "strategy_pivot", "debug_pivot") and int(cb.get("total_attempts") or 0) > 0:
        cb["strategy_pivot_used"] = True
    cb["correction_attempts"] = int(cb.get("correction_attempts") or 0) + 1
    cb["total_attempts"] = int(cb.get("total_attempts") or 0) + 1
    cb["active_attempt"] = {
        "attempt_number": int(cb.get("total_attempts") or 0),
        "kind": kind,
        "stages": [kind],
        "resumed_count": 0,
        "started_at": time.time(),
    }
    return cb


def record_correction_iteration(
    job: dict[str, Any],
    *,
    kind: str,
    unmet_ids: list[str] | None = None,
    blocking_ids: list[str] | None = None,
    failing_tests: list[str] | None = None,
    verified_ids: list[str] | None = None,
    resolved_ids: list[str] | None = None,
    resource_interrupted: bool = False,
    count_attempt: bool = False,
) -> dict[str, Any]:
    """Record a post-correction verification result and measure progress against the prior baseline/result."""
    cb = _correction_budget(job)
    cur_unmet = sorted({str(x).strip() for x in (unmet_ids or []) if str(x).strip()})
    cur_block = sorted({str(x).strip() for x in (blocking_ids or []) if str(x).strip()})
    cur_fail = sorted({str(x).strip() for x in (failing_tests or []) if str(x).strip()})
    cur_ver = sorted({str(x).strip() for x in (verified_ids or []) if str(x).strip()})
    cur_resolved = sorted({str(x).strip() for x in (resolved_ids or []) if str(x).strip()})

    if resource_interrupted:
        if isinstance(cb.get("active_attempt"), dict):
            cb["active_attempt"]["resumed_count"] = int(cb["active_attempt"].get("resumed_count") or 0) + 1
        cb["history"].append({
            "kind": kind,
            "is_baseline": False,
            "unmet_ids": cur_unmet,
            "blocking_ids": cur_block,
            "failing_tests": cur_fail,
            "verified_ids": cur_ver,
            "progressed": False,
            "resource_interrupted": True,
        })
        cb["history"] = cb["history"][-12:]
        return {"progressed": False, "budget": cb}

    prior = [h for h in cb["history"] if isinstance(h, dict) and not h.get("resource_interrupted")]
    progressed = False
    verified_delta = 0
    blockers_resolved = 0
    blockers_introduced = 0
    if prior:
        prev = prior[-1]
        prev_unmet = set(prev.get("unmet_ids") or [])
        prev_block = set(prev.get("blocking_ids") or [])
        prev_fail = set(prev.get("failing_tests") or [])
        prev_ver = set(prev.get("verified_ids") or [])
        verified_delta = len(set(cur_ver) - prev_ver)
        blockers_resolved = len(prev_block - set(cur_block))
        blockers_introduced = len(set(cur_block) - prev_block)
        no_new_regressions = (len(set(cur_unmet) - prev_unmet) == 0 and blockers_introduced == 0)
        resolved_confirmed = bool(set(cur_ver) - prev_ver) or bool(set(cur_resolved) & (prev_block | prev_unmet))
        # Disappearance of an issue while other failures remain does not alone establish progress without confirmation.
        unmet_reduced = len(cur_unmet) < len(prev_unmet) and (not cur_unmet or resolved_confirmed)
        block_reduced = len(cur_block) < len(prev_block) and ((not cur_block and not cur_unmet) or resolved_confirmed)
        progressed = no_new_regressions and (
            unmet_reduced
            or block_reduced
            or len(cur_fail) < len(prev_fail)
            or bool(set(cur_ver) - prev_ver)
        )

    if count_attempt:
        if kind == "verification":
            cb["verification_retries"] = int(cb.get("verification_retries") or 0) + 1
        else:
            cb["correction_attempts"] = int(cb.get("correction_attempts") or 0) + 1
            cb["total_attempts"] = int(cb.get("total_attempts") or 0) + 1

    active = cb.get("active_attempt") if isinstance(cb.get("active_attempt"), dict) else {}
    started_at = active.get("started_at")
    elapsed_s = round(max(0.0, time.time() - float(started_at)), 2) if isinstance(started_at, (int, float)) else None
    # Post-correction result completes the active logical attempt.
    cb["active_attempt"] = None
    cb["history"].append({
        "kind": kind,
        "is_baseline": False,
        "unmet_ids": cur_unmet,
        "blocking_ids": cur_block,
        "failing_tests": cur_fail,
        "verified_ids": cur_ver,
        "progressed": progressed,
        "verified_delta": verified_delta,
        "blockers_resolved": blockers_resolved,
        "blockers_introduced": blockers_introduced,
        **({"elapsed_s": elapsed_s} if elapsed_s is not None else {}),
        "resource_interrupted": False,
    })
    cb["history"] = cb["history"][-12:]
    return {"progressed": progressed, "budget": cb}


def can_attempt_correction(job: dict[str, Any], *, kind: str = "implementation") -> tuple[bool, str]:
    """Evaluate bounded MVP corrective budget persisted on `job` (shared ceiling across all retry mechanisms)."""
    cb = _correction_budget(job)
    shared_used = _shared_retries_used(cb)
    if kind == "continuation":
        if shared_used >= MAX_SHARED_RETRIES:
            return False, "Reached shared retry ceiling across continuations, verification, and corrections."
        if int(cb.get("continuations") or 0) < MAX_CONTINUATIONS:
            return True, "continuation"
        return False, "Builder continuation limit reached."
    if kind == "verification":
        if shared_used >= MAX_SHARED_RETRIES:
            return False, "Reached shared retry ceiling across continuations, verification, and corrections."
        if int(cb.get("verification_retries") or 0) < 1:
            return True, "verification_retry"
        return False, "Verification retry budget already used."
    if isinstance(cb.get("active_attempt"), dict):
        # An already-authorized logical attempt is in flight across stages/resumes. Carrying on with it is not a new
        # recovery: starting another change of approach is, and the one allowance is spent once taken.
        if kind in ("strategy_pivot", "debug_pivot") and cb.get("strategy_pivot_used") \
                and kind not in (cb["active_attempt"].get("stages") or []):
            return False, "The one change of approach has already been used."
        return True, "active_attempt"
    if shared_used >= MAX_SHARED_RETRIES:
        return False, "Reached shared retry ceiling across continuations, verification, and corrections."
    total = int(cb.get("total_attempts") or 0)
    if total >= 3:
        return False, "Reached hard corrective safety ceiling."
    if kind == "implementation" and total >= adaptive_retry_limit(job):
        return False, "Reached adaptive corrective limit for this job's scope."
    if total == 0:
        return True, "initial_correction"
    post_results = [
        h for h in cb["history"]
        if isinstance(h, dict) and not h.get("resource_interrupted") and not h.get("is_baseline") and h.get("kind") != "verification"
    ]
    if post_results and post_results[-1].get("progressed"):
        return True, "measurable_progress"
    is_stage_switch_pivot = kind in ("strategy_pivot", "debug_pivot") or (
        kind == "replan" and bool(post_results) and post_results[-1].get("kind") != "replan"
    )
    if is_stage_switch_pivot and not cb.get("strategy_pivot_used"):
        return True, "strategy_pivot"
    return False, "Previous corrective attempt made no measurable progress."




def find_latest_runtime_log(job_id: Optional[str] = None) -> Optional[str]:
    """Finds the most recent log file from output/job_id, logs/, or output/manual."""
    search_dirs = []
    if job_id:
        search_dirs.append(OUTPUT_DIR / job_id)
    search_dirs.extend([ROOT / "logs", OUTPUT_DIR / "manual"])
    
    candidates = []
    for d in search_dirs:
        if d.exists() and d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and p.suffix in {".log", ".txt"} and p.name != "batch_test_results.log":
                    candidates.append(p)
                    
    if candidates:
        candidates.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        recent_log = candidates[0]
        try:
            return str(recent_log.relative_to(ROOT))
        except ValueError:
            return str(recent_log)
    return None


def format_file_link(path: Path | str, label: str | None = None) -> str:
    """Formats a local file path as a clickable terminal hyperlink (OSC 8) when supported."""
    path_obj = Path(path).resolve()
    display_text = label if label is not None else str(path_obj)
    abs_uri = f"file://{path_obj}"

    if sys.stdout.isatty():
        return f"\033]8;;{abs_uri}\033\\{display_text}\033]8;;\033\\"
    return f"{display_text} ({abs_uri})"


def append_log(name: str, content: str) -> Path:
    path = LOGS_DIR / f"{timestamp()}-{name}.log"
    write_text(path, content)
    return path

def is_disk_full_error(text: str) -> bool:
    """Checks if the given text contains common 'disk full' error indicators."""
    from orchestrator.disk_space import is_disk_error

    if is_disk_error(text):
        return True
    patterns = [
        r"No space left on device",
        r"ENOSPC",
        r"Disk full",
        r"could not write to file",
        r"not enough space"
    ]
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)

def is_firebase_configured() -> bool:
    """Checks if Firebase CLI is installed and logged in for automated distribution."""
    try:
        # Check CLI
        subprocess.check_output(["firebase", "--version"], stderr=subprocess.DEVNULL)
        # Check login
        login_out = subprocess.check_output(["firebase", "login:list"], stderr=subprocess.STDOUT).decode("utf-8")
        return "Logged in as" in login_out
    except:
        return False

def purge_zombie_processes(session_allowed_machines: list[str], silent: bool = True) -> int:
    """
    Scans for and purges stale build processes (running > 12h) on the fleet.
    Returns the number of purged processes.
    """
    # Import locally to avoid circular dependency
    from probe_machine import load_machines, probe_machine
    machines = load_machines()
    machines = [m for m in machines if m["name"] in session_allowed_machines]
    
    all_stale = []
    for m in machines:
        probe = probe_machine(m)
        stale = probe.get("stale_processes", [])
        if stale:
            for p in stale:
                all_stale.append((m, p))
                
    if not all_stale:
        # If no specific zombie found but we want a force purge of DD
        if not silent:
            print("  - No specific zombie processes found. Checking local DerivedData...")
        
        dd_path = Path(PROJECT_CONFIG.derived_data_path)
        if dd_path.exists():
            if not silent: print(f"  - Purging local DerivedData: {dd_path}")
            import shutil
            shutil.rmtree(dd_path, ignore_errors=True)
            return 1
        return 0

    purged_count = 0
    machines_cleared = set()
    
    for m, p in all_stale:
        if not silent:
            print(f"  - Purging {p['comm']} ({p['pid']}) on {m['name']}...")
        
        if m["execution_mode"] == "local":
            subprocess.run(["kill", "-9", p["pid"]], check=False)
            if m["name"] not in machines_cleared:
                dd_path = Path(PROJECT_CONFIG.derived_data_path)
                if dd_path.exists():
                    import shutil
                    shutil.rmtree(dd_path, ignore_errors=True)
                machines_cleared.add(m["name"])
        else:
            ssh_target = m.get("ssh_target")
            if isinstance(ssh_target, list): ssh_target = ssh_target[0]
            # Kill process and clear DD only once per machine
            cmd = f"kill -9 {p['pid']}"
            if m["name"] not in machines_cleared:
                cmd += f" && rm -rf {shlex.quote(PROJECT_CONFIG.derived_data_path)}"
                machines_cleared.add(m["name"])
            subprocess.run(["ssh", ssh_target, cmd], check=False)
        purged_count += 1
    
    return purged_count

def get_repo_state() -> dict[str, list[str]]:
    try:
        out = subprocess.check_output(["git", "status", "--porcelain"], cwd=str(ROOT)).decode("utf-8")
        modified, untracked = [], []
        for line in out.splitlines():
            if not line.strip(): continue
            if line[:2] == "??": untracked.append(line[3:])
            else: modified.append(line[3:])
        return {"modified": modified, "untracked": untracked}
    except: return {"modified": [], "untracked": []}

def dirty_file_hashes(root: Path | None = None) -> dict[str, str]:
    """Every modified or untracked file in the working tree with a hash of its contents. Comparing two of these shows what
    a builder changed, including edits to files that were already uncommitted before it ran (which git status alone misses)."""
    import hashlib
    base = Path(root or ROOT)
    out: dict[str, str] = {}
    try:
        listing = subprocess.check_output(["git", "status", "--porcelain", "-uall", "-z"], cwd=str(base)).decode("utf-8", "replace")
    except Exception:
        return out
    entries = listing.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, rel = entry[:2], entry[3:]
        if status[0] in "RC":
            i += 1  # a rename or copy is followed by its old path
        path = base / rel
        try:
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "deleted" if not path.exists() else _directory_marker(base, rel)
        except OSError:
            out[rel] = "unreadable"
    return out


def _directory_marker(base: Path, rel: str) -> str:
    """What stands in for a directory in a `dirty_file_hashes` snapshot. A submodule is a directory git tracks by commit, so
    moving its pointer (staged) or its checkout must show; a plain directory (an untracked folder) stays "dir"."""
    def git(*args: str, cwd: Path = base) -> str:
        try:
            return subprocess.check_output(["git", *args], cwd=str(cwd), stderr=subprocess.DEVNULL).decode("utf-8", "replace").strip()
        except Exception:
            return ""
    staged = git("ls-files", "-s", "--", rel).split()  # "160000 <sha> 0 <path>" for a submodule
    if not staged or staged[0] != "160000":
        return "dir"
    return f"submodule:{staged[1]}:{git('rev-parse', 'HEAD', cwd=base / rel)}"


def head_position(root: Path | None = None) -> tuple[str, str]:
    """(commit, branch) checked out at `root`; the branch is "HEAD" when detached. Empty strings when git can't say."""
    out = []
    for args in (["rev-parse", "--verify", "--quiet", "HEAD"], ["rev-parse", "--abbrev-ref", "HEAD"]):
        res = subprocess.run(["git", *args], cwd=str(root or ROOT), capture_output=True, text=True)
        out.append(res.stdout.strip() if res.returncode == 0 else "")
    return out[0], out[1]


def fold_commits_since(before: tuple[str, str], root: Path | None = None) -> int:
    """Turn commits made since `before` (a `head_position`) back into uncommitted changes, keeping every file as it is, and
    return how many there were. A builder that commits its own work leaves nothing to see or to commit per task. Only a plain
    move forward on the same branch is undone: never after a branch switch or a rewrite, nor once a remote has the commits."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=str(root or ROOT), capture_output=True, text=True)
    start, branch = before
    now, current = head_position(root)
    if not start or now == start or current != branch or git("merge-base", "--is-ancestor", start, now).returncode != 0:
        return 0
    if git("branch", "-r", "--contains", now).stdout.strip():
        return 0
    count = int(git("rev-list", "--count", f"{start}..{now}").stdout.strip() or 0)
    return count if git("reset", "--soft", start).returncode == 0 else 0


PROJECT_CONFIG_FILE = ".orchestrator/project.json"


def project_config_hash(root: Path | None = None) -> str:
    """A hash of the project's orchestrator config. `.orchestrator/` is tool state, never swept into a commit, yet a fix that
    only edits this file (a test command) is still a change the builder made."""
    import hashlib
    try:
        return hashlib.sha256((Path(root or ROOT) / PROJECT_CONFIG_FILE).read_bytes()).hexdigest()
    except OSError:
        return ""


def files_changed_between(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Paths that appeared, changed, or went back to their committed state between two `dirty_file_hashes` snapshots."""
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


# Branches Orchestrator creates for jobs: `ai/issue-<n>-…` with GitHub, `ai/job-<ref>-…` with plain git. Only these
# are deleted when a job is merged or discarded; a branch you named yourself is kept.
AI_BRANCH_PREFIXES = ("ai/issue-", "ai/job-")


def is_ai_branch(branch: str | None) -> bool:
    return bool(branch) and branch.startswith(AI_BRANCH_PREFIXES)


def merge_branch_locally(branch: str, base: str, message: str) -> tuple[bool, str]:
    """Merge `branch` into `base` in this repository (plain git's Merge & complete). Never pushes.
    Refuses with uncommitted changes, and leaves the repository as it was when the merge conflicts."""
    git = lambda *args: subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True)  # noqa: E731
    if git("status", "--porcelain").stdout.strip():
        return False, "There are uncommitted changes in the project. Commit or stash them, then merge again."
    if git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        return False, f"The branch {branch} isn't in this repository."
    start = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    switched = git("checkout", base)
    if switched.returncode != 0:
        return False, f"Couldn't switch to {base}: {(switched.stderr or '').strip()}"
    merged = git("merge", "--no-ff", "-m", message, branch)
    if merged.returncode != 0:
        git("merge", "--abort")
        if start and start != base:
            git("checkout", start)
        return False, f"{branch} doesn't merge cleanly into {base} (conflicts). Nothing was changed; resolve it by hand or ask the job to rebase."
    return True, f"Merged {branch} into {base} on this computer. Push {base} when you're ready: git push origin {base}"


def gh_json(*args: str) -> Any:
    return json.loads(run(["gh", *args], cwd=ROOT).stdout)

def gh_text(*args: str) -> str:
    return run(["gh", *args], cwd=ROOT).stdout.strip()

def gh_comment(issue_number: int | None, body: str) -> None:
    if not issue_number or not shutil.which("gh"): return  # plain-git jobs have no issue
    run(["gh", "issue", "comment", str(issue_number), "--body", body], cwd=ROOT, check=False)

# The labels Orchestrator puts on a job's issue, by family: (colour, what the family means). A repository that has never had a
# job lacks them, and GitHub refuses to add a label that doesn't exist.
LABEL_STYLE = {
    "status": ("fbca04", "Where an Orchestrator job is"),
    "job": ("5319e7", "The kind of Orchestrator job"),
    "source": ("ededed", "Where an Orchestrator job came from"),
}
_LABEL_NOT_FOUND = re.compile(r"'([^']+)' not found")
_labels_ensured: set[str] = set()   # this repository's labels known to exist, so each is checked once per process
_label_warned: set[str] = set()


def missing_label(text: str) -> str | None:
    """The label GitHub says doesn't exist ("'status:planned' not found"), from a gh command's error text."""
    match = _LABEL_NOT_FOUND.search(text or "")
    return match.group(1) if match else None


def ensure_labels(names: str | list[str]) -> list[str]:
    """Create any of these labels the repository lacks, and return the ones that could not be created (no permission, no
    network). An existing label is never touched, so a colour someone chose stays. Each label is checked once per process."""
    if isinstance(names, str):
        names = [names]
    failed: list[str] = []
    gh = shutil.which("gh")
    for name in dict.fromkeys(n for n in names if n):
        if name in _labels_ensured:
            continue
        if not gh:
            failed.append(name)
            continue
        color, description = LABEL_STYLE.get(name.split(":", 1)[0], ("ededed", "Orchestrator"))
        res = subprocess.run([gh, "label", "create", name, "--color", color, "--description", description],
                             cwd=str(ROOT), capture_output=True, text=True, check=False)
        if res.returncode == 0 or "already exists" in f"{res.stderr}\n{res.stdout}".lower():
            _labels_ensured.add(name)
        else:
            failed.append(name)
    return failed


def update_issue_status(issue_number: int | None, labels_to_add: str | list[str], labels_to_remove: str | list[str] | None = None) -> None:
    if not issue_number or not shutil.which("gh"): return  # plain-git jobs have no issue

    cmd = ["gh", "issue", "edit", str(issue_number)]

    if isinstance(labels_to_add, str): labels_to_add = [labels_to_add]
    for l in labels_to_add:
        cmd.extend(["--add-label", l])

    if labels_to_remove:
        if isinstance(labels_to_remove, str): labels_to_remove = [labels_to_remove]
        for l in labels_to_remove:
            cmd.extend(["--remove-label", l])

    # A label the repository doesn't have yet is created and the edit retried, instead of failing every status update for the
    # life of the job. Quiet unless it still fails: then the error is shown once per label, not on every update.
    for _ in range(len(set(labels_to_add) | set(labels_to_remove or [])) + 1):
        res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return
        missing = missing_label(f"{res.stderr}\n{res.stdout}")
        if missing and missing not in _labels_ensured and not ensure_labels(missing):
            continue
        key = missing or f"#{issue_number}"
        if key not in _label_warned:
            _label_warned.add(key)
            _print_completed_process(res)
            if missing:
                print(f"      - Couldn't create the '{missing}' label on GitHub (it needs permission to manage labels), so the issue's status isn't shown there.", flush=True)
        return


def get_repo_github_base_url() -> str | None:
    """Extracts the base GitHub web URL from git remote origin or upstream (e.g. 'https://github.com/owner/repo')."""
    for remote in ["origin", "upstream"]:
        try:
            res = subprocess.run(
                ["git", "remote", "get-url", remote],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                raw = res.stdout.strip()
                if "github.com" in raw:
                    if raw.endswith(".git"):
                        raw = raw[:-4]
                    if raw.startswith("git@github.com:"):
                        path = raw.split("git@github.com:", 1)[1]
                        return f"https://github.com/{path.strip('/')}"
                    if raw.startswith("ssh://git@github.com/"):
                        path = raw.split("ssh://git@github.com/", 1)[1]
                        return f"https://github.com/{path.strip('/')}"
                    if raw.startswith("https://github.com/"):
                        return raw.rstrip("/")
                    if raw.startswith("http://github.com/"):
                        return f"https://{raw[7:]}".rstrip("/")
        except Exception:
            pass

    if shutil.which("gh"):
        try:
            url = gh_text("repo", "view", "--json", "url", "--jq", ".url")
            if url and (url.startswith("http://") or url.startswith("https://")):
                return url.rstrip("/")
        except Exception:
            pass

    return None


def get_github_links(job: dict[str, Any]) -> list[dict[str, Any]]:
    """Returns a list of dictionaries with info for associated GitHub items (issues and PRs).
    Each dict contains: {'type': 'pr'|'issue', 'number': int, 'label': str, 'url': str, 'valid': bool}
    """
    links: list[dict[str, Any]] = []
    base_url = get_repo_github_base_url()

    issue_number = job.get("issue_number")
    pr_number = job.get("pr_number")

    if issue_number:
        issue_url = job.get("issue_url")
        issue_valid = True
        if not issue_url and shutil.which("gh"):
            try:
                fetched = gh_text("issue", "view", str(issue_number), "--json", "url", "--jq", ".url")
                if fetched and (fetched.startswith("http://") or fetched.startswith("https://")):
                    issue_url = fetched
                    job["issue_url"] = fetched
            except Exception:
                issue_valid = False

        if not issue_url:
            if base_url:
                issue_url = f"{base_url}/issues/{issue_number}"
            else:
                issue_url = f"gh issue view {issue_number} --web"
                issue_valid = False

        links.append({
            "type": "issue",
            "number": issue_number,
            "label": f"Issue #{issue_number}",
            "url": issue_url,
            "valid": issue_valid,
        })

    if pr_number:
        pr_url = job.get("pr_url")
        pr_valid = True
        if not pr_url and shutil.which("gh"):
            try:
                fetched = gh_text("pr", "view", str(pr_number), "--json", "url", "--jq", ".url")
                if fetched and (fetched.startswith("http://") or fetched.startswith("https://")):
                    pr_url = fetched
                    job["pr_url"] = fetched
            except Exception:
                pr_valid = False

        if not pr_url:
            if base_url:
                pr_url = f"{base_url}/pull/{pr_number}"
            else:
                pr_url = f"gh pr view {pr_number} --web"
                pr_valid = False

        links.append({
            "type": "pr",
            "number": pr_number,
            "label": f"Pull Request #{pr_number}",
            "url": pr_url,
            "valid": pr_valid,
        })

    return links


def get_github_url(job: dict[str, Any]) -> tuple[str, str]:
    """Returns (kind, url) e.g. ('Pull Request #75', 'https://github.com/...') or ('Issue #123', 'https://github.com/...')"""
    links = get_github_links(job)
    if not links:
        return "GitHub", ""

    # Prefer PR if valid
    for link in links:
        if link["type"] == "pr" and link["valid"]:
            return link["label"], link["url"]

    # Next check for valid issue
    for link in links:
        if link["type"] == "issue" and link["valid"]:
            return link["label"], link["url"]

    # Fallback to any link with an http/https URL
    for link in links:
        if link["url"].startswith("http://") or link["url"].startswith("https://"):
            return link["label"], link["url"]

    return links[0]["label"], links[0]["url"]


@dataclass
class JobPaths:
    job_file: Path
    brief_file: Path
    output_dir: Path

def make_job_paths(job_id: str) -> JobPaths:
    output_dir = OUTPUT_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    return JobPaths(JOBS_DIR / f"{job_id}.json", output_dir / "brief.md", output_dir)

def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

def safe_relative_path(path: Path, root: Path) -> Path:
    """Returns a relative path from root, ignoring case sensitivity differences on macOS/Windows."""
    try:
        return path.relative_to(root)
    except ValueError:
        # Fallback for case-sensitivity or symlink casing mismatch
        p_str = os.path.abspath(path)
        r_str = os.path.abspath(root)
        if p_str.lower().startswith(r_str.lower()):
            rel_str = p_str[len(r_str):].lstrip(os.sep)
            return Path(rel_str)
        return path

def read_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")

def read_json(path: Path) -> dict[str, Any]:
    text = read_text(path)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:  # say which file: "Expecting value: line 1 column 1" alone leaves nobody anything to fix
        problem = "isn't valid JSON" if text.strip() else "is empty" if path.exists() else "is missing"
        raise json.JSONDecodeError(f"{path.name} {problem}", exc.doc, exc.pos) from exc

def write_json(path: Path, data: dict[str, Any]) -> None:
    from orchestrator import private_files
    private_files.write_json(path, data, indent=2, ensure_ascii=False, trailing_newline=True)

def save_job_step(path: Path, job: dict[str, Any]) -> None:
    """A builder or re-plan may have spent minutes on a copy from before a YOLO change."""
    from orchestrator import private_files

    def merge(current: dict[str, Any]) -> dict[str, Any]:
        if "is_yolo" in current and "yolo" in current:
            job["is_yolo"] = job["yolo"] = is_yolo_job(current)
        return job

    private_files.update_json(path, merge)


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")[:60]

def colorize_diff_line(line: str) -> str:
    """Applies ANSI colors to a line if it starts with diff markers (+, -, @@)."""
    # Heuristic to avoid coloring log bullet points like "- Running build" or "- Tests passed"
    # Diffs usually have code or spaces immediately after the marker.
    # Log bullets usually have "- [Capitalized Word]"
    is_log_bullet = re.match(r"^[-+] [A-Z][a-z]+", line)
    
    if line.startswith("+") and not line.startswith("+++") and not is_log_bullet:
        return "\033[92m" + line + "\033[0m"
    elif line.startswith("-") and not line.startswith("---") and not is_log_bullet:
        return "\033[1;91m" + line + "\033[0m"
    elif line.startswith("@@"):
        return "\033[1;96m" + line + "\033[0m"
    elif "(+)" in line or "(-)" in line:
        return line.replace("(+)", "(\033[92m+\033[0m)").replace("(-)", "(\033[1;91m-\033[0m)")
    return line

def _print_completed_process(result: subprocess.CompletedProcess) -> None:
    def print_colored(text: str, is_stderr: bool = False):
        if not text: return
        stream = sys.stderr if is_stderr else sys.stdout
        for line in text.splitlines():
            print(colorize_diff_line(line), file=stream, flush=True)
            
    print_colored(result.stdout)
    print_colored(result.stderr, is_stderr=True)

def run(cmd: list[str], cwd: Path | None = None, check: bool = True, capture: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    if cmd and Path(cmd[0]).name == "git":
        full_env.setdefault("GIT_TERMINAL_PROMPT", "0")
        full_env.setdefault("GCM_INTERACTIVE", "never")
    if env: full_env.update(env)
    res = subprocess.run(cmd, cwd=str(cwd or ROOT), capture_output=capture, text=True, check=False, env=full_env)
    if capture: _print_completed_process(res)
    if check and res.returncode != 0: raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
    return res

TIMEOUT_EXIT_CODE = 124  # what timeout(1) exits with
STOP_GRACE_SECONDS = 10


def _run_with_timeout(cmd: str, cwd: Path, capture: bool, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess:
    """Run a shell command, and if it is still going after `timeout` seconds stop it and everything it started (a Unity
    or xcodebuild run has helper processes): politely first, then for good. The result has `timed_out` set."""
    import signal
    pipe = subprocess.PIPE if capture else None
    process = subprocess.Popen(cmd, cwd=str(cwd), shell=True, executable="/bin/bash", stdout=pipe, stderr=pipe, text=True,
                               errors="replace", env=env, start_new_session=True)
    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        stdout = stderr = None
        for sig, wait in ((signal.SIGTERM, STOP_GRACE_SECONDS), (signal.SIGKILL, None)):
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                break
            try:
                stdout, stderr = process.communicate(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
    result = subprocess.CompletedProcess(cmd, TIMEOUT_EXIT_CODE if timed_out else process.returncode, stdout or "", stderr or "")
    result.timed_out = timed_out  # type: ignore[attr-defined]
    return result


def timeout_note(timeout: int) -> str:
    minutes = timeout / 60
    span = f"{timeout} seconds" if timeout < 60 else f"{int(minutes) if minutes == int(minutes) else round(minutes, 1)} minutes"
    return f"Stopped after {span} without finishing, so it was ended."


def run_shell(cmd: str, cwd: Path | None = None, check: bool = True, capture: bool = True, env: dict[str, str] | None = None,
              timeout: int | None = None) -> subprocess.CompletedProcess:
    """Run a shell command. With `timeout` (seconds) a command that doesn't finish is stopped, and the result's
    `returncode` is 124 and `timed_out` is True; without it the command may run as long as it likes."""
    full_env = os.environ.copy()
    if env: full_env.update(env)
    if timeout:
        res = _run_with_timeout(cmd, cwd or ROOT, capture, full_env, int(timeout))
        if res.timed_out:
            note = timeout_note(int(timeout))
            if capture:
                res.stderr = (res.stderr + "\n" if res.stderr else "") + note
            else:
                print(f"\n{note}", file=sys.stderr, flush=True)
    else:
        res = subprocess.run(cmd, cwd=str(cwd or ROOT), shell=True, executable="/bin/bash", capture_output=capture, text=True, check=False, env=full_env)
    
    if capture: _print_completed_process(res)

    # Check for ENAMETOOLONG errors
    if res.returncode != 0 and capture and ("ENAMETOOLONG" in (res.stdout or "") or "ENAMETOOLONG" in (res.stderr or "")):
        print("\n" + "!"*60)
        print("⚠️  BUILD ERROR: Path name too long (ENAMETOOLONG)")
        print("   This is usually caused by deeply nested Swift package paths on macOS.")
        print("   Tip: Use a shorter temporary directory for builds.")
        print("!"*60 + "\n")
    
    if check and res.returncode != 0: raise subprocess.CalledProcessError(res.returncode, cmd, res.stdout, res.stderr)
    return res

def flush_stdin():
    """Clears any pending input from stdin."""
    try:
        import termios
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except Exception:
        pass

def _split_option_description(option: str) -> tuple[str, str | None]:
    """Split `label (description)` radio options without changing the returned value."""
    matches = list(re.finditer(r"\s*\(([^()]*)\)", option))
    if not matches:
        return option, None

    first_match = matches[0]
    title = option[:first_match.start()].strip()
    descriptions = [match.group(1).strip() for match in matches if match.group(1).strip()]
    if not title or not descriptions or matches[-1].end() != len(option):
        return option, None

    return title, "; ".join(descriptions)

def prompt_radio(label: str, options: list[str], default: str | None = None, clear_screen: bool = True, status_bar: StatusBar | None = None, description: str | list[str] | None = None) -> str:
    if web_run():  # nobody to choose: the default, as pressing Enter would
        return default if default in options else (options[0] if options else "")
    """Displays interactive radio buttons navigated by arrow keys."""
    if not sys.stdin.isatty():
        return default or options[0]

    idx = 0
    if default and default in options:
        idx = options.index(default)

    # Keep the cursor visible while typing into text fields.
    sys.stdout.write("\033[?25h")
    sys.stdout.flush()

    def render_radio_option(option: str, option_idx: int, selected_idx: int, highlighted: bool = True) -> str:
        cursor = ">" if option_idx == selected_idx else " "
        icon = "[x]" if option_idx == selected_idx else "[ ]"
        prefix = f"{cursor} {icon}  "
        title, option_description = _split_option_description(option)
        line = f"{prefix}{title}"
        if highlighted and option_idx == selected_idx:
            hl = "\033[1;97;48;5;25m"
            res = "\033[0m"
            line = f"{hl}{prefix}{title.replace(res, hl)}\033[K{res}"
        if option_description:
            line += f"\n       \033[90m{option_description}\033[0m"
        return line

    try:
        first_render = True
        num_rendered_lines = 0
        while True:
            # Redraw strategy:
            # 1. Clear screen (flickery but safe)
            # 2. OR move cursor back up (smooth but requires knowing height)
            if clear_screen:
                sys.stdout.write("\033[?25l\033[r\033[2J\033[H")
                sys.stdout.flush()
            elif not first_render:
                # Move up by the number of lines we printed last time
                sys.stdout.write(f"\033[{num_rendered_lines}A")

            output = []
            title, desc = split_title_description(label)
            output.append(get_header_string(title))
            if desc:
                formatted_desc = desc[0].upper() + desc[1:] if len(desc) > 0 else desc
                output.append(f"\033[93m💡 {formatted_desc}\033[0m")
            if description:
                if isinstance(description, str):
                    output.append(f"\033[90m{description}\033[0m")
                else:
                    for line in description:
                        output.append(f"\033[90m{line}\033[0m")
            output.append("\033[1;90m(Arrows: navigate, Enter: select, B: back)\033[0m")
            output.append("")

            for i, opt in enumerate(options):
                if opt.startswith("---"):
                    output.append(f"  \033[1;90m{opt}\033[0m")
                    continue
                output.append(render_radio_option(opt, i, idx))

            output.append("")
            output.append("  [\033[1;91mB\033[0m] Back")

            # Print current choice placeholder at the bottom
            try:
                cols, _ = os.get_terminal_size()
            except:
                cols = 80
            output.append("-" * (cols - 2))

            final_output = "\n".join(output)
            lines = final_output.split("\n")
            num_rendered_lines = len(lines)

            if not clear_screen:
                # To prevent smearing if options change size, we must clear each line
                final_output = "\n".join([line + "\033[K" for line in lines])

            sys.stdout.write(final_output)
            sys.stdout.flush()

            if status_bar:
                orig_sub = status_bar.sub_menu
                status_bar.sub_menu = True
                status_bar.render(at_bottom=True, force=True)
                status_bar.sub_menu = orig_sub

            first_render = False
            key = get_key()

            if key == "enter":
                if not clear_screen:
                    # Clear the entire interaction including the label
                    sys.stdout.write(f"\r\033[{num_rendered_lines-1}A\033[J")
                    sys.stdout.flush()
                    # Print ONLY the final choice concisely
                    print(f"Choice: \033[1;96m{options[idx]}\033[0m")
                else:
                    sys.stdout.write(f"\r\033[{num_rendered_lines}A\033[J")
                    sys.stdout.flush()
                    print(f"Choice: \033[1;96m{options[idx]}\033[0m")
                break
            elif len(key) == 1 and key.lower() == "b": # Back
                if not clear_screen:
                    # Clear the lines we printed
                    sys.stdout.write(f"\r\033[{num_rendered_lines-1}A\033[J")
                    sys.stdout.flush()
                else:
                    sys.stdout.write(f"\r\033[{num_rendered_lines}A\033[J")
                raise BackException()
            elif key == "up" or key == "k":
                idx = (idx - 1) % len(options)
            elif key == "down" or key == "j":
                idx = (idx + 1) % len(options)
            elif key == "\x03": # Ctrl-C
                raise KeyboardInterrupt

    finally:
        # Show cursor
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
        
    return options[idx]

def prompt_confirm(question: str, default: bool = True, description: str | list[str] | None = None, clear_screen: bool = True) -> bool:
    if web_run():
        return default
    """Displays interactive yes/no radio buttons."""
    # Defensive logic for reported UI duplication
    if question.startswith("Would you Would you"):
        question = "Would you" + question[len("Would you Would you"):]
    
    default_str = "yes" if default else "no"

    choice = prompt_radio(question, ["yes", "no"], default_str, description=description, clear_screen=clear_screen)
    return choice == "yes"

def prompt_multiline(prompt: str) -> str:
    if web_run():
        no_terminal_answer(prompt)
    flush_stdin()
    title, desc = split_title_description(prompt)
    print_header(title)
    if desc:
        formatted_desc = desc[0].upper() + desc[1:] if len(desc) > 0 else desc
        print(f"\033[93m💡 {formatted_desc}\033[0m", flush=True)
    print_subtitle("(Type your input. To finish, press Enter then \033[1;97mCtrl-D\033[0m\033[90m on a new line)", hint=True)
    if _ACTIVE_STATUS_BAR:
        _ACTIVE_STATUS_BAR.render(at_bottom=True, force=True, q_msg="Ctrl-D to finish")
    try:
        content = sys.stdin.read()
        return content.strip()
    except EOFError:
        return ""

def print_wrapped_option(option_str: str, indent_size: int = 4, subsequent_indent_size: int = 8) -> None:
    """Prints a menu option line, preserving ANSI colors and wrapping lines with a deeper subsequent indent."""
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
    cols = max(cols, 40)

    import re
    token_pattern = re.compile(r'(\x1b\[[0-9;]*[mK])|(\s+)|([^\s\x1b]+)')
    tokens = [m.group(0) for m in token_pattern.finditer(option_str)]

    lines = []
    current_line_parts = []
    current_line_plain_len = 0
    active_ansi_state = ""

    first_indent_str = " " * indent_size
    subsequent_indent_str = " " * subsequent_indent_size

    max_width = max(cols - indent_size - 2, 20)

    for token in tokens:
        if token.startswith('\x1b'):
            current_line_parts.append(token)
            if token == '\x1b[0m':
                active_ansi_state = ""
            else:
                active_ansi_state = token
        elif token.isspace():
            if current_line_parts:
                current_line_parts.append(token)
                current_line_plain_len += len(token)
        else:
            word_len = len(token)
            if current_line_plain_len + word_len > max_width and current_line_plain_len > 0:
                if active_ansi_state:
                    current_line_parts.append('\x1b[0m')
                lines.append("".join(current_line_parts))

                current_line_parts = []
                max_width = max(cols - subsequent_indent_size - 2, 20)
                if active_ansi_state:
                    current_line_parts.append(active_ansi_state)
                current_line_parts.append(token)
                current_line_plain_len = word_len
            else:
                current_line_parts.append(token)
                current_line_plain_len += word_len

    if current_line_parts:
        lines.append("".join(current_line_parts))

    for i, line in enumerate(lines):
        ind = first_indent_str if i == 0 else subsequent_indent_str
        print(f"{ind}{line}")

def prompt_password(label: str, placeholder: str = "(enter to skip)") -> str:
    if web_run():
        return ""
    """Interactive password input that shows asterisks instead of clear text."""
    if not sys.stdin.isatty():
        return ""

    # Keep the cursor visible while typing into text fields.
    sys.stdout.write("\033[?25h")
    sys.stdout.flush()

    if _ACTIVE_STATUS_BAR:
        _ACTIVE_STATUS_BAR.render(at_bottom=True, force=True, q_msg="Enter to skip")

    try:
        cols, _ = os.get_terminal_size()
    except:
        cols = 80
    cols = max(cols, 40)

    fixed_len = 4 + len(label) + 2
    available_width = cols - fixed_len - 4

    input_text = ""
    bg_style = "\033[48;5;236m"
    fg_style = "\033[1;97m" # Bold White
    placeholder_style = "\033[90m" # Grey
    reset = "\033[0m"
    prompt_label = f"\033[1;96m{label}\033[0m"

    if field_below:
        sys.stdout.write(f"    {prompt_label}\033[K\n")
        sys.stdout.flush()

    try:
        while True:
            # Render current state as asterisks
            if not input_text and placeholder:
                disp_placeholder = placeholder
                if len(disp_placeholder) > available_width:
                    disp_placeholder = disp_placeholder[:available_width - 3] + "..."
                display = f"{placeholder_style}{disp_placeholder}{reset}"
            else:
                stars_len = len(input_text)
                if stars_len > available_width:
                    display = f"{fg_style}{'*' * available_width}{reset}"
                else:
                    display = f"{fg_style}{'*' * stars_len}{reset}"
            
            # Construct the line
            line = f"\r    {prompt_label} {bg_style} {display} {reset}\033[K"
            sys.stdout.write(line)
            sys.stdout.flush()

            key = get_key()

            if key == "enter":
                sys.stdout.write("\n")
                sys.stdout.flush()
                return input_text.strip().strip("'\"")
            elif key == "backspace":
                input_text = input_text[:-1]
            elif key == "space":
                input_text += " "
            elif key == "esc" or key == "\x1b":
                sys.stdout.write("\n")
                raise BackException()
            elif len(key) == 1:
                input_text += key
    finally:
        # Restore cursor
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

def prompt_input(label: str, placeholder: str = "", default: str = "", allow_back: bool = False, field_below: bool = False, q_msg: str | None = None) -> str:
    if web_run():
        if default:
            return default
        no_terminal_answer(label)
    """Interactive text input with styling, backspace handling, and back-out support."""
    if not sys.stdin.isatty():
        return default

    if _ACTIVE_STATUS_BAR:
        status_hint = q_msg if q_msg is not None else ("Enter to confirm" if default else "Enter to submit | Ctrl-C to exit")
        _ACTIVE_STATUS_BAR.render(at_bottom=True, force=True, q_msg=status_hint)

    def visible_width() -> int:
        try:
            cols, _ = os.get_terminal_size()
        except Exception:
            cols = 80
        # Keep safe margin (4 spaces indent + 2 padding + 10 safety) so the field never wraps on narrow terminals.
        return max(12, cols - 16)

    def trim_text(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        if limit <= 1:
            return text[:limit]
        return text[: max(1, limit - 1)] + "…"

    if field_below:
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

        prompt_label = f"\033[1;96m{label}\033[0m"
        print(f"    {prompt_label}")

        input_text = default
        bg_style = "\033[48;5;236m"
        fg_style = "\033[1;97m" # Bold White
        placeholder_style = "\033[90m" # Grey
        reset = "\033[0m"

        try:
            while True:
                display = input_text
                if not input_text and placeholder:
                    placeholder_text = trim_text(placeholder, visible_width())
                    display = f"{placeholder_style}{placeholder_text}{reset}"
                else:
                    disp_text = input_text
                    if len(disp_text) > visible_width():
                        disp_text = "..." + disp_text[-(visible_width() - 3):]
                    display = f"{fg_style}{disp_text}{reset}"

                line = f"\r\033[K    {bg_style} {display} {reset}\033[K"
                sys.stdout.write(line)
                sys.stdout.flush()

                key = get_key()

                if key == "enter":
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return input_text.strip().strip("'\"") # Remove quotes if pasted
                elif key == "backspace":
                    input_text = input_text[:-1]
                elif key == "space":
                    input_text += " "
                elif key == "esc" or key == "\x1b":
                    sys.stdout.write("\n")
                    raise BackException()
                elif len(key) == 1:
                    # If 'b' or 'B' at the start with no text, treat as back
                    if allow_back and len(input_text) == 0 and key.lower() == "b":
                        sys.stdout.write("\n")
                        raise BackException()
                    input_text += key
                elif key == "up" or key == "down" or key == "left" or key == "right":
                    # For now, ignore arrows to prevent ^[[D being echoed
                    pass
        finally:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()

    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
    cols = max(cols, 40)

    fixed_len = 4 + len(label) + 2
    available_width = max(12, cols - fixed_len - 4)

    input_text = default
    bg_style = "\033[48;5;236m"
    fg_style = "\033[1;97m" # Bold White
    placeholder_style = "\033[90m" # Grey
    reset = "\033[0m"
    prompt_label = f"\033[1;96m{label}\033[0m"

    try:
        while True:
            # Render current state
            if not input_text and placeholder:
                disp_placeholder = placeholder
                if len(disp_placeholder) > available_width:
                    disp_placeholder = disp_placeholder[:available_width - 3] + "..."
                display = f"{placeholder_style}{disp_placeholder}{reset}"
            else:
                disp_text = input_text
                if len(disp_text) > available_width:
                    disp_text = "..." + disp_text[-(available_width - 3):]
                display = f"{fg_style}{disp_text}{reset}"
            
            # Construct the line (indented to match other prompts)
            label_limit = max(12, visible_width() - len(label) - 4)
            prompt_text = trim_text(label, label_limit)
            line = f"\r\033[K    \033[1;96m{prompt_text}\033[0m {bg_style} {display} {reset}\033[K"
            sys.stdout.write(line)
            sys.stdout.flush()

            key = get_key()

            if key == "enter":
                sys.stdout.write("\n")
                sys.stdout.flush()
                return input_text.strip().strip("'\"") # Remove quotes if pasted
            elif key == "backspace":
                input_text = input_text[:-1]
            elif key == "space":
                input_text += " "
            elif key == "esc" or key == "\x1b":
                sys.stdout.write("\n")
                raise BackException()
            elif len(key) == 1:
                # If 'b' or 'B' at the start with no text, treat as back
                if allow_back and len(input_text) == 0 and key.lower() == "b":
                    sys.stdout.write("\n")
                    raise BackException()
                input_text += key
            elif key == "up" or key == "down" or key == "left" or key == "right":
                # For now, ignore arrows to prevent ^[[D being echoed
                pass
    finally:
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

def get_key(blocking: bool = True) -> str:
    """Reads a single keypress, including multi-byte escape sequences for arrows."""
    import tty, termios
    try:
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
    except Exception:
        # If we can't get terminal attributes (e.g., not a tty or terminal is corrupted), fallback to input()
        try:
            return sys.stdin.read(1) if not blocking else input()
        except:
            return ""

    try:
        if not blocking:
            # Set to non-blocking
            import fcntl
            old_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, old_flags | os.O_NONBLOCK)
            try:
                ch = sys.stdin.read(1)
                if not ch: return ""
            except:
                return ""
            finally:
                fcntl.fcntl(fd, fcntl.F_SETFL, old_flags)
        else:
            tty.setraw(sys.stdin.fileno())
            ch = sys.stdin.read(1)
        
        if ch == "\x1b": # Escape sequence
            # Read next 2 chars
            import fcntl
            orig_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, orig_flags | os.O_NONBLOCK)
            try:
                rest = sys.stdin.read(2)
                if rest == "[A": return "up"
                if rest == "[B": return "down"
                if rest == "[C": return "right"
                if rest == "[D": return "left"
            except: pass
            finally:
                fcntl.fcntl(fd, fcntl.F_SETFL, orig_flags)

        if ch == "\x03": # Ctrl-C
            raise KeyboardInterrupt

        if ch == "\r": return "enter"
        if ch == " ": return "space"
        if ch == "\x7f": return "backspace"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

class BackException(Exception): pass
class KeyInterruptException(Exception):
    def __init__(self, key: str, index: int | None = None, value: str | None = None):
        self.key = key
        self.index = index
        self.value = value

def print_divider(char: str = "-", max_width: int | None = None) -> None:
    """Prints a subtle horizontal divider line responsive to terminal width."""
    try:
        columns, _ = os.get_terminal_size()
    except Exception:
        columns = 80
    columns = max(10, columns)
    width = min(columns - 2, max_width) if max_width else max(8, columns - 2)
    print(f"\033[90m{char * width}\033[0m", flush=True)

def format_job_id(job_id: str) -> str:
    return f"\033[1;97m{job_id}\033[0m"

def format_index(i: int) -> str:
    return f"[\033[96m{i}\033[0m]"

def _is_free_option(opt: str) -> bool:
    clean = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", opt).lower().strip()
    return "(free)" in clean or "[free]" in clean or ":free" in clean or "-free" in clean or clean.endswith("free") or clean.startswith("free")

def _build_checkbox_hint(allow_bulk_select: bool, extra_keys: list[str], has_free: bool) -> str:
    parts = ["Arrows: navigate", "Space: toggle"]
    if allow_bulk_select:
        if "a" not in extra_keys:
            parts.append("A: all")
        if "f" not in extra_keys and has_free:
            parts.append("F: free")
        if "n" not in extra_keys and "u" not in extra_keys:
            parts.append("N: none")
    parts.append("Enter: save")
    parts.append("B: back")
    return f"\033[1;90m({', '.join(parts)})\033[0m"

def prompt_checkbox(label: str, options: list[str], defaults: list[str] | None = None, extra_keys: list[str] | None = None, footer: str | None = None, details_map: dict[str, list[str]] | None = None, status_bar: StatusBar | None = None, clear_screen: bool = True, max_selections: int | None = None, footer_actions: list[str] | None = None, details_title: str | None = None, allow_bulk_select: bool = True) -> list[str]:
    if web_run():  # nobody to choose: what's pre-selected, as confirming would
        return [o for o in options if o in (defaults or [])]
    """Displays interactive checkboxes navigated by arrow keys, toggled by space (vertical)."""
    if not sys.stdin.isatty():
        return defaults or []

    defaults = defaults or []
    extra_keys = [k.lower() for k in (extra_keys or [])]
    selected_indices = {i for i, opt in enumerate(options) if opt in defaults}
    idx = 0
    # Ensure starting idx is not a header
    while idx < len(options) and options[idx].startswith("---"):
        idx = (idx + 1) % len(options)
    
    sys.stdout.write("\033[?25l")
    sys.stdout.flush()
    
    error_msg = ""
    has_free_options = any(not opt.startswith("---") and _is_free_option(opt) for opt in options)
    instruction_hint = _build_checkbox_hint(allow_bulk_select, extra_keys, has_free_options)
    
    try:
        first_render = True
        num_rendered_lines = 0
        while True:
            # Redraw strategy
            if clear_screen:
                sys.stdout.write("\033[r\033[?25h\033[0m\r")
                sys.stdout.flush()
                os.system("clear" if os.name != "nt" else "cls")
                sys.stdout.write("\033[?25l")
                sys.stdout.flush()
            elif not first_render:
                sys.stdout.write(f"\033[{num_rendered_lines}A")

            output = []
            # 1. Print Header
            title, desc = split_title_description(label)
            output.append(get_header_string(title))
            if desc:
                formatted_desc = desc[0].upper() + desc[1:] if len(desc) > 0 else desc
                output.append(f"\033[93m💡 {formatted_desc}\033[0m")
            output.append(instruction_hint)
            output.append("")

            
            if error_msg:
                output.append(f"\033[1;91m      ⚠️  {error_msg}\033[0m")
                error_msg = ""

            # 2. Print options
            for i, opt in enumerate(options):
                if opt.startswith("---"):
                    if opt.strip() == "---":
                        output.append("")
                    else:
                        if i > 0 and output and output[-1] != "":
                            output.append("")
                        output.append(f"  \033[1;90m{opt}\033[0m")
                    continue
                cursor = "> " if i == idx else "  "
                checked = "[\033[1;96mx\033[0m]" if i in selected_indices else "[ ]"
                line = f"{cursor}{checked} {opt}"
                
                # Only highlight the entire row if it is currently hovered (idx)
                if i == idx:
                    # Highlight color (Navy Blue for consistency with main menu status bar)
                    hl = "\033[1;97;48;5;25m"
                    res = "\033[0m"
                    # Ensure reset codes inside 'checked' or 'opt' don't break the whole row highlight
                    checked_fixed = checked.replace(res, hl)
                    opt_fixed = opt.replace(res, hl)
                    # \033[K ensures the background color extends to the end of the terminal line
                    line = f"{hl}{cursor}{checked_fixed} {opt_fixed}\033[K{res}"
                
                output.append(line)
            
            # Max selections disclaimer
            if max_selections:
                output.append(f"\033[1;97mSelected machines:\033[0m \033[1;96m{len(selected_indices)} of {max_selections}\033[0m \033[90mmachine limit\033[0m")
            
            if footer:
                output.append("")
                output.append(footer)
            # 3. Print details for current selection
            if details_map:
                current_option = options[idx]
                details = details_map.get(current_option, [])
                if details:
                    output.append("")
                    if details_title:
                        output.append(f"  \033[1;96m{details_title}\033[0m")
                    for line in details:
                        if line.startswith("\033"):
                            output.append(f"  {line}")
                        else:
                            output.append(f"  \033[90m{line}\033[0m")
            
            # 4. Print footer
            if footer_actions:
                output.append("")
                output.append("\033[1;97mActions\033[0m")
                for action in footer_actions:
                    output.append(f"  {action}")
            
            # 5. Print Bottom UI
            try:
                cols, _ = os.get_terminal_size()
            except:
                cols = 80
            divider = "-" * (cols - 2)
            output.append(divider)
            
            final_output = "\n".join(output)
            lines = final_output.split("\n")
            num_rendered_lines = len(lines)
            
            if not clear_screen:
                final_output = "\n".join([line + "\033[K" for line in lines])

            sys.stdout.write(final_output)
            sys.stdout.flush()

            if status_bar:
                orig_sub = status_bar.sub_menu
                status_bar.sub_menu = True
                # Draw the status bar at the bottom. 
                # Note: This uses \0337 / \0338 to save/restore cursor.
                status_bar.render(at_bottom=True, force=True)
                status_bar.sub_menu = orig_sub
            
            first_render = False
            key = get_key()

            if key == "enter":
                if not clear_screen:
                    # Clear the lines we printed
                    sys.stdout.write(f"\r\033[{num_rendered_lines-1}A\033[J")
                    sys.stdout.flush()
                else:
                    # Final render without blue highlight
                    sys.stdout.write(f"\r\033[{num_rendered_lines}A")
                    final_render = []
                    title, desc = split_title_description(label)
                    final_render.append(get_header_string(title))
                    if desc:
                        formatted_desc = desc[0].upper() + desc[1:] if len(desc) > 0 else desc
                        final_render.append(f"\033[93m💡 {formatted_desc}\033[0m")
                    final_render.append(instruction_hint)
                    final_render.append("")
                    if footer:
                        final_render.append(footer)
                        final_render.append("")
                    for i, opt in enumerate(options):
                        if opt.startswith("---"):
                            final_render.append(f"  \033[1;90m{opt}\033[0m")
                            continue
                        checked = "[\033[1;96mx\033[0m]" if i in selected_indices else "[ ]"
                        final_render.append(f"  {checked} {opt}")
                    if footer_actions:
                        final_render.append("")
                        final_render.append("\033[1;97mActions\033[0m")
                        for action in footer_actions:
                            final_render.append(f"  {action}")
                    final_render.append("-" * (cols - 2))
                    final_render.append(f"Choice: \033[1;96m{len(selected_indices)} selected\033[0m")
                    sys.stdout.write("\n".join(final_render) + "\n")
                break
            elif len(key) == 1 and key.lower() == "b": # Back
                if not clear_screen:
                    # Clear the lines we printed
                    sys.stdout.write(f"\r\033[{num_rendered_lines-1}A\033[J")
                    sys.stdout.flush()
                else:
                    sys.stdout.write("\n")
                raise BackException()
            elif key.lower() in extra_keys:
                if not clear_screen:
                    # Clear the lines we printed
                    sys.stdout.write(f"\r\033[{num_rendered_lines-1}A\033[J")
                    sys.stdout.flush()
                else:
                    sys.stdout.write("\n")
                raise KeyInterruptException(key.lower(), index=idx, value=options[idx])
            elif allow_bulk_select and len(key) == 1 and key.lower() == "a": # Select All
                selectable = [i for i, opt in enumerate(options) if not opt.startswith("---")]
                if max_selections and len(selectable) > max_selections:
                    selected_indices = set(selectable[:max_selections])
                    error_msg = f"Maximum of {max_selections} selections allowed."
                else:
                    selected_indices = set(selectable)
            elif allow_bulk_select and len(key) == 1 and key.lower() == "f": # Select Free Only
                free_indices = [i for i, opt in enumerate(options) if not opt.startswith("---") and _is_free_option(opt)]
                if free_indices:
                    if max_selections and len(free_indices) > max_selections:
                        selected_indices = set(free_indices[:max_selections])
                        error_msg = f"Maximum of {max_selections} selections allowed."
                    else:
                        selected_indices = set(free_indices)
                else:
                    error_msg = "No free options found in list."
            elif allow_bulk_select and len(key) == 1 and key.lower() in ("n", "u"): # Deselect All
                selected_indices.clear()
            elif key == "space": # Space
                if idx in selected_indices:
                    selected_indices.remove(idx)
                else:
                    if max_selections and len(selected_indices) >= max_selections:
                        error_msg = f"Maximum of {max_selections} machines allowed for performance."
                    else:
                        selected_indices.add(idx)
            elif key == "up" or key == "k": # Up
                orig = idx
                while True:
                    idx = (idx - 1) % len(options)
                    if not options[idx].startswith("---") or idx == orig:
                        break
            elif key == "down" or key == "j": # Down
                orig = idx
                while True:
                    idx = (idx + 1) % len(options)
                    if not options[idx].startswith("---") or idx == orig:
                        break
            elif key == "\x03": # Ctrl-C
                raise KeyboardInterrupt

    finally:
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
        
    return [options[i] for i in sorted(list(selected_indices))]

def extract_commands() -> tuple[str, str]:
    """Extracts build and test commands from docs/build-test-commands.md"""
    doc_path = DOCS_DIR / "build-test-commands.md"

    def default_xcode_command(action: str) -> str | None:
        if PROJECT_CONFIG.xcode_workspace:
            base = f"xcodebuild {action} -workspace {shlex.quote(PROJECT_CONFIG.xcode_workspace)}"
        elif PROJECT_CONFIG.xcode_project:
            base = f"xcodebuild {action} -project {shlex.quote(PROJECT_CONFIG.xcode_project)}"
        else:
            return None
        if PROJECT_CONFIG.scheme:
            base += f" -scheme {shlex.quote(PROJECT_CONFIG.scheme)}"
        return base

    default_build = PROJECT_CONFIG.build_command or default_xcode_command("build")
    default_test = PROJECT_CONFIG.test_command or default_xcode_command("test")
    if not default_build or not default_test:
        from orchestrator.stack_detection import detect_project_stack

        stack = detect_project_stack(ROOT)
        default_build = default_build or stack.build_command
        default_test = default_test or stack.test_command

    build = default_build
    test = default_test

    if doc_path.exists():
        content = doc_path.read_text(encoding="utf-8")
        # Accept neutral headings and legacy generated iOS headings. Do not
        # borrow a command from a later section when a section has no code block.
        def documented_command(heading: str) -> str | None:
            pattern = rf"^## (?:iOS app )?{heading}\s*$((?:(?!^## ).)*?)^```bash\s*\n(.*?)^```"
            match = re.search(pattern, content, re.MULTILINE | re.DOTALL | re.IGNORECASE)
            return match.group(2).strip() if match else None

        build = PROJECT_CONFIG.build_command or documented_command("build") or default_build
        test = PROJECT_CONFIG.test_command or documented_command("tests?") or default_test

    if not build or not test:
        raise ValueError(
            "Configure build_command and test_command in .orchestrator/project.json "
            "or document them under ## Build and ## Tests in docs/build-test-commands.md."
        )

    build = build.replace("$(pwd)", str(ROOT))
    test = test.replace("$(pwd)", str(ROOT))

    # Ensure Xcode commands have a simulator destination.
    if "xcodebuild" in build and "-destination" not in build:
        build += f" -destination {shlex.quote(get_best_simulator_destination())}"
    if "xcodebuild" in test and "-destination" not in test:
        test += f" -destination {shlex.quote(get_best_simulator_destination())}"

    # Ensure Xcode commands have derivedDataPath without mutating custom shell commands.
    if "xcodebuild" in build and "-derivedDataPath" not in build:
        build += f" -derivedDataPath {shlex.quote(PROJECT_CONFIG.derived_data_path)}"
    if "xcodebuild" in test and "-derivedDataPath" not in test:
        test += f" -derivedDataPath {shlex.quote(PROJECT_CONFIG.derived_data_path)}"

    return build, test
def extract_destination_from_command(command: str) -> str | None:
    """Extracts the destination argument from a shell command string."""
    try:
        parts = shlex.split(command)
        for i in range(len(parts)):
            if parts[i] == "-destination" and i + 1 < len(parts):
                return parts[i + 1]
    except Exception:
        pass
    return None

def command_with_destination(command: str, destination: str) -> str:
    """Replaces or injects -destination <destination> into a shell command string."""
    try:
        parts = shlex.split(command)
    except Exception:
        return f"{command} -destination {shlex.quote(destination)}"
    cleaned: list[str] = []
    i = 0
    while i < len(parts):
        if parts[i] == "-destination":
            i += 2
            continue
        cleaned.append(parts[i])
        i += 1
    cleaned.extend(["-destination", destination])
    return shlex.join(cleaned)

def get_best_simulator_destination() -> str:
    """
    Intelligently finds the best available iOS simulator destination.
    Priority: 1. Booted devices, 2. Latest iOS version, 3. iPhone over iPad.
    """
    try:
        def parse_version(v_str: str) -> tuple[int, ...]:
            parts = re.findall(r"(\d+)", v_str)
            return tuple(map(int, parts))

        res = subprocess.run(["xcrun", "simctl", "list", "devices", "available", "--json"], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        devices_by_runtime = data.get("devices", {})

        all_candidates = []
        for runtime, devices in devices_by_runtime.items():
            if "iOS" not in runtime:
                continue

            version = parse_version(runtime)
            for d in devices:
                if d.get("isAvailable") == False: continue

                all_candidates.append({
                    "udid": d["udid"],
                    "name": d["name"],
                    "booted": d.get("state") == "Booted",
                    "version": version,
                    "is_iphone": "iPhone" in d["name"]
                })

        if not all_candidates:
            return "platform=iOS Simulator,name=iPhone 16"

        def sort_key(c):
            return (
                not c["booted"],            # False (Booted) comes before True
                [-x for x in c["version"]], # Higher versions first
                not c["is_iphone"],         # iPhone first
                c["name"]
            )

        best = sorted(all_candidates, key=sort_key)[0]
        return f"platform=iOS Simulator,id={best['udid']}"

    except Exception:
        return "platform=iOS Simulator,name=iPhone 16"

def get_fallback_simulator_destinations(primary_dest: str | None = None) -> list[str]:
    """
    Returns an ordered list of candidate simulator destinations for fallback retries.
    """
    destinations: list[str] = []
    
    if primary_dest:
        clean_primary = re.sub(r",arch=[^,]+", "", primary_dest)
        if clean_primary not in destinations:
            destinations.append(clean_primary)

    try:
        res = subprocess.run(["xcrun", "simctl", "list", "devices", "available", "--json"], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        devices_by_runtime = data.get("devices", {})

        # 1. Booted devices first
        for runtime, devices in devices_by_runtime.items():
            if "iOS" not in runtime: continue
            for d in devices:
                if d.get("isAvailable") != False and d.get("state") == "Booted":
                    d_id = f"platform=iOS Simulator,id={d['udid']}"
                    d_name = f"platform=iOS Simulator,name={d['name']}"
                    if d_id not in destinations: destinations.append(d_id)
                    if d_name not in destinations: destinations.append(d_name)

        # 2. Available iPhones by name and id
        for runtime, devices in devices_by_runtime.items():
            if "iOS" not in runtime: continue
            for d in devices:
                if d.get("isAvailable") != False and "iPhone" in d.get("name", ""):
                    d_name = f"platform=iOS Simulator,name={d['name']}"
                    d_id = f"platform=iOS Simulator,id={d['udid']}"
                    if d_name not in destinations: destinations.append(d_name)
                    if d_id not in destinations: destinations.append(d_id)
    except Exception:
        pass

    # 3. Standard well-known model names
    for name in ["iPhone 16", "iPhone 17", "iPhone 16 Pro", "iPhone 15", "iPhone 15 Pro", "iPhone 14"]:
        d_name = f"platform=iOS Simulator,name={name}"
        if d_name not in destinations:
            destinations.append(d_name)

    # 4. Generic latest OS
    for generic in ["platform=iOS Simulator,OS=latest", "generic/platform=iOS"]:
        if generic not in destinations:
            destinations.append(generic)

    return destinations

def get_simulator_diagnostic() -> dict[str, Any]:
    """
    Checks the system's iOS simulator health and runtime availability.
    """
    diag: dict[str, Any] = {
        "has_simctl": False,
        "has_runtimes": False,
        "runtimes": [],
        "available_devices_count": 0,
        "booted_devices_count": 0,
        "best_destination": None,
        "is_concrete": False,
        "error_message": ""
    }
    import shutil
    if shutil.which("xcrun") is None:
        diag["error_message"] = "Xcode Command Line Tools / xcrun is not installed."
        return diag

    diag["has_simctl"] = True
    try:
        r_res = subprocess.run(["xcrun", "simctl", "list", "runtimes", "--json"], capture_output=True, text=True, timeout=5.0)
        if r_res.returncode == 0:
            r_data = json.loads(r_res.stdout)
            runtimes = [r["name"] for r in r_data.get("runtimes", []) if "iOS" in r.get("name", "")]
            diag["runtimes"] = runtimes
            diag["has_runtimes"] = len(runtimes) > 0

        d_res = subprocess.run(["xcrun", "simctl", "list", "devices", "available", "--json"], capture_output=True, text=True, timeout=5.0)
        if d_res.returncode == 0:
            d_data = json.loads(d_res.stdout)
            devices_by_runtime = d_data.get("devices", {})
            total_avail = 0
            total_booted = 0
            for rt, devs in devices_by_runtime.items():
                if "iOS" not in rt: continue
                for d in devs:
                    if d.get("isAvailable") != False:
                        total_avail += 1
                        if d.get("state") == "Booted":
                            total_booted += 1
            diag["available_devices_count"] = total_avail
            diag["booted_devices_count"] = total_booted
    except Exception as e:
        diag["error_message"] = str(e)

    dest = get_best_simulator_destination()
    diag["best_destination"] = dest
    diag["is_concrete"] = "id=" in dest
    return diag
def get_test_plan_flags(plan_path: Path) -> str:
    """
    Manually parses an .xctestplan file and returns -only-testing flags.
    This bypasses xcodebuild issues with reading test plan files directly.
    """
    if not plan_path.exists():
        return ""
    
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        flags = []
        for target in data.get("testTargets", []):
            target_name = target.get("target", {}).get("name", PROJECT_CONFIG.test_target)
            selected = target.get("selectedTests", [])
            skipped = target.get("skippedTests", [])
            
            if selected:
                for t in selected:
                    flags.append(f"-only-testing:{target_name}/{t}")
            elif skipped:
                # If no specific tests are selected, we include the whole target but skip specific ones
                flags.append(f"-only-testing:{target_name}")
                for t in skipped:
                    flags.append(f"-skip-testing:{target_name}/{t}")
            else:
                # No selection/skips, just run the whole target
                flags.append(f"-only-testing:{target_name}")
                
        return " ".join(flags)
    except Exception as e:
        # Fallback to just using the name if parsing fails
        return f"-testPlan {plan_path.stem}"

_STATUS_BAR_NESTING = 0
_ACTIVE_STATUS_BAR = None

class ProgressIndicator:
    def __init__(self, label: str = "Thinking", hint: str = "Ctrl-C to abort"):
        self.label = label
        self.hint = hint
        self.start_time = datetime.now()
        self.frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        self.frame_idx = 0
        self.last_render_time = 0.0
        self._cursor_hidden = False
        # Silent mode ONLY if we are being called by a worker/orchestrator
        # 'dev_console' is the UI parent and should NOT be silent,
        # UNLESS specifically requested (e.g. to avoid double spinners).
        self.is_silent = os.environ.get("AI_REQUEST_SOURCE") == "orchestrator" or os.environ.get("AI_PROGRESS_SILENT") == "1"

    def hide_cursor(self):
        if self.is_silent or self._cursor_hidden or not sys.stdout.isatty():
            return
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        self._cursor_hidden = True

    def restore_cursor(self):
        if self.is_silent or not self._cursor_hidden:
            return
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()
        self._cursor_hidden = False

    def get_line(self, last_activity_time: float | None = None) -> str:
        """Returns the formatted progress line without escape sequences for positioning."""
        elapsed = datetime.now() - self.start_time
        seconds = int(elapsed.total_seconds())
        minutes, seconds = divmod(seconds, 60)
        timer_str = f"{minutes}m {seconds}s" if minutes > 0 else f"{seconds}s"
        
        activity_str = ""
        if last_activity_time:
            import time
            idle_sec = int(time.time() - last_activity_time)
            if idle_sec > 5:
                activity_str = f", idle {idle_sec}s"

        spinner = self.frames[self.frame_idx]
        self.frame_idx = (self.frame_idx + 1) % len(self.frames)
        
        # Prevent terminal wrapping which spawns duplicate lines
        try:
            cols, _ = os.get_terminal_size()
        except Exception:
            cols = 80
            
        max_width = max(15, cols - 2)

        label_text = self.label.strip() if self.label else "Thinking"
        if not label_text.endswith("...") and not label_text.endswith(":") and not label_text.endswith("."):
            label_text = f"{label_text}..."

        hint = self.hint.strip() if self.hint else ""
        short_hint = "Ctrl-C" if "ctrl-c" in hint.lower() else hint

        # Determine meta candidate strings in descending order of verbosity
        meta_candidates: list[str] = []
        if hint:
            meta_candidates.append(f"{hint}, {timer_str}{activity_str}")
            if short_hint != hint:
                meta_candidates.append(f"{short_hint}, {timer_str}{activity_str}")
        if activity_str:
            meta_candidates.append(f"{timer_str}{activity_str}")
        meta_candidates.append(timer_str)
        meta_candidates.append("")

        chosen_meta = None
        final_label = label_text

        # 1. First preference: find the most verbose meta candidate where the ENTIRE label fits without truncation
        for meta in meta_candidates:
            meta_len = (len(meta) + 3) if meta else 0  # +3 for " (" and ")"
            avail = max_width - 2 - meta_len
            if avail >= len(label_text):
                chosen_meta = meta
                final_label = label_text
                break

        # 2. Second preference: if full label doesn't fit with full meta, pick a concise meta that leaves ample room for the label
        if chosen_meta is None:
            for meta in meta_candidates:
                meta_len = (len(meta) + 3) if meta else 0
                avail = max_width - 2 - meta_len
                # Only use this meta if it leaves at least 18 chars for the label
                if avail >= 18:
                    chosen_meta = meta
                    final_label = label_text[:avail - 3] + "..."
                    break
            else:
                # Fallback to no meta at all to give the label maximum possible width
                chosen_meta = ""
                avail = max(4, max_width - 2)
                final_label = label_text[:avail - 3] + "..." if len(label_text) > avail else label_text

        if chosen_meta:
            return f"\033[1;96m{spinner}\033[0m {final_label} \033[90m({chosen_meta})\033[0m"
        else:
            return f"\033[1;96m{spinner}\033[0m {final_label}"

    def render(self, force: bool = False, last_activity_time: float | None = None):
        if self.is_silent or not sys.stdout.isatty(): return
        now = time.monotonic()
        if not force and now - self.last_render_time < 0.1: return
        
        global _STATUS_BAR_NESTING, _ACTIVE_STATUS_BAR
        if _STATUS_BAR_NESTING > 0 and _ACTIVE_STATUS_BAR:
            _ACTIVE_STATUS_BAR.render(at_bottom=True, activity=self, force=force)
        else:
            self.hide_cursor()
            sys.stdout.write(f"\r\033[K{self.get_line(last_activity_time)}")
            sys.stdout.flush()
        self.last_render_time = now

    def clear(self):
        if self.is_silent or not sys.stdout.isatty(): return
        global _STATUS_BAR_NESTING, _ACTIVE_STATUS_BAR
        if _STATUS_BAR_NESTING > 0 and _ACTIVE_STATUS_BAR:
            _ACTIVE_STATUS_BAR.activity_indicator = None
            _ACTIVE_STATUS_BAR.render(at_bottom=True, force=True)
        else:
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()
        self.restore_cursor()

    def __enter__(self):
        self.start_time = datetime.now()
        self.render(force=True)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.clear()

class StatusBar:
    def __init__(self, job: dict[str, Any] | None = None, is_processing: bool = False, sub_menu: bool = False):
        self.job = job or {}
        self.is_processing = is_processing
        self.sub_menu = sub_menu
        self.q_count = 0
        self.directory = ROOT.name
        self.branch = self._get_branch()
        self._scroll_region_set = False
        self._last_size = (0, 0)
        self._last_render_time = 0.0
        self.activity_indicator: ProgressIndicator | None = None
        self._cursor_hidden = False
        # Silent mode ONLY if we are being called by a worker/orchestrator
        self.is_silent = os.environ.get("AI_REQUEST_SOURCE") == "orchestrator" or os.environ.get("AI_PROGRESS_SILENT") == "1"
        self._last_rendered_lines = 0
        self.anchor_to_bottom = True
        try:
            settings_path = CONFIG_DIR / "settings.json"
            if settings_path.exists():
                settings = read_json(settings_path)
                self.anchor_to_bottom = settings.get("anchor_prompt_to_bottom", True)
        except:
            pass
        
        allowed = self.job.get("allowed_machines") or self.job.get("session_machines", [])
        online = self.job.get("online_machines")
        
        if online is not None:
            self.machines = f"{len(online)}/{len(allowed)}" if len(online) != len(allowed) else str(len(allowed))
        else:
            self.machines = str(len(allowed))
            
        self.models = len(self.job.get("allowed_models") or self.job.get("session_models", []))
        self.active_model = self.job.get("actual_builder_used") or self.job.get("actual_planner_used")

    def _get_branch(self) -> str:
        try: return subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(ROOT)).decode("utf-8").strip()
        except: return "unknown"

    def _get_size(self) -> tuple[int, int]:
        try:
            columns, lines = os.get_terminal_size()
            return columns, lines
        except:
            return 80, 24

    def __enter__(self):
        global _STATUS_BAR_NESTING, _ACTIVE_STATUS_BAR
        _STATUS_BAR_NESTING += 1
        _ACTIVE_STATUS_BAR = self
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        global _STATUS_BAR_NESTING, _ACTIVE_STATUS_BAR
        _STATUS_BAR_NESTING -= 1
        if _STATUS_BAR_NESTING <= 0:
            self.reset_scroll_region(force=True)
            _STATUS_BAR_NESTING = 0
            _ACTIVE_STATUS_BAR = None

    def set_scroll_region(self):
        if not self.anchor_to_bottom: return
        if not sys.stdin.isatty(): return
        cols, lines = self._get_size()
        self._last_size = (cols, lines)
        # Scroll region ends at lines-4.
        cursor_code = ""
        if self.is_processing and sys.stdout.isatty():
            cursor_code = "\033[?25l"
            self._cursor_hidden = True
        sys.stdout.write(f"{cursor_code}\0337\033[1;{lines-4}r\0338")
        sys.stdout.flush()
        self._scroll_region_set = True

    def reset_scroll_region(self, force: bool = False):
        if self.anchor_to_bottom or force:
            if self._scroll_region_set or force:
                _, lines = self._get_size()
                # \0337: save cursor position
                # \033[r: reset scroll region to full screen
                # \033[?25h: show cursor
                # \0338: restore cursor position so output doesn't jump to the bottom of the screen
                sys.stdout.write(f"\0337\033[r\033[?25h\0338")
                sys.stdout.flush()
                self._scroll_region_set = False
                self._cursor_hidden = False

    def clear_footer(self):
        """Fully wipes the bottom 4 lines where the footer lives."""
        if not self.anchor_to_bottom: return
        _, lines = self._get_size()
        cmd = "\0337" # Save cursor
        for i in range(lines - 3, lines + 1):
            cmd += f"\033[{i};1H\033[K"
        cmd += "\0338"
        sys.stdout.write(cmd)
        sys.stdout.flush()

    def render(self, at_bottom: bool = True, force: bool = False, prompt: str | None = None, activity: ProgressIndicator | None = None, q_msg: str | None = None):
        if self.is_silent: return
        if not self.anchor_to_bottom:
            at_bottom = False
        now = time.monotonic()
        # Rate limit frequent renders unless forced
        if not force and at_bottom and now - self._last_render_time < 0.05:
            return
        self._last_render_time = now
        
        if activity:
            self.activity_indicator = activity

        # Auto-set scroll region if we want to render at bottom but haven't yet
        if at_bottom and not self._scroll_region_set:
            self.set_scroll_region()

        if q_msg is None:
            if self.is_processing:
                q_msg = "Ctrl-C to abort"
            elif self.sub_menu:
                q_msg = "B to go back"
            else:
                q_msg = "Ctrl-C to quit"
            
        model_info = f"models: {self.models}"
        if self.active_model:
            model_info = f"model: {self.active_model}"
            
        meta = f"dir: {self.directory} | branch: {self.branch} | machines: {self.machines} | {model_info}"
        columns, lines = self._get_size()
        
        if self._scroll_region_set and (columns, lines) != self._last_size:
            self.set_scroll_region()

        cols = max(10, columns - 2)
        prompt_width = max(12, len(q_msg))
        content = f" {q_msg:<{prompt_width}} | {meta}"
        if len(content) > cols:
            content = content[:cols-3] + "..."
        else:
            content = content + (" " * (cols - len(content)))

        bar = f"\033[1;48;5;25;97m{content}\033[0m"
        divider = "\033[90m" + ("-" * cols) + "\033[0m"
        
        if at_bottom:
            # We construct the entire 4-line footer in one sequence
            cmd = "\0337" # Save cursor
            
            # Line L: Metadata Bar
            cmd += f"\033[{lines};1H\r{bar}\033[K"

            # Line L-1: Divider
            cmd += f"\033[{lines-1};1H\r{divider}\033[K"
            
            # Line L-3: Activity (Progress)
            act_line = self.activity_indicator.get_line() if self.activity_indicator else ""
            cmd += f"\033[{lines-3};1H\r\033[K{act_line}"
            
            # Line L-2: User Prompt (Draw LAST to leave cursor here if prompting)
            prompt_str = prompt if prompt else ""
            cmd += f"\033[{lines-2};1H\r\033[K{prompt_str}"
            
            if not prompt:
                # Restore cursor position and hide cursor if NOT showing a prompt
                cmd += "\033[?25l\0338"
            else:
                # Ensure cursor is visible if prompt is shown
                cmd += "\033[?25h"
            
            sys.stdout.write(cmd)
            sys.stdout.flush()
        else:
            # We want the layout to be:
            # 1. Activity line (if any)
            # 2. Spacer line (if prompt)
            # 3. Prompt (if any)
            # 4. Divider
            # 5. Bar (footer)
            
            act_line = ""
            if activity:
                act_line = self.activity_indicator.get_line() if self.activity_indicator else ""

            # Determine cursor movement to overwrite previous render
            last_lines = getattr(self, "_last_rendered_lines", 0)
            last_had_prompt = getattr(self, "_last_had_prompt", False)
            
            cmd = ""
            if last_lines > 0:
                # If the last render had a prompt, the cursor was left on the prompt line.
                # Since the prompt line is the 3rd line from the bottom of the printed block,
                # the distance to the top of the render block is (last_lines - 3).
                # Otherwise, the cursor was left on the bottom line, so distance to top is (last_lines - 1).
                lines_to_move = (last_lines - 3) if last_had_prompt else (last_lines - 1)
                if lines_to_move > 0:
                    cmd += f"\033[{lines_to_move}A\r"
            
            total_lines = 0
            
            # 1. Write activity
            if act_line:
                cmd += f"{act_line}\033[K\n"
                total_lines += 1
            
            # 2. Write spacer and prompt placeholder
            if prompt:
                cmd += "\033[K\n"     # Spacer line
                cmd += "\033[K\n"     # Prompt line placeholder
                total_lines += 2
            
            # 3. Write divider and bar
            cmd += f"{divider}\033[K\n"
            cmd += f"{bar}\033[K"
            total_lines += 2          # Note: bar doesn't end with a newline in cmd
            
            # 4. Draw the prompt last and leave the cursor there
            if prompt:
                cmd += "\033[2A\r"    # Move up 2 lines (over bar and divider)
                cmd += f"{prompt}\033[K"
            
            self._last_rendered_lines = total_lines
            self._last_had_prompt = bool(prompt)
            
            sys.stdout.write(cmd)
            sys.stdout.flush()

def cleanup_terminal():
    try:
        columns, lines = os.get_terminal_size()
    except:
        lines = 24
    try:
        # 1. Reset terminal mode (restore ONLCR / carriage returns)
        if os.name != "nt":
            os.system("stty sane 2>/dev/null")
            
        # 2. Reset scroll region, show cursor, move to bottom
        # \033[r: Reset scroll region
        # \033[?25h: Show cursor
        # \033[lines;1H: Move to bottom line
        sys.stdout.write(f"\033[r\033[?25h\033[{lines};1H\n")
        sys.stdout.flush()
    except: pass

def get_choice_prompt(label: str, hint: str, show_cursor: bool = True) -> str:
    """Returns a styled prompt with a dark grey background and positional offset."""
    placeholder = f" {hint} "
    cursor_code = "\033[?25h" if show_cursor else "\033[?25l"
    return f"{cursor_code}\033[1;96m{label}\033[0m \033[48;5;236m\033[90m{placeholder}\033[0m\033[{len(placeholder)}D"

def print_choice_prompt(label: str, hint: str) -> None:
    """Prints a choice prompt at the current cursor position."""
    sys.stdout.write(get_choice_prompt(label, hint))
    sys.stdout.flush()

def clear_choice_placeholder() -> None:
    """Clears any remaining characters on the current line (usually placeholder text)."""
    sys.stdout.write("\033[K")
    sys.stdout.flush()

def split_title_description(text: str) -> tuple[str, str | None]:
    """Splits a title and description from strings like 'Title (description):' or 'Title: description'."""
    text = text.strip()
    if text.endswith(":"):
        text = text[:-1].strip()
    
    if "(" in text and ")" in text:
        start = text.find("(")
        end = text.rfind(")")
        title = text[:start].strip()
        description = text[start+1:end].strip()
        return title, description
    elif ":" in text:
        parts = text.split(":", 1)
        return parts[0].strip(), parts[1].strip()
    return text, None

def visible_width(text: str) -> int:
    """Calculates the visible column width of a string on a terminal,
    stripping ANSI escape sequences and accounting for wide characters/emojis."""
    clean = re.sub(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\^\[\[?[A-Za-z0-9_~]*', '', text)
    width = 0
    for char in clean:
        ea = unicodedata.east_asian_width(char)
        if ea in ('W', 'F'):
            width += 2
        elif ord(char) >= 0x1F000 or (0x2600 <= ord(char) <= 0x27BF) or (0x2B00 <= ord(char) <= 0x2BFF):
            width += 2
        elif unicodedata.category(char) == 'Mn':
            width += 0
        else:
            width += 1
    return width


def fit_to_visible_width(text: str, max_width: int, ellipsis: str = "…") -> str:
    """Truncates text so that its visible width does not exceed max_width.
    Preserves text integrity and appends ellipsis if truncated."""
    if max_width <= 0:
        return ""
    if visible_width(text) <= max_width:
        return text
    
    ell_w = visible_width(ellipsis)
    target_w = max(1, max_width - ell_w)
    current_w = 0
    result_chars = []
    for char in text:
        char_w = visible_width(char)
        if current_w + char_w > target_w:
            break
        result_chars.append(char)
        current_w += char_w
    return "".join(result_chars).rstrip() + ellipsis


def get_header_string(text: str, subtitle: str | None = None) -> str:
    """Returns a centered header string with equals signs in cyan, responsive to terminal width."""
    text = text.strip().rstrip(":").upper()
    text = re.sub(r"\(([^)]*)\)", lambda match: f"({match.group(1).lower()})", text)
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = max(80, visible_width(text) + 6)
    
    cols = max(20, cols)
    safe_cols = max(16, cols - 2)
    max_text_width = max(6, safe_cols - 4)
    if visible_width(text) > max_text_width:
        text = fit_to_visible_width(text, max_text_width)
    text_w = visible_width(text)
    avail_space = max(2, safe_cols - text_w - 2)
    left_pad_len = avail_space // 2
    right_pad_len = avail_space - left_pad_len
    left_padding = "=" * max(1, left_pad_len)
    right_padding = "=" * max(1, right_pad_len)
    header_line = f"\n\033[1;96m{left_padding} {text} {right_padding}\033[0m"
    if subtitle:
        sub_line = format_subtitle(subtitle)
        return f"{header_line}\n{sub_line}"
    return header_line


def print_header(text: str, subtitle: str | None = None) -> None:
    """Prints a centered header with equals signs, responsive to terminal width, with optional subtitle."""
    print(get_header_string(text, subtitle=subtitle))


def format_section_header(title: str) -> str:
    """Returns a consistently styled section header in bold white."""
    return f"\033[1;97m{title}\033[0m"


def print_section(title: str, subtitle: str | None = None) -> None:
    """Prints a section header in bold white and an optional subtitle in muted gray."""
    print(format_section_header(title))
    if subtitle:
        print_subtitle(subtitle)


def format_subtitle(text: str, hint: bool = False) -> str:
    """Returns a subtitle or hint string formatted with consistent muted colors."""
    if hint:
        return f"\033[1;90m{text}\033[0m"
    return f"\033[90m{text}\033[0m"


DEFAULT_EXCLUDED_DIRS = (
    ".git", ".worktrees", "node_modules", "DerivedData", ".build", "build",
    ".orchestrator/output", ".orchestrator/logs", "__pycache__", "tmp",
)


def list_workspace_files(cwd: Path | str, *, include_excluded: bool = False, limit: int = 500) -> list[str]:
    """List workspace files (tracked + untracked changes), pruning excluded dirs before traversal."""
    root = Path(cwd)
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if res.returncode == 0:
            files = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
            if not include_excluded:
                files = [
                    f for f in files
                    if not any(part in DEFAULT_EXCLUDED_DIRS or f.startswith(ex + "/") for ex in DEFAULT_EXCLUDED_DIRS for part in Path(f).parts)
                ]
            return list(dict.fromkeys(files))[:limit]
    except Exception:
        pass
    out: list[str] = []
    excluded_names = {ex.split("/")[-1] for ex in DEFAULT_EXCLUDED_DIRS}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        if not include_excluded:
            dirnames[:] = [
                d for d in sorted(dirnames)
                if d not in excluded_names and str(rel_dir / d).lstrip("./") not in DEFAULT_EXCLUDED_DIRS
            ]
        else:
            dirnames.sort()
        for fname in sorted(filenames):
            rel = str((rel_dir / fname)) if str(rel_dir) != "." else fname
            out.append(rel)
            if len(out) >= limit:
                return out
    return out


def emit_progress(event: str, *, stage: str = "", **fields: Any) -> None:
    """Emit a structured progress event for RunProgress without altering terminal formatting."""
    payload: dict[str, Any] = {"event": event}
    if stage:
        payload["stage"] = stage
    for key, val in fields.items():
        if val is not None:
            payload[key] = val
    print(f"[progress] {json.dumps(payload, separators=(',', ':'))}", flush=True)


def print_subtitle(text: str, hint: bool = False) -> None:
    """Prints a subtitle or description line, ensuring proper style."""
    print(format_subtitle(text, hint=hint))


def print_phase(phase: str, subtext: str | None = None):
    p_map = {
        "planning": ("🧠", "PLANNING"),
        "spec_synthesis": ("📋", "SPEC SYNTHESIS"),
        "risk_assessment": ("⚖️", "RISK ASSESSMENT"),
        "intent_gate": ("🚦", "INTENT GATE"),
        "execution_planning": ("🗺️", "EXECUTION PLANNING"),
        "plan_gate": ("🛡️", "PLAN GATE"),
        "replanning": ("🔄", "REPLANNING"),
        "previewing": ("🎮", "PREVIEWING"),
        "analyzing_feedback": ("🔍", "ANALYZING FEEDBACK"),
        "refining": ("✨", "REFINING"),
        "refactoring": ("🧹", "REFACTORING"),
        "reverting": ("⏪", "REVERTING"),
        "scheduling": ("📡", "SCHEDULING"),
        "execution": ("🏗️", "EXECUTION"),
        "verification": ("🧪", "VERIFICATION"),
        "review": ("👀", "REVIEW"),
        "complete": ("✅", "COMPLETE"),
        "exporting": ("📦", "EXPORTING"),
        "delivery": ("🚀", "DELIVERY"),
        "investigation": ("🔍", "INVESTIGATION"),
        "implementation": ("⚙️", "IMPLEMENTATION"),
        "building": ("🔨", "BUILDING"),
        "testing": ("🧪", "TESTING"),
        "git_prep": ("🌿", "GIT PREP"),
        "status_update": ("📊", "STATUS UPDATE"),
        "debug_loop": ("🐞", "DEBUG LOOP"),
        "agent_thinking": ("💭", "AI THINKING"),
        "pull_request": ("🔀", "PULL REQUEST"),
        "cleanup": ("🧹", "CLEANUP"),
    }
    icon, label = p_map.get(phase.lower(), ("⚙️", phase.upper().replace("_", " ")))
    
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
        
    cols = max(20, cols)
    safe_cols = max(16, cols - 2)
    
    prefix = f"{icon} {label}"
    if subtext:
        header_text = f"{prefix}: {subtext.strip().upper()}"
    else:
        header_text = prefix
        
    max_text_w = max(6, safe_cols - 4)
    if visible_width(header_text) > max_text_w:
        if subtext:
            pref_w = visible_width(f"{prefix}: ")
            avail_sub_w = max(4, max_text_w - pref_w)
            short_sub = fit_to_visible_width(subtext.strip().upper(), avail_sub_w)
            header_text = f"{prefix}: {short_sub}"
            if visible_width(header_text) > max_text_w:
                header_text = fit_to_visible_width(header_text, max_text_w)
        else:
            header_text = fit_to_visible_width(header_text, max_text_w)
            
    text_w = visible_width(header_text)
    avail_space = max(2, safe_cols - text_w - 2)
    left_padding = avail_space // 2
    right_padding = avail_space - left_padding
    left_pad = "=" * max(1, left_padding)
    right_pad = "=" * max(1, right_padding)

    print(f"\n\033[1;96m{left_pad} {header_text} {right_pad}\033[0m", flush=True)


def get_phase_name(phase: str) -> str:
    return phase.replace("-", " ").capitalize()


def extract_step_from_line(line: str) -> str | None:
    """Parses step, phase, or sub-task description from stdout/stderr lines and returns a clean, user-friendly step label."""
    if not line:
        return None
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\^\[\[?[A-Za-z0-9_~]*')
    clean = ansi_escape.sub('', line).strip()
    if not clean:
        return None

    # Strip logging / stream prefixes e.g. "[stderr] ", "[stdout] ", "[tool] ", "[action] ", "[Codex] ", etc.
    payload = re.sub(r'^(?:\[(?:stderr|stdout|tool|action|progress|codex|claude|gemini|antigravity|opencode|error|info|log)\]\s*)+', '', clean, flags=re.IGNORECASE).strip()

    # 1. Match print_phase style: "=== 🧠 PLANNING ===" or "=== ⚙️ SUB-TASK 1/3: ADD AUTH SERVICE ==="
    if payload.startswith("==") and payload.endswith("=="):
        inner = payload.strip("= ")
        # Remove emojis at start
        inner = re.sub(r'^[^\w\s:]+\s*', '', inner).strip()
        
        # Sub-tasks: "SUB-TASK 1/3: ADD AUTH SERVICE" -> "Task 1/3: Add Auth Service"
        subtask_match = re.match(r'sub[- ]?task\s+(\d+/\d+)(?::\s*(.+))?', inner, re.IGNORECASE)
        if subtask_match:
            fraction = subtask_match.group(1)
            title = subtask_match.group(2)
            if title:
                clean_title = title.strip().title()
                return f"Task {fraction}: {clean_title}"
            return f"Working on Task {fraction}"

        # Debug loop: "DEBUG_LOOP: ITERATION 1 (PHASE: PROPOSE)" or "DEBUG 1/8: DIAGNOSING ERRORS"
        debug_match = re.match(r'debug(?:_loop)?(?:\s+(\d+/\d+))?(?::\s*(.+))?', inner, re.IGNORECASE)
        if debug_match:
            fraction = debug_match.group(1)
            sub = debug_match.group(2)
            if sub:
                sub_clean = sub.strip().replace("PHASE:", "").strip().title()
                if fraction:
                    return f"Debugging ({fraction}): {sub_clean}"
                return f"Debugging: {sub_clean}"
            return f"Debugging ({fraction})" if fraction else "Debugging issue"

        phase_lower = inner.lower()
        if "planning" in phase_lower:
            return "Planning feature"
        elif "scheduling" in phase_lower:
            if "syncing" in phase_lower:
                return "Syncing code to worker"
            return "Scheduling worker"
        elif "git_prep" in phase_lower or "git prep" in phase_lower:
            return "Preparing git branch"
        elif "status_update" in phase_lower or "status update" in phase_lower:
            return "Updating job status"
        elif "investigation" in phase_lower:
            return "Investigating issue"
        elif "agent_thinking" in phase_lower:
            if ":" in inner:
                sub = inner.split(":", 1)[1].strip().title()
                return f"AI Thinking: {sub}"
            return "AI reasoning in progress"
        elif "implementation" in phase_lower:
            return "Generating code changes"
        elif "building" in phase_lower:
            return "Building project (xcodebuild)"
        elif "testing" in phase_lower:
            return "Running test suite"
        elif "review" in phase_lower:
            return "Reviewing changes"
        elif "pull_request" in phase_lower or "pull request" in phase_lower:
            return "Creating pull request"
        elif "delivery" in phase_lower:
            return "Distributing build (Firebase)"
        elif "exporting" in phase_lower:
            return "Exporting job package"
        elif "execution" in phase_lower:
            return "Executing workflow"
        else:
            clean_name = inner.split(":", 1)[0].replace("_", " ").title()
            return clean_name

    # 2. Match bracketed steps: "[1/4] Preparing git branch: ai/issue-123..."
    bracket_match = re.match(r'^\[(\d+/\d+)\]\s*(.+)', payload)
    if bracket_match:
        step_num = bracket_match.group(1)
        rest = bracket_match.group(2).strip()
        rest = re.sub(r'\(.*?\)', '', rest).strip()
        rest = re.sub(r'\s+using\s+[\w\-.]+', '', rest).strip()
        rest = re.sub(r':\s*.*$', '', rest).strip()
        rest = rest.rstrip('.').strip()
        if rest:
            return f"[{step_num}] {rest}"

    # 3. Match AI Tool Calls (Read, Edit, Write, Run, Grep, Search, List)
    # E.g. "→ Read ThemisPlayground/ChatGPTAPI.swift [limit=60, offset=1]"
    tool_read = re.search(r'(?:→\s*(?:Read|View)\s+|\b(?:view_file|read_file|read_url_content)\s+|(?:Read|Reading|View)\s+file\s+)([^\s\[\],:]+)', payload, re.IGNORECASE)
    if tool_read:
        target = tool_read.group(1).strip("'\":`")
        name = Path(target).name
        if name and not name.lower().startswith("limit="):
            return f"Reading {name}"

    tool_edit = re.search(r'(?:→\s*(?:Edit|Patch)\s+|\b(?:replace_file_content|edit_file|patch_file)\s+|(?:Edit|Editing|Patch|Patching)\s+file\s+)([^\s\[\],:]+)', payload, re.IGNORECASE)
    if tool_edit:
        target = tool_edit.group(1).strip("'\":`")
        name = Path(target).name
        if name:
            return f"Editing {name}"

    tool_write = re.search(r'(?:→\s*(?:Write|Create)\s+|\b(?:write_to_file|create_file)\s+|(?:Write|Writing)\s+file\s+)([^\s\[\],:]+)', payload, re.IGNORECASE)
    if tool_write:
        target = tool_write.group(1).strip("'\":`")
        name = Path(target).name
        if name:
            return f"Writing {name}"

    tool_cmd = re.search(r'(?:→\s*(?:Run|Execute|Bash)\s+(?:command|cmd|bash|shell)?[:\s]*|\b(?:run_command|execute_command)[:\s]+|(?:Run|Running)\s+command:?\s+)([^\n]+)', payload, re.IGNORECASE)
    if tool_cmd:
        raw_cmd = tool_cmd.group(1).strip("'\":` ")
        tokens = raw_cmd.split()
        if tokens:
            cmd_name = Path(tokens[0]).name
            if len(tokens) > 1 and tokens[1] in ["test", "build", "archive", "clean", "diff", "status", "push", "pull", "commit"]:
                short_cmd = f"{cmd_name} {tokens[1]}"
            elif len(tokens) > 1 and not tokens[1].startswith("-"):
                short_cmd = f"{cmd_name} {tokens[1]}"
            else:
                short_cmd = cmd_name
            if len(short_cmd) > 28:
                short_cmd = short_cmd[:25] + "..."
            return f"Running: {short_cmd}"

    tool_search = re.search(r'(?:→\s*(?:Grep|Search)\s+|\b(?:grep_search|find_by_name|search_web)[:\s]+|(?:Search|Searching)\s+codebase:?\s+)([^\n]+)', payload, re.IGNORECASE)
    if tool_search:
        term = tool_search.group(1).strip()
        term_clean = term.strip("'\":` ")
        if len(term_clean) > 24:
            term_clean = term_clean[:21] + "..."
        return f"Searching: {term_clean}" if term_clean else "Searching codebase"

    tool_list = re.search(r'(?:→\s*List\s*(?:directory|dir)?[:\s]+|\b(?:list_dir|list_directory)[:\s]+|(?:List|Listing)\s+directory:?\s+)([^\n]+)', payload, re.IGNORECASE)
    if tool_list:
        dir_target = tool_list.group(1).strip("'\":` ")
        dir_name = Path(dir_target).name or dir_target
        return f"Listing {dir_name}" if dir_name else "Listing directory"

    # 4. Match specific test case / test suite execution lines (dynamic test feed)
    tc_start = re.search(r"Test [Cc]ase '?(?:-\[)?([^\s'\]]+)(?:\s+([^\s'\]]+))?\]?'?\s+started", payload)
    if tc_start:
        cls_name = tc_start.group(1)
        mth_name = tc_start.group(2)
        if mth_name:
            cls_part = cls_name.split(".")[-1]
            return f"Testing: {cls_part}.{mth_name}"
        else:
            parts = cls_name.split(".")
            name = ".".join(parts[-2:]) if len(parts) >= 2 else cls_name
            return f"Testing: {name}"

    st_start = re.search(r'Test "(?:-\[)?([^"]+)" started', payload)
    if st_start:
        name = st_start.group(1).replace("()", "")
        return f"Testing: {name}"

    xc_pass = re.search(r"(?:Passing|✔)\s+(?:-\[)?([A-Za-z0-9_\.]+)(?:\s+([A-Za-z0-9_]+))?\]?", payload)
    if xc_pass:
        cls_name = xc_pass.group(1)
        mth_name = xc_pass.group(2)
        if mth_name:
            cls_part = cls_name.split(".")[-1]
            return f"Passed: {cls_part}.{mth_name}"
        else:
            parts = cls_name.split(".")
            name = ".".join(parts[-2:]) if len(parts) >= 2 else cls_name
            return f"Passed: {name}"

    xc_fail = re.search(r"(?:Failing|✖|❌)\s+(?:-\[)?([A-Za-z0-9_\.]+)(?:\s+([A-Za-z0-9_]+))?\]?", payload)
    if xc_fail:
        cls_name = xc_fail.group(1)
        mth_name = xc_fail.group(2)
        if mth_name:
            cls_part = cls_name.split(".")[-1]
            return f"Failed: {cls_part}.{mth_name}"
        else:
            parts = cls_name.split(".")
            name = ".".join(parts[-2:]) if len(parts) >= 2 else cls_name
            return f"Failed: {name}"

    ts_start = re.search(r"Test Suite '([^']+)' started", payload) or re.search(r"Test Suite ([^\s]+) started", payload)
    if ts_start:
        suite = ts_start.group(1)
        if suite.lower() in ["all tests", "selected tests"] or suite.endswith(".xctest"):
            return "Running test suite"
        return f"Running suite: {suite}"

    summary_match = re.search(r"Executed (\d+) tests?, with (\d+) failures?", payload)
    if summary_match:
        tot = summary_match.group(1)
        fails = summary_match.group(2)
        return f"Finished {tot} tests ({fails} failures)"

    test_dest = re.search(r"Testing on '([^']+)'", payload)
    if test_dest:
        return f"Testing on {test_dest.group(1)}"

    # 5. Match compiler, test, tool, and progress lines
    if payload.startswith("CompileSwift normal") or payload.startswith("CompileSwift "):
        swift_file_match = re.search(r'/([^/\s]+\.swift)\b', payload)
        if swift_file_match:
            return f"Compiling {swift_file_match.group(1)}"
        return "Compiling Swift sources"
    elif payload.startswith("CompileSwiftSources"):
        return "Compiling Swift sources"
    elif payload.startswith("Compiling "):
        file_match = re.search(r'Compiling\s+([^\s]+)', payload)
        if file_match:
            return f"Compiling {Path(file_match.group(1)).name}"
        return "Compiling Swift sources"
    elif payload.startswith("CompileAssetCatalog"):
        return "Compiling asset catalog"
    elif payload.startswith("CompileStoryboard"):
        return "Compiling storyboards"
    elif payload.startswith("ProcessInfoPlistFile"):
        return "Processing Info.plist"
    elif payload.startswith("PhaseScriptExecution"):
        return "Running build scripts"
    elif payload.startswith("CodeSign"):
        return "Code signing application"
    elif payload.startswith("Ld ") or payload.startswith("Linking "):
        return "Linking binaries"
    elif payload.startswith("Fetching ") and ".git" in payload:
        repo_name = payload.split("/")[-1].replace(".git", "").split()[0]
        return f"Fetching {repo_name}"
    elif payload.startswith("Resolving package ") or payload.startswith("Resolved source packages"):
        return "Resolving package dependencies"
    elif "** TEST EXECUTE **" in payload or ("Test Suite" in payload and "started" in payload):
        return "Running test suite"
    elif "** TEST SUCCEEDED **" in payload or ("Test Suite" in payload and "passed" in payload):
        return "Tests succeeded"
    elif "** TEST FAILED **" in payload or ("Test Suite" in payload and "failed" in payload):
        return "Tests failed"
    elif "** BUILD SUCCEEDED **" in payload:
        return "Build succeeded"
    elif "** BUILD FAILED **" in payload:
        return "Build failed"
    elif "Generating (" in payload or ("received" in payload and "lines of response" in payload):
        return "Generating code"
    elif payload.startswith("Consulting "):
        return "Consulting AI model"
    elif payload.startswith("Creating GitHub issue"):
        return "Creating GitHub issue"
    elif "Archiving project" in payload or payload.startswith("Archiving "):
        return "Archiving project"
    elif "Exporting IPA" in payload or "Exporting " in payload:
        return "Exporting app package"
    elif "Uploading to Firebase" in payload or "Uploading " in payload:
        return "Uploading to Firebase"
    elif "Committing " in payload:
        return "Committing changes"
    elif "Syncing code to " in payload or "syncing code to" in payload.lower():
        return "Syncing code to worker"
    elif "Running build:" in payload:
        return "Building project"
    elif "Running tests:" in payload:
        return "Running test suite"
    elif "Analyzing errors" in payload:
        return "Analyzing build/test errors"

    return None


UPSTREAM_REPEATED = "repeated upstream API error"  # how a model given up on for its provider's errors is reported (llm.run_llm)


class LoopTroubleDetector:
    """
    Monitors process output streams and execution time for stuck loops,
    upstream API retries/overloads, repetitive tool calls, high step counts, and prolonged stalls.
    Emits clean, formatted notifications advising the user when they may want to abort.
    """

    # Edits to one file, each after a failing check with nothing better since, before it reads as churn.
    CHURN_EDITS = 4
    REVERTS = 2

    def __init__(self, start_time: float | None = None, fingerprint: Callable[[], str | None] | None = None):
        """`fingerprint` reads the workspace's content state (builder_check.tree_fingerprint(root, content=True)); with it an
        edit is judged by what it did to the code, without it every edit is taken as new work."""
        self._fingerprint = fingerprint
        self.start_time = start_time if start_time is not None else time.monotonic()
        self.last_output_time = self.start_time
        self.last_notice_time: dict[str, float] = {}

        # Tracking
        self.upstream_errors: dict[str, int] = {}
        # Operations since the agent last changed or resolved anything, as (kind, target). Cleared on every edit or
        # resolved failure: re-reading a file after editing it is new work, not a loop.
        self.recent_ops: list[tuple[str, str]] = []
        self.step_count: int = 0
        self.fired_duration_milestones: set[int] = set()
        self.fired_step_milestones: set[int] = set()
        self.fired_idle_milestones: set[int] = set()
        self.rabbit_hole_reason: str | None = None
        self.resource_failure_reason: str | None = None
        self._pending_run: dict[str, Any] | None = None   # a command that has started and not yet reported how it ended
        self._results_seen = False                        # whether this stream reports results at all (Codex does)
        self._last_run_ok: dict[str, bool] = {}
        self._last_failure_count: int | None = None
        self._settled: str | None = None            # the code state after the last edit took effect
        self._seen_states: list[str] = []           # every state the code has been in this attempt
        self._pending_edit: str | None = None       # an edit whose effect hasn't been looked at yet
        self._reverts = 0
        self._failing_evidence = False              # a check has failed since the outcome last improved
        self._edits_without_gain: dict[str, int] = {}
        self._files_read: set[str] = set()
        self._evidence_attempted: list[str] = []

    def reset(self, start_time: float | None = None) -> None:
        self.start_time = start_time if start_time is not None else time.monotonic()
        self.last_output_time = self.start_time
        self.last_notice_time.clear()
        self.upstream_errors.clear()
        self.recent_ops.clear()
        self.step_count = 0
        self.fired_duration_milestones.clear()
        self.fired_step_milestones.clear()
        self.fired_idle_milestones.clear()
        self.rabbit_hole_reason = None
        self.resource_failure_reason = None
        self._pending_run = None
        self._results_seen = False
        self._last_run_ok.clear()
        self._last_failure_count = None
        self._settled = None
        self._seen_states.clear()
        self._pending_edit = None
        self._reverts = 0
        self._failing_evidence = False
        self._edits_without_gain.clear()
        self._files_read.clear()
        self._evidence_attempted = []

    def should_stop_rabbit_hole(self) -> str | None:
        """Return a non-empty reason when the agent is repeating equivalent work with nothing changing, severe enough to abort."""
        return self.rabbit_hole_reason

    def should_stop_resource_failure(self) -> str | None:
        """A reason when the provider keeps failing (overload, rate limits, dropped connections). That is the provider's
        problem, not a reasoning loop: it goes to model fallback and never counts as the agent's stagnation."""
        return self.resource_failure_reason

    def stagnation_evidence(self) -> dict[str, Any] | None:
        """What a stopped rabbit hole looked like: why, and the operations repeated, for the next attempt's handoff."""
        if not self.rabbit_hole_reason:
            return None
        verbs = {"run": "ran", "edit": "edited"}
        attempted = self._evidence_attempted or list(dict.fromkeys(
            f"{verbs.get(kind, 'read')} {target}" for kind, target in self.recent_ops
        ))
        return {"reason": self.rabbit_hole_reason, "attempted": attempted[-6:]}

    _RESULT_RE = re.compile(r"^(?:(succeeded)|exited\s+(\d+))\s+in\s+[\d.]+\s*m?s\b", re.I)
    _MUTATING_CMD = re.compile(
        r"(?:^|[\s;&|])(?:sed\s+-i|perl\s+-pi|git\s+(?:apply|checkout|restore|reset|stash|commit|merge|rebase|cherry-pick)"
        r"|mv|cp|rm|patch|tee|touch)\b|(?<![0-9&])>>?(?!&)\s*\S"
    )
    _FAILURES_RE = re.compile(r"(\d+)\s+failed\b|failures=(\d+)|(\d+)\s+failures?\b", re.I)

    def _progress(self) -> None:
        """Something changed or got resolved: what was repeated before it no longer counts toward a loop."""
        self.recent_ops.clear()

    def _changed_workspace(self) -> None:
        self._progress()

    def _improved(self) -> None:
        """An outcome got better (a failure resolved, fewer failing tests): the strongest evidence of progress, which
        also forgives the edits and reverts that came before it."""
        self._progress()
        self._failing_evidence = False
        self._edits_without_gain.clear()
        self._reverts = 0

    def _flag(self, reason: str, attempted: list[str] | None = None) -> None:
        if not self.rabbit_hole_reason:
            self.rabbit_hole_reason = reason
            self._evidence_attempted = list(attempted or [])

    def _look_at_code(self) -> str | None:
        if not self._fingerprint:
            return None
        try:
            return self._fingerprint()
        except Exception:
            return None

    def _on_edit(self, target: str, current_time: float) -> list[str]:
        """An edit is not progress by itself: what it did to the code is looked at once the next step starts."""
        notices = self._settle_edit(current_time)
        if self._fingerprint and self._settled is None:
            self._settled = self._look_at_code()   # the state this edit starts from
            if self._settled:
                self._seen_states.append(self._settled)
        self._pending_edit = target
        if not self._fingerprint:
            notices += self._settle_edit(current_time)
        return notices

    def _settle_edit(self, current_time: float) -> list[str]:
        target, self._pending_edit = self._pending_edit, None
        if target is None:
            return []
        state = "new"
        if self._fingerprint:
            now = self._look_at_code()
            if now is not None:
                if now == self._settled:
                    state = "same"      # the edit changed nothing
                elif now in self._seen_states:
                    state = "revert"    # the code is back in a state it was already in
                self._settled = now
                if now not in self._seen_states:
                    self._seen_states.append(now)
                    del self._seen_states[:-32]
        notices: list[str] = []
        if state == "new":
            self._progress()
        elif state == "same":
            notices += self._count_op("edit", target, current_time)
        else:
            self._reverts += 1
            notices += self._count_op("edit", target, current_time)
            if self._reverts >= self.REVERTS:
                self._flag(f"edit/revert cycle: the code went back to an earlier state {self._reverts}x (latest edit to '{target}')",
                           [f"edited {target} back to an earlier state"])
        if state != "same" and self._failing_evidence:
            count = self._edits_without_gain[target] = self._edits_without_gain.get(target, 0) + 1
            if count >= self.CHURN_EDITS:
                self._flag(f"repeated edits to '{target}' ({count}x) without the failing check improving",
                           [f"edited {target} {count}x while checks kept failing"])
        return notices
    def _should_notify(self, key: str, cooldown: float = 45.0, now: float | None = None) -> bool:
        current_time = now if now is not None else time.monotonic()
        last = self.last_notice_time.get(key, 0.0)
        if current_time - last >= cooldown:
            self.last_notice_time[key] = current_time
            return True
        return False

    def record_chunk(self, chunk: str, now: float | None = None) -> list[str]:
        """Analyzes a chunk of streamed output and returns any trouble/loop notifications."""
        notices: list[str] = []
        for line in chunk.splitlines():
            line_notices = self.record_line(line, now=now)
            notices.extend(line_notices)
        return notices

    def record_line(self, line: str, now: float | None = None) -> list[str]:
        """Analyzes a single line for loop/trouble indicators."""
        current_time = now if now is not None else time.monotonic()
        self.last_output_time = current_time
        notices: list[str] = []

        if not line:
            return notices

        ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\^\[\[?[A-Za-z0-9_~]*')
        clean = ansi_escape.sub('', line).strip()
        if not clean:
            return notices

        # Skip lines that are already orchestrator notice lines
        if any(marker in clean for marker in ["[Loop Notice]", "[Trouble Notice]", "[Duration Notice]", "[Stall Notice]", "[Step Notice]"]):
            return notices

        # 1. Detect Upstream API Errors & Overload / Retries
        upstream_match = self._match_upstream_error(clean)
        if upstream_match:
            err_type, err_detail = upstream_match
            self.upstream_errors[err_type] = self.upstream_errors.get(err_type, 0) + 1
            count = self.upstream_errors[err_type]
            if count >= 5 and not self.resource_failure_reason:
                self.resource_failure_reason = f"{UPSTREAM_REPEATED} ({err_type}, {count}x)"

            # Notify on 2nd occurrence or if 1st severe error and cooldown permits
            if (count >= 2 or "overloaded" in err_type.lower() or "502" in err_type) and self._should_notify(f"upstream_{err_type}", cooldown=35.0, now=current_time):
                notice = (
                    f"\033[1;93m⚠️  [Trouble Notice] Upstream API issue detected: {err_detail} ({count} occurrence{'s' if count != 1 else ''}).\033[0m\n"
                    f"\033[96m   👉 If the remote model is overloaded or stuck in retry loops, press Ctrl-C to abort and choose another model.\033[0m"
                )
                notices.append(notice)

        # 2. How a command ended, and test results: confirmed outcomes, not starts or narration.
        if (res := self._RESULT_RE.match(clean)) and self._pending_run is not None:
            self._results_seen = True
            run, self._pending_run = self._pending_run, None
            ok = bool(res.group(1))
            if run["counted"]:
                pass  # counted when it started, before this stream was known to report results
            else:
                notices.extend(self._count_op("run", run["target"], current_time))
            if ok and self._last_run_ok.get(run["target"]) is False:
                self._improved()   # it failed before and passes now: a resolved failure
            elif not ok:
                self._failing_evidence = True
            self._last_run_ok[run["target"]] = ok
            if ok and run["mutates"]:
                self._changed_workspace()
            return notices
        if (m := self._FAILURES_RE.search(clean)):
            count = int(next(g for g in m.groups() if g is not None))
            if self._last_failure_count is not None and count < self._last_failure_count:
                self._improved()   # fewer failing tests than before
            elif count:
                self._failing_evidence = True
            self._last_failure_count = count

        # 3. Detect Tool Calls & Repetitive Action Loops
        step_label = extract_step_from_line(clean)
        if step_label:
            self.step_count += 1
            notices.extend(self._settle_edit(current_time))   # the previous edit has taken effect by now
            target = self._extract_tool_target(clean, step_label)
            if target:
                if step_label.startswith("Running: "):
                    self._pending_run = {
                        "target": target,
                        "mutates": bool(self._MUTATING_CMD.search(target)),
                        "counted": not self._results_seen,
                    }
                    if not self._results_seen:   # this stream has shown no results: the start is all there is to go on
                        notices.extend(self._count_op("run", target, current_time))
                elif self._is_edit(step_label, clean):
                    notices.extend(self._on_edit(target, current_time))
                else:
                    if target not in self._files_read:
                        self._files_read.add(target)
                        self._edits_without_gain.clear()   # looking at something new is new evidence
                    notices.extend(self._count_op("read", target, current_time))

            # Check step milestones (15, 25, 40, 60, 80, 100)
            for threshold in [15, 25, 40, 60, 80, 100]:
                if self.step_count >= threshold and threshold not in self.fired_step_milestones:
                    self.fired_step_milestones.add(threshold)
                    if self._should_notify(f"step_milestone_{threshold}", cooldown=60.0, now=current_time):
                        notice = (
                            f"\033[1;93m💡 [Step Notice] Agent has executed {self.step_count} steps without concluding.\033[0m\n"
                            f"\033[96m   👉 You may press Ctrl-C to abort and steer with [Q] Ask AI, or switch models.\033[0m"
                        )
                        notices.append(notice)
                        break

        return notices

    @staticmethod
    def _is_edit(step_label: str, line: str) -> bool:
        if step_label.startswith(("Editing ", "Writing ")):
            return True
        if step_label.startswith(("Reading ", "Compiling ", "Running: ")):
            return False
        return bool(re.search(r"\b(?:Edit|Write|Patch|replace_file_content|edit_file|apply_patch)\b", line))

    def _count_op(self, kind: str, target: str, current_time: float) -> list[str]:
        """Count one completed read or command and say whether it makes a loop. Edits are never counted here: they change
        the workspace, which is progress of its own."""
        notices: list[str] = []
        key = (kind, target)
        self.recent_ops.append(key)
        if len(self.recent_ops) > 16:
            self.recent_ops.pop(0)
        occurrences = self.recent_ops.count(key)
        consecutive = 0
        for op in reversed(self.recent_ops):
            if op != key:
                break
            consecutive += 1
        if consecutive >= 5 and not self.rabbit_hole_reason:
            self.rabbit_hole_reason = f"repeated identical tool target '{target}' ({consecutive}x consecutively, nothing changed in between)"
        elif occurrences >= 7 and not self.rabbit_hole_reason:
            self.rabbit_hole_reason = f"tool thrashing on '{target}' ({occurrences}x in last 16 calls, nothing changed in between)"

        if occurrences >= 4 and self._should_notify(f"loop_target_{target}", cooldown=45.0, now=current_time):
            notices.append(
                f"\033[1;93m⚠️  [Loop Notice] Potential tool loop detected: Repeatedly accessing '{target}' ({occurrences} times).\033[0m\n"
                f"\033[96m   👉 If the AI agent is looping without making progress, press Ctrl-C to abort and provide guidance or switch models.\033[0m"
            )

        # Alternating A, B, A, B with nothing changed between them
        if len(self.recent_ops) >= 6:
            r = self.recent_ops[-6:]
            if r[0] == r[2] == r[4] and r[1] == r[3] == r[5] and r[0] != r[1]:
                if len(self.recent_ops) >= 8:
                    r8 = self.recent_ops[-8:]
                    if r8[0] == r8[2] == r8[4] == r8[6] and r8[1] == r8[3] == r8[5] == r8[7] and r8[0] != r8[1] and not self.rabbit_hole_reason:
                        self.rabbit_hole_reason = f"alternating ping-pong loop between '{r8[0][1]}' and '{r8[1][1]}'"
                if self._should_notify(f"pingpong_{r[0][1]}_{r[1][1]}", cooldown=45.0, now=current_time):
                    notices.append(
                        f"\033[1;93m⚠️  [Loop Notice] Alternating ping-pong loop detected between '{r[0][1]}' and '{r[1][1]}'.\033[0m\n"
                        f"\033[96m   👉 If the agent is cycling between files without resolution, press Ctrl-C to abort.\033[0m"
                    )
        return notices

    def _match_upstream_error(self, line: str) -> tuple[str, str] | None:
        """Matches upstream API errors, 502/503/429 overloads, rate limits, connection failures."""
        line_lower = line.lower()
        if "502" in line or "bad gateway" in line_lower or "upstream error" in line_lower:
            return "502_upstream_error", "502 Upstream Error (Server temporarily overloaded)"
        if "503" in line or "service unavailable" in line_lower:
            return "503_unavailable", "503 Service Unavailable"
        if "504" in line or "gateway timeout" in line_lower:
            return "504_gateway_timeout", "504 Gateway Timeout"
        if "429" in line or "rate_limit" in line_lower or "too many requests" in line_lower or "resourceexhausted" in line_lower:
            return "429_rate_limit", "429 Rate Limit / Quota Exceeded"
        if "temporarily overloaded" in line_lower or "service overloaded" in line_lower:
            return "api_overloaded", "Remote AI service temporarily overloaded"
        if "retrying request" in line_lower or "retrying in " in line_lower:
            return "api_retrying", "API request failed; retrying automatically"
        if "connection refused" in line_lower or "connection reset" in line_lower:
            return "conn_reset", "API connection dropped / reset"
        return None

    def _extract_tool_target(self, line: str, step_label: str) -> str | None:
        """Extracts the file name or command target from the step label or line."""
        for prefix in ["Reading ", "Editing ", "Writing ", "Compiling "]:
            if step_label.startswith(prefix):
                return step_label[len(prefix):].strip()
        if step_label.startswith("Running: "):
            return step_label[len("Running: "):].strip()

        match = re.search(r'(?:→\s*(?:Read|Edit|Write|Patch|View)\s+|\b(?:replace_file_content|view_file|edit_file)\s+)([^\s\[\],:]+)', line, re.IGNORECASE)
        if match:
            return Path(match.group(1).strip("'\":`")).name
        return None

    def check_time_triggers(self, now: float | None = None, last_output_time: float | None = None) -> list[str]:
        """Checks duration and idle stall milestones."""
        current_time = now if now is not None else time.monotonic()
        notices: list[str] = []

        # 1. Total Elapsed Runtime Milestones (5m, 10m, 15m, 20m, 30m, 40m, 50m, 60m)
        elapsed_sec = int(current_time - self.start_time)
        elapsed_min = elapsed_sec // 60

        milestones = [5, 10, 15, 20, 30, 40, 50, 60]
        for m in milestones:
            if elapsed_min >= m and m not in self.fired_duration_milestones:
                self.fired_duration_milestones.add(m)
                step_str = f"Step {self.step_count}" if self.step_count > 0 else "in progress"
                notice = (
                    f"\033[1;93m💡 [Duration Notice] Task has been running for {m}m ({step_str}).\033[0m\n"
                    f"\033[96m   👉 If it appears stuck in loops or trouble, press Ctrl-C to abort at any time.\033[0m"
                )
                notices.append(notice)
                break

        # 2. Idle Stall Milestones (No output received for 2m, 4m, 6m)
        out_time = last_output_time or self.last_output_time
        idle_sec = int(current_time - out_time)
        idle_min = idle_sec // 60

        for stall_m in [2, 4, 6]:
            if idle_min >= stall_m and stall_m not in self.fired_idle_milestones:
                self.fired_idle_milestones.add(stall_m)
                if self._should_notify(f"stall_milestone_{stall_m}", cooldown=90.0, now=current_time):
                    notice = (
                        f"\033[1;93m💡 [Stall Notice] No output received for {stall_m}m (waiting on remote model/process).\033[0m\n"
                        f"\033[96m   👉 If the remote service is unresponsive or frozen, press Ctrl-C to abort.\033[0m"
                    )
                    notices.append(notice)
                    break

        return notices


def format_inline_markdown(text: str) -> str:
    # 1. Protect inline code blocks first (substitute with placeholder)
    code_placeholders = []
    def code_sub(match):
        code_placeholders.append(match.group(1))
        return f"\x00CODE{len(code_placeholders)-1}\x00"
    
    text = re.sub(r'`([^`]+)`', code_sub, text)
    
    # 2. Protect links
    link_placeholders = []
    def link_sub(match):
        label = match.group(1)
        url = match.group(2)
        link_placeholders.append((label, url))
        return f"\x00LINK{len(link_placeholders)-1}\x00"
    
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', link_sub, text)
    
    # 3. Replace bold
    text = re.sub(r'\*\*([^*]+)\*\*', r'\033[1;97m\1\033[0m', text)
    text = re.sub(r'__([^_]+)__', r'\033[1;97m\1\033[0m', text)
    
    # 4. Replace italics
    text = re.sub(r'\*([^*]+)\*', r'\033[3m\1\033[0m', text)
    text = re.sub(r'_([^_]+)_', r'\033[3m\1\033[0m', text)
    
    # 5. Restore links (and apply formatting to link label, but keep URL protected)
    for i, (label, url) in enumerate(link_placeholders):
        formatted_label = format_inline_markdown(label)
        link_str = f"\033[4;94m{formatted_label}\033[0m \033[90m({url})\033[0m"
        text = text.replace(f"\x00LINK{i}\x00", link_str)
        
    # 6. Restore inline code blocks
    for i, code_val in enumerate(code_placeholders):
        code_str = f"\033[1;93m{code_val}\033[0m"
        text = text.replace(f"\x00CODE{i}\x00", code_str)
        
    return text


def format_markdown_for_terminal(text: str) -> str:
    lines = text.splitlines()
    formatted_lines = []
    
    try:
        cols, _ = os.get_terminal_size()
    except Exception:
        cols = 80
        
    cols = max(20, cols)
    max_width = max(16, min(80, cols - 4))
        
    in_code_block = False
    code_block_lines = []
    
    import textwrap
    
    for line in lines:
        stripped = line.strip()
        
        # Handle code blocks
        if stripped.startswith("```"):
            if in_code_block:
                # End of code block: draw box
                border_w = max(2, max_width - 4)
                formatted_lines.append("  \033[90m┌" + "─" * border_w + "\033[0m")
                for c_line in code_block_lines:
                    formatted_lines.append(f"  \033[90m│\033[0m \033[92m{c_line}\033[0m")
                formatted_lines.append("  \033[90m└" + "─" * border_w + "\033[0m")
                code_block_lines = []
                in_code_block = False
            else:
                in_code_block = True
            continue
            
        if in_code_block:
            code_block_lines.append(line)
            continue
            
        # Headers
        if stripped.startswith("# "):
            title = stripped[2:]
            bar_len = max(1, min(len(title), max_width - 2))
            formatted_lines.append("")
            formatted_lines.append(f" \033[1;95m{title.upper()}\033[0m")
            formatted_lines.append(f" \033[1;95m" + "━" * bar_len + "\033[0m")
            formatted_lines.append("")
            continue
        elif stripped.startswith("## "):
            title = stripped[3:]
            bar_len = max(1, min(len(title), max_width - 2))
            formatted_lines.append("")
            formatted_lines.append(f" \033[1;96m{title}\033[0m")
            formatted_lines.append(f" \033[96m" + "─" * bar_len + "\033[0m")
            formatted_lines.append("")
            continue
        elif stripped.startswith("### "):
            title = stripped[4:]
            formatted_lines.append("")
            formatted_lines.append(f" \033[1;93m{title}\033[0m")
            formatted_lines.append("")
            continue
            
        # Bullet list item
        if stripped.startswith("- ") or stripped.startswith("* "):
            content = stripped[2:]
            wrapped = textwrap.wrap(content, width=max_width - 6, break_long_words=False, break_on_hyphens=False) or [""]
            for i, wl in enumerate(wrapped):
                formatted_wl = format_inline_markdown(wl)
                prefix = "  \033[1;96m•\033[0m " if i == 0 else "    "
                formatted_lines.append(f"{prefix}{formatted_wl}")
            continue
            
        # Numbered list item
        match = re.match(r"^(\d+)\.\s+(.*)", stripped)
        if match:
            num = match.group(1)
            content = match.group(2)
            wrapped = textwrap.wrap(content, width=max_width - 6, break_long_words=False, break_on_hyphens=False) or [""]
            for i, wl in enumerate(wrapped):
                formatted_wl = format_inline_markdown(wl)
                prefix = f"  \033[1;96m{num}.\033[0m " if i == 0 else "     "
                formatted_lines.append(f"{prefix}{formatted_wl}")
            continue
            
        # Empty lines
        if not stripped:
            formatted_lines.append("")
            continue
            
        # Standard paragraph line: wrap and format inline
        wrapped = textwrap.wrap(line, width=max_width - 2, break_long_words=False, break_on_hyphens=False) or [""]
        for wl in wrapped:
            formatted_wl = format_inline_markdown(wl)
            formatted_lines.append(f"  {formatted_wl}")
            
    return "\n".join(formatted_lines)


_CLARIFICATION_FILLER = frozenset({
    "none", "null", "nil", "n/a", "na", "no", "nothing",
    "no clarification needed", "no questions", "no question",
    "none needed", "not applicable", "false",
})

_CLARIFICATION_BLOCKING_MARKERS = (
    "workspace write access",
    "without write access",
    "read-only filesystem",
    "read-only file system",
    "read-only sandbox",
    "sandbox prevents",
    "cannot write to",
    "permission denied",
    "missing api key",
    "invalid api key",
    "oauth access token has expired",
    "failed to authenticate",
    "not logged in",
    "command not found",
    "not installed",
)

_CLARIFICATION_QUESTION_CUES = (
    "please confirm",
    "please clarify",
    "please specify",
    "please choose",
    "please provide",
    "confirm the ",
    "confirm whether",
    "choose another",
    "choose between",
    "or choose ",
    "decide whether",
    "should i ",
    "should we ",
    "would you like",
    "do you want",
    "do you prefer",
    "need your input",
    "let me know",
)


def classify_clarification(raw: Any) -> tuple[str, str]:
    """Categorize a model's `clarification_needed` string into ('ignore' | 'blocking' | 'question', text).

    - 'ignore': empty, filler ('none', 'N/A'), or advisory note without an actual question -> keep going.
    - 'blocking': environment/sandbox/auth/tool blocker -> fail with RuntimeError instead of asking the user.
    - 'question': real question or decision request for the user -> pause and prompt.
    """
    if not isinstance(raw, str):
        text = str(raw).strip() if raw is not None and raw is not False else ""
    else:
        text = raw.strip()
    if not text:
        return "ignore", ""
    low = text.lower()
    normalized = low.rstrip(".! ")
    if normalized in _CLARIFICATION_FILLER:
        return "ignore", ""
    if any(marker in low for marker in _CLARIFICATION_BLOCKING_MARKERS):
        return "blocking", text
    if "?" in text or re.search(r"\bwhich\b", low) or any(cue in low for cue in _CLARIFICATION_QUESTION_CUES):
        return "question", text
    return "ignore", text
