"""Orchestrator for other programs: ask, create a job, follow it and read its verified outcome, as JSON.

    orchestrator ask "How is sign-in built?" --json
    orchestrator job create --request "Fix the crash on rejoin" --start --json      (or --request - to read it from stdin)
    orchestrator job status JOB_ID --json
    orchestrator job wait JOB_ID --json --events

Nothing here plans, builds or decides. A job is made by the function New job uses (web.server.build_new_job) and run by the same
scripts, its state is the one the job page shows, and "verified" is the completion gate's answer (verification_status). So the
project's AI settings, permissions and checks apply unchanged.

Running without a person is never taken as their approval. `job create` only plans; `--start` and `--yolo` have to be asked for,
and a job that comes to a decision stops there. It is then reported under `needs`, with the command that answers it, which the
caller runs only if it has that person's say.

With --json, stdout is JSON and nothing else (progress goes to stderr). Exit codes are in EXIT.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

EXIT = {"ok": 0, "error": 1, "usage": 2, "needs_person": 3, "unverified": 4, "timeout": 5}
EXIT_HELP = ("Exit codes: 0 done (for wait: the outcome is verified), 1 error, 2 wrong usage, 3 a person's decision is needed "
             "(see `needs`), 4 the job ended without a verified outcome, 5 --timeout passed first.")
SETTLE = 10.0      # a job between two of its own processes looks idle for a moment: only a stop that lasts this long is one
MAX_REQUEST = 200_000
# What a person can be asked for, and the action (server.ACTIONS) that gives it. Anything else is done on the job's page.
APPROVALS = {"approve": "approval", "schedule": "approval", "execute": "approval", "resume": "action", "retry_verification": "action",
             "confirm_prerequisite": "confirmation", "merge": "approval", "complete": "approval", "answer": "question"}


class Stop(Exception):
    """Ends the command with this exit code and, with --json, this error."""

    def __init__(self, message: str, code: str = "error", **more: Any):
        super().__init__(message)
        self.code, self.more = code, more


# --------------------------------------------------------------------------- reading a job

def _command(action: str, params: dict[str, Any], root: Path) -> list[str] | None:
    """The command line of one of the app's actions, as a person would type it."""
    from orchestrator.web import server
    try:
        argv = server.ACTIONS[action].build({**params, "answer": "ANSWER"} if action == "answer" else dict(params), root)
    except server.UIError:
        return None
    rest = argv[argv.index("orchestrator") + 1:]
    return ["orchestrator", rest[0], "--project", str(root), *rest[1:]]   # works from any folder


def _needs(root: Path, job: dict[str, Any], summary: dict[str, Any]) -> list[dict[str, Any]]:
    """What the job is waiting for a person to do: the decision first, then what would stop it from running here."""
    from orchestrator import required_resources
    from orchestrator.web import server
    state, out = summary["state"], []
    step = state.get("next") or {}
    action = str(step.get("action") or "")
    if step or state["group"] == "needs_you":
        entry = {"kind": APPROVALS.get(action, "action"), "action": action or None, "label": step.get("label") or state["label"],
                 "message": str(summary.get("question") or state.get("reason") or "") if action == "answer" else str(state.get("reason") or "")}
        if action in APPROVALS and (argv := _command(action, {**(step.get("params") or {}), "job": summary["id"]}, root)):
            entry["command"] = argv
        out.append(entry)
    if state["group"] != "done":
        out += [{"kind": "reference", "id": n["id"], "label": n["name"], "message": n.get("why") or "", "resource": n.get("kind")}
                for n in required_resources.still_open(job, root)]
        out += [{"kind": "setup", "id": b["id"], "message": b["text"], "label": b.get("fix") or None} for b in server.job_blockers(root, job)]
    return out


def view(root: Path, job_id: str, *, full: bool = True) -> dict[str, Any]:
    """One job for a program. `full` adds what it needs and whether its outcome is verified, which read git."""
    from orchestrator import controller_lease, job_lineage, verification_status
    from orchestrator.web import server
    path, job = server._load_job_for_read(root, job_id)
    here = path.is_file()
    find = job_lineage.finder(server.runtime_dir(root))
    summary = server.job_summary(path, job, find=find)
    running = bool(here and not summary["archived"] and not job.get("moved_to") and controller_lease.blocking_holder(job))
    if running:
        summary["state"] = server.job_state(job, root, active_run={"running": True}, find=find)
    state = summary["state"]
    parts_left = isinstance(summary.get("outcome"), dict) and not summary["outcome"].get("complete")
    finished = state["group"] == "done" and not parts_left and not job.get("moved_to")
    out = {"job": summary["id"], "title": summary["title"], "status": summary["status"], "running": running, "finished": finished,
           "state": {k: state.get(k) for k in ("group", "label", "reason")},
           "tasks": {"done": summary["tasks_done"], "total": summary["tasks_total"]},
           "branch": summary["branch"], "pull_request": summary["pr_number"], "updated_at": summary["updated_at"]}
    if not here or job.get("moved_to"):
        out["computer"] = str(job.get("moved_to") or job.get("_shared_machine") or "another computer")
    if full:
        proof = verification_status.for_job(root, server.runtime_dir(root), job) or {}
        out["verified"] = proof.get("state") == verification_status.COMPLETE and not parts_left
        out["verification"] = {"state": proof.get("state"), "headline": proof.get("headline"), "why": proof.get("why")}
        out["commit"] = verification_status.current_head(root, job.get("branch")) or None
        out["needs"] = _needs(root, job, summary) if here and not running and not finished else []
    return out


