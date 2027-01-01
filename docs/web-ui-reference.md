# Web UI reference

How each part of Orchestrator's web app works today, for whoever changes it. The rules are in [the conventions](web-ui-conventions.md), and they win
where the two disagree. Read the section for the page you are changing, and correct it in the same commit.

## Plans, notes and questions

- The page shows what a person needs to decide or to follow the work; what the AI needs to do it is stored in full and one
  press away. Never shorten the stored text to make the page shorter: give it a summary beside it (`plan.overview`,
  `plan["note_labels"]`, written by the planner).
- A count sits inside the thing it counts ("8 runs" in the task they ran for), and a status beside the item it describes. A
  forecast is never worded like a count of what happened ("Built one after another", not "2 runs").
- Current work comes before history; history starts folded.
- Anything that opens in place is a `<details>` with the standard chevron (`.fold`), and only when there is more to show. It is
  never styled as a link: a link goes somewhere.
- A group with nothing in it is left out, not shown as "None".
- Plan notes (`orchestrator/plan_notes.py`): a **risk** could affect the outcome and has a severity, or says "Not rated"; an
  **assumption** is unconfirmed; a **constraint** is a rule to follow; a **known limitation** is what the job can't achieve or
  prove, and doesn't stop it; a **blocker** does stop it, and is shown at the top of the job, not here; everything else is
  **technical details**.

## Cards by kind

- The header is a title bar (tinted, section-title heading): the title on the left, a count may sit beside it, actions on
  the right.
- Facts about the content (where a file lives, when it changed) go in a `.card-caption` strip under the header, never
  loose in the header.
- In a folding card the header is the toggle, so its actions go at the bottom inside the fold.
  The exception is a plain icon link that only navigates (Home's Product card: `#i-external` at the header's right edge, `margin-left: auto`); it is its own click target and never toggles the fold.
- Long content shows up to a height and then **Show more**, centred under it, grows the card to fit
  (`data-expandable="<px>"`, wired by `wireExpandables`). No inner scroll boxes; diffs, logs and terminals are the
  exception.
- **Connectivity changes what you can do, not what you can see.** A job (or project, run, requirement, log) kept on another
  computer opens as the same page, with the same wording and state rules, read-only until it is brought here; one compact
  strip above it says where it is and how fresh it is (`remote-job.js`). The computer's connection, whether sharing works
  and how old the copy is are three separate facts and are worded separately. Never promise that a copy is current or that
  nothing can be lost; say what can be checked. The warning before continuing from an unreachable computer appears only
  when there is that risk.
- Group by what things are to the person, not where they came from. Empty groups don't show. A title joined with "&" usually means two groups.
- **References** are what a person gives the AI to work from: files, project documents, links, connected-app items, pasted text.
  Always that word and **Add reference**, with its label showing. One dialog (`pickReferences`) adds them everywhere; it asks
  where the thing is and, optionally, what it's for, never what type it is. A job page lists them in one place
  (`jobReferencesHtml`) and offers **Add reference** when there are none. Adding one never re-plans a
  job, and starts nothing unless the job stopped for it; the toast says which. What is needed and where
  it comes from are separate: the dialog asks **What does this contain?**, any number can be ticked, and a reference lists each one with its own answer
  (**Not checked yet**, **Found**, **Not found here**). An action says what it does (**Find alternative**), never only that the person says so. The
  status card says why the last run stopped, then what is missing, as two things. A run that ended after the job was last saved
  is one muted line with **View run** (`.hero-last-run`), without a box, a button or the command that failed (`withoutCommands`).
  Verification leaves out a reason the status card already gives. Proof from a run or a device isn't a file to add:
  Verification names it. What is missing, and what else blocks the job, are rows of its
  one status card (`requirementsHtml`), each with its reason and its own way to get it, in no order of importance: no row's button is primary. The server makes the one list (`job_prerequisites`); the card counts it and draws a visible row for each entry, so never count or add a blocker in the page. Say "prerequisites" for what blocks a job; "requirements" are the product's. Amber until it is there, green once it is, never red.
  No other card on the page repeats a blocker, and References lists only what is attached. Available is never shown as verified. The project's own (`projectReferencesHtml`, Product page) use the same rows and dialog. Removing one never deletes the original, and says so.
- **Workflows** (`workflows.js`): a menu beside **Add context**, never a step of its own. The chosen one is a chip with the attachments, and the job page
  says which one it started from. **Learned from finished jobs** (`learning.js`, Product page) shows only when there is something to decide, with the reason,
  and the exact words are in the dialog before anything is written.
- **The roadmap follows the scope** (`FeaturePlan.renderRoadmap`): it appears only for a product planned as milestones, above the Epics section. Now and Next show in full (progress, criteria, blockers, decisions, one **Next:** line); Later is one line each, so nothing far off is planned in detail early. The computer works out what is blocked and what to do next (`milestones.annotate`); the page never decides. Its buttons are small and secondary, since the page's one primary action belongs to the plan.
- **Verification reads in one card** under the job's hero (`verification_status.py`, shown by `verificationStatusHtml`): **Verified**,
  **Checking**, **Tests failed**, **Verification incomplete / blocked / outdated** or **Decision needed**. With work left it is
  **Not started**, never incomplete or failed; while a plan waits it is one folded line. It answers one question, whether the work met its requirements: a line per outcome
  (`requirement_status.outcomes`) with its status, and the reason when it failed or is blocked. A shortened line opens into its whole wording in place, never a second copy of it, and a line with nothing more to show doesn't open. Its acceptance criteria and evidence open inside it, and an outcome passes only when all of them do (**Passed with waiver**, never plain Passed, when one was waived). **Checking** comes from the run's actual step (`run_progress.checking`), never from a run merely being active. It has no recovery button and doesn't say what to do: the hero has the one button, chosen in `next_step.py` from the job's state and its evidence. A blocked requirement can be waived there, with a reason.
  It is a view over the job's existing states and the completion gate, never a second state system, and the page decides nothing:
  it says Verified only when the gate has no gaps. Test names, commands, skips, evidence and logs sit behind **Test results and evidence**.
  What the AI built and what was verified are different facts: the Parts card never says Complete against it.
