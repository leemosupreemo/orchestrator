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

| Tool | Building and debugging | Planning and review |
|---|---|---|
| Claude Code | May edit files | Read only |
| Codex | Auto-approved workspace writes | Its default sandbox |
| Antigravity, Gemini, Pool, OpenCode | Auto-approve flag on | **Also on**, unless you turn it off for the tool on the AI tools page |
| Local models (Ollama) | Text only | Text only |

- The Gemini command line is also given a read-only tool list outside building; the others in that row are not.
- Design and Tests jobs run with the project read-only (`sandbox-exec` or `bwrap`) and fail closed without it.
- A reply-format repair runs in an empty folder with the project read-only.
- **Builds and tests run your project's code with your user's permissions, unsandboxed.**
- MCP servers are set up in each AI tool's own settings. An agent can use whatever its tool has; Orchestrator only limits
  the list for Gemini.

## What can be decided without you

High-impact questions (product, permissions, privacy, pricing) and choices that are costly to reverse go to you or to the
Senior Architect first. A plan that needs the architect doesn't start without a current approval. With **YOLO** on,
Orchestrator answers other questions itself, a limited number of times per job, and records that it did.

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

## Untrusted content

Repository files, tickets, logs, design files and web pages reach models as text. Markers that would let such text claim a
higher priority in a prompt are neutralized, and replies are checked for the expected shape. There is **no general defence
against prompt injection**: an agent that may edit files can follow instructions it reads. Review changes before merging,
and be careful what you attach.

## Files and folders outside the project

A reference to a file or folder on a computer (`orchestrator/local_references.py`) works only inside folders the owner allowed there
(`~/.orchestrator/reference_folders.json`, owner only, empty to begin with). Home folders, whole disks, `~/Library`, and anything
hidden (`.ssh`, `.env`, a project's `.orchestrator`) are refused, as a folder to allow and as a reference inside one; links that lead outside an allowed folder are refused; each path is checked again when used. While an AI tool
works with one, the operating system refuses writes to it (`job_scope.protect_command`), and without a sandbox to do that the AI isn't
started. Codex uses its own sandbox instead, with approvals off. This protects against changes, not reading: AI tools run as you and could read other files you can read.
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