def outcome(shown: dict[str, Any]) -> str | None:
    """How the wait ends (a key of EXIT), or None while the job is still being worked on."""
    if shown["running"]:
        return None
    if shown.get("verified"):
        return "ok"
    if shown["finished"] or shown["status"] in ("failed", "discarded"):
        return "unverified"
    if shown["state"]["group"] == "working" and all(need["kind"] in ("setup", "reference") for need in shown["needs"]):
        return None   # on another computer, or waiting for its turn in the project folder
    return "needs_person"


def wait(root: Path, job_id: str, *, timeout: float | None = None, every: float = 2.0, events: Any = None,
         clock: Any = time.monotonic, sleep: Any = time.sleep) -> tuple[str, dict[str, Any]]:
    """Follow a job until it ends or needs a person. `events` is called with each change. Starts nothing."""
    began, last, idle_since = clock(), None, None
    while True:
        shown = view(root, job_id, full=False)
        key = (shown["status"], shown["running"], shown["state"], shown["tasks"], shown["branch"], shown["pull_request"])
        if key != last and events:
            events({"event": "state", "at": datetime.now().astimezone().isoformat(timespec="seconds"), **shown})
        if shown["running"]:
            idle_since = None
        elif idle_since is None or key != last:
            idle_since = clock()
        last = key
        if shown["finished"] or (idle_since is not None and clock() - idle_since >= SETTLE):
            shown = view(root, job_id)
            if ended := outcome(shown):
                return ended, shown
            idle_since = clock()   # waiting its turn: look closely again after a while, not at every step
        if timeout is not None and clock() - began >= timeout:
            return "timeout", view(root, job_id)
        sleep(every)


# --------------------------------------------------------------------------- creating and asking

def _environment(root: Path) -> dict[str, str]:
    """What the web app gives what it runs: nobody to type answers, this project, its keys and tools."""
    from orchestrator.web import server
    return server.UIServer.child_env(SimpleNamespace(root=root))


def create(root: Path, params: dict[str, Any], *, allow_duplicate: bool = False, say: Any = None) -> str:
    """Plan a new job and return its id once its file exists. What it starts goes on by itself after that."""
    from orchestrator import job_overlap, run_events
    from orchestrator.web import server
    if not allow_duplicate and (same := job_overlap.similar_jobs(job_overlap.description_of(params), server.list_jobs(root))):
        raise Stop(f"This looks like “{same[0]['title']}”, which is still open. Use --allow-duplicate to make it anyway.", "needs_person", duplicates=same)
    argv = server.build_new_job(params, root)
    logs = server.runtime_dir(root) / "logs" / "ui"
    logs.mkdir(parents=True, exist_ok=True)
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
    log = logs / f"{run_id}-new_job.log"
    env = {**_environment(root), "ORCHESTRATOR_RUN_ID": run_id, "PYTHONUNBUFFERED": "1"}
    job_id = ""
    with log.open("xb") as out, log.open("r", encoding="utf-8", errors="replace") as lines:
        os.chmod(log, 0o600)
        # Its own session and its output in a file: closing the caller doesn't stop a job that was started
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd=root, env=env, start_new_session=True)
        pending = ""
        try:
            while True:
                ended = proc.poll() is not None   # asked before reading, so what it wrote last is still read
                while chunk := lines.readline():
                    pending += chunk
                    if not pending.endswith("\n"):
                        break
                    event = run_events.parse(pending.rstrip("\n"))
                    if event and event.get("event") == "job_created":
                        job_id = str(event.get("job_id") or "")
                    elif say and not event:
                        say(pending.rstrip("\n"))
                    pending = ""
                if ended or (job_id and not params.get("no_dispatch")):
                    break
                time.sleep(0.2)
        except KeyboardInterrupt:
            if not job_id:
                server._stop_group(proc)
            raise
    if not job_id:
        from orchestrator import run_result
        said = run_result.clean_lines(log.read_text(encoding="utf-8", errors="replace"))
        raise Stop(f"Planning ended without making a job. {said[-1] if said else ''}".strip(), log=str(log), output=said[-15:])
    if fields := params.get("_fields"):
        server.record_fields(server.resolve_job_path(root, job_id), fields)
    return job_id


