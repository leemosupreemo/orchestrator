# Adaptive intake: one request, context when it helps, an explicit output scope

Status: **draft for review** (2026-11-30). Nothing built yet. Four open questions at the end.

The governing rule is the one progressive decomposition uses, applied at the front door: **minimum necessary structure at
intake**. The person says what they want in their own words. Orchestrator adds the context controls that would help, asks
at most a few optional questions, and routes the job to the planner and output scope that fit. A simple request asks
nothing extra. Rigor stays where it is now, in planning (risk engine, intent gate, Living Feature Spec) and verification.

## Problem

The kind-of-work choice on New job (`JOB_TYPE_INFO`, `app.js` `renderNewJob` → `fieldsHtml`) decides four things at once:

1. **Which fields you see.** `fieldsHtml()` is a `switch (st.type)` that builds a different form per type. Each type has
   its own wording for the main request ("What should it do?", "What's going wrong?", "What are you designing?").
2. **What is sent.** The submit handler adds repro, expected and logs only for Bug; `featureSpec()` only for Feature;
   vibe and URLs only for Design; test cases only for Tests.
3. **Which planner and output scope run.** `build_new_job` turns the type into `new_job.py <type>`. Freestyle is always
   planned as a feature (`--freestyle`), so a freestyle request can never become a mockup-only Design job or a tests-only
   job, even when that's what was asked.
4. **How the job is labelled.**

So you can't combine them. A feature that needs a crash log, or a bug fix with a Figma link, means picking one type and
losing the other type's fields. Side effects of the type-first design:

- **Uploads are filed by type.** `st.uploads[st.type]`: files added under Bug disappear when you switch to Feature.
- **The request length depends on the type.** The summary is capped at 500 characters for Feature, Design and Tests, and
  20,000 for Bug, Quick change and Freestyle (`build_new_job`).
- **The link picker's choice is lost when fields re-render**, because it keeps its own local selection.
- **Design defaults to "Minimalist"**, not to the project's existing look.
- **The newest log from the last day is ticked automatically** on Bug and Tests.
- **Several bugs are split into separate jobs only on Bug** (`looksLikeSeveralBugs`, `splitBugsAndCreate`).
- **The "define the product first" nudge shows only for Feature and Design.**

## What we keep

- **The page, its controls and its entry points.** YOLO, free AI only, plan only, part of a feature, project files, files
  from earlier jobs, the link picker. Prefilled entry points stay too: `#/new?type=bug`, the Tests page's coverage-gap
  brief (`?gap=`), and the analytics and improvement entry points.
- **The output-scope protections.** `job_scope.py` (`DESIGN_TYPES`, `TEST_TYPES`, `NONPRODUCTION_TYPES`) and its
  enforcement in `nonproduction_job.py`, `worker_run.py` and `acceptance.py`: Design writes mockups only; Tests writes
  test files only.
- **The downstream questions.** The freestyle planner may already ask up to `new_job_form.FREESTYLE_MAX_ROUNDS` (3)
  rounds. `risk_engine.evaluate` decides what is consequential (confidence, impact, reversibility, and whether to look in
  the repo, assume a default or ask a person). The job page has the Questions section and "Start now with your best
  assumptions". Intake must not build a second Q&A system beside these.
- **The planners.** Intake never plans, lists tasks or decides how many parts there are. The Living Feature Spec and
  progressive decomposition do that.

## Principles

1. **The request is the centre.** One box, "What do you want to build or do?", which keeps everything typed (20,000
   characters for every route) and survives any change of shortcut. Its text goes to the planner whole; the job's title is
   derived from it.
2. **Capabilities, not categories.** Each type's extra fields become a capability that can be added on its own: logs,
   repro steps and expected result, done-criteria, audience and outcome, constraints, look and feel, design references,
   test cases, test area, and links from apps. A shortcut reveals its usual set; **Add context** adds any of the others,
   whatever the shortcut.
3. **Shortcuts are optional.** Feature, Bug fix, Design, Tests and Quick change stay, as quick ways to reveal context and
   to choose a route. Freestyle stops being a choice because it is what no choice means.
4. **The output scope is explicit and never inferred silently.** Mockup-only and tests-only are permissions, not
   guesses. Intake may *suggest* one ("This sounds like a mockup only: no app code changed?") but it is applied only if
   the person chose that shortcut or confirmed the suggestion. Production work is never narrowed, and a mockup or tests
   request is never widened, without the person's say.
5. **One attachment collection.** Files, project files, logs, links and URLs belong to the request, not to a type. They
   are shown as one list of exactly what will be attached.
