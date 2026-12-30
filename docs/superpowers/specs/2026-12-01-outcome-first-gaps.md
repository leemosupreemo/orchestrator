# Outcome-first: the gaps left after progressive decomposition and adaptive intake

Status: **all built** (2026-12-01): workstream A (A.1 to A.4) and workstream B (gaps 16–19). The rest are planned slices. This records the requirements document *Adaptive job intake,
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
| 11 | No "follow-up to", "discovered in" or "supersedes" links, and no Related work section | A.4 · **Fixed**: `job_lineage.RELATIONS`, Related work |
| 12 | A parent's own plan, tasks and review show as the whole job's, not as a labelled Part 1 | A.4 · **Fixed**: `ownPartLabel` |
| 13 | A part's page has no "Part N of …" breadcrumb and doesn't show what it inherits | A.4 · **Fixed**: `job_lineage.inherits` |
| 14 | Discovered work isn't asked "required for this outcome, or a follow-up?" | A.4 · **Fixed**: `njRelation`, `add_required_part` |
| 15 | Home is a flat list: parts are separate rows with "Part N of …", not grouped under their outcome | A.3 · **Fixed**: `homeGroups`, `homeGroupHtml` |

## Workstream B: what intake still lacks

| # | Gap | State |
|---|---|---|
| 16 | "Investigate and report" requests are planned freestyle by the feature planner, which can write code | **Fixed**: scope `report` → Ask AI |
| 17 | The New job draft doesn't survive a page reload | **Fixed**: `njDraftRestore` |
| 18 | Bugs split from one report each get all of its attached evidence | **Fixed**: `njBugEvidence` |
| 19 | No success measures (time to create, repeated questions, wrong routes, intake cost) | **Fixed**: `intake.measures` |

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

## A.4 (pages) as built

- **Related work** (`job_lineage.RELATIONS`, `related`; `server.related_work`; `tests/test_related_work.py`): `discovered_in`,
  `follow_up_to` and `supersedes` are job ids on the later job, synced between computers. The page lists them both ways
  ("Found in" / "Found here", "Follow-up to" / "Follow-up", "Supersedes" / "Superseded by") with each job's state, in a
  card apart from Parts that says it isn't part of the outcome; links out also show in the page header. A linked job not on
  this computer is listed without a link.
- **Found while testing** (gap found while building this): a bug job made from a Tests job's defect was saved as a *part*
  of the Tests job (`parent_job_id`), so it read "Part of …", grouped under it on Home and inherited its context. It is
  now `discovered_in`, as the requirements ask ("do not … automatically make the test job its parent"), and `parent_id`
  ignores a `parent_job_id` equal to `discovered_in`. No earlier defect bug jobs were found on the Pro, so nothing is
  migrated; one made before this still reads as a part.
- **A part's page** (`job_lineage.inherits`, `server.part_inherits`): the header names the whole trail ("Part 3 of Lobby ·
  in Multiplayer", replacement-aware, a missing job unlinked), and **From the job this is part of** lists the
  requirements it owns with their text and the non-goals and constraints from every job above it. Checked on job 21's
  nested parts.
- **Part 1** (`ownPartLabel`): a job with parts (not a preview) titles its Plan, Tasks and Changes cards "Part 1 · …".
  The title and Parts headline stay the whole outcome's. The storage model is unchanged (the parent still builds Part 1).

## A.4 (historical design, manual follow-up creation retired)

- **New related job…** in a job's More menu opens New job with `related=<id>`. When that job could take a part
  (`living_spec.part_refusal` is empty: not finished, not tests-only, not too deep), the person must answer "Is this
  needed for … to be done?" before it's created; nothing is pre-chosen.
- **Needed** (`POST jobs/<id>/parts`, `living_spec.add_required_part`): the decision amends the scope on record, as a new
  requirement `R-n` with `added_by: person`, so the outcome's fingerprint changes and final verification runs again. A
  new part owns it, planned like any ready part. A job without parts first becomes its own Part 1 (a `story` covering its
  existing requirements), and the new part waits for that while it's unbuilt (one folder, one branch).
