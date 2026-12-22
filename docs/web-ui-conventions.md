# Web UI conventions

Short rules so new pages feel like the existing ones. They describe what the UI already does;
the checks that can be automated live in `tests/test_web_ui.py`.

## One primary action per screen

- A page has at most one filled (primary) button, and it is the thing most people come to do:
  **New feature** on Features, **Run all tests** on Tests, **Send current branch** on Delivery.
- A job's primary action is the hero button ("Run fix", "Mark complete", "Answer"). It is never
  repeated in the job's More menu, a tile, or a banner.
- Everything else goes in one **More** menu, in the page header or on the item it affects.
- Rows may carry one small button for that row's next step (Waiting on you, Ready to ship).

## Where actions live

- Page-level actions: top right of the page header.
- The profile menu is for navigation: an identity header, then rows that each open one place or do one thing. No controls,
  folds or submenus inside it; settings live on their own views.
- Item-level actions: on the item (card header or row), not in a separate toolbar.
- Destructive actions are last in a menu, styled as dangerous. Prefer **Undo** (10 seconds) over a
  confirmation dialog when the action can be reversed; keep the confirmation when it can't
  (Discard job deletes a branch).

## Plain words first, detail on request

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

## Cards

- The header is a title bar (tinted, section-title heading): the title on the left, a count may sit beside it, actions on
  the right.
- At most two visible actions, as small buttons, the secondary one first and the main one last; anything else goes in a
  More menu.
- Labels are one verb when the card names the object: **Edit**, **Raw**, **Add**, **Attach…**, **Run**. Name the object
  only when it would be unclear next to the title ("Edit" on the Brief card, not "Edit brief"). The button's tooltip
  can say it in full.
- A button that creates something is the plus icon and what it creates ("+ Add task"), on the right of the heading it adds
  to. Never a plus on its own.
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
  status card says why the last run stopped, then what is missing, as two things. Proof from a run or a device isn't a file to add:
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
- **Fix run routing:** Starting a fix (`action="debug"` or `action="fix"` with a job) transitions immediately with the shared Starting indicator and navigates directly into the fix job's run (`#/runs/<run.id>`). When the hero's next action is **Run fix**, the hero renders a single primary **Run fix** button directly under the optional note textarea (suppressing the duplicate top-right **Run fix** button), and the failure copy-log control (`#copy-job-failure-log`) uses the standard `.btn.ghost.icon-only` size with inline loading spinner and temporary green check + **Copied** confirmation (`.is-copied`).
- **Titles & in-app question alerts:** Job table titles (`.job-table-row .job-title`) and list item titles (`.item .title`) wrap up to 2 lines (`-webkit-line-clamp: 2` / `line-clamp: 2`) on desktop and mobile before truncating. Newly arriving **Question for you** inbox items show a sticky warning notification in `#messages` with an **Answer question** link (and clear automatically once answered).

