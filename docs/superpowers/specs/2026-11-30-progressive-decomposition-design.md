# Progressive decomposition: jobs as outcomes, split as far as needed and no further

Status: **reviewed, decisions recorded** (2026-11-30). Follow-on gaps and their slices: `2026-12-01-outcome-first-gaps.md` (A.1, nested outcomes, missing and blocked parts, built). **All four slices built** (ownership, parts and inheritance; outcome status and waves; fulfilment and final verification; splitting by outcome, guards and early scope; `tests/test_job_parts.py`). In slice 4, repeats are judged by title (a part's title against the jobs above it and waiting siblings), and a split job's GitHub sub-issues are gone: each part gets its own issue when it's planned. In slice 3, a requirement's evidence is its owning part's review as a whole (approving, nothing unmet, its story's criteria marked Met), not a per-criterion text match; on separate branches a part whose branch is gone counts as merged, since a squash merge leaves no shared commit. Built differently from the text below: finishing a job still archives it as before, and Home adds an archived job with open parts back to the in-progress list, so archiving, recovery and sync are untouched; a planned part is found by the waiting id it replaced, so a parent's list of parts never needs rewriting.

The governing rule is **minimum necessary decomposition**: a simple request stays a simple job; a broad one reveals as
much structure as it needs to be done reliably, without the person managing that structure. On screen: **Jobs → Parts →
Tasks**, and parts are optional.

## Problem

Everything a person asks for is a job, from "make the button blue" to "build a multiplayer card game". That should stay:
nobody should have to choose between epics, stories and tasks. But when a request is bigger than one job, what
Orchestrator does with it today is uneven:

- **Splitting makes implementation tickets, not outcomes.** "Split into jobs" (`scripts/splinter_job.py`) turns each
  *task* of a plan into its own job, typed `bug-fix` and titled "[Sub-task 3] …", with the task's implementation-level
  acceptance criteria, and plans all of them at once. The person ends up managing the agent's work breakdown.
- **Children lose their parent's intent.** Nothing reads `parent_job_id` or `deferred_from` when a child is planned.
  A split child gets the parent's constraints only; a deferred slice gets one line of text and the parent's name
  (`living_spec.create_deferred_backlog_jobs`, `server._plan_deferred_slice`). The parent's non-goals, success criteria
  and approved requirements don't reach it, which is how scope creeps back in.
- **Structure is thrown away on the way down.** The Living Feature Spec already produces stories with ids, acceptance
  criteria, a slice (MVP, Next, Later) and `depends_on` (`living_spec._normalize_stories`), picks one ready story
  (`ready_story_id`) and defers the rest. Each deferred story is then flattened to a "title: summary" string, so its
  criteria, its order and its slice are lost. Requirements have no ids, so no story can say which ones it owns.
- **Parents never finish.** A split parent's status becomes `decomposed`, which the jobs list groups under "Running",
  for good. Nothing rolls its children up, and nothing checks that together they delivered what the parent asked for.
  The coverage check (`parallel_mece.evaluate_parent_coverage`) runs once, at split time, and checks ownership, not
  whether anything works.
- **Four ways to be a parent.** Split jobs (`parent_job_id`), deferred slices (`deferred_from`), epics (`epics.json` →
  feature → job) and plan runs (`features.depends_on`) each have their own link, status and screen.
- **Scope is judged by counting.** How detailed the request is (`living_spec.assess_input_depth`) is measured early, but
  how *big* it is is only judged after planning, by `plan_size` (5 tasks, 12 files), followed by a re-plan. The number of
  distinct outcomes, which the spec's stories already show, isn't used.

Rolling-wave planning is the documented intent (`ready_story_id`, `plan.deferred`, backlog creation) and deferred slices
already follow it. The one place that departs from it is "Split into jobs", which plans every child at once.

## Principles

1. **Everything the person wants done is a job; a job is an outcome.** "Players can rejoin a match after losing their
   connection", not "persist match state". Its acceptance criteria are behaviour the person can check.
2. **Tasks are how a job or part is done.** They stay inside it, planned and run by agents; they never become jobs.
3. **Split only as far as reliable execution needs.** A job one agent run can do is done directly; a cohesive feature is
   one job with tasks; several independently verifiable outcomes become a job with parts. The stopping rule is "one
   coherent, bounded, verifiable outcome", with the file and task budget as a backstop, not the definition.
4. **Split into vertical slices**, each usable and verifiable on its own (as `slice_check` already asks of tasks).
5. **Decompose broadly up front; plan deeply just in time.** Up front: the requirements, every foreseeable part, each
   part's outcome and acceptance criteria, which requirements it owns, the major dependencies and shared constraints.
   When a part becomes ready: its tasks, files, approach, test cases, model and machine placement, estimates and
   repository evidence, against the code as it is then. Ready means its dependencies are complete, so independent parts
   form a **wave** planned together, not one at a time.
