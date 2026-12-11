# Workflow reliability testing

Use the existing test harnesses and execution paths to test system behavior
across component boundaries. The [validation levels](build-test-commands.md#validation-levels)
give the commands; the [test matrix](test-matrix.md) has the broader functional
catalog. This map is a starting point, not an exhaustive coverage audit.

| System rule | Existing tests to start with |
| --- | --- |
| Execution ownership and stale updates | `tests.test_job_ownership`, `tests.test_remote_tasks`, `tests.test_private_files` |
| Dependencies and parallel work | `tests.e2e.test_parallel_wave`, `tests.test_remote_tasks` |
| Approved intent survives replanning | `tests.test_intent_preservation`, `tests.test_replan_preservation` |
| Completion requires current evidence and unresolved concerns remain visible | `tests.test_evidence_completion_convergence`, `tests.test_corrective_routing` |
| Recovery preserves useful work | `tests.test_stop_lifecycle`, `tests.test_job_sync`, `tests.e2e.test_pipeline_offline` |
| Status and recovery actions agree | `tests.test_question_blockers`, `tests.test_stop_lifecycle`, `tests.test_web_ui` |
| Model and machine restrictions hold | `tests.test_free_only_project`, `tests.test_autorespond_and_usage`, `tests.test_placement` |
| Retries and corrections are bounded | `tests.test_rabbit_hole`, `tests.test_evidence_completion_convergence` |
| Projects and execution remain isolated | `tests.test_job_scope`, `tests.test_job_ownership`, `tests.test_remote_tasks` |
| Human decisions identify the blocker and a resolution | `tests.test_question_blockers`, `tests.test_stop_lifecycle` |

These modules contain relevant tests; their presence does not establish that
every combination of events or every interface is covered. When a workflow
changes, check the applicable tests and add the missing cross-boundary case.
Prefer throwaway repositories and real persistence and execution paths, with
external services, model responses and SSH simulated at their boundaries.

For critical journeys, start with the offline pipeline and parallel-wave E2E
tests, then the focused suites for provider exhaustion, machine loss,
stop/resume, verification failure, replanning, automatic decisions and
concurrent claims. A passing isolated test is not proof that a combined failure
is covered. Live models and physical machines can reveal other failures, but
must not be needed for the standard deterministic regression suite.

The Stop regressions exercise the web action's process-tree signaling and an
immediate parallel-wave resume. The hard-kill lease test checks takeover after
the controller dies. Model calls also use a pipe-watching supervisor: when the
process making the call dies, the supervisor kills the model's process group.
`tests.test_llm_supervision` checks this with SIGKILL and an ordinary model child.
This does not prove cleanup when an independently detached descendant escapes
the group, or when a controller dies while a separate task worker remains alive.
The compound recovery tests combine a real helper subprocess and Git checkpoint
with simulated disconnect, quota and ownership change. The offline parallel-wave
test drives the planner and worker after recovery and checks that completed tasks
are not rebuilt. The machine transfer and external provider remain simulated;
it is not a physical fleet trial.

## Replay a production failure

For each material failure, capture the smallest relevant diagnostic state and
event sequence that still reproduces it. Remove credentials, personal data,
machine-specific paths and unrelated project content; retain the fields,
identities, ordering and relationships needed to reproduce the behavior. Record
the source and what was changed or removed without committing sensitive logs.
If a real diagnostic is unavailable, label the scenario synthetic rather than
claiming it is a production replay.

Add the fixture to the existing test area for the affected behavior and drive
the real state transition or workflow with simulated external dependencies.
Assert both the failure and what must be preserved, including a useful recovery
action where applicable. Reproduce the failure before fixing it, then retain the
fixture and test after the fix. The run described in
`tests/test_replan_preservation.py` is an existing production-derived regression;
its test data is a reduced representation, not a raw diagnostic export.

## AI evaluations

Treat scripted bad responses, unsupported claims, omitted requirements and
premature completion judgments as deterministic development checks of the
actual prompts and gates. The intent, grounding, replanning, completion and
offline pipeline suites above contain examples. Use the optional live-model E2E
command in [build-test-commands.md](build-test-commands.md#end-to-end-tests-a-whole-project-start-to-finish)
for representative live behavior when warranted. Neither method proves general
model quality, and no additional model judge is required in production runs.
