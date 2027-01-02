#!/usr/bin/env python3
"""Publish a shareable preview of a web project's branch on a Firebase Hosting preview channel.

A project with no Firebase setup needs none from the person: its first publish creates a free Firebase project for it (the
id is kept in .orchestrator/output/firebase-project.json), and the hosting settings are written in the temporary copy only.

It checks out the branch's latest commit in a temporary worktree (your checkout and uncommitted work are left alone), runs the
project's build if it has one, and deploys it to a channel named after the branch, which expires after 7 days. The link is
saved in .orchestrator/output/previews/ so App delivery can list it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from orchestrator import worktrees

EXPIRES = "7d"


def channel_name(branch: str) -> str:
    """A Firebase channel id for a branch: lowercase letters, digits and dashes, short enough for the preview URL."""
    slug = re.sub(r"[^a-z0-9]+", "-", branch.lower()).strip("-")[:36].strip("-")
    return slug or "preview"


CREATED = Path(".orchestrator") / "output" / "firebase-project.json"
OUTPUT_FOLDERS = ("dist", "build", "out", "public")


def recorded_project(root: Path, config: dict[str, Any]) -> str:
    """The Firebase project this app already has: the person's own setting first, then the one a publish created."""
    if config.get("firebase_project"):
        return str(config["firebase_project"])
    try:
        found = str(json.loads((root / ".firebaserc").read_text(encoding="utf-8")).get("projects", {}).get("default") or "")
    except (OSError, ValueError, AttributeError):
        found = ""
    if found:
        return found
    try:
        return str(json.loads((root / CREATED).read_text(encoding="utf-8")).get("project") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def new_project_id(root: Path) -> str:
    """The id a first publish creates: the app's name plus a few characters from its first commit, so every computer with
    this repository arrives at the same one. Firebase ids are 6-30 lowercase letters, digits and dashes, a letter first."""
    name = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")
    name = re.sub(r"^[^a-z]+", "", name)[:23].strip("-") or "app"
    first = subprocess.run(["git", "rev-list", "--max-parents=0", "HEAD"], cwd=root, capture_output=True, text=True)
    seed = first.stdout.split()[0] if first.returncode == 0 and first.stdout.split() else str(root)
    return f"{name}-{hashlib.sha256(seed.encode()).hexdigest()[:6]}"


def firebase_project(root: Path, config: dict[str, Any]) -> str:
    return recorded_project(root, config) or new_project_id(root)


def has_hosting(root: Path) -> bool:
    """Whether publishing has hosting settings to use: the project's own, or ones it can write (hosting_settings). Only a
    firebase.json that can't be read stands in the way."""
    if not (root / "firebase.json").is_file():
        return True
    try:
        return isinstance(json.loads((root / "firebase.json").read_text(encoding="utf-8")), dict)
    except (OSError, ValueError):
        return False


def hosting_settings(folder: Path) -> None:
    """Give the temporary copy hosting settings when the project has none. Raises ValueError when there's nothing safe to
    publish: the top folder is only published for a plain static site, never a project that should have been built."""
    path = folder / "firebase.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if settings.get("hosting"):
        return
    public = next((name for name in OUTPUT_FOLDERS if (folder / name / "index.html").is_file()), "")
    if not public and not (folder / "package.json").is_file() and (folder / "index.html").is_file():
        public = "."
    if not public:
        raise ValueError(f"No built site to publish: there's no index.html in {', '.join(OUTPUT_FOLDERS)}. "
                         "Set preview_build_command in .orchestrator/project.json.")
    settings["hosting"] = {"public": public, "ignore": ["firebase.json", "**/.*", "**/node_modules/**"],
                           "rewrites": [{"source": "**", "destination": "/index.html"}]}
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def create_project(root: Path, project: str) -> bool:
    """Create the app's Firebase project and remember it. One that is already in this account is used as it is."""
    print(f"Creating a free Firebase project for this app: {project}", flush=True)
    made = subprocess.run(["firebase", "projects:create", project, "--display-name", project[:30], "--non-interactive"], capture_output=True, text=True)
    if made.returncode != 0:
        listed = subprocess.run(["firebase", "projects:list", "--json"], capture_output=True, text=True)
        if f'"{project}"' not in listed.stdout:
            print((made.stdout + made.stderr)[-2000:])
            print("❌ Firebase couldn't create the project. Sign in with: firebase login. If your account is at its project "
                  "limit, set firebase_project in .orchestrator/project.json to one you have.")
            return False
    # Its default site: already there for most new projects, so a refusal here is fine and the deploy says if it isn't.
    subprocess.run(["firebase", "hosting:sites:create", project, "--project", project, "--non-interactive"], capture_output=True, text=True)
    (root / CREATED).parent.mkdir(parents=True, exist_ok=True)
    (root / CREATED).write_text(json.dumps({"project": project}), encoding="utf-8")
    return True


def build_commands(folder: Path, config: dict[str, Any]) -> list[list[str]]:
    """The project's own build: `preview_build_command` from project.json, else `npm run build` when package.json has one."""
    if config.get("preview_build_command"):
        return [["/bin/sh", "-c", str(config["preview_build_command"])]]
    try:
        scripts = json.loads((folder / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return []
    if "build" not in scripts:
        return []
    install = ["npm", "ci"] if (folder / "package-lock.json").is_file() else ["npm", "install"]
    return [install, ["npm", "run", "build"]]


def preview_url(deploy_output: str) -> tuple[str, str]:
    """(url, expireTime) from `firebase hosting:channel:deploy --json`."""
    data = json.loads(deploy_output[deploy_output.index("{"):])
    for site in (data.get("result") or {}).values():
        if isinstance(site, dict) and site.get("url"):
            return site["url"], site.get("expireTime") or ""
    raise ValueError(data.get("error") or "no preview URL in Firebase's reply")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def answers(url: str, tries: int = 5, wait: float = 2.0) -> bool:
    """Whether the published link opens. A new channel can take a few seconds."""
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=10) as reply:
                return reply.status < 400
        except (OSError, ValueError):
            if attempt + 1 < tries:
                time.sleep(wait)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--root", default=os.environ.get("ORCHESTRATOR_PROJECT_ROOT") or os.getcwd())
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        config = json.loads((root / ".orchestrator" / "project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}

    project = recorded_project(root, config)
    if shutil.which("firebase") is None:
        print("❌ The Firebase CLI isn't installed. Install it with: npm install -g firebase-tools, then sign in with: firebase login")
        return 1
    if not has_hosting(root):
        print("❌ This project's firebase.json can't be read. Fix it, or delete it and publish again.")
        return 1
    try:
        commit = git(root, "rev-parse", "--short", args.branch)
        subject = git(root, "log", "-1", "--format=%s", args.branch)
    except subprocess.CalledProcessError:
        print(f"❌ There's no branch called {args.branch} in this repository.")
        return 1

    channel = channel_name(args.branch)
    print(f"Previewing {args.branch} at {commit}: {subject}")
    with worktrees.scratch(root, args.branch, prefix="orchestrator-preview-") as folder:
        for command in build_commands(folder, config):
            print(f"$ {' '.join(command)}", flush=True)
            if subprocess.run(command, cwd=folder).returncode != 0:
                print(f"❌ The build failed ({' '.join(command)}). Fix the error above, or set preview_build_command in .orchestrator/project.json.")
                return 1
        try:
            hosting_settings(folder)
        except ValueError as exc:
            print(f"❌ {exc}")
            return 1
        if not project:  # only once there's something to publish
            project = new_project_id(root)
            if not create_project(root, project):
                return 1
        print(f"Deploying to the Firebase preview channel '{channel}' ({EXPIRES})…", flush=True)
        deploy = subprocess.run(["firebase", "hosting:channel:deploy", channel, "--project", project, "--expires", EXPIRES, "--json"],
                                cwd=folder, capture_output=True, text=True)
        try:
            url, expires = preview_url(deploy.stdout)
        except ValueError as exc:
            print(deploy.stdout[-2000:] + deploy.stderr[-2000:])
            hint = " Sign in with: firebase login" if "auth" in (deploy.stdout + deploy.stderr).lower() else ""
            print(f"❌ Firebase didn't publish the preview: {exc}.{hint}")
            return 1

    if not answers(url):  # a link that doesn't open is never offered; the last one that did is kept
        print(f"❌ Firebase published {url}, but it doesn't open. Publish again in a minute.")
        return 1

    out = root / ".orchestrator" / "output" / "previews"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{channel}.json").write_text(json.dumps({"branch": args.branch, "commit": commit, "subject": subject, "url": url,
                                                      "expires": expires, "channel": channel, "at": time.time()}, indent=2))
    print(f"✅ Preview ready: {url}")
    if expires:
        print(f"   It expires {expires[:10]}. Publish again to refresh it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
