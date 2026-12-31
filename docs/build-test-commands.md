# Build And Test Commands

Canonical validation commands for this project.

## Validation levels

Choose tests based on the behavior changed; the levels are cumulative in scope,
not a claim about execution time. A command is not evidence that it passed.

- **Fast — every change:** run the relevant focused commands below, including
  unit, contract, integration and regression tests for the affected paths. For
  example, use the intent-preservation command for changes to replanning. There
  is no single fixed Fast suite that can cover every kind of change.
- **Core — workflow changes and release candidates:** run the relevant Fast
  tests and the offline critical-workflow suite below. It exercises existing
  state, execution and recovery paths, including scripted model behavior. It
  does not substitute for focused tests of the changed behavior.
- **Full — before releases:** run the relevant Fast and Core tests, package
  validation, the complete deterministic test suite, and applicable UI and
  platform checks below. Live model and physical fleet trials are separate and
  should be run when warranted; they are not required for the offline suite.

```bash
python3 scripts/republish.py --dry-run --core
```

Core includes the Initiative B modules that protect mandatory verification and completion: `tests.test_verification_setup`,
`tests.test_optional_skips`, `tests.test_requirement_mapping`, `tests.test_verification_status`,
`tests.test_verification_status_ui`, `tests.test_library_retrieval`, `tests.test_completion_refusals` and
`tests.e2e.test_verification_workflow` (recovery through a real throwaway project: unavailable environments, changed
requirements, a bug fix whose regression is kept, and the library's rules reaching the planner).

Report unrelated pre-existing failures separately. New failures, broken
invariants, and missing mandatory verification block completion or release as
appropriate. Core uses the hosting gate's known-failure baseline and cannot deploy;
its module list is maintained in `orchestrator/republish_gate.py`. The hosting
republish gate and its known-failure policy remain
described below. See [workflow reliability testing](workflow-reliability-testing.md)
for the invariant and scenario map and production failure replay practice.

Core reports passed, failed, skipped and expected-failure counts. A skipped or
expected-failing Core test blocks validation unless explicitly designated
optional in the gate: the macOS sandbox integration is optional on non-macOS
systems. On macOS a missing sandbox tool, and missing Node.js for the Core UI
tests, are missing mandatory verification. Full deployment checks also block
when a required Core test is skipped or expected to fail; other Full-suite skips
are reported, and the known-failure policy still applies to failures.

### Recording a validation run

Run both gate commands against the final candidate commit, from a clean checkout of
it (a worktree is the simplest; the suites read the working tree for their whole
run, so edits made meanwhile cause false failures):

```bash
python3 scripts/republish.py --dry-run --core   # Core: the modules listed in orchestrator/republish_gate.py
python3 scripts/republish.py --dry-run          # Full deterministic suite and the known-failure baseline
```

Record for each run: the commit SHA, the command, tests passed, failed, skipped
(with the reason for each skip) and expected-failing, the duration, and where the
log is. A failure is either new (it blocks) or listed in `tests/known_failures.txt`
with the reason it exists; it is never added to that file to make a run pass.
Core's module list is the single authority for tests that must always pass and may
not be skipped. It covers ownership and stale updates, the integration of local
and helper results, crash recovery, recovery of finished work, and the checks that
required verification cannot pass unrun; add to it a test that protects such an
invariant, not every test module.

## Package validation

```bash
python3 -m compileall -q orchestrator tests
```

## Test suite

```bash
python3 -m unittest discover -s tests
```

For YOLO review limits, handoff to scheduling, persisted outcomes, grouped history and run details, use Python and Node.js with rsync on PATH. The scheduler tests use rsync to copy between temporary folders. The offline workflows use local fixtures.

The parallel-job fixture needs at least 15 GB free on both the home and temporary volumes. With less space, the scheduler waits for the project folder instead of creating a separate checkout. If the workspace has enough free space, run the following from the repository root to isolate that test on its volume. The subshell keeps your usual home and temporary directories unchanged.

```bash
(
  test_home=$(mktemp -d "$PWD/.parallel-test.XXXXXX") || exit 1
  trap 'rm -rf -- "$test_home"' EXIT
  HOME="$test_home" TMPDIR="$test_home" python3 -m unittest tests.e2e.test_pipeline_offline.ParallelJobTests
)
```

### Free model discovery and routing

Run the offline tests for key validation, free-only routing, model updates, quota recovery and retirement.

```bash
python3 -m unittest tests.test_free_gateways tests.test_free_routes tests.test_opencode_providers tests.test_model_registry tests.test_agent_servers
```

With OpenCode on PATH, run `python3 -m unittest tests.free_gateway_smoke` to send all five custom model IDs through the installed CLI to a loopback server. It uses a temporary home and fake keys. This checks the outbound model, path and authorization header. It cannot establish live account quotas or model quality.

### Execution settings checks

Run these offline tests from the repository root with Python and Node.js. They cover the [execution settings](ai-workflow.md#execution-settings) controls, API permissions, job arguments, model selection and run history.

```bash
python3 -m unittest tests.test_job_yolo_switch tests.test_web_ui.YoloAllTests tests.test_free_only_project tests.test_web_ui.ConfigurationPagesUiTests tests.test_ai_providers tests.test_llm_execution.ProjectExecutionPolicyTests tests.test_run_progress tests.test_run_page_recovery
```

With Chromium installed, also check Home persistence and the stopped-run info panel in the browser.

```bash
python3 -m unittest tests.e2e.test_app_e2e.FullAppBrowserE2ETests.test_03_home_product_header_menu_and_free_yolo_switches_persist_end_to_end tests.test_real_pages.RealPagesTests.test_a_stopped_run_shows_launch_settings_behind_the_info_button
```

### Planning and workflow checks

The following command runs the planning and workflow checks together.

```bash
python3 -m unittest tests.test_architect_recovery tests.test_job_actions tests.test_e2e_workflow tests.test_job_runs tests.test_run_result tests.test_task_request tests.test_job_yolo_switch tests.test_run_progress tests.test_schedule_job tests.e2e.test_pipeline_offline tests.e2e.test_verification_workflow
```

For model outcome recording, fallback and shadow comparisons, Git sync, and the offline job pipeline, run:

```bash
python3 -m unittest tests.test_model_attempts tests.test_model_outcomes tests.test_llm_json_retry tests.test_auth_fallback_order tests.test_job_sync tests.test_plan_correction_ux tests.test_stop_lifecycle tests.test_context_budgeting tests.e2e.test_pipeline_offline
```

For email and Slack Alerts, run the provider, credential and web UI tests. The provider requests are mocked.

```bash
python3 scripts/republish.py --dry-run --only tests.test_email_alerts tests.test_slack_alerts tests.test_web_ui
```

For the engineering quality gate, module boundaries, and the production worker demonstrations, run:

```bash
python3 -m unittest tests.test_code_health tests.test_quality_gate tests.test_boundaries tests.test_architecture tests.test_cruft_check tests.test_scope_check tests.test_task_growth tests.e2e.test_pipeline_offline
```

For supervision, sectioned review, and verification of combined parts, run:

```bash
python3 -m unittest tests.test_task_growth tests.test_worker_run tests.test_corrective_routing tests.test_parts_evidence
```

For technical debt and project health, run:

```bash
python3 -m unittest tests.test_technical_debt tests.test_project_health tests.test_web_ui.HealthEndpointTests tests.test_web_ui.TechnicalDebtCardTests
node --check orchestrator/web/static/app.js
```

For the paired engineering quality benchmark, run:

```bash
python3 -m unittest tests.test_quality_benchmark
python3 -m tests.e2e.quality_benchmark --output /tmp/orchestrator-quality-benchmark.json
```

For full-app browser end-to-end coverage (every registered Web UI page, Configuration section, route alias, desktop/mobile viewports, universal mobile button layout rules, real project creation/planning/run lifecycles, hosted Firebase relay ticket exchange & reconnect), plus documentation and coverage guardrails, run:

```bash
python3 -m unittest tests.e2e.test_app_e2e tests.e2e.test_firebase_relay_e2e tests.test_real_pages tests.test_app_coverage_guardrails
```

See the [benchmark method and results](engineering-quality-benchmark.md).

For Home's job rows (swipe, trackpad and hover archive, archiving in place and Undo), run:

```bash
python3 -m unittest tests.test_home_swipe
```

For [job-file persistence](job-recovery.md#local-job-file-updates), run the regression tests for concurrent saves,
archive and restore, chat, and imports:

```bash
python3 scripts/republish.py --dry-run --only tests.test_corrective_routing tests.test_job_parts tests.test_job_chat
python3 -m unittest tests.test_experience_loop_lessons tests.test_model_stats tests.test_execution_measures tests.test_job_sync tests.test_adaptive_planning tests.test_worker_run tests.test_rabbit_hole tests.test_corrective_routing tests.test_job_ownership tests.test_job_sync tests.test_mcp_status tests.test_planner_scope_gate tests.test_private_files tests.test_web_ui
```

For references (what a person adds to a new or existing job: uploads, project documents, links, text), run:

```bash
python3 -m unittest tests.test_references tests.test_local_references tests.test_required_resources tests.test_dependencies tests.test_resource_recovery tests.test_handoff tests.test_job_context_files tests.test_new_job_form tests.test_reference_previews tests.test_integrations
```

For context prioritization and budgeting, including fallback and correction paths, run:

```bash
python3 -m unittest tests.test_context_budgeting
```

For original intent preservation through planning, approved amendments, correction, delegation and final verification, run:

```bash
python3 -m unittest tests.test_intent_preservation
```

For verification integrity and completion judgment (current evidence, manual and automatic completion paths, optional findings and bounded corrective review), run:

```bash
python3 -m unittest tests.test_evidence_completion_convergence tests.test_worker_run tests.test_corrective_routing
```

For learning from unsuccessful jobs (observations, verified recovery and remedies, lesson identity, synchronization, model routing and execution measures), run:

```bash
python3 -m unittest tests.test_experience_loop_lessons tests.test_job_sync tests.test_model_stats tests.test_execution_measures tests.test_adaptive_planning tests.test_worker_run tests.test_rabbit_hole tests.test_corrective_routing
```

See the [nine reliability safeguards](ai-workflow.md#ai-reliability-and-quality-safeguards) and [test matrix](test-matrix.md) for the behavior each focused suite is intended to validate. A documented command is not a recorded passing test result.

For project instructions, workflows, the command line for other programs, and learning from verified jobs, run:

```bash
python3 -m unittest tests.test_project_instructions tests.test_workflows tests.test_automation tests.test_project_learning tests.test_guidance_api tests.test_orchestration_eval
```

After a change to `job_scope.py` or `permissions.py`, also run the boundary's tests on Linux, in a container that has git and bubblewrap and
isn't running as root (`docker run --security-opt seccomp=unconfined …`, which lets bubblewrap work inside it):

```bash
python3 -m unittest tests.test_permissions tests.test_job_scope tests.test_agent_servers
```

To judge a change to prompts, routing, checks or recovery, run the [evaluation](orchestration-evaluation.md).

To see whether a short prompt becomes the app that was meant, with real free AI, run the [intent evaluation](intent-evaluation.md). Its
own checks need no AI:

```bash
python3 -m unittest tests.test_intent_eval tests.e2e.test_intent_pipeline
```

For grounded discovery (current tool observations, stale-evidence invalidation, caller and reuse checks, proportional scans), run:

```bash
python3 -m unittest tests.test_context_grounding
```

For rabbit-hole detection and recovery (progress-aware loop detection, edit/revert and churn detection through a real model stream, provider failures kept apart, start-revision scope checks, the single change of approach and its bounded stop), run:

```bash
python3 -m unittest tests.test_rabbit_hole tests.test_worker_run tests.test_corrective_routing tests.test_evidence_completion_convergence
```

For contextual UX evaluation (surrounding interface in the builder, reviewer and UX prompts, states in the capture inventory, before and after captures tied to revisions, evidence-checked corrective findings), run:

```bash
python3 -m unittest tests.test_ux_review tests.test_design_system tests.test_ux_review_ui tests.test_builder_check
```

For the architecture step and design systems (how one is matched, chosen, recorded, and given to the planner, builder and reviewer), run:

```bash
python3 -m unittest tests.test_architecture tests.test_design_catalog tests.test_design_system
```

For how the Web UI looks and works in a real browser (needs Chrome, Chromium or Edge): every state of a job, then whole pages, dialogs and choosing an
architecture option on a phone, run:

```bash
python3 -m unittest tests.test_ui_gallery tests.test_real_pages tests.test_design_consistency
```

For simplicity-first planning and implementation (the shared policy in planner, builder, debug and architect prompts, plan-review evidence, replacement versus parallel-helper findings, and the materiality of complexity findings), run:

```bash
python3 -m unittest tests.test_reuse_brief tests.test_cruft_check tests.test_quality_gate tests.test_adaptive_planning tests.test_evidence_completion_convergence
```

For decision risk rules, planning gates, and the job page's Plan notes, run the focused planning suite:

```bash
python3 -m unittest tests.test_adaptive_planning tests.test_job_parts
```

For local observation, assisted verification, Git candidate handoff, placement, and helper recovery, run:

```bash
python3 -m unittest tests.test_verification tests.test_verification_candidate tests.test_verification_placement tests.test_verification_attempts tests.test_verification_worker tests.test_verification_coordinator tests.test_test_commands
```

The suite uses throwaway Git clones, a local worker subprocess, and mocked SSH transport. It covers overlapping checks, helper loss and local fallback, and rejection of stale or missing evidence. The live Pro-to-Air trial and what it fixed are in the [implementation plan](superpowers/plans/2026-11-21-two-mac-verification.md).

For compute placement (the [design](superpowers/specs/2026-11-29-compute-placement-design.md)): the inventory and usage pools, workspace readiness, step timings, task profiles, Speed vs AI usage, admission and roles, explain-mode placement and the fleet, leases over SSH, kept copies, remote tasks, AI calls at once, final-verification evidence, overlaps across computers, the Computers page, the heartbeat fields end to end through the real control plane, learning from history (model track records, calibration), the Analytics card and the settings, run:

```bash
python3 -m unittest tests.test_inventory tests.test_usage_pools tests.test_workspace_readiness tests.test_step_timings tests.test_task_profile tests.test_compute_strategy tests.test_admission tests.test_placement tests.test_fleet tests.test_remote_leases tests.test_workspaces tests.test_remote_tasks tests.test_ai_slots tests.test_verified_evidence tests.test_job_overlap tests.test_computer_offer tests.test_placement_heartbeat tests.test_verification_placement tests.test_model_stats tests.test_calibration tests.test_placement_report tests.test_placement_settings tests.test_private_files
```

Remote tasks and leases are tested against real throwaway Git repositories with the helper's worker as a real subprocess (a stand-in replaces the AI, `ORCHESTRATOR_REMOTE_TASK_COMMAND`); only SSH itself is replaced.

## End-to-end tests (a whole project, start to finish)

`tests/e2e/` builds a throwaway project (git repo with a local remote, passing tests, the product documents, orchestrator config) and drives the real scripts through plan, architect check, approval, build, test, commit, push, draft pull request and review. `gh` is replaced by `tests/e2e/fake_gh.py`, so nothing reaches GitHub.

- **Offline** (`tests/e2e/test_pipeline_offline.py`, part of the normal suite, about 5 s): a scripted `opencode` CLI (`tests/e2e/fake_opencode.py`) stands in for the model. It records every prompt, so the tests can check what each role was told, and it misbehaves on purpose (prose instead of JSON, concerns on the first verification).
- **By tapping, in a browser** (`tests/e2e/test_browser_journeys.py`, part of the normal suite, about 2 minutes, needs Chrome): a phone-sized page on the real server, with the scripted model. Five whole jobs: planned, approved, built and completed; a question answered; failing tests and **Run fix**; a usage limit that lifts, after which the job comes back by itself; and a branch merged. They only type, tap what can really be tapped and read the page, and a page error or a program's own words on it fail the test. When one fails it says what the page said and where its picture is. Add a journey here when something goes wrong between a page and a run.
- **Fresh install, through the web app** (`tests/e2e/test_fresh_install.py`, part of the normal suite, about 20 s): a computer that has never run Orchestrator, from first open to its first jobs finished. It starts the web server the way the Mac app does (no project yet) in an empty home folder, sets up existing code with the payload the setup page sends, connects OpenCode afterwards (the order the setup page asks for), then creates, runs and merges a feature job and a quick job from the New job form's payload. Every other AI tool is a stub that looks installed but signed out and records any call: the test fails if a job uses a tool that isn't ready, reaches a real model, or a step waits for input nobody in the web app can give.
- **Live, free models only** (`tests/e2e/test_live_free_models.py`, about 10 minutes, skipped unless asked for):

  ```bash
  ORCHESTRATOR_E2E_LIVE=1 python3 -m unittest tests.e2e.test_live_free_models -v
  ```

  Needs the `opencode` CLI signed in. `ORCHESTRATOR_E2E_MODEL` picks another free model; `ORCHESTRATOR_E2E_KEEP=1` keeps the project folder for inspection. The test fails if any model other than the one allowed is called.

## Republishing the hosted web app

The hosted app (Firebase Hosting) serves `orchestrator/web/static` exactly as it is on disk, separate from the local service.
Republish it with the gate, never with a bare `firebase deploy --only hosting`:

```bash
python3 scripts/republish.py --dry-run                  # the checks only
python3 scripts/republish.py                            # checks, then deploys hosting
python3 scripts/republish.py --verify isBackgroundRun   # ...then confirms the live app.js contains this text
```

The script deploys to the default project declared in this checkout’s `.firebaserc`. The target is passed explicitly, and `firebase.json` pins `hosting.site` to the same project so even a bare `firebase deploy` cannot target another project's site.

Each deploy also sends a new `version.txt`. A page that is already open compares it with the one it was loaded with (`page-version.js`) and
loads itself again when it has been left alone and nothing is typed or open in it. The local service answers the same address with the commit it started with.

It refuses to deploy when:

- `.firebaserc` has no valid default project, or `firebase.json` is missing/mismatched `hosting.site`.
- `orchestrator/web/static` has uncommitted changes (they would be uploaded though no branch has them, including another
  session's unfinished edits). `--allow-dirty` deploys them on purpose.
- the whole suite (`python3 -m unittest discover -s tests`, several minutes) has a failure that is not listed in
  `tests/known_failures.txt`, or did not run properly (no tests, or a crash). The full output of each run is kept under
  `.orchestrator/output/republish/`.

`tests/known_failures.txt` lists failures that already exist, one test id and a reason per line, so existing debt does not block
every deploy while any new failure does. The script reports listed tests that pass again: delete their lines. Add a line only for a
failure that is understood and acceptable, with the reason. `--only tests.test_web_ui ...` runs just those modules for a
quick check, and `--skip-tests` skips the suite (it says so) for when the suite itself is what you are fixing. Exit codes: 0
deployed or checks passed, 1 blocked, 2 the deploy or the verification failed. This deploys hosting only; the control
plane's functions and rules are deployed as described in `control-plane.md`.

## Authentication integration

```bash
ORCHESTRATOR_E2E_AUTH_EMULATOR=1 python3 -m unittest tests.e2e.test_auth_emulator -v
```

Uses the frontend's pinned Firebase SDK and a temporary loopback Auth emulator with a demo project. Verifies reset request, issued code, password change, sign-in and single-use enforcement. Requires Node, npm and Firebase CLI; downloads the SDK to a temporary directory. Never sends real email or changes production users. Physical-device provider sign-in and real inbox delivery need separate live verification.

## Native package manager integration

```bash
ORCHESTRATOR_E2E_NATIVE_PACKAGES=1 python3 -m unittest tests.e2e.test_native_package_updates -v
```

Downloads Bun and provisions Poetry into temporary tool directories. Exercises selected-package updates and configured checks in throwaway workspace/Python projects, verifies unrelated dependencies and manifests stay unchanged, and compares host/external environments. Requires network access; normal discovery skips these tests.

## Orchestrator config check

```bash
orchestrator check-config
```

## macOS app

```bash
swift test --package-path desktop/macos
python3 packaging/macos/build.py --arch arm64 --output dist/macos --build-number 1 --development
python3 packaging/macos/smoke.py --bundle dist/macos/arm64/Orchestrator.app --state-dir "$(mktemp -d)" --control-dir "$(mktemp -d)"
```

Building, development images and releases are covered in `docs/macos-desktop.md`.

## Coverage measurement module

The coverage runner's unit tests must cover 100% of its lines and branches.
This focused gate does not represent whole-project coverage; run the full suite above as well.

```bash
python3 -m coverage run --branch --source=orchestrator.coverage --data-file=.orchestrator/state/coverage-unit -m unittest discover -s tests -p 'test_coverage*.py'
python3 -m coverage report --data-file=.orchestrator/state/coverage-unit --fail-under=100
```

The commands require coverage.py (`python3 -m pip install coverage`).

### Local model catalog and recommendations

Run from the repository root with Node available for the dialog test.

```sh
PYTHONPATH=tests python3 -m unittest test_model_fit test_web_ui.LocalModelCatalogTests test_ollama_models test_ollama_context test_model_registry test_design_consistency test_web_ui.ConfigurationPagesUiTests test_docs_gaps test_project_docs
```

The HTTP tests use the real local UI server with simulated Ollama responses and memory readings. They cover task and context filters, installed versus downloadable picks, invalid inputs, an unreachable service and remote hosts. Keep the [catalog table](ai-workflow.md#local-catalog-reference) synchronized with tags, memory thresholds, fallback sizes and published scores. The Node test checks generated dialog markup. Before release, also check the dialog on a Mac with Ollama running, switch tasks and context sizes, and confirm no download or job assignment occurs until explicitly requested.

### Pull request guardrails

From the repository root, use Python 3.13 and Node 22 with a fetched base revision.

```sh
python3 -m pip install ruff==0.11.12
npm ci --ignore-scripts --prefix scripts/quality
python3 scripts/quality/check.py "$(git merge-base HEAD origin/web-ui)"
PYTHONPATH=tests python3 -m unittest test_lint_guardrails test_quality_gate test_builder_check test_code_health test_mcp_status test_verification_status
scripts/quality/node_modules/.bin/playwright install chromium --only-shell
node scripts/quality/browser.mjs
```

Stage new files before comparing. The CI job compares the checked-out revision against the PR base or previous push. Ruff checks undefined names, redefinitions, unused imports and syntax. ESLint checks browser scripts and modules. Pyright checks changed Python files. All three compare counts by file, tool, rule and message across both snapshots. Moving a line is harmless. Moving a file changes its identity. Tool failures fail the job. Existing diagnostics remain visible as a count. The scope is Python and JS/MJS under orchestrator, scripts and tests. The check uses Python 3.12+ for safe archive extraction.

Playwright exercises the model picker with mock responses at 390 and 1280 pixels in both themes. It checks task and context changes, overflow, stale suggestions and unexpected calls. Use CHROME_BIN to override the installed browser. The separate gallery still checks job and run states. No MCP installation or live credentials are required.

## Checks for apps created by Orchestrator

The web and CLI creation flows commit `quality-defaults.json` and add setup instructions to the new project's AGENTS.md. The first builder should include the applicable development dependencies, tool configuration, a working build command and real tests. Orchestrator does not install system tools or browsers. Checks are selected again at verification so an empty brief can become a working project without another setup screen.

| Detected project | Required check IDs |
| --- | --- |
| JavaScript package or web app | eslint, prettier |
| Browser app with an HTML entry point or recognized frontend files | playwright |
| TypeScript source or config | tsc, plus JavaScript checks |
| Python | ruff, ruff-format, pyright, pytest |
| Xcode | swiftlint, swiftformat, xctest |
| Swift package | swiftlint, swiftformat, swift-test |
| Android app | detekt, ktlint, android-lint, junit |
| Unity | analyzers, editmode |
| Rust | clippy, rustfmt, cargo-test |

Checks use the project root. Nested monorepo packages and unrecognized stacks may need explicit required test_commands. Web tools run from node_modules/.bin. Configure a Playwright web server and smoke test. Set the Xcode test command with the correct scheme and destination. Android needs the Gradle wrapper and lint plugins. Unity needs its editor, test framework and a buildable Assembly-CSharp.csproj for .NET analysis.

Each automatic check appears with an app- prefix. A required check needs passing evidence even in YOLO mode or when a task requests no tests. A missing declared prerequisite blocks verification. A tool that starts and reports an error fails verification. Changing the selected checks invalidates older verification evidence. The worker can clean whitespace in newly changed Python files with Ruff. After an automatic fix, a second automatic fix is eligible only when fewer app checks fail, no new ones fail and the job remains in debugging. Existing pause and retry limits still apply.

### Owner settings

To omit a check for future projects, put the following in ~/.orchestrator/quality-defaults.json (or the directory selected by ORCHESTRATOR_USER_STATE_DIR).

```json
{"disabled": ["playwright"]}
```

The new project gets its own copy. Edit and commit that copy between jobs to override the initial settings. Use an empty list to restore all automatic checks. Use IDs from the table without the app- prefix. Unrecognized settings cause a configuration error. The quality gate flags builder changes to the policy for review. It accepts a project's first ESLint settings without asking when the policy requires ESLint (`app_quality.first_eslint_settings`): one root `eslint.config.js`, `.mjs` or `.cjs`, no earlier settings, at least one rule on, none off, nothing read from another file, and only installed or generated folders ignored.

Imported repositories without this file keep their configured checks and baseline behavior. Test setup suggests additional checks without changing the project. Choose individual required checks on the Tests page or run `orchestrator suggest-tests` and explicitly select the relevant IDs, for example `orchestrator suggest-tests --accept app-playwright`. The general `--accept all` option leaves these blocking checks off. For dynamic stack detection instead, commit the policy file at the project root after preparing the tools. Avoid reusing reserved app- names when moving to a policy file. Automatic checks require a clean result across the configured target, including older code.

### Runtime proof

Automatic Playwright and pytest checks write JUnit XML to `.orchestrator/output/app-playwright.xml` and `.orchestrator/output/app-pytest.xml`. A missing, stale or empty report cannot pass. Configure Playwright to start the application and exercise the actual user flows. Name tests after the behavior they check. For other runners, configure a required per-job check with a `results` path to TRX or JUnit XML. The report must be produced in the project checkout.
