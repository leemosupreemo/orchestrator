# Job recovery and ownership

How a job stops, what it says when it does, how it gets going again, and how its state is kept safe and shared across your
computers. The user-facing view is in the [user guide](user-guide.md); this page is for working on Orchestrator itself.

## Where the truth lives

| What | Where | Authoritative |
|---|---|---|
| The job record: status, plan, progress, errors, blocker | `.orchestrator/jobs/<id>.json` in the project, on the computer running it | **Yes, only there** |
| The code | That computer's checkout, then the job's branch on the git host | The branch, once pushed |
| What other computers see | The account's snapshot of each computer (`account.build_snapshot`) | No: a read-only copy |

Each job has one owning computer. The web server and worker can both update the owner's local job record.

### Local job-file updates

Web handlers use `update_job_file` in `orchestrator/web/server.py` to read the current JSON, apply the requested change,
and write it atomically under the per-job lock used by the worker. Apply changes to the record passed to the update
callback, so an older request cannot overwrite unrelated fields saved while it was in progress. Finish slow preparation,
such as a chat model call or an attachment upload, before acquiring the lock. Append to the current conversation or
attachment list when saving the result. A run saves its whole copy of the record, so a reference added during one waits in
`.orchestrator/state/references/<job>.json`, which the prompts also read, until nothing is running (`orchestrator/references.py`).

Archive and restore use the same lock across the active and archived paths and hold it through the rename. A web edit
that arrives after archiving gets a job-not-found response. Remote import can create a job explicitly and checks for
an existing active or archived copy under the lock. The lock coordinates processes on one computer. Cross-machine
handoffs use the ownership fields described below.

## How a run stops

When the build or tests fail, or the worker raises, the job ends up in one of these states. `job_state` in
`orchestrator/web/server.py` turns each into the label, reason and single next action the job page shows.

| Cause | Recorded as | Job page | Next |
|---|---|---|---|
| Build or tests fail (the code) | `status: debugging` | **Build failing**, **Tests failing**, **Auto-fix paused**, **Fix stopped**, **Ready to merge / review** (when the latest fix passed checks), or **Needs a fix** | An initial repair may run automatically. Further repairs wait for **Run fix** (with optional guidance). Long diagnoses expand inline via **Show more**. |
| User clicks **Stop** while running | `stopping: true` on `PtySession`, then `stopped: true` (`stop_reason: "user"`) on confirmed exit + `paused_by_user` on job | **Stopping…** while shutting down, then **Paused by you** (with static pause orb, timestamp, and preserved `result` / `progress`) | Context-aware primary CTA (**Resume planning**, **Resume job**, **Resume debugging**, **Resume verification**); `paused_by_user` blocks automatic restarts (`dispatch_block`, `parts_tick`, `plan_tick`, `resume_cleared_jobs`) until the user acts |
| Worker stops unexpectedly without user pause | `status: executing/running/in-progress`, `worker_alive() is False` | **Interrupted** (no error) or **Needs attention** (with error) | **Resume** picks up from the saved checkpoint |
| YOLO exhausts plan review | `verification.recovery.stopped` identifies a retryable review failure | **Plan couldn't pass review** on the job and **Failed** in run history, even with process exit code 0 | **Retry planning** reuses unresolved findings. A provider capacity stop instead shows **AI usage limit reached** and **Blocked**. Restore capacity before retrying. |
| Senior Architect flags a correctable plan gap | `status: human-needed`, `verification.status` in `rejected`/`concerns`, `round >= MAX_ROUNDS` | **Plan needs N fixes** (each problem in plain words + **Reviewer's notes** & **Add a note for the planner** folds) | One-click **Fix plan** or **Retry** (`revise` with every blocking finding; optional note; a YOLO job's correction allowance starts again); Autopilot runs bounded recovery for technical gaps when progress is made |
| Something outside the code: a git lock, an expired sign-in, missing toolchains or project packages, a missing Unity license, a full disk, an AI usage/rate limit, Xcode or the simulator | `status: human-needed`, `blocker: {...}` (`orchestrator/blockers.py`) | The blocker's title, checked now (or consolidated **Set up environment…** on missing local dependencies) | 1-click **Set up environment…** / **Install `<Tool>`…**, **Run on `<Peer>`** (verified against peer preflight), or manual steps + **Try again**; resumes automatically once cleared |
| The AI asks a question | `human_clarification_question` | Paused: needs answer | **Answer** |
| The AI's "question" is really a blocker ("rerun with write access") | `human_clarification_question`, classified by `classify_clarification` | The AI couldn't continue (`orchestrator/blocker_fix.py`) | The one fix that applies, e.g. **Plan again** telling the planner it plans only |
| The work passed its tests but the commit failed | `passed_uncommitted: {files}` | Tests passed, not committed | **Commit the work**: Resume commits those files without building again, and without checking anything out (a forced checkout would throw the uncommitted work away) |
| Another job is using the project folder | `waiting_for` (`folder_lock`) | Waiting | Starts by itself |
| Continued on another computer | `moved_to` | Last worked on <computer> | Opening it automatically brings it to the local machine when the other computer is online and idle; offline copies warn before continuing here |

### Recovering from a run's page

A run's page is a record of one attempt, and the job's state is the only authority on what to do next. The run page
(`runRecovery` in `orchestrator/web/static/app.js`) turns a finished run and its job into one `kind`, and offers a mutating
action for only two of them:

| `kind` | When | What the page offers |
|---|---|---|
| `standalone` | no job, or the run is still running | A run with no job keeps **Run again** (the rerun icon). |
| `unknown` | the job could not be read | Nothing that changes the job. |
| `moved` | the job is on another computer (`moved_to`) | **Open remote job**. |
| `completed` | the job is completed or archived | **View job**. |
| `active` | another run of the job is working | **View progress** and **View job**. |
| `superseded` | a newer run of the job exists and this run is on record | **View job**. |
| `next` | the job's `state.next` has an action | The job's own next step (**Fix issues**, **Resume job**, **Approve**…). |
| `none` | otherwise (the job has no next step to offer) | **View job**. |

