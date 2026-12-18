# Adaptive product planning: architecture audit

Status: **slices 1 to 3 built** (scope drives depth, `scope_level.py`; milestones, `milestones.py`; roadmap planning, `feature_map.roadmap`); **slice 4 built** (decision records, `decisions.py`; sharing the plan between computers, `plan_sync.py`); **slice 5 built** (completion on evidence: a failing combined check keeps an epic open and reopens a complete one, an unrelated failure is set aside with a reason, optional improvements are kept apart, and milestones can be listed and demonstrated through the API); **slice 6 built** (the Product roadmap card on the Product page: Now, Next, Later and Done, with blockers, open decisions and the next action; showing a milestone, noting improvements and setting a failed check aside from the app) (2026-12-12). **Review follow-up built** (baseline `04d7acd`): a milestone's demonstration needs evidence per acceptance criterion and every epic its roadmap assigns, and goes stale when an epic is reopened and completed again; an epic of two or more jobs needs a current, passing combined check that really ran (merged jobs are checked on the base); the jobs' questions and answers are written to the decision store (`decisions.reconcile_jobs`); plan reassessment can raise to S3; the move from one milestone to the next is tested end to end. It answers the first step of the "Adaptive product planning (P0)"
brief: what already exists, what is genuinely missing, and the smallest set of changes that closes the gap without a
parallel engine. Read it with `2026-11-30-progressive-decomposition-design.md` and `2026-11-30-adaptive-intake-design.md`,
which already settled much of what the brief asks for.

## What the brief calls for, and what already does it

