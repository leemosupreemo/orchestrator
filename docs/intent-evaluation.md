# Is the app what was meant?

`tests/e2e/intent_eval.py` gives Orchestrator a prompt of one to three sentences, lets it build the app in YOLO with free AI only, uses
the finished app in a browser, and compares it with what the person meant. The [orchestration evaluation](orchestration-evaluation.md)
judges the orchestration with a scripted AI; this one judges what comes out, with real AI.

```bash
python3 -m tests.e2e.intent_eval list                          # the prompts, and what is meant by each
python3 -m tests.e2e.intent_eval check-judge                   # first, once per checking AI: can it tell good apps from broken ones?
python3 -m tests.e2e.intent_eval run --case bill_split         # build one and compare; without --case, all of them
python3 -m tests.e2e.intent_eval run --trials 3 --compare .orchestrator/output/intent-eval/EARLIER/report.json
python3 -m tests.e2e.intent_eval look FOLDER --case bill_split # compare an app that is already built
```

It needs free AI signed in on this computer, and Chrome, Chromium or Edge. Each project is made in a folder of its own in your home
folder and removed afterwards (`--keep` keeps it), with a folder standing in for GitHub. What the AI builds runs on this computer, as a
live preview does. Your own settings for [the checks new apps need](build-test-commands.md#checks-for-apps-created-by-orchestrator)
apply. The report is `report.html`, beside `report.json`, in `.orchestrator/output/intent-eval/`.

Exit code 0: every app is what was meant. 1: one isn't, or got worse than the report compared with. 2: it can't be told.

| Prompt | Level | What makes it hard |
|---|---|---|
| `bill_split` | 1 | One calculation, right to the cent |
| `drink_water` | 1 | Says why, not what |
| `shopping_list` | 2 | "Still there when I come back" covers the ticks too |
| `memory_game` | 3 | Rules nobody spells out |
| `snake_game` | 3 | Canvas rendering, real-time input movement, score, collision, and restart |
| `spending` | 3 | "This month" is a rule, not a label |
| `dog_grooming` | 4 | Two sides that share one truth |

## What was meant, written down first

Each prompt has an `intent.json` in `tests/e2e/intents/`, written before anything is built and never shown to the planner or the builder:

- **understood**: who it is for and what the prompt comes down to, in a paragraph.
- **requirements**: each one `said`, with the words of the prompt it comes from, or `implied`, with the reason anyone asking would
  expect it. `must` is false for what is nice to have, which doesn't decide the verdict.
- **left_open**: what the prompt leaves to the builder. Nothing is checked about it.
- **not_wanted**: what would be a reason to say no, such as having to create an account.
- **journeys**: ways through the app that show whether each requirement holds.

The report keeps the intent's fingerprint. Two runs are compared only where it is the same, so changing what was meant never looks like
Orchestrator getting better or worse.

## What is compared

For each requirement: whether the plan covers it, and whether the app does it. So one that isn't met was either **missed in planning** or
**planned, but not built right**. Reported apart, because they are different problems:

- **claimed but wrong**: Orchestrator called the job verified, and the app isn't what was meant.
- **needed you**: YOLO stopped for a person. `--approve` gives the approvals (never an answer) to see what comes of the plan, and still
  reports each one. Without it, the trial ends there.

## Why the result can be trusted, and how far

The app's design isn't known beforehand, so an AI finds its way through it from an outline of the page, one step at a time. The result
doesn't rest on its word:

- Where a right answer can be written down, the page's own text is checked for it. The AI's opinion isn't used.
- Elsewhere, its "yes" counts only with words quoted from the page that really are there.
- Its "no" counts only when a second visit, from the start, ends the same way.
- Anything else is **unclear**: never a pass, and never held against the app.
- It is told the step, not the requirement, the prompt, the code or who built the app. By default it is another model than the builder.

Models differ a lot at this. `check-judge` gives the checking AI apps whose faults are known (`app/` and the `variants` in
`check.json`): it should pass the good ones and find each fault. It takes about 250 calls. Reports say so when the AI wasn't tested, or
was right less than 90% of the time.

Canvas rendering and motion can be checked deterministically (`canvas_drawn` and `canvas_changes` pixel digests, plus `click_at` and repeated keypresses in `intent_page.py`), and steps marked `"visual": true` attach a live PNG screenshot to vision-capable judges (falling back to text outline for text-only models). Sound and native non-web apps are not judged here. AI doesn't build the same thing twice, so one trial says little: use `--trials 3` or more before calling something better or worse.

The checks themselves are tested without AI, on every pull request: `tests.test_intent_eval` runs them on each good and broken app (including `snake_game`), and `tests.e2e.test_intent_pipeline` goes the whole way from prompt to comparison with a scripted AI across `bill_split`, `snake_game`, `shopping_list`, and `dog_grooming`. On GitHub Actions, `.github/workflows/intent-eval.yml` can also be triggered manually in offline or live mode.

## Adding a prompt

1. Write `tests/e2e/intents/NAME/intent.json`. Decide what is meant before looking at anything an AI built from it.
2. Add a small finished app in `app/`, and `check.json`: a script that uses it (`walk`) and versions with one fault each (`variants`).
   Every requirement that is a `must` needs one that breaks it.
3. Run `python3 -m unittest tests.test_intent_eval`. A check that the good app fails, or that a broken one passes, is a bad check.

## Where the method comes from

- [Vibe Code Bench](https://arxiv.org/abs/2603.04601): whole apps from a description, judged by using them in a browser. Changing the
  model that judges changed the result far more than running the same one again, hence `check-judge`.
- [TestJack](https://arxiv.org/abs/2610.10619): benchmarks pass work that doesn't do what was asked, and fail work for what was never
  asked. Hence tests of the checks, and `said`, `implied` and `left_open` kept apart.
- [What Prompts Don't Say](https://arxiv.org/abs/2505.13360): what a prompt leaves out is guessed right only some of the time, and
  less reliably. Hence the count of implied requirements next to the ones that were said.
- [Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents): judge the outcome, not
  the way there, over several trials.

## Production completion checks

The benchmark above runs separately. It can test a finished app against hidden expectations with a browser and a separate judge. Production reviews reuse the existing reviewer and UX capture steps. They do not launch a second build, run the benchmark, require a paid model or guarantee a different model family.

For job reviews with a unified diff, each section must cite a file in that section and explain how the change serves the effective request. UI sections with design context also assess the design choice. The job's review_outcome stores completion_checks and an intent_fingerprint alongside the existing commit, tree and criteria bindings. The review report includes the evidence. A changed intent invalidates a bound review. Existing historical reviews lack this additional binding.

A supported failure requests changes through the existing correction limits. An absent, duplicate or unrelated citation leaves verification incomplete. These checks cannot override a failed build, required test, quality gate or unmet acceptance criterion. An interface change needs a design.consistency assessment citing a current screenshot. Automatic previews and detected devices can supply the capture. A missing capture or disabled review leaves verification incomplete. Integrated reviews use the parts' visual reviews and assess the combined diff without reusing a part's image as proof of a different revision.

Run the targeted regression tests with this command.

```sh
python3 -m unittest tests.test_completion_review tests.test_outcome_review_fixes tests.test_ux_review tests.e2e.test_pipeline_offline.OfflinePipelineTests
```

## Establish an 18-build baseline

Use six prompts with three independent projects per prompt. Check two different free models first so a builder can be evaluated by a different model. Replace MODEL_A and MODEL_B with ready free model IDs.

```sh
python3 -m tests.e2e.intent_eval check-judge --judge MODEL_A
python3 -m tests.e2e.intent_eval check-judge --judge MODEL_B
python3 -m tests.e2e.intent_eval run --baseline --trials 3
```

Baseline mode requires a free judge with at least 90% agreement on known examples and a different model ID from the builder. Different IDs can share a model family. Leave automatic approval off to measure where YOLO asks for help. The runner stops on a judge error and preserves completed trials. Check that all 18 trials exist before using the report as a full baseline. A model listed as ready may still hit a provider quota.

The HTML and JSON reports include totals and denominators. False completions are verified builds that fail the independent browser assessment divided by verified builds with a decisive independent assessment. A zero denominator means no data. Read that figure alongside the independently decided share and hands-free success across all recorded trials. Required explicit and implied requirements are counted separately across independent visits. Unclear requirements earn no credit. Build time averages completed builds before judging. Corrections use the job's recorded correction counter. For the next release, repeat the same settings and add `--compare EARLIER/report.json`.

### Comparing builders

The report groups decisive, independently judged browser visits by the actual builder route. Each row includes sample and case counts, intent matches, verified builds, false completions and median build minutes. Two routes to the same named model, such as Nemotron Lightning on Zen and OpenRouter, cannot check each other in baseline mode.

A baseline run refreshes provider discovery if the cache is missing or at least a day old. Isolated projects receive a copy of the provider listing. A finished baseline covering all prompts with no judge warnings saves aggregate results to `builder-benchmark.json` in the user's Orchestrator state folder. It stores no prompts, screenshots or credentials. Running a single case or the scripted suite does not replace it.

Automatic builder selection uses these results to break close ties after at least five independent results spanning two or more cases for the same route. Intent matches help and false completions count against the builder. A fast incorrect result earns no speed bonus. The existing project task history continues to track first-pass success and AI time. Eligibility, permissions, cost restrictions and user-selected models still apply. Delete the aggregate file to clear the benchmark preference.

### Evidence during a normal job

When required checks provide structured reports, a behavioral MET verdict must include one exact citation such as `[passed: cart.spec.js.save cart]`. The check compares the name with tests reported as passing and looks for matching terms in the requirement. This guards against invented results. A human still needs to evaluate whether a test makes meaningful assertions. A temporary Git index records the tested tree before running the checks. The reviewer compares this tree with the committed revision and checks the verification settings. A combined review uses the original verification plan and the evidence owner for the combined build. Jobs without mandatory structured reports retain their existing evidence rules.

### Recurring evaluation

On a computer with a calibrated judge, schedule the following command in the repository using the owner's scheduler. Run only one copy at a time.

```bash
python3 -m tests.e2e.intent_eval run --weekly --trials 3
```

The command skips a fresh aggregate for seven days. Once due, it runs the full baseline. An incomplete baseline leaves the previous aggregate in place. Scheduling is opt-in because 18 builds can use substantial quota. The builder time bonus is capped at 0.05 points, scaled by the fraction of intent matches and reduced as the median duration of matching builds grows. Older records without this duration receive no speed bonus. Local resource checks remain independent.
