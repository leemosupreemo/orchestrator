# Compute placement across computers and AI tools

**Status:** revision 3 (after design review, its open questions and milestone restructuring, 2026-11-29). Milestones 1–3
are built, milestone 4's core is built behind `placement_mode: act` (off by default); see "Built so far" below each
milestone. Where the build differs from this text, the code and `docs/job-recovery.md` win.

## Goal

Get the person a **verified, usable result as soon as possible** with the computers and AI tools they actually have,
without wasting scarce AI usage or making their computers unpleasant to use. Orchestrator decides, for each piece of work,
which computer does it and which AI model it uses, and explains the choice.

- One computer and one AI tool: no change in behaviour, including today's free-model paths and their extra checks.
- Several computers or tools: jobs finish sooner because work goes where it finishes first, AI usage is spent where it
  matters most, and no computer is overbooked.

The guiding rule: more computers and more models should make Orchestrator faster and more reliable, never more complicated
for the person using it.

Non-goals: sharing work between different people's accounts, rented cloud machines, splitting one AI conversation across
models, Windows or Linux workers, and any central scheduler service, queue server or AI-driven scheduling. The scheduler is
small, deterministic Python inside the existing app.

## Today

| What | Where | Limit |
|---|---|---|
| Whole-job machine choice | `scripts/schedule_job.py` `choose_machine_and_model`, `score_machine` | SSH workers in the project's `config/machines.json` only; one decision per job; refuses jobs with more than one task group |
| Tasks at once inside a job | `scripts/worker_run.py` `execute_parallel_task_wave`, `job_runs.breakdown` | Same computer: each task runs `worker_run.py --run-task-view` in its own worktree and returns a result file and changed files |
| Checking a plan's tasks together | `worker_run.py` (`build_ok = all_ok` after the task loop) | **Missing:** once every task passed on its own, nothing builds and tests them combined |
| Jobs at once | `parallel_jobs.py`, `folder_lock.py` | Same computer; overlap checks don't see other computers' jobs |
| Remote test checks | `verification_assist.py`, `verification_placement.py`, `verification_transport.py`, `verification_coordinator.py`, `verification_attempts.py`, `scripts/verification_worker.py` | Two marked checks, one SSH helper, timings entered by hand; covered by mocked and local tests, **not yet run live** |
| Model choice | `scripts/model_router.py`, `scripts/model_registry.py` (tier, `cost_factor`), `ai_providers.py` (`cost: free`) | Per role from allowed models; small tasks prefer free or local; text-only CLIs (`ollama`, `qwen`) excluded from builder fallback by a special case |
| Usage limits | `usage_limits.py`, `project_chat.record_out_of_usage` | Held per tool family on the computer that hit it; not shared |
| Machine facts | `scripts/probe_machine.py`, `ollama_models.machine_specs` | Memory, disk, cores, chip, load, signed-in tools; read at scheduling time for SSH workers only |
| Risk | `risk_engine.py` | Impact, confidence and reversibility per plan; not used for placement |
| Model results | `model_outcomes.py`, `model_attempts.py` | Response acceptance kept apart from later validation; per project and role |
| Job ownership | `owner_epoch` (`account.job_epoch`, `job_sync.py`) | One owner; Continue here raises the epoch |

On the Pro, DAoC-Mobile lists only `local` with `max_concurrent_jobs: 1`.

## Facts that shape the design

1. **Cloud AI uses little local CPU, but the agent doesn't.** The model runs at the provider, yet the coding agent indexes
   the repository, runs shell commands, builds and tests. Resource needs are measured per kind of task, not assumed from
   the model.
2. **Usage limits belong to quota pools, not computers.** A Claude limit hit on the Pro applies on the Air when both use the
   same subscription. Providers can also limit per model, per organisation or per request rate.
3. **Local models (Ollama) cost memory and GPU** on the computer serving them. Apple Silicon shares one memory pool between
   CPU and GPU, so a local model and a Unity build compete directly.
4. **The agent runs where the files are.** Its AI step, build and tests happen on one computer. Only a local model's
   inference can be served from elsewhere.
5. **Readiness costs time.** A fresh Unity copy re-imports `Library`; Xcode rebuilds DerivedData; web projects reinstall
   packages. Remote work pays off only where a ready workspace exists.
6. **One owner per job stays.** Helpers do work and hand results back; they never own the job.
7. **Tasks with different files can still conflict** through contracts, dependencies or shared assumptions. Individually
   passing tasks are not evidence the combined feature works.

## Architecture

Five responsibilities, as small modules in the existing app, not services:

