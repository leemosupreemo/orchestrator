# Workflow reliability testing

Use the existing test harnesses and execution paths to test system behavior
across component boundaries. The [validation levels](build-test-commands.md#validation-levels)
give the commands; the [test matrix](test-matrix.md) has the broader functional
catalog. This map is a starting point, not an exhaustive coverage audit.

| System rule | Existing tests to start with |
| --- | --- |
| Execution ownership and stale updates | `tests.test_ownership_scenarios`, `tests.test_controller_lease`, `tests.test_controlled_entry_points`, `tests.test_takeover_guard`, `tests.test_job_ownership`, `tests.test_remote_tasks`, `tests.test_private_files` |
| Dependencies and parallel work | `tests.e2e.test_parallel_wave`, `tests.test_wave_integration`, `tests.test_remote_tasks` |
| Local and helper results integrate by one rule | `tests.test_wave_integration`, `tests.test_remote_staging` |
| A crash leaves nothing running or writing | `tests.e2e.test_hard_crash`, `tests.test_llm_supervision`, `tests.test_ownership_scenarios` |
| Required verification cannot pass unrun | `tests.test_verified_evidence`, `tests.test_run_build_and_tests`, `tests.test_verification_worker`, `tests.test_test_commands`, `tests.test_verification`, `tests.test_test_results` |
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
A task worker ends with the run that started it (`controller_lease.end_with_parent`),
which closes the pipes its model supervisors watch. `tests.e2e.test_hard_crash`
SIGKILLs the controlling run, and what started it, during a three-task wave and
during the last task of a job whose other tasks were finished, using builds that
never finish by themselves. It checks that no task worker or model process
survives, that nothing abandoned changes the job or the project, that the dead
run does not hold the job, that finished checkpoints and their commits are
untouched, and that resuming builds only what is left, once, in fresh checkouts.
The compound recovery tests combine a real helper subprocess and Git checkpoint
with simulated disconnect, quota and ownership change. The offline parallel-wave
test drives the planner and worker after recovery and checks that completed tasks
are not rebuilt. The machine transfer and external provider remain simulated;
it is not a physical fleet trial.

## Verification and completion coverage (Initiative B)

What can make a job look verified without being so, and the test that refuses it:

| Scenario | Where it is refused and tested |
| --- | --- |
| Required check removed, filtered or lost | `test_verification_setup` (RequiredChecksCannotDisappear), run and recorded under one rule (`OneMandatoryRule`) |
| Builder says no tests are needed | `test_verification_setup` (a job that selects no tests still runs every required check) |
| Setup or requirements changed after the job passed | `test_verification_setup`; `e2e.test_verification_workflow` (outdated, then retry without rebuilding) |
| Legacy active job without a fingerprint | `test_verification_setup` (refused when mandatory checks apply; history left alone) |
| Required environment unavailable | `test_verification_setup` (blocked is not failed), `e2e.test_verification_workflow` (job keeps its work, no AI fix, retry completes) |
| Assigned test did not execute | `test_completion_refusals` |
| Optional-declared test covers a mandatory outcome | `test_completion_refusals` |
| Stale report or zero tests | `test_completion_refusals`, `test_test_results` |
| Main suite only skipped, or skipped what a case needs | `test_verification_setup` (MainSuiteSkipTests), `test_completion_refusals` |
| Plan's cases no longer account for the requirements | `test_requirement_mapping` |
| Bug fix without a kept reproduction, or one claimed without evidence | `test_requirement_mapping`, `e2e.test_verification_workflow` (BugFix) |
| Individual tasks pass, integrated check fails | `test_worker_run`, `test_job_parts` (final verification) |

Test library retrieval and the rule-guarding cases reaching the planner: `test_library_retrieval` and
`e2e.test_verification_workflow` (InvariantRetrieval). The summary and its card: `test_verification_status`,
`test_verification_status_ui`.

Offline end-to-end scenarios (`e2e.test_verification_workflow`, on the existing harness): a bug fix that fails before and passes
after, is reviewed and merged with its regression test kept; a two-task feature that is verified as a whole and completes; the
same feature where each task passes alone but the whole fails, which is never reviewed; changed requirements; an unavailable
required environment; and a rule-guarding case reaching the planner.

Known limits: a required check with no `results` report is judged by its exit status only. A small UI change has no scenario of
its own: it completes through the same gate, but the UX review needs screenshot capture that the offline harness doesn't script.
The job list's status pills are not reconciled with the job page's verification card. A later job breaking an earlier job's
guarded behaviour is caught by the project's whole test run at the final check (the multi-task scenario), not by a separate
scenario.

## Ownership scenarios

`tests.test_ownership_scenarios` walks each scenario through the real pieces: a job
file and its lease, two computers sharing jobs through a bare repository, the
parallel wave, and a helper's task worker.

| Scenario | Behavior tested |
| --- | --- |
| Two computers continue one job | The second is refused while the first's lease is fresh, including just inside the staleness limit; a copy with a lower ownership number is refused outright. Nothing is written. |
| Another computer has a fresh heartbeat | Taking the job over from its shared snapshot is refused with the computer named and the time to wait; nothing is imported. |
| Ownership information is unreadable | A damaged lease, or a shared marker that cannot be read, is never read as "nobody runs this": the start or takeover is refused and says what to clear. A damaged lease of a lower ownership number does not block a deliberate takeover. |
| A computer disconnects while executing | Tasks already integrated and checkpointed stay; a helper that went quiet is set aside (`tests.test_remote_tasks`). |
| Ownership transfers | The previous owner's writes to the job are refused (the job-file fence) and it is told the job moved. |
| The original computer reconnects | Before each result goes into the project the wave asks whether its run still controls the job and drops the rest if not, including a helper's staged result. Its older snapshot cannot overwrite the new owner's job. |
| An old helper submits a late result | Rejected whether the result would be applied at once or kept apart for a wave; the checkout is untouched. |
| A stale heartbeat, original still executing | The silent run is replaced but only ever described as treated as abandoned, never as stopped; the event names it; its heartbeat finds the lease gone and its writes are refused. |

## Known limitations

These are properties of the supported model, not defects waiting for a fix:

- **Ownership is not globally atomic.** The controlling-run lease is exact on one
  computer. Between computers there is no authority that can answer in the
  moment, and there is no distributed consensus. A takeover is made conservative:
  it is refused while the other computer's shared marker (who, and a heartbeat in
  five-minute steps) is under 15 minutes old, and when the marker cannot be read.
  A computer that crashed can therefore hold a job for up to about 15 minutes.