**Run info** shows the recorded launch values for YOLO and Free AI only. Older runs may lack these values. A job has no Settings page and Home has no project-wide switch: the two modes are chosen per job, on New job. See [execution settings](ai-workflow.md#execution-settings) for project defaults and tool permissions.

**A reviewer that returns nothing** hasn't reviewed anything. An empty reply from a reviewing model counts as a failed attempt, so the next allowed model is tried (the log says `returned an empty reviewer response`). If every model is silent the review fails and the job says so; an empty review is never saved or posted to the pull request.

Two things keep it honest. The page re-reads the job about every 10 seconds on a finished run and redraws only when
something that matters changed, so the outcome and the action come from the same copy. And the server doesn't trust the
page: an action started from a run page carries `recovery_of: <run id>`, and `job_runs.stale_recovery` refuses it with a
409 when the job is completed or archived ("This job is already complete.") or has had a newer non-side run ("This run is
out of date: the job has had a newer run since. Open the job to see what to do now."). A run that isn't on record can't
be judged and is allowed. A recovery that does start stores `recovery_of_run_id` in its run record, so a run's history
shows which attempt it picked up.

The card's wording follows the same split: **what happened** (this run only; "Stopped by you" when you stopped it, "Run
interrupted" for a usage limit or an unexpected end, "Connection lost", "Build failed" / "Tests failed" only for real
failures, "Tests passed, task not done" formatted concisely via `run_result.format_unconfirmed_detail`), whether work is saved and the next step (primary **Retry** and **Resume** buttons sit top-right on the title row), with run facts and technical output kept behind the **i** button (`#run-info-toggle`) both while running and after finishing. **Job now** (the job's state label and reason) shows only on a run the job has moved on from. Older runs use neutral
styling, never the red or amber of a live problem. A run is never called "Job complete".

### How a fix runs

1. **Start.** The web app's **Run fix** button posts the existing `debug` action directly. `build_debug` starts `debug_job.py --manual` with the job file and any feedback or log references. Explicitly resuming a paused job or supplying new feedback/logs clears `debug_pause_reason` and records `debug_convergence_reset_at` so `analyze_debug_loop_convergence` starts a fresh convergence window instead of immediately re-pausing on prior history. The status box shows the recorded failure, and the inline **Tell the AI what to change** form can add feedback. With device logging configured, a direct click requests `cloud:latest`. The inline form can include or omit it. Design and Tests jobs hand feedback to their specialized worker and skip the separate diagnosis pass.
2. **Diagnose.** `step_up.diagnoser` picks the model: the least costly of the job's roles that meets the debugger's tier, and after a second failure in a row (`job["build_failures"]`, counted per task) the strongest, which then also builds (`step_up.builder`). `step_up.one_more_try` starts that last attempt by itself, once. `run_propose` gives the debugger the saved brief, current acceptance criteria, linked references, project requirements, builder summary, failing build or test logs, and the iteration ledger. Log references pull device logs when available. The debugger uses the job's reviewer model as its preferred model and supplies the job's allowed models to the router. Its proposal records a hypothesis, action (`patch`, `add_logging`, `investigate`, or `ask_human`), and any targeted tests. The prompt and raw response are saved under the job's `output/<job-id>/iter_<number>/` directory.
   - **`ask_human` action:** When the debugger determines it cannot proceed without human input (missing hardware/device captures, subjective visual confirmation, or an ambiguous requirement), returning `"action": "ask_human"` with `clarification_question` pauses the job as `status: human-needed` with `clarification_asker: "debugger"`, skips `run_implement`, sends a desktop/webhook notification, and surfaces a sticky in-app **Paused: needs answer** banner in the web app (even in YOLO mode). Answering in the **Questions** card (`job_actions.answer`) records the Q&A and resumes `debug_job.py --manual --feedback ...` rather than re-planning from scratch.
3. **Implement and verify.** `run_implement` launches `worker_run.py` with `AI_DEBUG_CHILD=1`. If `worker_run.py` crashes early (e.g. `DiskFullError` or quota error), `run_implement` marks the trailing `"pending"` entry in `debug_history` with `aborted: true` so it does not linger or trigger false loop detections. The builder receives the proposed fix. When checking whether a task wrote code (`_task_files_touched`), `worker_run.py` still excludes genuinely pre-existing user edits while counting edits made during a debug retry to files this job itself wrote and kept uncommitted from an earlier attempt (`ai_modified_files` / `ai_untracked_files`), and commits those carried uncommitted files together on task checkpoint (`_carried_uncommitted_job_files`). On a non-debug resume where earlier uncommitted files from the same job already pass all build and test checks, the task completes without falsely pausing as unwritten; a debug retry that leaves every file byte-identical still pauses. The worker retains untracked files previously attributed to the job (`ai_untracked_files`), runs the normal build and tests on the job's branch (including configured extra checks when applicable), and only commits/pushes changes when `build_ok` is true so non-compiling partial work stays uncommitted for the next fix attempt. Build and test results are recorded in `debug_history`. When checks pass, the worker saves the change and follows the job's normal review flow. A passing build alone still leaves the acceptance criteria to verify.
4. **Stop or continue.** The initial worker can start a repair after build or test failure (`debug_job.py` owns incrementing `iteration`, avoiding double increments). If the repair's own worker fails the checks, it keeps the job on its branch and waits for the next request. A repeated hypothesis or unchanged failure signature can pause unattended automatic retries before the next proposal; `analyze_debug_loop_convergence` ignores `aborted` entries, collapses duplicate same-iteration entries, and respects `debug_convergence_reset_at`. Cross-machine handoffs (`import_remote_job` when taking back a moved job) merge `debug_history` and `clarification_history` by stable key (`_merge_job_history`) so evolved `pending → resolved` entries or truncated strings are never duplicated. The debugger also applies a default safety check at 30 iterations when the history is no longer converging. A model or CLI failure before a proposal restores the iteration count and records the error. A failed commit after passing checks can offer **Commit the work**, which retries saving the files.

The job's **Runs** section shows each attempt's logs and result. The job record keeps `debug_phase`, `debug_history`, `debug_proposal`, `debug_pause_reason`, and the latest error. Use the run log for tool failures and the iteration ledger for repeated repair hypotheses.

### Blockers

`blockers.detect(text)` recognises a blocker in an error or a build or test log. Only high-confidence signatures count,
so a failure in the code is never taken for one. Each blocker has a `scope` (`project` or `machine`) and a `key`, so
Home's **Blocked** card shows it once with every job it holds up.

- **Where they are recorded.** Both `worker_run.py` and `debug_job.py` run a startup dependency gate (`missing_build_tool_blocker`: missing `build_command`/`test_command` executables in `build_tools.py` and unhydrated lockfiles in `manifest_deps.py`) **before** calling any LLM, pausing immediately with a structured `tool` blocker instead of burning tokens on an unconfigured host. During and after execution, `worker_run.py` checks the run's `build.log`, `test.log` and `environment_failure.md` before it would start a fix attempt (`blocker_in_logs`, `pause_on_blocker`), and checks the exception in its catch-all. `debug_job.py`
  also catches LLM failures in `run_propose`, rolls back the unused iteration increment, and records any detected blocker so
  expired sign-ins and environment issues trigger 1-click sign-in + auto-retry and automatic server resumption. Prior fix
  attempts, ruled-out hypotheses, failing tests, and touched feature files are passed forward in a compact **Iteration Ledger**
  (`iteration_ledger`) so fix loops and fallback models don't re-explore dead ends. Non-overlapping jobs default to 2 concurrent
  worktrees (`parallel_jobs.DEFAULT_AT_ONCE = 2`) behind the scenes unless `max_concurrent_jobs` is set explicitly.
- **Planned tasks.** A task builds in its own output folder, so `blocker_in_logs` reads the latest logs of the job and of its unfinished tasks.
- **A Unity license** (`kind: license`). The build stops without asking an AI to analyze it. Tests that don't need the build still run, and
  the job says if they passed. Another computer that has one takes the job (**Which computer** below). Otherwise it clears when Unity's own licensing program
  lists a license on the computer (`build_tools.unity_license_here`): a file that has lapsed, or Unity Hub alone, isn't one. Until then, starting the
  job again there stops before any AI is asked.
- **Cleared or not.** `is_cleared` checks the blocker now rather than trusting when it was recorded: the lock file is
  gone, the person signed in since (`job_problem.signed_in_at`), the tool is on `PATH`, the build's disk floor is met, the folder is
  writable, or an AI usage/rate limit's reset time (`until`) has passed. Xcode and simulator problems can't be checked, so they wait for **Try again**.
- **Resuming by itself.** The server's notifier loop (every 15 seconds, with or without a browser open) resumes each job
  whose blocker is cleared (`UIServer.resume_cleared_jobs`). Home's refresh calls the same method. Each job is resumed at
  most once an hour per blocker (`auto_resumed_at`, carried over in `last_blocker` when the run starts), so a blocker that
  comes straight back pauses the job again instead of looping.
  A usage limit is tried again sooner (`due_for_auto_resume`): after 5 minutes, doubling up to the hour while the job keeps coming
  straight back (`auto_resumes`), and from the start again after a run that lasted 15 minutes.
- **The comeback plan** (`orchestrator/comeback.py`). `blockers.groups` adds `comeback` to its first `usage_limit` entry: when work can
  go on, the tools that are out and when each is back (`estimated` when the service didn't say), and the waiting jobs in order. Home shows it
  (`HomeStatus.comebackRow`). `dependencies.can_auto_resume` keeps that order for two minutes after a reset, so a job that can't start holds
  nobody up. Resuming and pausing for a limit is news once per wait (`worker_run.comeback_news`), not at every try.
  **Clear the lock** (`/api/blockers/clear-lock`) removes a git lock only when it is over 10 seconds old and `lsof` shows
  nothing holds it, then resumes the jobs it held without waiting for the hour.

### Something missing that a person adds

A file, folder or piece of evidence nobody can fetch by itself is supplied by adding a reference. `resource_recovery.py` decides what
that changes, for the job page, Home and the worker alike. `dependencies.py` does what
needs no person: it looks before asking, keeps what was found for the project, and carries the job on once the thing is there.

- **Looked for first** (`dependencies.supply`), when a plan is saved and before a run or a fix asks any AI: what the project's references were found to have
  (`has`) is added to a job that lacks the same thing by name, and looked for again where this computer can see it. A program (`check: command:NAME`) or a
  Unity license (`license:unity`) is looked for on this computer each time the list is read (`here_now`), so installing it is enough.
- **Kept** (`dependencies.remember`): when an entry is found in a file, folder or link, that reference joins the project's, with what it has, where in it, when, and on
  which computer. Items from connected apps stay with their job.
- **Not tried again** (`dependencies.stopped`): a job without tasks whose last attempt stopped on something doesn't ask an AI again, in a run or a fix, while it
  is missing. Feedback or logs from the person, or a new plan, are worth one attempt. Jobs with tasks pass over the ones that wait.
- **Carried on** (`dependencies.waiting`, `UIServer.continue_supplied_jobs`, every 15 seconds): a job with `stopped_for_resource` or `stopped_for_reference` is looked at
  once for each thing added, then resumed when it was found, at most once an hour. Not found or unclear waits for the person, and so does a job that was paused, has a
  question, or whose plan has to change (**Update plan**).
- **Where to get it** (`source`) is an https address the planner gives. It is shown, never fetched. Installing a program takes a press.
- **What is missing** is one list on the job, `required_resources` (`required_resources.py`). Planning names each thing, a builder that
  stopped says what it lacked (`missing_resources`), and a review's `external_prerequisite` findings join it. An entry has a lasting id and
  outlives new plans, failed runs and later reviews, until it is supplied, waived with everything it was for, proven without, or done
  another way by a plan. Nobody can dismiss one. A finding still holds completion up by itself and is confirmed, not dismissed. For a job
  that needs you and whose plan is older than the list, plain "No … is available" assumptions are read as entries, but not recorded.
  The status card (`standing`), References (`for_page`), the tasks and Verification all read this list.
- **Tasks** name what they can't be built without (`resources`). The worker passes those over, and tasks that depend on them or share
  their files, builds the rest, then stops and says what is missing. It never offers such a job for review as finished.
- **Added for one of them** (from References, or the status card's button), a reference carries the ids of what it contains in `supplies`, so nothing is
  matched by words. References and resources are many to many: every id counts, an entry keeps each of its suppliers (`supplied_by`), and a
  reference already on the job can be named for another one (`use`) or corrected (**Edit**, `resource_recovery.contains`).
- **Whether it is really there** is found out for each entry by itself (`checked`, read through `verdict`): by the planner for what was supplied, by a
  builder that couldn't find it, or by a search (`check_resource`, `resource_check.py`), one read-only AI turn over the references and the
  project that looks for the job's other missing things too. Found takes a path that exists in something on the job; otherwise it is unclear. Not found
  puts the entry back among the missing. An answer lapses when the reference it was about is replaced or removed, and not finding something
  says nothing about a reference added since. A check that fails or is stopped leaves the job's state alone.
- **Searching needs no button.** A stopped job is searched by itself (`dependencies.waiting`, from the notifier loop): without an AI each round
  (`missing_files.look`, `here_now`), then with one when something missing hasn't been looked for in what there is now. What a search covered is kept on the
  entry (`searched`: this computer and the references then attached; planning and building count as one), so it runs again only after the job moved or
  got a reference, and once even if no AI could answer (`looked_by_itself`). It runs while another blocker stands, but not while an AI is what is missing.
- **Find alternative** (`ask: need`, also part of the search by itself) asks whether another approach meets every requirement the entry is for. The answer settles
  nothing. If there is a way, **Update plan** offers it (`resource_recovery.other_way`), and the entry goes only when the new plan leaves it out and its tasks still name those requirements.
- **Everything in the way counts alike.** What stopped a job (`blocker`) and what else the whole job needs (`resource_recovery.holding`) are one count on one card
  (`_with_requirements`), and `job_prerequisites` is the one list of what is missing that the card counts and draws, each thing once. `dependencies.held` is the one rule for whether a job may carry on once its blocker is cleared: the automatic resume, a job
  taken over by another computer, the worker and the fix run all ask it. An entry named by some tasks, or by a requirement those tasks are for, holds only them.
- **What it answers** is otherwise marked when the reference is added, or its note or source changed (`note`), by distinctive words of its name and
  note. A review finding of kind `external_prerequisite` gets `supplied_by`, and stops holding the job up while that reference stays on it
  (`blockers.unresolved_external_prerequisites`). A plan assumption that something wasn't available is kept on the reference as
  `plan_lacked` until the plan is made again. Sign-ins and accounts are never matched, and words two missing things share decide nothing.
  With no match, **Confirm prerequisite** stays. None of this counts as proof: completion still needs its evidence.
- **The way on**: **Add required reference** when nothing can go on without it, **Resume** when something can. Once it is added
  (`next_move`): **Update plan** when the plan was made around its absence; **Resume work** when nothing else is missing, or when some tasks don't need what is;
  **Check again** when everything is built. What is still missing is named.
- **"Absent" is about one computer** (`missing_files.py`, no AI). `look` runs before work, when a job is taken over and in the service's
  regular round: a path the plan itself says is absent, that is here and that git doesn't have, is found, once per computer. Something found only
  in the folder of the computer the job came from goes back among the missing. A plan made without what is here is never resumed by itself:
  **Update plan** is offered, and a run stops once to say so. `elsewhere_here` reads the project's Markdown files for a path outside the project that fits
  what is missing and exists here. It is only shown; **Use it** allows the folder (`local_references.allow`, with its refusals) and adds it.
- **A program or license only another computer has** moves the job there by itself: see **Which computer** below.
- **Another computer** (`elsewhere`): when the next work needs a file or folder only another computer has, the button that would have
  started it here is **Continue on** that computer, which hands the job over as it is now.
- **Uploads** go with the job (`job_files.py`). `worker_run.run_local` fetches what is missing, and doesn't start without it.
- **Added during a run**, a reference waits beside the record and is put on it when the worker stops, or starts again after being killed.

### Which computer

`orchestrator/machine_fit.py` is the one rule for whether a computer can do a job. The scheduler, the worker, the fix loop, the sync and the
job page all ask it.

- **Needs** (`requirements`): the programs the build and test commands start, a Unity license when one of them is Unity, the job's own
  `command:` and `license:unity` resources, and a license a build was already refused for. Design jobs need none.
- **Facts** (`facts_here`): `works` (a build used it and passed), `installed`, `refused` (there, and a build was turned away: `learn`, kept in
  `~/.orchestrator/capabilities.json` until the license file changes or a build passes), `missing`. Each computer shares its own with the jobs
  (`computers/<key>.json`). Nothing said is **not checked**: such a computer is never chosen by itself.
- **Choice** (`computers`): one that lacks something, isn't allowed for the job, lacks a local reference or an AI tool that can build, or takes no
  work from others can't do it, whatever it scores. Offline, no disk or memory, or not answering an offer is only **not now**. Proven tools
  come first, then the least busy.
- **Before work** `blocker_here` stops a job whose license is missing here, before any AI. `schedule_job` leaves such computers out, and tries
  another one when a computer turns out to lack something.
- **Moving** (`hand_over`): the job's branch and unfinished files are uploaded first (`wip_backup.keep_safe`; a shared branch is never pushed, so
  unpushed commits there hold the job, and `handover_held` says why). Then `handover` names the new computer. Its server
  (`UIServer.place_jobs`, after each sync) checks that it can do it and that no run is going, takes the job with a higher ownership number, brings the
  files back and resumes. Only the computer named takes it, and the old copy steps aside, so it never runs twice. An offer not taken in 10
  minutes lapses and that computer is passed over for an hour. A job moves at most 6 times.
- **States** (`standing`): **Switching computers**, **Waiting for computer**, **Needs another computer** (it could, but can't be moved by itself),
  or the blocker with its steps when no computer has it.
- **Limits.** One computer does the whole job; its tasks aren't split by need. Planning can happen on a computer that can't build. Only
  programs and Unity licenses move a job: not a sign-in, a full disk or a simulator problem.

### Git locks

A git command that is killed (often a tool's status check that timed out in a large repository) leaves
`.git/index.lock` behind, and every git command after it fails with "exit status 128". The worker clears a stale lock and
retries during checkout, pull, and the commit at the end (`_git_commit_step`). If the lock is still held after about
30 seconds, the job stops with a plain explanation, not the raw git error.

### After a success

Reaching the success point clears `last_error`, so a finished job doesn't keep offering **Run a fix…** for an earlier
attempt's error. The job page only shows that button while something is actually wrong.

## Jobs at once and overlapping work

By default one job builds in a project at a time: every local start (the worker, and `schedule_job` dispatching to this
computer) goes through `worker_run.run_local`, which waits for the project folder (`folder_lock`). Before this, approving a
plan called `execute_job` directly and skipped the wait, so two jobs could build in one folder at once.

**Jobs at once** (set on the Git page, 1 to 4) lets more build together (`orchestrator/parallel_jobs.py`). It is stored as
this computer's `max_concurrent_jobs` in the project's `config/machines.json`, the same number **Build the plan** and the
scheduler use, so raising it also lets Build the plan run independent features at the same time. A job that would wait builds in its own git worktree instead, kept outside the project in
`~/.orchestrator/worktrees/<project>-<hash>/<job>` so test discovery, Xcode and Unity never see the copies. The worker runs
there with the worktree as its project folder and the project's `.orchestrator` for its records. A new branch starts from
`origin/<base>` (or the local base) without checking the base out, since the project folder has it. The job keeps its
worktree until it's merged, completed, discarded or deleted. Merging and completing only remove a clean worktree; discarding
removes it anyway.

**Leases** (`orchestrator/admission.py`, compute placement milestone 2). Local work takes a lease from this computer before it starts, sized from the job's heaviest task profile (Unity scene work: 4 cores and 6 GB; medium: 2 and 3 GB; light: 1 and 1 GB), with the exclusive resources its tasks hold (one Unity editor per project). The computer refuses a lease when memory pressure is critical or it's swapping hard, disk is below the build floor, heavy work would meet memory pressure or heat, the cores or 70% of memory would be over-promised, or an exclusive resource is held. Leases are kept in `~/.orchestrator/admission.json` under a file lock, renewed every 10 seconds while the work runs, expire after 60, and are dropped when their process is gone.

Guards, so jobs never step on each other's work:

| Guard | Where | What happens |
|---|---|---|
| The same request twice, typos and all | `job_overlap.similarity` (near matches for long words) | New job asks: open that one, or create anyway |
| Two open jobs changing the same files | `job_overlap.file_overlaps`, on the job page (`overlapAdviceHtml`) | One next step: the same request twice → Keep this one (archives the other); the other building → Merge waits; one ready → merge it first. Files behind "Which files?" |
| A job on another of the owner's computers changes the same files | `job_overlap.elsewhere_overlaps` over the shared jobs (`job_sync.shared_jobs`, cached per fetched state), on the job page; `worker_run.warn_overlaps_elsewhere` in the log when a job starts | Advice only: the job page names the other computer, and the log warns when that job is building now. Nothing waits, since the other computer may be busy for hours |
| A running job changes the same files, or an unplanned job collides with a blind/related peer | `parallel_jobs.decide` + `parallel_mece.classify_launch_overlap` | Hard overlap auto-waits; soft overlap (same directory, sibling job, or related topic on disjoint files) runs in parallel with lane awareness |
| Active parallel peer lanes (loose ME) | `parallel_mece.load_active_peers` / `lane_context` in `new_job.py` and `run_builder.py` | Planners and builders automatically see active peers' claimed files so they stay out of each other's lane and keep shared integration edits strictly additive |
| Mid-run drift into another active job's files | `scope_check.evaluate(..., peer_files=...)` via `server.job_scope` | Surfaces a soft `peer_overlap` scope finding advising which job to merge first rather than failing the build |
| Sibling requirement gaps or duplicate claims (loose CE) | `parallel_mece.evaluate_sibling_coverage` in `splinter_job.py` (split by outcome), `server.job_detail`, `server.features_overview`, and `meceCoverageHtml` | For splintered parent jobs and Features with requirements, checks that sibling jobs (plus `deferred`) cover every parent requirement without silent gaps or duplicate ownership; surfaces a quiet notice only when a gap or overlap exists |
| A job on the current branch, or with branch switching off | `parallel_jobs.decide` | Waits for the project folder (git can't check out one branch twice) |
| This computer can't take more work now (memory pressure or swapping, heat for heavy work, low disk, cores or memory already leased, or the Unity editor in use) | `admission.reserve` via `worker_run.own_worktree` / `job_lease` | The job waits for the project folder instead of building alongside; its log says why. A job alone in the folder always runs (forced lease) |
| Parallel tasks inside one job | `worker_run.wave_slots` | Each task after the first needs a lease; tasks without one run as slots free up, so a busy Mac takes them one after another |
| Another open job's uncommitted work is in the folder | `blockers.other_jobs_work`, checked before the worker touches git | Pauses as blocked, "“…” has uncommitted work here"; starts by itself once that work is committed |

## Keeping the AI going

- **State sync startup refresh** (`sync_health.clear_failures`, `server.UIServer.start_state_sync`). On launch,
  `start_state_sync` clears prior-session failure markers from `sync_health.json` (preserving `ok_at`) and runs its
  first `product_sync` / `job_sync` round immediately instead of waiting `CHECK_SECONDS`, so stale errors from an earlier
  session are never shown on startup.
- **End-of-job review gate** (`review_ready.parse_review_outcome`, `worker_run.execute_job`). After build and tests pass,
  `review_ready.py` compares the diff against `brief.md` and `acceptance.block(job)` and records `review_outcome` on the
  job. When the reviewer reports `## Blockers`, `Not met` acceptance criteria, or `Request changes`, `worker_run.py`
  triggers one automatic `trigger_followup_iteration` gap-closure pass instead of marking the job complete; if gaps
  still remain after that pass, the job pauses as `human-needed`.
- **YOLO autoresponses** (`common.autorespond`, `MAX_AUTO_RESPONSES` = 3). When a YOLO job's planner (`new_job.py`) or
  builder (`worker_run.py`, for one task and for each task of a plan) asks a question, Orchestrator answers it
  (`AUTO_ANSWER`, or `AUTO_CONTINUE` for a should-I-continue) and carries on. Each answer goes into
  `clarification_history` with `auto: true` and who asked; past the limit the job pauses as before. The job page labels
  them "Answered for you (YOLO)" and says how many in the hero. When a YOLO job hits a blocker in build/test logs,
  `worker_run.py` goes straight into one automated fix attempt (recording `yolo_blocker_fix_attempts` and passing the
  blocker detail as `debug_feedback`) before falling back to `pause_on_blocker` if it persists. What only a person can clear
  (`blockers.ONLY_A_PERSON`: a license, a sign-in, a usage limit, no capable model) pauses at once, in YOLO too.
- **Keeping moving while a strong model is out** (`orchestrator/keep_moving.py`). `waits` lists the unfinished tasks that need more than the
  models at hand: high risk or reasoning needs a strong model, medium reasoning a medium one, and never more than the job's own builder.
  The worker treats them like any other missing prerequisite (`task_states.partition_ready_and_blocked`, so tasks that build on them wait
  too), looks again before each task, and builds the rest. When only they are left it pauses with a `usage_limit` blocker whose
  `waits_for` names the models that could build them: `blockers.is_cleared` and the comeback plan then look at those, not at any AI. A
  person's **Resume** on such a blocker builds with whatever is available. Nothing is saved for over a day, on Finish fastest, or in a
  one-task plan. A model that runs out during a call is still replaced within it (`run_llm`), and waited for from the next task on.
- **Every AI out during a build.** A build call no model could answer because of a limit records a `usage_limit` blocker
  (`worker_run.out_of_usage`, one task at a time or in a wave), so the job is in the comeback plan and resumes by itself.
- **Out of usage** (`usage_limits.py`, `project_chat.record_out_of_usage`, `blockers.py`). A usage-limit, quota, credits or rate-limit
  error is checked before auth/unavailability markers so tool output mentioning `"forbidden"` doesn't misclassify a quota
  error as a rejected sign-in. It sets the model's whole family aside (`limit:<family>` in `model_checks.json`) until the
  reset time read from the message (supporting hours, minutes, and seconds such as `Resets in 18m3s`), or an hour (five
  minutes for a rate limit). `is_model_blocked` leaves it out of every job's choices until then, so it returns to rotation
  by itself. Within the same call `run_llm` skips that family's other models and gives the next builder or fix attempt
  the original task and a `HANDOFF` note to continue from the files already changed. The run timeline shows the quota
  and its reset time when known. If every tried model fails, `run_llm`
  includes each model's short failure reason in `No model could answer (tried: ...)`, and `blockers.detect` records a
  `usage_limit` blocker with the parsed `until` timestamp so `UIServer.resume_cleared_jobs` automatically resumes the job
  once the limit resets. Manage AI tools lists active holds (`usage_holds`).
- **Services that stop answering** (`project_chat.record_check`, `is_unreachable`, `unreachable_models`; `llm.run_llm`).
  A service that has shut down says nothing: its calls just keep failing, and each failure costs a job a try. Every failed
  check keeps a count of failures in a row (`fails`) and the time of the first (`first_failed`); one answer clears both.
  Rate limits, busy and out-of-allowance replies are not counted, because the service answered. Counted failures are a
  refused or retired model, a timed-out check, and what `looks_unreachable` reads as no answer at all (could not resolve
  host, connection refused or reset, 502/503/504, no output). A model with `DOWN_AFTER_FAILS` (3) in a row over at least
  `DOWN_AFTER` (24 hours) is **unreachable**: `is_model_blocked` leaves it out of every tier and job for `DOWN_HOLD`
  (7 days), after which it is asked once more; an answer brings it back, another failure holds it for another week. Failures
  packed into one afternoon are not enough. Manage AI tools shows each one under **Needs attention** (as *not answering*,
  with how many times it failed, since when and until when), and Ask AI says it is left out. **Check again** (owner) forgets
  the count (`forget_provider` accepts a model id) and asks it now.
- **A refused key** (`llm.silent_refusal`, `project_chat.help_url_for`). A CLI that prints the provider's refusal (`Error: Invalid API-key provided`) and still exits 0 with no answer is a failed call, so the key is recognised as rejected and the next model is tried. The check keeps what the provider said (`detail`) and the page it pointed to or the provider's known key page (`help_url`, `KEY_PAGES`), and **Needs attention** shows both with **How to fix** (https only). One provider's key behind a shared tool (OpenRouter or Alibaba through OpenCode) only skips that provider's models for the rest of the call, not the tool's other providers; a job stops only when none of its allowed models is left.
- **Deactivated models and cross-provider rescue** (`llm.is_unusable_model_error`, `llm._auth_fallback_models`,
  `project_chat.is_unreachable`). Deactivated or retired model responses (`"is deactivated"`, `"model_deactivated"`) are
  recorded as unavailable (`record_model_failure`) and quarantined for 24 hours (`KEY_HOLD` in `project_chat.py`) rather
  than treated as generic 30-minute blips, so subsequent jobs skip them. When every configured model in a non-free-only
  job fails and at least one hit a quota or all hit provider/account limits, `run_llm` automatically expands to other
  ready, signed-in models on the computer (cheapest adequate first) with `HANDOFF` preserved. If no model can answer
  and a task aborts with an automation error, `worker_run.py` marks both the parent job
  and the active `_task_N.json` file `human-needed` so the task does not remain stuck in `executing`.
- **A Claude call that never answers (macOS privacy prompt)** (`claude_plugins.py`, `llm._claude_plugin_warnings`,
  `preflight.checks`). On macOS, a Claude Code plugin installed for one project (`scope: project` in
  `~/.claude/plugins/installed_plugins.json`) whose folder is inside Documents, Desktop or Downloads is looked up whenever
  `claude` starts in *any* git repository. If the app that started `claude` has no permission for that folder, macOS
  holds the open until someone answers a privacy question, so a headless `claude -p` prints nothing until the stall limit,
  and only inside a git repository (it answers in seconds in a plain folder). Orchestrator reads the plugin file and
  compares paths only: touching the folder to test it would hang the same way. `llm._run_llm_single` prints a
  `[warning]` line naming the plugin, the folder and the fix before a Claude call starts, and Preflight shows a
  `claude-plugins` warning (never a blocker) on the project's checklist. To fix it, allow Documents (or the named
  folder) for the app that runs Orchestrator in System Settings > Privacy & Security > Files and Folders (or add that
  app under Full Disk Access), then restart Orchestrator; or remove the entry from `installed_plugins.json` (keep a
  backup) and re-add the plugin from the project with `/plugin`. A warning does not stop the call: a sign-in or
  permission that is already in place still works.

## Work that stops making progress (rabbit holes)

A model that keeps going without getting anywhere is stopped and given a different approach once. Activity is not
progress: edits, tool calls and a growing diff mean nothing on their own, and a model working on the same file over and
over is left alone while its results improve.

- **What stops an attempt** (`common.LoopTroubleDetector`). The same read or command repeated with nothing changed between
  (judged on confirmed results, not command starts), two operations alternating, edits that leave the code unchanged or put
  it back in a state it was already in (read from the workspace's content fingerprint, `builder_check.tree_fingerprint(...,
  content=True)`, only when an edit has just happened), and repeated edits to one file after failing checks with nothing
  better. Fewer failing tests, a failure that now passes, or a file not read before starts the count again. Across debug
  attempts, `common.analyze_debug_loop_convergence` stops a repeated hypothesis only when the results did not improve, and
  also stops unchanged or reverted code states and file churn.
- **What never counts.** Provider errors, usage limits, unavailable tools and outages are not the work's fault: repeated
  upstream errors raise an ordinary provider error, so model fallback and prerequisite recovery handle them and no
  correction budget is spent (`resource_interrupted`).
- **No AI to do it.** Models the job may use that are out of usage or recently refused aren't asked; the log and the error name
  them and when the limit resets (`llm.left_out`). A review's failure reaches the job through `review_error`, so a usage limit
  is recorded as a blocker: the job waits, resumes by itself and offers **Manage AI models** (the AI providers & models page) and, beside it, **Resume run**. The sentence says what the job's Settings can change. Run pages say the same (`RunProgressView.waitsForAi`, `aiWaitText`).
- **A limit is not a missing ability.** When every model able to do a step is held, `run_llm` raises the limit (`usage_limit`, resumes at
  the earliest reset `usage_limits.until` reads), and `capability_checks.explain` never names an able model as unable. A limit from
  whoever runs one OpenCode or OpenRouter model holds that model only (`usage_limits.one_model_only`).
- **Scope** (`rabbit_hole.check_workspace_scope_runaway`). Everything the job changed since it started (its
  `quality_base`, else `outcome_base`; committed, uncommitted and new files) is compared with the approved plan, without
  paths a person accepted (`scope_accepted`, `accepted_scope_paths`) or files the plan names. It runs after each task and
  before a corrective iteration. Only material expansion is flagged; the instruction asks for each extra to be removed or
  justified. When the job started from a project without code (`scope_check.without_code`), size alone is no expansion and
  the first setup files (`FIRST_SETUP`) are expected; other unplanned files and packages still count. The check before the
  review (`worker_run._diff_scope_expansion`) reads the same change. It asks the architect, stops for a person only on a
  no, and doesn't ask again once a person answered.
- **What was approved stays as it was.** Orchestrator's notes to the AI and a review's findings
  (`trigger_followup_iteration(from_orchestrator=True)`) go into the instructions, never into the requirements or the
  plan, so the approval still covers the fix. A job from before that is read without the check it had added
  (`acceptance.without_retry_notes`). A fix that is refused before it starts gives the reason (`worker_run.start_refusal`).
- **Recovery** (`worker_run.change_approach`). The next model gets what the stopped one kept repeating and is told to take a
  materially different approach (`llm.LLMRabbitHoleError.failed_approach`, the handoff). When every model has stopped this
  way, or the scope ran away, the finding is stored in `correction_budget.stagnations` (it travels with the job to another
  computer and is not reset when the model changes) and the job gets the single strategy-pivot allowance, announced as
  "Changing approach — the previous attempt wasn't making progress." Valid work is kept; the job is not restarted.
  `common.can_initiate_recovery` refuses a second change of approach even while a correction attempt is still active.
- **When it can't be fixed.** With the allowance used, the job stops as `human-needed`, `unverified` and incomplete, never
  as successful. `last_error` says what is unresolved, why it stopped and what to do next, in plain words; nothing retries
  it automatically.

## Durability

`backup_push` in `worker_run.py` pushes the job's own branch to `origin` after each finished task (`checkpoint_task`) and
after the final commit. It never pushes the base branch, `main`, `master`, `develop` or `trunk`, or a job in manual branch
mode. It's best effort: a failure is recorded as `backup_error` and tried again after the next task, and the job carries
on. A computer that fails mid-job loses at most the task in progress.

The job record is backed up in the snapshot below. For an unfinished job, the snapshot carries `record`
(`account.job_record`): the answers to its questions, its fix attempts, its models, task commits and the rest of its plan,
trimmed so one job stays under 30 KB. **Continue here** restores those fields, so a job picked up elsewhere keeps its
history. What belongs to one computer (its process, its blockers, uncommitted files) never travels.

## Sharing state across computers

- **What's sent.** `account.build_snapshot` lists each computer's recent jobs (20 per project, 10 projects). Each job carries
  the job page's own `state` (label, reason, next step), its `active_run` (label and current step, from
  `UIServer.live_job_runs`), its `blocker`, and where it was imported from.
- **When.** A `snapshot-sync` thread rebuilds the snapshot every 10 seconds (`SNAPSHOT_CHECK_SECONDS`) and sends it when its
  hash changed. The heartbeat still sends one every 5 minutes as a fallback, and archiving or importing sends one at once.
- **How it's shown.** Home on another computer uses that `state` as is, with no action button, since a job can only be
  acted on by the computer that owns it. Opening it shows the ordinary job page from the
  last shared copy (`remote` on `GET jobs/<id>`, set by `job_detail` when the job isn't stored here; see `remote_job_view`),
  with its state worked out here by the same rules, plus a strip from `remote-job.js`. Only when no shared copy is
  available does it fall back to the snapshot's summary, labelled "Last known state".

## One owner per job

**Continue here** moves a job to the computer you're on:

1. The new computer imports the job (`import_remote_job`) with `imported_from_machine` and `imported_at`, and fetches its
   branch.
2. The computer it left learns this two ways, whichever comes first:
   - **From the account.** When the new computer's snapshot arrives, the control plane records the move on the computer the
     job left (`_record_moves`, `moved_jobs` on its machine record) and returns it in that computer's next heartbeat reply.
     `apply_moved_jobs` then marks every copy older than the one that moved. No browser is needed.
   - **From Home.** Home there sees the newer copy in the other computer's snapshot and posts `/api/jobs/<id>/moved`.

   Either way, `mark_job_moved` records `moved_to`.
3. A moved copy reads **Last worked on <computer>** (group `done`, no action, no error details), and opening it goes straight to the latest copy's page (`findJobElsewhere`), where the job's own next step (Merge & complete, Resume, Approve…) takes it over and runs (`takeOverJob`, `TAKE_OVER_THEN_RUN`): the import brings its latest record, fetches its branch and restores its unfinished work automatically when local files are clean or already match the backup (skipping identical files; differing local edits are never overwritten automatically). **Continue here** (the strip above the page) does the same without running a step; pressing any of the job's own actions on that page brings it here first, then runs it (`remoteJobPage` in `app.js`). Only a run going on it there must finish first. Home doesn't file it under Completed: it isn't finished, it lives elsewhere. The owner's row (from its snapshot, with the job's real state) stands in for it among the jobs; when there's no such row, the moved copy itself stays there. `_launch_run` refuses every run on it except
   delete and discard, and `execute_job` returns before touching git or a model.
4. Continuing it back imports the other copy over the moved one, since that copy is newer. Comparing `imported_at` stops the
   two computers marking each other as moved.

Continue here is refused while the snapshot shows a run working on the job on the other computer.

**Limits.** The account route needs the control plane deployed with `_record_moves`. Until it is, only Home marks a
moved job. A computer that's offline learns of a move at its next heartbeat.

## When the computer that has the job is offline

Nothing has to be fetched from another computer: what a job needs is on the account or on origin before that computer goes
away. The rules, from local-first sync practice:

| What | Where it lives | How |
|---|---|---|
| Who owns a job | `job_owners` on the account | An ownership number, `owner_epoch` (`account.job_epoch`), is the fencing token. Continue here raises it. The computer holding the highest number owns the job (`ControlPlane._record_owners`); a copy elsewhere at or below it hears it moved through its heartbeat (`moved_jobs` with `epoch`; `apply_moved_jobs`), even if it syncs late. Copies from old project downloads count as 0 and never win. |
| Every job's record | `account_jobs`, one document per job | Each send carries the jobs that changed since the account last took them (`account.job_updates`, up to 60; remembered in `account_jobs_sent.json` once accepted). A record is replaced only by the same computer or a higher ownership number (`_record_jobs`). The remote job page and Continue here see every unfinished job a computer holds, not only the 20 newest in its snapshot (`get_snapshot`). |
| Committed work | the job's branch on origin | `backup_push`, as above. |
| Uncommitted work | `refs/orchestrator/wip/<job id>` on origin | Each heartbeat, a paused or failed job's uncommitted files are committed in a scratch index and pushed there (`wip_backup.backup_job`; never touches the working tree, the index or the branch), and `wip_restored` is stamped for that machine so syncing on the originating machine never attempts to overwrite newer local edits with its own backup. The record (`wip_backup`) travels with the job; Continue here offers **Bring work here** (`wip_backup.restore`, `POST /api/jobs/<id>/restore-wip`). Files whose local bytes already match the backup commit are skipped instead of blocking; if any local files from another machine truly differ, the endpoint returns HTTP 409 with `conflicts` (`WipConflictError`) and the UI asks for explicit confirmation (**Replace local files**, `overwrite: true`) before overwriting them. |
| Archive and Restore | `job_archives` on the account | The newest one per job wins on every computer (`apply_job_archives`). |
| Work a computer never uploaded | side branch `<branch>-from-<computer>`, ref `<job id>-from-<computer>` | When a job is marked moved, unpushed commits and uncommitted files go there (`wip_backup.keep_stranded`), not onto the job's branch; the moved job's page says where. |
| History when a job comes back | the job | Taking a job back keeps both copies' answers and fix attempts, without repeats. |

Moving: once the person agrees for a project, job records and archive events are also written to the project's repository
(`refs/orchestrator/state`) with the same ownership rule, and Home reads them from there first (phase 2, built). Phase 3 stops
the account's copy. See [Sharing project state between computers](state-sync.md).

The remote job page's strip (`RemoteJob.describe`) keeps three things apart: the computer (online, offline, unreachable,
and whether it was running the job), whether sharing works (off, failing, delayed, unknown; "up to date" only for an online
computer written to within `FRESH_SECONDS`), and the age of the job record and of the unfinished-file backup. Home's row
says "offline, synced 3h ago".

**When sync fails** (`orchestrator/sync_health.py`). Each channel records its last success and failure in
`~/.orchestrator/sync_health.json`: `account` (the heartbeat), `jobs` (snapshot and job record sends,
`send_snapshot_if_changed`), `branches` (any open job's `backup_error` from `backup_push`), `unfinished`
(`wip_backup.backup_job`), `product` (the shared product requirements, `product_sync`) and `shared_jobs`
(jobs shared through the repository, `job_sync`). A channel failing for longer than `GRACE_SECONDS` (10 minutes) is a problem:
`/api/sync-health` returns it with `advice` for the usual causes (offline, signed out of the account, GitHub refusing the
push, a rejected push), and Home shows it (`syncHealthBanner`) with each channel's state under **Sync details**. A
success clears it. The job page says when that job's commits or unfinished files aren't backed up (`backupNote`). Errors
are stored without credentials from remote URLs.

**The one limit:** work a computer did after its last upload, while it was cut off, can't reach another computer until it
reconnects. That's why everything uploads early and often; and when it reconnects, that work is kept on a side branch.

## Low disk space

New Job warns before planning if this computer is below the build's disk-space target. On the job page, live `state.disk_low` (`GET /api/state` `disk_free_bytes`, `disk_required_bytes`, `disk_needed_bytes`) takes priority before showing **Run fix**, **Resume**, or **Start** on local jobs (remote SSH-assigned jobs and completed/review-ready jobs are unaffected). The worker checks again before implementation and before running the build, using the tightest of the project, Orchestrator data, and temporary-file volumes. The build floor defaults to 15 GB and uses the existing `ORCHESTRATOR_MIN_DISK_GB` setting.

Open **Free space** from a startup warning, low-disk job hero, or failed run. The dialog shows how much space is available and how much the build needs, and syncs live free-space state immediately after cleaning caches so the job hero flips right back to its next action once the floor is met. Select the caches to clear after closing the tools that use them and letting active jobs finish. Use **Check again** after clearing other files in macOS **System Settings → General → Storage**. An SSH job's dialog names the computer that needs cleanup. Local jobs paused by the disk blocker are eligible to resume when they meet the build floor.

The dialog recognizes these caches on the project volume:

- **Xcode.** DerivedData entries and shared build caches.
- **Unity.** The ignored `Library` directory in a recognized Unity project (plus `~/Library/Unity/cache` and `~/Library/Caches/com.unity3d.UnityEditor`). Opening the project again reimports its assets. Active-process checks look for `Unity`, `UnityShaderCompiler`, and `UnityPackageManager`, and intentionally ignore the persistent background `Unity.Licensing.Client` IPC daemon. [Unity asset import guide](https://docs.unity3d.com/cn/2022.3/Manual/ImportingAssets.html)
- **Android Studio and IntelliJ.** The ignored project-local `.gradle` cache. If the daemon is still running after closing the IDE, stop it with `./gradlew --stop`. [Gradle directory layout](https://docs.gradle.org/current/userguide/directory_layout.html)
- **Swift Package Manager.** Compiled debug and release products in an ignored `.build` directory. Dependency checkouts are preserved. [Swift build artifact locations](https://docs.swift.org/latest/documentation/swiftlinux/building/)
- **VS Code and VS Code Insiders.** Browser and compiled-code caches. Settings, local history and unsaved-file backups are preserved. [VS Code profile cache definitions](https://github.com/microsoft/vscode/blob/main/.agents/skills/launch/SKILL.md)

Workspace cache discovery looks at the project root and one level of subprojects. Orchestrator checks Git before offering a project cache and skips directories containing tracked files.

## Verification helper recovery

Assisted verification is opt-in. The job runner uses an eligible helper for a configured pair of required checks and falls back to the owner when helper infrastructure fails. The [two-Mac implementation plan](superpowers/plans/2026-11-21-two-mac-verification.md) tracks the remaining recovery work and live pilot.

- **Preflight unavailable.** Check the project's explicit SSH helper opt-in, the job's allowed computers, and the helper's project checkout and Git access. The helper matches the requested check against its own project configuration and checks prerequisites in a detached checkout of the exact candidate. A toolchain mismatch or unavailable candidate makes that helper ineligible for the check.
- **Start reply lost.** Query the existing attempt or repeat start with the same identity. The identity binds the attempt to the project, candidate commit, check definition and owner generation. A completed attempt returns its saved result. A network error leaves the outcome unknown until the helper responds.
- **Lease expires or the attempt is cancelled.** The helper's lease lasts 60 seconds after the last successful renewal. The supervisor stops the running process group when it detects expiry or cancellation. A late result cannot update a terminal attempt. The execution lock is held while the previous check process is still running.
- **Test fails or the helper cannot start.** A completed failure stays a test failure. If the helper cannot supply required evidence, the job tries the check locally. If that check is also blocked, the job records the missing evidence in its test log.
- **Owner job resumes.** The builder opens a new verification invocation on a whole-job resume. Within an invocation, the coordinator reconciles a lost reply using the existing attempt. If the candidate changes after a helper returns evidence, the builder discards that evidence and requires verification again.

**Kept copies.** A helper runs each check in a copy of the project it keeps between checks (`orchestrator/workspaces.py`, `~/.orchestrator/workspaces/<project>/0`), so build caches (obj, node_modules, Unity's Library) stay warm: the copy is switched to exactly the candidate (`verification_candidate.checkout_into`, the same commit and tree checks as a fresh checkout), untracked files are removed and ignored ones kept. Submodules are checked out at exactly the commits the candidate records (and kept with the copy, so only the first check clones them); a submodule left at any other commit refuses the check. Projects that need Git LFS files can't be checked on a helper yet. One copy per project, leased by one check at a time; a second check at once uses a throwaway checkout as before. Copies unused for 14 days, or every idle one when the disk is below 15 GB, are removed on the helper's next check, never one in use. The helper's readiness (`workspace_readiness`) reports the kept copy's level, which explain mode uses.

**Remote tasks** (`placement_mode: act`, `orchestrator/remote_tasks.py`, `scripts/task_worker.py`). A plan task (parallel
or step by step), or a whole job that isn't a plan, can run on a helper opted in with `"task_helper": true`. Design and
Tests jobs, fix attempts and resumed runs always stay on the computer that has the job. The stage's starting code is captured once
before its tasks start and published like a check's; the helper is asked for a lease; its task worker runs the task in
a kept copy of its own (separate from the one checks use) with its own AI sign-ins, commits the changed files on top of
the starting code and pushes them to `refs/orchestrator/result/<created>-<attempt>`. The owner polls every 10 seconds,
which also keeps the attempt alive there; a helper that stops being asked stops the task within a minute. A result is
applied only if it's for this attempt, built directly on the stage's starting code, and the job's ownership epoch hasn't
moved; the patch is checked before it's applied, and the result ref is deleted. Every failure runs the task here
instead, before anything is applied, and final verification builds and tests the combined plan. Leftover result refs
are swept like candidate refs. Planner questions a remote task asks come back and pause the job as usual.

**Temporary refs.** To hand a helper the exact code, the owner pushes it to a temporary hidden ref
(`refs/orchestrator/verification/<created-at>-<random id>`; no computer name, since anyone who can read the repository can
see it) and deletes it when the checks end. A stop request (**Stop**, a service restart) is turned into a normal exit
while the ref exists, so it's still deleted. A hard kill, a crash, sleep or power loss can't be caught, so every publish
first sweeps the remote: dated refs older than a day (longer than any check can run) are deleted, each only if it still
points where it did when listed (`verification_candidate.sweep`). Any of the owner's computers sweeps, so leftovers go
even when the computer that made them never comes back. Refs in the older undated format are left alone. A helper
fetches the code when a check starts, so deleting the ref afterwards never affects a running check.

**Same project, different address.** A helper matches the asker's project by its remote address, or, when the addresses
differ (a renamed GitHub repository, a clone made under the old name), by a fingerprint of the repository's first
commits (`verification_transport.repository_roots`, `project_identity`). A fork shares those commits but can't fetch the
asker's temporary refs from its own remote, so it falls back safely.

**Capacity and roles.** Before work is sent, the owner can ask the helper for a lease (`verification_transport.RemoteLease`: reserve, renew every 10 seconds, release); the helper decides from its own memory, disk, cores and role (`orchestrator/admission.py`) and drops the lease within a minute if the owner disappears. Remote commands run the helper's own Python with Orchestrator's code on its path (`orchestrator/remote_command.py`, the machine's `python` and `orchestrator_package_path`).

The helper keeps its reservation journal under `~/.orchestrator/verification-worker` by default. The owner keeps per-check attempt records under the job's `verification/<invocation-id>/` output directory and accepted check results in the job's `test_commands.json`. Candidate commits travel through temporary refs in the project's Git repository.

## Tests

| Area | Tests |
|---|---|
| Final verification of a plan's combined code, evidence reuse | `tests/test_worker_run.py`, `tests/test_verified_evidence.py` |
| Local and remote leases, computer roles | `tests/test_admission.py`, `tests/test_remote_leases.py` |
| Kept copies on helpers, submodules, temporary-ref sweeping | `tests/test_workspaces.py`, `tests/test_verification_candidate.py` |
| Remote tasks: helper worker, fencing, applying results, fallback, clean-up | `tests/test_remote_tasks.py`, `tests/test_worker_run.py` |
| Overlaps with jobs on other computers | `tests/test_job_overlap.py` |
| AI calls at once per subscription, shared across computers | `tests/test_ai_slots.py`, `tests/test_placement_heartbeat.py` |
| Placement state files written whole and private | `tests/test_private_files.py` |
| Learning from history: model track records, confidence, calibrated margin, expected repairs | `tests/test_model_stats.py`, `tests/test_calibration.py`, `tests/test_placement.py` |
| Placement settings from the app, the check editor's flag, and the Analytics measures | `tests/test_placement_settings.py`, `tests/test_placement_report.py` |
| Blockers: detection, clearing, grouping, auto-resume, job page | `tests/test_blockers.py` |
| What a reference added to a stopped job changes, task references by id, uploads on other computers | `tests/test_resource_recovery.py`, `tests/test_handoff.py`, `tests/test_remote_tasks.py` |
| Question blockers and their fixes | `tests/test_question_blockers.py` |
| Tests passed, not committed; no fix offered for an old error | `tests/test_passed_uncommitted.py` |
| Run-page recovery: stale and older runs refused (409), `recovery_of_run_id` recorded | `tests/test_run_recovery.py` |
| Run-page recovery kinds, outcome wording, periodic job refresh, card layout and "Fix issues" | `tests/test_run_page_recovery.py` |
| Editable job settings and read-only launch values on runs | `tests/test_job_yolo_switch.py` |
| Git lock recovery in the commit step | `tests/test_worker_run.py` (`test_committing_finished_work_clears_a_leftover_git_lock_and_retries`) |
| Snapshot contents and sending on change | `tests/test_snapshot_sync.py` |
| Backup push (in throwaway repositories), job ownership, moves from the heartbeat, record restore | `tests/test_job_ownership.py` |
| Commit the work, end to end in a throwaway repository | `tests/test_passed_uncommitted.py` (`CommitOnlyResumeTests`) |
| Out-of-usage holds, deactivated-model fallback with handoff, YOLO autoresponses | `tests/test_autorespond_and_usage.py` |
| Claude plugins that can hang `claude -p` (macOS-protected folders): finding them, the Preflight warning, the pre-call warning | `tests/test_claude_plugins.py`, `tests/test_preflight.py` (`ClaudePluginChecks`), `tests/test_llm_claude_plugin_warning.py` |
| Deactivated-model 24h quarantine | `tests/test_project_chat.py` |
| Unreachable services: failure streak, 7-day hold, what counts as no answer, the Needs attention card, Check again | `tests/test_unreachable_models.py` |
| Task `_task_N.json` status sync on automation error | `tests/test_worker_run.py` (`test_task_automation_error_marks_both_parent_and_task_job_human_needed`) |
| End-of-job review gate: parsing blockers/unmet criteria, auto-fix pass, and `human-needed` pause | `tests/test_acceptance.py` (`ReviewOutcomeGateTests`), `tests/test_worker_run.py` (`test_review_gate_triggers_autofix_once_then_pauses_human_needed`) |
| Inline fix routing, hero controls, low-disk priority over Run fix, and task-title splitting | `tests/test_web_preview.py` (`JobTitleSplitTests`) |
| Disk space floor, cache discovery, Unity active-process check (ignoring `Unity.Licensing.Client`), and cache cleanup | `tests/test_disk_space.py` |
| Unfinished-work backup (`refs/orchestrator/wip/<job>`), identical-file restore skip, 409 conflicts, and opt-in overwrite | `tests/test_wip_backup.py` |
| Automatic minor updates, deferred restart safety, and boot-commit auto-restart when `HEAD` advances on disk | `tests/test_self_update.py` |
| A YOLO job whose planner and builder ask, finishing by itself | `tests/e2e/test_pipeline_offline.py` (`YoloAutorespondTests`) |
| A job blocked mid-run by a held git lock, cleared, resumed by the server, committed and opened as a PR, inside the full offline pipeline | `tests/e2e/test_pipeline_offline.py` (`BlockedJobRecoveryTests`) |
| Moves recorded by the control plane | `tests/test_control_plane.py` (`MovedJobTests`) |
| Jobs at once: deciding, worktrees, branch setup, removal, the setting | `tests/test_parallel_jobs.py` |
| Verification helper leases, reconnect, cancellation and exact checkout | `tests/test_verification_attempts.py`, `tests/test_verification_worker.py`, `tests/test_verification_candidate.py`, `tests/test_verification_coordinator.py` |
| Worktrees, made in one place for the integration check, both previews and jobs at once | `tests/test_worktrees.py` |
| Overlap guards: duplicates with typos, shared files, another job's uncommitted work | `tests/test_overlap_guards.py` |
| A job building alongside another in its own worktree, end to end | `tests/e2e/test_pipeline_offline.py` (`ParallelJobTests`) |
| Parts of a job: requirement owners, kept stories and order, inherited non-goals, part states, the outcome headline, planning in waves, fulfilment, final verification and fix parts, splitting by outcome and its guards | `tests/test_job_parts.py` |
| Original intent preservation across planning, clarification, revisions, builder/debugger prompts, child parts, and final check | `tests/test_intent_preservation.py` |
| Verification integrity, completion judgment materiality, stable blocker IDs, corrective review focus, and bounded convergence | `tests/test_evidence_completion_convergence.py`, `tests/test_worker_run.py` |
| Context grounding (current observations, stale-evidence invalidation, caller and reuse discovery, proportional scans), reuse hints, progress-aware rabbit-hole detection and recovery (provider failures excluded, start-revision scope checks, persisted stagnation, one change of approach, bounded stop), and scope-runaway trimming | `tests/test_context_grounding.py`, `tests/test_rabbit_hole.py` |
| Reusing finished work when a run starts (`job_reconcile`): a task missing from the finished list counts as done only when its own commit is in the job's code, and a review of exactly that code and these criteria found its requirements met | `tests/test_job_recovery_scope_completion.py`, `tests/test_worker_run.py` |
| A failed check of the whole plan: the fix is made on the whole job, then everything is checked again | `tests/e2e/test_verification_workflow.py` |
| Expected-negative verification separation (`verification_status.evaluate_verification_outcomes`), bounded dependency discovery (`dependency_discovery`), independent task progression (`task_states.partition_ready_and_blocked`), workspace change attribution (`scope_check.attribute_workspace_changes`), planning context deduplication (`living_spec.deduplicate_planning_context`), and canonical recovery policy (`recovery_policy`) | `tests/test_job_recovery_scope_completion.py` |

Git-touching tests run only in temporary repositories with a local bare remote, never in this checkout.