| Layer | Module | Does |
|---|---|---|
| 1. Work profile | `orchestrator/task_profile.py` | Describes each task from the plan, project config and risk engine |
| 2. Inventory | `orchestrator/inventory.py` | What each computer, quota pool and workspace can offer now |
| 3. Placement | `orchestrator/placement.py` | Pure functions: eligibility, estimates, score, assignment, explanation |
| 4. Admission | `orchestrator/admission.py` | Each computer grants or refuses expiring leases on its own capacity |
| 5. Observations | `orchestrator/placement_history.py` | Timings, classified failures, usage and prediction error, fed back to 3 |

Placement **proposes**; admission **decides** whether the capacity is really there. A refused lease makes placement take its
next-best option.

There is **one model policy**. `model_router` produces the ordered list of models eligible for a role and task (allowed
models, capabilities, quality, the free-model rules). Placement only chooses among those candidates, combined with
computers; it never re-ranks models on its own terms or adds models the router excluded.

## 1. Work profile

Derived from what already exists, without an extra AI call:

```json
{
  "task": 3,
  "reasoning": "medium",
  "compute": "high",
  "risk": "low",
  "capabilities": ["file_edit", "shell"],
  "resources": ["unity_editor"]
}
```

Dependencies come from the plan itself (each task's `depends_on`), so the profile doesn't repeat them.

- `reasoning` from the plan's task size, acceptance criteria and the risk engine's impact and confidence; anything touching
  auth, payments, privacy or destructive migrations is `high` (the risk engine already gates these).
- `compute` from the project's stack and the task's likely files (a Unity scene or asset change is `high`), refined by
  measured history for similar tasks.
- `capabilities` the agent needs: `file_edit` and `shell` for builders, `repo_read` and `structured_output` for planners
  and reviewers, `vision` for visual review, `long_context` for large analyses.
- `resources`: exclusive things the task holds, such as a Unity editor on a workspace, a simulator, a device or a port.

## 2. Inventory

### Computers (machine level)

Kept in `~/.orchestrator/inventory.json`, refreshed every 5 minutes and when something changes:

| Resource | Measured as |
|---|---|
| Memory | Available and reclaimable memory and the system's memory pressure level, not a raw free figure |
| Swap | Current use and swap activity over the last minutes |
| CPU | Sustained load (5-minute average) and core count |
| GPU | Whether a local model, simulator or rendering is using it |
| Thermal | The system's thermal state |
| Disk | Free space per volume that work would use |
| Power and use | On power or battery and level, Low Power Mode, whether the person is using the computer (idle time) |
| Speed | A short one-time benchmark, kept with the chip and cores |
| Policy | The computer's role, set by the person (below) |

**Computer roles**, instead of thresholds people have to tune:

| Role | Behaviour |
|---|---|
| Dedicated helper | Takes work whenever it has capacity; background preparation allowed |
| Personal computer (default) | Takes helper work only when plugged in, and keeps headroom so it stays responsive while in use |
| Background only | Takes helper work only when the person has been idle for 10 minutes |
| Disabled | Never takes automatic work |

A computer's own jobs, started by the person on it, are never stopped or blocked by these rules.

### AI tools and quota pools

For each installed tool on each computer: what it can do (capability flags, below), whether it's signed in, its kind (paid,
free with a cap, local), and which **quota pool** it draws from.

- **Pool identity.** Each computer computes an opaque, account-scoped identifier for a tool's sign-in (a keyed hash using a
  per-account secret, never an email address or plain hash of one). Two computers reporting the same identifier share a
  pool. When the identity can't be read reliably, Computers asks once: "Is Claude on the Air the same subscription as on
  this Mac?"
- **Decide locally, share what's known.** No computer coordinates the others. Each makes its own decisions, and shares its
  pools' holds and reset times (later, estimated use and active calls) over the heartbeat. Two computers may still both
  try a nearly exhausted pool at the same moment; the existing model fallback handles that. Reservations across computers
  are added only if that contention shows up in practice.
- **Exhaustion is shared, throttling isn't.** A subscription or quota running out (`usage_limits.detect` kind `usage`)
  becomes a hold on every computer in the pool. A short rate limit (kind `rate`) only slows the computer that hit it.
- **Concurrency per pool, per computer.** Each computer runs at most N calls at once per pool (default 2 for
  subscriptions, 1 for free tiers), so its own parallel tasks don't trigger rate limits.
- **Unknown limits are treated cautiously**, not as free: a free tier with an undocumented cap starts with moderate
  scarcity and a low concurrency limit.
- **Premium usage bands.** When a pool reports how much of its window is used, routing tightens in soft bands, adjusted
  by how soon the window resets (a window resetting within 30 minutes is treated one band lower; one more than a day away,
  one band higher):

  | Used | Band | Routing |
  |---|---|---|
  | 0–60% | Normal | Best suitable model for the strategy |
  | 60–80% | Conserve | Increasingly favour cheaper models for routine work |
  | 80–95% | Reserve | Mostly planning, debugging, security-sensitive work and final review |
  | 95–100% | Critical | Only when no adequate alternative exists |

  These are soft: they raise the usage cost in the score rather than forbid the pool, so a critical bug blocking
  completion can still use it at 95%. When a pool doesn't report usage, there are no bands: holds and cautious routing
  apply, and no percentage is invented. Later, the reserve can be sized from the estimated premium usage the active jobs'
  remaining critical work needs, instead of fixed bands.

