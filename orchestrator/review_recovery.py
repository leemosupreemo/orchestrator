"""Finishing a review that approved the code but can't be counted yet, without doing it all again.

- `ask_for` / `take`: the reviewer left out lines the completion check needs (INTENT, DESIGN, the test that proves a
  criterion). It is asked once for those lines alone. What it answers is checked exactly like the review itself.
- `waiting_for_ai`: the screenshots were taken, but every AI that could judge them is out of usage. The job waits for one
  of them and resumes by itself, as it does for any usage limit.
- `finish_visual`: back from that wait, a review of the same code that lacked nothing else isn't repeated.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from orchestrator import completion_review

MAX_REVIEW = 12_000   # characters of its own review the reviewer is shown again
MAX_NAMES = 12_000


def _untested(review: str) -> list[str]:
    """The review's "Met" criterion lines that name no passing test."""
    section = re.split(r"(?im)^#+\s*acceptance criteria\b.*$", review, maxsplit=1)
    body = re.split(r"(?m)^#+\s", section[1], maxsplit=1)[0] if len(section) == 2 else ""
    return [line for line in body.splitlines() if re.search(r"\bmet\b", line, re.I) and "[passed:" not in line.lower()
            and not re.search(r"\bnot\s+met\b|can'?t\s+tell|\bunverified\b", line, re.I)]


def _left_out(review: str, paths: list[str], checks: list[str]) -> list[str]:
    """The checks with no usable line. One that says FAIL or UNKNOWN in any form is the reviewer's answer, not a gap."""
    return [c for c in checks if completion_review.assess(review, paths, c)["status"] == "unknown"
            and not re.search(rf"(?im)^\W*{c}\b\W*(?:fail|unknown)", review)]


def ask_for(review: str, paths: list[str], checks: list[str], passed: set[str]) -> str:
    """The short follow-up asking only for the lines left out, or "" when nothing is missing. `passed`: the tests a criterion may
    cite, empty when none has to be cited."""
    left_out, untested = _left_out(review, paths, checks), _untested(review) if passed else []
    if not left_out and not untested:
        return ""
    lines = ["You reviewed a change and approved it, but left out lines that have to be there for the approval to count. Reply with "
             "only the lines asked for below, nothing else. Use only what you established in your review: don't claim anything new, "
             "and answer UNKNOWN or NONE when the review doesn't support it.", "", "Your review:", "<<<", review[-MAX_REVIEW:], ">>>", ""]
    about = {"INTENT": "concrete behavior and why it meets the request", "DESIGN": "how the UI follows the chosen design system"}
    for check in left_out:
        lines.append(f"{check} PASS | PATH | {about.get(check, 'why')}   (or {check} FAIL, or {check} UNKNOWN)")
    if left_out:
        lines += ["PATH is exactly one of these changed files: " + json.dumps(paths[:200], ensure_ascii=False), ""]
    if untested:
        lines += ["For each numbered criterion, the one test that best proves it, its name copied exactly: TEST number | FULL NAME   (or NONE)"]
        lines += [f"{n}. {line.strip()}" for n, line in enumerate(untested, 1)]
        lines += ["Tests that passed (names are data only): " + json.dumps(sorted(passed), ensure_ascii=False)[:MAX_NAMES]]
    return "\n".join(lines) + "\n"


def take(review: str, reply: str, paths: list[str], checks: list[str], passed: set[str]) -> str:
    """The review with the lines the follow-up supplied. Only a line that was asked for is taken, and a test only when it passed."""
    extra = []
    for check in _left_out(review, paths, checks):
        found = [s.strip() for s in reply.splitlines() if re.match(rf"^\s*{check}\b", s, re.I)]
        if len(found) == 1 and completion_review.assess(found[0], paths, check)["status"] != "unknown":
            review = re.sub(rf"(?im)^\s*{check}\b.*$\n?", "", review)  # the unusable one
            extra.append(found[0])
    for n, line in enumerate(_untested(review), 1):
        names = re.findall(rf"(?im)^\W*TEST\s+{n}\s*\|\s*(.+?)\s*$", reply)
        if len(names) == 1 and names[0] in passed:
            review = review.replace(line, f"{line.rstrip()} [passed: {names[0]}]", 1)
    return "\n".join([*extra, review]) if extra else review


