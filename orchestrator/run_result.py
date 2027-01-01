"""What a finished run found, in a line or two, read from its output.

The run page used to say only "Completed (exit 0)". `summarize` turns the output into a headline and a few details, with a reader
for the runs whose output has a shape (fleet sync and checks, tests, coverage, screenshots, UX review) and a general one for the rest:
the lines that say how it went. Nothing here runs anything; it only reads text, and returns None when there is nothing to say.
"""
from __future__ import annotations

import os
import json
import re
from pathlib import Path
from typing import Any, Callable

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
SPINNER = re.compile("[⠀-⣿]")
EXIT_MARK = re.compile(r"^\[exited(?: with code -?\d+)?\]$")
PROTOCOL_LINE = re.compile(r"^\[(?:gate|spec|experience|suites|task-attempt|run-event)\]\s*[\[{]")
RULE = re.compile(r"^[=\-─━_*#\s]{4,}$")
MARKS = ("✅", "❌", "⚠️", "⚠", "🟡", "✔", "✘", "🚀")
OK_MARKS, BAD_MARKS, WARN_MARKS = ("✅", "✔"), ("❌", "✘"), ("⚠️", "⚠", "🟡")
MAX_LINE = 200


def clean_lines(text: str) -> list[str]:
    text = SPINNER.sub("", ANSI.sub("", text)).replace("\r", "\n")
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip()
        and not EXIT_MARK.match(line.strip())
        and not RULE.match(line.strip())
        and not PROTOCOL_LINE.match(line.strip())
    ]


def plain(line: str) -> str:
    """The line without its bullet, leading status mark and 'ERROR:' label."""
    line = line.strip()
    for _ in range(3):
        line = re.sub(r"^(?:[-•*]\s+|ERROR:\s*|Error:\s*)", "", line)
        for mark in MARKS:
            if line.startswith(mark):
                line = line[len(mark):].strip()
                break
    return line.strip()[:MAX_LINE]


def _tone(line: str) -> str:
    if line.startswith(BAD_MARKS):
        return "bad"
    if line.startswith(WARN_MARKS):
        return "warn"
    return "ok"


def _result(headline: str, details: list[str] | None = None, tone: str = "ok") -> dict[str, Any]:
    return {"headline": headline[:MAX_LINE], "details": [d[:MAX_LINE] for d in (details or [])][:10], "tone": tone}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


# ---- fleet: "--- Machine: name ---" blocks (sync, model check)

BLOCK = re.compile(r"^---\s*Machine:\s*(.+?)\s*---$")


def machine_blocks(lines: list[str]) -> dict[str, list[str]]:
    blocks: dict[str, list[str]] = {}
    current = None
    for line in lines:
        found = BLOCK.match(line)
        if found:
            current = found.group(1)
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return blocks


def sync_fleet(lines: list[str], code: int | None) -> dict[str, Any] | None:
    blocks = machine_blocks(lines)
    if not blocks:
        return None
    summary = {m.group(1).strip(): "OK" in m.group(2) and "FAILED" not in m.group(2)
               for m in (re.match(r"^(\S+)\s*:\s*(?:✅|❌)\s*(.+)$", l) for l in lines) if m}
    state = next((re.search(r"branch='([^']*)', hash='([^']*)', dirty=(\w+)", l) for l in lines if l.startswith("Local state:")), None)
    details, failed, synced, local = [], [], 0, 0
    for name, body in blocks.items():
        is_local = name.endswith("(Local)") or any("local machine" in l and "Skipping" in l for l in body)
        label = re.sub(r"\s*\(Local\)$", "", name)
        ok = summary.get(label, not any("ERROR" in l for l in body))
        if is_local:
            local += 1
            details.append(f"{label}: this computer, nothing to sync")
        elif ok:
            synced += 1
            details.append(f"{label}: code synced")
        else:
            failed.append(label)
            reason = next((plain(l) for l in body if "ERROR" in l), "")
            details.append(f"{label}: failed" + (f", {reason}" if reason else ""))
    if state:
        branch, rev, dirty = state.groups()
        details.insert(0, f"From {branch} at {rev[:8]}" + (", with uncommitted changes that are not synced" if dirty == "True" else ""))
    remote = synced + len(failed)
    if failed:
        return _result(f"{_plural(len(failed), 'machine')} failed to sync" + (f", {_plural(synced, 'machine')} synced" if synced else ""), details, "bad")
    if not remote:
        return _result("No other machines to sync", details + ["Add a worker under Configuration > Machines to spread work across computers."])
    return _result(f"Synced {_plural(remote, 'machine')}", details)