### Model capabilities

Added to the model registry, so eligibility is explicit and the `ollama`/`qwen` special case becomes data:

`repo_read`, `file_edit`, `shell`, `structured_output`, `vision`, `long_context`, `network`, `tool_calling`.

A model missing a capability the task profile needs is ineligible regardless of quality. Quality tiers rank only the
eligible ones.

### Workspaces

A **workspace** is a checkout of a project on a computer that work can be leased into. Readiness has four levels:

| Level | Means |
|---|---|
| Cold | No usable copy, or dependencies or tools missing |
| Prepared | Repository and dependencies present, tools installed |
| Warm | Build caches present (Unity `Library`, DerivedData, `node_modules`, Cargo, virtualenv), possibly behind the current code |
| Ready | Warm, at or one fetch from the candidate commit, prerequisites satisfied |

Toolchains recognised (`workspace_readiness.ecosystems`): Unity, .NET, Node, Python, SwiftPM, Xcode, Cargo, Go, Gradle (a JDK) and the Android SDK for an Android app. A project with none of them is Prepared at best, never Warm, since a computer's ability to build it can't be judged.

Each workspace records a fingerprint of toolchain versions, dependency lockfiles and project settings; a mismatch drops it to
Prepared. Workspaces are **leased exclusively** to one attempt at a time and keep their caches afterwards. Cleanup never
touches a leased workspace. Start with one workspace per project per helper; add a second only when measurements show
tasks waiting for it.

### Where inventory travels

Machine-level facts (hardware, load, power, role, tool kinds and capabilities, pool identifiers, holds, local models) go
over the existing heartbeat to the control plane: no project content, credentials, emails or logs, and only the latest
values are kept. This changes the control plane's stated boundary ("never sees model subscriptions"), so
`docs/control-plane.md` and the privacy notes are updated, and the person is told on the Computers page. Per-project facts
(workspaces, timings) stay on the computers, read over SSH or carried in `refs/orchestrator/state`, never in Firestore.

## 3. Placement

### What is placed

A **task**: its AI step, build and tests on one computer. A **check**: a deterministic test slice with no AI. A whole job
with one task is a single task.

A placement for a task is `(computer m, model k, inference host h)`; for a check, `(computer m)`.

### Eligibility (hard rules)

- Online, reachable from the owner over SSH (or is the owner), allowed for the job, its role permits the work now (power,
  idle, disabled), and enabled for this project.
- Design and Tests jobs stay on the owner.
- The project is at the same origin, the workspace fingerprint matches, and the task's **declared prerequisites** pass on
  that computer (services, credentials, devices, environment), not only toolchain versions.
- A project with no Git remote runs only on the owner (no hidden refs to publish to).
- `k` comes from the model policy's candidates, has every capability the task needs, is signed in on `m` (or served by
  `h`), and its pool is not on hold and has a free concurrency slot.
- Exclusive resources the task needs are free on `m`.
- Memory pressure on `m` (and `h`) would stay normal after adding the task's measured profile, and disk stays above the
  build floor (`ORCHESTRATOR_MIN_DISK_GB`, default 15 GB).

### Expected time

```
T_expected = T_queue      # until a slot and a workspace on m are free
           + T_setup      # by workspace level: Ready ≈ fetch; Warm = fetch + incremental build; Prepared/Cold = full
           + T_exec       # AI step with k on h, plus build and tests on m, scaled by contention on m
           + T_handoff    # 0 on the owner; publish + fetch + apply otherwise
           + E[T_rework]  # (1 − p) × typical repair time for this kind of task and model, on the same computer
```

- `p` is the chance of passing build and tests first time for this model and task profile. Repair time is measured
  separately from first attempts, so a failure costs a repair, not a full re-run with queueing and setup again.
- Contention: execution time is multiplied by `max(1, demand_cores / free_cores)` and by a measured factor when memory
  pressure would rise to warning; local-model inference on `m` counts as demand.

### Score

```
score = T_expected + λ·U + μ·R
```

- **U, AI usage:** expected tokens (including likely repairs) × the pool's scarcity. Local: 0. Free with a known cap: rises
  with use. Unknown cap: moderate. Paid: the registry's cost factor, multiplied by the pool's usage band (Normal ×1,
  Conserve ×3, Reserve ×10, Critical ×50 for routine work; high-leverage work pays one band less).
- **R, risk:** uncertainty of the estimate (few samples, high variance), the chance of interruption (laptop, battery,
  recent disconnects on that computer), and remote overhead not already counted.