- A decision shows what it decides. While a plan waits for approval (or to start), it sits right under the job's
  hero as "The plan to approve": summary, assumptions and risks, and each task with what "done" means and the files it
  touches, editable in place, with **Revise…** beside it. Once approved it folds back to Tasks.
- **Fix run routing:** Starting a fix (`action="debug"` or `action="fix"` with a job) transitions immediately with the shared Starting indicator and navigates directly into the fix job's run (`#/runs/<run.id>`). When the hero's next action is **Run fix**, the hero renders a single primary **Run fix** button directly under the optional note textarea (suppressing the duplicate top-right **Run fix** button), and the failure copy-log control (`#copy-job-failure-log`; it copies the open question when there is one, with the log of the run that asked, else of the newest run, `reportRun`) uses the standard `.btn.ghost.icon-only` size with inline loading spinner and temporary green check + **Copied** confirmation (`.is-copied`).
- **Titles & in-app question alerts:** Job table titles (`.job-table-row .job-title`) and list item titles (`.item .title`) wrap up to 2 lines (`-webkit-line-clamp: 2` / `line-clamp: 2`) on desktop and mobile before truncating. Newly arriving **Paused: needs answer** inbox items (the server's label for it is "Question for you"; `HomeStatus.reword` renames it in `api()`, and the job really has stopped whenever it shows; a question that doesn't hold the job is **Optional**) show a sticky warning notification in `#messages` with an **Answer question** link (and clear automatically once answered).
- A More menu is one short list, one line each with the description in the tooltip (`moreMenu(items, { compact: true })`). It is `Html.moreMenu`
  (html.js), so Settings pages use the same one; an item whose attributes start with `href=` is a link. Dividers
  group it, without headings, and it has only what fits the current stage. It holds secondary actions: never the status card's next
  step, never a link to somewhere else (a job's issue, pull request and tickets are chips beside its title, `jobLinkChips`), and never
  a setting (a job's are all in **Job settings…**, `dialogs.job_settings`, also opened from the run card). An action that deletes is
  last, below its own divider. "…" means it asks for something more first. It fits without scrolling; on phones it opens as a sheet
  over a dimmed page.
- **Job settings** opens with **YOLO** and **Free AI only**. Saving with YOLO newly enabled can start a ready plan immediately. A project-wide free-only rule stays locked. Expand **AI models** to choose a planner, builder or reviewer, or **Reset to automatic** to clear all three choices. **Computers** appears when there are multiple computers. The current computer always stays included. **Organization → Feature** appears when the project has features. **Save** applies only changed settings.
- **Server card:** status pill, uptime and actions in the header; then, only when the project has more than one server, a list of every server with its status (`.server-list`, one `.server-row` each, the picked one highlighted; rows, not a menu, because the names are long and the card is narrow); then a short labelled list (`.server-facts`: Ports, Code, Computer), each label carrying a tooltip. Technical details (services, Docker images, compose file, the Computer menu, the build tick-box, logs) live under **Details**. Say "Auto-starts for builds", never "App server".
- **Server row expansion:** each server summary uses the fold's own arrow, at its right. Its status, including **Online elsewhere**, has no second chevron.
- **Icon-only & dismissal controls:** Compact add controls use the `+` SVG (`#i-plus`) and overflow menus use the `⋯` SVG (`#i-more`) inside `.btn.icon-only` (a `--control-sm` square, `18px` icon, with `aria-label` and `title`; on phones the area that takes the tap is 44px). Dismissing a modal, dialog, or cancellable loading card uses a top-right `✕` (`.dialog-close-btn`) rather than an extra bottom `Cancel` text button.
- Nothing the app starts waits at a terminal. Runs from the app carry `ORCHESTRATOR_NONINTERACTIVE=1`
  (`child_env()`); in them, menus take their defaults, "press Enter" pauses don't wait, and a question that needs
  typed input ends that step with a clear line instead (`scripts/common.py`: `web_run()`, `interactive()`). Questions
  for you go to the job's page (Answer). Each action passes everything its script needs (Revise passes the job's
  models, machines and branch mode; `common.normalize_branch_mode` reads any menu's wording, so an older job's saved label works). The only terminal tools are the console, wizard and configuration menus
  (`TERMINAL_ACTIONS`), and the app reaches only the console, from the sidebar; setup, GitHub sign-in and device
  logs have app pages.

## Every page

- A change to the interface is checked by the UX and design review (`orchestrator/prompts/ux_reviewer.md`) after the code review. Its checklist ids
  (`ux.one-primary`, `design.overlap`, …) are the vocabulary for UI findings.
- The page's `h1` takes focus on navigation, so screen readers announce it. **Back** returns to the previous page, or to the page's parent when it was opened
  directly (`routeParent` in `app.js`).
- The phone tab bar floats above the safe area, and is opaque when reduced transparency is asked for. Other destinations are in the drawer.
- A page is reachable from the command palette (`Cmd/Ctrl+K`): add it to `PALETTE_PAGES`. The profile menu only navigates; it holds no controls. It is always at the right of the top bar: `setHeader` puts it there inside a project, `Account.renderBar` on the computer screens, and `profileMenuAction` runs its rows everywhere.
- Text fields on touch screens are 16px, so iPhone Safari does not zoom in. A control that sizes itself to its content needs `max-width`, and its parents `min-width: 0`.

## Action rows

Use `Html.actionRow` for Additional checks, readiness checks, documentation gaps and machine updates.
Pass a plain-text title. Escape dynamic values in markup slots. Omit unavailable actions and empty menus.

- Inherit row padding from `.item` with `--container-header-y` (12px) and `--container-pad-x` (20px desktop, 16px on phones).
- Center the action and optional overflow menu vertically against the summary. Keep an 8px gap (`--space-2`) between controls. Let names and metadata wrap.
- At 760px and below, use at least 44px (`--control-lg`) for both touch dimensions. Keep compact controls together. Set `wideAction` for longer labels such as **Check requirements** so the group moves below the summary at 480px and below.
- Put expandable content in `details` so opening it leaves the controls in place.

At 360, 430 and 1440px, check a long name, a row with no action, and a row with **Run** and **⋯**. Confirm both controls stay aligned when **Command** expands, and the overflow menu opens without clipping. Check that **Check requirements** fits on phones.

## Activity and progress

`run-progress.js` resolves indicators for jobs, runs and tasks from execution records, structured progress, and
connection status. It doesn't start work or decide what actions are allowed. A stored job label or an old run
record is never evidence that work is active.

| State | Evidence and treatment |
|---|---|
| Starting | A request to start or a live session before it reports work. The status card uses its normal loading indicator. |
| Planning, implementing, building, executing, verifying | A connected live run with the corresponding action, stage, or model call. AI status cards use the same 36 px orb; local operations use the UI spinner. Rows and the current lifecycle step use the 14 px ring. |
| Retrying | A live fallback or retry in progress gets the active treatment. Which model failed and why is always in the run's info panel (`#run-info-toggle`), **Skipped models**. Its full-width list shows the count, model name, provider/free tier and a concise reason; each row opens the recorded model ID and provider error. Unknown errors are not assigned a guessed cause. A reported delay before the next attempt is **Waiting to retry**, with a static icon. |
| Waiting for resources, queued, needs input | Use static icons and text. A connected run's input prompt takes precedence over a model or stage that was active before the prompt. `PtySession._looks_like_prompt()` ignores structured status/notice lines (`[waiting]`, `[progress]`, `[stderr]`, `[Stall Notice]`, etc.) and bare trailing `)`/`]` so idle model heartbeats never trigger false prompts. Real prompts expose `prompt` in `PtySession.summary()` and render an inline answer form (`data-run-prompt-form`) inside the status card posting directly to `POST runs/<id>/input` (with quick **Yes**/**No** buttons for yes/no prompts), pausing poll redraws while the input is focused. |
| Stopping, paused | Use static icons. A stop request freezes activity and preserves measured progress immediately, before its response arrives. |
| Complete, failed or blocked | Use static check or warning icons with a readable status. A completed run and a completed job remain distinct. |
| Connection unavailable | Use a static warning and keep the last reported measurements. A remote snapshot doesn't animate on its own. |

Task rows use the server's individual task attempts and dependency states. A parallel wave can have working,
queued, and waiting tasks at the same time. The next ready task is not shown as executing until it has evidence.

UI loading is separate from execution status. A run that is going always shows a determinate bar with its percentage, starting at `0%` when nothing has been
measured yet; there is no looping bar. Numbered runs (`Step 1 of 3`, `Task 1 of 2`) show a determinate bar immediately starting at `0%` with a smooth CSS width transition. A single task or step isn't counted ("1 of 1" reads as
finished). Determinate run bars show the measured percentage beside the bar (`40%`), while the stage and task count are not repeated below it (the status and "Task 2 of 5" already say them). Determinate bars use reported counts, finer planning/task milestones (`RunProgress._advance_planning`), and bounded monotonic nudges on real non-noise AI/tool activity (`_nudge_activity_progress`) that never cross the next milestone; spinner noise and stalls move `0%`. The backend also never lowers a run's percentage (`RunProgress.snapshot`), accepts `[progress] {"event":"progress","fraction":…}` inside a numbered step including the worker's own bookkeeping lines (`[4/4] …Pull Request`), and paces a running model call by that model's median recorded turn (`RunProgress._creep`, `step_timings.typical_ai_seconds`, at least 3 turns, capped at 90% of the step). Lists and the run page both read `computeProgress`. Stop and
input states keep the last measured value without animation. The job hero has no decorative sweep. Continuous
animation respects reduced motion, pauses in hidden tabs and uses the same page clock across redraws. A stable
run-page status region announces phase changes, while the polling timeline remains quiet.

