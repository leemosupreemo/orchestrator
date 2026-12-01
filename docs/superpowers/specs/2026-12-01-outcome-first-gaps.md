# Outcome-first: the gaps left after progressive decomposition and adaptive intake

Status: **A.1, A.2 and A.3 built** (2026-12-01). The rest are planned slices. This records the requirements document *Adaptive job intake,
decomposition & outcome-first UX* (draft for review, baseline `b6a9652`) against the code as it stands, keeping only what
isn't built yet. Already built and not repeated here: `2026-11-30-progressive-decomposition-design.md` (parts, waves,
fulfilment, final verification, split by outcome, parts preview) and `2026-11-30-adaptive-intake-design.md` (all four
intake slices).

Each gap below was found by reading the code; A.1's were confirmed by tests written before the fix
(`tests/test_parts_integrity.py`), as the requirements ask.

## Workstream A: lifecycle integrity

| # | Gap | Slice | State |
|---|---|---|---|
| 1 | A part with parts of its own counted as complete when its own build finished; work depending on it started early | A.1 | **Fixed**: `job_parts.outcome_done` |
| 2 | A part that can't be found was dropped from the list and the count | A.1 | **Fixed**: state `missing`, still required |
| 3 | Parts waiting for each other, or for a job that doesn't exist, waited forever with no reason | A.1 | **Fixed**: state `blocked` with the reason |
| 9 | Free-only (and a job allowed only free models) didn't carry to its parts | A.1 | **Fixed**: `server._plan_deferred_slice` |
| 4 | A part's review counts as fulfilling every criterion if it marks any one Met | A.2 | **Fixed**: every criterion Met |
| 5 | Final verification counts a part whose branch is gone as merged | A.2 | **Fixed**: `final_check.changes_present`, or confirmed |
| 6 | A passed final verification isn't tied to the approved requirements: amending them without a new part leaves it passed | A.2 | **Fixed**: `job_parts.fingerprint`, state `stale` |
| 7 | A set-aside part's requirements stay as gaps (right), but there's no reassign, waive or amend action, and the reason says only "isn't complete". The same action is needed for a **missing** part (A.1 shows it, but there's nothing to click to set it aside on purpose; found on job 21, whose list still named 5 deleted duplicates) | A.2 | **Fixed**: `waive`, `set_aside` |
| 8 | At the depth limit, further follow-ups become plan text instead of tracked requirements with a visible decision | A.2 | **Fixed**: `unplaced_parts`, Left for later |
| 10 | Nothing tests that the parts fields (`parent_job_id`, `story`, `depends_on`, `outcome_verification`) survive sync and version differences | A.2 | **Fixed**: `job_sync.EXTRA_JOB_FIELDS` |

## Workstream A: related work and pages

| # | Gap | Slice |
|---|---|---|
| 11 | No "follow-up to", "discovered in" or "supersedes" links, and no Related work section | A.4 |
| 12 | A parent's own plan, tasks and review show as the whole job's, not as a labelled Part 1 | A.4 |
| 13 | A part's page has no "Part N of …" breadcrumb and doesn't show what it inherits | A.4 |
| 14 | Discovered work isn't asked "required for this outcome, or a follow-up?" | A.4 |
| 15 | Home is a flat list: parts are separate rows with "Part N of …", not grouped under their outcome | A.3 · **Fixed**: `homeGroups`, `homeGroupHtml` |

## Workstream B: what intake still lacks

| # | Gap |
|---|---|
| 16 | "Investigate and report" requests are planned freestyle by the feature planner, which can write code |
| 17 | The New job draft doesn't survive a page reload |
| 18 | Bugs split from one report each get all of its attached evidence |
| 19 | No success measures (time to create, repeated questions, wrong routes, intake cost) |

## A.1 as built

- **A part's outcome** (`job_parts.outcome_done`): built, and when it has parts, its whole outcome complete (parts,
  requirements, final verification), followed recursively to `DEPTH_LIMIT`; a loop of parents counts as not done.
  `state` shows such a part as building ("Its own parts: in progress · 1 of 2 parts complete") and `fulfilment` counts
  its requirements only when that outcome is done.
