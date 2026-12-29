"""What an AI tool may change while it works: one policy for every provider, enforced by the operating system.

Each AI command line has its own idea of permissions (Claude Code asks, Codex sandboxes itself, Antigravity, OpenCode and
Poolside run with an auto-approve flag). Left to those, moving a job from one model to another changed what it could touch.
So the operation decides, not the provider, and every call is started inside the same boundary:

    READ    discovery, planning, review, verification: the project is read-only
    BUILD   building and debugging: the project (its working tree) can be written

In both, an agent may write to temporary folders and to the hidden folders in which tools keep their own state and caches.
Never to anything else in the home folder, to another project or worktree, to git's hooks and settings (they run code
later, outside this boundary), to credentials and shell startup files, or to Orchestrator's own records, whose secrets
can't be read either. Files a caller protects (references, a mockup job's project) are refused last, so nothing reopens them.

YOLO is not part of this. It decides who answers questions, and an AI tool's auto-approve flag decides whether it stops to
ask; neither is an input here, so neither can widen what is allowed.

When this computer has no sandbox to enforce it with, a tool whose own controls are as strict is used instead
(`native`), and any other is refused with `Unenforceable`, which says what to install. What isn't covered is said in docs/security.md:
the network stays open, and MCP servers that run as separate services are outside the boundary.
"""
from __future__ import annotations

import functools
import os
import platform
import shutil
import subprocess
from pathlib import Path

from orchestrator import agent_servers, job_scope

READ, BUILD = "read", "build"
_BUILDING_ROLES = {"builder", "debugger"}

# In the home folder, what holds credentials, runs code at sign-in or decides what a later agent may do.
_HOME_PROTECTED = (
    ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker/config.json", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ".gitconfig", ".config/git", ".config/gh", ".config/gcloud", ".config/opencode", ".config/kilo", ".claude/settings.json",
    ".claude/settings.local.json", ".codex/config.toml", ".zshrc", ".zprofile", ".zshenv", ".zlogin", ".bashrc", ".bash_profile",
    ".bash_login", ".profile", "Library/LaunchAgents",
)
_HOME_VISIBLE_CACHES = ("Library", "go")  # tool state that isn't in a hidden folder
_STATE_SECRETS = ("ui_token", "ui_sign_ins.json", "machine.json", "pool_secret")
_RUNTIME_SECRETS = ("config/settings.json", ".env")
TEXT_ONLY = ("ollama run ", "ollama_generate.py")
_CODEX_AUTO = (" --approve-for-me", " --full-auto")


# Tools that hand their work to a service of their own, started outside the boundary, with no way to turn that off. What the
# service writes isn't stopped (seen with Hermes 0.22: a reviewer's call changed the project and the home folder).
_OUTSIDE = {"hermes"}


class Unenforceable(RuntimeError):
    """This AI tool can't be held to the job's permissions on this computer. Another one may be."""


def operation(role: str | None) -> str:
    """What a call in `role` may do. An unknown role reads only."""
    return BUILD if role in _BUILDING_ROLES else READ


def _git_dirs(workspace: Path) -> list[Path]:
    """The workspace's git folder, and the one it shares with the project when it is a worktree. Read from git's own files."""
    dot = next((d / ".git" for d in (workspace, *workspace.parents) if (d / ".git").exists()), None)
    if dot is None or dot.is_dir():
        return [dot] if dot else []
    try:
        own = (dot.parent / dot.read_text(encoding="utf-8").partition("gitdir:")[2].strip()).resolve()
        shared = own / "commondir"
        return [own, (own / shared.read_text(encoding="utf-8").strip()).resolve()] if shared.is_file() else [own]
    except OSError:
        return []


def _other_projects(workspace: Path) -> list[Path]:
    """Projects Orchestrator knows here, apart from this one: outside the home folder nothing else would cover them."""
    from orchestrator.project_config import load_recent_projects
    found = []
    for entry in load_recent_projects(prune_missing=False).get("projects") or []:
        root = entry.get("root") or entry.get("path") if isinstance(entry, dict) else entry
        if root and (path := Path(str(root)).expanduser().resolve()) != workspace and path not in workspace.parents:
            found.append(path)
    return found


def runtimes(workspace: Path) -> list[Path]:
    """Where Orchestrator keeps this project's records: in the workspace, and in the project it is a worktree of."""
    found = [workspace / ".orchestrator", *(g.parent / ".orchestrator" for g in _git_dirs(workspace) if g.name == ".git")]
    if explicit := os.environ.get("ORCHESTRATOR_RUNTIME_DIR"):
        found.append(Path(explicit))
    return found


def _files_in(folder: Path, limit: int = 300) -> list[Path]:
    """The files under `folder`, or `folder` itself when it is one."""
    if folder.is_file():
        return [folder]
    found = []
    for where, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ("virtenv", "logs")]  # bulky, and no sign-in is there
        found += [Path(where, n) for n in names]
        if len(found) >= limit:
            break
    return found[:limit]