The job failure card’s share icon copies a diagnostic report to the clipboard. It distinguishes the selected run’s log from the job’s test output and explicitly identifies missing run logs. Review failures include the recorded stage and cause when available. Log access follows the existing role restrictions.

The Terminal expand/collapse control fills the app viewport and animates between the inline panel and the expanded panel in both directions (`--motion-medium`). The same terminal stays attached; its layout space is reserved, and resizing is not repeated on each animation frame. Escape collapses it, Ctrl/Meta+Shift+F toggles it, and reduced motion makes the change immediate. Leaving the run clears the expanded state.

## Containers, heroes and callouts

Callout and hero containers (`.status-card`, `.banner`, `.notice`) frame actionable status, warnings and next steps:
- **Tone pairing**: Tinted containers pair tone borders with matching soft backgrounds (`--warn` + `--warn-soft`, `--accent` + `--accent-soft`, `--ok` + `--ok-soft`, `--bad` + `--bad-soft`). Text uses `--text` or high-contrast ink tokens.
- **Visual hierarchy**:
  - A status card's title (`.status-title`) is an `h2` in `--type-page`, `--weight-bold`, line-height 1.3. It never uses a tiny pill badge for the container's title.
  - The description (`.status-text` or banner body) uses `--type-body`. Spacing between title and description is `--space-1` (4px) to keep them grouped.
- **Button sizing & proportions**:
  - Primary **Retry** and **Resume** buttons in `Html.statusCard()` are normalized (e.g. `Retry planning` → `Retry`, `Resume run`/`Resume planning` → `Resume`, without mismatched play icons) and placed top-right on `.status-title-row` (same row as the card title, matching `#plan-run`).
  - All other status card actions sit in one row at the bottom right, the main one last (`.status-actions`), on every screen.
  - Banners use `.btn.small` (`min-height: var(--control-sm)`).