def fleet_llm_check(lines: list[str], code: int | None) -> dict[str, Any] | None:
    blocks = machine_blocks(lines)
    if not blocks:
        return None
    details, bad, fine = [], [], 0
    for name, body in blocks.items():
        failed = next((l for l in body if "FAILED" in l and "(" in l), "")
        error = next((l for l in body if "ERROR" in l), "")
        passed = next((l for l in body if "PASSED" in l), "")
        limited = next((l for l in body if "LIMITED" in l), "")
        if failed or error:
            bad.append(name)
            details.append(f"{name}: " + (plain(error) if error else re.sub(r"^FAILED\s*", "", plain(failed)) + " failed"))
        else:
            fine += 1
            count = re.search(r"\((\d+)\)", passed)
            details.append(f"{name}: " + (f"{count.group(1)} models responded" if count else "responded") + (", some limited" if limited else ""))
    if bad:
        return _result(f"Models failed on {_plural(len(bad), 'machine')}: {', '.join(bad)}", details, "bad")
    return _result(f"Models respond on {_plural(fine, 'machine')}", details)


def worker_check(lines: list[str], code: int | None) -> dict[str, Any] | None:
    summary = next((l for l in reversed(lines) if re.search(r"machines? ready|No machines are enabled", l)), "")
    if not summary:
        return None
    details, name = [], ""
    for line in lines:
        header = re.match(r"^\[([^\]]+)\]", line)
        if header:
            name = header.group(1)
        elif name and re.match(r"^(worker|package|xcodebuild):\s*(NOT READY|MISSING)", line):
            details.append(f"{name}: {line.split(':', 1)[0]} {line.split(':', 1)[1].strip().lower()}")
        elif name and line.startswith("details:"):
            details.append(f"{name}: {line[8:].strip()}")
    return _result(plain(summary), details, _tone(summary))


# ---- tests and coverage

def failed_tests(lines: list[str], limit: int = 5) -> list[str]:
    """The failed tests, as "name: short reason" where the output gives one (unittest, pytest, XCTest, Swift Testing, Jest)."""
    out: dict[str, str] = {}
    plain_lines = [plain(l) for l in lines]
    for i, line in enumerate(plain_lines):
        name = reason = ""
        if m := re.match(r"^(?:FAIL|ERROR): (\w+) \(", line):  # unittest; the reason is the last line of its traceback
            name = m.group(1)
            for nxt in plain_lines[i + 1:i + 40]:
                if nxt.startswith(("FAIL:", "ERROR:", "=====")) and nxt != line:
                    if nxt.startswith("====="):
                        continue
                    break
                if re.match(r"^\w*(?:Error|Exception)\b", nxt):
                    reason = nxt
                    break
        elif m := re.match(r"^FAILED \S*::(\S+)(?: - (.*))?", line):  # pytest
            name, reason = m.group(1), m.group(2) or ""
        elif m := re.search(r"error: -\[\S+ (\w+)\] : (.*)", line):  # XCTest assertion
            name, reason = m.group(1), m.group(2)
        elif m := re.search(r"Test Case '-\[\S+ (\w+)\]' failed", line):  # XCTest summary line
            name = m.group(1)
        elif m := re.match(r"^[✘✖] Test (\S+?)(?:\(\))? (?:recorded an issue.*?: |failed)(.*)", line):  # Swift Testing
            name, reason = m.group(1), m.group(2)
        elif m := re.match(r"^● (.+? › .+)$", line):  # Jest
            name = m.group(1)
        elif m := re.match(r"^(?:FAIL|ERROR|❌)[:\s]+(.+)", line):  # anything else that says which test
            name = m.group(1)
        if name and (name not in out or (reason and not out[name])):
            out[name] = reason.strip()
    return [f"{n}: {r}"[:140] if r else n[:140] for n, r in list(out.items())[:limit]]