def _cloud_model(home: Path) -> bool:
    """Whether an AI tool here gets its models through a cloud account (Bedrock, Vertex), which takes that account's sign-in."""
    said = " ".join(k for k, v in os.environ.items() if v and k.startswith("CLAUDE_CODE_USE_"))
    for path in (home / ".claude/settings.json", home / ".config/opencode/opencode.json", home / ".config/opencode/opencode.jsonc"):
        try:
            said += path.read_text(encoding="utf-8")
        except OSError:
            continue
    return any(word in said.lower() for word in ("bedrock", "vertex", "foundry", "azure"))


def credentials(home: Path, program: str = "") -> list[Path]:
    """Sign-ins in the home folder that an agent's work never needs, so it can't read them. Package managers' own files (`.npmrc`,
    `.pypirc`, Docker's) aren't here: they read them to install anything at all."""
    found = [p for name in (".gnupg/private-keys-v1.d", ".kube", ".netrc", ".git-credentials") for p in _files_in(home / name)]
    ssh = home / ".ssh"
    plain = ("config", "known_hosts", "authorized_keys", "agent")
    found += [p for p in _files_in(ssh) if p.suffix != ".pub" and not p.name.startswith(plain)] if ssh.is_dir() else []
    if program != "copilot":  # it can sign in with GitHub's
        found += _files_in(home / ".config" / "gh" / "hosts.yml")
    if not _cloud_model(home):
        found += [p for name in (".aws", ".azure", ".config/gcloud") for p in _files_in(home / name)]
    return found


def project_keys(workspace: Path) -> list[Path]:
    """The project's files that look like keys or passwords and that git ignores, and any `.env`. Others may be the code being worked on:
    a new `token.py` has to be readable to be reviewed."""
    from orchestrator import project_scan
    found = []
    for which in (["--ignored", "--exclude-standard"], ["--exclude-standard", "--", ":(glob)**/.env", ":(glob)**/.env.*"]):
        try:
            done = subprocess.run(["git", "ls-files", "-z", "--others", *which], cwd=workspace, capture_output=True, text=True, errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError):
            return project_scan.secret_files(workspace) or []
        if done.returncode != 0:
            return project_scan.secret_files(workspace) or []
        found += [workspace / name for name in done.stdout.split("\0") if project_scan.SECRET_NAME.search(Path(name).name)
                  and not set(Path(name).parts) & project_scan.SKIP_DIRS]
    return found


def boundary(op: str, workspace: Path, protect: list[Path] | None = None, reports: list[Path] | None = None) -> job_scope.Boundary:
    """The rules for one call, in the order they apply: a later rule wins over an earlier one. `reports` are single files among
    Orchestrator's records that this call was asked to write; only building may have them."""
    from orchestrator.project_config import user_state_dir
    workspace, home, state = workspace.resolve(), Path.home().resolve(), user_state_dir()
    git = _git_dirs(workspace)
    records = runtimes(workspace)
    rules = job_scope.Boundary(home=home, caches=[home / name for name in _HOME_VISIBLE_CACHES])
    rules.deny += [home / name for name in _HOME_PROTECTED] + [state, *_other_projects(workspace)]
    if op == BUILD:
        rules.allow += [workspace, *git]
        rules.deny_after += [workspace / ".worktrees", *records]
        rules.deny_after += [g / name for g in git for name in ("hooks", "config", "config.worktree")]
    else:
        rules.deny_after += [workspace, *git]
    # Not a missing `.orchestrator`: an empty one would make this folder look like a project.
    rules.reserved += [home / name for name in _HOME_PROTECTED if "/" in name]
    if op == BUILD:
        rules.reserved += [workspace / ".worktrees", *(g / name for g in git for name in ("hooks", "config.worktree"))]
    rules.deny_after += [Path(p) for p in protect or []]
    rules.files += (reports or []) if op == BUILD else []
    rules.unreadable += [state / name for name in _STATE_SECRETS] + [r / name for r in records for name in _RUNTIME_SECRETS]
    return rules


