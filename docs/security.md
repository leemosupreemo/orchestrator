# Security and privacy

Orchestrator runs AI-written code, controls your computers and works on your repositories. This page says what protects
you today, and what doesn't. Details of the hosted service: [control plane](control-plane.md).

## Signing in

| Identity | How it works |
|---|---|
| Access token (the owner's key) | Printed in the local URL, kept in `~/.orchestrator/ui_token`. Anyone holding it can do everything. Delete the file and restart to change it. |
| Sign-in (Google, Apple, GitHub, email) | Only verified emails listed under **Configuration → Who can sign in**. Its own token, 30 days, only a hash stored, ends when the email is no longer allowed. |
| From the hosted app | A ticket for one computer, signed with that computer's secret, valid 2 minutes, usable once. |
| Computer to account | A machine secret in `~/.orchestrator/machine.json` (mode 600). The control plane also holds it, to check tickets and reports. |

Some actions are the owner's only. A member who tries one is refused, and the refusal is recorded in
`~/.orchestrator/audit.jsonl` with sign-ins, runs and setting changes (names and actions, never values).

## Pairing computers

- A computer belongs to one account at a time. Moving it (`orchestrator connect`) needs someone at its Terminal to agree
  and the new account to confirm. The old account's tickets stop at once and its sign-ins within seconds, unless its email
  is still allowed another way (**Who can sign in**, or the computer's git email). The new account can then open the
  computer's projects, jobs and logs.
- The hosted app's page on the same Mac may ask the local server whether Orchestrator is there, and may ask it to connect.
  It answers only that page's origin, only on a loopback address and never through a tunnel, and says nothing about whose
  the computer is. Because other accounts on the Mac can reach the port too, nothing changes until someone answers a box
  on the screen of whoever runs Orchestrator; closing it or not answering means no.
- A pairing code has 8 characters, lasts 10 minutes and can be claimed once; codes are rate limited per address.
- An enrollment token (remote setup over SSH, not yet offered in the app) lasts 15 minutes, works once, and only its hash
  is stored.
- Remove a computer in the hosted app to revoke it. It forgets its pairing at its next report.

## The web server

- Listens on `127.0.0.1` unless you pass `--host`. Don't bind to a public interface.
- Every API call needs a signed-in token, except signing in itself, a health proof and two one-time callbacks (opening
  from the Mac menu, connecting OpenRouter). Static files need none. Changes also need
  the app's own request header and an allowed origin, so another website can't act through your browser.
- The browser can only start a fixed set of actions. It never sends a command line.
- `--tunnel` publishes the server at an `https://…trycloudflare.com` address. Anyone with the address reaches the sign-in
  page; they still need to sign in.
- The sign-in cookie is `HttpOnly` and `SameSite=Strict`. It isn't marked `Secure`, because the same server also serves
  plain HTTP on this computer.

## What AI agents can do

What an agent may change depends on the work, not on which AI does it (`orchestrator/permissions.py`). Every AI tool is started
inside the same operating-system boundary (`sandbox-exec` on macOS, `bwrap` on Linux), on every computer and for every retry,
fallback and parallel task:

| Work | The project | Temporary folders and tools' own hidden folders | Everything else in your home folder, and other projects |
|---|---|---|---|
| Planning, review, verification, Ask AI | Read only | Can write | Read only |
| Building and debugging | Can write | Can write | Read only |

- **Never writable, building included:** references and other protected files, git's hooks and settings, credentials (`.ssh`, `.aws`,
  `.npmrc`, GitHub's sign-in and similar), shell startup files, and Orchestrator's own records (`~/.orchestrator` and the project's
  `.orchestrator`). One exception: a job with screens may write the one report file it is asked for. Orchestrator's sign-in tokens
  and the project's saved keys can't be read either.
- **Never readable, whatever the work:** private keys in `.ssh` and `.gnupg`, `.netrc`, `.git-credentials`, `.kube`, GitHub's sign-in file
  (`.config/gh/hosts.yml`, except for Copilot, which can use it), and `.aws`, `.azure` and `.config/gcloud`. Those last three stay readable when an AI
  tool here gets its models through a cloud account (Bedrock, Vertex, Azure).
- **The project's own keys:** planning, review and verification can't read files that look like keys or passwords and that git ignores,
  or any `.env` git doesn't track. Building can, because running the project may need them. Ask AI can't read any file that looks like one.
- **MCP servers and connected apps are off unless they are on a list** (`orchestrator/agent_servers.py`), because they act with their own
  sign-ins outside the file rules. Allowed: servers that look things up or work on this computer's files (Context7, Exa, SwiftLens, codebase-memory,
  Serena, OpenSpec, Superpowers, XcodeBuildMCP, REA). Mail, calendars, GitHub, analytics and everything else are off during a job and Ask AI.
  To allow one for a project, add its name to `"agent_mcp_servers": ["sentry"]` in `.orchestrator/config/settings.json`.
- **Without a sandbox** (Linux without `bwrap`), Claude Code and Codex run under their own limits where those are as strict. Other
  tools aren't started: another allowed model is used, or the job says what to install.
- **YOLO and a tool's auto-approve switch don't change any of this.** They decide who answers a question.
- **Publishing is Orchestrator's step.** `git push` to a network address from inside an agent's call fails.
- **Hermes is never started.** It hands its work to a background service of its own, outside the boundary, and has no switch for
  that. Another allowed model does the work.
- Text-only models (Ollama) have no tools, so there is nothing to confine.
- The Gemini command line is also given a read-only tool list outside building.
- Design and Tests jobs also keep the project read-only while building, and stop without a sandbox.

What this doesn't cover:

- **The network is open.** An agent can send what it can read, and it can read most files you can.
- Only `git push` is stopped. An agent could use another signed-in command whose sign-in isn't listed above (one kept in the system keychain,
  for example), or a remote with its own separate push address.
