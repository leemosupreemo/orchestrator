# Sharing project state between computers

Goal: every computer working on a project sees the same jobs, product requirements and key project state, **without
Orchestrator's servers storing project content**. Project content travels where the code already does, the project's own
repository. The control plane (Firestore, `docs/control-plane.md`) keeps only what it takes to find and reach computers.

Status: **phase 1 is built** (the product requirements document, its design and source files). **Phase 2 is built**, with the fast
nudge (jobs written to the repository as well as the account, read from the repository first); the nudge needs the control-plane
function deployed. Phases 3 and 4 are planned.

## What lives where

| State | Where it belongs | Today |
|---|---|---|
| Product requirements, their designs and source documents (`.orchestrator/product/`) | The repository's state ref | **Phase 1, built** |
| Jobs (`.orchestrator/jobs/`): records, plans, answers, fix history, archive and ownership events | The repository's state ref | **Phase 2, built:** written to both; phase 3 stops the Firestore copy (`account_jobs`, `job_owners`, `job_archives`, `machine_snapshots`) |
| Files uploaded to unfinished jobs (`job-files/<sha256>`, up to 25 MB each) | The repository's state ref, with the jobs | **Built** (`orchestrator/job_files.py`): sent once by content under the `jobs` consent, checked against its hash on arrival, never overwriting a file. Never through a public repository, or a GitHub one that can't be confirmed private. Not removed from the ref's history when the job ends |
| Lessons from unsuccessful jobs (`lessons.json`: what went wrong, why it mattered, where, and what was verified to work) | The repository's state ref, with the jobs | **Built:** shared under the same `jobs` consent; fields are whitelisted and secret-redacted, never logs or model conversations |
| The project's saved workflows (`workflows.json`) | The repository's state ref, with the jobs | **Built** (`orchestrator/workflows.py`): under the same `jobs` consent, secret-redacted. Personal ones stay on their computer |
| Personal instructions a job started with | With the job | **Built** (`project_instructions.for_sharing`): their text only through a repository known to be private, otherwise only a name and hash |
| What each computer has for the project (`computers/<key>.json`): build tools, Unity versions, whether a Unity license is there and works, what doesn't fit | The repository's state ref, with the jobs | **Built** (`orchestrator/machine_fit.py`): under the same `jobs` consent, written only when it changes and only for a project whose commands need something. No paths, versions of other software or license contents; `<key>` is a hash, never the account's id for the computer. Whether a computer is on comes from the control plane |
| Setup profile: the portable parts of `project.json` (build and test commands, prompts), not machine paths | The repository's state ref | Firestore (`master_configs`, `machine_setups`); phase 4 |
| The product plan: features, the epic breakdown, milestones and decisions (`product/plan.json`) | The repository's state ref, under the `product` consent | **Built** (`orchestrator/plan_sync.py`): merged record by record each round, see below |
| PRD history, project chat | Optional, later | Local |
| Logs, run output, coverage caches, locks, `config/` | Stay on each computer: per machine or regenerable | Local |
| Pairing, machine secrets, sign-in tickets, online status, update commands, push tokens, rate limits, opaque AI usage pool ids, holds and hand-made pool groups | The control plane: identity and rendezvous, no project content | Firestore |

## How it travels: `refs/orchestrator/state`

`orchestrator/state_ref.py`. One hidden ref per repository, on `origin`. It points at a commit whose tree mirrors the shared files
(`product/prd.md`, `product/plan.json`, `product/designs/...`, `product/source/...`; later `jobs/<id>.json` and the setup file).

- **Never in the way.** It is not a branch: it is never checked out, branch lists and host web pages don't show it, and an
  ordinary `git clone` or `git fetch` doesn't download it. Commits are built in a scratch index, so the working tree, the index
  and branches are never touched.
- **No overwrites.** A computer fetches the ref, merges, commits on top and pushes **without `--force`**. If another computer
  pushed in between, git rejects the push as non-fast-forward and nothing is written; the computer fetches again, merges with
  what won and retries. That is the compare-and-swap that the control plane's version numbers would have given, done by git.