- **Dependencies** wait for the whole outcome (`_dep_done`), except a part's dependency on the job it belongs to, which
  waits for that job's own first story (its `status`), since the job's outcome includes the part. The job's own Part 1
  row is complete once built, for the same reason.
- **A missing part** is a row in state `missing` ("This part can't be found. Restore it, or set its work aside on
  purpose."), counted as required and not complete, and not linked on the page.
- **Loops and missing dependencies**: a backlog part in a `depends_on` loop (`_in_loop`), or waiting on a job that can't
  be found, is `blocked` with that reason and never planned.
- **Model limits**: a part is planned free-only when its job asked for free models or its `allowed_models` are all free
  (`server._only_free_models`), alongside YOLO.

Guards that already held and are now tested: a planned part found through `replaces` stands for its waiting id in state,
readiness and numbering; a part still finds its archived parent.

## A.2 as built

Confirmed first by `tests/test_parts_evidence.py`, then fixed:

- **Evidence covers each criterion** (`job_parts._review_evidence`): the review must list as many Met criteria as the part's
  story has; "its review marked 1 of 3 criteria Met" otherwise. (Counted, not matched by text: reviews word criteria
  their own way.)
- **Decisions on record** (`waive`, `set_aside`, `decide_unplaced`, each needing a reason, the first two undoable; `POST
  jobs/<id>/outcome`). A requirement whose part was set aside is `set_aside` until waived (`waived`, not a gap) or owned
  by another part; a missing part can be set aside on purpose. Nothing is waived any other way.
- **Merge proof** (`final_check.changes_present`): a part whose branch is gone counts as merged only if its whole change
  (before its first commit to its last) is already applied in the base branch, checked in a scratch index, or a person
  confirmed it (`merge_confirmed`). Otherwise final verification waits with "Can't confirm Part N's changes are in …",
  and the page offers **Part N was merged**. Later edits to the same lines can hide a real squash merge; the
  confirmation covers that.
- **Freshness** (`fingerprint`): the record keeps a fingerprint of the requirements, criteria, parts and decisions it
  checked; a different one makes it `stale` and it runs again. A passed record without one is shown as from before this
  (`legacy`), not silently trusted as current.
- **Depth limit**: a job too deep for parts keeps what it left for later as `unplaced_parts` (re-plans keep decisions),
  shown in **Left for later** with **Make a separate job** (opens New job with it; not a part, so not counted in the
  outcome) or **Drop…**.
- **Sync**: the fields an outcome is worked out from now travel between computers.

Not done here: reassigning a requirement to another part has no button; revising the plan does it.

## A.3 as built

- **Grouping** (`homeGroups` in app.js's *Home grouping* section, pure; `tests/test_home_groups_js.py`): each row the filter
  picks is mapped to its top job (`part_of`, or `parent` on archived entries, followed to `HOME_GROUP_DEPTH`; jobs that
  name each other are rooted the same way from either side). Each top job is one group; its members are every job under
  it that Home knows, active, finished or archived, depth-first in part order. A part whose job isn't on this computer is
  grouped under a stand-in naming it.
- **Rows** (`homeGroupHtml`): the outcome's own row with "N of M required parts complete · K need you", a toggle beside
  the row's link (36px, `aria-expanded`, `aria-controls`), and its parts indented by depth (archived ones as plain rows).
  A standalone job is its usual row.
- **Open or closed** (`homeGroupOpen`): the person's last choice for that group, saved per project; else open when a
  part needs them or the filter is Needs you.
- **Lists and counts**: the Jobs list, the filter counts and Completed count groups. A finished part of an active job shows
  in its group, not again under Completed. Paging (Show all) is by group and doesn't open collapsed ones.
- **Archived entries** (`server.archived_jobs`) now carry `parent` and the part `number`, so completed parts stay in their
  group after they're archived.

Not changed: Running now and Activity stay per run. Group actions (archive, YOLO) still act on single jobs; nothing
cascades. Not checked in a real browser (mobile layout, keyboard, dark mode): no headless browser here.
