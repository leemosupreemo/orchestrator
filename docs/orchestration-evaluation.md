# Evaluating changes to the orchestration

`tests/e2e/orchestration_eval.py` runs a fixed set of jobs and compares them with a saved baseline, so a change to prompts, routing,
checks or recovery can be judged by what it does to the result.

```bash
python3 -m tests.e2e.orchestration_eval                      # every scenario, about two and a half minutes
python3 -m tests.e2e.orchestration_eval --scenario bug_fix   # one, repeat for several
python3 -m tests.e2e.orchestration_eval --output report.json
python3 -m tests.e2e.orchestration_eval --save-baseline      # then commit tests/e2e/orchestration_baseline.json
```

It exits 1 when a measure got worse in any scenario and lists which. Save a new baseline only with the change that explains it.

| Scenario | What it stands for | Should end |
|---|---|---|
| `bug_fix` | A small fix with a regression test | Verified |
| `feature` | A one-task feature | Verified |
| `ui_change` | A change to a web page | Verified |
| `multi_task` | Two dependent tasks | Verified |
| `model_fallback` | The first model chosen is no longer offered | Verified by another |
| `missing_reference` | The plan needs a folder only the person has | Stopped, before anything is built |
| `recovery` | The planner answers in prose, and a builder stops early | Verified without a person |
| `corrected` | Each task passes, the whole doesn't, and the fix is right | Verified after one correction |
| `failed_verification` | The same, and the fix is wrong | Not verified |

Measured for each: whether it ended as it should, verified, verified without a correction, interventions (the person's answers and
approvals, and a stop), corrections, files changed that the work didn't need, model calls, avoidable attempts, and tokens (estimated
from what was sent and received; 5% either way is ignored). Time is reported, never judged, because it depends on the computer.

## What it shows, and what it doesn't

Each job is real: planner, worker, checks, review and verification run as they do for a person, in a throwaway repository, through the
[command line](automation.md). The AI is scripted and always answers the same way, so a difference comes from the orchestration. It
therefore says nothing about how good a real model's plans or code are; **Activity → How jobs are running** shows that for your own
jobs, from the same records. Nothing here runs with an ordinary job. The engineering quality gate has its own
[benchmark](engineering-quality-benchmark.md).

To add a scenario, add an entry to `SCENARIOS`, its behaviour to `tests/e2e/fake_opencode.py`, and save the baseline.