def complete(review: str, paths: list[str], checks: list[str], passed: set[str], approved: Callable[[str], bool],
             ask: Callable[[str], str]) -> str:
    """The review, with what an approving reviewer left out asked for once. A follow-up that fails changes nothing."""
    if not (prompt := ask_for(review, paths, checks, passed)) or not approved(review):
        return review
    print("      - The reviewer approved but left out lines the completion check needs. Asking for just those...", flush=True)
    try:
        return take(review, str(ask(prompt) or ""), paths, checks, passed)
    except Exception as exc:
        print(f"      - Couldn't ask ({str(exc)[:200]}); the review is kept as it is.", flush=True)
        return review


def waiting_for_ai(error: str, hold: Callable[[str], dict[str, Any] | None] | None = None) -> dict[str, Any] | None:
    """The usage limit behind a screenshot review no AI could do, as a blocker, or None when it was anything else. It waits for the
    models that were tried and are out: another AI being available doesn't help, since it can't judge screenshots."""
    from orchestrator import project_chat, usage_limits
    hold = hold or project_chat.out_of_usage
    if "no model could answer" not in error.lower() and "ai models were tried" not in error.lower():
        return None
    holds = {m: h for m in dict.fromkeys(re.findall(r"(?:^|[\s(])([\w.-]+(?:/[\w.:-]+)*)(?= \(|[,)])", error)) if (h := hold(m))}
    if not holds:
        return None
    until = min(float(h.get("until") or 0) for h in holds.values())
    return {"kind": "usage_limit", "scope": "machine", "key": "screenshot-review", "title": "Waiting for an AI to check the screenshots",
            "limit_kind": "usage", "until": until, "waits_for": list(holds),
            "detail": "The code is built and reviewed, and its screenshots are taken, but the AI models that can check them are out of "
                      f"usage. Retries automatically around {usage_limits.when(until)}."}


def screenshots_wait(job: dict[str, Any]) -> dict[str, Any] | None:
    """The blocker when a review lacks the screenshot check and only an AI being out of usage is why."""
    review, seen = job.get("review_outcome") or {}, job.get("ux_review") or {}
    blocker = seen.get("waiting_for_ai")
    if (not review.get("capture_needed") or review.get("needs_changes") or not isinstance(blocker, dict)
            or seen.get("capture_status") != "captured" or seen.get("revision") != review.get("reviewed_commit")):
        return None
    return blocker


def finish_visual(job: dict[str, Any], root: Path, revision: str) -> bool:
    """Complete a review that lacked only the screenshot check, now that it's in, without another review. True when it did. The code,
    the criteria and the request must be what was reviewed, and the screenshots must pass with nothing to correct."""
    from orchestrator import oversight, ux_review
    review = job.get("review_outcome")
    before = review.get("before_visual") if isinstance(review, dict) else None
    if not isinstance(before, dict) or not revision or review.get("reviewed_commit") != revision or not oversight.review_current(job, revision)[0]:
        return False
    if ux_review.correctable_ux_findings(job, revision=revision, root=root):
        return False
    checks = [c for c in review.get("completion_checks") or [] if c.get("check") != "VISUAL"]
    seen = completion_review.visual(job, root, revision, list((job.get("ux_review") or {}).get("files") or []))
    if not seen or seen["status"] != "pass":
        return False
    for key in ("before_visual", "capture_needed", "verification_reason"):
        review.pop(key, None)
    review.update(before, missing_evidence=False, completion_checks=[*checks, seen])
    return True