6. **Parts inherit intent by reference.** Constraints, non-goals, success criteria and the requirements a part owns come
   from the job above it when the part is planned, filtered to what applies; never the whole PRD pasted in.
7. **Parts change code; the job above coordinates.** The original job may build its own first part (decision 3), but it
   never builds while its other parts do. Final verification checks code; it doesn't change it.
8. **Done means fulfilled, not covered.** *Coverage* says a part was given responsibility for a requirement; *fulfilment*
   is evidence it was met. A job with parts is complete only when every required part is complete, every approved
   requirement is fulfilled, the integrated result is verified, and no blocking finding is open.
9. **Two statuses.** A job's own *execution status* (its plan, its run, its pull request) stays what it is today; its
   *outcome status* says whether everything it asked for is done. Finishing its own part never makes the whole look done.
10. **Dependencies set the order** between parts, as they do between tasks and between features.
11. **Bounded.** A depth limit, no part that repeats an ancestor or a sibling, and every part owns at least one of the
    requirements above it.

## What already fits

| Principle | Already there |
|---|---|
| Plan just in time | The spec picks one ready story; the rest become waiting backlog jobs when the plan is approved |
| Vertical slices | `slice_check` flags layered plans; the planner is asked for working slices |
| Requirement ownership across siblings | `parallel_mece.evaluate_parent_coverage` (missing and duplicate owners) |
| Order across work | `features.depends_on` and `plan_run` (features); `depends_on` on tasks and stories |
| Requirements survive replanning | `living_spec.validate_replan_invariants` |
| Evidence a build and tests passed on exact code | `run_build_and_tests.record_verified` / `already_verified` (`verified.json`) |
| Criteria judged at review | The reviewer marks acceptance criteria; `review_outcome.unmet_criteria`, `has_blockers` |
| Jobs above don't build while parts do | A `decomposed` job can't be run or edited; placement only places executable work |

## Design

### 1. Requirements with owners, parts with outcomes

The spec's functional requirements get stable ids (`R-1`, `R-2`…), kept across replans, and each story says which it
owns (`covers: ["R-1", "R-3"]`). The planner is asked for both; when it leaves `covers` out, the existing text matching
in `parallel_mece` assigns them, as today.

A part is a job that records:

```json
{
  "parent_job_id": "20261130-feature-multiplayer",
  "story": {"id": "story-2", "title": "Rejoin after a lost connection", "slice": "Next",
            "covers": ["R-2"], "acceptance_criteria": ["..."]},
  "depends_on": ["20261130-part-play-a-match"]
}
```

- `parent_job_id` is the one link, for split parts and deferred slices alike. `deferred_from` stays readable for jobs
  made before this change, and is written alongside for one release, so an older computer still shows the link.
- `story` keeps the spec story the part delivers, unflattened, including the requirements it owns.
- `depends_on` names sibling jobs this one needs first, mapped from the stories' `depends_on`.

`create_deferred_backlog_jobs` builds parts from the spec's stories when it has them, falling back to the `deferred`
strings as today. The original job's own first story is recorded the same way (`story` on the job itself), so its
ownership and evidence are explicit like every other part's. Epics and plan runs are untouched here (see "Later").

### 2. Planning in waves

When a job's decomposition is approved (its plan approved, as now), every part is created with its outcome defined.
Parts whose dependencies are complete, and whose slice isn't **Later**, are the ready wave: each is planned at once
(`no_dispatch`, so each plan still waits for approval, as today), up to a cap of 3 plans at a time. The rest wait. When a
part completes, the parts that were waiting only on it join the next wave. Parts in the **Later** slice wait until the
person asks for them.

"Split into jobs" works the same way on an existing plan: it splits by **stories**, not tasks; parts are feature jobs,
not `bug-fix`; the job itself becomes `decomposed` (it never builds). A plan with one story can't be split by outcome: the
button says so and offers to re-plan it as smaller slices (the existing re-plan request) instead of making jobs of its
tasks.

### 3. Inherited context

When a part is planned, `job_lineage.context(job)` assembles from the jobs above it (nearest first, up to the depth
limit):

- the intent and expected outcome, a line or two;
- every constraint and non-goal ("Not this");
- the success criteria, and the text of the requirements this part owns;
- what sibling parts already delivered (title and one-line outcome of each completed one), so it builds on them.

It goes to the planner as a bounded block (about 2,000 characters; constraints and non-goals are never what gets cut).
The part records what it inherited by reference (`inherited`: the jobs above it, the requirement ids, the non-goals), so
its page can show it and a replan uses the same. After planning, the part's plan is checked against the inherited
non-goals with the existing "Not this" matching (`living_spec._meaningful_phrases`); a conflict becomes a question for the
person, as a replan that changes approved requirements does today.