- An MCP server is recognized by its name. One you allow can do whatever its own sign-in permits, and one that runs as a separate service
  works outside the boundary. Antigravity has no switch for one server, so when it has one that isn't allowed, it gets none. Poolside isn't
  started then. Codex also loses its plugins.
- `.npmrc`, `.pypirc` and Docker's sign-in stay readable: package managers read them to install anything.
- **Without a sandbox**, what can't be read is up to the AI tool. The MCP rule still holds.
- Tools' own folders stay writable, because they don't run otherwise. That includes some of their settings.
- **Builds and tests that Orchestrator runs use your project's code with your user's permissions, unsandboxed.**
- On Linux, a project folder or worktree without an `.orchestrator` folder could be given one by a builder. Other protected paths that
  aren't there yet are created empty first, so they can't be, and files can't be moved straight out of a folder that holds a protected one.
- A command that starts its own macOS sandbox fails inside an agent's call. Swift's build tools do;
  builders on Swift projects are told which flags to add (`permissions.build_note`). Orchestrator's own builds aren't affected.

## What can be decided without you

High-impact questions (product, permissions, privacy, pricing) and choices that are costly to reverse go to you or to the
Senior Architect first. A plan that needs the architect doesn't start without a current approval. With **YOLO** on,
Orchestrator answers other questions itself, a limited number of times per job, and records that it did.

Another program can create and follow jobs ([command line](automation.md)), but starting one, YOLO and duplicates each have to be asked
for, and a decision it meets is handed back, never assumed. Instructions, workflows and lessons are guidance: none can widen what an AI
may do. A lesson changes the project's instructions only when the owner agrees to the exact words.

## Credentials

| What | Where |
|---|---|
| AI API keys, connected apps' tokens (Jira, Trello, Sentry, Figma) | The project's `.orchestrator/config/settings.json` (mode 600 when saved by the web app) |
| Log-reading tokens | The project's `.orchestrator/.env` (mode 600) |
| Signing keys | Where you put them; Orchestrator refuses them unless git ignores the file |
| Account secrets | `~/.orchestrator/`, owner only |