def tests(lines: list[str], code: int | None) -> dict[str, Any] | None:
    text = "\n".join(lines)
    passed = failed = None
    found = re.search(r"Ran (\d+) tests? in", text)  # unittest
    if found:
        total = int(found.group(1))
        bad = re.search(r"FAILED \(([^)]*)\)", text)
        failed = sum(int(n) for n in re.findall(r"(\d+)", bad.group(1))) if bad else 0
        passed = max(0, total - failed)
    if passed is None:  # pytest: "=== 1 failed, 3 passed, 2 skipped in 0.12s ==="
        line = next((l for l in reversed(lines) if re.search(r"\bin [\d.]+s\b", l) and re.search(r"\d+ (?:passed|failed|errors?)", l)), "")
        if line:
            count = lambda word: sum(int(n) for n in re.findall(rf"(\d+) {word}", line))
            failed, passed = count("failed") + count("errors?"), count("passed")
    if passed is None:
        found = re.search(r"Executed (\d+) tests?, with (\d+) failures?", text)  # XCTest
        if found:
            failed = int(found.group(2))
            passed = int(found.group(1)) - failed
    if passed is None:
        found = re.search(r"Test run with (\d+) tests? (passed|failed)", text)  # Swift Testing
        if found:
            passed, failed = (int(found.group(1)), 0) if found.group(2) == "passed" else (0, int(found.group(1)))
    if passed is None:
        return None
    total = passed + failed
    if failed:
        return _result(f"{failed} of {_plural(total, 'test')} failed", failed_tests(lines), "bad")
    return _result(f"{_plural(total, 'test')} passed" if total else "No tests ran", [], "ok" if total else "warn")


def coverage(lines: list[str], code: int | None) -> dict[str, Any] | None:
    for line in reversed(lines):
        found = re.search(r"coverage[^%\d]*?(\d+(?:\.\d+)?)\s*%", line, re.I) or re.search(r"(\d+(?:\.\d+)?)\s*%[^\n]*coverage", line, re.I)
        if found and not re.search(r"fail|error", line, re.I):
            return _result(f"Coverage is {found.group(1)}%", [plain(line)] if plain(line).lower() != f"coverage is {found.group(1)}%" else [], "ok")
    return None


def visual_check(lines: list[str], code: int | None) -> dict[str, Any] | None:
    found = next((re.search(r"Screenshots:\s*(\d+)\s*screenshot", l) for l in reversed(lines) if "Screenshots:" in l), None)
    if not found:
        return None
    n = int(found.group(1))
    return _result(f"Captured {_plural(n, 'screenshot')}", [], "ok" if n else "warn")


def ux_pass(lines: list[str], code: int | None) -> dict[str, Any] | None:
    for line in reversed(lines):
        found = re.match(r"^(\d+) findings? \((\d+) major or worse\)", line)
        if found:
            n, major = int(found.group(1)), int(found.group(2))
            return _result(f"{_plural(n, 'finding')}" + (f", {major} major or worse" if major else ""), [], "bad" if major else "warn" if n else "ok")
        if line.startswith("Nothing to review"):
            return _result("Nothing to review yet", ["There are no interface files or screens in this project."], "warn")
    return None


def plan_epic(lines: list[str], code: int | None, job_title: str = "") -> dict[str, Any] | None:
    """Planning an epic makes a job (a plan, waiting for approval) and a GitHub issue; nothing is built or branched."""
    if code or not any("Skipping dispatch" in l or "Created issue" in l or "Updated issue" in l for l in lines):
        return None
    issue = next((m.group(1) for m in (re.search(r"(?:Created|Updated) issue:\s*#(\d+)", l) for l in lines) if m), "")
    details = [f"Job: {job_title}"] if job_title else []
    details += ["Planned only: no code was written and no branch was created, so nothing has changed in your project.",
                "Open the job to review the plan, then approve it to start building. It is also under Jobs on Home, and on the epic's row in Product."]
    if issue:
        details.append(f"GitHub issue #{issue} was created for it.")
    return _result("Plan ready to review", details)