### 4. Two statuses, and completion on evidence

**Execution status** is the job's `status` field, unchanged: recovery, scheduling, worktrees, pull requests and sync
keep reading it exactly as now. **Outcome status** is worked out when read, for a job with parts:

- **Parts:** each part's state (see "What the person sees"), and which wait for which.
- **Fulfilment:** each requirement the job owns, with its owner and its evidence. A requirement is fulfilled when its
  owning part is complete and that part's review judged the matching criteria met, with no open blocker. The review
  already marks each criterion; `review_outcome` keeps only the unmet ones today, so it also keeps the met ones
  (`met_criteria`), which is the evidence.
- **Final verification:** see below.

The job is **complete** when all four hold: every required part is complete (or set aside by the person, with a reason);
every approved requirement is fulfilled; final verification passed on the integrated code; no blocking finding is open
(review blockers, a failed final check, an unanswered non-goal conflict). Until then the job shows "In progress · 2 of
5 parts complete" in the jobs list, even when its own part is finished and its pull request merged: a job whose own
status is `completed` but whose outcome isn't stays in the in-progress list, not Done.

**Final verification** runs once, when the last required part completes:

- **What code:** the integrated result. Parts on one branch: that branch's head. Parts on separate branches: the base
  branch once every part's work is in it (each part's commits are ancestors of its head); until then the check says
  "Waiting for Part 3 to be merged".
- **What runs:** the project's build and full test suite, the same as a plan's final check. If a part's recorded evidence
  (`verified.json`) is for exactly this code, it's reused, not repeated. Then one review of the job's own acceptance
  criteria against the integrated code, judged by the reviewer as at the end of any job, because parts that each pass can
  still fail together (each part of a leaderboard passes; the screen shows stale rankings).
- **Where:** like any check, in its own worktree, placed by compute placement. It changes no code. A failure is a
  blocking finding: the job shows what failed, and the fix is a new part (or a fix on the part that broke it), never a
  builder run on the job itself.
- **Recorded** on the job (`outcome_verification`: commit, result, whether evidence was reused, the review's verdict),
  the one stored piece of outcome state.

### 5. Guards

- **Depth:** at most 3 levels (a product or large feature → a feature → a part). A job at the limit keeps further work
  as tasks, or as deferred text; it can't make parts of its own.
- **No repeats:** a part whose story or title matches an ancestor's or a sibling's isn't made (today only titles among
  backlog jobs are compared).
- **Must serve the job above:** a part that owns none of the requirements above it is flagged, through the coverage
  check, which now reruns whenever parts change.

### 6. Judging scope early