- **Container geometry & vertical rhythm**:
  - Border radius uses `--radius` (`--r-lg`, 12px).
  - Every container (`.card`, `.status-card`, `.banner`, `.notice`, `.rec-callout`, `.project-card`, `.account-card`, `.signin-card`, `dialog form`, `.stat`, `.skeleton-card`, `.np-section-card`, `.configuration-chooser-group`, `.run-timeline`) follows the canonical 4-tier vertical rhythm tokens defined in `:root` (with mobile overrides at `<= 760px`):
    1. **Top of container to title & outer vertical inset**: `--container-pad-y` (`16px` desktop / `12px` mobile) with `--container-pad-x` (`20px` desktop / `16px` mobile); tinted title bars (`.card-h`) and list rows (`.item`, `.setup-item`, `.branch-meta-row`) use `--container-header-y` (`12px`) vertically and `--container-pad-x` horizontally.
    2. **Below title to first content**: `--container-title-gap` (`12px` desktop / `10px` mobile) — consistent whether a container uses a separate header row (`.dialog-header`, `.project-card-header`) or an inline heading (`.card-b > h3`); a status card groups its title and sentence more tightly (see **Status card**).
    3. **Between related sub-content items**: `--container-sub-gap` (`8px`).
    4. **Larger divides between distinct sections**: `--container-section-gap` (`16px` desktop / `12px` mobile) — used between sibling sections (`.view`, `.stack`, `.card-b.stack`, `#dialog-body.stack`) and around full-width section dividers (`.job-steer`, `.job-review-summary`, `.job-decide-routes`, `.run-status-details`, `.project-card-actions`, `.dialog-actions`, `.setup-group`, `.arch-change`).
  - **Explanations on demand**: how a number is worked out goes behind an "i" beside the heading, not in a footer: `infoTip` for a sentence, `infoPopover` for more (opens on tap, closes on Escape). A percentage or a coloured bar is only for something measured; an estimate is a plain count.
  - **Divider lines**: a line between two things (rows, parts, sections) is `1px solid var(--divider)`, which is stronger than `var(--border)`. `--border` only outlines a card, field or button.
  - Rendered Markdown uses the same spacing tokens for headings and text blocks. List items have a small gap, and the first and last blocks sit flush with the content inset.
