# Persistent goal execution and intelligent escalation

Status: **all four slices built** (2026-12-01). Source: a requirements note (*Persistent Goal Execution & Intelligent Escalation*):
agents shouldn't stop early, ask needless permission or treat intermediate progress as completion; Orchestrator keeps going
toward the approved outcome until it is verified or a legitimate stop occurs. Reuse the existing loops; no new engine.

## What the code confirmed

| Requirement | Today | Gap |
|---|---|---|
| 1. Orchestrator owns completion | A task counts only when the build and the project's tests pass and code was written (`worker_run.task_validation`); a job's outcome only when its parts, requirements and final verification are (`job_parts.outcome`) | Mostly there |
| 2. Clarification routing | `common.classify_clarification` has three kinds: ignore, blocking, question. Every question pauses a non-YOLO job; YOLO answers any question, up to `MAX_AUTO_RESPONSES` = 3 | **Yes**: "should I continue?", "can you test it manually?" and a product decision are treated alike; YOLO also answers material product decisions |
| 3. Resolve before interrupting | The planner's intent gate uses `risk_engine.classify_decision_risk`; builders' questions don't | **Yes** for the builder and debugger |
| 4. Enforce continuation | A task where the AI wrote no code goes straight to Needs you (`task_validation` → `incomplete`), with no retry and no stated reason | **Yes** |
| 5. Monitor the whole outcome | `parts_tick` plans ready waves and runs final verification by itself | Mostly there (outcome-first A.1–A.4) |
| 6. Non-blocking previews | A preview never blocks; only merging needs the person | Wording only |
| 7. Recover before escalating | Debugger, review gap-closure (`review_fix_attempts`), architect rounds (oversight slice 1) | Builder stops: see 4 |
| 8. Accurate status and notifications | "Job Complete: SUCCESS" is sent when any job's build passes, a part included; nothing when an outcome is verified | **Yes** |

## Slices

1. **Route questions by kind** (`common.classify_clarification`, `auto_answer`, `risk_engine.classify_decision_risk`):
   permission and progress → carry on; a request for evidence or manual testing → carry on, Orchestrator runs the tests;
   a technical choice → the agent decides from the approved decisions and existing code; a genuine blocker → fails as
   now; a product or architecture decision that is high-impact or costly to reverse → the person, also in YOLO. The rest
   as today. Applies to every job, not only YOLO, and is recorded (marked, with its kind) so nothing is asked twice.
2. **Continue instead of stopping** (`run_builder.py`, `worker_run.py`): a builder that ends without writing code must say
   why (`stopped_because`); a task that didn't get written is retried with a continuation prompt naming what's left, at
   most twice, before the person is asked (with the reason).
3. **Status and notifications** (`worker_run.send_notifications`, `notifier`, Home): "Part N built" vs "Ready for review"
   vs "Outcome verified" vs "Needs you", with the outcome's progress; a preview labelled as such, never as a request.
4. **Measures**: pauses avoided, human interventions per verified outcome, continuations used, time to verified outcome.

Guardrails: explicit approvals, output scope, free-only and model limits stay; bounded retries; no question twice; the
goal is never silently widened.

## Slice 1 as built

`common.route_question` and `answer_without_person` (`tests/test_question_routing.py`), used at all three places the worker
catches a builder's question. Material decisions (the risk engine's high-impact and costly-to-reverse patterns) always go to
the person, in YOLO too; permission and manual-testing requests carry on; technical choices are the agent's; the rest as
before. Bounded (5 routed answers a job, never the same question twice), separate from YOLO's 3, and labelled on the page.

Not yet: architecture questions aren't sent to the Senior Architect (they go to the person when material, otherwise the
agent decides); the planner's and debugger's questions still use the old path; the risk engine's patterns decide what is
material, so a sensitive topic they don't name (for example showing players' email addresses) isn't caught by them.

## Slice 2 as built

Builders state `stopped_because` when they end without finishing. A task (in a plan) or a job without tasks that ended with
nothing written is re-run with a *CONTINUE THIS TASK* block naming its reason, at most `MAX_CONTINUATIONS` = 2 times, then
the person is asked with the count and reason (`worker_run.continuation_reason`, `no_change_stop`; `tests/test_continuation.py`).
Not retried: blocked edits, fix attempts, work a helper machine ran, overlap with a completed job (asked first). The retry
sits where the worker already computes what changed, so it reuses that and adds no extra repository scan.

Not yet: a task that *fails* its build or tests goes to the existing fix loop as before (that is recovery already); a builder
that writes part of a task and stops isn't detected beyond what the build, tests and later review catch.

## Slice 3 as built

`job_parts.milestone` and `verified_notice` decide what a notification says: "Part N built" (with the outcome's progress),
"Part 1 built", "Ready for review", "Outcome verified" or "Final check failed". Used by the worker (replacing "Job Complete:
SUCCESS"), by `final_check` (new: a notification when an outcome is verified or its check fails) and by the server's push
events (`notifier.Tracker(describe=…)`, `server.run_outcome_notice`); the job's state says **Outcome verified** once it is,
and a part in review says it's one part of its job (`tests/test_status_notifications.py`).

Not changed: previews were already non-blocking (only merging needs the person), so no wording was needed there; "Job
Complete: FAILED" stays as it is (a failed build is a failure whatever the job).

## Slice 4 as built

`execution_measures.measures` over the jobs' own records (no new fields, no model call): pauses avoided, YOLO answers, the
person's interventions, continuations, second architect rounds, verified outcomes and failed final checks, time to a verified
outcome and interventions per verified outcome. Under **How jobs are running** on Activity (`tests/test_execution_measures.py`).

Not measured: model cost (runs don't record a price), rework beyond fix attempts, and "unnecessary" pauses as such (a pause the
person answered can't be told apart from a needed one; routed answers are the pauses avoided).