@functools.lru_cache(maxsize=4)
def _has_standalone(program: str, changed: float) -> bool:
    """Whether this OpenCode has `--standalone`; asked again when the program changes. When it can't say, it's taken to have it:
    an unknown flag fails the call, a missing one would leave the work outside the boundary."""
    try:
        done = subprocess.run([program, "run", "--help"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return True
    return done.returncode != 0 or "--standalone" in (done.stdout or "") + (done.stderr or "")


def _opencode_standalone() -> str:
    """Without this flag, `opencode run` hands the work to a background service that was started outside the boundary, and the
    service's writes are not stopped. Versions that don't have it do the work themselves."""
    from orchestrator.ai_providers import tool_path
    program = shutil.which("opencode", path=tool_path())
    return " --standalone" if not program or _has_standalone(program, os.path.getmtime(program)) else ""


def _kilo_standalone() -> str:
    """Pass `--standalone` to `kilo run` when the installed Kilo CLI supports it so work stays inside the sandbox."""
    from orchestrator.ai_providers import tool_path
    program = shutil.which("kilo", path=tool_path())
    if not program:
        return ""
    try:
        done = subprocess.run([program, "run", "--help"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return " --standalone" if done.returncode == 0 and "--standalone" in (done.stdout or "") + (done.stderr or "") else ""


def _inside(command: str) -> str:
    """`command` ready to run inside the boundary: the work done by the process we confine, and no sandbox within it."""
    if "codex exec" in command:
        # macOS refuses a sandbox inside another, so Codex couldn't even read the project. The boundary replaces its own.
        for flag in _CODEX_AUTO:
            command = command.replace(flag, "")
        return command.replace("codex exec", "codex exec --dangerously-bypass-approvals-and-sandbox", 1)
    if "opencode run" in command:
        return command.replace("opencode run", f"opencode run{_opencode_standalone()}", 1)
    if "kilo run" in command:
        return command.replace("kilo run", f"kilo run{_kilo_standalone()}", 1)
    return command


def _program(command: str) -> str:
    return command.rsplit(" | ", 1)[-1].split(" ", 1)[0]


def native(command: str, op: str, protect: list[Path] | None = None) -> str:
    """`command` held by the tool's own controls, for a computer with no sandbox. Raises when they aren't as strict."""
    from orchestrator import local_references
    program = _program(command)
    if program == "codex" and (op == READ or not protect):
        return local_references.confined_codex(command, list(protect or []), builds=op == BUILD)
    if program == "claude" and (op == READ or not protect):
        return command  # print mode refuses writes, and commands, that its permission mode doesn't allow
    raise Unenforceable(
        f"{program} can't be kept {'read-only' if op == READ else 'inside the project'} on this computer. "
        f"{job_scope.SANDBOX_HELP} Claude Code and Codex can also do this work with their own limits. Nothing was started.")


def enforce(command: str, role: str | None, workspace: Path, protect: list[Path] | None = None,
            reports: list[Path] | None = None, private: list[Path] | None = None) -> str:
    """`command` limited to what `role` may do in `workspace`, and kept from reading `private` files. Raises `Unenforceable`
    rather than run it with more."""
    if any(name in command for name in TEXT_ONLY):
        return command  # it answers in text: no tools, nothing to hold back
    op = operation(role)
    if (program := _program(command)) in _OUTSIDE:
        raise Unenforceable(f"{program.capitalize()} does its work in a background service that can't be kept inside the project. Nothing was started.")
    command, hidden, why = agent_servers.hold(command, program, workspace, read_only=(op == READ))
    if why:
        raise Unenforceable(f"{program.capitalize()} can't be kept to the MCP servers a job may use: {why}. Nothing was started.")
    if not job_scope.sandbox_tool():
        if private:
            raise Unenforceable(f"The project's keys can't be kept from an AI tool on this computer. {job_scope.SANDBOX_HELP}")
        return native(command, op, protect)
    rules = boundary(op, workspace, protect, reports)
    rules.unreadable += [*hidden, *credentials(rules.home, program), *(Path(p) for p in private or [])]
    if op == READ and private is None:  # building may need them, to run the project
        rules.unreadable += project_keys(workspace.resolve())
    return job_scope.confine(_inside(command), rules)


def enforceable(program: str, role: str | None) -> bool:
    """Whether `program` can be held to `role`'s permissions on this computer, for choosing a model before starting one."""
    return program not in _OUTSIDE and (bool(job_scope.sandbox_tool()) or program in ("claude", "codex", "ollama"))


def environment(env: dict[str, str]) -> dict[str, str]:
    """`env` with git pushes turned off: publishing is Orchestrator's own, authorized step, never an agent's. A push in a
    call ends with git's error instead of changing the remote. A push to a folder on this computer is left alone: projects' own
    tests do that, and the boundary decides where it can write."""
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    out = dict(env)
    for prefix in ("https://", "http://", "ssh://", "git://", "git@"):
        out[f"GIT_CONFIG_KEY_{count}"] = "url.orchestrator-publishes-for-agents://.pushInsteadOf"
        out[f"GIT_CONFIG_VALUE_{count}"] = prefix
        count += 1
    out["GIT_CONFIG_COUNT"] = str(count)
    return out


def build_note(role: str | None, workspace: Path) -> str:
    """What a builder must know to compile Swift inside the boundary: macOS refuses the sandbox Swift's tools start for package
    manifests and plugins, so a plain `swift build` fails there. Empty for other work, projects and systems."""
    if operation(role) != BUILD or platform.system() != "Darwin" or not job_scope.sandbox_tool():
        return ""
    if not any(next(workspace.glob(pattern), None) for pattern in ("Package.swift", "*/Package.swift", "*.xcodeproj", "*/*.xcodeproj", "*.xcworkspace")):
        return ""
    return ("\n\nIn this session, run Swift builds without their own sandbox, which can't start inside this one: `swift build --disable-sandbox` "
            "(also `swift test` and `swift run`), and for `xcodebuild` add `-IDEPackageSupportDisableManifestSandbox=YES "
            "-IDEPackageSupportDisablePluginExecutionSandbox=YES`. \"sandbox_apply: Operation not permitted\" means a flag is missing, "
            "not that the code is wrong. Don't put these flags in the project's files.\n")