- **Job lifecycle stepper & next step clarity**:
  - The job page (`pages.job`) draws the status card, Verification and links to the pages under it: `#/jobs/<id>/<section>`, or `#/remote-job/<machine>/<id>/<section>`, for each of `JOB_SECTIONS`. One function reads the job and draws either; a link to a part that is on another page (`data-scroll-to`) goes to that page (`JOB_SECTION_OF`).
  - Above the steps, `jobAppPreviewHtml` links to the app the job built, only when it can be opened: the job has built something, its branch is the one checked out in the project folder, and that branch is running live (opens `#/preview`) or has a published link that hasn't expired (opens in a new tab; says when newer changes aren't in it). Otherwise nothing is drawn. Its button is plain, since the status card has the page's one filled button.
  - A job's History page presents a 5-phase cyclical oval lifecycle stepper (`.job-stepper` / `.job-oval`): top arc `Plan → Build → Verify`, right curved connector down to bottom arc `Document → Decide`, a dashed left curved return arrow closing the loop back to `Plan`, and a clean, muted `Iteration #` hub (`.job-oval-center`, grey on every iteration) in the center (with step and cycle details in tooltips rather than sub-text or step icons).
  - Completed steps highlight green (`--ok` / `--ok-soft`), the current step is accent while a run is going, amber (`--warn`) when it needs you or is blocked and plain otherwise, failed steps highlight red (`--bad` / `--bad-soft`), and upcoming steps remain muted. Subsequent fix/re-plan cycles partially reset downstream steps, and iteration **Version history** (with `Undo iteration` and assumed defaults: only real guesses, `product_hypothesis` or `default_assumption`, one row each with a `#i-pencil` button that adds the change to the steer box, reopening an archived job first, or says why it can't) has its own page (`#/jobs/<id>/versions`), opened from the job's **⋯** menu. `Document` is auto-skipped on `quick-fix`, `bug-fix`, `bug-investigate`, `coverage`, `test-audit`, and `tests-only` jobs unless docs changed.
  - The hero card leads with its title (what's needed, e.g. "Approve plan"), says why and what to look at, and shows the active-run `Now:` line (`.job-hero-next-preview`), latest meaningful AI/tool activity (`.job-hero-activity`), **Stop** and **View progress** while running, and remaining machine disk space (in its small facts, from `GET /api/state` `disk_free_bytes`) along the bottom only when disk space is directly relevant (low disk space or disk-blocked) (no separate `activeRunCard` above the stepper). When automatically stopped/blocked, the hero surfaces only the stop reason and recovery actions (hiding unrelated feedback/YOLO banners). On failures/blockers, a `#i-copy` icon button sits top-right on the title row to copy failure details and the latest run log in one click, and machine-scoped blockers (including low disk space from structured blockers, `last_error`, unreported run failures, or live `state.disk_low`, followed by consolidated missing toolchains/packages/services behind a single catch-all **Set up environment…** / **Install `<Tool>`…** button rather than per-dependency button spam, taking priority before showing **Run fix** / **Resume** / **Start**) offer **Free space** or **Set up environment…** and a capability-verified 1-click **Run on `<Peer Name>`** failover button when an eligible online peer is available; sign-in blockers hide the fix input and **Run fix** button. On review-ready / decide jobs, `.job-decide-routes` provides explicit **Build again**, **Frame again**, **Try again**, and **Pause / Close** redirect actions alongside the primary release button, and `.job-review-summary` sits as a full-width band inside `.job-hero`. No badge row above the title.
  - The open question (`#clarify`, `askHtml`) is in the status card, said once, and that is the only place the page answers it: **Send answer** or **Let AI decide**; for the quality gate **Keep it** or **Undo it** (no **Undo it** for the project's settings: the builder can't undo those). While the status card has something else to say first (setup, no AI, a run going) it heads the questions card instead. **Earlier questions** (`#clarify-history`) is a closed fold of what was asked before; it opens as **Questions** when one is unanswered, places a right-aligned `#i-download` dropdown menu (**Copy chat** / **Export chat**) on the title row, and puts status flags (`blocking`, `non-blocking`, `auto-answered`) on a row below the title.
  - A plan its review sent back (`planReviewStop`) reads the same on the job page and on the run that ended there: where it stopped, **To fix**, what YOLO already tried, what **Retry planning** does; the reviewer's own words are folded. It is said once: no "Also unresolved", no **Job now**, no plan brief. A finished planning run shows the plan only when it waits for approval or an answer.
  - A run that simply works has no status card: the steps say what it is doing. `runStatus` draws one while it runs only for a state that isn't animated (`RunProgressView.animated`: a question, a stop, a lost connection, a wait) or a full disk. Its facts and settings (`runStatus(…, {info: true})`, drawn by `drawLiveRun`) are the line above the steps and the panel behind `#run-info-toggle`. Don't add live status to the card.
  - A finished run's card has one control for its job: the next step, **View progress** (with **Job now** linking to the job), **Set up** when something is missing, or **Open job**.
- On Run pages, **Run details** (machine(s), duration, models, skipped models, space available, result, and raw technical output) and read-only launch settings (`YOLO` and `Free AI only`) stay behind the `#run-info-toggle` (**i**) button (`#run-live`, `drawLiveRun`) **always**—both while running and after the run stops or finishes—and never move onto the top status card. Inside `.run-info`, facts render in two flat `label value` columns (no rules, boxes or nested folds), and a ticking time updates its own text rather than redrawing the panel. **Space available** lives there; for active runs at or below the build minimum it is also a card of its own with **Free space**. For developer console sessions (`action === "console"`), `#run-live` and `#run-info-toggle` stay hidden. The info panel has monotonic activity-driven task progress (`step_fraction` advancing on observed AI/tool activity before `BUILDING`); the live Timeline filters spinner/hook noise to display up to 3 recent meaningful activity updates under the active model call; finished runs place a `#i-share` copy/export log menu in the upper-right header, and a `#i-refresh` rerun icon only for a run that belongs to no job (a build, a test run). A run of a job is a record of one attempt: what its page offers to do about the job comes from the job's own state (`runRecovery` in `app.js`, the same `state.next` the job page shows), is started as a recovery of that run (`recovery_of`), and is replaced by a link (View job, View run, Open job on that computer) when the job has moved on, is complete, is on another computer or has a run going; with the job's state not loaded yet, it offers nothing that changes the job. A failure keeps its diagnosis on an older run's page but not its recovery controls. A finished run of a job says three things, kept apart (`runOutcome`/`runOutcomeHtml`): what happened to that attempt (history), **Job now** (read from the job, so a failure a later run settled reads as history, in neutral colours, not as a blocker), and the one action the job offers; raw errors, provider text and commands stay behind the **i** button, work is called saved only when the run recorded it, and a reason nobody recorded is said to be unrecorded. Words: *Stopped by you*; *Run interrupted* (quota, an unexpected end); *Connection lost*; *Build failed* / *Tests failed* (genuine failures; `Failed` is reserved for them); *Verification blocked*; *Decision needed*; *Tests passed, task not done* (formatted concisely via `run_result.format_unconfirmed_detail`); *Run completed* (never *Job complete*, which only the job's own state may say). The page re-reads the job every ten seconds and draws status and action together from the same copy. Only show recorded launch values. Link to the current job’s settings when the owner can edit it.
  - On Documentation, **Gaps** rows use uniform right-aligned primary **Fix** buttons opening a chooser modal (Use AI, Write manually, or Import file); **Repository docs** places `#i-download` export in its card header; job and feature snapshots live on their respective pages.
  - On AI Tools, provider rows and supported-model trees start collapsed by default, tool abilities scan silently in the background (showing only usage-limit holds), and the "AI models updated" toast advances its baseline on first display so it does not repeat across reloads.
  - The **Progress** card clearly separates task completion count, active/next builder task, remaining tasks, and verification status.
- **Job Tasks and Plan**:
  - Tasks appear above Plan once. The Tasks header displays a dynamic run-breakdown pill (`1 run`, `1 batched run`, `N sequential runs`, or `N runs · M waves (parallel)`) explaining how the job executes. Multi-wave and parallel tasks display `Wave K · Parallel` or `Wave K · After T1` badges, and all active tasks in a running parallel wave display `In progress` simultaneously. Long task descriptions (>140 chars) format into scannable sentence bullets with a `More (N)` fold and basename file chips. Each task shows completion and a run count that expands to the associated runs.
  - The **Runs** table sits directly above Tasks in `.job-table` format with a 5-run cutoff and **Show more** up to 25 runs (without a stage/model summary footer).
  - Plan shows a short bullet summary, with **Full brief** for viewing or downloading the Markdown and **Edit brief** for changing it.
- **Modals & dialogs**:
  - `formDialog` hides Cancel when there is nothing to cancel (its main button is OK, Close or Got it, or says the same as Cancel).
  - A confirmation (`runAction`) has the name of the button that was pressed, as its title and on its main button. A label over three words, or no button, leaves the action's own title.
  - All modal titles (`dialog h2` and `.feedback-title`) share one consistent heading style: `var(--type-page)`, `var(--weight-semibold)`, `line-height: 1.3`, `letter-spacing: -0.01em`, `color: var(--text)`.
  - Connector modals place a primary blue `Login ↗` button in `.conn-login-top` (bottom padding/margin `--space-4` + `1px solid var(--divider)` divider) above the form fields, and an inline `Get token ↗` link next to every secret token field label.

## Architecture (Product page)

- Each option says what it is built with and offers the design systems that run on that stack (`archDesignHtml`); the first is the best fit. Switching one selects its option.
- The details under the options are the recommended option's. Selecting another hides them, along with **Request changes** and **Decide later**, and the main button
  becomes **Work out details**: it sends the choice, its design system and any note as a request for changes. Only then can that option be approved.
- The answer keeps that request as its note (`archPickNote`, read back by `archPicked`). If it came back with another option or design system, a banner says so and
  approving asks first (`archNotKept`). Switching the design system back in the list settles that one.
- The design system goes along with an approval only when there was one to pick, so a computer on an older version still understands it.
- Once approved, **Change** beside the design system starts a tweak. What the choices mean and how they are matched is in `docs/architecture-step.md`.

## Home and navigation

- One list of jobs, with no second "waiting" list; its sections (`sectionHtml` in `pages.home`) are the filters' own groups, so a filter opens one of them. Rows follow `HomeStatus.buildOrder`, then the newest. The row opens the job. Rows are drawn by
  `jobTableRow`, and what a row holds is in the conventions. On a phone the state's icon has its own column and the state is plain coloured text. Say "parts", not "sub-jobs".
- Approvals and blockers that several jobs share are one banner inside the Jobs card (`#home-project-status`, home-status.js), at most two lines when closed. It
  never calls the whole project blocked. Home has no YOLO or Free AI only switch: both are chosen per job on **New job** (`executionSelect`). The top card is **Prompt**: the project's creation prompt, shown only when there is one (`#home-top-card`, `#home-creation-prompt`). Tool permissions live under **Advanced settings → Auto-approve commands**. On the empty **Product** card, **Write it** and **Draft with AI** sit in `.status-actions` while the `⋯` menu (**Other ways to start**: **Import PRD**, **Reverse engineer**) sits on the right side of the **Product** header row (`.card-h`). The **Product** card moves to the bottom, closed, once its sections are complete.
- Every row tells its own story: a job whose computer is offline says so on its row, and a request whose planning failed is a row in the same list (`HomeStatus.planningRow`), counted by the
  filters. Its button retries at once; tapping the row opens what happened and **Keep in history**. The first job is visible on a 390 × 844 phone.
- Archiving removes the row in place (`removeJobRows`) and Undo puts it back (`restoreJobRows`). Home's 5-second refresh skips while a row is open, being swiped or leaving.
  A row from another computer swipes too (`data-archive-remote`): its owner archives it on its next sync, and `remoteArchivePending` hides it here until then, for a day at most.
- **Information depth.** Home is for monitoring and navigation, the job page for managing work, the run page for inspecting execution. Each shows more than the one before instead of repeating it:

  | Information | Home | Job page | Run page |
  |---|---|---|---|
  | Title, current status | yes | yes | yes |
  | Last modified | no | yes | no |
  | Parts progress | while it runs | detailed | no |
  | Blocker | status and reason | explanation | the failure |
  | Recovery action | one button when it needs you | yes | when it applies |
  | Tasks | no | how many are built; its Plan page has them | yes |
  | Earlier runs | no | its History page, which can show one task's | no |
  | Computer | only when it's offline | yes | yes |
  | Git branch | no | details | details |
  | AI models | no | its Settings page | yes |
  | Build and test results | no | summary | detailed |
  | Timeline, terminal output | no | no | yes |

- Actions belong to the page for what they act on (Tests: run, build, coverage; Delivery: send a build; Device logs: pull; Readiness: environment checks and the setup checklist). Home has no menu of them.
- The sidebar leads with what people open most (Home, Activity, Product), then Build & ship (Tests, Delivery, Git, Device logs) and Review (Check-up, UX review, Analytics, Docs). Settings is one entry: Configuration, whose "Set up" group holds Readiness, Connections and Projects. "Finish setup" sits at the top of the sidebar only until the required setup is done. The phone tab bar is Home, Product, Create (a menu: New job, New project), Activity, Tests; on wider screens **New job** is on Home's Jobs card.
- One home per setting. Check-up is about the product; Readiness is about whether jobs can run here (setup checklist, build tools, tool and health checks); Slack alerts are on Connections; Orchestrator's guides are in Docs; archived jobs are a filter on Home; the test case library is under Tests (`#/tests/cases`). The terminal console's Configuration menu uses the same groups and names (checked by `MenuParityTests`).
- A route that moves keeps its old address working: add it to `routes.js`, which sends old links to the new place with their query.

## Sign-in

- Provider sign-in uses the pop-up. A blocked pop-up is explained ("Allow pop-ups for this site"), never silently turned into a full-page redirect: that flow fails with "Unable to process request due to missing initial state" in browsers that partition storage between the site (`swift-orch-web-20260923.web.app`) and Firebase's auth domain (`swift-orch-web-20260923.firebaseapp.com`). Full-page sign-in is offered as an opt-in link, with a warning.
- To make redirects work everywhere, set `authDomain` in `app.js` to the site's own domain, after adding `https://<site>/__/auth/handler` as an authorized redirect URI in Google Cloud (Credentials > the Web client), as the callback URL of the GitHub OAuth app, and as an Apple Services ID return URL. Setting it first makes Google answer `redirect_uri_mismatch` (checked 2026-10-02).

## Product requirements

- One document, six optional sections, shown in full on the Product page: one card each, always open and in the document's order. A filled one has a blue heading, one still to write a yellow one with its guidance. The **Product requirements** card above them holds the status and the links to each part, and never repeats the pitch. Home shows a short card. Guidance text is written for people who are not technical and may not know yet: "say so" is always an acceptable answer.
- Anything the AI changes on its own is announced, shown as a diff in the history, and undoable. Never edit the document silently; never take a section's text away.
- A change that arrives from another computer (source `sync`, "synced from another computer" on the Product card) follows the same rule: a history version, an announcement, undoable. When two computers changed a section, both texts are kept.
- Sharing with other computers is on by default, said plainly ("on by default") with **Stop sharing** beside it per kind; a public repository gets a warning saying who can read it. If a policy holds a kind back, the question says where it would go and who could read it, and the safe choice leads.

## Messages

Everything the app tells you appears the same way: a short message over the top of the page (`messages.js`; `toast(...)` and `notify(...)` in `app.js`). It sits 16 px from the top, centred, at most 560 px wide, with 8 px between messages, above open dialogs, and never blocks the page behind it. The YOLO save message confirms that the default applies to new jobs.

| Kind | Use for | Stays |
|---|---|---|
| success | something you did worked ("Saved", "Copied") | 4 s |
| info | something you should know ("Product requirements updated…") | 6 s |
| warning | needs your attention but nothing failed ("Pick at least one platform") | 10 s |
| error | something failed | 10 s |

- `sticky` for something that lasts as long as its cause (can't reach Orchestrator; an update waiting for you). Give it an `id` so it updates or clears instead of repeating.
- A message with actions (Undo, See what changed) stays at least 10 s. Hovering or focusing a message holds it open. Every message has a close button. At most three show at once.
- Wording: one or two short sentences, in plain words. Say what happened, then what to do if there is something to do. No raw browser or server text ("Failed to fetch"): add it to `errors.js`. Success is past tense and tiny ("Saved"). Use "…" only for something still in progress ("Retrying…").
- Not messages: what describes the page you are looking at (a job that can't start yet, features that overlap, a page that couldn't load) stays on the page next to its content.

## Computer cards

A computer's card in **Manage computers…** shows its name, one status, when it takes jobs from your other computers, and at most one primary button, chosen in one place (`Account.machineState`). Connection, saved work and fitness to take work are reported separately; a check or repair in progress is never shown as a failure and never offers a repair, and one that outlives `Account.CHECK_TIMEOUT` becomes **Connection unavailable**. Everything technical (hardware, versions, AI inventory, snapshot age, connection provider) is in **Computer details**, and choices are in **Computer settings**: both are dialogs, so a poll that redraws the cards never closes them, and the redraw keeps open menus and focus. There is one flat **⋯** menu per card: no nested menus, and what the card already offers as its main button is not repeated in it. Saved (snapshot) data stays reachable when a computer is offline and is always marked read-only and possibly out of date.

## OpenCode connections

Settings and job recovery share the provider list. When connecting dl.new Free, Z.ai or Nous Portal, the key dialog explains that a short test prompt uses no project data. A saved key and a ready model are separate states. Show a model as ready only after discovery on that computer. The [free provider guide](user-guide.md#more-free-providers-through-opencode) lists environment variables, model updates and quota behavior.

## Ask AI

It uses the standard page header, Back link and mobile bottom bar. The project picker stays in the header next to the chat export action, and the conversation
scrolls above the composer.

## Design audit coverage

A page counts as reviewed only when the states below were captured and looked at, not when its URL was. Reviews run at 360, 430 and 1440 px, light and dark, with the extra interaction states where they apply.

| Area | States that must be captured |
|---|---|
| Home | job rows (running, needs you, done), the shared banner, navigation |
| Job detail | planning, building, paused, failed, blocked, review-ready, complete |
| Run detail | active, interrupted, failed, successful, historical (the job has moved on) |
| New job | intake, refinement, attachments, options |
| Product | requirements, architecture, features |
| Configuration | settings, switches, provider connections |
| Machines | online, offline, syncing, unavailable |
| Tests and verification | results, failures, recovery |
| Activity | run history, status consistency |
| Git and delivery | branch controls, progress, destructive actions |
| Dialogs and notifications | confirmations, errors, success, loading |

## Page and route reference

Every registered page in `orchestrator/web/static/app.js` and its route structure (aliases in `orchestrator/web/static/routes.js` redirect automatically with query parameters preserved):

| Route | Page handler | Purpose & key controls |
|---|---|---|
| `#/` | `pages.home` | Project home: Prompt card (when the project has a creation prompt), Product card (header `⋯` menu when empty), Jobs card with filters (**Needs you**, **In progress**, **Done**, **Archived**), job rows with inline primary action, and planning failure rows. |
| `#/new` | `pages.new` | Unified New Job intake: one request box, optional shortcuts, attachments/context (`+`), **YOLO** / **Free AI only**, refinement, and job creation. |
| `#/product` | `pages.product` | Product requirements (`docs/product/prd.md` six sections), history/undo, **Import PRD**, **Draft with AI**, **Reverse engineer**, plus `?section=epics` and `?section=architecture` (also reachable via `#/architecture`). |
| `#/jobs/` | `pages.job` | Job detail (`#/jobs/<id>`): hero status & primary action, tasks & criteria, changes diff, clarification history, and run history. |
| `#/jobs/<id>/versions` | `pages["job-versions"]` | Show only the Version history heading, without a job subtitle. Select a dated iteration to inspect its summary and commit. Owner restore appends a checkpoint on the clean job branch, resets task completion and requires review. Identical commits can restore distinct saved requirements only. |
| `#/remote-job/<machine>/<id>` | `pages["remote-job"]` | Read-only snapshot of a job kept on another computer with **Continue here** / bring-over actions. |
| `#/activity` | `pages.activity` | Live and historical runs (`#/runs` alias) plus execution summary metrics. |
| `#/runs/` | `pages.run` | Run detail (`#/runs/<id>`): live/terminal status card, **Timeline** steps, **Terminal** output with keybar, and outcome-specific recovery actions. |
| `#/tests` | `pages.tests` | **Test settings** (default command), **Additional checks** (`test_commands`), **Coverage** (**Calculate** & **Edit groups**), **Suites by framework**, suggested test setup and a conditional **Test frameworks & tools** list. The list uses project evidence first, followed by platform suggestions. Its contents do not enable Run all tests. |
| `#/tests/cases` | `pages["test-cases"]` | Test case library (`#/test-cases` alias), requirement coverage, and case definitions. |
| `#/code-quality` | `pages["code-quality"]` | Code quality hotspots, complexity, oversized files, and dependency cycles. |
| `#/packages` | `pages.packages` | Detected libraries/plugins, updates, and **Add package**. |
| `#/git` | `pages.git` | Repository remote, branch switcher, **New branch…**, Pull/Push, and uncommitted changes diff. |
| `#/delivery` | `pages.delivery` | Build & send to testers (iOS, Android, Web preview, custom file) and Docker **Servers** card. |
| `#/delivery/setup` | `pages["delivery-setup"]` | Delivery prerequisites, signing keys, Firebase configuration, and CI setup (`#/ci` and `#/config/xcode-cloud` aliases). |
| `#/measure` | `pages.measure` | Product success metrics, feature KPIs/guardrails, and **Work across computers** placement metrics. |
| `#/ux-review` | `pages["ux-review"]` | Screen capture configuration, usability/design review passes, and findings. |
| `#/project-docs` | `pages["project-docs"]` | Project documentation index, feature specs, job records, and per-file AI drafts. Resolve → Draft with AI requests a read-only draft at `POST /api/docs/draft`. Save document uses `POST /api/docs/file`. High covers missing product requirements or build and test instructions. Medium covers missing architecture, README or docs. Low covers stale README and unmarked plans. Severity helps prioritize work without blocking execution. |
| `#/checkup` | `pages.checkup` | Operational readiness (`#/readiness`, `#/setup-checklist` aliases), setup checklist, tool/environment checks, and technical debt. |
| `#/devlogs` | `pages.devlogs` | App runtime sessions and crash diagnostics from the central log store. |
| `#/connections` | `pages.connections` | External integrations (Jira, Trello, Sentry, Figma, Datadog, Slack, MCP servers). |
| `#/projects` | `pages.projects` | Tracked projects list with GitHub/Local filters, language breakdown, switch, add, and forget. |
| `#/new-project` | `pages["new-project"]` | Guided wizard to describe and scaffold a brand-new project with PRD and starter checks. |
| `#/import-project` | `pages["import-project"]` | Guided import of an existing repository (stack detection, config, docs, optional PRD draft). |
| `#/config/ai` | `renderAi` | Connected, Available to connect and Not installed, each with a card per kind (Local models, AI tools, Providers via OpenCode). What is set up says Ready, else what it needs; a provider that isn't connected has only its Connect button. Groq is offered only for disconnecting. An opened tool (`.ai-tool-details`) is a tinted panel without lines: facts (`.ai-facts`), then its buttons, sign-in last, then the folds. Counts reflect free-only settings, connection state and usage limits. |
| `#/config` | `pages.config` | Configuration index and sub-pages: `ai`, `models`, `ai-instructions`, `fleet`, `access`, `alerts`, `email`, `updates`, `verification`, `firebase`. |
| `#/help` | `pages.help` | In-app help index, glossary, and links to bundled guides (`#/config/documentation` alias). |
| `#/docs` | `pages.docs` | Bundled Markdown documentation reader (`#/docs/user-guide.md`, `getting-started.md`, `recommended-mcp-plugins.md`). |
| `#/preview` | `pages.preview` | Live preview under Home. Requests sent here show their running card under the frame (remembered per browser), and UI Select tints the frame with a faint grid. The shared header shows the current branch, Back, UX review and owner-only public link controls. On another device it asks the computer for a private link (`POST /api/preview/remote`); if `cloudflared` is missing the reply is `{needs}` and the frame offers **Install cloudflared** (owner only), which confirms in a dialog naming the command and computer, then runs `POST /api/tools/install` and retries. |
| `#/console` | `pages.console` | Interactive browser terminal attached to the Orchestrator developer console. |
| `#/file` | `pages.file` | In-app source and log file viewer (`#/file?path=...`). |
| `#/auto-improve` | `pages["auto-improve"]` | Create a local AI job targeted at improving Orchestrator itself. |
| `#/features` | `pages.features` | Legacy redirect to `#/`. |

### Planning attempts in job history

A planning process can exit normally while review fails. Job history uses the recorded plan outcome to distinguish failure, missing AI capacity and pending approval. Expand a planning group to see earlier attempts. The main row opens the newest attempt. Task filters retain individual attempts. Explicit edits stay separate. For older records without a correction flag or parent link, consecutive YOLO revisions following a failed review are grouped by inference.

Blocked verification names the missing dependency and keeps pending criteria folded. View requirements scrolls to and focuses the current job’s requirements when present. It never changes the route. Keep prerequisite actions together below the explanation on small screens.

YOLO allows up to one, two or three corrections after the initial review for small, medium or complex work, subject to the shared retry budget and a soft time limit. Detailed requests use 75% of the scope time allowance and partial requests use 90%, rounded to minutes. Sparse requests use the full allowance. Structured details delegated to the builder require evidence in code review. A stalled correction triggers one focused revision. If that also stalls, planning stops. Retry planning uses the latest plan and unresolved findings. Eligible plans continue through the existing scheduler and verification checks.

### Quick actions

Pass page commands through the page’s `actions` field. The shared header groups two or more labeled commands in a lightly bordered panel. The label sits beside the buttons on wide screens and above them on phones. Buttons wrap in their original order. Single actions and standalone menus keep their usual placement.

On Tests, show **Quick actions** only when discovery finds a suite with runnable tests. Apply the suite filter after checking availability. With no tests, show one **Add tests** prompt and omit coverage figures and calculation controls. If discovery fails, offer **Try again**. Keep configured checks available independently. With runnable tests the group contains **Distribute build**, **Expand coverage**, and **Run all tests**. **Recalculate** stays in Coverage. The profile menu and setup indicator remain separate.
