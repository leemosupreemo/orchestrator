# One next step: job clarity and recovery

Status: built. Written 2026-12-14 from a real failure (a job that looped on "Verify" → "All parts set aside").

## Problem

A partially complete job shows run mechanics (ownership events, model errors, scheduler messages) instead of saying what is left
and what to do. The guiding rule: people manage their product and its requirements; Orchestrator manages runs, models, retries and
checks.

## Already fixed (not part of this plan)

- A job whose dropped follow-ups held none of its requirements is a single job again.
- A check across parts is neither offered nor started when it has nothing to check.
- A colour-coded provider error is read correctly, so a usage limit waits and resumes by itself.
- Job status no longer pastes raw model output; an old run's page no longer repeats the job's error.

## Where things stand

At least seven places each decide what to offer, so one job can show different buttons:

| Decides | Used by |
| --- | --- |
| `job_state` (`web/server.py` `_job_state_core`) → `state.next` | job header, Home, run page (`runRecovery`) |
| `verification_status.summarize().action` | Verification card |
| `recovery_policy.build_recovery_policy().primary_action` | "Needs attention" card |
| `partsSectionHtml` (`web/static/app.js`) | Parts card |
| the `fvBtn` block in `pages.job` (`web/static/app.js`), a copy of the Parts card's rule | final verification on the job page |
| `run_result.py` → `result["next"]` | a finished run's result |
| `blocker_fix.diagnose` | `job_state`, when the AI stopped on a blocker |

The More menu and `job_runs.stale_recovery` also apply rules of their own.

`recovery_policy` was meant to be the single one, but it only feeds one card. Further gaps:

- 7 of its 8 actions have no handler (`locate_sources`, `connect_account`, `resume_on_computer`, `provide_evidence`,
  `review_decision`, `review_scope_change`, `recover`). Six can appear and only fail; `resume_on_computer` never appears, because
  the server never passes the policy its list of computers.
- It calls `verification_status.summarize` without `find`, so it judges a job of parts as a single job.
- It classifies blockers by words in their text ("missing" means source files, "auth" means an account).
- Requirement status is counted two ways: `acceptance.canonical_completion_state` (single jobs) and `job_parts.fulfilment` (jobs
  of parts). `outcome_verification` is a list in the first and a record in the second.
- `job_reconcile.reconcile` repairs stale state only when the worker starts, not when the page finds nothing to offer.

## Steps

Each step ships on its own and leaves the app consistent.

### 1. No button that does nothing

- Built (`recovery_policy.py`, `tests/test_recovery_actions.py`), as follows:
  - Sign-in → the `ai_connect` dialog, with its provider; no button when it isn't known what to sign in to.
  - Missing files, evidence or devices named by the review → `confirm_prerequisite`, which already existed ("Confirm prerequisite",
    or "Check again" when Orchestrator can check it itself).
  - A decision or a reduced scope → `answer`, only while the job has an open question (`architect_recovery.open_question`).
  - Usage limits, git locks, disk space, missing tools and other blockers → what to do in words. They resume by themselves.
  - `locate_sources`, `provide_evidence`, `resume_on_computer`, `review_decision`, `review_scope_change` and `recover` are gone.
- Test: every action the policy can return is a server action or a page dialog.

### 2. Say what is left, per requirement

- Built (`requirement_status.py`, `tests/test_requirement_status.py`): one function returns a row per requirement, for single jobs
  and jobs of parts alike. It shares the completion gate's own rule, so the two can't disagree:

| Status | Meaning |
| --- | --- |
| Verified | Its acceptance check passed on the current code |
| Unverified | Built, not yet proven |
| Failed | A check ran and failed |
| Blocked | Something it needs is unavailable |
| Work remains (`not_implemented`) | It isn't built yet |
| Waived | Set aside on purpose, with a reason |

- A check that never started leaves the requirement Unverified, never Failed.
- Derived when read; no stored data is migrated. Both shapes of `outcome_verification` are accepted.
- Job page: the Verification card has "What remains", grouped by status; failed and blocked requirements are spelled out, the rest
  fold. A job that stopped before anything could be verified is told to finish the work, not offered a check. The last attempt in
  one sentence stays in the job header, and the single button is step 3.
