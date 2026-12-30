# Architecture

Orchestrator plans and builds software with the AI tools you already use. It runs on your own computer, works on a
project's Git repository, and keeps the project's jobs on that computer. It isn't limited to Swift and Xcode (see
[generic projects](generic-projects.md)). Other references: [documentation map](index.md).

## System Overview

Three ways in, one engine:

- **Web app** (`orchestrator/web/`): the main interface. `orchestrator ui` serves it on your computer; the hosted copy
  reaches your computers from anywhere ([control plane](control-plane.md)).
- **Mac app** (`desktop/macos/`): a menu-bar app that runs the same server. It isn't released yet
  ([macOS desktop](macos-desktop.md)).
- **Command line** (`orchestrator/cli.py`): setup, the interactive console and scripts.

A job is planned by `scripts/new_job.py`, started by `scripts/schedule_job.py` and carried out by `scripts/worker_run.py`,
which builds, tests, reviews and opens the pull request. (`scripts/agent_loop.py` is an earlier loop that nothing in the
product runs.)

## Product and Execution Hierarchy

The one description of how these relate; other guides link here.

| Level | What it is | Optional? | Record | How its state is known |
|---|---|---|---|---|
| Product | Requirements, approved architecture, decisions | The documents are optional | `docs/product/prd.md` (seed), `docs/architecture.json`, decisions | n/a |
| Milestone | A measurable product outcome, needing some epics | Yes | `milestones.py` | Derived from its epics and evidence, never set by hand |
| Epic / Feature | A major capability; owns paths | Yes | `epics.py` (the breakdown you approve), `features.py` | Reopens when new work is attached |
| Job | An approved outcome with acceptance criteria; may have parts | No | `.orchestrator/jobs/<id>.json` | `status` is execution; a job with parts has its outcome worked out (`job_parts.py`) |
| Task | One unit of implementation in a job's plan | A job may have one | `plan.tasks` | `task_states.py` |
| Run | One process doing part of a job (plan, build, fix, merge) | No | `logs/ui/<run id>.json` (`job_runs.py`) | Its process and exit |
| Task run | One attempt at one task inside a controlling run | Only for tasks | run events (`run_events.py`) | Keeps its identity across re-planning |

- **Requirements** belong to the product document and to each job's spec. A part inherits its parent job's intent,
  constraints, non-goals and the requirements it covers (`job_lineage.py`).
- **Dependencies:** milestones (`depends_on`), features (build order), parts, and tasks (`depends_on`).
- **Completion:** `acceptance.missing_completion_evidence` is the one authority on whether a job can be completed. Parts,
  milestones and the page's verification wording are all views over that evidence.
- **How much planning a request gets** (one change up to a large product) is decided by `scope_level.py`.

## Who Owns Each Rule

Change the owner; don't restate its rule elsewhere.

| Responsibility | Canonical implementation |
|---|---|
| What the person asked for | `living_spec.py` (intent baseline) |
| Planning depth | `scope_level.py` |
| Whether a plan may start | `oversight.py` (`dispatch_block`) |
| Whether a job is complete | `acceptance.py` |
| Mandatory checks | `test_commands.py`, `quality_gate.py` |
| Who controls a job | `controller_lease.py` (across computers: `account.job_epoch`) |
| Task state | `task_states.py` |
| Bringing task results into the project | `wave_integration.py` |
| Verification wording | `verification_status.py` |
| What a model is sent | `scripts/llm.py` ([context management](context-management.md)) |
| Instructions an AI follows in a project | `project_instructions.py` |
| Saved workflows | `workflows.py` |
| What earlier jobs taught; what becomes lasting guidance | `experience_loop.py`; `project_learning.py` |
| What other programs are told about a job | `automation.py` ([command line](automation.md)) |
| Which design system suits a product | `design_catalog.py` |
| Design context and precedence | `design_system.py`, defaults in `prompts/ux_defaults.md` |
| UX review | `ux_review.py` |
| Questions from agents | `scripts/common.py` (`route_question`), `risk_engine.py` |
| Atomic private files | `private_files.py` |

## Key Components