- A More menu is one short list, one line each with the description in the tooltip (`moreMenu(items, { compact: true })`). Dividers
  group it, without headings, and it has only what fits the current stage. It holds secondary actions: never the status card's next
  step, never a link to somewhere else (a job's issue, pull request and tickets are chips beside its title, `jobLinkChips`), and never
  a setting (a job's are all in **Job settings…**, `dialogs.job_settings`, also opened from the run card). An action that deletes is
  last, below its own divider. "…" means it asks for something more first. It fits without scrolling; on phones it opens as a sheet
  over a dimmed page.
- **Server card:** status pill, uptime and actions in the header; then, only when the project has more than one server, a list of every server with its status (`.server-list`, one `.server-row` each, the picked one highlighted; rows, not a menu, because the names are long and the card is narrow); then a short labelled list (`.server-facts`: Ports, Code, Computer), each label carrying a tooltip. Technical details (services, Docker images, compose file, the Computer menu, the build tick-box, logs) live under **Details**. Say "Auto-starts for builds", never "App server".
- **Server row expansion:** each server summary uses the fold's left-hand indicator. Its status, including **Online elsewhere**, has no second chevron.
- **Home job rows:** Jobs is the primary Home content. Each row gets a title, one status with its reason (when not already stated by the status label), and at most one button (such as **Set up** or **Review**); everything else belongs on the job page. Omit dates, archived-part counts, and duplicate **⋯** archive menus on rows — archiving is done by swiping left (a flick, a slow drag past 40% of the button, or a two-finger trackpad swipe) or from the job page. Requirements and technical details expand in place. Use at most one compact banner inside Jobs for grouped approvals or shared blockers, with up to two lines of supporting text when collapsed. Group remote jobs visually and respect their machines' action availability; show a shared offline notice once. Under normal conditions, the first job should be visible on a 390 × 844 mobile viewport. Keep unsuccessful planning history collapsed when jobs exist, and review possible existing work before retrying ambiguous requests. Archiving removes the row in place (`removeJobRows`, which also reveals the next hidden row) instead of re-rendering Home, and Undo puts it back (`restoreJobRows`); Home's 5-second refresh skips while a row is open, being swiped or leaving. Rows from another computer swipe too (`data-archive-remote`): `POST jobs/archive-remote` records the event (`account.record_remote_archives`, sent with this computer's archive events), the owner archives its copy on its next sync (`apply_job_archives`), and `remoteArchivePending` keeps the row hidden here until that computer's snapshot shows it archived (a day at most).
- **Icon-only & dismissal controls:** Compact add controls use the `+` SVG (`#i-plus`) and overflow menus use the `⋯` SVG (`#i-more`) inside `.btn.icon-only` / `.btn.icon-only.small` (uniform `--control-md` `40px` square hit target on desktop, `--control-lg` `44px` on mobile, `padding: 0`, `.icon` `20px` / `.small .icon` `18px`, with `aria-label` and `title`). Dismissing a modal, dialog, or cancellable loading card uses a top-right `✕` (`.dialog-close-btn`) rather than an extra bottom `Cancel` text button.

- Nothing the app starts waits at a terminal. Runs from the app carry `ORCHESTRATOR_NONINTERACTIVE=1`
  (`child_env()`); in them, menus take their defaults, "press Enter" pauses don't wait, and a question that needs
  typed input ends that step with a clear line instead (`scripts/common.py`: `web_run()`, `interactive()`). Questions
  for you go to the job's page (Answer). Each action passes everything its script needs (Revise passes the job's
  models, machines and branch mode). The only terminal tools are the console, wizard and configuration menus
  (`TERMINAL_ACTIONS`), and the app reaches only the console, from the sidebar; setup, GitHub sign-in and device
  logs have app pages.

## Navigation and fields

- A page one level down (a job, a run, a document, a setting, a form) shows **Back** above its title. It returns to
  the previous page in the app, or to the page's parent when opened directly (`routeParent` in `app.js`). Pages don't
  add their own back links.
- A field's label sits above its control. Paired fields (Home's project and branch) are the same size and sit side by
  side, with `--space-3` between them.

## Words

- **Job**: one piece of work with a plan, a branch and a status. **Run**: one command that was
  executed. **Task**: one step inside a job's plan. A job has tasks and runs; a run is never "a job".
- **Feature**: something a user would name. Jobs belong to features.
- Plain words a casual user knows: "Needs you", "Planning", "Split into parts", never "execution", "decomposed" or
  upper-case type ids. Sentence case for every label and title. Counts are words: `plural(n, "job")`, never "job(s)".
- Ask before something can't be undone with `formDialog`, and name the action on its button ("Remove machine"), never
  `confirm()`. `test_copy_stays_plain_and_consistent` checks these.
- Status labels come from the server's job state (`state.label`, `state.reason`, `state.next`).
  Pages never invent their own status words.
- Plain names first, the older technical term in the description ("Machines", "fleet").

## Colour and status

- Status colours are tokens: `ok` (done, on track), `warn` (needs you), `bad` (failed, behind),
  accent (in progress). Text on a coloured background uses the matching `-ink` token, never `#fff`.
- Amber means "needs you" only. Neutral information uses the muted colour.

## Every page

- A change to the interface is checked by the UX and design review (`orchestrator/prompts/ux_reviewer.md`) after the
  code review. Its checklist ids (`ux.one-primary`, `design.overlap`, …) are the vocabulary for UI findings.

- One `h1` (the header). It takes focus on navigation so screen readers announce the page.
- Interactive targets are at least about 32px tall (44px on phones for primary controls).
- It works at 390px: nothing overflows, and anything reachable on desktop is reachable from the
  phone tab bar (Home, Product, Create, Activity, Tests) or the drawer behind the menu button. The bar floats above the
  phone's safe area in a slightly translucent capsule, with an opaque surface when reduced transparency is requested.
  Create is the centre tab on phones and Home's header button on wider screens.
- Errors show what happened and what to do next (`errors.js`).
- It is reachable from the command palette (`Cmd/Ctrl+K`): add it to `PALETTE_PAGES`.

## Design tokens: spacing, type and radius

`style.css` defines three scales next to the colour tokens. Use them; do not write raw `px` for padding, margin, gap, font-size or border-radius. **`style.css` is the authority for every number**: the table below is a reading aid, and `tests/test_design_consistency.py` fails when a value here differs from the CSS, so change the CSS first and the table to match, never the other way round. (The 2026-11-07 type spec under `docs/superpowers/specs/` records how the system was reached; its numbers are superseded.)

| Scale | Tokens |
|---|---|
| Spacing | `--space-0` 2, `--space-1` 4, `--space-1-5` 6, `--space-2` 8, `--space-2-5` 10, `--space-3` 12, `--space-4` 16, `--space-5` 20, `--space-6` 24, `--space-7` 32, `--space-8` 40 |
| Type size | `--type-display` 26, `--type-page` 26, `--type-section` 18, `--type-body` 14, `--type-secondary` 13, `--type-tag` 11 |
| Type weight | `--weight-regular` 400, `--weight-medium` 550, `--weight-semibold` 600, `--weight-bold` 650 |
| Radius | `--r-xs` 4, `--r-sm` 6, `--r-md` 8, `--r-lg` 12 (cards; `--radius`), `--r-pill` |
| Control height | `--control-xs` 28 (inline), `--control-sm` 32 (small buttons), `--control-md` 40 (default), `--control-lg` 44 (touch), `--control-xl` 48 |
| Shadow | `--shadow` (cards), `--shadow-2` (menus, popovers), `--shadow-3` (dialogs, drawers) |
| Layer | `--z-raised`, `--z-inner`, `--z-sticky`, `--z-float`, `--z-header`, `--z-palette`, `--z-drawer`, `--z-menu`, `--z-toast`; a backdrop is its layer minus one |

Every `var(--x)` must be defined; `test_design_tokens_hold` checks this, the layers, the control heights and the shadows,
and ratchets the number of inline styles in `app.js` down. `test_text_uses_the_type_roles` checks that every `font-size`
and `font-weight` comes from the type tokens, that no inline style sets text size, weight or spacing, and that every
utility class used in markup is defined.

### Type roles

Every piece of text is one of these. Markup built in scripts uses the `t-*` class; existing selectors read the tokens.

| Role | Class | Size / weight | Used for |
|---|---|---|---|
| Display | `.t-display` | 28 bold | Sign-in and empty-state heroes |
| Page title | `.t-page` | 22 bold | The page `h1` |
| Section title | `.t-section` | 18 bold | Card titles |
| Subsection title | `.t-subsection` | 15 bold | `h3` in a card, hero titles, row titles |
| Body | `.t-body` | 15 regular | Running text, inputs, buttons, notices |
| Field label | `.t-label` | 15 medium | The label of a form field; never upper-case |
| Secondary | `.t-secondary` | 13 regular, muted | Page subtitle, row meta, hints, timestamps |
| Tag | `.t-tag` | 11 bold, upper-case | Small overline labels ("LATEST COMMIT") |

Code uses `0.9em` of the text around it. Phones use the same sizes; only text fields on touch screens are 16px, so
iPhone Safari does not zoom in. A card's title, its controls and its content start on one left edge
(`--container-pad-x`); a row inside a card body does not add a second inset.

Rules checked on every page at 360, 430 and 1440 px, light and dark:
- No horizontal scroll. A control that sizes itself to its content (a select, a long path) needs `max-width` and its parents `min-width: 0`.
- Stand-alone controls and links are at least 28 px tall on desktop and 36 px on phones; inline links inside a sentence are exempt.
- Long model-written text (an architect's concerns, a failure reason, or a `problem` summary in `.job-hero`) is shown with `clamped()` ("Show more"); rows clamp it to two lines, and `conciseReasonText` breaks on word boundaries. The same text is not shown twice on one page.
- A list that can grow past about five items is capped with "Show all N".

## Activity and progress

`run-progress.js` resolves indicators for jobs, runs and tasks from execution records, structured progress, and
connection status. It doesn't start work or decide what actions are allowed. A stored job label or an old run
record is never evidence that work is active.

| State | Evidence and treatment |
|---|---|
| Starting | A request to start or a live session before it reports work. The status card uses its normal loading indicator. |
| Planning, implementing, building, executing, verifying | A connected live run with the corresponding action, stage, or model call. AI status cards use the same 36 px orb; local operations use the UI spinner. Rows and the current lifecycle step use the 14 px ring. |
| Retrying | A live fallback or retry in progress gets the active treatment. Which model failed and why is only under **Run details**, **Skipped models**. A reported delay before the next attempt is **Waiting to retry**, with a static icon. |
| Waiting for resources, queued, needs input | Use static icons and text. A connected run's input prompt takes precedence over a model or stage that was active before the prompt. |
| Stopping, paused | Use static icons. A stop request freezes activity and preserves measured progress immediately, before its response arrives. |
| Complete, failed or blocked | Use static check or warning icons with a readable status. A completed run and a completed job remain distinct. |
| Connection unavailable | Use a static warning and keep the last reported measurements. A remote snapshot doesn't animate on its own. |

Task rows use the server's individual task attempts and dependency states. A parallel wave can have working,
queued, and waiting tasks at the same time. The next ready task is not shown as executing until it has evidence.

UI loading is separate from execution status. Show an indeterminate bar only for an active run with no reported
measurement, or one still at 0%; it has no value or percentage. A single task or step isn't counted ("1 of 1" reads as
finished). Under the bar, the percentage, the stage and the task count are not written out: the bar, the status and
"Task 2 of 5" already say them. Determinate bars use reported counts or work milestones. Stop and
input states keep the last measured value without animation. The job hero has no decorative sweep. Continuous
animation respects reduced motion, pauses in hidden tabs and uses the same page clock across redraws. A stable
run-page status region announces phase changes, while the polling timeline remains quiet.

## Containers, heroes and callouts

Callout and hero containers (`.status-card`, `.banner`, `.notice`) frame actionable status, warnings and next steps:
- **Tone pairing**: Tinted containers pair tone borders with matching soft backgrounds (`--warn` + `--warn-soft`, `--accent` + `--accent-soft`, `--ok` + `--ok-soft`, `--bad` + `--bad-soft`). Text uses `--text` or high-contrast ink tokens.
- **Visual hierarchy**:
  - A status card's title (`.status-title`) is an `h2` in `--type-page`, `--weight-bold`, line-height 1.3. It never uses a tiny pill badge for the container's title.
  - The description (`.status-text` or banner body) uses `--type-body`. Spacing between title and description is `--space-1` (4px) to keep them grouped.
- **Button sizing & proportions**:
  - Status card actions use `.btn.small`, the primary first. On phones (`<= 760px`) they stretch to full width with `min-height: 44px`.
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
  - Every job detail page presents a 5-phase cyclical oval lifecycle stepper (`.job-stepper` / `.job-oval`): top arc `Plan → Build → Verify`, right curved connector down to bottom arc `Document → Decide`, a dashed left curved return arrow closing the loop back to `Plan`, and a clean, muted `Iteration #` hub (`.job-oval-center`, grey on every iteration) in the center (with step and cycle details in tooltips rather than sub-text or step icons).
  - Completed steps highlight green (`--ok` / `--ok-soft`), the current active step highlights yellow (`--warn` / `--warn-soft`), blocked or failed steps highlight red (`--bad` / `--bad-soft`), and upcoming steps remain muted. Subsequent fix/re-plan cycles partially reset downstream steps, and iteration **Version history** (with `Undo last iteration` and assumed defaults: only real guesses, `product_hypothesis` or `default_assumption`, one row each with a `#i-pencil` button that adds the change to the steer box, reopening an archived job first, or says why it can't) folds along the bottom of `.job-stepper`. `Document` is auto-skipped on `quick-fix`, `bug-fix`, `bug-investigate`, `coverage`, `test-audit`, and `tests-only` jobs unless docs changed.
  - The hero card leads with its title (what's needed, e.g. "Approve plan"), says why and what to look at, and shows the active-run `Now:` line (`.job-hero-next-preview`), latest meaningful AI/tool activity (`.job-hero-activity`), **View run** and **Stop** actions while running, and remaining machine disk space (in its small facts, from `GET /api/state` `disk_free_bytes`) along the bottom only when disk space is directly relevant (low disk space or disk-blocked) (no separate `activeRunCard` above the stepper). When automatically stopped/blocked, the hero surfaces only the stop reason and recovery actions (hiding unrelated feedback/YOLO banners). On failures/blockers, a `#i-copy` icon button sits top-right on the title row to copy failure details and the latest run log in one click, and machine-scoped blockers (including low disk space from structured blockers, `last_error`, unreported run failures, or live `state.disk_low`, followed by consolidated missing toolchains/packages/services behind a single catch-all **Set up environment…** / **Install `<Tool>`…** button rather than per-dependency button spam, taking priority before showing **Run fix** / **Resume** / **Start**) offer **Free up space** or **Set up environment…** and a capability-verified 1-click **Run on `<Peer Name>`** failover button when an eligible online peer is available; sign-in blockers hide the fix input and **Run fix** button. On review-ready / decide jobs, `.job-decide-routes` provides explicit **Build again**, **Frame again**, **Try again**, and **Pause / Close** redirect actions alongside the primary release button, and `.job-review-summary` sits as a full-width band inside `.job-hero`. No badge row above the title.
  - The **Questions** card (`#clarify` when active, `#clarify-history` fold when answered) auto-expands when unanswered questions exist, shows only unanswered questions labeled `Blocking` / `Non-blocking` (folding previously answered items), places a right-aligned `#i-download` dropdown menu (**Copy chat** / **Export chat**) on the title row, and puts status flags (`blocking`, `non-blocking`, `auto-answered`) on a row below the title.
  - On Run pages, **Run details** opens to flat `label value` lines (no rules, boxes or nested folds), and a ticking time updates its own text rather than redrawing the card, so a click on a fold is never lost. **Space available** is there; for active runs at or below the build minimum it moves onto the card with **Free up space** and monotonic activity-driven task progress (`step_fraction` advancing on observed AI/tool activity before `BUILDING`); the live Timeline filters spinner/hook noise to display up to 3 recent meaningful activity updates under the active model call; finished runs place a `#i-share` copy/export log menu in the upper-right header, and a `#i-refresh` rerun icon only for a run that belongs to no job (a build, a test run). A run of a job is a record of one attempt: what its page offers to do about the job comes from the job's own state (`runRecovery` in `app.js`, the same `state.next` the job page shows), is started as a recovery of that run (`recovery_of`), and is replaced by a link (View job, View active run, Open job on that computer) when the job has moved on, is complete, is on another computer or has a run going; with the job's state not loaded yet, it offers nothing that changes the job. A failure keeps its diagnosis on an older run's page but not its recovery controls. A finished run of a job says three things, kept apart (`runOutcome`/`runOutcomeHtml`): what happened to that attempt (history), **Job now** (read from the job, so a failure a later run settled reads as history, in neutral colours, not as a blocker), and the one action the job offers; raw errors, provider text and commands sit collapsed under **Error details**, work is called saved only when the run recorded it, and a reason nobody recorded is said to be unrecorded. Words: *Stopped by you*; *Run interrupted* (quota, an unexpected end); *Connection lost*; *Build failed* / *Tests failed* (genuine failures; `Failed` is reserved for them); *Verification blocked*; *Decision needed*; *Run completed* (never *Job complete*, which only the job's own state may say). The page re-reads the job every ten seconds and draws status and action together from the same copy. The card has three regions, top to bottom: what happened (and the job's state), the run's facts (machine, models, elapsed), the job's **Job settings** (one subtly labelled group, `jobSettingsHtml`, with the switches **YOLO** and **Free AI only**, the same component, names and order on the job page and the run card), and at the foot one right-aligned action row (full width on a phone) holding the contextual primary action from the job's state (*Fix issues*, *Continue job*, *Retry verification*, *View job*), never beside the switches. The settings are the job's, not the run's: they show only on the run the job is on now (greyed out while it runs), and not on a run the job has moved past, a finished job, a job on another computer or while the job is not loaded.
  - On Documentation, **Gaps** rows use uniform right-aligned primary **Fix** buttons opening a chooser modal (Use AI, Write manually, or Import file); **Repository docs** places `#i-download` export in its card header; job and feature snapshots live on their respective pages.
  - On AI Tools, provider rows and supported-model trees start collapsed by default, tool abilities scan silently in the background (showing only usage-limit holds), and the "AI models updated" toast advances its baseline on first display so it does not repeat across reloads.
  - The **Progress** card clearly separates task completion count, active/next builder task, remaining tasks, and verification status.
- **Job Tasks and Plan**:
  - Tasks appear above Plan once. The Tasks header displays a dynamic run-breakdown pill (`1 run`, `1 batched run`, `N sequential runs`, or `N runs · M waves (parallel)`) explaining how the job executes. Multi-wave and parallel tasks display `Wave K · Parallel` or `Wave K · After T1` badges, and all active tasks in a running parallel wave display `In progress` simultaneously. Long task descriptions (>140 chars) format into scannable sentence bullets with a `More (N)` fold and basename file chips. Each task shows completion and a run count that expands to the associated runs.
  - The **Runs** table sits directly above Tasks in `.job-table` format with a 5-run cutoff and **Show more** up to 25 runs (without a stage/model summary footer).
  - Plan shows a short bullet summary, with **Full brief** for viewing or downloading the Markdown and **Edit brief** for changing it.
- **Modals & dialogs**:
  - All modal titles (`dialog h2` and `.feedback-title`) share one consistent heading style: `var(--type-page)`, `var(--weight-semibold)`, `line-height: 1.3`, `letter-spacing: -0.01em`, `color: var(--text)`.
  - Connector modals place a primary blue `Login ↗` button in `.conn-login-top` (bottom padding/margin `--space-4` + `1px solid var(--divider)` divider) above the form fields, and an inline `Get token ↗` link next to every secret token field label.

## Home

- One list of jobs. A job that needs you is a job in an earlier status: it sorts first and its status says what it needs ("Approve plan"). The whole row is one link to the job, where the next step is the primary action; rows carry no buttons. There is no second "waiting" list; "Needs you" is a filter.
- **Information depth.** Home is for monitoring and navigation, the job page for managing work, the run page for inspecting execution. Each shows more than the one before instead of repeating it:

  | Information | Home | Job page | Run page |
  |---|---|---|---|
  | Title, current status | yes | yes | yes |
  | Last modified | yes | yes | no |
  | Parts progress | summary | detailed | no |
  | Blocker | its status | explanation | the failure |
  | Recovery action | no | yes | when it applies |
  | Tasks | no | title and status; the rest when opened | yes |
  | Earlier runs | no | Job history only, which can show one task's | no |
  | Computer | only when it's offline | yes | yes |
  | Git branch | no | details | details |
  | AI models | no | settings | yes |
  | Build and test results | no | summary | detailed |
  | Timeline, terminal output | no | no | yes |

- A job in a list is drawn by `jobTableRow`: title, status, last modified, plus parts progress for a job with parts (`partsNote`; never mixed with its tasks). No row number, branch, task count or feature. The type is a sortable column on desktop and isn't shown on phones. Say "parts", not "sub-jobs".
- Actions belong to the page for what they act on (Tests: run, build, coverage; Delivery: send a build; Device logs: pull; Readiness: environment checks and the setup checklist). Home has no menu of them.
- The sidebar leads with what people open most (Home, Activity, Product), then Build & ship (Tests, Delivery, Git, Device logs) and Review (Check-up, UX review, Analytics, Docs). Settings is one entry: Configuration, whose "Set up" group holds Readiness, Connections and Projects. "Finish setup" sits at the top of the sidebar only until the required setup is done. The phone tab bar is Home, Product, New job, Activity, Tests.
- One home per setting. Check-up is about the product; Readiness is about whether jobs can run here (setup checklist, build tools, tool and health checks); Slack alerts are on Connections; Orchestrator's guides are in Docs; archived jobs are a filter on Home; the test case library is under Tests (`#/tests/cases`). The terminal console's Configuration menu uses the same groups and names (checked by `MenuParityTests`).
- A route that moves keeps its old address working: add it to `routes.js`, which sends old links to the new place with their query.
- Things that are not jobs go where they belong: the top **Project status** card only counts (jobs needing attention by status, runs in progress), each count linking to those jobs; it never names a job, the last run or the last commit, and never calls the whole project blocked; a blocker's fix is on the job page; the **Product** card moves to the bottom of the Home stack collapsed once all sections are completed. Home stays focused on the active project without cross-project waiting lines.

## Sign-in

- Provider sign-in uses the pop-up. A blocked pop-up is explained ("Allow pop-ups for this site"), never silently turned into a full-page redirect: that flow fails with "Unable to process request due to missing initial state" in browsers that partition storage between the site (`swift-orch-web-20260923.web.app`) and Firebase's auth domain (`swift-orch-web-20260923.firebaseapp.com`). Full-page sign-in is offered as an opt-in link, with a warning.
- To make redirects work everywhere, set `authDomain` in `app.js` to the site's own domain, after adding `https://<site>/__/auth/handler` as an authorized redirect URI in Google Cloud (Credentials > the Web client), as the callback URL of the GitHub OAuth app, and as an Apple Services ID return URL. Setting it first makes Google answer `redirect_uri_mismatch` (checked 2026-10-02).

## Product requirements

- One document, six optional sections, shown in full on the Product page; Home shows a short card. Guidance text is written for people who are not technical and may not know yet: "say so" is always an acceptable answer.
- Anything the AI changes on its own is announced, shown as a diff in the history, and undoable. Never edit the document silently; never take a section's text away.
- A change that arrives from another computer (source `sync`, "synced from another computer" on the Product card) follows the same rule: a history version, an announcement, undoable. When two computers changed a section, both texts are kept.
- Sharing with other computers is on by default, said plainly ("on by default") with **Stop sharing** beside it per kind; a public repository gets a warning saying who can read it. If a policy holds a kind back, the question says where it would go and who could read it, and the safe choice leads.

## Messages

Everything the app tells you appears the same way: a short message over the top of the page (`messages.js`; `toast(...)` and `notify(...)` in `app.js`). It sits 16 px from the top, centred, at most 560 px wide, with 8 px between messages, above open dialogs, and never blocks the page behind it. The **YOLO** and **Free AI only** switches give no message when changed, since the switch shows it; only a change that failed does.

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

## Computer cards state one thing and offer one thing

A computer's card in **Manage computers…** shows its name, one status, when it takes jobs from your other computers, and at most one primary button, chosen in one place (`Account.machineState`). Connection, saved work and fitness to take work are reported separately; a check or repair in progress is never shown as a failure and never offers a repair, and one that outlives `Account.CHECK_TIMEOUT` becomes **Connection unavailable**. Everything technical (hardware, versions, AI inventory, snapshot age, connection provider) is in **Computer details**, and choices are in **Computer settings**: both are dialogs, so a poll that redraws the cards never closes them, and the redraw keeps open menus and focus. There is one flat **⋯** menu per card: no nested menus, and what the card already offers as its main button is not repeated in it. Saved (snapshot) data stays reachable when a computer is offline and is always marked read-only and possibly out of date.

## Canonical component patterns

Ask AI uses the standard page header, Back link, and mobile bottom bar. The project picker stays in the header next to the chat export action, and the conversation scrolls above the composer.

One pattern, one rendering helper, one behaviour. A new screen reuses these before it adds a variant, and a new variant needs a shown need (a state no existing pattern can express).

| Pattern | Anatomy and rules | Rendered by |
|---|---|---|
| **Status card** (every state of a job or a run: working, blocked, failed, done, needs a setting) | One component, so all of them are variations of one layout and nothing is positioned by hand. Understood in three seconds with nothing opened. Top to bottom, each part left out when it has nothing to say: **head** (icon, title, one or two sentences), **body** (progress, a list, a form), **How to resolve**, **next** (whether the work is saved, one primary action, small facts), then under a rule the **foot** (*Run details*, *Job settings*, technical text, folded). Other work inside the card (the box for telling the AI what to change, a review summary) is its own ruled section. Spacing is `.status-card`'s: `--space-1` inside a text group, `--container-sub-gap` inside a section, `--container-section-gap` between sections; a part never brings its own margin. Actions sit under the text, left-aligned, and fill the width on a phone. Each fact appears once. **Job now** only on a run the job has moved on from. Amber for something to set up, red for work that failed, plain for history. A list of things to go through (Verification) is a `.card` with rows instead. | `Html.statusCard` (html.js); its words from the page's data and `runOutcome` / `runSays` |
| **Button** | Every new button, or link that looks like one: one tone, plain-text label, hooks in `attrs`. Hand-written buttons, cards, notices and inline styles are capped at the number there already is (`tests/test_design_consistency.py`), and the caps only go down. | `Html.button` |
| **Settings group** | A subtly labelled group (`Job settings`) of switches that persist on the job: *YOLO*, *Free AI only*. Same component, names, order and tooltips wherever it appears; it is the job's, so it is not offered from a record of an earlier attempt. It never holds a button. | `jobSettingsHtml` |
| **Action row** | Contextual actions only (*Fix issues*, *Continue job*, *Retry verification*, *View job*), chosen from the job's state in one place, directly under the explanation, the primary first (full width on a phone). Never beside the switches; never two competing recoveries. | `runRecovery`, `.status-actions` |
| **Metadata row** | A `dl` of label over value (`.run-status-details`): labels are upper-case `--type-tag`, values `--type-secondary`; nothing editable in it. | `.run-status-details` |
| **Empty state** | One line of what is missing, one of what to do, one primary button; no illustration needed. | `.empty`, `.empty-state` in `style.css` |
| **Toast / dialog / menu / list / progress** | As described in their sections here. | their shared helpers |

## Keeping the system consistent

- New UI reuses the tokens and the patterns above. A repeated control (the same switch, row, menu or recovery button on two screens) is drawn by one helper and handled by one listener, not copied.
- A change is reviewed in the context of the screen it lands on, in its states (a failed run, not only the default job page).
- A material UI regression gets a permanent test: of the rendered markup where that is what broke, not only of the CSS.
- A visual finding needs visual evidence (a capture at 360, 430 and 1440 px, light and dark); a code-only reading may not claim one.
- When an established pattern changes on purpose, this document changes in the same commit.
- Finding priority: **P0** a misleading status, contradictory actions, an inaccessible control, an unsafe recovery; **P1** inconsistent layout, terminology, grouping or hierarchy; **P2** spacing and polish. Fix P0 and material P1 by pattern, in the shared helper, never page by page.

## Design audit coverage

A page counts as reviewed only when the states below were captured and looked at, not when its URL was. Reviews run at 360, 430 and 1440 px, light and dark, with the extra interaction states where they apply.

| Area | States that must be captured |
|---|---|
| Home | job rows (running, needs you, done), project status, navigation |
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