- **No hooks.** Pushes use `--no-verify`: a repository's pre-push hook (a test run) is for code, not for this. The unfinished-work
  backups (`wip_backup.py`) now push the same way.
- **No personal identity.** State commits are authored by "Orchestrator <orchestrator@localhost>"; the computer's name is in a
  `Orchestrator-Computer:` trailer so a change can say where it came from.
- **Any host.** Plain `git fetch` and `git push` to `origin`: GitHub, GitLab, Bitbucket, Gitea, Azure DevOps, a self-hosted server
  or an SSH or file remote. It fails, and says so on Home under sync problems, when the computer can't push (no rights, a read-only
  clone) or the host refuses custom refs (Gerrit, some locked-down servers).
- **No remote, no sharing.** A project without `origin` stays on its computer, as its job branches already do. Two computers whose
  `origin` points at different repositories (a fork) don't share, which is correct.


### The product plan

`orchestrator/plan_sync.py`, in the same scheduled round as the product document (`product_sync.sync_all`) and under the same per
project switch. One file, `product/plan.json` (`version: 1`), holds the four stores: features (the epics), the epic breakdown and its
suggestions, milestones and decisions. Each round the local snapshot is merged with the shared one against what the two last agreed
on (`product/plan-sync.json`), record by record by `id`:

- a record only one computer added, changed or removed takes that change;
- a record both changed differently keeps THIS computer's version, and the other's is set aside in `product/plan-conflicts.json`
  (`plan_sync.conflicts`), so nothing is lost; the round says how many (`pushed, 1 kept`);
- the merged result is written back only if nothing changed locally meanwhile (else `busy`) and pushed; a rejected push starts over.

Ids don't collide: decisions are `D-` and six random hex digits, epics `ep-` and eight; features and milestones are named by their
slug. An empty computer takes the shared plan and never pushes nothing over it. A file in a newer format is refused with a clear error,
never overwritten. An older computer ignores the file and, because commits build on the previous tree, never removes it, so this is not
a breaking release. Jobs travel separately (`job_sync`).

## On by default, per project and per kind

