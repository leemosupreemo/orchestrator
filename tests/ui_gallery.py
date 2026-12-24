"""Every state of a job and a run, drawn by the app itself on one page: the component gallery.

    python3 tests/ui_gallery.py [--out FOLDER]     # writes gallery.html, and pictures of it when a browser is installed

Nothing here says what a state looks like or what it is called. A state is a job file (and, for a run, what the run recorded). The real
server reads the file and words the state; the real pages draw it (ui_gallery.js). So a wrong status or a missing reason shows here as it
would in the app. tests/test_ui_gallery.py checks them all. To add a state, add it to STATES."""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "orchestrator/web/static"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import oversight  # noqa: E402
sys.path.append(str(ROOT / "orchestrator/scripts"))  # the scripts import each other by name
import schedule_job  # noqa: E402
from orchestrator.scripts import model_router  # noqa: E402

NOW = int(time.time())
PLAN = {"summary": "Restyle the game in the look of an old phone.", "overview": "A green screen, blocky pieces and a score line.",
        "tasks": [{"title": "Draw the green screen", "description": "The board fills the phone's screen."},
                  {"title": "Draw blocky pieces", "description": "The snake and food are squares."},
                  {"title": "Show the score", "description": "The score is at the top."}]}
FREE_MODELS = model_router.get_prioritized_models(model_router.ModelRole.BUILDER, None, free_only=True)[:2]
FREE_AI = {"reason": "This job is set to free AI only, and MacBook-Air-6 has no free model ready to build with.", "project": False}


def at(ago: int) -> str:
    return datetime.fromtimestamp(NOW - ago).astimezone().isoformat()


def job(**fields: Any) -> dict[str, Any]:
    return {"title": "Nokia style look for Snake", "type": "feature-plan", "branch": "ai/nokia-look", "plan": PLAN,
            "created_at": at(7200), "updated_at": at(300), **fields}


def run(**fields: Any) -> dict[str, Any]:
    return {"id": "run", "action": "execute", "title": "Build Nokia style look for Snake", "started": NOW - 754, "ended": NOW - 30, "running": False,
            "exit_code": 1, "progress": {"machines": ["MacBook-Air-6"], "models": ["qwen3-coder"]}, **fields}


def live(**fields: Any) -> dict[str, Any]:
    return run(running=True, ended=None, exit_code=None, idle=2, progress={"machines": ["MacBook-Air-6"], "models": ["qwen3-coder"], "stage": "implement",
               "step": 2, "total": 3, "activity": "Drawing the snake and food as squares"}, **fields)


APPROVED = job(status="planned", approved=True)
oversight.approve(APPROVED, "person", None, at(800))