- **A quiet heartbeat is not proof that a run has stopped.** A computer that was
  disconnected may still be building. Taking the job over cuts it off: its
  heartbeat finds the lease gone, its job writes are refused, and its results are
  not integrated. It is stopped when it next looks, not at the instant of the
  takeover. Work it did to its own checkouts or branch is not undone, and what it
  spends in model time until then is spent.
- **Two computers racing a Continue are decided by the ownership number each
  raised**, as before, not by a single arbiter. Computers that predate the shared
  marker do not publish it and get no protection from it.
- **Process cleanup covers ordinary descendants.** A task worker ends with its
  run and a model's process group ends with its caller. A descendant that detaches
  itself into a new session or group escapes both. There is no general process
  manager.
- **Helper computers are cancelled by protocol, not by process control.** A helper
  whose owner vanishes ends when its attempt is cancelled, times out or is
  forgotten, not when the owner dies.
- **The physical two-computer trial is not part of the deterministic suites.** The
  suites above are simulated and single-machine. The physical trial is run by hand
  (see "Physical two-computer trial" below) and its results are a record of one
  run, not a test that keeps passing.
- **Stopping a run mid-stage discards that stage's results that were not yet
  integrated.** A parallel stage integrates its tasks together when they have all
  finished; a stop (or a crash) before then throws away what helpers had already
  handed back, and Continue builds those tasks again. Nothing is duplicated and
  nothing is lost that was committed, but model time is spent twice.
- **A helper that is cut off ends its task about a minute later.** The helper stops a
  task whose owner has not asked about it for 60 seconds, so a disconnect longer than
  that costs the helper's work; the controller sets the late answer aside and runs
  the task itself.
- **A refused takeover is only as good as the marker.** A run that died is not
  reported as running (its process is gone), so another computer may take that job
  over at once; a run that is alive but unreachable is covered only by the 15-minute
  wait above.

## Physical two-computer trial

