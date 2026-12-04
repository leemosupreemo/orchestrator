# Architectural oversight: closing the Senior Architect loop

Status: **all five slices built** (2026-12-01).

Source: a review proposal (*Architectural Oversight — Implementation Requirements*, baseline `4c1d86e`) to extend the
existing Senior Architect verification into a supervisory feedback loop, without a new agent framework, scheduler or
specification format. This record keeps what the code confirmed and the order it's built in.

## What the code confirmed (checked at `fd9ee12`)

| Claim | Found | Where |
|---|---|---|
| Extreme-tier planners skip the architect entirely | **Yes**: `tier <= EXTREME → return False`; an unknown planner also skips | `risk_engine.should_run_architect_verifier` |
| Accepting the architect's suggestions re-plans without re-verifying | **Yes**: `--skip-verify` | `job_actions.approve` |
| In YOLO a rejected or concerned plan is revised and goes on unchecked | **Yes**: one re-plan, `clarification = None`, no second verification | `new_job.py` verification step |
| Verification has two states (ran / didn't) | **Yes**: not required, unavailable, rejected, stale aren't distinguished on the job | `new_job.py`, `evaluate_plan_gate` |
| Approval isn't bound to what was reviewed | **Yes**: no fingerprint; editing tasks keeps the approval | `plan_edit.py`, `schedule_job.py` (checks `approved` only for `feature-plan`) |
| The verifier may be the planner's own model family | **Yes**: `get_prioritized_models` can boost a family, not avoid one | `model_router.py` |
| The reviewer doesn't see the approved architecture | **Yes**; the builder does (`run_builder.py:268`) | `review_ready.py` |
| Every review finding goes to the builder's gap-closure fix | **Yes**: `needs_changes` → automated fix, never back to planning | `worker_run.py:1867` |

Already in place (not rebuilt): parts inherit non-goals, constraints, owned requirements and sibling outcomes
(`job_lineage.context`, outcome-first A.1–A.4); the integrated final review (`final_check`, now fail-closed); the
approved architecture record and its context block (`architecture.py`); the builder's architecture context.

## Slices

1. **Close the verification loop (P0).** Consequential plans are verified whatever the planner's tier; the verifier is
   from another model family where one is allowed; after the architect asks for changes there is one revision and one
   independent re-verification, then the person decides (also in YOLO: a material blocker is never overridden). The
   verification's state is recorded (not required, unavailable, approved, concerns, rejected) with a fingerprint of the
   plan, requirements and architecture version it reviewed; a material change makes it stale, and dispatch refuses a job
   whose required approval is missing or stale until it's approved again.
2. **Delegation contracts (P0).** Each part carries owned requirements, criteria, dependencies and its allowed output
   scope; the verifier prompt checks decomposition, ownership, needless complexity and integration contracts; parts and
   builders are given the approved architecture decisions and unresolved architect findings that apply to them.
3. **Parent-level checkpoints (P1).** Before planning a consequential later wave, a parent-level architect checkpoint
   with a structured response (`proceed`, `correct_implementation`, `revise_remaining_plan`, `request_evidence`,
   `escalate`) routed through existing actions; blockers hold only the affected parts; the reviewer and final check judge
   architectural coherence too. A small `oversight.py` if it avoids duplication; no new scheduler.
4. **Route corrective work (P1).** The reviewer separates implementation defects from architectural ones; the first go
   to the existing repair loop, the second back to planning (`revise`, `fix_part`).
5. **Project-level conformance (P2).** A read-only "Implementation alignment" audit on the Architecture page; findings
   synced; approved architecture never amended automatically.

Guardrails throughout: no extra model call for simple, low-risk jobs; allowed-model and free-only limits respected;
bounded rounds; YOLO automates routine corrections but never overrides an unresolved material blocker.

## Slice 1 as built

Tests first (`tests/test_architect_loop.py`, 7 of them failing on the old code), then:

- **When** (`risk_engine.should_run_architect_verifier`): the Extreme-tier exemption is gone; any planner skips the
  architect only for a small, grounded, single-story plan that auto-passes the Plan Gate. Free, Medium and Low tiers are
  always checked; an unknown planner is judged by its plan. No verification while a clarifying question is open.
- **Who** (`model_router.get_prioritized_models(avoid_family=…)`): the planner's family is avoided when another family has
  a model meeting the verifier's minimum tier (Extreme); otherwise the best allowed model verifies.
- **How many rounds** (`new_job.verify_plan`, `revise_for_architect`, `--architect-round`, `job_actions.approve`):
  one revision and one fresh verification; still not approved → the person decides, even in YOLO, and Approve then
  accepts the plan as it is. `--skip-verify` is gone.
- **What an approval covers** (`oversight.fingerprint`, `approve`, `verification_state`, `dispatch_block`): tasks,
  requirements, acceptance criteria and the approved architecture version. Approvals record who (architect, gate,
  person). A not-yet-started job that needed the architect doesn't start, by `schedule_job.py` on any machine or by Run
  now, without an approval of its current plan; its state is **Approve again**. Records synced.
- **Shown** on the plan card (`architectLineHtml`).

Not in this slice: re-verifying a plan edited after it started (a resume isn't blocked; slice 3's checkpoints cover work
under way); `plan_edit` itself writes nothing (staleness is computed).

## Slice 2 as built

- **What a part keeps to** (`job_lineage.delegation_block`, `architect_notes`): the builder and reviewer of a part get the job
  above's owned requirements, non-goals and constraints (the planner already did, `context`); any job's builder and reviewer get
  the architect's findings the person approved the plan over. The architect verifying a part's plan gets the same lineage.
- **What the architect checks** (`verifier.md`): decomposition (each requirement owned by exactly one part, each part's done-when,
  order, the interfaces between parts, fit with the parent outcome) and needless complexity. The reviewer (`reviewer.md`) checks
  the change stays within its part and whether it worsens open architect concerns.
- **A part's contract** (`job_parts.contract_gaps`): a part not yet planned without a done-when, or waiting on a missing job, is
  marked in the Parts section beside "owns no requirement".

Already there and not rebuilt: requirement ownership (`story.covers`), dependencies (`depends_on`), the output scope a part may
have (oversight review fixes: none under a mockup or tests job). Tests: `tests/test_delegation_contracts.py`.

## Slice 3 as built

- **When** (`oversight.checkpoint_due`): a job with 3 or more parts, whose finished parts changed since its last checkpoint,
  with a part ready to plan. Smaller jobs: no checkpoint, no model call.
- **How** (`scripts/checkpoint.py`, `prompts/checkpoint.md`): started by `parts_tick` instead of that job's wave, like final
  verification. A verifier model from another family than the planner reads the code the finished parts changed, with the
  requirements, non-goals, constraints, approved architecture and the remaining parts' plans, and answers with a decision and
  findings (`parse_checkpoint`: known decision, severity, affected parts of this job only).
- **Routing**: proceed → nothing changes. A blocker holds the parts it names (`held_parts`; `ready_wave` skips them; Parts
  shows *Held*), and the job asks the person (`needs_person`): **Go ahead anyway…** with a reason (`resolve_checkpoint`) or
  **Revise remaining parts…** (the job's Revise). No architect, or an unreadable answer: recorded, nothing held.
- **Reviews**: `review_ready` gets the approved architecture (reviewer rules); the final check's brief asks for coherence
  between parts (duplication, broken contracts, architecture drift); a replan can't drop an approved requirement id.

Fixed after: while a checkpoint runs, the parts loop plans nothing more for that job (`oversight.checkpoint_running`); at
first it planned the next wave on the very next tick. Found by the functional test of `parts_tick`.

Not in this slice: "correct_implementation" doesn't make a fix part by itself (the person decides; a fix part from a checkpoint
is slice 4's routing); YOLO doesn't resolve a blocker (never overridden automatically). Tests: `tests/test_checkpoints.py`.

## Slice 4 as built

- **Two kinds of problem** (`reviewer.md`, `review_ready.parse_review_outcome` → `architectural`): an approach that's wrong is
  reported under *Architectural problems*, apart from implementation Blockers.
- **Routing** (`worker_run`): implementation defects → the existing automated fix (`trigger_followup_iteration`, once);
  architectural problems → the person, *Approach needs re-planning*, **Re-plan with these findings**
  (`job_actions.replan_from_review` → `revise`). Never automatic, YOLO included.
- **Checkpoint fixes** (`job_actions.fix_part_from_checkpoint`): a checkpoint's *fix a finished part first* becomes a part
  whose done-when is the findings (its review must mark each Met, outcome-first A.2), the held parts wait for it, and the
  checkpoint is resolved by it.

Tests: `tests/test_corrective_routing.py`.

## Slice 5 as built

**Implementation alignment** on the Architecture page (`architecture.audit_prompt`, `parse_audit`, `save_audit`; `POST
architecture/audit`; `archAuditHtml`): a background, read-only check by a model that can't change anything, from the
approved decision, a digest of the repository and what the last finished jobs changed. Each area is aligned, drift or unclear,
with evidence; the result keeps the version it checked. It never edits the decision and never makes a job; drift offers **Make
a job…** for the person (`tests/test_architecture_audit.py`).

Not synced between computers: it's a project-level reading stored in the runtime folder, and running it again is cheap. The
model reads a digest, not every file, so subtle drift inside files can be missed; checkpoints and reviews (slices 3 and 4) read
the code itself.
