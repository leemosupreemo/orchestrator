# Evaluating changes to the orchestration

`tests/e2e/orchestration_eval.py` runs a fixed set of jobs and compares them with a saved baseline, so a change to prompts, routing,
checks or recovery can be judged by what it does to the result.

```bash
python3 -m tests.e2e.orchestration_eval                      # every scenario, about three minutes
python3 -m tests.e2e.orchestration_eval --scenario bug_fix   # one, repeat for several
python3 -m tests.e2e.orchestration_eval --output report.json
python3 -m tests.e2e.orchestration_eval --save-baseline      # then commit tests/e2e/orchestration_baseline.json
```

It exits 1 when a scenario didn't end as it should, whatever the baseline says, or when a measure got worse, and lists which. A job that
should stop has to stop for the reason in the table; one that crashed on the way fails. It exits 2 when the baseline is damaged, incomplete or
holds a wrong ending. Save a new baseline only with the change that explains it; a run with a wrong ending is refused.

| Scenario | What it stands for | Should end |
|---|---|---|
| `bug_fix` | A small fix with a regression test | Verified |
| `feature` | A one-task feature | Verified |
| `ui_change` | A change to a web page | Verified |
| `multi_task` | Two dependent tasks | Verified |
| `model_fallback` | The first model chosen is no longer offered | Verified by another |
| `missing_reference` | The plan needs a folder only the person has | Stopped before anything is built, naming the folder |
| `recovery` | The planner answers in prose, and a builder stops early | Verified without a person |
| `corrected` | Each task passes, the whole doesn't, and the fix is right | Verified after one correction |
| `failed_verification` | The same, and the fix is wrong | Stopped: the tasks fail together |
| `other_model_can` | The first model asked to build can't use tools | Verified by another |
| `unlicensed_build` | The build needs a license this computer lacks | Stopped for the license, with no fix attempt |
| `missing_capability` | No allowed model can use tools | Stopped, saying no model can do the step |

Measured for each: whether it ended as it should, verified, verified without a correction, interventions (the person's answers and
approvals, and a stop), corrections, files changed that the work didn't need, model calls, avoidable attempts, and tokens (estimated
from what was sent and received; 5% either way is ignored). Time is reported, never judged, because it depends on the computer.

## What it shows, and what it doesn't

Each job is real: planner, worker, checks, review and verification run as they do for a person, in a throwaway repository, through the
[command line](automation.md). The AI is scripted and always answers the same way, so a difference comes from the orchestration. It
therefore says nothing about how good a real model's plans or code are; **Activity → How jobs are running** shows that for your own
jobs, from the same records. Nothing here runs with an ordinary job. The engineering quality gate has its own
[benchmark](engineering-quality-benchmark.md).

To add a scenario, add an entry to `SCENARIOS` (with `stops`, the reason, if it should stop), its behaviour to `tests/e2e/fake_opencode.py`, and save the baseline.