def ask(root: Path, question: str, tier: str = "") -> dict[str, Any]:
    """One Ask AI answer: it reads the project and changes nothing. Kept in the project's conversation like any other."""
    from orchestrator import project_chat
    from orchestrator.project_config import project_display_name
    from orchestrator.web import server
    question = project_chat.check_question(question)
    tiers = server.free_only_tiers(root, project_chat.chat_tiers(project_chat.ready_models(root)))
    tier = tier or project_chat.default_tier(tiers)
    caller = SimpleNamespace(child_env=lambda: _environment(root))
    answer = project_chat.ask(root, question, tier, lambda prompt, models: server.chat_call(caller, root, prompt, models), tiers,
                              server.list_jobs(root), project_display_name(root))[-1]
    return {"answer": answer["text"], "model": answer.get("model"), "tier": tier, "sources": answer.get("sources") or []}


# --------------------------------------------------------------------------- the command line

def add_parsers(subparsers: Any) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", help="Project name or folder (default: the one you are in)")
    common.add_argument("--json", action="store_true", help="Print JSON, and only JSON, on stdout")

    asked = subparsers.add_parser("ask", parents=[common], help="Ask AI about the project; changes nothing", epilog=EXIT_HELP)
    asked.add_argument("question", nargs="?", default="-", help="The question, or - to read it from stdin")
    asked.add_argument("--tier", default="", choices=["free", "balanced", "complex"], help="Which models may answer (default: the app's)")

    job = subparsers.add_parser("job", help="Create a job, or follow one, from another program", epilog=EXIT_HELP)
    actions = job.add_subparsers(dest="job_command", required=True)
    made = actions.add_parser("create", parents=[common], help="Plan a new job. It isn't built unless you say --start", epilog=EXIT_HELP)
    made.add_argument("--request", default="", help="What to do, or - to read it from stdin")
    made.add_argument("--workflow", default="", help="A saved workflow to use (see `orchestrator workflows`)")
    made.add_argument("--type", default="freestyle", help="freestyle (default), feature, bug, design, coverage or quick")
    made.add_argument("--branch-mode", default="new", help="new (default), current or manual")
    made.add_argument("--start", action="store_true", help="Build it once its plan passes the project's checks; stops when a person is needed")
    made.add_argument("--yolo", action="store_true", help="With --start: go on without the approvals a person would give")
    made.add_argument("--free", action="store_true", help="Use free AI only")
    made.add_argument("--allow-duplicate", action="store_true", help="Make it even if an open job looks the same")
    for name, text in (("status", "Show a job"), ("wait", "Wait until a job ends or needs a person")):
        one = actions.add_parser(name, parents=[common], help=text, epilog=EXIT_HELP)
        one.add_argument("job_id")
        if name == "wait":
            one.add_argument("--timeout", type=float, help="Give up after this many seconds (the job goes on)")
            one.add_argument("--events", action="store_true", help="Print each change as one JSON line, then the result as the last line")

    subparsers.add_parser("workflows", parents=[common], help="List the saved workflows a job can use")
    guidance = subparsers.add_parser("instructions", parents=[common], help="Show the instructions every AI gets for some files or a job")
    guidance.add_argument("--file", action="append", default=[], help="A file the work touches (repeat for several)")
    guidance.add_argument("--job", default="", help="The instructions for this job")


COMMANDS = ("ask", "job", "workflows", "instructions")


def _root(reference: str | None) -> Path:
    from orchestrator.project_config import find_project_root, resolve_project_reference
    root = resolve_project_reference(reference) if reference else find_project_root()
    if not root or not root.is_dir():
        raise Stop(f"There is no project {reference}." if reference else "This isn't a project folder. Use --project.")
    if not (root / ".orchestrator").is_dir():
        raise Stop(f"{root} isn't set up for Orchestrator. Run `orchestrator init` there first.")
    os.environ["ORCHESTRATOR_PROJECT_ROOT"] = str(root)
    return root


def _text_of(value: str) -> str:
    if value != "-":
        return value.strip()
    if sys.stdin.isatty():
        raise Stop("Give the text, or send it on stdin.", "usage")
    text = sys.stdin.read(MAX_REQUEST + 1).strip()
    if len(text) > MAX_REQUEST:
        raise Stop(f"That is over {MAX_REQUEST:,} characters. Put it in a file of the project and refer to it.", "usage")
    return text