- **A follow-up**, or any job that can't take parts: a normal New job run that carries `relation`, checked
  (`relation_param`) and written on the created job (`record_relation`). The earlier job is unchanged; it lists the
  follow-up under Related work. **Make a separate job** in Left for later is linked the same way.

Not built: a button to mark one job as superseding another (the field, sync and display exist), and the small-defect
cases of the requirements' table (fixed inside a part's own iterations, as today). Not checked in a real browser.

## Workstream B as built

- **16, report only** (`intake.SCOPE_QUESTION` option `report`, `intake.route`): the reading may suggest it, but only the
  person's answer to *What should this job make?* routes there, and `build_new_job` refuses a `report` route. The page opens
  **Ask AI** with the request instead: its model works in an empty folder, so nothing in the project can change. Trade-off:
  Ask AI answers from the context it is given (requirements, documents, structure, the start of the main files, history),
  not by opening every file, so a deep investigation may need a follow-up question there.
- **17, the draft** (`njDraftRestore`): the typed fields, shortcut and added context are kept in localStorage per project on
  every edit, and dropped when the request is sent (a run that doesn't finish is offered again on Home, `pending_requests`),
  after 7 days, or with **Start empty**. A link that prefills the form wins. Uploaded attachments aren't kept.
- **18, evidence per bug** (`njEvidenceItems`, `njBugEvidence`, `njBugParams`): logs, files, project files, design links and
  app links each start ticked for the bugs whose text names them, or for every bug when none does; the person changes them in
  the split dialog.
- **19, measures** (`njMeasures`, `intake.clean_measures`, `record_fields`, `intake.measures`, `GET new-job/measures`): time to
  make the job, Continue used, questions shown and answered, the reading's time, attempts and free-only use, whether a draft
  came back; summed with questions the planner asked again and reading-routed jobs whose kind changed, under **How New job is
  doing**. Which model read it, and its money cost, aren't recorded: the reading's child process doesn't report the model.

All four tested in `tests/test_intake_extras.py`. Not checked in a real browser.

## Review fixes (2026-12-01)

A static review after "all built" found six real gaps; each is now covered by `tests/test_outcome_review_fixes.py`:

| Finding | Was | Now |
|---|---|---|
| Split parent | `outcome_done` and `state` required status `completed`, so a `decomposed` job (builds nothing itself) never counted as done and work waiting on it waited forever | Done when its outcome is (parts, requirements, final verification) |
| Archived parent | Found only through active parts: once every part was archived too, an unfinished job left Home and automatic final verification | `archived_parent_ids` reads the archive itself |
| Adding required work | `part_refusal` read the status: a job whose Part 1 was built refused a part though its outcome was open | Judged by the outcome |
| Scoped execution | Only `coverage` was guarded | Every non-production type (`coverage`, `test-audit`, `design`, `feature-design`), on the job or above it: no required part, no deferred parts (Left for later instead), no planning of an existing part, no fix part |
| Skipping refinement | A freestyle "mockup only" / "tests only" / "report only" request skipped Continue straight into production planning | Rule-matched on page and server: the scope question must be answered first |
| Final verification | Passed an unreadable verdict, a "can't tell" and left-out criteria (it read `needs_changes` and errors) | Approving verdict, no blockers, nothing unmet, every criterion Met (`review_failures`) |

Still open: a whole-change review *skipped* because the job predates `outcome_base` doesn't fail the check (it isn't a verdict;
the page says it was skipped).

**Wording the phrase rules miss** (added after): the feature planner, which reads every freestyle request anyway, now says
what it asks the job to make (`execution_scope`). A request it reads as a mockup, tests or report only, whose scope nobody
settled, waits for the person with four choices, even in YOLO (`intake.planner_scope_gate`, `server.answer_scope`;
`tests/test_planner_scope_gate.py`). Nothing is built before planning, so this is still before any code changes. The planner
can misread too, but the cost of that is one question, not a wrong build. Not checked against a live planner yet: whether
models fill the new field reliably shows only in real runs (a missing field means no gate, as before).