Run on 2026-12-11 between two Macs (the controller, and a MacBook Air as the helper and
the second controller) with a throwaway project whose remote was a bare repository on the Air
(`ssh`), never a real project. The model was a scripted stand-in (`tests/e2e/fake_opencode.py`
on both computers and a note-writing stand-in for the helper's task), so the trial checks
**ownership, placement, integration, recovery and the shared state**, not model quality.
Three independent tasks (notes A, B and C) were planned; placement sent tasks to the Air
(`task_helper: true`, `takes_jobs: false`).

What the trial did *not* exercise, plainly: the control plane (Firestore) and the hosted web app were not
involved; the Air's takeover called `server.import_remote_job` with the job's account entry, the
same function the UI calls, rather than clicking through two UIs; a network disconnect was made by a
shim in front of `ssh` on the controller (the Air kept running), not by pulling a cable.

| # | Scenario | Result |
| --- | --- | --- |
| 1 | Normal distributed run | Passed. Tasks ran on both computers; each came back once; three commits, one per task. |
| 2 | Simultaneous Continue | Passed after a fix (below). Of two started together, one ran and one was refused ("Nothing was started"); the Air's takeover attempt during the run was refused (409) and moved nothing; no duplicate commits. |
| 3 | Helper disconnect (over 60 s) | Passed. The helper ended its held tasks itself; on reconnect the controller set the helpers' answers aside and ran the tasks here; each note once, three commits. |
| 4 | Stop and resume | Passed. No processes left on either computer; Continue finished with each note once (results not yet integrated were rebuilt, see the limitation above). |
| 5 | Controller crash (SIGKILL of the lease holder) | Passed after a fix (below). The scheduler it started ended within 5 s; the helper's tasks ended within their lease (about a minute). |
| 6 | Cross-machine recovery | Passed after a fix (below). With A and C finished and B crashed mid-build, the Air took the job over, fetched A and C from the job branch on origin, built only B, reviewed it, and merged; the final branch had each task's commit once. |
| 7 | Original computer reconnects | Passed. After the state sync the old controller's copy was marked moved (ownership number 2) and Continue was refused ("Nothing was run here"); its branch and the job were unchanged. |
| 8 | Final combined verification | Passed. In a fresh clone of origin: the merge and each task's commit once, no duplicate commits, build and the project's tests passing, job archived. |

Defects the trial found, each fixed with a reduced deterministic test:

- Killing only the process that holds the lease left the scheduler it had started running
  as an owner-less controller (`controller_lease.end_with_owner`,
  `ProcessesStartedByARunEndWithItTests`).
- A job taken over from the shared state wrote no `brief.md`, so its review step failed on
  the new computer (`import_remote_job`, `CrossMachineJobsTests`).
- A refused or no-op lease change rewrote the job file from stale content, which could undo
  a concurrent save: two simultaneous Continues lost the winner's approval
  (`private_files.UNCHANGED`, `ARefusedStartWritesNothingTests`).

A fourth defect came from the validation that followed, not the trial: the first version of the
scheduler's "end with the lease owner" watcher outlived its block and exited the whole full-suite
runner when a later test replaced process calls. It now stops with the work it watches, watches
only an owner that started the process, and never ends a process on an unanswered check
(`WatchingTheOwnerEndsWithTheWorkTests`, `test_a_replaced_ps_never_ends_the_process`).

The trial's setup notes, for repeating it: the helper needs `task_helper: true` and
`takes_jobs: false` in its machine entry; both computers need sharing turned on for the project's
jobs; the project's own `origin` must be reachable from both; and model processes put
`~/.local/bin` first on their path, so a test that stands in for the AI must be on a path that
already contains it.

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

## Final validation record (Initiative A)

Candidate commit `3b31352` (the commits after it change documentation only), run in a clean worktree on 2026-12-11. Logs:
`~/.orchestrator/validation/3b31352/` (`core.log`, `full.log`, `compileall.log`, `node.log`, and the runner's own output
under `tree/.orchestrator/output/republish/`).

| Command | Ran | Passed | Failed | Skipped | Expected failures | Time |
| --- | --- | --- | --- | --- | --- | --- |
| `python3 -m compileall -q orchestrator tests` | - | exit 0 | - | - | - | 2 s |
| `node --check orchestrator/web/static/app.js` | - | exit 0 | - | - | - | under 1 s |
| `python3 scripts/republish.py --dry-run --core` | 718 | 718 | 0 | 0 | 0 | 337 s |
| `python3 scripts/republish.py --dry-run` | 5,888 | 5,874 | 1 (known, 0 new) | 13 | 0 | 856 s |

The one failure is `test_run_progress.RunStatusRenderingTests.test_live_panel_details_elapsed_waiting_and_terminal_states`,
already listed in `tests/known_failures.txt`. The 13 skips need something opt-in or missing: live free models (5), the Firebase
auth emulator, Firestore update recovery (3), native package managers (`bun`, `poetry`), `shellcheck` and `git-lfs`. The other
commands in `build-test-commands.md` run subsets of the full suite, which this run covers. No test was weakened or removed.


## Final validation record (Initiative B)

Candidate commit `11b5f53` (the commit after it changes documentation only), run in a clean worktree on 2026-12-11, starting
from `37a7eb0`. Logs: `~/.orchestrator/validation/11b5f53/` (`core.log`, `full.log`, `compileall.log`, `node.log`).

| Command | Ran | Passed | Failed | Skipped | Expected failures |
| --- | --- | --- | --- | --- | --- |
| `python3 -m compileall -q orchestrator tests` | - | exit 0 | - | - | - |
| `node --check orchestrator/web/static/app.js` | - | exit 0 | - | - | - |
| `python3 scripts/republish.py --dry-run --core` | 844 | 844 | 0 | 0 | 0 |
| `python3 scripts/republish.py --dry-run` | 6,021 | 6,007 | 1 (known, 0 new) | 13 | 0 |

The one failure is the same known `test_run_progress` test as in Initiative A; the 13 skips are the same opt-in or missing-tool
cases. Core grew from 718 to 844 tests with the new modules. No test was weakened or removed.

Not done: real application trials (a reproducible bug fix and a multi-component feature through live models). They spend live
model quota and create branches in a real application, so they are run only when asked. Until they are, Initiative B is
implementation complete, validation pending.