1.  **Interfaces**: see [System Overview](#system-overview).
2.  **Project Config (`orchestrator/project_config.py`)**: Manages project-specific settings, Xcode configurations, and worker definitions.
3.  **Adaptive Specification & Planning Pipeline (`orchestrator/living_spec.py`, `orchestrator/risk_engine.py`, `orchestrator/scripts/new_job.py`)**: Normalizes everything from a two-sentence prompt to a full PRD into a versioned **Living Feature Spec**, evaluates uncertainty and risk deterministically, and plans in two passes.
4.  **Scheduler and worker (`orchestrator/scripts/schedule_job.py`, `orchestrator/scripts/worker_run.py`)**: Start an approved job and carry it through building, checks, review and delivery.
5.  **LLM Integration (`orchestrator/scripts/llm.py`)**: Provides a unified interface to multiple AI providers (Antigravity, Claude, OpenAI, OpenCode, Kilo Code, Ollama, Poolside, Meta Muse Code) with cross-worktree 15-minute timeout cooldowns (`AttemptAudit.recent_cooldowns`), preference for the preceding step's working model, 3-tier role- and model-capacity-aware context budgeting (`budget_prompt_context`, `model_context_budget_chars` reusing `ollama_api.window_chars`, `[context]` telemetry), provenance-aware handoff checkpoints (`tool_evidence`, `model_conclusions`, revision/file-scoped `decisions`, deferred planning draft cleanup), pruned workspace file lists (`common.list_workspace_files`), structured-event activity timeouts, and `[efficiency]` telemetry.
6.  **Job Management**: State is persisted in `.orchestrator/jobs/` as JSON files, allowing for asynchronous execution and recovery. How a job stops, recovers, is backed up and moves between computers: [Job recovery and ownership](job-recovery.md).
7.  **Live Run Status & Timeline (`orchestrator/web/run_progress.py`, `orchestrator/web/run_timeline.py`)**: Streams worker phases, adaptive planning stages (`[spec]`), gate checkpoints (`[gate]`), and active model calls into the web UI's live status container and step timeline, with persistent log filtering (`filter_persistent_log_chunk`) and unified `Stopping…` → `Paused by you` state transitions. A step ends as the worker's `[progress]` event says (`complete`, `fail`, `fail` with `blocked`, `skip`); the next step starting only means the last one ended. A run is over as soon as its process is (`PtySession._publish_exit`): cleanup, its summary and what the job is told come after, and none of them can keep it "running". `SessionManager` also ends a run whose process is gone but whose reader is stuck. Retrying is shown only while another model is being asked or a retry is scheduled. An acceptance check chained after the tests (`pytest … && python3 tools/verify_level.py`) runs as its own `acceptance` stage (`orchestrator/test_stages.py`), in the same order and with the same verdict; a command that can't safely be taken apart runs whole. The percentage only moves forward within a run. A worker line like `[4/4] …Pull Request` keeps its place in the count, and the worker can say how far through that step it is with `[progress] {"event":"progress","fraction":0.6,"label":"…"}` (`common.emit_progress`), as the pull-request step does after its push and lookup. While a model call runs, the step moves along by how long that model's first-attempt turns usually take on this computer (`step_timings.typical_ai_seconds`, the median of its last 30 successful ones, needing at least 3): it slows as it nears 90% of the step and never claims the step is done. With too little history it doesn't guess.
8.  **Outcomes and parts (`orchestrator/job_parts.py`, `orchestrator/job_lineage.py`)**: A job's outcome is worked out when read, from its parts, their evidence and the final check (`scripts/final_check.py`); a part inherits what the job above owns, rules out and constrains, and its builder, reviewer and architect are told it (`job_lineage.delegation_block`). Links that aren't parts (found in, follow-up to, supersedes) never count in an outcome. See `docs/ai-workflow.md`.
9.  **Architectural oversight (`orchestrator/oversight.py`, `orchestrator/scripts/checkpoint.py`)**: What the Senior Architect's verification covered (a fingerprint of plan, requirements and architecture version), its state, and whether a job may start (`dispatch_block`, used by `schedule_job.py` and `worker_run.run_local`); checkpoints between waves of a job's parts, whose blockers hold the parts they name until the person decides. Read-only Implementation alignment lives in `orchestrator/architecture.py`. Design: `docs/superpowers/specs/2026-12-01-architectural-oversight-design.md`.
10. **Persistent execution (`orchestrator/scripts/common.py`, `orchestrator/scripts/worker_run.py`, `orchestrator/execution_measures.py`)**: An agent's question is routed by kind (`route_question`: carry on, decide, or ask; material decisions always go to the person); a local builder that leaves a task unwritten or reports unfinished acceptance criteria gets up to two continuations with the remaining work. For unexpected task growth the worker consults the Senior Architect before pausing. An unavailable architect leaves the decision with the person. Continuations (`MAX_CONTINUATIONS` = 2), verification retries (1), and corrective attempts (3) all share one bounded ceiling per job (`MAX_SHARED_RETRIES` = 4 in `common.can_attempt_correction`), and corrective debugging iterations carry an intent anchor (`common.preserve_intent_context` across `user_request`, `job.acceptance_criteria`, and `job.plan.acceptance_criteria`) via `refinement_context` and `debug_feedback` into `debug_job.run_propose`; notifications say what was reached (`job_parts.milestone`); Activity sums it up. What went wrong in unsuccessful jobs, and what a later verified correction showed to work, is kept as short evidence-backed lessons in `orchestrator/experience_loop.py` (`.orchestrator/lessons.json`, shared with the jobs through the state ref) and fed back, only where relevant and current, into planning, building, debugging and review; see "Learning from unsuccessful jobs" in `docs/ai-workflow.md`. Design: `docs/superpowers/specs/2026-12-01-persistent-execution-design.md`.
11. **Ownership, task execution and integration (`orchestrator/controller_lease.py`, `orchestrator/wave_integration.py`, `orchestrator/remote_tasks.py`, `orchestrator/run_events.py`, `orchestrator/task_states.py`)**: Three boundaries decide who may change a job and what reaches it.
    *   *Ownership.* One controlling run governs a job: it holds a lease in the job file (run, computer, process, ownership number, heartbeat), taken atomically under the file's lock. Every command that changes a job takes the lease first (`controlling`, `run_controlled`) and is refused, changing nothing, while another run holds it; discard and delete are the exception. A process a run starts for part of its work holds no lease: a scheduler or worker started by a re-plan works under its parent's (`LEASE_ENV`), and a task worker ends with its run (`end_with_parent`). Between computers the lease is not visible: the shared job carries only a marker (`public_marker`), and a takeover is refused while it is recent or unreadable (`takeover_conflict`). This is conservative refusal, not distributed consensus; a quiet heartbeat is treated as abandoned, never as stopped. A run that lost the job is fenced from writing to it (`write_json`) and from integrating results (`lost`, asked before each result goes in).
    *   *Task execution.* A job has runs; its controlling run has task runs, each with an identity that survives re-planning (`job_runs`, `task_states`). A parallel wave builds each task in its own checkout, local or on a helper, and records what happened as structured run events (`run_events`).
    *   *Integration.* Every task result, from this computer or a helper, is brought back as a result kept apart (`wave_integration.collect`, `remote_tasks.stage_result`) and goes into the project through one gate (`Integrator.offer`), one at a time, in the plan's order: an overlap with another task's result, a file changed in the project meanwhile or a moved branch sets it aside or refuses it; a path outside the project, a link that leaves it or a submodule change is refused whole. A task that runs alone is the only case still applied as a patch (`remote_tasks.apply_result`). What the tests establish and the limits of this model: `docs/workflow-reliability-testing.md`.
12. **Which model gets which work (`orchestrator/capability_checks.py`)**: `needs(role, images)` and `task_profile.needs` say what a step takes; `lacks(model, needed)` is the one answer to whether a model can do it here, from what the registry declares, what a tool was seen to refuse (kept 24 hours, or until the tool's setup changes) and whether its permissions can be enforced. The router, `run_llm`'s fallbacks, a job's tasks (`task_blocks`) and the choice of another computer (`computer_lacks`) all ask it. When nothing allowed can do a step, `NoCapableModel` names the missing ability and what would help, and the job waits with a `capability` blocker that clears when a model can.
13. **What an agent may change (`orchestrator/permissions.py`)**: one policy per kind of work, applied to every AI command by `enforce` just before it starts, through `job_scope.confine`. No provider setting is an input. See [Security](security.md#what-ai-agents-can-do).
14. **Finding the relevant part of a project (`orchestrator/project_lookup.py`)**: files, definitions, uses, tests, folder instructions and recent commits for a question or task, by `git grep` and file reads, with no model call. Used by Ask AI, by models that can't open files, and as a planner's starting points. See [Context management](context-management.md#finding-the-relevant-part-of-a-project).

## Adaptive Specification & Planning Architecture

Before these stages, the New job page's intake (`orchestrator/intake.py`; `docs/ai-workflow.md`, *Intake*) may add context, a provisional reading and the person's answers to the request, and picks the planner (`intake.route`). It never plans.

Every feature or freestyle request passes through four logical stages before implementation begins:

1.  **Input Interpreter & Context Analyzer (`orchestrator/living_spec.py`)**:
    *   Accepts sparse text, structured briefs, attached spec files/URLs, product documents (`prd.md`), and approved architecture (`docs/architecture.json`).
    *   Measures decision-completeness depth (`sparse`, `partial`, `detailed`) based on resolved architectural and product signals rather than raw text length.
    *   Verifies referenced file paths against the repository (`verify_evidence_paths`), flagging stale or renamed paths and suggesting real repository replacements.
2.  **Spec & Decision Engine (`orchestrator/living_spec.py` + `orchestrator/risk_engine.py`)**:
    *   Synthesizes the canonical **Living Feature Spec** (persisted to `job["spec"]` and `.orchestrator/output/<job_id>/spec.json` & `spec.md`) with explicit provenance tags (`explicit`, `code_derived`, `inferred`) and source references.
    *   Ensures every feature carries **Success Criteria** (`spec["success_criteria"]`, explicit or implied from context/expected outcome). When an analytics or monitoring app (Mixpanel, Amplitude, PostHog, Sentry, Datadog, New Relic) is connected, `spec["kpi_metrics"]` ties those success criteria to a **Primary KPI** and at least one **Guardrail / Counter-KPI** metric. When no analytics app is connected, it recommends setting up analytics/KPIs **once** (`kpi_setup_recommended_once` in `.orchestrator/config/settings.json`) and then stays silent on KPIs until analytics is connected in setup.
    *   Evaluates open decisions across qualitative **Confidence** (`high`/`medium`/`low`), **Impact** (`low`/`medium`/`high`), and **Reversibility** (`easy`/`moderate`/`costly`) with deterministic guardrails for privacy/PII, security/auth, scoring/ranking fairness, schema migrations, and manifest files:
        *   *High confidence, low risk* → `proceed` automatically.
        *   *Low confidence, low impact, reversible* → `assume_default` and record in `spec["assumptions"]`.
        *   *Low confidence, technically investigable* → `investigate` the repository for matching symbols/files and resolve automatically when found.
        *   *Low confidence, high product impact or costly reversibility* → `clarify` (pause at the **Intent Gate** with a targeted human question).
        *   *Conflicting explicit requirements* (e.g., request contradicts `prd.md` `"Not this"` or approved `docs/architecture.json`) → `stop_conflict` at the **Intent Gate**.
3.  **Adaptive Dual-Pass / Single-Pass Rolling-Wave Planner (`orchestrator/prompts/planner_spec.md` + `orchestrator/prompts/planner_feature.md`)**:
    *   **Pass A (Outcome, Story Decomposition & Single-Pass Collapse)**: Synthesizes the Living Feature Spec, decomposes the epic into vertical user-story slices (`MVP` / `Next` / `Later`), selects the first `ready_story_id`, and evaluates the **Intent Gate**. For single-slice requests ($\le 3$ tasks, 1 story, no `deferred` stories, no blocking ambiguity), Pass A emits `"pass": "combined"` with `tasks` and `test_cases` in one shot—skipping the separate Pass B LLM call. If the Intent Gate pauses for clarification or conflict resolution, Pass B is skipped until resolved.
    *   **Pass B (Repository-Aware Execution Planning)**: Runs for multi-story epics or post-clarification plans; deeply plans implementation tasks, affected files, and automated `test_cases` for only the ready story slice (omitting redundant `project_docs` already distilled in `pass_b_context`), while moving remaining stories into `plan["deferred"]`.
    *   **Rolling-Wave Deferred Backlog**: When a job with `deferred` slices is approved (or auto-approved), `living_spec.create_deferred_backlog_jobs` automatically creates waiting `status: "backlog"` follow-up jobs linked via `deferred_from` and `feature`.
4.  **Lightweight Gates, Single-Retry Validation & Mid-Execution Replan Protection (`orchestrator/risk_engine.py`, `orchestrator/scripts/new_job.py`)**:
    *   **Consolidated Plan-Quality Retry (`enforce_plan_quality`)**: Runs `test_cases.plan_problems`, `plan_size.measure`, and `slice_check.problems` together and performs at most **1 combined self-correction LLM call** (instead of up to 4 sequential retries).
    *   **Conditional Senior Architect Verifier (`should_run_architect_verifier`)**: Skips the extra `verifier.md` LLM call when a high-tier paid planner produces a grounded (`likely_files` + `tests`), single-slice plan that already auto-passes the deterministic Plan Gate; retains verification for free/medium-tier models, multi-story epics, manifest edits, and ungrounded plans.
    *   **Intent Gate**: Blocks on conflicts or high-impact ambiguity; auto-passes when decisions are explicit, code-derived, or low-risk defaults.
    *   **Plan Gate**: Evaluates `test_cases`, `slice_check`, `plan_size`, manifest modifications, and Senior Architect verification. Small, low-risk, warning-free slices automatically pass (`auto_pass: true`, `job["auto_passed_gates"] = true`).
    *   **Mid-Execution Replan Invariants**: During mid-run replanning, completed tasks are preserved and `living_spec.validate_replan_invariants` blocks silent removal of `[explicit]` acceptance criteria or violation of `[explicit]` non-goals.
5.  **Prototype-First Human Experience Loop (`orchestrator/experience_loop.py`)**:
    *   Separates the **Autonomous Engineering Loop** (`debug_job.py`, triggered by build/test/review failures) from the **Human Experience Loop** (`experience_loop.py`, triggered when the user tries a working version `v0.1`, `v0.2`, ... and reacts to it).
    *   Optimizes **Time to First Experience (TTFE)** by treating reversible product-behavior defaults (such as initial scoring or tie-breaker rules) as v0.1 **Product Hypotheses** (`spec["product_hypotheses"]`) while keeping unsafe/irreversible choices (privacy/PII, auth, billing, destructive migrations) gated.
    *   Runs a 5-way **Change-Impact Classifier** (`visual_or_copy`, `behavior_change`, `new_capability`, `fundamental_rethink`, `undo`), locks previously accepted criteria against regression (`spec["locked_behaviors"]`), and enforces an **Architectural Churn / Refactor Guardrail** when three or more attempts really changed the same files (planned files, undone attempts and trims of unplanned files don't count; the job's version history says so in one line).
    *   Computes the 5 **Intent-Convergence Metrics** (`avg_ttfe_seconds`, `avg_iteration_seconds`, `avg_iterations_to_accept`, `rework_regression_rate`, `avg_interaction_burden`) exposed on the Analytics page.
6.  **Execution & Prompt Efficiency Guardrails (`worker_run.py`, `run_builder.py`, `run_build_and_tests.py`, `prd.py`)**:
    *   **Cohesive Task Batching (`can_batch_cohesive_tasks`)**: Executes 2–3 explicitly small remaining tasks that share overlapping `likely_files` ($\le 4$ total unique files) in a single combined builder pass while keeping disjoint-file tasks in separate per-task commits for independent revert.
    *   **Single-Pass Build Capture & Deterministic Failure Summaries**: `run_build_and_tests.py` captures build output on the first execution (never re-running failed builds) and summarizes compiler/test failures deterministically (`extract_deterministic_failure_summary`) without burning an extra summary LLM call before `debug_job.py` inspects the logs; `debug_job.py` omits `build.log` when the build succeeded.
    *   **Trimmed Context & Smart PRD Sync**: `run_builder.py` injects `### UI screenshot evidence` only when `likely_files` touches frontend/UI files or `ui_review` is configured; `generate_test_index.py` (max 35 suites) and `test_cases.library_index` (max 40 relevance-filtered cases) bound test-index prompt size; and `prd.should_check` skips post-job PRD LLM checks on `visual_or_copy` / `undo` refinements and YOLO-only autoresponses on non-feature jobs.

## Multi-Agent Workflow

The system uses a tiered agent architecture:

*   **Planner**: Analyzes requirements and breaks them down into actionable tasks.
*   **Designer**: Creates high-fidelity specs for features (Stitch AI mode).
*   **Builder**: Executes individual tasks, writing code and tests.
*   **Reviewer**: Analyzes code changes for quality and adherence to standards and the approved architecture, and reports a wrong approach (re-planned) apart from wrong code (fixed).
*   **Verifier (Senior Architect)**: Independently reviews consequential plans before they're built, from another model family than the planner where allowed, with one revision and one re-verification before the person decides; looks at finished parts between waves (checkpoints); and checks read-only that the code still follows the approved architecture.
*   **Debugger**: Specialized agent for root-cause analysis and fixing failures.

## Execution Modes

*   **Local**: Executes tasks directly on the host machine.
*   **SSH (Fleet)**: The scheduler can hand a whole job to an SSH worker listed in the project's `machines.json` (one that doesn't set `takes_jobs: false`).
*   **Compute placement** ([design](superpowers/specs/2026-11-29-compute-placement-design.md)): the computer that owns a job stays its only source of truth, and other computers help:
    *   Each computer keeps an inventory of what it can offer (`inventory.py`) and shares a short summary, its AI usage pools (`usage_pools.py`, opaque ids) and usage holds through the heartbeat.
    *   Work takes leases from the computer that runs it (`admission.py`), which decides from its own memory, disk, cores and role, locally or asked over SSH.
    *   Explain mode (`placement.py`) records where each task would finish soonest; `placement_mode: act` acts on it.
    *   Helpers run split checks (`verification_assist.py`) and, in act mode, plan tasks or whole jobs (`remote_tasks.py`, `scripts/task_worker.py`) in kept copies of the project (`workspaces.py`). Results are fenced and checked against the starting code; a task of a parallel wave comes back kept apart and is integrated with the local tasks' results through the same gate, while a task that runs alone is applied as a patch. Final verification builds and tests the combined plan.
    *   AI calls at once are capped per subscription across computers (`ai_slots.py`).

## Integration Points

*   **Xcode**: Interfaces with `xcodebuild`, `xcrun`, and `simctl`.
*   **GitHub**: Uses `gh` CLI for issue tracking, branch management, and pull requests.
*   **Firebase**: Automates app distribution for visual QA.

## Test evidence and completion boundaries

One module decides each question. `orchestrator/test_commands.py` says which checks are mandatory (`is_mandatory`,
`mandatory_names`, `mandatory_for`), what a required check's report must show (`run_one`), what the project's own test run can
show (`main_suite_problem`) and what setup evidence was recorded under (`setup_fingerprint`). `orchestrator/acceptance.py` is the
one authority on whether a job can be completed or merged (`missing_completion_evidence`); every completion path (the manual
actions, the worker's final gate, integrated parent jobs and the status shown on the page) asks it. `job_actions.completion_refused` is how
the web app and the console ask it, before merging, marking complete or clearing up jobs whose issue was closed. A job put away
unfinished is `archived` with its `restore_status`, never `completed`. `orchestrator/verification_status.py`
only translates its answer, and the job's own states, into what a person reads: it never decides completion. The page renders
that translation and interprets nothing. Evidence is not valid for a different setup, commit, or requirement set; legacy evidence
with no record of its setup is never given one after the fact.
