"""Does a short prompt become the app the person meant? The whole way: a new project, a job in YOLO with free AI only, a finished app, and
that app used and compared with an intent written down beforehand (docs/intent-evaluation.md).

    python3 -m tests.e2e.intent_eval list                              the prompts, and what is meant by each
    python3 -m tests.e2e.intent_eval run --case bill_split             build it and compare (repeat --case; default: all)
    python3 -m tests.e2e.intent_eval run --trials 3 --compare OLD      three times each, against an earlier report.json
    python3 -m tests.e2e.intent_eval look FOLDER --case bill_split     compare an app that is already built
    python3 -m tests.e2e.intent_eval check-judge                       can the checking AI tell good apps from broken ones?

It uses the free AI signed in on this computer, and only that, unless --judge names another model for the checking. Projects are made in a
folder of their own, and nothing reaches GitHub. Exits 0 when every app is what was meant, 1 when one isn't (or got worse than the
report compared with), 2 when that can't be told."""
from __future__ import annotations

import argparse
import contextlib
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from orchestrator import app_quality, model_stats, ux_review
from tests.e2e import intent_judge as J
from tests.e2e.harness import REPO

OUTPUT = REPO / ".orchestrator" / "output" / "intent-eval"
MOST_APPROVALS = 3
ASK_SECONDS, INSTALL_SECONDS, START_SECONDS = 240, 600, 90
TRUSTED = 0.9        # the least a checking AI should get right on apps whose faults are known; people agree with each other about this often
JUDGE_CASES = ("bill_split", "shopping_list")
ANSWER = "<<<ORCHESTRATOR-REPLY>>>"   # job_chat_run.py prints it before the reply
ADDRESS = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]):\d+[^\s\x1b'\")]*")


class CannotTell(RuntimeError):
    """The evaluation itself couldn't be done. Says nothing about Orchestrator or the app."""


# --------------------------------------------------------------------------- a project of its own

class Workspace:
    """A folder for one project, with Orchestrator's own settings kept apart from the person's. Their AI tools stay signed in: those keep
    their sign-in in the home folder, which is why the project is made inside it too (a new project has to be)."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self.given = env
        home = Path((env or os.environ).get("HOME") or Path.home())
        self.base = Path(tempfile.mkdtemp(prefix="orchestrator-intent-", dir=home)).resolve()
        self.root = self.base
        self.bin = self.base / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text("#!/bin/sh\necho 'GitHub is not used by the intent evaluation.' >&2\nexit 1\n")
        gh.chmod(0o755)
        # The checks they chose for new apps come along, or the app would be held to other rules than theirs would
        state = self.base / "state"
        state.mkdir()
        theirs = Path((env if env is not None else os.environ).get("ORCHESTRATOR_USER_STATE_DIR") or home / ".orchestrator") / app_quality.POLICY
        cache = theirs.with_name("provider_models.json")
        if cache.is_file():
            shutil.copyfile(cache, state / cache.name)
        if theirs.is_file():
            shutil.copyfile(theirs, state / app_quality.POLICY)

    def env(self) -> dict[str, str]:
        base = dict(self.given if self.given is not None else os.environ)
        who = {f"GIT_{role}_{what}": value for role in ("AUTHOR", "COMMITTER") for what, value in (("NAME", "Intent evaluation"), ("EMAIL", "intent-evaluation@example.invalid"))}
        return {**base, **who, "PATH": f"{self.bin}{os.pathsep}{base['PATH']}", "PYTHONPATH": str(REPO), "ORCHESTRATOR_USER_STATE_DIR": str(self.base / "state"),
                "ORCHESTRATOR_DISABLE_NOTIFICATIONS": "1", **({"ORCHESTRATOR_PROJECT_ROOT": str(self.root)} if self.root != self.base else {})}

    def python(self, *args: str, input: str = "", timeout: float = 600, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-P", *args], cwd=cwd or self.root, env=self.env(), input=input, capture_output=True, text=True, timeout=timeout)

    def git(self, *args: str, cwd: Path | None = None, check: bool = True) -> str:
        done = subprocess.run(["git", *args], cwd=cwd or self.root, env=self.env(), capture_output=True, text=True)
        if check and done.returncode:
            raise CannotTell(f"git {args[0]} failed: {done.stderr.strip()[-400:]}")
        return done.stdout.strip()

    def create(self, name: str, prompt: str) -> None:
        """A new local project with the prompt as its description, made by the function New project uses."""
        code = ("import json, sys; from orchestrator import new_project as n; d = json.load(sys.stdin); print('\\n' + json.dumps(n.create_project(d)))")
        made = self.python("-c", code, input=json.dumps({"answers": {"name": name, "platform": "Web app", "pitch": prompt}, "host": "local", "parent": str(self.base)}))
        if made.returncode:
            raise CannotTell(f"The project couldn't be made: {made.stderr.strip()[-600:]}")
        result = json.loads(made.stdout.strip().splitlines()[-1])
        if failed := [s for s in result["steps"] if not s["ok"]]:
            raise CannotTell("The project couldn't be made: " + "; ".join(f"{s['name']}: {s['detail']}" for s in failed))
        self.root = Path(result["root"])
        # Jobs need a remote to work from: a folder beside the project, as plain git, stands in for GitHub
        from orchestrator import private_files
        remote, config = self.base / "remote.git", self.root / ".orchestrator" / "project.json"
        self.git("init", "-q", "--bare", "-b", "main", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "main")
        private_files.write_json(config, {**json.loads(config.read_text(encoding="utf-8")), "code_host": "git", "git_remote": str(remote)}, indent=2, trailing_newline=True)

    def job(self, job_id: str) -> dict[str, Any]:
        runtime = self.root / ".orchestrator"
        path = next((p for folder in ("jobs", "jobs/archive") for p in (runtime / folder).glob(f"{job_id}.json")), None)
        return json.loads(path.read_text(encoding="utf-8")) if path else {}

    def free_models(self) -> list[str]:
        """The free models that can answer on this computer, as the app counts them, best first for checking."""
        code = ("import json, sys; from pathlib import Path; from orchestrator.project_setup import models_ready_here; from orchestrator.scripts import model_router as r;"
                "ready = set(models_ready_here(Path(sys.argv[1]))); print('\\n' + json.dumps([m for m in r.get_prioritized_models('reviewer', None, free_only=True) if m in ready]))")
        found = self.python("-c", code, str(self.root))
        if found.returncode:
            raise CannotTell(f"Couldn't see which free AI is ready: {found.stderr.strip()[-400:]}")
        return json.loads(found.stdout.strip().splitlines()[-1])

    def cleanup(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


def judge(workspace: Workspace, model: str) -> J.Ask:
    """One model, and no other in its place, asked the way Ask AI asks: read-only, in an empty folder, so it can't look at the app's code."""
    empty = workspace.base / "judge"
    empty.mkdir(exist_ok=True)
    vision_refused = False

    def ask(prompt: str, *, images: list[Path] | None = None) -> str:
        nonlocal vision_refused
        use_images = [p for p in (images or []) if p and Path(p).is_file()] if not vision_refused else []
        cmd = ["-m", "orchestrator", "script", "job_chat_run.py", "--model", model, "--allow", model, "--cwd", str(empty), "--timeout", str(ASK_SECONDS)]
        for img in use_images:
            cmd += ["--image", str(img)]
        try:
            done = workspace.python(*cmd, input=prompt, timeout=ASK_SECONDS + 60)
        except subprocess.TimeoutExpired:
            raise CannotTell(f"{model} didn't answer within {ASK_SECONDS} seconds.") from None
        if use_images and (done.returncode or ANSWER not in done.stdout):
            err = (done.stderr or done.stdout or "").lower()
            if any(tok in err for tok in ("image", "vision", "multimodal", "unsupported")):
                vision_refused = True
                return ask(prompt, images=None)
        if done.returncode or ANSWER not in done.stdout:
            raise CannotTell(f"{model} couldn't answer: {(done.stderr or done.stdout).strip()[-400:]}")
        reply = done.stdout.split(ANSWER, 1)[1].strip()
        if not reply:
            raise CannotTell(f"{model} returned no answer.")
        return reply
    ask.supports_images = True  # type: ignore[attr-defined]
    return ask


# --------------------------------------------------------------------------- building

def build(workspace: Workspace, prompt: str, minutes: float, approve: bool = False) -> dict[str, Any]:
    """Give Orchestrator the prompt, and nothing else, in YOLO with free AI only; wait for the job to end. Each time it stops for a
    person is kept in "needed_you". With `approve`, a stop for approval gets it, as the person running this said; no question is answered."""
    started = time.monotonic()
    base = workspace.git("rev-parse", "HEAD")
    out: dict[str, Any] = {"ended": "no job", "verified": False, "why": "", "commit": "", "needed_you": [], "job": {}}

    def finish(**more: Any) -> dict[str, Any]:
        return {**out, **more, "minutes": round((time.monotonic() - started) / 60, 1)}

    try:
        made = workspace.python("-m", "orchestrator", "job", "create", "--request", "-", "--start", "--yolo", "--free", "--json", input=prompt, timeout=minutes * 60)
        created = json.loads(made.stdout or "{}")
        if "job" not in created:
            return finish(why=str((created.get("error") or {}).get("message") or made.stderr.strip()[-400:]))
        while True:
            left = max(30.0, minutes * 60 - (time.monotonic() - started))
            waited = workspace.python("-m", "orchestrator", "job", "wait", created["job"], "--timeout", str(int(left)), "--json", timeout=left + 120)
            shown = json.loads(waited.stdout or "{}")
            if shown.get("result") != "needs_person":
                break
            need = next(iter(shown.get("needs") or []), {})
            out["needed_you"].append(str(need.get("message") or need.get("label") or "It stopped for a person."))
            if not (approve and need.get("action") == "approve" and need.get("command")) or len(out["needed_you"]) > MOST_APPROVALS:
                break
            given = workspace.python("-m", *need["command"], timeout=left)
            if given.returncode:
                return finish(ended="needs_person", job=workspace.job(created["job"]), why="Approving it failed: " + (given.stderr.strip().splitlines() or ["it didn't say why."])[-1][-400:])
    except subprocess.TimeoutExpired:
        return finish(ended="timeout", why=f"Nothing came of it within {minutes:g} minutes.")
    except ValueError:
        return finish(why="Orchestrator's answer wasn't JSON.")
    if "result" not in shown:
        return finish(why=str((shown.get("error") or {}).get("message") or waited.stderr.strip()[-400:]))
    branch = shown.get("branch")
    commit = (branch and workspace.git("rev-parse", "--verify", "-q", f"{branch}^{{commit}}", check=False)) or workspace.git("rev-parse", "main")
    needs = "; ".join(str(n.get("message") or n.get("label")) for n in shown.get("needs") or [])
    state = shown.get("state") or {}
    why = "" if shown["result"] == "ok" else needs or f"{state.get('label') or ''}: {state.get('reason') or (shown.get('verification') or {}).get('why') or ''}".strip(": ")
    return finish(ended=shown["result"], verified=bool(shown.get("verified")), why=why[:600], commit=commit if commit != base else "", job=workspace.job(created["job"]))


# --------------------------------------------------------------------------- running what was built

def _answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as reply:  # noqa: S310 (the app's own address on this computer)
            return reply.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (OSError, ValueError):
        return False


class App:
    """A copy of what was built, started the way its live preview is (dev_preview.dev_commands), and afresh for every visitor."""

    def __init__(self, folder: Path, log: Path) -> None:
        self.folder, self.log = folder, log
        # The app is code nobody has read: it gets what it needs to run, not the keys in the person's environment.
        self.env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "SHELL", "USER", "HTTPS_PROXY", "HTTP_PROXY", "NODE_EXTRA_CA_CERTS") if k in os.environ}

    def prepare(self) -> None:
        """Install what it needs. Raises ValueError with the reason when it can't be run at all."""
        from orchestrator.scripts import dev_preview
        try:
            config = json.loads((self.folder / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        setup, self.command = dev_preview.dev_commands(self.folder, config)
        for command in setup:
            try:
                done = subprocess.run(command, cwd=self.folder, env=self.env, capture_output=True, text=True, timeout=INSTALL_SECONDS)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f"{' '.join(command)} couldn't be run: {exc}") from None
            if done.returncode:
                raise ValueError(f"{' '.join(command)} failed: {(done.stderr or done.stdout).strip()[-400:]}")
        # Kept apart from the repository the app came from, so clearing up after a visitor can only ever touch this copy
        for command in (["init", "-q"], ["add", "-A"], ["-c", "user.name=Intent evaluation", "-c", "user.email=intent-evaluation@example.invalid", "commit", "-qm", "As built", "--allow-empty"]):
            subprocess.run(["git", *command], cwd=self.folder, check=True, capture_output=True)

    @contextlib.contextmanager
    def visit(self) -> Iterator[str]:
        from orchestrator.scripts import dev_preview
        port = dev_preview.free_port()
        with self.log.open("w", encoding="utf-8") as out:
            process = subprocess.Popen(self.command, cwd=self.folder, env={**self.env, "PORT": str(port), "BROWSER": "none", "CI": "1", "NO_COLOR": "1"},
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield self._address(process, port)
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(10)
            # What the visitor left in files goes; installed packages stay
            for command in (["checkout", "-q", "--", "."], ["clean", "-fdxq", "-e", "node_modules"]):
                subprocess.run(["git", *command], cwd=self.folder, capture_output=True)

    def _address(self, process: subprocess.Popen, port: int) -> str:
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            said = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self.log.read_text(encoding="utf-8", errors="replace"))
            for url in [*(m.rstrip(".,/") + "/" for m in ADDRESS.findall(said)), f"http://localhost:{port}/"]:
                url = url.replace("//0.0.0.0:", "//localhost:")
                if _answers(url):
                    return url
            if process.poll() is not None:
                raise ValueError(f"The app stopped as soon as it was started: {said.strip()[-400:]}")
            time.sleep(0.3)
        raise ValueError(f"The app didn't answer within {START_SECONDS} seconds.")


def copy_app(source: Path, target: Path) -> Path:
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git", "node_modules"))
    return target


def try_out(intent: dict[str, Any], folder: Path, ask: J.Ask, pictures: Path | None, scratch: Path, *, journeys: set[str] | None = None,
            say: Callable[[str], None] = lambda _: None) -> tuple[dict[str, Any] | None, str]:
    """Use the app in `folder` (a copy that is this function's to change). (what was found, "") or (None, why it can't be used)."""
    app = App(folder, scratch / "app.log")
    try:
        app.prepare()
        used = J.use(intent, app.visit, ask, journeys=journeys, pictures=pictures, say=say)
    except ValueError as exc:
        return None, str(exc)
    return (None, "The page is empty.") if used["empty"] else (used, "")


# --------------------------------------------------------------------------- one trial

def trial(name: str, folder: Path, *, model: str = "", minutes: float = 90, approve: bool = False, env: dict[str, str] | None = None,
          say: Callable[[str], None] = lambda _: None, keep: bool = False, baseline: bool = False) -> dict[str, Any]:
    """One prompt, from nothing to a comparison with what was meant. The intent is read and kept before anything is built."""
    intent = J.load(name)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "intent.json").write_text(json.dumps(intent, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    workspace = Workspace(env)
    try:
        workspace.create(intent["title"], intent["prompt"])
        free = workspace.free_models()
        if not free:
            raise CannotTell("No free AI is ready on this computer. Connect one on the AI tools page (OpenCode needs no account), then run this again.")
        if baseline:
            eligible = [m for m in free if (not model or model == m) and not judge_note(m)]
            if len({model_stats.identity(mid) for mid in free}) < 2 or not eligible:
                raise CannotTell("A baseline needs two ready free models and a calibrated judge. Run check-judge first.")
        else:
            eligible = free
        say("building")
        built = build(workspace, intent["prompt"], minutes, approve)
        job = built.pop("job")
        built["corrections"] = int((job.get("correction_budget") or {}).get("correction_attempts") or job.get("review_fix_attempts") or 0)
        builder = str(job.get("actual_builder_used") or job.get("builder") or "")
        chosen = model or next((m for m in free if model_stats.identity(m) != model_stats.identity(builder)), free[0])   # whoever built it isn't the one to say it's right
        if baseline:
            chosen = next((m for m in eligible if model_stats.identity(m) != model_stats.identity(builder)), "")
            if not chosen or (built["commit"] and not builder):
                raise CannotTell("Cannot establish an independent judge. Calibrate a second free model with check-judge --judge MODEL.")
        ask = judge(workspace, chosen)
        used, why_not = None, built["why"] or "Nothing was built."
        if built["commit"]:
            copy = workspace.base / "app"
            workspace.git("clone", "-q", "--no-hardlinks", str(workspace.root), str(copy), cwd=workspace.base)
            workspace.git("checkout", "-q", built["commit"], cwd=copy)
            shutil.rmtree(copy / ".git")
            say("using it")
            used, why_not = try_out(intent, copy, ask, folder, workspace.base, say=say)
        plan = J.plan_text(job)
        found = J.compare(intent, used, J.understood(intent, plan, ask), why_not=why_not)
        (folder / "plan.txt").write_text(plan + "\n", encoding="utf-8")
        return {"case": name, "fingerprint": intent["fingerprint"], "prompt": intent["prompt"], **found, **built, "builder": builder, "judge": chosen, "own_judge": model_stats.identity(builder) == model_stats.identity(chosen),
                "hands_free": built["ended"] == "ok" and not built["needed_you"], "claimed_but_wrong": built["verified"] and found["verdict"] == J.NOT_MET, "used": used is not None, "pictures": used["pictures"] if used else [], "folder": folder.name}
    finally:
        if keep:
            say(f"kept in {workspace.base}")
        else:
            workspace.cleanup()


# --------------------------------------------------------------------------- is the judge any good?

def example(name: str, target: Path, variant: str = "") -> Path:
    """A finished app for this intent that does what was meant, or, with `variant`, one with a known fault."""
    source = J.INTENTS / name
    copy_app(source / "app", target)
    if variant:
        for file, old, new in json.loads((source / "check.json").read_text(encoding="utf-8"))["variants"][variant]["change"]:
            text = (target / file).read_text(encoding="utf-8")
            if text.count(old) != 1:
                raise ValueError(f"{name}/{variant}: “{old}” is in {file} {text.count(old)} times, not once")
            (target / file).write_text(text.replace(old, new), encoding="utf-8")
    return target


def variants(name: str) -> dict[str, dict[str, Any]]:
    return json.loads((J.INTENTS / name / "check.json").read_text(encoding="utf-8"))["variants"]


def check_judge(cases: list[str], ask_for: Callable[[str], J.Ask], say: Callable[[str], None] = lambda _: None) -> dict[str, Any]:
    """Apps whose faults are known, given to the AI that does the checking. It should pass everything about the good ones and find the
    fault in each broken one. An answer that is unclear counts as wrong: it is of no use."""
    asked, wrong = 0, []
    for name in cases:
        intent = J.load(name)
        for variant in ("", *variants(name)):
            breaks = set(variants(name)[variant]["breaks"]) if variant else set()
            say(f"{name}: {variant or 'the good one'}")
            journeys = {j["id"] for j in intent["journeys"] if not variant or breaks & {s.get("requirement") for s in j["steps"]}}
            with tempfile.TemporaryDirectory(prefix="intent-judge-") as tmp:
                used, why = try_out(intent, example(name, Path(tmp) / "app", variant), ask_for(name), None, Path(tmp), journeys=journeys)
            for r in intent["requirements"]:
                checks = [c for c in (used or {"checks": []})["checks"] if c["requirement"] == r["id"]]
                if (variant and r["id"] not in breaks) or (used and not checks):
                    continue
                asked += 1
                status, shown = J.requirement_status(checks) if used else (J.UNCLEAR, why)
                if status != (J.NOT_MET if variant else J.MET):
                    wrong.append(f"{name}, {variant or 'the good one'}: {r['text']} was judged {status}. {shown}".strip())
    return {"asked": asked, "right": asked - len(wrong), "agreement": round((asked - len(wrong)) / asked, 3) if asked else 0.0, "wrong": wrong}


def judges() -> dict[str, Any]:
    try:
        found = json.loads((OUTPUT / "judges.json").read_text(encoding="utf-8"))
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def judge_note(model: str) -> str:
    """What is known about the AI that did the checking, or "" when it did well enough."""
    known = judges().get(model)
    if not known:
        return f"{model} hasn't been tested as a checker, so treat these results as a first look. Test it with: python3 -m tests.e2e.intent_eval check-judge --judge {model}"
    if known["agreement"] < TRUSTED:
        return f"{model} was right only {known['agreement']:.0%} of the time on apps whose faults are known, so don't rely on these results. Choose another with --judge."
    return ""


# --------------------------------------------------------------------------- the report

def metrics(trials: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Keep denominators explicit. Unknown, unavailable or self-judged results cannot establish a false completion rate."""
    judged = [t for t in trials if t["used"] and t["builder"] and t["judge"] and not t["own_judge"]]
    decided = [t for t in judged if t["verdict"] in (J.MET, J.NOT_MET)]
    verified = [t for t in decided if t["verified"]]
    finished = [t for t in trials if t["ended"] == "ok"]

    def total(rows) -> dict[str, float]:
        return {"count": len(rows), "of": len(trials)}

    def count(rows, predicate) -> dict[str, float]:
        return {"count": sum(bool(predicate(row)) for row in rows), "of": len(rows)}
    result = {
        "Independently decided": total(decided),
        "Intent fulfilled": count(decided, lambda t: t["verdict"] == J.MET),
        "False completions": count(verified, lambda t: t["verdict"] == J.NOT_MET),
        "Hands-free completion": count(trials, lambda t: t["hands_free"]),
        "Hands-free and intent fulfilled": total([t for t in decided if t["hands_free"] and t["verdict"] == J.MET]),
    }
    for basis, label in (("said", "Explicit requirements"), ("implied", "Implied requirements")):
        required = [r for t in judged for r in t["requirements"] if r["must"] and r["basis"] == basis]
        result[label] = count(required, lambda r: r["built"] == J.MET)
    return {**result, "Completed build minutes": {"count": sum(t["minutes"] for t in finished), "of": len(finished)},
            "Correction attempts": {"count": sum(t["corrections"] for t in trials), "of": len(trials)}}


def summarize(trials: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """For each prompt: how often the result was what was meant, and how often each requirement was met."""
    out: dict[str, dict[str, Any]] = {}
    for name in dict.fromkeys(t["case"] for t in trials):
        mine = [t for t in trials if t["case"] == name]
        share = lambda status: {r["id"]: sum(x["built"] == status for t in mine for x in t["requirements"] if x["id"] == r["id"]) for r in mine[0]["requirements"]}
        out[name] = {"fingerprint": mine[0]["fingerprint"], "trials": len(mine), "as_meant": sum(t["verdict"] == J.MET for t in mine), "unclear": sum(t["verdict"] == J.UNCLEAR for t in mine),
                     "claimed_but_wrong": sum(t["claimed_but_wrong"] for t in mine), "hands_free": sum(t["hands_free"] for t in mine), "met": share(J.MET), "not_met": share(J.NOT_MET)}
    return out


def changes(now: dict[str, Any], before: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """(worse, better, not comparable) against an earlier summary. What is unclear in either run is left out of a requirement's share."""
    worse, better, skipped = [], [], []
    for name, row in now.items():
        old = before.get(name)
        if not old or old["fingerprint"] != row["fingerprint"]:
            skipped.append(f"{name}: " + ("its intent has changed since" if old else "it wasn't run then"))
            continue
        for rid in row["met"]:
            was, is_now = ((r["met"][rid], r["met"][rid] + r["not_met"][rid]) for r in (old, row))
            if was[1] and is_now[1] and was[0] * is_now[1] != is_now[0] * was[1]:
                (worse if is_now[0] / is_now[1] < was[0] / was[1] else better).append(f"{name}: {rid} met {was[0]} of {was[1]} → {is_now[0]} of {is_now[1]}")
    return worse, better, skipped


def headline(t: dict[str, Any]) -> str:
    return {J.MET: "What was meant", J.NOT_MET: "Not what was meant", J.UNCLEAR: "Can't tell"}[t["verdict"]]


def plain_report(t: dict[str, Any]) -> str:
    lines = [f"{t['case']}: {headline(t)}. Said: {t['said']['met']} of {t['said']['of']}. Implied: {t['implied']['met']} of {t['implied']['of']}."]
    if t["claimed_but_wrong"]:
        lines.append("  Orchestrator reported this job as verified.")
    if t.get("needed_you"):
        lines.append(f"  YOLO stopped for you: {' Then: '.join(t['needed_you'])}")
    if t.get("why") and t["why"] not in t.get("needed_you", []):
        lines.append(f"  The job ended with “{t['ended']}”: {t['why']}")
    if not t.get("used", True):
        return "\n".join([*lines, "  There was no app to use." + (" To see what comes of a plan YOLO stops at, add --approve." if t.get("why") in t.get("needed_you", []) else "")])
    lines += [f"  - {r['text']}: {r['built']}{' (' + r['lost'] + ')' if r['lost'] else ''}. {r['shown']}" for r in t["requirements"] if r["built"] != J.MET]
    lines += [f"  - Not wanted: {u['text']} (“{u['found']}”)" for u in t["unwanted"]]
    return "\n".join(lines)


STYLE = """:root{color-scheme:light dark;--line:color-mix(in srgb,currentColor 18%,transparent);--good:#1a7f45;--bad:#c4362b;--dim:#8a6d00}
@media(prefers-color-scheme:dark){:root{--good:#5ccb8a;--bad:#ff8a7e;--dim:#e0bd4d}}
body{font:16px/1.5 system-ui,sans-serif;max-width:60rem;margin:0 auto;padding:1.5rem 1rem 4rem}h1{font-size:1.5rem}h2{font-size:1.2rem;margin:2.5rem 0 .25rem}
blockquote{margin:.5rem 0;padding-left:.8rem;border-left:3px solid var(--line)}.met{color:var(--good)}.not{color:var(--bad)}.unclear{color:var(--dim)}
ul.checks{list-style:none;padding:0}.checks li{padding:.6rem 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
small{opacity:.75}.shots{display:flex;gap:.75rem;overflow-x:auto;margin-top:1rem}.shots img{height:20rem;border:1px solid var(--line);border-radius:6px}"""


def page(report: dict[str, Any]) -> str:
    e, tone = (lambda x: html.escape(str(x))), {J.MET: "met", J.NOT_MET: "not", J.UNCLEAR: "unclear", J.PLANNED: "met", J.NOT_PLANNED: "not"}
    parts = [f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>What was meant, and what was built</title><style>{STYLE}</style>",
             "<h1>What was meant, and what was built</h1>", *(f"<p class=unclear>{e(n)}</p>" for n in report["notes"])]
    if report.get("metrics"):
        parts.append("<h2>Across trials</h2><table><tr><th>Measure</th><th>Total / eligible</th><th>Result</th></tr>")
        for label, row in report["metrics"].items():
            n, total = row["count"], row["of"]
            value = "No data"
            if total:
                value = f"{n / total:.2f} average" if label in ("Completed build minutes", "Correction attempts") else f"{n / total:.1%}"
            parts.append(f"<tr><td>{e(label)}</td><td>{n:g} / {total}</td><td>{value}</td></tr>")
        parts.append("</table><p>False completions count only verified builds with a decisive independent browser judgment. "
                     "Requirements exclude optional features. Build time excludes judging.</p>")
    if report.get("builders"):
        parts.append("<h2>Independent results by builder</h2>")
        for mid, row in report["builders"].items():
            parts.append(f"<p>{e(mid)} · {row['intent_met']}/{row['samples']} met intent · {row['verified']} verified · "
                         f"{row['false_completions']} false completions · {row['median_minutes']:g} min median build time</p>")
    for title, rows in (("Worse than before", report["worse"]), ("Better than before", report["better"]), ("Not compared", report["not_compared"])):
        if rows:
            parts.append(f"<h2>{title}</h2><ul>{''.join(f'<li>{e(r)}</li>' for r in rows)}</ul>")
    for t in report["trials"]:
        intent = J.load(t["case"])
        parts.append(f"<h2>{e(intent['title'])}: <span class={tone[t['verdict']]}>{e(headline(t))}</span></h2><blockquote>{e(t['prompt'])}</blockquote><p>{e(intent['understood'])}</p>")
        parts.append(f"<p><small>The job ended with “{e(t['ended'])}” after {t['minutes']} minutes{', and Orchestrator called it verified' if t['verified'] else ''}. "
                     f"Built by {e(t['builder'] or 'no model')}, checked by {e(t['judge'])}{'. The same model built and checked it' if t['own_judge'] else ''}.</small></p>")
        if t["claimed_but_wrong"]:
            parts.append("<p class=not>Orchestrator called this job verified, and the app isn't what was meant.</p>")
        if t["needed_you"]:
            parts.append(f"<p class=unclear>YOLO stopped for you: {e(' Then: '.join(t['needed_you']))}</p>")
        if t["why"] and t["why"] not in t["needed_you"]:
            parts.append(f"<p>{e(t['why'])}</p>")
        parts.append("<ul class=checks>")
        for r in t["requirements"] if t["used"] else []:
            basis = "Said" if r["basis"] == "said" else "Implied"
            parts.append(f"<li><strong class={tone[r['built']]}>{e(r['built'].capitalize())}</strong> {e(r['text'])}<br>{e(r['shown'])}"
                         f"<br><small>{basis}: {e(r['from'])}{'' if r['must'] else '. Nice to have'}. In the plan: {e(r['planned'])}{'. Lost: ' + e(r['lost']) if r['lost'] else ''}</small>")
        parts.append("</ul>" + ("" if t["used"] else "<p>There was no app to use.</p>") + "".join(f"<p class=not>Not wanted: {e(u['text'])} (“{e(u['found'])}”)</p>" for u in t["unwanted"]))
        if t["page_errors"]:
            parts.append(f"<p>Errors on the page: {e('; '.join(t['page_errors']))}</p>")
        parts.append("<div class=shots>" + "".join(f"<img src='{e(t['folder'])}/{e(p)}' alt='The app at the end of: {e(p.removesuffix('.png'))}'>" for p in t["pictures"]) + "</div>")
    return "\n".join(parts) + "</html>\n"


# --------------------------------------------------------------------------- the command line

def _run(args: argparse.Namespace, say: Callable[[str], None]) -> int:
    before = {}
    if args.compare:
        try:
            before = json.loads(args.compare.read_text(encoding="utf-8"))["summary"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CannotTell(f"{args.compare} isn't a report that can be compared with: {exc}") from None
    out = args.output or OUTPUT / datetime.now().strftime("%Y%m%d-%H%M%S")
    trials, notes = [], []
    for name in args.case or J.names():
        for number in range(1, args.trials + 1):
            label = f"{name}-{number}"
            say(f"{label}: starting")
            try:
                trials.append(trial(name, out / label, model=args.judge, minutes=args.minutes, approve=args.approve, keep=args.keep, baseline=args.baseline, say=lambda text: say(f"{label}: {text}")))
            except (J.JudgeError, CannotTell, ux_review.BrowserError) as exc:
                if args.baseline:
                    notes.append(f"{label} couldn't be checked. Baseline incomplete.")
                    raise CannotTell(f"{notes[-1]} {exc}") from exc
                if not isinstance(exc, J.JudgeError):
                    raise
                notes.append(f"{label} couldn't be checked. {exc}")
                continue
            finally:
                if trials:  # what is finished is kept, however the rest goes
                    _write(out, trials, before, notes)
            print(plain_report(trials[-1]), flush=True)
    if not trials:
        raise CannotTell(" ".join(notes))
    report = _write(out, trials, before, notes)
    if args.baseline and not args.case and not notes and not report["notes"] and report["builders"]:
        from orchestrator import private_files
        from orchestrator.project_config import user_state_dir
        private_files.write_json(user_state_dir() / "builder-benchmark.json", report["builders"], indent=2, trailing_newline=True)
    for text in [*report["notes"], *(f"Worse: {w}" for w in report["worse"]), *(f"Better: {b}" for b in report["better"]), *(f"Not compared: {s}" for s in report["not_compared"])]:
        print(text)
    print(f"Report: {out / 'report.html'}")
    return outcome(report)


def _write(out: Path, trials: list[dict[str, Any]], before: dict[str, Any], notes: list[str]) -> dict[str, Any]:
    summary = summarize(trials)
    worse, better, skipped = changes(summary, before) if before else ([], [], [])
    report = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "notes": [*notes, *filter(None, map(judge_note, dict.fromkeys(t["judge"] for t in trials)))],
              "builders": model_stats.benchmark_results(trials, J.MET, J.NOT_MET),
              "metrics": metrics(trials), "summary": summary, "worse": worse, "better": better, "not_compared": skipped, "trials": trials}
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / "report.html").write_text(page(report), encoding="utf-8")
    return report


def outcome(report: dict[str, Any]) -> int:
    if report["worse"] or any(t["verdict"] == J.NOT_MET for t in report["trials"]):
        return 1
    return 2 if any(t["verdict"] == J.UNCLEAR for t in report["trials"]) or any("couldn't be checked" in n for n in report["notes"]) else 0


def _with_judge(args: argparse.Namespace, use: Callable[[Workspace, str], int]) -> int:
    workspace = Workspace()
    try:
        workspace.create("Checker", "A place to ask from.")
        model = args.judge or next(iter(workspace.free_models()), "")
        if not model:
            raise CannotTell("No free AI is ready on this computer. Connect one on the AI tools page, or name a model with --judge.")
        return use(workspace, model)
    finally:
        workspace.cleanup()


def _look(args: argparse.Namespace, say: Callable[[str], None]) -> int:
    def use(workspace: Workspace, model: str) -> int:
        intent, ask = J.load(args.case), judge(workspace, model)
        used, why = try_out(intent, copy_app(args.folder.resolve(), workspace.base / "app"), ask, None, workspace.base, say=say)
        found = J.compare(intent, used, {}, why_not=why)
        print(plain_report({"case": args.case, "claimed_but_wrong": False, **found}))
        if note := judge_note(model):
            print(note)
        return {J.MET: 0, J.NOT_MET: 1, J.UNCLEAR: 2}[found["verdict"]]
    return _with_judge(args, use)


def _check(args: argparse.Namespace, say: Callable[[str], None]) -> int:
    def use(workspace: Workspace, model: str) -> int:
        from orchestrator import private_files
        ask = judge(workspace, model)
        found = check_judge(args.case or list(JUDGE_CASES), lambda _: ask, say)
        OUTPUT.mkdir(parents=True, exist_ok=True)
        private_files.write_json(OUTPUT / "judges.json", {**judges(), model: {**found, "at": datetime.now().astimezone().isoformat(timespec="seconds")}}, indent=2, trailing_newline=True)
        print("\n".join([f"{model}: right about {found['right']} of {found['asked']} ({found['agreement']:.0%}).", *(f"  - {w}" for w in found["wrong"])]))
        print("Good enough to check with." if found["agreement"] >= TRUSTED else f"Not good enough: it should be {TRUSTED:.0%}. Try another with --judge.")
        return 0 if found["agreement"] >= TRUSTED else 1
    return _with_judge(args, use)


def _list(args: argparse.Namespace, say: Callable[[str], None]) -> int:
    for name in J.names():
        intent = J.load(name)
        print(f"{name} (level {intent['level']}): {intent['prompt']}\n  {intent['understood']}")
        print("".join(f"  - {r['text']} ({'said' if r['basis'] == 'said' else 'implied'}{'' if r['must'] else ', nice to have'})\n" for r in intent["requirements"]))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list").set_defaults(go=_list)
    checking = argparse.ArgumentParser(add_help=False)
    checking.add_argument("--judge", default="", help="The model that does the checking (default: the best free one that is ready)")
    run = commands.add_parser("run", parents=[checking])
    run.add_argument("--case", action="append", choices=J.names())
    run.add_argument("--baseline", action="store_true", help="Require an independent, calibrated free judge and stop on judge errors")
    run.add_argument("--weekly", action="store_true", help="Run a full baseline only when the last aggregate is at least seven days old")
    run.add_argument("--trials", type=int, default=1, help="How often to build each: AI doesn't build the same thing twice")
    run.add_argument("--minutes", type=float, default=90, help="The longest one build may take")
    run.add_argument("--approve", action="store_true", help="Approve plans that YOLO stops at, to see what comes of them. Each is reported")
    run.add_argument("--output", type=Path, help="Folder for the report")
    run.add_argument("--compare", type=Path, help="An earlier report.json")
    run.add_argument("--keep", action="store_true", help="Keep the projects, to look into")
    run.set_defaults(go=_run)
    look = commands.add_parser("look", parents=[checking])
    look.add_argument("folder", type=Path)
    look.add_argument("--case", required=True, choices=J.names())
    look.set_defaults(go=_look)
    check = commands.add_parser("check-judge", parents=[checking])
    check.add_argument("--case", action="append", choices=J.names())
    check.set_defaults(go=_check)
    args = parser.parse_args(argv)
    if getattr(args, "trials", 1) < 1:
        parser.error("--trials is at least 1")
    if getattr(args, "weekly", False):
        if args.case:
            parser.error("--weekly requires all cases")
        from orchestrator.project_config import user_state_dir
        aggregate = user_state_dir() / "builder-benchmark.json"
        if aggregate.is_file() and 0 <= time.time() - aggregate.stat().st_mtime < 7 * 86400:
            print("A benchmark was saved within the last seven days.")
            return 0
        args.baseline = True
    if getattr(args, "baseline", False):
        from orchestrator.scripts import model_registry
        age = model_registry.provider_cache_age()
        if age is None or age >= 86400:
            model_registry.refresh_provider_models()
    try:
        return args.go(args, lambda text: print(text, file=sys.stderr, flush=True))
    except (CannotTell, J.JudgeError, ux_review.BrowserError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