def _request(text: str) -> dict[str, str]:
    """A long request whole: its first lines as what New job asks for, and all of it as the details."""
    return {"summary": text} if len(text) <= 20_000 else {"summary": text.splitlines()[0][:500], "spec": text}


def _plain(shown: dict[str, Any]) -> str:
    lines = [f"{shown['title']}  ({shown['job']})", f"{shown['state']['label']}: {shown['state']['reason']}".rstrip(": ")]
    if shown["tasks"]["total"]:
        lines.append(f"Tasks: {shown['tasks']['done']} of {shown['tasks']['total']}")
    if shown.get("verification", {}).get("headline"):
        lines.append(f"Verification: {shown['verification']['headline']}")
    for need in shown.get("needs") or []:
        lines.append(f"- {need['message'] or need['label']}")
        if need.get("command"):
            import shlex
            lines.append(f"    {shlex.join(need['command'])}")
    return "\n".join(lines)


def _run(args: argparse.Namespace, emit: Any) -> tuple[str, Any, str]:
    """(a key of EXIT, what --json prints, what a person reads)"""
    root = _root(args.project)
    if args.command == "ask":
        said = ask(root, _text_of(args.question), args.tier)
        return "ok", said, said["answer"]
    if args.command == "workflows":
        from orchestrator import workflows
        found = workflows.available(root)
        return "ok", {"workflows": [{"ref": f"{w['scope']}:{w['id']}", **w} for w in found]}, "\n".join(
            f"{w['scope']}:{w['id']:28} {w['name']}{': ' + w['summary'] if w['summary'] else ''}" for w in found)
    if args.command == "instructions":
        return _instructions(root, args)
    if args.job_command == "create":
        if args.yolo and not args.start:
            raise Stop("--yolo says how a job runs, so it needs --start.", "usage")
        text = _text_of(args.request)
        if not text and not args.workflow:
            raise Stop("Say what to do with --request, or choose a --workflow.", "usage")
        params = {**_request(text), "type": args.type, "workflow": args.workflow, "branch_mode": args.branch_mode,
                  "no_dispatch": not args.start, "yolo": args.yolo, "free": args.free}
        job_id = create(root, params, allow_duplicate=args.allow_duplicate, say=lambda line: print(line, file=sys.stderr, flush=True))
        shown = view(root, job_id)
        return "ok", shown, _plain(shown)
    if args.job_command == "status":
        shown = view(root, args.job_id)
        return "ok", shown, _plain(shown)
    ended, shown = wait(root, args.job_id, timeout=args.timeout, events=emit if args.events else None)
    shown = {**({"event": "result"} if args.events else {}), "result": ended, **shown}
    return ended, shown, _plain(shown)


def _instructions(root: Path, args: argparse.Namespace) -> tuple[str, Any, str]:
    from orchestrator import project_instructions
    from orchestrator.web import server
    job = server._load_job_for_read(root, args.job)[1] if args.job else None
    files = args.file or (project_instructions.work_files(job, "") if job else [])
    found = project_instructions.effective(root, files=files, job=job)
    places = [{"what": what, "path": str(path), "exists": path.is_file()} for what, path in
              ((entry[0], entry[-1]) for entry in project_instructions.personal_files(root))]
    record = {"files": files, **found.record(), "personal_files": places, "text": project_instructions.prompt_block(found)}
    plain = [record["text"] or "No instructions apply.", *found.notes, "", "Your own instructions, for this computer:",
             *(f"  {p['path']}{'' if p['exists'] else ' (not written yet)'}: {p['what']}" for p in places)]
    return "ok", record, "\n".join(plain)


def run(args: argparse.Namespace) -> int:
    real = sys.stdout
    compact = bool(getattr(args, "events", False))
    as_json = args.json or compact

    def emit(record: Any) -> None:
        print(json.dumps(record, ensure_ascii=False, default=str, indent=None if compact else 2), file=real, flush=True)

    from orchestrator.project_chat import ChatError
    from orchestrator.web.server import UIError
    from orchestrator.workflows import WorkflowError
    try:
        with contextlib.redirect_stdout(sys.stderr):  # whatever the parts it reuses print never mixes with the answer
            code, record, plain = _run(args, emit)
    except (Stop, UIError, ChatError, WorkflowError) as exc:
        code = getattr(exc, "code", "error")
        more = getattr(exc, "more", None) or getattr(exc, "data", None) or {}
        if as_json:
            emit({**({"event": "error"} if compact else {}), "error": {"code": code, "message": str(exc), **more}})
        else:
            print("\n".join([f"Error: {exc}", *(more.get("output") or [])]), file=sys.stderr)
        return EXIT[code]
    if as_json:
        emit(record)
    else:
        print(plain, file=real, flush=True)
    return EXIT[code]