A project with a remote shares its product requirements and its jobs **by default** (the person's decision, 2026-11-20): every
computer working on it, paired to the same account or not, reads and writes the same state through the repository. **A public
repository asks first** (`state_ref.SHARE_PUBLIC_BY_DEFAULT` is off): anyone can read its state ref, so its requirements, plans and
your answers would be public. Whether a repository is public is asked of GitHub with `gh`; other hosts can't say, and are
treated as private.

The choice is part of setup: **Set up an existing project** has a "Your other computers" section ("Share its requirements and
jobs with your other computers through ...", saying that files attached to jobs go too unless it's public, ticked for a private repository, unticked with a warning for a public one, or a
note when there is no remote), and **Start a new project** doesn't ask: under **Repository** it says that a private one syncs them and
that with a public one they stay on this computer. After setup, each kind can be stopped or started per project on the Product page, under
**Keeping it up to date** (**Stop sharing**, **Stop sharing jobs**, **Share ... again**). An explicit answer always wins over the
default and is kept in `.orchestrator/state/repo_sync.json` (`product`, `jobs`); setup records the same answer for both.

**Teams.** Everyone with access to a repository who runs Orchestrator on it shares into the same state. A permission and admin
system for team projects (who may read and write which state) is planned; until then the repository's own access is the only
control, so on a shared team repository, decide per project whether to stop sharing.

## Merging

Each kind of state has its own rule, so a merge never silently drops someone's work:

| State | Rule |
|---|---|
| Product requirements text | Section by section against the text both last agreed on: a section only one side changed takes that side; a section both changed differently keeps both, the other computer's under "Also written on <name>:" |
| Its "Source documents" list | The union |
| Design and source files | The union: a file one computer has is copied to the others; a file is never overwritten or deleted |
| Job records (phase 2) | The copy with the higher ownership number (`owner_epoch`, raised by Continue here) wins, the fencing rule the control plane uses today |
| Archive and restore events (phase 2) | The newest event per job |
| Workflows (`workflows.json`) | The newest change to each, by id; a deletion is kept as one, so it isn't undone by a computer that was away |
| Lessons (`lessons.json`) | Merged by underlying problem (same category and a shared failing test or stable finding key; a shared file or a job-local requirement number alone never merges two lessons), never overwritten: every distinct attempt and job is kept, so counts add up without double counting a replay; a resolution that carries a remedy outranks a bare recovery and otherwise the newest wins, and a recurrence after a remedy shows as "recurred". The merge is the same whichever computer does it, so two computers settle on identical bytes and an idle round pushes nothing |

Every change that arrives is written as a version in that computer's own history and announced; see
[Product requirements](product-requirements.md#across-your-computers).

## Phases

1. **Product requirements (built).** `state_ref.py`, `product_sync.py` on it, consent on the Product page, design and source files,
   `--no-verify` for every Orchestrator push. The control-plane endpoints built for an earlier, Firestore-based version were never
   deployed and have been removed.
2. **Jobs, written to both (built).** `orchestrator/job_sync.py`, on the same thread as the product round: each computer writes its
   jobs to `jobs/<id>.json` (the entry the account receives, `account._job_entry`, plus the computer's name) and the newest archive
   event per job to `job-events.json`, while the account keeps receiving them as before, so mixed versions keep working and no
   `breaking` release is needed. A copy is replaced only by a higher ownership number, or by its own computer; a computer whose job
   was continued elsewhere marks its copy moved (`apply_moved_jobs`) and applies archive events (`apply_job_archives`), as the
   heartbeat's replies do. Changes that say nothing new (only `updated_at` or the live step) aren't pushed. Home reads other
   computers' jobs from `GET /api/shared-jobs` first and fills gaps from the account's snapshots; a shared job names its computer,
   matched to the account's list when the computer is paired. Not yet: the hosted app's **Your computers** page, which still
   lists an offline computer's jobs from the account.
3. **Jobs off Firestore.** Computers stop writing job content to the control plane. The stored content (`account_jobs`,
   `machine_snapshots` and the job titles in the others) is deleted, and the control plane gains a delete path for what an
   account still holds. When every one of an account's computers is offline, the hosted app shows the computers but no job list.
4. **Setup profiles.** The portable setup moves to the state ref; `master_configs` and `machine_setups` are retired the same way.

## What changes for speed

The control plane told other computers about a change within seconds. Fetching the state ref every minute alone would be slower,
so there is a content-free nudge (built; it works once the control-plane function is deployed, and until then computers simply
fetch every minute):

- A computer that pushed shared state reports, with its heartbeat, the commit it last pushed for each shared project
  (`state_heads`: `{project key: {sha, at}}`). The key is a hash of the repository's name (`state_ref.project_key`), the same on
  every computer with that remote. The account keeps the newest report per key (`state_heads` collection, one document per
  account: key, commit hash, time, computer; nothing of the project itself) and returns `{key: sha}` in every heartbeat reply.
- A computer whose fetched copy and last push are both different from that commit is behind (`state_ref.behind`): the heartbeat
  wakes the sync thread, which fetches and merges at once.
- After a round that pushed, the computer sends a heartbeat straight away rather than at the next minute.

So a change reaches the others within a few seconds of the pushing computer's round. A computer on an older version ignores the
reply's `state_heads`, and an older control plane ignores the report: both fall back to the minute's fetch.

## Risks and limits

- **Readable by repository readers.** That is the reason for the per-project question. Encrypting the shared files would need a key
  exchanged directly between computers at pairing (a key held by the control plane would defeat the purpose); not planned yet.
- **Growth.** Every change is a commit on the ref. Jobs change often, so phase 2 commits only meaningful changes (status, plan,
  answers), not every step. A few kilobytes per commit lasts a long time.
- **Credentials.** Pushing needs the computer's non-interactive git credentials, the same ones job branches and backups already
  use. A push that keeps failing shows on Home, with what to do.
- **Assets are never deleted or replaced.** A design changed under the same name on two computers stays different on each until
  one is renamed; deleting a file on one computer doesn't remove it elsewhere.

## Code and tests

`orchestrator/state_ref.py` (transport, consent per kind, public-repository check), `orchestrator/product_sync.py` (phase 1),
`orchestrator/job_files.py` (the uploads that go with a job), `orchestrator/job_sync.py` (phase 2; also shares `lessons.json` through `experience_loop.merge_lessons`), `UIServer.start_state_sync` (the thread, paired or not), `GET /api/product` (`sharing`),
`POST /api/product/sharing` (`enabled`, `scope`: product or jobs) and `GET /api/shared-jobs`.
Tests: `tests/test_product_sync.py` and `tests/test_job_sync.py` (including `LessonSyncTests`) run two computers against a real bare remote (merges, races,
ownership hand-over, archives, hooks, clones, consent, files), and `tests/test_wip_backup.py` checks backups ignore pre-push hooks,
skips identical local files during restore, `tests/test_resource_recovery.py` runs uploads between two computers (hashes, refused paths, public repositories), and enforces explicit `overwrite=True` confirmation (`WipConflictError` / 409 `conflicts`) when local changes differ.
Sync problems show on Home under the `product` and `shared_jobs` channels, naming the computer (`Sync problems on <Computer Name>`).

### Sync reliability & filtering details

- **Task scratch files excluded:** Internal per-task worker scratch files (`*_task_<N>.json`) are excluded from `job_sync.py`, `account.py` snapshots/updates, and the Home remote-jobs merger so only real jobs are shared.
- **Live state transitions pushed:** `job_sync.py` includes `state` in its change comparison so a worker exit that flips a job from **Building** to **Paused** (while raw `status` remains `executing`) pushes immediately to `refs/orchestrator/state`.
- **Full job context, brief, and run history via state ref:** `job_sync.py` shares rich job context (`raw_input`, `spec`, `risk_assessment`, full `verification` including `suggested_additions`, `clarification_*` metadata, `blocker`, `paused_by_user`, `brief.md`) and compact finished-run sidecars (`runs` via `job_runs.SYNC_FIELDS` including `stop_reason`, `stop_requested_at`, `resumable_action`, `partial`, and `progress`, merged by run ID across computers, without log bytes) strictly in `refs/orchestrator/state` (never Firestore). `import_remote_job()` restores them, `run_history()` and the Run page display synced remote runs cleanly, `pages["remote-job"]` and `findJobElsewhere()` prefer `GET /api/shared-jobs` over snapshots, multi-hop moves (`A -> B -> C`) update `moved_to`, and job/run mutations wake `start_state_sync()` immediately.
- **Unbuilt tasks travel:** a finished job is shared with task counts only, unless it was marked complete before every task was built. Then its plan and history are shared too (state ref only, not the account's snapshot), so taking it over or reopening it elsewhere doesn't leave an empty plan.
- **Stale pre-sleep failures suppressed:** `sync_health.problems()` ignores failures whose `failed_at` is older than 15 minutes (`STALE_FAILURE_SECONDS = 900`, e.g. from before a Mac slept), `sync_health.record()` starts a fresh grace window if a failure arrives after a >15-minute gap (instead of reviving the pre-sleep `failing_since`), `start_state_sync()` clears pre-sleep failures on wake (including mid-round sleep) and shares its `wake_state_sync` signal across `local`/`remote` `UIServer` instances, and Home auto-rechecks `GET /api/sync-health` after nudging a fresh round so cleared banners disappear without a reload.

## Diagnosing sync failures

Each repository's product and job sync results are recorded separately. Home groups failures for the same project and error,
shows the last successful check and sanitized Git output, and offers **Diagnose & retry**. Diagnosis checks the local Git
checkout and access to the state ref without changing either. The next background sync retries normally. A Git index or
FETCH_HEAD resource deadlock points to local repository or filesystem access. A remote rejection needs a configuration
check, while a non-fast-forward or fetch-first response permits the existing fetch-and-merge retry.