The spec's first pass already finds the stories. When it finds two or more independently verifiable ones, plan review
says so before task planning ("This is 3 parts. Part 1 is planned now; Part 2 can start alongside it; Part 3 waits for
Part 1.") rather than learning it afterwards from the file count. `plan_size` stays as the backstop for a single story
that is still too big. A simple request makes no parts at all.

## What the person sees

The same New job box and job page. A job with parts has a **Parts** section and a headline:

```
Intelligent compute orchestration                     In progress · 2 of 5 parts complete
  Part 1 · Discover available computers               Complete
  Part 2 · Recommend where work runs                  Complete
  Part 3 · Distribute tests automatically             Building
  Part 4 · Distribute AI coding tasks                 Waiting for Part 3
  Part 5 · Optimise shared resources                  Planned for later
  Final verification                                  Runs when all required parts are complete
```

Part states, replacing "Deferred slice · no plan yet":

| State | Label |
|---|---|
| Dependencies outstanding | Waiting for Part 2 |
| Dependencies complete, not yet planned | Ready to plan |
| Being planned | Planning |
| Slice "Later", or put off by the person | Planned for later |
| Plan or question waiting on the person | Waiting for your feedback |
| Building, reviewing | Building / In review (as any job) |
| Complete, with its evidence | Complete |

A part's page says which job it belongs to and what it inherited ("From the job: no offline play; must work on iPhone
SE"). The original job's own part is Part 1 in the list, with its own status, while the headline shows the whole.

## Compatibility

- Execution status, recovery, scheduling and git are untouched: outcome status is computed beside them, and the only
  new stored state is per-part (`story`, `depends_on`, `inherited`) and the job's `outcome_verification`.
- Existing split children (`bug-fix` sub-tasks) and deferred slices keep working; their jobs get the rollup from their
  existing `subtask_job_ids` and `deferred_job_ids`. Without requirement ids, their fulfilment falls back to each part
  being complete with an approving review.
- Parts and their jobs are looked up in the archive too (a completed part may have been archived), as
  `_plan_deferred_slice` already does.
- `parent_job_id` and `deferred_job_ids` are already shared between computers (`job_sync.EXTRA_JOB_FIELDS`); `story`,
  `depends_on`, `inherited` and `outcome_verification` are added there. A computer taking in a shared job keeps every
  extra field, known or not (`job_sync` spreads `extra` whole); one that shares a job it owns sends only the fields it
  knows. So an older computer that takes over a part keeps these fields in its own copy and leaves them out when it
  shares the job back: other computers miss the links until it updates (minor updates install themselves). Nothing
  fails, so this is a minor release, not `breaking`.

## Testing

Per slice, with the existing patterns (pure functions over job dicts, `test_living_spec`, `test_parallel_mece`):

- Requirements get stable ids across a replan; stories own them; text matching fills a missing `covers`.
- Deferred stories become parts with their criteria, slice, order and `parent_job_id`; strings still work; no
  duplicates against ancestors and siblings.
- Waves: parts with complete dependencies (not Later) are planned, up to the cap; a completed part releases the next.
- Splitting a multi-story plan makes outcome parts (not `bug-fix` tasks); a one-story plan is refused with the reason.
- Inherited context: constraints and non-goals always present, the block bounded, requirements filtered to the part's
  own; a part plan that contradicts a non-goal becomes a question.
- Outcome status: each of the four conditions alone keeps a job in progress; a job whose own part is complete and merged
  stays in progress while parts are open; `decomposed` is no longer "Running".
- Final verification: waits for merges on separate branches; reuses `verified.json` for exactly the integrated code and
  runs otherwise; a failure is a blocking finding.
- Depth limit; part state labels.
- End to end: a three-story request → Part 1 built by the job, Part 2 planned alongside (independent), Part 3 waiting →
  both complete → Part 3 planned with inherited context → complete → final verification → the job completes.

## Measures

- Part plans that contradict a non-goal from above: should reach zero.
- Final verification failures after every part passed: how often parts pass alone but not together.
- Stuck jobs: open parts for over 30 days with nothing building or waiting on the person.
- Re-plans caused by plan size: should fall as scope is judged from stories first.
- Parts per job, and how many the person sets aside (a sign of over-splitting).

## Slices

1. **Ownership, parts and inheritance.** Requirement ids and `covers`; deferred stories kept as parts with
   `parent_job_id`, `story` and `depends_on`; inherited context at planning; the non-goal check; `met_criteria` from
   review. Tests and docs.
2. **Outcome status and waves.** The Parts section, headline and part states; a job with open parts stays in progress;
   `decomposed` no longer "Running"; ready waves planned automatically; "Waiting for Part N".
3. **Final verification.** Integrated code located, evidence reused or the check run, the job's own criteria reviewed,
   `outcome_verification` recorded; completion on all four conditions.
4. **Splitting by outcome, guards and early scope.** "Split into jobs" by stories; depth limit; repeat check; the scope
   message at plan review.

## Adjustments after first use (2026-11-30)

The first real request in parts ("Complete all Albion zones", 6 stories) was flagged by the architect as a scope cut it
couldn't see acknowledged: the job had taken Part 1's title, its summary described only Part 1, and the architect never
saw the parts. Three changes:

- **The job names the outcome.** A job whose spec has several stories keeps the spec's title (the outcome); its plan's
  summary starts "Part 1 of N: …" (`living_spec.name_the_outcome`).
- **The architect sees the sequence.** Its input carries the parts, each with what it owns and waits for, and is told to
  judge the plan as Part 1 of them and to say if the sequence itself is wrong (`living_spec.parts_block`).
- **Parts before approval.** The job page shows the parts the plan will make before it is approved, with which part owns
  each requirement (`job_parts.preview`); all views number parts the same way (`living_spec.parts_in_order`).

## Later (not in this design)

- A pure parent for very broad requests (a whole product) with no natural first part for the job itself to build.
- Epics and plan runs as views over the same parent link, instead of their own stores.
- Choosing a strategy by the kind of work: an investigation job for technically uncertain requests, a prototype loop for
  subjective design, baseline-and-measure for performance, risk-first gates for risky architecture.

## Decisions (review of 2026-11-30)

1. **Planning:** decompose broadly up front; plan deeply just in time, a dependency wave at a time (not strictly one part).
2. **Completion:** all required parts complete, every approved requirement fulfilled (not just owned), the integrated
   result verified, no blocking finding open. Final verification is mandatory; running builds and tests again is only
   done when no evidence already covers exactly the integrated code.
3. **The original job** keeps building its first part, with that part's ownership and evidence explicit; its own
   execution status is kept apart from the job's outcome status.
4. **Wording:** Jobs → Parts → Tasks. Vertical slicing stays the internal method; part states say why work hasn't started
   ("Waiting for Part 2", "Ready to plan", "Planned for later").