# Each state: its name, the job file, the run if there is one, and `free_ai` when the job is limited to an AI this computer lacks.
# And what a person should find there, decided apart from the code: the one colour it has everywhere (`tone`), the step it is on (`step`), what its reason must mention
# (`says`), and what it must not be called or offer, because it is untrue or would only fail again (`never`).
WORKER = {"worker_pid": os.getpid(), "worker_host": socket.gethostname()}
STATES: dict[str, dict[str, Any]] = {
    "planning": {"name": "Planning", "tone": "working", "step": "Plan", "job": job(status="planning", plan={}, **WORKER), "run": live(action="revise", title="Plan Nokia style look")},
    "approve": {"name": "Plan ready to approve", "tone": "attention", "step": "Plan", "says": "approve", "job": job(status="planned")},
    "question": {"name": "The AI has a question", "tone": "attention", "says": "dark mode", "job": job(status="human-needed", human_clarification_question="Should the game keep its colours in dark mode?")},
    "no-free-ai": {"name": "Free AI only, and none is ready", "tone": "attention", "says": "no free model", "never": ["Approve & build", "Approve plan", "Start"], "job": job(status="planned", allowed_models=FREE_MODELS), "free_ai": FREE_AI},
    "building": {"name": "Building", "tone": "working", "step": "Build", "job": job(status="executing", completed_tasks=[0], **WORKER), "run": live()},
    "waiting-answer": {"name": "A run waiting for an answer", "tone": "attention", "never": ["View progress"], "job": job(status="executing", completed_tasks=[0], **WORKER), "run": live(waiting=True)},
    "stopping": {"name": "Stopping", "tone": "plain", "never": ["Stop"], "job": job(status="executing", completed_tasks=[0], **WORKER), "run": live(stopping=True)},
    "paused": {"name": "Paused by you", "tone": "plain", "step": "Build", "says": "1 of 3 tasks", "job": job(status="human-needed", completed_tasks=[0], paused_by_user={"run_id": "run-paused", "at": NOW - 30, "action": "execute"},
               ai_modified_files=["Board.swift"]), "run": run(stopped=True, stop_reason="user", exit_code=-15)},
    "interrupted": {"name": "Interrupted", "tone": "attention", "step": "Build", "says": "unexpectedly", "job": job(status="executing", completed_tasks=[0], ai_modified_files=["Board.swift"]),
                    "run": run(stopped=True, stop_reason="lost", exit_code=-9)},
    "start-failed": {"name": "No computer could take the job", "tone": "attention", "says": "MacBook-Air-6: none of the AI models",
                     "never": ["Approved", "Pending approval", "Planned", "Start", "Resume"], "job": {**APPROVED, "no_computer": {"at": NOW - 30,
                     "reason": schedule_job.why_no_computer([({"name": "MacBook-Air-6"}, "No compatible models found on machine MacBook-Air-6 (machine models: none).")])}},
                     "run": run(action="approve", error_summary="RuntimeError: No eligible machines available for scheduling.")},
    "start-crashed": {"name": "The build failed as it started", "tone": "attention", "says": "settings\\.json",
                      "never": ["Approved", "Pending approval", "Planned", "Ready to build", "Start", "Resume"], "job": {**APPROVED, "start_failed": {"at": NOW - 30}},
                      "run": run(action="approve", error_summary="json.decoder.JSONDecodeError: settings.json is empty: line 1 column 1 (char 0)")},
    "crashed": {"name": "Orchestrator hit an error", "tone": "attention", "says": "settings\\.json", "job": job(status="executing", completed_tasks=[0], ai_modified_files=["Board.swift"]),
                "run": run(error_summary="json.decoder.JSONDecodeError: settings.json is empty: line 1 column 1 (char 0)")},
    "tests-failed": {"name": "Tests failed", "tone": "failed", "step": "Verify", "says": "2 tests failed: testScoreIsShown|tests? didn.t pass", "job": job(status="debugging", test_status="failed", completed_tasks=[0, 1, 2], ai_modified_files=["Board.swift"]),
                     "run": run(action="test", result={"headline": "2 tests failed", "details": ["testScoreIsShown", "testBoardIsGreen"]})},
    "tests-cut-off": {"name": "Tests failing, and a fix was cut short", "tone": "failed", "step": "Verify", "says": "test", "job": job(status="debugging", test_status="failed",
                      debug_phase="implement", completed_tasks=[0, 1, 2], ai_modified_files=["Board.swift"])},
    "build-failed": {"name": "Build failed", "tone": "failed", "step": "Build", "says": "Cell|doesn.t build", "job": job(status="debugging", test_status="build-failed", completed_tasks=[0], ai_modified_files=["Board.swift"],
                     last_error="Board.swift:14: error: cannot find 'Cell' in scope"), "run": run(action="build", result={"headline": "Build failed"},
                     error_summary="Board.swift:14: error: cannot find 'Cell' in scope")},
    "review": {"name": "Ready to review", "tone": "done", "step": "Decide", "says": "ready", "job": job(status="review-needed", completed_tasks=[0, 1, 2], ai_modified_files=["Board.swift", "Snake.swift"]),
               "run": run(exit_code=0, result={"headline": "3 tasks built"})},
    "completed": {"name": "Finished", "tone": "done", "job": job(status="completed", completed_tasks=[0, 1, 2], ai_modified_files=["Board.swift"]),
                  "run": run(exit_code=0, result={"headline": "3 tasks built"})},
}


def collect(states: dict[str, dict[str, Any]] = STATES) -> dict[str, Any]:
    """What the real server answers for each state's job file: {key: {"name", "job": the job page's data, "listed": Home's row, "run"}}."""
    from orchestrator import free_ai, job_runs
    from orchestrator.web import server as ui
    out: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp) / "project"
        jobs = root / ".orchestrator" / "jobs"
        jobs.mkdir(parents=True)
        (root / ".orchestrator" / "project.json").write_text(json.dumps({"project_name": "Snake", "scheme": "Snake"}))
        for key, state in states.items():
            (jobs / f"{key}.json").write_text(json.dumps({"job_id": key, **state["job"]}))
            if (ran := state.get("run")) and not ran["running"]:
                job_runs.record(root / ".orchestrator", {**ran, "id": f"run-{key}", "job": key})
        without = {key: s["free_ai"] for key, s in states.items() if s.get("free_ai")}
        with patch.dict(os.environ, {"ORCHESTRATOR_USER_STATE_DIR": str(Path(tmp) / "home")}), \
                patch.object(free_ai, "missing", side_effect=lambda job, root: without.get(job.get("job_id"))):
            server = ui.UIServer(("127.0.0.1", 0), root, token="gallery")
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            try:
                def get(path: str) -> Any:
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
                    conn.request("GET", path, headers={"Authorization": "Bearer gallery"})
                    res = conn.getresponse()
                    body = res.read()
                    conn.close()
                    if res.status != 200:
                        raise RuntimeError(f"{path}: {res.status} {body[:300]!r}")
                    return json.loads(body)
                app = get("/api/state")
                listed = {j["id"]: j for j in get("/api/jobs")["jobs"]}
                for key, state in states.items():
                    ran = {**state["run"], "id": f"run-{key}", "job": key} if state.get("run") else None
                    out[key] = {**{k: state[k] for k in ("name", "tone", "step", "says", "never") if k in state}, "job": get(f"/api/jobs/{key}"), "listed": listed.get(key), "run": ran}
            finally:
                server.sessions.stop_all()
                server.shutdown()
                server.server_close()
    return {"app": app, "states": out, "now": NOW}