- **Normalisation:** U and R are expressed in seconds. λ converts one "standard large task on the strongest model" to a
  fixed number of seconds per setting; μ converts one standard deviation of the estimate to seconds. Both are calibrated
  from real runs during explain mode before act mode ships; the values below are starting points.

| Setting | λ (seconds per standard large task's usage) | μ | Effect |
|---|---|---|---|
| Finish fastest | 0 | 0.5 | Time only, mild caution about uncertain estimates |
| Balanced (default) | 120 | 1 | Weighs usage and uncertainty; follows the usage bands |
| Conserve AI usage | 900 | 1 | Routine work goes to free and local models where the policy allows |

AI usage is spent by **leverage**: planning and architecture, root-cause debugging and security-sensitive work get the
strongest eligible model first in every setting; final review next; routine building and cosmetic changes are where the
setting makes cheaper choices. Deterministic builds and tests use none.

### Staying where it is

The owner is the default. A task moves only if its predicted completion improves by more than
`max(30 seconds, 15%)`, and the threshold grows with uncertainty (a placement whose estimate has fewer than 3 samples needs
twice the margin). **Affinity** also favours staying: a computer that just ran this job's previous task has warm caches and
fresh build outputs, so its setup estimate is lower; where a provider supports resuming an agent session, that counts too.

This gives the intended behaviour without special cases:

- **One cloud tool, owner not busy:** nothing moves.
- **One cloud tool, owner under memory pressure or busy building:** the next task moves to a helper with a Ready or Warm
  workspace; otherwise it waits and the helper may be prepared (if its role allows).
- **Many tools and computers:** tasks spread to finish the job soonest; high-leverage work goes to strong models.

### Assigning work: finish the job, not the task

The objective is the time until the job's result is verified and usable (for experience-loop jobs, the time to the
first preview: TTFE).

At each decision point (job start, each stage, and whenever a lease is refused or circumstances change):

1. Rank ready tasks by **critical-path length**: the task's own expected time plus the longest chain of tasks waiting on
   it (`depends_on`). Ties go to the task that unblocks more others, then the longest task, then the oldest.
2. Across jobs, order by the person's job priority, then queue age, so small jobs don't starve.
3. For each task in that order, take the placement with the lowest score, **ask its computer for a lease** (admission),
   and on refusal try the next.
4. Repeat; later tasks see earlier leases.

A placement interface (`assign(tasks, inventory, policy) -> list[Decision]`) keeps the ranking replaceable; the first
version may use plain longest-first ordering and switch to critical-path ranking once timings exist.

Running tasks are never moved. A task is retried elsewhere only when its attempt is lost.

### Doing less work

Before placing anything: reuse a check result that already ran against the same candidate tree and environment, keep the
existing cohesive batching (two or three small tasks in one pass), and never split work further just because another
computer is free. Prepare a workspace only when the expected saving over the next jobs exceeds the preparation cost.

## 4. Admission

Each computer is the only authority over its own capacity. `admission.py` keeps a ledger of leases in
`~/.orchestrator/admission/` under a file lock:

```
lease = {id, holder (job, owner computer, owner_epoch), kind (task | check | job | warm | inference),
         cores, memory, disk, exclusive resources, workspace, pool slots, expires_at}
```

- **Every workload goes through it:** local jobs, local parallel tasks, remote tasks, verification checks, workspace
  preparation and local-model inference. Otherwise they compete without knowing it.