6. **Intake is cheap and bounded.** Whatever reads the request before planning gives a provisional classification at
   most. It respects "free AI only", and if it fails the request goes on exactly as typed (today's freestyle path).
7. **No question is asked twice.** Any answer given at intake is written into the job as an already-answered question
   (`clarification_history`), so the planner and the intent gate build on it instead of asking again.

## Design

### Slice 1: one request, shortcuts and context (front end, backend routes unchanged)

- **Form.** The page becomes:
  - **request** box
  - **shortcut** chips (single choice; none means freestyle)
  - **context** area: the shortcut's capabilities, plus **Add context ▾** for any other one
  - the one **attachments** list
  - part of a feature
  - YOLO / free / Advanced
  - **Create job**

  `fieldsHtml()`'s switch is split into capability renderers in a small registry: `id`, label, `html(v)`, `wire()`,
  `collect(params)`. The per-type summary prompts become the request box's placeholder for that shortcut.
- **Shortcut → capabilities**, the same fields as today:

  | Shortcut | Capabilities revealed |
  |---|---|
  | Bug fix | repro + expected, logs, bug list, link (Sentry/Unity/Jira) |
  | Feature | audience + outcome, done-criteria, constraints, link (Jira/Trello) |
  | Design | look and feel, references (files + Figma/URL) |
  | Tests | test area, test cases (+ import), logs |
  | Quick change | nothing extra |
- **State.** Everything lives in one `st` object:
  - typed values, kept as now (`capture()`)
  - one `st.attachments` list in place of `st.uploads[type]`
  - logs
  - the link picker's selections, so re-rendering keeps them

  Adding a capability and then switching shortcut keeps both.
- **Submit.** It sends every capability's fields whatever the route. `build_new_job` already takes logs, files, project
  files, URLs and links for any type. Changes needed:
  - `new_job_form.compose` must accept repro/expected/vibe/test cases for any type and fold them into the spec.
  - The summary limit becomes 20,000 for every type, with the title derived from the request.
  - Log text is pasted into the spec for any job, not only Bug and Tests.
- **Defaults that change:**
  - Look and feel defaults to **Match this project's existing look**.
  - No log is ticked automatically. Instead, the newest from the last day is labelled "recent: probably this problem".
- **Bug list splitting** stays a Bug-shortcut feature in slice 1 (moved to slice 2).
- **Entry points** keep working: `?type=` preselects a shortcut, and `?gap=` preselects Tests with the brief filled in.

**Outcome:** bug, design, test and feature context can be combined in one job. Routing is unchanged, so this slice
carries no risk to the planners.

### Slice 2: suggested context (no AI)

A deterministic interpreter, `orchestrator/intake.py` (`interpret(text, attachments) → {disciplines, suggested_capabilities,
signals}`), uses patterns of the kind `risk_engine` already keeps (UI and visual words, crash/error/stack-trace words,
test words, ranking/payments/auth/migration words) plus `looksLikeSeveralBugs`. It runs as the person types (debounced, on
the server so the patterns live in one place) and suggests:

- context to add ("Add design references?", "Attach the crash log from 10 minutes ago?"), shown as one-tap chips, never
  added on its own
- splitting several bugs, for any request, not only on Bug
- the product nudge when the request reads like a new feature and no product is defined, whatever the shortcut

It costs nothing and works offline and in free mode. An unclassified request simply gets no suggestions.

**Outcome:** the right controls appear without picking a type.

### Slice 3: optional questions before creating

**Continue** (shown in place of Create when the request is short or open-ended) makes one bounded AI call:

- in: the request and attachment names
- out: **zero to three** optional questions, each with options, a recommended answer and "Let AI decide"

It uses `risk_engine.classify_decision_risk` to drop questions that are low-impact or easy to reverse. It obeys free-only
and skips itself under YOLO. **Skip refinement** or any failure creates the job as typed. Answers go into the spec and into
`clarification_history` as answered, with "Let AI decide" recorded as an accepted default, so the planner's own round 1
starts from them. Nothing new syncs: those fields already travel with the job (`job_sync.py`).

**Outcome:** better briefs with no mandatory questionnaire and no question asked twice.

### Slice 4: routing to the right planner and scope

- When there is no shortcut, the interpreter's classification picks the route. Freestyle still goes to the feature
  planner unless the classification is confident.
- A suggested mockup-only or tests-only scope shows as a toggle that must be confirmed (principle 4).
- **Design and build** (a feature with design references) stays a production feature: its design references go to the
  planner, and the job is not routed through Design's mockup-only path.
- The chosen route and scope are recorded on the job (`intake: {route, scope, chosen_by: person|suggestion}`) so the job
  page can say why it was planned that way.

**Outcome:** the person's intent decides both the form and the execution, and the nonproduction guarantees are unchanged.

## Tests

- **`tests/test_new_job_form.py`:**
  - capabilities combine (Bug shortcut + design reference + done-criteria → all in the spec)
  - switching shortcut keeps text, attachments and links
  - every route takes a 20,000-character request
  - `?type=` and `?gap=` still preselect
- **`tests/test_nonproduction_jobs.py`:**
  - mockup-only and tests-only are applied only when chosen or confirmed
  - a design-and-build request stays production
- **Intake:**
  - "make the button blue": no suggestions, no questions
  - several pasted bugs: split offered without the Bug shortcut
  - a full attached PRD: no requirement questions
  - interpreter or AI failure: the request is unchanged and planned freestyle
  - free-only: no paid call at intake
- Existing suites unchanged: `test_web_ui`, `test_mcp_status`, `test_home_status`.

## Not doing

- **Not a chat interface or a permanent wizard.** It stays one page; refinement appears inline under the request.
- **Not a classification ontology.** Disciplines, suggested capabilities and an optional scope suggestion are enough.
- **Intake doesn't size the job or choose parts.** Planning decides that.
- **No product metrics dashboard yet.** These are worth tracking once slices 2–3 exist: time to create, questions asked
  again during planning, replans caused by requirements, and wrong routes.

## Open questions

1. **The interpreter: rules or AI?** *Recommended:* rules only (slice 2); AI is used only for the slice 3 questions. That
   is cheaper, instant, and the same in free mode. The cost is cruder suggestions.
2. **Questions before creating: worth an extra AI call, or should the planner's questions surface sooner?** *Recommended:*
   the bounded call in slice 3, skippable, and off under YOLO, with answers fed into `clarification_history`. The
   alternative is creating the job straight away and showing the planner's first questions on the run page (no new call,
   but the person waits for planning to reach them).
3. **Shortcuts: one route, or several?** *Recommended:* one route (it decides the planner and scope), with the other
   types' fields available through Add context. Choosing two routes would blur exactly the scope line principle 4 protects.
4. **"Design and build":** a production feature with design references (*recommended*, slice 4), or a mockup job followed
   by a build part? The second fits progressive decomposition (Part 1 a mockup, Part 2 the build) and could come later as
   a Part type.