| Brief | Already in the repo | Verdict |
|---|---|---|
| **1. Scope classification** from the intake, without an extra LLM call | `intake.interpret_prompt` makes the one reading (Continue) and `parse_interpretation` checks it: `intent`, `disciplines`, `deliverable`, `scope` (`atomic change`, `feature`, `epic`, `product`), `complexity`, `risk`, `ambiguity`, `execution_scope`, at most 3 questions. Risk is already separate from scope. | **Partly there. The result is recorded but doesn't choose a planning depth.** Outside `intake.py` I found no code that reads `classification.scope` or `complexity` to decide what the planner must produce. Four levels, not five (no small / complex / large product). No re-assessment as facts emerge. |
| **2. Hierarchy** Product → Milestone → Epic → Job → Task | Product = the project and its PRD (`prd.py`). **Epic ≈ feature**: `features.py` (id, summary, `depends_on`, `paths`, `stories`, `requirements`, KPIs, status `planned`/`in-progress`/`complete`, `rollup`, `layers`), drafted from the PRD in build order by `feature_map.py`, approved one at a time by `epics.py`, run in dependency order by `plan_run.py`. Job → **parts** (`job_parts.py`) → tasks. Runs hang off jobs (`job_runs.py`). | **Epic exists under the name "feature". Milestone does not exist.** Standalone jobs already coexist with features (a job's `feature` is optional). |
| **3. Progressive planning** | Rolling wave inside one job: `living_spec` picks a `ready_story` and defers the rest, `job_parts.ready_wave` plans ready parts together (cap 3), `plan_size` is a backstop, deferred slices become waiting backlog jobs. | **Exists below the job. Not above it.** `feature_map.parse` drafts *every* feature of the product at once; there is no roadmap with only the first milestone decomposed. |
| **4. Shared product context** | PRD with a restorable version history (`prd.py`, `prd-history.json`); architecture with versions, approval and history (`architecture.py`); both shared across computers through the repository (`product_sync.py`, `state_ref.py`); a bounded, by-reference context for parts (`job_lineage.context`); requirement ids `R-n` per job spec (`living_spec`). | **Mostly there.** Missing: stable ids for *product-level* requirements and decisions, and context injected per job by id rather than by section. `oversight.fingerprint` already detects that a plan's basis changed; it doesn't yet cover product-level context. |
| **5. Decision management** | `risk_engine.classify_decision_risk` (impact, reversibility, confidence → proceed, default-and-document, recommend, or stop); `living_spec` entries with `resolvable_by`; intake questions are filtered by that policy, capped at 3, and carry a recommended option and a reason; YOLO/Autopilot answers through `common.route_question`; the existing decision-needed and plan-revision paths. | **Policy and surfacing exist. Persistence doesn't.** No decision record with a stable id that is stored once, linked to the requirements and jobs it affects, and used to revise only those plans. |
| **6. Hierarchical completion** | `acceptance.definition_of_done`; job outcome status and final verification on the integrated code, reusing `verified.json` evidence (`job_parts`, `worker_run.final_verification`); verification states from positive evidence only. | **Job level is done and strong. Feature (epic) and milestone levels are not.** A feature's status is `planned`/`in-progress`/`complete`, reopening when new work attaches (`features.note_work_attached`); I found no integration check at an epic or milestone boundary and no stopping rule that lists optional improvements apart. I did not trace every caller of `features.set_status`. |
| **7. UX** | One New job box; job page shows parts only when a job has them; the **Product** page and **Build the plan** for features. | **Progressive disclosure for jobs exists. Nothing is scope-adaptive.** |

## What this means for the design

1. **Don't add an epic entity.** The brief's epic is the existing feature. The UI can say "epic" where a product has
   milestones, but the store, the dependency rules (`layers`, `plan_run.decide`) and the approval flow stay as they are.
2. **A milestone is the one new, optional record.** A small store beside `features.json` with a stable id, a measurable
   outcome, acceptance criteria, the epics (features) it needs, `depends_on` other milestones, and a status that is
   *derived*, never set by hand. Products without milestones, and standalone jobs, behave exactly as today.
3. **Scope decides depth through one pure function** over the classification the intake already makes
   (`planning_depth(classification) → required outputs`). Extending `product` into small / complex / large happens in the
   same reading (same prompt and parser), so there is no additional LLM call. Re-assessment happens when new facts
   arrive (the planner's own scope reading, an answered decision, a big plan) by running the same function again.
4. **Roadmap mode is a mode of `feature_map`**, not a second planner: for S4/S5 it returns phases and decomposes only the
   first milestone's epics, leaving the rest as headlines with their prerequisites.
5. **Decisions get a record, not a workflow.** One store of accepted decisions (id, category, rationale, what it
   affects, who decided), written by the existing answer and Autopilot paths and read by the context injection and by
   `oversight`'s fingerprint, so a changed decision revises only the plans it touches.
6. **Completion is evidence all the way up.** Feature and milestone completion follow the job rule: derived from
   verified outcomes, with an integration check at the boundary that reuses recorded evidence, and an explicit list of
   optional improvements kept apart so the work stops at the agreed criteria.

## Proposed slices (each independently shippable and tested)

1. **Scope drives depth.** Five levels in the existing reading; `planning_depth`; re-assessment; risk adds oversight
   without adding hierarchy. Tests: button colour, leaderboard, tic-tac-toe, small risky database change, an existing
   standalone job unchanged.
2. **Milestones and derived progress.** The store, dependencies, rollup from epics and verification evidence, no
   dispatch past an unresolved blocking dependency (reusing `plan_run.decide`).
3. **Roadmap planning for S4/S5.** `feature_map` roadmap mode; only the first milestone fully decomposed; downstream
   plans revised, not regenerated, when context changes.
4. **Decision records and context ids.** The store; propagation; independent work continues while a blocking decision
   waits; resume on another computer or provider keeps both.
5. **Hierarchical verification.** Epic and milestone integration checks, failing integration keeps the epic open, the
   stop rule and the optional-improvements list.
6. **Scope-adaptive UI** (Quick change / Product plan / Product roadmap) and **documentation**.

The twelve acceptance scenarios in the brief map onto these slices; each slice adds its own behavioural tests (through
the real functions, not only the stored shapes).

## Decisions to confirm before slice 1

- **Epic = feature** (recommended), or a new entity?
- **Milestones live beside features, in the project's runtime folder, never the control plane**, per `AGENTS.md`.
  Correction found while building slice 2: `features.json` is *not* shared between computers today. Only the PRD and its
  product files travel through `refs/orchestrator/state` (`product_sync.py`). So milestones are per computer for now, like
  features, and sharing features, milestones and decisions across computers is part of slice 4 (the "resume on another
  machine" scenario), not assumed to exist.
- **Release criteria** (the brief's "Product release" row) are left to the last slice: nothing in the audit shows an
  existing product-release record, and the brief's P0 outcome doesn't need one to function. I did not audit
  `releases.py`, which may be about shipping the app itself.