def planning_outcome(action: str, lines: list[str], code: int | None, job_title: str = "",
                     job: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Plain-English summary for planning/re-planning runs (`answer`, `revise`, `approve`, `new_job`) that did not build code."""
    if code or action not in ("answer", "revise", "add_task", "approve", "new_job"):
        return None
    is_plan_only = any("Skipping dispatch" in l for l in lines)
    if not is_plan_only:
        return None
    is_update = action in ("answer", "revise", "add_task") or any("Updating existing job" in l or "Updated job file" in l for l in lines)
    plan = (job or {}).get("plan") if isinstance((job or {}).get("plan"), dict) else {}
    tasks = [t for t in (plan.get("tasks") or []) if isinstance(t, dict) and str(t.get("title") or "").strip()]
    task_titles = [str(t["title"]).strip() for t in tasks]
    verification = (job or {}).get("verification") if isinstance((job or {}).get("verification"), dict) else {}
    v_status = str(verification.get("status") or "").lower()
    architect_flagged = v_status in ("concerns", "rejected") or any(
        "Senior Architect raised concerns" in l or "Senior Architect rejected" in l for l in lines
    )
    question = str((job or {}).get("human_clarification_question") or "").strip()
    issue = next((m.group(1) for m in (re.search(r"(?:Created|Updated) issue:\s*#(\d+)", l) for l in lines) if m), "")

    details: list[str] = []  # the headline says nothing was built; the plan card under it has the buttons
    if task_titles:
        shown = "; ".join(task_titles[:3]) + (f" (+{len(task_titles) - 3} more)" if len(task_titles) > 3 else "")
        details.append(f"{'Updated' if is_update else 'Planned'} {_plural(len(task_titles), 'task')}: {shown}")
    if issue:
        details.append(f"GitHub issue #{issue} {'updated' if is_update else 'created'}.")

    if architect_flagged:
        comments = " ".join(str(verification.get("comments") or "").split())
        if comments:
            details.append(f"Architect review: {comments}")
        headline = ("Plan updated — architect raised concerns (nothing built yet)"
                    if is_update else "Plan created — architect raised concerns (nothing built yet)")
        from orchestrator import architect_recovery
        stopped = architect_recovery.retryable_stop(verification)
        if stopped == architect_recovery.STOPPED_RESOURCE:  # nothing was wrong with the plan's review: no AI could apply it
            headline = "AI usage limit reached — plan improvements are identified but not applied (nothing built yet)"
        elif stopped:
            headline = "Plan couldn't pass review (nothing built yet)"
        return {**_result(headline, details, "warn"),
                "plan_outcome": "resource" if stopped == architect_recovery.STOPPED_RESOURCE else
                                "failed" if stopped else "review"}

    from orchestrator import architect_recovery
    if (job or {}).get("status") == "human-needed" and question and not architect_recovery.review_feedback_only(job or {}):
        details.append(f"Question: {' '.join(question.split())}")
        details.append("Open the job to answer so planning can continue.")
        return _result("Plan paused — waiting on your answer (nothing built yet)", details, "warn")

    details = []  # the plan under it lists the tasks, and the job's line says what the approval is for
    headline = ("Plan updated — ready for approval (nothing built yet)"
                if is_update else "Plan ready for approval (nothing built yet)")
    return _result(headline, details, "warn")


# ---- a Tests job: the test files it added, how many tests are in them, and whether they were checked

TEST_MARKERS = {
    ".swift": r"\bfunc\s+test\w*\s*\(", ".py": r"^\s*(?:async\s+)?def\s+test\w*\s*\(", ".go": r"^func\s+Test\w+\(", ".rs": r"#\[test\]",
    ".kt": r"@Test\b", ".java": r"@Test\b", ".rb": r"^\s*(?:it|test)\s+['\"]",
    **dict.fromkeys((".js", ".jsx", ".ts", ".tsx", ".mjs"), r"\b(?:it|test)\s*\("),
}


def count_tests(path: Path) -> int | None:
    """How many tests a test file holds, by the usual marker for its language, or None when that isn't known."""
    marker = TEST_MARKERS.get(path.suffix.lower())
    if not marker:
        return None
    try:
        return len(re.findall(marker, path.read_text(encoding="utf-8", errors="replace"), re.M))
    except OSError:
        return None


def job_outcome(job: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """What a Tests job (coverage, audit) did, for the run that ran it: the files added and where, how many tests, and whether they were
    checked. The process can exit cleanly while the job still needs the person, so this says what happened to the job."""
    if job.get("output_scope") != "tests-only":
        return None
    files = [str(f) for f in (job.get("output_digests") or {})]
    check = job.get("test_validation") or {}
    if not files:
        return _result("No test files were added", [str(job.get("last_error") or "The job stopped before it wrote any.")[:MAX_LINE]], "warn")
    counts = {f: count_tests(root / f) for f in files}
    total = sum(n for n in counts.values() if n)
    known = [f for f in files if counts[f] is not None]
    kind = check.get("kind")
    state, tone = (("checked and passing", "ok") if check.get("passed") or kind == "passed"
                   else (f"{_plural(len(check.get('not_run') or []), 'file')} never ran", "warn") if kind == "unregistered"
                   else ("not checked yet: the build environment failed", "warn") if kind in ("environment", "pending")
                   else ("the tests didn't pass", "bad"))
    headline = f"{_plural(len(files), 'test file')} added" + (f" with {_plural(total, 'test')}" if known else "") + f", {state}"
    folder = os.path.commonpath([os.path.dirname(f) or "." for f in files]) if len(files) > 1 else os.path.dirname(files[0])
    details = [f"Location: {folder or 'project root'}/"]
    shown = sorted(files)[:3]
    details += [f"{os.path.basename(f)}" + (f": {_plural(counts[f], 'test')}" if counts[f] is not None else "") for f in shown]
    if len(files) > len(shown):
        details.append(f"and {len(files) - len(shown)} more files")
    cov = job.get("coverage") if isinstance(job.get("coverage"), dict) else {}
    if isinstance(cov.get("after"), (int, float)):
        was = cov.get("before")
        details.append(f"Coverage is now {cov['after']:.1f}%" + (f" (was {was:.1f}%)" if isinstance(was, (int, float)) else ""))
    if check.get("registered"):
        details.append(f"Added {_plural(len(check['registered']), 'file')} to the Xcode test target so they run.")
    if check.get("note"):
        details.append(str(check["note"])[:MAX_LINE])
    if kind in ("environment", "pending", "unregistered") and check.get("detail"):
        details.append(f"Couldn't check them: {check['detail']}"[:MAX_LINE])
    elif tone == "bad":
        for failure in (check.get("failures") or [])[:2]:
            details.append(f"Failed: {failure['test'].split('.')[-1]}: {failure['message']}"[:MAX_LINE])
        details.append("See test.log in the job's output for the rest. Fix the tests if they expect the wrong thing; if the code is wrong, report it as a bug.")
    if tone != "ok":
        details.append("Open the job: Try again checks the saved tests without rewriting them." if kind in ("environment", "pending", "unregistered")
                       else "Open the job to fix the tests, or report the code as a bug.")
    partial = tone != "ok"  # the tests themselves are unfinished; a defect found in the code doesn't make the job so
    defects = [d for d in job.get("production_defects") or [] if isinstance(d, dict) and d.get("summary")]
    if defects:  # tests found real bugs in the code: that is a finding, whether or not the job is otherwise finished
        details.append(f"Found {_plural(len(defects), 'production defect')}: " + "; ".join(d["summary"] for d in defects[:2]) + (" …" if len(defects) > 2 else ""))
        tone = "warn" if tone == "ok" else tone
        headline += f", {_plural(len(defects), 'defect')} found in the code"
    result = _result(headline, details, tone)
    if partial:
        result["partial"] = True  # the files are saved, but the job stopped short of checking them
    return result


FIX_RUNS = {"execute", "resume", "debug", "fix"}  # the runs that work on a job's code and end by testing it


def fix_attempt_outcome(job: dict[str, Any], text: str, action: str, code: int | None) -> dict[str, Any] | None:
    """A run that finished with its job still in debugging: the tests failed again. Each fix attempt is its own run and nothing carries on by
    itself, so say where the job stands and give the one thing to press next ("next": the action the run's page offers as its main button)."""
    if code or action not in FIX_RUNS or job.get("status") != "debugging" or not job.get("job_id"):
        return None
    from orchestrator import builder_check
    paused = job.get("debug_phase") == "paused"
    headline = "Automatic fixing paused: the tests still fail" if paused else "The tests still fail after this fix attempt"
    if builder_check.no_tests_ran(text):
        why = "No tests ran. The test command found nothing to run, so this is a problem with which tests were chosen, not with the code."
    else:
        failed = failed_tests(clean_lines(text), 3)
        why = ("Failing: " + "; ".join(failed)) if failed else "The build or tests did not pass. The saved test log in the job's output has the details."
    details = [why]
    if paused and job.get("debug_pause_reason"):
        details.append(str(job["debug_pause_reason"])[:MAX_LINE])
    details.append("The job is still open on its branch and nothing is lost. It does not retry by itself: press Fix issues, or open the job and describe what you saw.")
    result = _result(headline, details, "warn")
    result["next"] = {"label": "Fix issues", "action": "debug", "params": {"job": job["job_id"]}}
    return result


SUITE_MARKERS = {
    ".swift": r"^\s*(?:final\s+)?(?:class|struct)\s+(\w+)\s*:[^{\n]*XCTestCase|@Suite[^\n]*\n\s*(?:final\s+)?(?:class|struct)\s+(\w+)",
    ".py": r"^class\s+(\w+)\s*\([^)\n]*Test[^)\n]*\)", ".kt": r"^\s*class\s+(\w+)", ".java": r"^\s*(?:public\s+)?class\s+(\w+)",
}


def suites_in(path: Path) -> list[str]:
    """The test suites (classes or structs) a test file declares, for the languages whose suites are easy to spot."""
    marker = SUITE_MARKERS.get(path.suffix.lower())
    if not marker:
        return []
    try:
        found = re.findall(marker, path.read_text(encoding="utf-8", errors="replace"), re.M)
    except OSError:
        return []
    return [next((g for g in (m if isinstance(m, tuple) else (m,)) if g), "") for m in found if m]


def delivery_report(job: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """What a Tests job delivered, what it could not do, and what to do about it, for the job page: the test files with their suites
    and test counts, the code defects whose tests were held back, and one recommended next step. None for any other job."""
    if job.get("output_scope") != "tests-only":
        return None
    added = []
    for f in sorted(str(f) for f in (job.get("output_digests") or {})):
        suites = suites_in(root / f)
        added.append({"file": f, "suites": suites, "tests": count_tests(root / f)})
    check = job.get("test_validation") or {}
    kind = check.get("kind")
    checked = bool(check.get("passed") or kind == "passed")
    blocked = [{k: d[k] for k in ("summary", "test", "expected", "actual", "file") if d.get(k)}
               for d in job.get("production_defects") or [] if isinstance(d, dict) and d.get("summary")]
    held = _plural(len(blocked), "test")
    if not added:
        step = "Nothing was written. Open the job to see why it stopped, then try again."
    elif kind in ("environment", "pending", "unregistered"):
        step = "Try again: the saved tests are checked without being rewritten." + (" Add the files to the Xcode test target first." if kind == "unregistered" else "")
    elif not checked:
        step = "Fix the tests if they expect the wrong thing. If the code is what's wrong, report it as a bug instead."
    elif blocked:
        step = (f"The added tests are good as they are, so mark this job complete. Create a bug job for each defect below: it is filed under "
                f"this job, and the {held} held back comes attached. Fix the code there, then add the test.")
    else:
        step = "Nothing more to do. The tests pass; mark the job complete."
    cov = job.get("coverage") if isinstance(job.get("coverage"), dict) else None
    coverage = None
    if cov and isinstance(cov.get("after"), (int, float)):
        coverage = {"before": cov.get("before") if isinstance(cov.get("before"), (int, float)) else None, "after": cov["after"]}
    elif cov and cov.get("error"):
        coverage = {"error": str(cov["error"])[:MAX_LINE]}
    return {"coverage": coverage, "added": added, "suites": sum(len(a["suites"]) for a in added), "tests": sum(a["tests"] or 0 for a in added), "checked": checked,
            "check": "Checked and passing" if checked else "Not checked yet" if kind in ("environment", "pending", "unregistered") else "Some tests did not pass" if added else "",
            "blocked": blocked, "recommendation": step}


def package_update(lines: list[str], code: int | None) -> dict[str, Any] | None:
    for line in reversed(lines):
        if not line.startswith("ORCHESTRATOR_PACKAGE_UPDATE_RESULT="):
            continue
        try:
            result = json.loads(line.split("=", 1)[1])
            if isinstance(result, dict) and isinstance(result.get("message"), str):
                return _result(result["message"], [], "ok" if result.get("ok") is True and code == 0 else "bad")
        except ValueError:
            pass
    return None


def server_change(lines: list[str], code: int | None) -> dict[str, Any] | None:
    """Summarize `orchestrator server start|stop|restart` runs with a clear title and container sub-points."""
    headline = ""
    tone = "bad" if code else "ok"
    containers: dict[str, str] = {}
    docker_started = False
    error_lines: list[str] = []
    for raw in lines:
        line = plain(raw)
        if not line:
            continue
        if line.startswith("Done: "):
            headline = re.sub(r"^Docker is [a-z-]+\.\s+(?=Docker\b)", "", line[len("Done: "):].strip()).rstrip(".")
        elif line.startswith("Not done: "):
            headline = re.sub(r"^Docker is [a-z-]+\.\s+", "", line[len("Not done: "):].strip()).rstrip(".")
            tone = "bad"
        elif line == "Docker is running.":
            docker_started = True
        elif match := re.match(r"^Container\s+(\S+)\s+(.+)$", line):
            containers[match.group(1)] = match.group(2).strip().lower()
        elif re.match(r"^(?:Error|error|fatal|Couldn't start|Docker didn't start)", line):
            error_lines.append(line)
    if not headline and not containers and not error_lines:
        return None
    details: list[str] = []
    if docker_started and not headline.lower().startswith("docker "):
        details.append("Docker started automatically")
    for name, state in containers.items():
        details.append(f"{name} — {state}")
    for err in error_lines:
        if "already in use" in headline.lower() and ("ports are not available" in err.lower() or "address already in use" in err.lower()):
            continue
        if err != headline and err not in details:
            details.append(err)
    return _result(headline or (error_lines[-1] if error_lines else "Server action complete"), details, tone)


READERS: dict[str, Callable[[list[str], int | None], dict[str, Any] | None]] = {
    "package_update": package_update,
    "server_start": server_change, "server_stop": server_change, "server_restart": server_change, "server_install_docker": server_change, "install_tool": server_change, "setup_environment": server_change,
    "sync_fleet": sync_fleet, "fleet_llm_check": fleet_llm_check, "worker_check": worker_check,
    "test": tests, "test_suite": tests, "test_plan": tests, "coverage": coverage, "visual_check": visual_check, "ux_pass": ux_pass,
}


# ---- everything else: the lines that say how it went

def general(lines: list[str], code: int | None) -> dict[str, Any] | None:
    if not lines:
        return None
    marked = [l for l in lines if l.startswith(MARKS)]
    if code:  # failed: the most specific error line leads
        errors = [l for l in marked if _tone(l) == "bad"] or [l for l in lines if re.match(r"^(?:Error|error|fatal|FAILED|!!!)", l)]
        head = plain(errors[-1]) if errors else plain(lines[-1])
        return _result(head, [plain(l) for l in marked if plain(l) != head][-3:], "bad")
    if marked:
        last = marked[-1]
        return _result(plain(last), [plain(l) for l in marked[-4:-1]], _tone(last))
    return _result(plain(lines[-1]), [plain(l) for l in lines[-4:-1]])


NEEDS_ANSWER = "Paused: needs answer"  # a job the AI stopped to ask about, in every place that says so (home-status.js has the page's)


def question_outcome(job: dict[str, Any], lines: list[str], action: str, code: int | None) -> dict[str, Any] | None:
    """A run that stopped because the AI asked something. Say so and offer the answer, instead of leading with the log's
    last line (a note that no email was sent). Planning runs have their own wording (planning_outcome)."""
    from orchestrator import architect_recovery
    question = "" if architect_recovery.review_feedback_only(job) else " ".join(str(job.get("human_clarification_question") or "").split())
    if (code or action not in FIX_RUNS | {"answer"} or job.get("status") != "human-needed" or not question
            or not job.get("job_id") or any("Skipping dispatch" in l for l in lines)):
        return None
    if len(question) > MAX_LINE:
        question = question[:MAX_LINE - 1].rsplit(" ", 1)[0] + "…"  # the whole question is in the answer form
    result = _result(NEEDS_ANSWER, [question], "warn")
    result["next"] = {"label": "Answer question", "action": "answer", "params": {"job": job["job_id"]}}
    return result


def built_outcome(job: dict[str, Any], action: str, code: int | None) -> dict[str, Any] | None:
    """A run that got the job to review: what was built, not the log's last lines. Where the job stands is said under it."""
    if code or action not in FIX_RUNS | {"new_job", "approve", "answer"} or job.get("status") != "review-needed":
        return None
    tasks = (job.get("plan") or {}).get("tasks") or []
    built = [str(t.get("title") or "").strip() for i, t in enumerate(tasks) if isinstance(t, dict) and i in (job.get("completed_task_indices") or [])]
    return _result(f"{_plural(len(built), 'task')} built", [title for title in built if title][:5]) if built else None


def unconfirmed_task(job: dict[str, Any]) -> dict[str, Any] | None:
    """The task a job is paused on because its build and tests passed but the task wasn't done, e.g. no code (worker_run).
    The marker only counts while the job still stands where the worker left it."""
    note = job.get("unverified_task")
    if (not isinstance(note, dict) or job.get("status") != "human-needed" or job.get("human_clarification_question")
            or note.get("error") != job.get("last_error")):
        return None
    return note


def format_unconfirmed_detail(note: dict[str, Any]) -> str:
    """Short, readable summary for a task paused with passing tests (drops verbose retry/summary boilerplate)."""
    label = str(note.get("label") or "A task").strip()
    raw = " ".join(str(note.get("detail") or "").split())
    reason = ""
    reason_match = re.search(r"\bIts reason:\s*(.+)$", raw)
    if reason_match:
        candidate = reason_match.group(1).strip()
        raw = raw[:reason_match.start()].strip()
        if not candidate.lower().startswith("it gave no reason"):
            reason = candidate
            if len(reason) > 140:
                reason = reason[:139].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    retries = 0
    retry_match = re.search(r"\bIt was asked to carry on (\d+) times?\.?", raw)
    if retry_match:
        retries = int(retry_match.group(1))
        raw = (raw[:retry_match.start()] + " " + raw[retry_match.end():]).strip()
    raw = re.sub(r"\s+", " ", raw).strip().rstrip(".")
    retry_note = f" after {retries} {'retry' if retries == 1 else 'retries'}" if retries else ""
    no_code = raw.lower() in {
        "",
        "ai did not write code",
        "ai did not write code. the task was not implemented",
        "no code changes were made",
    }
    if no_code:
        text = f"{label} made no code changes{retry_note}"
        if reason:
            text += f": {reason.rstrip('.')}"
    else:
        text = f"{label}: {raw}{retry_note}"
        if reason and reason.rstrip(".").lower() not in raw.lower():
            text += f" — {reason.rstrip('.')}"
    if not text.endswith((".", "!", "?", "…")):
        text += "."
    return text


def unconfirmed_outcome(job: dict[str, Any], action: str, code: int | None) -> dict[str, Any] | None:
    note = unconfirmed_task(job)
    if code or action not in FIX_RUNS or not note or not job.get("job_id"):
        return None
    detail = format_unconfirmed_detail(note)
    if len(detail) > MAX_LINE:
        detail = detail[:MAX_LINE - 1].rsplit(" ", 1)[0] + "…"  # the whole list is on the job and in the log
    label = str(note.get("label") or "a task")
    result = _result(f"Tests passed, but {label} {'are' if label.startswith('Tasks') else 'is'} not done",
                     [detail], "warn")
    result["next"] = {"label": "Resume", "action": "resume", "params": {"job": job["job_id"]}}
    return result


def verification_incomplete_outcome(job: dict[str, Any], action: str, code: int | None) -> dict[str, Any] | None:
    """A run that finished building and testing, then paused because the review lacked verification evidence or was
    unreadable: surface a warning banner and Retry verification button instead of falling back to the last log line."""
    if code or action not in FIX_RUNS | {"answer"} or job.get("status") != "human-needed" or not job.get("job_id"):
        return None
    ro = job.get("review_outcome") if isinstance(job.get("review_outcome"), dict) else {}
    if not (ro.get("missing_evidence") or ro.get("unreadable_review")):
        return None
    unreadable = bool(ro.get("unreadable_review") and not ro.get("missing_evidence"))
    headline = "Review couldn't be read" if unreadable else "Verification incomplete"
    detail = str(job.get("last_error") or (
        "The AI review could not be read; retry review without changing code." if unreadable
        else "Acceptance criteria lack evidence; retry verification without changing code."
    )).strip()
    if len(detail) > MAX_LINE:
        detail = detail[:MAX_LINE - 1].rsplit(" ", 1)[0] + "…"
    result = _result(headline, [detail], "warn")
    result["next"] = {"label": "Retry verification", "action": "resume", "params": {"job": job["job_id"]}}
    return result


def summarize(action: str, text: str, exit_code: int | None, job_title: str = "", job: dict[str, Any] | None = None,
              root: Path | None = None) -> dict[str, Any] | None:
    """{headline, details, tone} for a finished run, or None when its output says nothing. `job_title` names the job a run made;
    `job` (the job record the run worked on) and `root` (the project) let a Tests job say what it added."""
    lines = clean_lines(text)
    reader = READERS.get(action)
    try:
        asked = (
            question_outcome(job, lines, action, exit_code)
            or unconfirmed_outcome(job, action, exit_code)
            or verification_incomplete_outcome(job, action, exit_code)
        ) if job else None
        if asked:
            return asked
        outcome = job_outcome(job, root) if job and root else None
        if outcome and not exit_code:
            return outcome
        fix = fix_attempt_outcome(job, text, action, exit_code) if job else None
        if fix:
            return fix
        if job and (built := built_outcome(job, action, exit_code)):
            return built
        found = (plan_epic(lines, exit_code, job_title) if action == "plan_epic"
                 else planning_outcome(action, lines, exit_code, job_title, job)
                 or (reader(lines, exit_code) if reader else None))
        if found and exit_code and found["tone"] == "ok":
            found["tone"] = "bad"  # a reader found a good-looking line, but the run still failed
        return found or general(lines, exit_code)
    except Exception:  # a reader is a nicety: never let it hide the run's own status
        return general(lines, exit_code)