- Only the job's own requirements count. A product goal the job never took on (working textures in the zone, for a job that
  corrects the evidence record) is not shown as unfinished work of that job.

### 3. One decision

- Built (`next_step.py`, `tests/test_next_step.py`), smaller than first proposed: `job_state` already covered the whole life of a
  job and fed Home, the header and the run page, so it stays the decision, and `next_step.decide` settles it against the evidence.
  Merge and Mark complete appear only when the completion gate allows them; a job with everything built is checked, not built again.
- `recovery_policy` and the Verification and Parts cards no longer choose an action. The exceptions act on one item, not the job:
  confirming a prerequisite, waiving a blocked requirement, and saying a part was merged.
- Waiving one requirement keeps the evidence for the others (`oversight.criteria_fingerprint` leaves waivers out).
- Home judges by the job's record alone; the job page also looks at the branch and the project's checks, so it can be stricter.
- The table is the order the two together give, with one difference: "None of these" is not logged.
- It covers the whole life of a job, so the table includes the planning and finishing states `job_state` handles today.
- Home works this out for every job, so it must not run git or read logs per row. Measured on 23 jobs: 1,802 ms before, 1,827 after.
- First matching row wins:

| Condition | What the person gets |
| --- | --- |
| A run is going | View the run |
| The job is on another computer | Open it there |
| A decision or question is open | Answer it |
| A plan or design waits for approval | Approve it |
| A usage limit or other self-clearing blocker | Nothing to press; when it resumes |
| A missing file, account or device | Exactly what to provide |
| Requirements remain that no task or part can deliver | Fix the plan |
| Implementation remains | Resume |
| A check is available and can make progress | Run that check, naming the requirements |
| Everything is evidenced | Merge or complete, as now |
| None of these | Say the state is unclear, show the details, and log it |

- Before switching over, compare old and new answers. This project has only two open jobs, so build a fixture for every state
  `job_state` can return as well.

### 4. Repair before asking

- Built (`job_repair.py`, `tests/test_job_repair.py`). The notifier loop claims a repair on the job file, then starts the run, which
  takes the job's lease like any other. Opening a page never changes a job.

| Cause | Repair |
| --- | --- |
| The run was cut off (computer restarted, process killed) | Picked up where it stopped, once; again only after more tasks were finished |
| Tasks wait on each other, or on one that isn't there | One corrective re-plan within `correction_budget`, requirements unchanged |
| A blocker that has cleared | Resumed, at most once an hour (`resume_cleared_jobs`, already there) |
| Tasks finished in an earlier run | Recognised when a run starts (`job_reconcile`, already there) |

- A run gives its lease up however it ends, unless it is cut off. So a lease left by a dead process on this computer, silent for 2
  minutes to 24 hours, is the evidence. A stopped, moved, older or unexplained job waits for the person.
- What was done is kept on the job (`repairs`) and shared with the other computer, so neither tries it twice.
- The job page offers Fix plan for a plan that can't be scheduled. It offered Resume, which stopped at the same place.
- Not built: asking which computer should have a job that both marked "moved to the other". The hand-off fix prevents that state, and
  one computer can't see it alone. A cut-off fix attempt ("debugging") also still waits for Run fix.

## Done when

| Requirement | Step |
| --- | --- |
| Every partially complete job says exactly what remains | 2 |
| Every verification button names what it will check | 2, 3 |
| A check that never ran is not shown as failed | 2 |
| No run starts when there is no eligible work | 3, 4 |
| An old run offers no stale action | 3 |
| Model failures are told apart from requirement failures | 2 |
| Recoverable planning and scheduling problems fix themselves | 4 |
| One clear primary action | 1, 3 |
| Raw errors are hidden by default | 2 |
| Completion is judged against the job's own scope | 2 |
| Regression test for the reported failure | done |

## Decided for step 3

- The separate buttons on the Verification, Parts and "Needs attention" cards are gone; the header has the one main button.
- A blocked requirement offers "Waive, with a reason" beside what to provide, for single jobs too.