# Before the app's scripts: answers come from the saved ones, and nothing repeats, so the page holds still.
BEFORE = """window.GALLERY = %s;
window.fetch = async (url) => { const body = GALLERY.answer ? GALLERY.answer(url) : await new Promise(() => {}); return new Response(JSON.stringify(body ?? { error: "Not in the gallery" }), { status: body ? 200 : 404, headers: { "Content-Type": "application/json" } }); };
window.setInterval = () => 0; Date.now = () => GALLERY.now * 1000;"""
STYLE = """body.gallery { display: block; overflow: auto; height: auto; }
.gallery-main { max-width: 760px; margin: 0 auto; padding: var(--space-4) var(--space-3); display: grid; gap: var(--space-7); }
.gallery-head { display: flex; justify-content: space-between; align-items: center; }
.gallery-state { display: grid; gap: var(--space-3); min-width: 0; }
.gallery-item { margin: 0; min-width: 0; }
.gallery-item dialog { position: static; margin: 0; max-width: 100%; box-shadow: none; }
.gallery-item > figcaption { margin-bottom: var(--space-1); }"""


def page(data: dict[str, Any]) -> str:
    """The app's own index.html with its own styles and scripts put inside it, so the gallery is one file that opens anywhere."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = re.sub(r"<script\s+src=\"https?://[^>]*></script>|<link[^>]*href=\"https?://[^>]*>", "", html)
    in_script = lambda text: text.replace("</script", "<\\/script").replace("<!--", "<\\!--")
    styles = (STATIC / "style.css").read_text(encoding="utf-8") + STYLE
    html = re.sub(r'<link rel="stylesheet" href="style\.css">', lambda _: f"<style>{styles}</style>", html)
    saved = json.dumps(data).replace("</", "<\\/").replace("<!--", "<\\!--")
    first = f"<script>{BEFORE % saved}</script>"
    html = re.sub(r'<script src="([\w-]+\.js)"></script>', lambda m: f"<script>{in_script((STATIC / m[1]).read_text(encoding='utf-8'))}</script>", html)
    html = html.replace("<head>", f"<head>{first}", 1)
    last = in_script((ROOT / "tests/ui_gallery.js").read_text(encoding="utf-8"))
    return html.replace("</body>", f"<script>{last}</script></body>", 1)


WIDTHS = {"phone": 390, "desktop": 1280}


def run_js(chrome: Any, expression: str) -> Any:
    """What `expression` gives on the open page, waiting for it when it is a promise."""
    reply = chrome.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, session=True, timeout=60)
    if reply.get("exceptionDetails"):
        raise RuntimeError(json.dumps(reply["exceptionDetails"])[:1000])
    return reply["result"].get("value")


def look(html: Path, browser: str, pictures: Path | None = None) -> dict[tuple[str, str], list[list[str]]]:
    """Open the gallery at each width and theme: {(width, theme): [[state, place, rule, what], …]}, what galleryCheck found wrong."""
    from orchestrator import ux_review
    found = {}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile, ux_review.Browser(browser, profile, settle=0) as chrome:
        evaluate = partial(run_js, chrome)
        for size, width in WIDTHS.items():
            for theme in ("light", "dark"):
                chrome.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": size == "phone"}, session=True)
                chrome.call("Page.navigate", {"url": f"{html.as_uri()}?theme={theme}"}, session=True)
                deadline = time.time() + 60
                while (ready := evaluate(f"location.search === '?theme={theme}' && innerWidth === {width} ? window.galleryReady ?? null : null")) is None:
                    if time.time() > deadline:
                        raise RuntimeError("the gallery did not finish drawing")
                    time.sleep(0.1)
                if ready is not True:
                    raise RuntimeError(f"the gallery could not be drawn: {ready}")
                found[size, theme] = evaluate("galleryCheck()")
                if pictures:
                    height = evaluate("Math.ceil(document.documentElement.scrollHeight)")
                    data = chrome.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True,
                                       "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}}, session=True, timeout=60)["data"]
                    (pictures / f"gallery-{size}-{theme}.png").write_bytes(base64.b64decode(data))
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--out", default=str(ROOT / ".orchestrator/output/ui-gallery"), help="folder to write to")
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / "gallery.html"
    target.write_text(page(collect()), encoding="utf-8")
    print(target)
    from orchestrator import ux_review
    if not (browser := ux_review.find_browser()):
        print("No Chrome, Chromium or Edge found, so no pictures were taken.")
        return
    for (size, theme), problems in look(target, browser, out).items():
        print(f"{size}, {theme}: {out / f'gallery-{size}-{theme}.png'}")
        for state, place, rule, what in problems:
            print(f"  {state} ({place}): {rule}: {what}")


if __name__ == "__main__":
    main()
