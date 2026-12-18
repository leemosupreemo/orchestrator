"""Which shell commands actually retrieve source content, and of which files.

A command that succeeded proves only that it ran. `test -f a.py`, `ls a.py` and `stat a.py` succeed when a file exists and show
nothing of what is in it, so they are discovery. A command counts as inspection when it hands back what is in a file: `cat`,
`sed -n`, `head`, `tail`, a search that prints matching lines from named files, `git show` of a file. Anything not recognized
here is not counted: unknown means uncertain. Pure string work on the command text; nothing is run.
"""
from __future__ import annotations

import posixpath
import shlex

_BREAKS = set("();|&")
_WRITES = {">", ">>", ">|", "&>", ">&", "<&", "<<", "<<<"}       # their next word is a target or a heredoc tag, not a file read
_WRAPPERS = {"command", "time", "nice", "env"}
_PLAIN = {"cat", "head", "tail", "nl", "bat", "batcat", "less", "more", "tac"}
_PLAIN_VALUE = {"-n", "-c", "--lines", "--bytes"}                  # options whose value follows as its own word
_SEARCH = {"grep", "egrep", "fgrep", "rg", "ag", "ack"}
_SEARCH_VALUE = {"-g", "--glob", "-t", "-T", "--type", "--type-not", "-A", "-B", "-C", "-m", "--max-count", "--max-depth",
                 "-j", "--include", "--exclude", "-d", "-D", "--context", "--after-context", "--before-context"}
_SEARCH_PATTERN = {"-e", "--regexp", "-f", "--file"}                # these supply the pattern, so no word is the pattern
_SEARCH_LISTS_ONLY = {"-l", "-L", "-c", "-q", "--count", "--files", "--files-with-matches", "--files-without-match",
                      "--quiet", "--silent", "--type-list"}
_GIT_NOT_CONTENT = {"--stat", "--name-only", "--name-status", "--numstat", "--shortstat", "--summary", "--check", "--raw",
                    "--compact-summary", "--dirstat"}


def _words(command: str) -> list[list[str]]:
    """The command as pipeline segments of plain words: operators split it, redirection targets are dropped, and a command
    whose quoting cannot be read at all yields nothing."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    segments: list[list[str]] = [[]]
    skip = False
    for tok in tokens:
        if skip:
            skip = False
        elif tok and set(tok) <= _BREAKS:
            segments.append([])
        elif tok in _WRITES or (tok.endswith(">") and tok[:-1].isdigit()):
            skip = True
            if segments[-1] and segments[-1][-1].isdigit():   # the file descriptor in `2>&1`
                segments[-1].pop()
        elif tok != "<":
            segments[-1].append(tok)
    return [s for s in segments if s]


def _paths(words: list[str]) -> list[str]:
    """The words that can name one file: no options, no globs, no revisions."""
    return [w for w in words if w and w != "-" and not w.startswith("-") and not set(w) & set("*?[]{}$`")]


def _positionals(args: list[str], valued: set[str]) -> list[str]:
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out += args[i + 1:]
            break
        if a in valued:
            i += 2
            continue
        if not a.startswith("-") or a == "-":
            out.append(a)
        i += 1
    return out


def _sed(args: list[str]) -> list[str]:
    if any(a == "--in-place" or (a.startswith("-") and not a.startswith("--") and "i" in a) or a.startswith("--in-place") for a in args):
        return []
    scripted = any(a in ("-e", "-f", "--expression", "--file") or (a.startswith("-") and not a.startswith("--") and a[-1] in "ef")
                   for a in args)
    pos = _positionals(args, {"-e", "-f", "--expression", "--file"})
    return pos if scripted else pos[1:]


def _awk(args: list[str]) -> list[str]:
    pos = _positionals(args, {"-F", "-v", "-f"})
    return pos if "-f" in args else pos[1:]


def _search(args: list[str]) -> list[str]:
    if any(a in _SEARCH_LISTS_ONLY for a in args):
        return []
    pos = _positionals(args, _SEARCH_VALUE | _SEARCH_PATTERN)
    return pos if any(a in _SEARCH_PATTERN for a in args) else pos[1:]


def _git(args: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    if i >= len(args):
        return "git", []
    return f"git {args[i]}", _git_files(args[i], args[i + 1:])


def _git_files(sub: str, rest: list[str]) -> list[str]:
    after_dashes = rest[rest.index("--") + 1:] if "--" in rest else []
    named = _positionals(rest, set())
    if sub == "grep":
        return [] if any(a in _SEARCH_LISTS_ONLY for a in rest) else after_dashes
    if any(a in _GIT_NOT_CONTENT for a in rest):
        return []
    if sub == "blame":
        return after_dashes or named
    if sub in ("diff", "log"):
        if sub == "log" and not any(a in ("-p", "--patch", "-L") or a.startswith("-L") for a in rest):
            return []
        return after_dashes or [a for a in named if ("/" in a or "." in a) and ".." not in a]
    if sub in ("show", "cat-file"):
        if sub == "cat-file" and "-p" not in rest:
            return []
        return [a.rpartition(":")[2] if ":" in a else a for a in named if ":" in a or "/" in a or "." in a]
    return []


def content_reads(command: str) -> list[str]:
    """One "Running: <program> <files>" line for each part of `command` that retrieves the content of named files."""
    found = []
    for words in _words(command):
        i = 0
        while i < len(words) and ("=" in words[i] and words[i].split("=", 1)[0].isidentifier() or words[i] in _WRAPPERS):
            i += 1
        argv = words[i:]
        if not argv:
            continue
        prog, args = posixpath.basename(argv[0]), argv[1:]
        if prog == "git":
            prog, files = _git(args)
        elif prog in _PLAIN:
            files = _positionals(args, _PLAIN_VALUE)
        elif prog == "sed":
            files = _sed(args)
        elif prog == "awk":
            files = _awk(args)
        elif prog in _SEARCH:
            files = _search(args)
        else:
            continue
        files = _paths(files)
        if files:
            found.append(f"Running: {prog} {' '.join(files)}")
    return found
