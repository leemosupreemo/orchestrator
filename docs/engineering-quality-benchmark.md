# Engineering quality benchmark

The benchmark compares how Orchestrator handles the same scripted changes with its production quality gate enforced
and with enforcement disabled in a temporary control process. It measures whether a regression reaches a pull request
or reviewer and whether an acceptable change gets held.

## Run it

```bash
python3 -m tests.e2e.quality_benchmark --output /tmp/orchestrator-quality-benchmark.json
```

Repeat `--scenario` to run selected pairs. Omit `--output` to print the report. The JSON includes both tree hashes,
the worker verdict and status, the audit findings, whether a PR opened or a review ran, builder call count, and
elapsed time. Timings include planning and the first execution. They vary by machine and run.

## Observed results

Four regressions reached PR creation and review in the control. All four stopped beforehand with enforcement enabled.
All three acceptable changes reached review in both conditions. Each run used one scripted builder call.

| Scenario | Control | Gate enforced |
| --- | --- | --- |
| Clean change | Reached review | Reached review |
| Existing complexity is unchanged at 21 decision points | Reached review | Reached review |
| Existing complexity drops from 21 to two decision points | Reached review | Reached review |
| New complex function | Reached review | Held before PR and review |
| Forbidden module dependency | Reached review | Held before PR and review |
| Weakened quality configuration | Reached review | Held before PR and review |
| New structured analyzer diagnostic | Reached review | Held before PR and review |

## Method and limits

Each pair runs planning, building, project tests, and job routing through Orchestrator on separate disposable Git
repositories. The model and GitHub commands use local fixtures. Both runs receive the same brief and scripted builder
behavior. The control replaces the worker's runtime quality evaluation only inside the test process. A separate
post-run evaluation checks each result against its baseline, and the harness rejects comparisons if either the
baseline or candidate trees differ. The scenario definitions specify the expected kind of regression in advance.

The benchmark measures gate enforcement on these fixtures. It does not estimate how safeguards change a live model's
first patch, overall defect rates, or how often an architect's advice improves later work. Separate pipeline tests
exercise code-health supervision, review coverage, and combined changes across job parts.