Errors from connected apps are scrubbed of their secrets. Setup copied between computers is a fixed list of settings that
leaves out keys, tokens and passwords.

**Known limitation:** the ignore file Orchestrator writes in `.orchestrator/` covers `jobs/`, `logs/`, `output/` and
`state/`, not `config/` or `.env`. Orchestrator's own commits and backups skip `.orchestrator/`, but your own `git add`
would not. Add `.orchestrator/` (or `config/` and `.env`) to the project's `.gitignore`.

## What leaves your computer

| Goes to | What |
|---|---|
| The AI providers you use | What their tools read and are sent: code, diffs, documents, screenshots for UX review. Local models keep it on the computer. |
| Your Orchestrator account | Computer names, status and hardware summary; job records and snapshots (what the job page shows); which computer owns each job; setup choices, including notification and tester email addresses and custom role prompts; push tokens; a title and one line per alert. See [what the account stores](control-plane.md#what-the-account-stores-and-where-that-is-going). |
| Your project's Git remote | Branches and pull requests, shared project state (`refs/orchestrator/state`), and unfinished work (`refs/orchestrator/wip/…`) |
| Apps you connect | What that connection needs. Analytics, if configured, receives usage events, including the email used to sign in. |

**Encrypted connections are always checked.** Every outgoing HTTPS call (AI providers, your account, OpenRouter, package and
model lookups, the live preview's tunnel) gets its context from one place, `orchestrator/tls.py`, which verifies the other
side's certificate. A Python installed from python.org has no certificate authorities until its "Install Certificates" step
is run, so the helper falls back to the `certifi` bundle and then macOS's own; it never switches checking off. A test fails
if any module builds an unverified context or its own copy of this.

**Installing helper programs.** The page can ask the computer to install a helper (today only `cloudflared`, for the live preview on another device) after the owner confirms a dialog showing the command. `orchestrator/tool_install.py` runs a fixed Homebrew command from its own list; the browser sends a name, never a command, and members can't call it.

## Untrusted content

Repository files, tickets, logs, design files and web pages reach models as text. Markers that would let such text claim a
higher priority in a prompt are neutralized, and replies are checked for the expected shape. There is **no general defence
against prompt injection**: an agent that may edit files can follow instructions it reads. Review changes before merging,
and be careful what you attach.

## Files and folders outside the project

A reference to a file or folder on a computer (`orchestrator/local_references.py`) works only inside folders the owner allowed there
(`~/.orchestrator/reference_folders.json`, owner only, empty to begin with). Home folders, whole disks, `~/Library`, and anything
hidden (`.ssh`, `.env`, a project's `.orchestrator`) are refused, as a folder to allow and as a reference inside one; links that lead outside an allowed folder are refused; each path is checked again when used. While an AI tool
works with one, the same boundary as for all agent work refuses writes to it (`permissions.enforce`); without a sandbox, only a tool whose
own limits are as strict is started. This protects against changes, not reading: AI tools run as you and could read other files you can read.
Where a reference is (a computer's name and a path) is part of the job's record, so it travels with it; its contents don't.

Files uploaded to a job do travel, with its record, while the job is unfinished and jobs are shared (`orchestrator/job_files.py`). They
are in the repository's state ref, so whoever can read the repository can read them, also after the job ends. A public repository, or
a GitHub one that can't be confirmed private, never gets them. A computer writes one only where uploads are kept, only when it
matches its hash, and never over another file.

## If something is compromised

- **A computer:** remove it in the hosted app, then rotate the keys and tokens it held.
- **The access token:** delete `~/.orchestrator/ui_token` and restart.
- **A person's sign-in:** remove their email under **Who can sign in**.
- **A provider or app token:** revoke it with that provider, then reconnect.