- **Remote:** the owner asks over SSH (the verification worker's transport gets `reserve`, `renew`, `release`). The helper
  checks the request against its current state and existing leases and answers yes with a lease or no with a reason.
- **Expiry:** leases expire unless renewed (every 10 seconds, 60-second lifetime), so a vanished owner frees capacity.
- **Background work yields:** preparation and other optional work is paused or refused first when pressure rises or the
  person starts using the computer.
- **AI pool slots** are local: each computer leases its own calls against its per-pool limit. Nothing is reserved across
  computers in the MVP (see Quota pools).
- **Updates:** an app update waits while leases for running work are held (except a breaking update the person starts).

## 5. Running remote work safely

Remote execution can't be exactly once: a helper may finish its AI step while cut off, after the owner already restarted
the task elsewhere. The guarantees instead:

- **Idempotent dispatch:** starting the same attempt ID twice starts it once.
- **At most one authorised attempt** per task at a time under the lease protocol.
- **Exactly-once acceptance:** the owner applies a task's result once.
- **Fencing at acceptance:** a result is applied only if its attempt ID is the task's current attempt, its `owner_epoch`
  matches the job's current epoch, and its base is the stage's base. Results from expired, superseded or earlier-epoch
  attempts are rejected; their commits are kept on a hidden ref for a day in case the work is worth recovering, then
  deleted.

Steps:

1. **Stage base.** When a stage starts, the owner records an immutable stage base commit (job branch plus finished tasks)
   and publishes it to a hidden ref (`verification_candidate.publish`). Every task in the stage starts from it.
2. **Dispatch.** With a lease granted, the owner starts `worker_run.py --run-task-view` on the helper in its leased
   workspace at the stage base, with the task file and model. The attempt journal (`verification_attempts`,
   `verification_coordinator`) carries attempt ID, epoch, renewals and cancellation.
3. **Result.** The helper commits its changes, pushes them to a hidden result ref, and returns the result file local tasks
   already write.
4. **Acceptance.** The owner fences the result as above, fetches the commit and applies its **patch** onto the current job
   state. Applying one sibling doesn't invalidate the others: each was built against the stage base and is applied as a
   patch; a patch that no longer applies cleanly makes that task rerun on the owner against the integrated state.
5. **Integration gate.** When every task of a stage is applied, the owner verifies the integrated result before the
   stage is checkpointed (see Final verification below). This applies to **local** parallel stages too, closing today's
   gap.
6. **Fallbacks.** A lost helper, refused lease, failed acceptance or a project with no remote: the task runs on the owner.
   Nothing is pushed to the base branch; hidden refs are removed when attempts end.

A helper uses its own sign-ins for its AI step only when the model is allowed by the job's policy and the helper is enabled
for this project; the job page says which computer's subscription was used.

### Final verification

**Rule: the final integrated code must be verified, however its tasks ran.** Sequential tasks can regress each other too:
task C's focused tests can pass while it breaks what task A delivered. But a check is never run twice on the same code:

- **Evidence reuse.** A check result counts for the final state if it ran against the exact final tree, with the same
  command definition and a compatible environment (the candidate tree and command digests the verification code already
  computes). If the last sequential task already ran every required check on the final tree, nothing more runs.
- **What runs** depends on what changed, from the task profiles and risk engine:

| Plan | Verification of the final state |
|---|---|
| Single small task | Today's build and required tests |
| Several sequential tasks | Build and the project's test command on the final tree, unless reused |
| Several parallel tasks | Mandatory after each stage's integration and at the end |
| Auth, billing, schema or other high-risk change | Full configured suite plus extra per-job checks |
| Dependency or architecture change | Full configured suite |
| Copy or cosmetic change | Build and the relevant checks |

- Choosing a subset of regression tests by risk is later work; the MVP runs the project's configured commands.

## 6. Observations and learning

- **Timings** per project, kind of step (AI, build, test, setup, handoff, repair), computer, workspace level, model and task
  profile; medians of recent comparable samples, blended with a prior from hardware and task profile. Observed data gets
  more weight as samples grow; estimates carry a confidence shown in explanations. New models start from their tier's
  prior, not a penalty.
- **Failures are classified before they teach anything:**

| Failure | Learned about |
|---|---|
| Wrong implementation, failed review | Model quality for that task profile |
| Invalid structured response | Model or agent compatibility |
| Out of usage | Quota pool |
| Out of memory, disk full, thermal throttling | Computer capacity |
| Missing tool or prerequisite | Workspace or computer readiness |
| Disconnect, lost lease | Computer reliability |
| Integration gate failure | Task decomposition |
| Person rejects behaviour | Intent (feeds the experience loop, not placement) |

- Outcomes stay split as `model_attempts` and `model_outcomes` already split them: first-pass build, tests, review
  acceptance, repair time, eventual acceptance.
- Every decision is recorded with its prediction and the actual result.

## Modes and rollout

`placement_mode` per project, like `verification_mode`:

- `off`: today's behaviour.
- `explain` (default once built): decisions computed and shown, nothing changes. No extra AI calls, no probes of computers
  not enabled for the project, no workspace preparation, and negligible overhead.
- `act`: decisions carried out, per kind of work (checks first, then tasks).

Helpers are enabled per project; a discovered computer is never used silently.

## What people see

**Built:** Settings → Machines has **Where work runs** (Tasks: Off/Explain/Act; Checks: Off/Measure/Use helpers) and each SSH worker's **Runs checks**, **Runs AI tasks** and **Can be given whole jobs**; the Tests page's check editor has **Can run on another computer**. The job page's **Why?** shows the choice, the reason, the runner-up's estimate and the exclusions.

- **Computers page:** each computer in terms of what it's useful for: "MacBook Air · Personal computer · plugged in ·
  Claude (same subscription as this Mac), Ollama · DAoC-Mobile workspace warm · ready for builds and tests". Problems say
  what to do. The role picker lives here.
- **Job page:** per task and check, where it ran and with what, and **Why?**: estimated time here and on the chosen
  computer, the reasons ("workspace ready", "no competing builds", "no AI usage needed"), and why others were excluded
  ("Air: on battery", "Mini: not enough memory free"). In explain mode it says what would have happened.
- **Settings:** the strategy (Finish fastest, Balanced, Conserve AI usage), the mode, and which computers may help this
  project.

## Failure behaviour

| What goes wrong | What happens |
|---|---|
| Helper goes offline mid-task | Lease expires; the task reruns on the owner; a late result is fenced out and kept for a day |
| Two owners want the last slot on a helper | The helper grants one lease and refuses the other, which takes its next option |
| Lost reply to a dispatch | Retry with the same attempt ID starts nothing new |
| Job moved to another computer mid-task | Epoch changes; results from the old epoch are rejected |
| Helper's pool runs out of usage | Hold propagates to the pool; the task follows the model policy's fallback |
| Integration gate fails | The stage is not checkpointed; the normal fix loop runs on the integrated result |
| Pressure rises on a helper | Optional work pauses; new leases are refused; running tasks continue |
| Person disables a helper | No new leases; running work finishes or is cancelled explicitly |
| App update on a helper | Waits for held leases to end |
| Inventory stale (over 15 minutes) | That computer gets no new placements |
| Estimates badly wrong | Recorded; unstarted tasks are re-placed; changes only after a margin, to avoid flip-flopping |

## Release and compatibility

The helper protocol (lease and task operations) carries a version negotiated before use; computers on an older version get
no work. New job record fields (`placement` per task, attempt IDs) are additive. No breaking release is expected unless the
job file format changes incompatibly during implementation.

## Measuring success

**Built (in part):** the Analytics page's **Work across computers** card (`placement_report.py`): time from a job's first step to a passing result (median, slowest tenth), tasks on other computers, typical task time here and elsewhere, estimate error and the resulting margin, model first-time rates. Also built: waiting for the project folder, the recorded decisions replayed as if Act had been on (`simulate`), and alternating validation as a Trial mode (`trial`). Also built: remote overhead (the round trip beyond the helper's own run, which the helper times) and the guardrails Orchestrator can see (`guardrails`: integration failures as results that wouldn't apply, duplicate attempts and the helper time lost, fix-up attempts, disk full). And the guardrails a person or a later step judges (`outcome_guardrails`, `slow_guardrail`): regressions as a plan's final check failing after every task passed alone, review findings still standing after the automatic fix, each split between jobs that moved work and jobs that didn't; and **Felt slow just now** reports from Settings → Machines, matched to work running on that computer. Not measured: disk use beyond running out.

Placement effectiveness joins the existing intent-convergence metrics on the Analytics page rather than a separate system.

- **Primary:** time from an approved plan to a verified, review-ready result (or first preview for experience-loop jobs),
  median and 90th percentile.
- **Supporting:** TTFE, queue wait, first-pass success, AI usage per accepted job, remote overhead, workspace hit rate,
  prediction error, usage-limit interruptions, duplicate attempts.
- **Guardrails:** integration failures, regressions, unresolved review findings, computers reported as slow by their
  people, unnecessary retries, disk use. CPU utilisation is not a goal.
- **Validation:** offline simulation from recorded timings and plans; explain mode against what actually happened; then act
  mode alternated with baseline on comparable jobs, across a Unity, an Xcode and a web project.

## Milestones

Vertical slices, each useful on its own: understand resources, optimise locally, distribute deterministic work, distribute
AI work, optimise across jobs, learn from outcomes. Each milestone ends with its acceptance tests, a commit per slice, and a
measurement against the baselines recorded in milestone 1. **Milestones 1–3 are the MVP.**

### Milestone 1: Resource awareness

Orchestrator knows what it has, without changing how jobs run.

**Built.** `inventory.py`, `usage_pools.py` (HMAC pools, shared holds, hand-made groups), `workspace_readiness.py`, `step_timings.py`, model abilities in the registry, the Computers page view and roles. Pool identity for Antigravity is left to hand grouping (its sign-in has no reliable identity source). The speed benchmark isn't built: estimates scale a prior by core count until measured timings exist.

| Slice | Where |
|---|---|
| Machine inventory: memory pressure, swap, sustained load, GPU use, thermal state, disk, power, idle time, benchmark | `inventory.py`, from `probe_machine` and `ollama_models` |
| AI inventory: installed tools, models, sign-in, capability flags in the registry (replacing the text-only special case) | `inventory.py`, `model_registry.py` |
| Shared usage awareness: pool identifiers (keyed, account-scoped), confirmation when unsure, usage holds and reset times over the heartbeat; rate limits stay local | `inventory.py`, `project_chat`, heartbeat, control plane |
| Project readiness: toolchains, prerequisites, workspace levels and fingerprints | `inventory.py`, SSH probe |
| Instrumentation: AI, build, test, setup, handoff and repair durations per task, with computer, model and workspace level | run records, `placement_history.py` |
| Computers page: what each computer can do, what's shared, what stops it taking work | web UI |
| Documentation: control-plane privacy boundary updated and disclosed | `docs/control-plane.md` |

**Exit:** for each computer, Orchestrator explains correctly what it can do, which AI pools it shares, and what prevents it
taking work. Baselines exist for the success metrics.

### Milestone 2: Intelligent local execution

Better decisions with one computer, before any distribution.

**Built.** `task_profile.py`, the Speed vs AI usage setting (`model_router.builder_for_task`), `admission.py`, final verification with evidence reuse, and explain mode (`placement.py`, `fleet.py`). Usage bands are not built: no provider reports window usage yet.

| Slice | Where |
|---|---|
| Task profiles from the plan, project config and risk engine | `task_profile.py` |
| Capability-aware model routing, one policy | `model_router.py` consumes capabilities and profiles |
| Premium usage bands (soft, where usage is reported) and the strategy setting: Finish fastest, Balanced, Conserve AI usage | `model_router.py`, settings |
| Local admission ledger for local jobs, parallel tasks, checks and local inference | `admission.py` |
| Final verification for sequential and parallel plans, adaptive by profile | `worker_run.py` |
| Evidence reuse by tree and command digest | `verification.py` |
| Placement in explain mode, with simple estimates (default repair rate, confidence from sample count) | `placement.py`, job page **Why?** |

**Exit:** a one-computer person gets the same or better quality with fewer wasted runs and AI calls; a multi-computer
person can see where work would have gone and why.

### Milestone 3: Intelligent compute offloading

Other computers speed up deterministic work. AI implementation stays on the owner.

**Built.** Worker-authoritative leases over SSH, kept copies (`workspaces.py`), splitting two to eight checks across helpers, self-calibrating timings, roles, submodule support, temporary-ref sweeping. Live-tested Pro to Air on DAoC-Mobile (both checks passed there). Open: the first Unity import on the Air needs a Unity licence there; DAoC-Mobile's split checks are too short to gain from a helper, so it stays in observe mode.

| Slice | Where |
|---|---|
| Live two-Mac pilot of the existing verification code on the Pro and the Air (first; its fixes come before the rest) | `verification_*` |
| Worker-authoritative leases over SSH: `reserve`, `renew`, `release` | `admission.py`, `scripts/verification_worker.py` |
| Workspaces: leased pool (one per project per helper), caches kept, preparation opt-in per computer | `workspaces.py` |
| Machine placement for checks: queue, setup, run and transfer costs | `placement.py` |
| N test slices distributed, generalising the two-check pair; `act` mode for checks | `verification_assist.py`, `verification_placement.py` |
| Recovery: sleeping computers, disconnects, stale results, fallback to the owner | `verification_coordinator.py` |
| Computer roles: Dedicated helper, Personal computer, Background only, Disabled | inventory, Computers page |

**Exit:** a measurable reduction in build and verification time with two or more computers, and safe fallback when a helper
disappears. DAoC-Mobile is the first target because of Unity's import and build times.

### Milestone 4: Intelligent distributed implementation

Several computers and AI tools build one feature.

**Core built** (off by default). `remote_tasks.py` and `scripts/task_worker.py`: a parallel stage's task runs on a `task_helper` in its own kept copy, its result is fenced (attempt, starting code, ownership epoch), patch-checked and applied; anything else runs it here; final verification covers the combined code. Live-tested Pro to Air with a stand-in AI. Step-by-step tasks and whole non-plan jobs can run on helpers too (milestone 5). Open: a real AI task on DAoC-Mobile.

| Slice | Where |
|---|---|
| Remote task dispatch from the parallel-wave seam, ready independent tasks only | `worker_run.py`, transport |
| Joint computer and model choice among the policy's candidates | `placement.py` |
| Exclusive workspace leases for tasks | `workspaces.py`, `admission.py` |
| Stage bases, fenced acceptance (attempt, epoch, base), patch application | `worker_run.py`, `verification_attempts.py` |
| Combined verification after each stage and at the end | milestone 2's final verification |
| Fallback to the owner or another eligible computer | coordinator |

**Exit:** a feature is built across several computers and AI providers into one verified result, with no lost work, no
unauthorised result applied, and no conflicting changes.

### Milestone 5: Fleet-wide optimisation

Optimise several jobs together.

**Built:** overlap checks across computers (job page and job log); critical-path start order within a stage (`placement.critical_order`) and across features in Build the plan (`plan_run.unblocks`); AI calls at once per subscription, shared across computers (`ai_slots`, heartbeat `active`/`busy`); affinity for the computer that worked on the job recently; re-placement of a stage's tasks just before it starts; step-by-step tasks run on helpers in act mode too. **Blocked:** sizing the premium reserve from remaining work, since no provider reports how much of its window is used. Whole jobs that aren't plans (bug fixes, quick fixes) are placed like a one-task plan and can run on a helper in act mode. **Open:** nothing beyond the blocked reserve sizing.

| Slice |
|---|
| Queued jobs and tasks placed across computers; idle helpers take queued jobs |
| Critical-path ranking within and across jobs; person's priority and queue age |
| Overlap checks across computers |
| Shared estimated consumption and active calls per pool; reservations across computers only if contention is demonstrated |
| Reserve sized from remaining critical work instead of fixed bands |
| Affinity for computers with useful caches and context |
| Re-placing unstarted tasks as conditions change, with hysteresis |

**Exit:** with several active features, overall completion time improves and contention drops compared with milestone 4.

### Milestone 6: Adaptive optimisation

Better decisions from history; still deterministic, no learning agents.

**Built:** model performance per task profile from the step timings (`model_stats`), used to pass over cheaper models that keep failing here; project-specific computer speeds (placement uses measured medians); repair cost in estimates; confidence from how much measurements agree; the moving margin calibrated from placement's own error (`calibration`). **Not built:** predictive workspace preparation (the costly part, a Unity import, needs a Unity licence on the helper, and preparation needs a per-computer opt-in first); shared local inference (local models here answer in text only and can't build, so there's little to gain yet). **Blocked:** scarcity from usage windows (no provider reports them).

| Slice |
|---|
| Model performance per task profile, from classified outcomes |
| Project-specific computer speeds |
| Repair-cost prediction in model choice |
| Predictive workspace preparation when expected demand justifies it |
| Shared local inference: an agent using another computer's Ollama |
| Scarcity adjusted continuously by usage and reset time |
| Uncertainty-aware placement (μ·R calibrated) |
| Thresholds, λ and μ calibrated from outcomes |

**Exit:** decisions measurably improve over time against fixed heuristics: shorter completion, less rework, less AI usage.

### Guardrails for every milestone

- One authoritative owner per job.
- One computer and one AI tool keep working exactly as today.
- No AI calls to make scheduling decisions; no central scheduling service.
- No build or test repeated when valid evidence exists.
- No quality or security trade for speed.
- Reuse the existing model routing, verification, recovery and worktree code.

## Acceptance tests

Beyond table tests for the formulas, each scenario below gets a test in the milestone that introduces it:

- One computer, one allowed model: behaviour identical to today, including free-model paths.
- A hold on one computer stops another computer using the same pool.
- Two owners racing for a helper's last slot: one lease granted.
- Lost dispatch reply: retry starts no duplicate.
- Partition: a stale helper result can't overwrite a newer accepted one.
- Two jobs can't lease the same workspace.
- Two individually passing tasks fail the integration gate when incompatible.
- Sequential tasks where the last breaks the first fail final verification.
- A check that already ran on the exact final tree with the same command isn't run again.
- A rate limit on one computer doesn't hold the pool on another; a usage exhaustion does.
- At 95% of a pool's window, a cosmetic task picks a cheaper model and a blocking debug task can still use the pool.
- An earlier owner epoch's result is rejected.
- Rising pressure: the helper refuses new leases and pauses preparation.
- A text-only model is never given a file-editing task.
- Fallback respects model policy, pool holds and capabilities.
- A project with no Git remote keeps today's behaviour.
- Matching toolchains don't bypass missing prerequisites.
- Disabling a helper stops new work; running work finishes or is cancelled.
- An app update waits for held leases.
- A wrong estimate is recorded and improves later decisions without flip-flopping.

## Decisions from review

| Question | Decision |
|---|---|
| Default strategy and threshold | Balanced; 30 s / 15%, raised for uncertain estimates, applied to predicted completion |
| Helpers using their own sign-ins | Yes, when the job's model policy allows the model and the helper is enabled for the project; shown on the job page |
| Explain mode by default | Yes, strictly observational |
| Battery | Personal computers take helper work only when plugged in by default; battery use is opt-in with a 30% floor; the person's own work is never stopped |
| Inventory in the control plane | Yes, minimised, with documentation and disclosure updated |
| Background preparation | Opt-in per computer; on by default for Dedicated helpers |
| Order | Six milestones (resources, local, deterministic offload, distributed AI, fleet, adaptive); 1–3 are the MVP; the live verification pilot opens milestone 3 and gates all remote execution |
| Coordinating shared usage | None: each computer decides locally and shares holds and reset times; reservations across computers only if contention appears |
| Verification after sequential plans | Yes: the final integrated tree is always verified, reusing evidence already produced on that exact tree |
| Premium reserve | Soft usage bands (60 / 80 / 95%) adjusted by reset time, only where usage is reported; sized from remaining work later |

## Open questions

None outstanding. Parameters marked as starting points (thresholds, λ and μ, band multipliers, concurrency limits) are
heuristics to be calibrated in explain mode and the live pilot, not validated values.
