# Orchestrator User Guide

This guide covers using Orchestrator with supported project stacks. Swift and Xcode support is the most mature; support for additional languages is in beta.

If you are new to Orchestrator, start with [Getting Started](getting-started.md) for the short overview and first-run path.

## Install

Quickest, on a Mac: one command installs what's missing, installs Orchestrator, adds the computer to your account and starts it at login (see [Web UI](#web-ui) for what that gives you):

```bash
curl -fsSL https://swift-orch-web-20260923.web.app/install.sh | sh
```

It needs Python 3.11+, Git, pipx and cloudflared, and installs the ones that are missing (on a Mac through Homebrew). Add `--no-service` to skip the start at login, or `--dry-run` to only print what it would do. The installer runs on macOS.

To install by hand instead, the CLI install is:

```bash
brew install pipx
pipx ensurepath
pipx install "git+https://github.com/leemosupreemo/orchestrator.git@web-ui"
```

Upgrade later with:

```bash
pipx install --force "git+https://github.com/leemosupreemo/orchestrator.git@web-ui"
```

Restart Orchestrator after the update, once its jobs finish. The hosted site currently uses the `web-ui` branch; installing the default branch does not provide the same features.

For local development from this repository:

```bash
cd /path/to/swift_orchestrator
python3 -m pip install -e .
```

Verify the command is available:

```bash
orchestrator --help
```

The package has no Python runtime dependencies outside the standard library. Some workflows require external command-line tools:

- Xcode project build/test: `xcodebuild`, `xcrun`
- GitHub issue and pull request workflow: `gh` (not needed for GitLab, Bitbucket or plain git; see [Code hosts](code-hosts.md))
- Remote workers: `ssh`, `scp`, `rsync`
- AI providers: at least one of `codex`, `antigravity`, `claude`, `opencode`, `ollama`, or matching API key configuration
- Firebase delivery: `firebase` plus a project-local distribution script

Optional Codex-side MCP servers and plugins can improve repo, GitHub, iOS Simulator, Sentry, and browser inspection workflows. See [Recommended MCP Servers, Plugins, and Extensions](recommended-mcp-plugins.md).

## First-Run Wizard

For a new project, prefer the wizard:

```bash
orchestrator wizard
```

The interactive wizard has five stages:

1. **Project:** review detected settings together. Press Enter to accept them, or choose a field number to edit.
2. **AI setup:** keep available models, select models by number, log in to a provider, or enter an API key. At least one model is required.
3. **Optional tools:** select GitHub integration, SSH workers, custom role prompts, or (for Apple projects) Firebase delivery and signing. Enter skips optional setup; existing settings are retained.
4. **Review and apply:** review the proposed settings and actions. Edit project fields or models, cancel without writing project files, or press Enter to save. Project configuration, API keys, prompt copies, and generated files are written only after applying. CLI logins/account switches happen immediately when selected; keychain setup and worker installation run after saving.
5. **Verify and finish:** validate the saved configuration and index the project. Xcode projects can also check build settings; this does not compile the app. Completion appears only after all requested checks pass, with `orchestrator console` as the next step.

Text fields accept ordinary letters and spaces, including `s` and `q`. The prompt labels optional fields and explains whether Enter keeps a default, skips that field, or continues. Use Ctrl-S to **skip the current section** where offered and Ctrl-Q to quit. Yes/no menus also accept S/Q; arrow-key selectors use B to return. Enter keeps the displayed default. Failed checks leave the applied configuration in place and show a command for retrying.

Applying initializes the project if needed and creates missing starter docs and the helper script. `--force` replaces generated configuration and starter docs; the review screen calls this out before applying. Non-interactive runs keep their flag-driven flow without review prompts.

Scriptable example:

```bash
orchestrator wizard \
  --models codex,antigravity \
  --copy-prompt-overrides \
  --ssh-machine mac2=mac2:/Users/me/Documents/MyApp \
  --firebase \
  --distribution-script-path scripts/distribute_ios.sh \
  --firebase-plist-path MyApp/GoogleService-Info.plist \
  --team-id YOUR_TEAM_ID \
  --method ad-hoc \
  --verify \
  --non-interactive
```

After the wizard, review:

```text
AGENTS.md
docs/build-test-commands.md
docs/ai-workflow.md
.orchestrator/project.json
.orchestrator/config/machines.json
.orchestrator/config/settings.json
.orchestrator/prompts/*.md
```

The files in `.orchestrator/prompts/` are project-local role prompt overrides. They are copied only when requested, and they should be checked for project-specific assumptions before jobs are created.

Use `--verify` to run setup/config checks before the wizard exits. Use `--install-workers` when the wizard adds SSH machines and should immediately run package install/check for those workers.

## Project Selection

The easiest path is to run commands from the project root:

```bash
cd /path/to/MyApp
orchestrator wizard
orchestrator console
```

You can also point commands at a project explicitly:

```bash
orchestrator wizard --project /path/to/MyApp
orchestrator check-config --project /path/to/MyApp
orchestrator console --project /path/to/MyApp
```

Initialized projects are remembered in:

```text
~/.orchestrator/projects.json
```

List recent projects:

```bash
orchestrator projects
```

Set the active project:

```bash
orchestrator use MyApp
```

Then commands can run from outside the repo and use the active project when no project is found from the current directory:

```bash
orchestrator console
```

Explicit project selection still wins:

```bash
orchestrator console --project MyApp
```

## Manual Initialization

From the target Swift repository:

```bash
orchestrator init
orchestrator check
orchestrator check-config
```

Or initialize a specific path:

```bash
orchestrator init --root /path/to/MyApp --project-name MyApp
orchestrator init --project /path/to/MyApp --project-name MyApp
```

Optional starter files:

```bash
orchestrator init --with-starter-docs --with-helper-script
```

`init` creates `.orchestrator/` in the target repository. It detects the first `.xcworkspace` or `.xcodeproj`, then asks `xcodebuild -list -json` for schemes and targets when possible.

Generated files:

```text
.orchestrator/
  .gitignore
  project.json
  config/
    machines.json
    settings.json
  jobs/
  logs/
  output/
  state/
```

Commit `.orchestrator/.gitignore`, `.orchestrator/project.json`, and `.orchestrator/config/*.json` if the team should share the same orchestrator setup. The generated `.orchestrator/.gitignore` excludes runtime `jobs/`, `logs/`, `output/`, and `state/` contents by default.

With `--with-starter-docs`, `init` also creates:

```text
AGENTS.md
docs/build-test-commands.md
docs/ai-workflow.md
```

With `--with-helper-script`, `init` creates:

```text
scripts/orchestrator
```

The helper script runs `orchestrator "$@"`, which gives the project a stable repo-local command wrapper.

## Configure Project Behavior

Edit `.orchestrator/project.json` after initialization. Common fields:

```json
{
  "project_name": "MyApp",
  "base_branch": "main",
  "pr_base_branch": "main",
  "branch_prefix": "ai/issue",
  "xcode_project": "MyApp.xcodeproj",
  "xcode_workspace": null,
  "scheme": "MyApp",
  "test_target": "MyAppTests",
  "derived_data_path": "/tmp/myapp_orchestrator_dd",
  "build_command": null,
  "test_command": null,
  "backend_test_command": null,
  "app_bundle_id": null,
  "visual_app_path": null,
  "delivery_provider": null,
  "distribution_script_path": null,
  "firebase_plist_path": null,
  "remote_package_install_path": "~/.orchestrator/package",
  "firebase_distribution": false
}
```

Use `build_command` and `test_command` when a project needs custom build/test commands instead of the generated `xcodebuild` defaults. Projects that aren't built with Xcode get defaults from what's in the folder: an Android Gradle project builds with `./gradlew assembleDebug` and tests with `./gradlew testDebugUnitTest` (`gradle` when there's no wrapper), a plain Java or Kotlin Gradle project with `./gradlew build -x test` and `./gradlew test`, and a `package.json` project with its package manager's `build` and `test` scripts. A web app with an `android/` or `ios/` folder (Capacitor, React Native) counts as a phone app.

Swift Package example:

```json
{
  "xcode_project": null,
  "xcode_workspace": null,
  "scheme": "MyPackage",
  "test_target": "MyPackageTests",
  "build_command": "swift build",
  "test_command": "swift test"
}
```

### When a build or test hangs

The main build and test commands that run for a job are stopped if they don't finish: after **90 minutes** for the build and **60 minutes** for the tests, with everything they started (a Unity or Xcode run has helper processes). The job then says so in plain words: what ran, how long it was allowed, the last output, and the usual causes, such as a test waiting on a server or Docker that isn't running, or a Unity project that is open in the editor. A build that times out is not run a second time to capture its output, and a hang isn't sent to an AI to analyze. Change the limits in `.orchestrator/project.json`, in seconds, where `0` means no limit:

```json
{ "build_timeout": 7200, "test_timeout": 1800 }
```

`check-config` reports a value that isn't a whole number. Tests you start yourself from the Tests page run until you stop them, and extra test commands have their own `timeout` (below).

### More than one test command

`test_command` is the main test run. When a project's tests live in several places (a game's protocol library, its server and its client), add the others as `test_commands`. They run after `test_command` passes, in the order listed:

```json
{
  "test_command": "dotnet test tests/Protocol.Tests -c Release --nologo",
  "test_commands": [
    { "name": "mutation", "command": "python3 tools/check-test-mutations.py", "timeout": 600 },
    { "name": "server", "command": "python3 tools/test-profile-server.py --skip-baseline",
      "tier": "manual", "requires": ["docker", "container:my-server", "path:.local/staging"] }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `name` | Required and unique (letters, digits, `.`, `_`, `-`). Names the log, `test_<name>.log`, in the job's output folder. |
| `command` | Required. Runs in a shell. |
| `cwd` | Folder to run in, inside the project. Default: the project folder. |
| `timeout` | Seconds before the command is stopped, with everything it started. Default: 1800. |
| `retries` | Extra attempts after a failure, 0 to 5. A command that passes on a retry is reported as flaky. Default: 0. |
| `tier` | `per-job` (default) runs with every job. `nightly` and `manual` never run with a job; they are for people and schedules. |
| `requires` | What must be there: `docker` (the daemon answers), `container:<name>` (a running Docker container), `command:<name>` (on PATH), `path:<file or folder>` or `env:<NAME>`. |
| `results` | A TRX or JUnit XML file, or a glob of them inside the project (`TestResults/*.trx`), read for the test counts. Without it, counts come from `dotnet test` output when the command prints it. Point it at a folder the command clears, since every match counts. |
| `new_violations_only` | `true` or `false` (default `false`). When `true`, only violations in files touched by the job block the job; existing diagnostics in untouched files are ignored. |

A command whose `requires` aren't met is **blocked**, not failed: the result says what is missing (for example "Docker isn't running") and the job carries on. A failed or timed-out command fails the job's tests, and its output goes to `test.log` for the fix step. Every command reports; one failure doesn't skip the rest. `test_commands.json` in the job's output folder lists each result.

In the web app, the **Tests** page lists them under **Automated checks**, below your **Main tests**. Each shows when it runs and its latest result, with the command under **Technical details**. **Run** starts one by hand, **Add check** and a check's **⋯** menu change `test_commands` for you, and **Check requirements** appears when something it needs is missing (such as Docker not running). A check whose exact command is already part of your main test command isn't run a second time after a job: it takes the main tests' result. A check marked `required` always runs itself. The **Delivery** page has **Delivery setup** (the gear icon) for the Android and web options below.

**Test coverage by component.** The **Tests** page shows each part of your project (the client app, the server, shared code, tooling). Where your tests have been measured, it shows the percentage of lines they ran. Otherwise it shows how many files a test mentions, such as **1/4 files referenced by tests**: an estimate of where tests exist, not proof that those files are fully tested. Open **Files missing test references** to see the largest ones, each with an **Add tests** button. The **i** beside the title explains both numbers. Components are found from your folders: a Unity or Xcode app is the client, `server/`, `functions/` and `api/` are the server, a `Protocol` or `Shared` library is shared code, `tools/` and `scripts/` are tooling, and another repository cloned inside your project is its own component. To change them, choose **Edit groups**: name each group, say what it is and which folders it covers (separated by commas), clear a name to remove it, or tick the box to go back to automatic groups. Grouping only affects reporting, not your code or how tests run. Two groups can't claim the identical folder, though one may cover a sub-folder of another, and every folder must exist; `check-config` reports the same problems. Behind the dialog it is just `platforms` in `.orchestrator/project.json`, which you can edit by hand:

```json
"platforms": [
  { "name": "Game client", "kind": "client", "paths": ["DaocUnity"] },
  { "name": "Game server", "kind": "server", "paths": ["OpenDAoC-Core"] }
]
```

A file counts as having a test when a test mentions one of its types or its name (a Python import counts, however short the module's name); names that many files share are ignored. This shows where tests exist and where none do, but it isn't line coverage, and nothing is run to work it out.

**Calculate** in the **Coverage** card at the top of the page (or `orchestrator script job_actions.py coverage`) is the one coverage button. It runs your tests under a coverage tool and shows, for each platform, how many lines really ran: `dotnet test` with the `coverlet.collector` package for .NET test projects, `coverage.py` for Python tests, Jest or Vitest (with an lcov report) for JavaScript packages, and Gradle's own coverage report for Android unit tests. Your project's overall figure is still measured the usual way for its language (Swift/Xcode, Go, Rust), and for a Python, JavaScript or Gradle project it is added up from the platform run, so the tests aren't run twice. The figure per platform is the share of lines in the files the tests load, shown beside how many files the platform has, and the biggest gaps become the files with the most lines no test runs. Groups that a **Check** found can't run here are skipped, and other languages aren't measured per platform yet. For Android, the module's build has to write the report: set `enableUnitTestCoverage = true` in the debug build type (or, for a plain JVM module, apply the `jacoco` plugin), and Orchestrator says so when it isn't set. Vitest needs a coverage provider (`npm i -D @vitest/coverage-v8`), nothing is downloaded for you, and tests that run on an emulator or phone aren't measured. A platform no measured test loads says so instead of showing a number. Where both exist, trust the measured one: for example a file can be mentioned by a test and still have most of its lines never run.

**Suites by framework.** The **Suites** section groups your tests by the framework they're written with (xUnit, NUnit, unittest, pytest, Android's JUnit tests, Jest or Vitest, and so on) and folder. Each group says in plain words what the framework is, how many tests and suites it holds, and lists every test by name under **Show the tests**. A test framework is simply the library the tests are written with.

For .NET test projects (xUnit, NUnit, MSTest), Python test folders (unittest, pytest), Gradle modules and JavaScript packages, each group has an **Every job / By hand** switch, and there's one for all of them. An Android module gives two groups: **Android unit tests** (run on your computer through Gradle, as `./gradlew :app:testDebugUnitTest`) and **Android instrumented tests** (they need an emulator or phone, so you'll usually keep them **By hand**). A JavaScript package gives one group that runs its `test` script once (a script that would sit watching for changes is run once instead):

- **Every job:** the group runs after the main tests pass on each job. If it fails, the job is sent back to be fixed.
- **By hand:** it only runs when you press **Run**, or with `orchestrator run-tests`.
- **Not added yet:** the tests exist but nothing runs them as a group yet. Turning it on adds a command to `test_commands` in `project.json`.

**Check.** The number next to a group starts as an estimate ("about 179 tests"), because it is worked out by reading the files, and that misses tests that run once per set of inputs. **Check** (or **Check all**, or `orchestrator script job_actions.py probe`) asks the framework itself: `dotnet test --list-tests` for .NET, `pytest --collect-only` for pytest, and unittest's own loader for unittest. For an Android module it asks Gradle to plan the test task without running it (`--dry-run`), which fails with Gradle's own message when the Android SDK or a JDK is missing, and for a JavaScript package it checks that Node and the installed packages are there. It runs no tests, but it builds .NET projects and imports Python test files, so it only runs when you press it. Gradle and JavaScript groups keep the file scan's count, because those tools don't list tests. The group then shows the exact count in green, with every test listed, and the time it was checked. If the tool can't list the tests, the group says **Needs setup** with the reason the tool gave (for example, a .NET project that needs something prepared first, or a test file that imports a missing module). Such a group can still be set to **By hand**, but **Every job** is disabled for it until a check succeeds, because a group that can't run would fail every job.

Switching a group that is part of your main test command to **By hand** takes just that part out of the command (your flags are kept) and saves it as its own by-hand command. If you turn off the last automatic group, the main command becomes a short message saying no automatic tests are selected, so jobs finish without running tests until you turn one back on. A group that has never been run from here asks you to try it first, because one that always fails would fail every job. Groups for other frameworks (Xcode, Unity, Go, Rust and others) are listed with their tests, and run through your main test command. Tests inside another repository cloned into your project aren't shown.

**Suggested test setup.** When a project is added, Orchestrator looks through it (it never runs anything) for tests it can use: .NET test projects anywhere in the repository (a Unity client with its protocol tests next to it), and scripts in `tools/`, `scripts/` or `ci/` named like tests or checks (`test-*`, `check-*`, `verify-*`). The **Tests** page says how many are available at the foot of **Automated checks**. Choose **Review** to see them all: each has a plain name, when it runs, what it requires, and an **i** that explains it, with the command under **Technical details**. Only your project's own automated tests start ticked. **Add selected checks** saves your choice, and the line goes away once nothing is left to add. You can also use `orchestrator suggest-tests` and `orchestrator suggest-tests --accept all`. `orchestrator check-config` also points at the tests it found when no test command is set.

- Found .NET tests become the main test command, which runs after every job.
- Scripts only ever become **By hand** commands, and any that use Docker get `docker` as a requirement.
- A script that looks like it connects to a server (it names an address and opens a connection, or has "live" in its name) says **Be careful** and why, is not ticked, and is never included in `--accept all`. Make sure it points at a test server before you accept it.
- **Unity batch checks** are found too: static no-argument methods in a Unity project's `Editor` folders that exit the editor themselves (`EditorApplication.Exit`) and are named like a check (`Validate`, `Verify`, `Check`, `RunBatch`, in a class named like a verification). They are suggested as **By hand** commands marked **Be careful**: a Unity batch run takes a while, can change project files, and needs the project closed in the editor, so "accept all" never includes them. Methods that build or import things aren't offered.
- **Code quality checks** are detected from existing project tooling (`ruff.toml` / `[tool.ruff]`, `.flake8`, `pyproject.toml`, `package.json` `lint` script, ESLint, `tsconfig.json`, Biome, `.swiftlint.yml`, `Cargo.toml` Clippy, `go.mod` `go vet`) and offered as **Every job** (`per-job`) commands with `new_violations_only: true` so only newly introduced violations block a job.
- Skipped: Unity's `Assets` folder, build output, and other repositories cloned inside yours.

Run the ones that don't run with a job by hand with `orchestrator run-tests` (the `manual` tier), `orchestrator run-tests --tier nightly`, or by name: `orchestrator run-tests server`. Logs go to `output/manual-tests/<time>/`. The exit code is 0 when everything passed, 1 when something failed or timed out, and 2 when nothing could run (blocked, unknown name, or none configured).

`backend_test_command` is the same thing for a single command, named `backend`. Never point a `test_commands` entry at a live server or a shared database: a job may run it at any time.

Run validation after edits:

```bash
orchestrator check-config
```

## Configure AI Providers

**Speed vs AI usage** (on the AI tools page, under the role models) decides which tasks of a plan may use a cheaper model: **Finish fastest** uses the Builder for every task, **Balanced** (the default) gives small tasks to a free or lower-cost coding model, and **Save AI usage** does the same for medium tasks. Risky work (sign-in, payments, privacy, data formats) and work that needs strong reasoning always uses the Builder, and only models whose tool can edit files are used to build.

The orchestrator can use model provider CLIs or API keys. The setup check looks for common CLIs and environment keys:

```bash
orchestrator check
```

Model definitions are bundled with the installed package. Registry sync is optional and only refreshes those defaults when a remote registry is available.
Live discovery can also query provider APIs from environment keys and can query Antigravity through the signed-in `agy` CLI; no `GEMINI_API_KEY` is required for that Antigravity path.

Practical options:

- Install and authenticate a CLI, such as `codex login`, `claude auth login`, or the equivalent command for your provider.
- If a CLI's OAuth session expires during a run (for example `401 OAuth access token has expired`), the failure card offers an on-the-spot **Sign in to Claude / Codex / Antigravity / Pool** button (whichever tool the job used) and a **Rerun job** button so you can re-authenticate and continue immediately. The sign-in opens as a dialog over the job (not a new job): it shows the full sign-in link to open or copy, and a box to paste the code the browser gives back. No terminal is involved.
- Export API keys in the shell where the console runs, such as `OPENAI_API_KEY`, `GEMINI_API_KEY`, or `ANTHROPIC_API_KEY` (API keys also avoid OAuth expirations, and configuring a second provider gives automatic fallback if one fails).
- Store non-secret project settings in `.orchestrator/config/settings.json`.

Do not commit secrets.

**GitHub Copilot** is off until you turn it on, because it uses your Copilot plan's requests: install its command line, sign in with
`copilot login`, and set `"use_copilot": true` in the project's `.orchestrator/config/settings.json`. It never counts as free AI.

## Configure Workers

Local worker config is generated automatically in `.orchestrator/config/machines.json`.

Example local machine:

```json
{
  "name": "local",
  "enabled": true,
  "execution_mode": "local",
  "ssh_target": null,
  "repo_path": "/Users/me/Documents/MyApp",
  "roles": ["planner", "reviewer", "worker", "build", "test"],
  "models": ["antigravity", "codex", "claude"],
  "priority": 100,
  "max_concurrent_jobs": 1,
  "max_heavy_jobs": 1,
  "supports_xcode": true,
  "supports_simulator": true,
  "supports_backend_tests": false,
  "interactive_reserved": true,
  "tags": ["interactive", "primary"]
}
```

Example SSH worker:

```json
{
  "name": "mac2",
  "enabled": true,
  "execution_mode": "ssh",
  "ssh_target": "mac2",
  "repo_path": "/Users/me/Documents/MyApp",
  "orchestrator_package_path": "~/.orchestrator/package",
  "orchestrator_runtime_dir": ".orchestrator",
  "roles": ["worker", "build", "test"],
  "models": ["codex", "antigravity"],
  "priority": 90,
  "max_concurrent_jobs": 1,
  "max_heavy_jobs": 1,
  "supports_xcode": true,
  "supports_simulator": true,
  "supports_backend_tests": false,
  "interactive_reserved": false,
  "tags": ["remote"]
}
```

Check worker readiness:

```bash
orchestrator worker-check
orchestrator worker-check --machine mac2
```

Install or refresh the package on an SSH worker:

```bash
orchestrator worker-install --machine mac2
```

`worker-install` copies the installed package source to the worker's `orchestrator_package_path` and verifies that the remote machine can import `orchestrator.scripts.worker_run`. Remote dispatch stops before syncing jobs if the package is missing.

## Prompt Instructions

Default role prompts live in the package:

```text
orchestrator/prompts/
```

The prompt files are role-specific rather than model-specific:

```text
planner_bug.md
planner_feature.md
planner_coverage.md
builder_bug.md
builder_feature_task.md
builder_infra.md
debug_agent.md
reviewer.md
verifier.md
build_checker.md
designer.md
```

To customize them per project, run the wizard with `--copy-prompt-overrides` or manually create:

```text
.orchestrator/prompts/
```

Project-local prompt files with matching names take precedence over package defaults, one file at a time: a prompt you haven't customised keeps using the built-in one.

In the Web UI, **Configuration → Instructions for AI helpers** lists the four roles you are most likely to tune. **Customize** opens the built-in instructions as the starting point, so you edit rather than write from nothing; **Reset** goes back to them, and saving the built-in text unchanged doesn't count as a customisation.

| Role | File | What it does |
|---|---|---|
| Architect | `verifier.md` | Reviews each plan before it is built (the "Senior Architect Review" on a job). |
| Planner | `planner_feature.md` | Researches the project and turns a request into tasks with acceptance criteria. |
| Builder | `builder_feature_task.md` | Writes the failing test, then the code, and reports what changed. |
| Reviewer | `reviewer.md` | Reviews the diff against the brief: blockers, medium-risk concerns, minor suggestions, verdict. |

Jobs read the Architect's, Planner's and Builder's replies as JSON, so their instructions must keep asking for those fields (`status` and `comments`; `tasks` and `acceptance_criteria`; `files_changed`, `test_command` and `summary`). Saving instructions that drop them is refused, with the missing fields named. The Reviewer replies in free text and has no such rule. The same instructions apply to every job in the project.

## Project Instructions

Every AI tool that works on a project gets the same instructions, whichever one it is and whichever computer it runs on. Orchestrator
finds them from the files the work touches:

1. **Yours**, on this computer: `~/.orchestrator/instructions.md` (every project) and `~/.orchestrator/instructions/<project>.md`.
2. **The project's**: `AGENTS.md`, `CLAUDE.md` or `GEMINI.md` in its top folder. The same text in two of them is sent once.
3. **A folder's**: the same files in the folders the work touches. The nearest one wins where two disagree.

Only what applies is sent. A long file gives its opening and the sections about the task, and names the ones left out. Instructions
can't change permissions, approved requirements or checks, and a job follows the project's instructions as they were when it started,
so it can't rewrite its own. Yours go with a job to your other computers only through a repository known to be private.

`orchestrator instructions --file src/app.py` (or `--job JOB_ID`) shows exactly what applies and where your own files go. Each run's
exported diagnostics list the files it was given.

## Run The Console

From the Swift project root:

```bash
orchestrator console
```

The console stores runtime data under `.orchestrator/` by default. To run from another directory, set the project root:

```bash
SWIFT_ORCHESTRATOR_PROJECT_ROOT=/path/to/MyApp orchestrator console
```

## Create And Run Jobs

Use the console for normal job creation. For direct script access:

```bash
orchestrator script new_job.py bug
orchestrator script new_job.py feature
orchestrator script schedule_job.py .orchestrator/jobs/JOB.json
```

Generated job files are written under `.orchestrator/jobs/`. Logs and review output are written under `.orchestrator/logs/` and `.orchestrator/output/`.

### Jobs and runs

A **job** is a whole piece of work and its five stages: Plan, Build, Verify, Document and Finalize. A **run** is one go at part of it, started from the app: planning, a build, one fix attempt, a merge. A small job is often a single run from start to finish; a larger one has a run per stage and perhaps several fix attempts.

- **On the job page**, the run working now sits at the top, labelled as this job's run ("Fix attempt 2 · run in progress") with its latest steps. The **Runs** card lists every run of the job, newest first, with what it did, how it ended and how long it took. A job done in one go says so.
- **The job's stages show its runs.** The stage a run is working on says so ("Fix attempt 2 running"), a stage that took several runs shows how many, and the hero says which step the run is on. If a run fails before it can update the job, the job page says so and links to that run's log.
- **On a run's page**, the line under the title says which job it belongs to and where it sits ("Run 3 of 5 of the job …", or "The only run of the job …"), with links to the runs before and after it. Back returns to the job.
- Runs are remembered after they end and after Orchestrator restarts, so a job keeps its full list.

**Jobs, tasks and runs.** A **job** is the outcome you want. A **task** is a step needed to get there. A **run** is one attempt at the work, and can involve one or more tasks. You manage jobs and tasks; Orchestrator decides the runs.

**Where the tasks stand.** A job's Tasks list says how far it is ("2 of 5 complete") and where each task stands: **Not started** (the plan isn't approved yet), **Queued**, **Running**, **Blocked**, **Failed** or **Complete**. What a task waits for is under its title, such as *After task 2* or *Waiting on required resources*. A task that waits is never dropped to make the job look finished: the job stays unfinished until every requirement is met. Open a task for its implementation instructions, what it is done when, the files it touches and the requirements it covers. Its number of runs opens **Job history** with only that task's runs, each with how the task went in it; the list there shows every run again, or another task's.

**Adding a task.** Press **Add task** and say what else needs to be done, in your own words. The AI first checks that the job needs it to be complete:

- **It does:** the job's plan is revised for it. The AI writes the task's instructions, files and completion criteria, and works out again what depends on what, which task covers which requirement and how it is checked. Finished tasks and earlier runs are kept.
- **It looks like separate work:** the plan is left alone and the job page says why. Choose **Create related job**, **Add to this job anyway** or **Dismiss**.
- **The plan couldn't be updated:** nothing is changed and your words are kept, with **Try again**.

Adding a task never starts a run, not even on a YOLO job. A finished job's plan can't be changed: make a related job, or use **Reopen**.

- **A job's `⋯` menu** holds its secondary actions; what to do next is always the button in the status card. It shows only what fits the job's stage: **Revise plan…** (while there is a plan to change), **Review changes…** (ready for review: have one of your AI tools review them), **Save as workflow…** (ready for review or completed), **Create related job…**, **Share & export…**, **Job settings…**, then **Archive** (or **Reopen**) and, last, **Delete job…**. The job's GitHub issue, pull request and tickets are links beside its title. **Download ZIP** fetches the job bundle with authentication whether you're using localhost or the hosted web app.
- **Job settings…** is everything that controls how a job runs, saved together and used from its next step: its feature, the AI models for planning, building and reviewing (**Automatic** is the project's choice), the **Allowed computers** (which of your computers may take the job over or help with it; the one that has it now is always allowed, and with all of them ticked one you add later may too), and **YOLO** and **Free AI only**. The run card's **All job settings…** opens the same dialog. Only an owner can change them, and not while the job is running.
- **Finishing a job always goes through verification.** **Merge & complete** and **Mark complete** are refused while a required outcome is unmet or unverified, from the web app and the console alike. Marking a job complete also closes its GitHub issue. Closing the issue on GitHub yourself doesn't finish the job: it stays where it is until it is verified or put away. A job you archive before it is finished is shown as **Abandoned**, never Completed, and Restore brings it back. In the console, **Close issue** on an unfinished job offers to abandon it, closing the issue as *not planned*. Restoring a job doesn't reopen its issue.

### Workflows

A workflow is a way of working you want to use again: what to do, what to hand back, when it's done, and useful tools. On **New job**,
**Use workflow** adds one to your request. From there it's an ordinary job, with the same plan, approvals and checks.

- **Built in**: code review, architecture review, crash fixes, UI consistency, regression tests and a release check.
- **This project's** are shared with everyone who works on it, along with its jobs. **Yours** stay on your computer.
- **Skills** the project has for an AI tool (`SKILL.md` in `.agents/skills`, `.claude/skills` or `.opencode/skills`) are offered too, and any
  AI can follow them.

Make one with **Use workflow → Manage workflows…**, or from a finished job with **More → Save as workflow…**, which fills in the job's
request, deliverables and checks for you to edit. Editing or deleting a workflow doesn't change the jobs that used it.

### From another program

`orchestrator ask`, `orchestrator job create`, `job status` and `job wait` do this from a script and answer in JSON, without ever taking
silence as approval. See [Running Orchestrator from other programs](https://github.com/leemosupreemo/orchestrator/blob/web-ui/docs/automation.md).

### When the build changes nothing

The Build step only counts as done when the builder changed files. If it finishes without changing any, the job stops as **Nothing was built**: it doesn't go on to test unchanged code or start fix attempts. The timeline marks Build with "No files changed", and **Run the build again** retries it. The usual cause is an AI tool that refused to edit files; the message says so when the builder reported it. Claude, when building or fixing, is allowed to edit files in the project (its other roles stay read-only). A fix attempt that changes nothing stops the same way, and an investigation may change nothing.

## Visual Simulator Checks

Visual checks require an app bundle and bundle identifier. Configure:

```json
{
  "app_bundle_id": "com.example.MyApp",
  "visual_app_path": "/absolute/path/to/MyApp.app"
}
```

If `visual_app_path` is omitted, the visual check flow searches the configured derived data path for a built `.app`.

## Technical Debt

Open **Onboarding checklist → Technical debt** to see hotspots on the project’s committed base branch. The card
ranks oversized files, complex Python functions, and Python import cycles by recent change frequency. Scan limits
and unavailable checks are called out. **Draft refactor** prefills a job for you to review.

The [engineering quality benchmark](https://github.com/leemosupreemo/orchestrator/blob/web-ui/docs/engineering-quality-benchmark.md)
shows how the production gate handled identical changes with and without enforcement.

## UX And Design Review

**UX defaults.** For work that touches the interface, planning, building and both reviews share one short set of good
practice (`orchestrator/prompts/ux_defaults.md`): menus that close on an outside tap, forms that keep what you typed,
status that is true, and so on. It only fills what you left open. Your request and the designs you attach as designs come
first, then your project's design rules, then these defaults; a screenshot of a problem isn't treated as a design.

A checklist review of your product's screens, in two parts: **UX** (how it works: status, wording, a clear action hierarchy,
progressive disclosure, navigation and a way back from every detail page, empty states, errors, forms, short action
labels, long content behind "Show more") and **Design** (how it looks: hierarchy, tokens, spacing, alignment, sizes,
section headers that read as titles, one header layout, consistent field labels, no unstyled browser controls,
overlap, responsiveness, contrast, dark mode, focus). The checklist is
`orchestrator/prompts/ux_reviewer.md`; your own UI conventions file, if you have one, takes precedence over it.

- **Project design standard (`docs/design-system.md`).** UI jobs automatically inherit the project's design standard along with concise copy principles (fewest words, no redundant helper text, progressive disclosure). If you already maintain a conventions doc (such as `docs/web-ui-conventions.md`, `docs/design-system.md`, or `DESIGN.md`), orchestrator reuses it instead of creating a duplicate. Otherwise, the first meaningful UI job establishes a concise `docs/design-system.md` from existing codebase tokens and components (or a starter standard for new projects) without extra approval steps. Design precedence follows the job's ask: follow the standard when no design is supplied, adapt inspiration to existing conventions, follow explicit designs within their requested scope while reusing compatible components, and allow intentional deviations (updating the standard when project-wide) only when a redesign is requested.

- **Product pass.** Web UI > UX review > Run a pass, or `orchestrator script ux_review_run.py pass`. It captures every
  configured screen, runs a UX pass and a design pass (two model calls), and writes one report with findings ranked by
  severity, the checklist, and the screenshots, under `.orchestrator/output/ux-pass/<when>/`. "Create a job to fix"
  turns the findings into a job. A pass that couldn't capture screenshots finishes as "Completed with notes" (yellow)
  and says only the code was read; in a project with no interface files it skips the model calls and reports
  "Nothing to review".
- **Change check.** Before the code review, every job whose diff touches interface files (HTML, CSS, JSX/TSX, Vue,
  Svelte, SwiftUI views, storyboards, scripts in UI folders, or anything matching `ui_review.paths`) gets the same
  checklist on what it changed — grounded with the PRD context, surrounding UI components, and design precedence — and gives exact replacement text or deletions for copy issues. The job page shows a "UX and design check" card, and the hero warns before you merge when something major was found. It never blocks a merge by itself; a major, evidenced defect in behavior or usability is passed to the code review to be fixed, and opinions and polish are only listed.

- **Intent, parent purpose, and stagnation checks.** Plan verification and final code review receive the verbatim original request alongside the interpreted outcome and implementation assumptions so drift from what you asked for is caught even when generated criteria pass. Decomposed part jobs always preserve their parent job's intent and expected outcome within the inheritance budget. During execution, repeated failures, stagnant fix attempts with no verification improvement, or repeated unsuccessful approaches trigger a Senior Architect reassessment at the existing retry/continuation boundary (continue, change approach, or stop) without adding extra retry budgets.
- **Engineering quality gate.** The worker compares the job’s starting commit with its committed result. New structural or analyzer regressions, changes to protected quality settings, and new violations of approved module boundaries can hold a job before delivery or review. Existing debt is reported separately. Configure analyzers through per-job `test_commands` with `new_violations_only: true`. The gate accepts Ruff, ESLint, and SwiftLint JSON reports and line-based text diagnostics.
- **Builder simplification.** Before handing off to review, builders follow KISS, DRY, YAGNI, single responsibility, and replace-rather-than-accumulate (removing superseded logic instead of layering fallbacks or wrappers), prioritize readability, cohesion, testability, and ease of future modification over raw line count, and inspect their own `git diff` to trim unnecessary additions.
- **Reviewer anti-pattern checks.** Code reviews explicitly check for excessive abstraction, defensive bloat (unnecessary fallbacks/exception handlers), layered patches, semantic duplication, multiple sources of truth, obsolete code, and excessive coupling.

Screens come from `ui_review` in `.orchestrator/project.json` (or Web UI > UX review > Screens):

```json
"ui_review": {
  "url": "http://localhost:3000",
  "routes": ["/", "/settings"],
  "widths": [390, 1440],
  "dark_mode": true,
  "start_command": "npm run dev",
  "simulator": false,
  "review_changes": true,
  "conventions": "docs/ui-conventions.md",
  "paths": ["lib/theme/**"]
}
```

Web screens are captured with a headless Chrome, Chromium or Edge (set `ORCHESTRATOR_BROWSER` to choose one) using
device emulation, so 390 px is a real phone viewport, and dark mode through `prefers-color-scheme`. `$VARIABLES` in the
URL are read from the environment, so a sign-in token needn't be written into the file. `start_command` runs only if
the URL isn't answering, and is stopped afterwards. `simulator: true` adds the iOS simulator check's screenshots.
Without screens, the review works from the code and says what it couldn't judge. Screens are first-load views: no
scrolling, signing in or interaction.

Native apps need no URL. Set up any of these (together with, or instead of, `url`):

```json
"ui_review": {
  "simulator": true,
  "simulator_screens": ["myapp://settings", "myapp://profile"],
  "android": {
    "package": "com.example.app",
    "apk": "app/build/outputs/apk/debug/app-debug.apk",
    "build_command": "./gradlew assembleDebug",
    "avd": "Pixel_8_API_34",
    "screens": ["myapp://settings"]
  },
  "macos": { "app": "build/Debug/MyApp.app", "build_command": "xcodebuild -scheme MyApp build" }
}
```

- **iOS:** the simulator check launches the app, then opens each `simulator_screens` link (a URL scheme or universal
  link your app handles) and captures it, in light and dark.
- **Android:** needs `adb` (Android platform-tools, found on your PATH, in `ANDROID_HOME`, or in
  `~/Library/Android/sdk`). It uses a running emulator or device, or starts `avd`; installs `apk` (after
  `build_command`, if set), launches `package`, opens each link in `screens`, and captures light and dark.
- **Mac:** launches the built `.app` and captures its window in light mode. The app running Orchestrator needs Screen
  Recording permission (System Settings > Privacy & Security), or the capture is refused and the report says so.

Anything that fails is listed in the review's capture limits, and the review carries on from the code.

**Your own capture command.** For anything Orchestrator can't screenshot itself (a game engine, a desktop toolkit, a
hardware rig), give it a command that writes the pictures:

```json
"ui_review": {
  "capture": {
    "command": "python3 tools/capture_review.py --output \"$ORCHESTRATOR_CAPTURE_DIR\"",
    "timeout": 900
  }
}
```

The command runs through `bash` in the project folder, after any other targets, and must exit 0. Orchestrator sets:

| Variable | Value |
|---|---|
| `ORCHESTRATOR_CAPTURE_DIR` | an empty folder to write into (removed afterwards) |
| `ORCHESTRATOR_CAPTURE_JOB` | the job being checked, empty for a product pass |
| `ORCHESTRATOR_CAPTURE_DARK` | `1` when dark screens were asked for, else `0` |

Every `.png`, `.jpg` or `.webp` it writes there (subfolders included) becomes a screen: up to 20 images, 15 MB each.
Screens are named from the file name, or from a `captions.json` beside them (`{"eye-level.png": "Eye level, forest"}`); a
file ending in `-dark` or `_dark` counts as a dark screen. Files that aren't images are ignored. `timeout` is seconds
(10 to 3600, default 900); a command that runs over is stopped together with everything it started. If it fails, runs
out of time or writes nothing, the review's capture limits say so (with the command's last line of output) and
the review carries on from the code. Its images are not used if it exits with an error. The command comes from your own
`project.json`, like `build_command`, and runs with your permissions. Saving the **Screens** form in the Web UI leaves `capture` and `paths` alone, so they live in the file.

Models see the screenshots as attachments (Codex, opencode) or through their file tools (Claude, Gemini, agy); a model
that can't open images says so in the report's limits.

## Source control

The **Git setup** page (under *Build & ship*) starts with a **Source control** card. It opens with one line on why source control matters, then a dropdown of where your code can be kept:
GitHub, GitLab, Bitbucket, Azure DevOps, another Git host, or on this computer only.

- **Nothing chosen yet:** the dropdown says "Choose one…". Pick an option to see what it's good at, what to watch out for, how Orchestrator works with it, and the
  steps to set it up, with the buttons for those steps right there (Initialize repository, Sign in to GitHub, Create a GitHub repository, Connect a repository,
  Use this computer only).
- **Already connected:** the dropdown shows the current one. Pick another to see the steps to switch. Switching changes where jobs push; your history comes with you.
- **Help me set this up with AI** is optional. A model reads where the project is now (a repository or not, commits, remote, GitHub sign-in) and writes steps from there.
- GitHub gets the fullest workflow (an issue and a draft pull request per job). The others use plain Git: jobs work on branches and merge on this computer, with a link
  to open a review request.

## Architecture

Every project has one approved architecture: the language, frameworks, structure and packages it is built with, and why. It lives in a section of the **Product** page, above History, and it is saved in the project as `docs/architecture.json` (the record) and `docs/architecture.md` (the same decision written out, with a diagram). Every plan, plan review and build reads it as a constraint, so jobs stop re-guessing the stack.

**New projects.** After **New project**, the next step is **Choose the architecture**. A model reads the product requirements, the platforms you picked and the build tools on this Mac, then suggests two or three options in plain words. Each option shows:

- **Best for:** the kind of product it suits, in one sentence.
- **Fit for your product:** a score out of 100 against your requirements.
- **A simple diagram:** who uses it, what they open, what runs behind it, where data lives, and outside services.
- **Good and Watch out:** everyday pros and cons.
- **Design system:** the ready-made controls and look its screens are built with, such as Apple's own controls for an iPhone app, Material for Android, shadcn/ui for a React web app or Ant Design for a data-heavy admin tool. Games, tools without screens and very small sites may need none. Orchestrator picks the best fit for the platform, the size and the look you describe; switch it in the list on the option. Jobs then build every screen with it. To change it later, choose **Change** beside it.
- **Style mix:** weighted percentages in three fixed categories (system shape, code organisation and UI pattern), because real architectures are mixtures.

The recommended option is selected. If you prefer another, pick it and choose **Work out details**: Orchestrator works out its language, layers and packages, which takes a few minutes, and then you approve it. If the AI comes back with a different option than you picked, the page says so. For the recommended option you can adjust the language, framework or build and test commands under **Stack and commands**, or **Request changes** with a note. **Approve architecture** saves it and commits just those two files, leaving any other changes alone. None of this is required: every step can be skipped.

**Imported projects.** For a project that already has code, **Describe the architecture** reads a digest of the repository (languages, folders, manifests, packages, entry points and the README) and describes the architecture as it is now, with an approximate diagram and style mix. Nothing in the code changes. Confirm the description, and jobs follow it from then on.

**Tied to the product requirements.** Each decision lists the requirements it serves, and **How it serves your product requirements** maps each core need to the part of the architecture that meets it. **Not covered yet** lists needs it doesn't meet. When the requirements change after approval, the section and the Home card say so. **Check requirements** then proposes only the adjustments the new requirements need.

**Skipping it.** **Skip for now** (or **Decide later** on a proposal) never leaves the project without an architecture. Orchestrator keeps a *working assumption*. With a proposal, that is the recommended option. Without one, it is read from the code, with no model involved. Working assumptions are versioned 0.1, 0.2 and so on, are saved and committed like an approved decision, and jobs follow them unless a request clearly needs otherwise. **Approve as is** makes the assumption the chosen architecture, version 1.0, and so does approving any proposal. **Refresh from code** updates an inferred assumption after the code changes, and Home flags when that has happened. A new project with nothing recorded at all only gets a note in its plans not to pick a stack silently.

**Changing it later.** Most changes are small and frequent; a few are large and rare:

- **Add or adjust (tweak):** a package, a module, a storage choice. The language, framework and overall shape stay. The version goes from 1.3 to 1.4.
- **Rethink the architecture (overhaul):** new options are weighed against staying with what you have. The version goes from 1.3 to 2.0, and the page warns that existing code may need rebuilding.

Orchestrator decides which kind a proposal is from what it changes, not from what the model calls it. A change to the primary language, the framework, the chosen option or the dominant system shape is an overhaul. Before you approve, **What would change** lists every difference, and **History** keeps each version with its changes.

The complete reference, including the style catalog, file formats and API, is `docs/architecture-step.md` in the Orchestrator repository.

**Implementation alignment.** Under the approved architecture, **Review implementation alignment** checks whether the code still follows it: each area (language and framework, layers, folders, packages, each decision) is *Aligned*, *Drift* or *Unclear*, with the files that show it, judged from the project and what recent jobs changed. It's read-only: it never changes the architecture and never starts work. A drifted area offers **Make a job…**, which opens New job with it for you to decide on. **Check again** runs it again; a result from before the architecture was last approved says which version it checked.

## Packages

The **Packages** page (under *Build & ship*) lists the libraries and plugins this project uses, and ones worth adding. It's per project.

- **In this project** is read from the project's manifests: `package.json`, `requirements.txt`, `pyproject.toml`, `Package.swift`, `Cargo.toml`,
  `go.mod`, `Gemfile`, `Podfile`, `build.gradle`, Unity's `Packages/manifest.json` and `pubspec.yaml`. Nothing is run, and vendored folders are skipped.
- **Suggested packages appear on their own.** When your product requirements are set or change in a meaningful way (about a paragraph of new content, left unchanged for a minute or so; small tweaks and one-line additions don't count by themselves, but add up), a model reads them
  and your features, searches the web where it can, and suggests packages the project doesn't have yet, each tied to the feature it helps. Each is one line with a
  link: **Accept** it or **Reject** it. A rejected package isn't suggested again. The sidebar shows how many are waiting. The first time a project is looked at it only
  notes the requirements it has, so existing projects aren't reviewed until they change. Turn the automatic review off with the checkbox on the page, or run one any
  time with **Recommend packages**. It uses Claude Code or the Gemini CLI for the search; with any other model it answers from what it knows, and the page says
  versions may be out of date.
- **Accepted** packages are yours to manage: add your own with **Add package** (paste a link from npm, PyPI, crates.io, pub.dev, RubyGems, CocoaPods, pkg.go.dev, Maven or GitHub, and the name and ecosystem are filled in), edit, reject or remove. These are notes about the
  project; they never change your code.
- **Update** on an installed package uses its native package manager, then runs the project's configured test command. It makes no AI call. If either step fails, **Fix with AI** opens a repair job with the failed command and error filled in. Changes are kept for review.
- Direct updates support npm, pnpm, Bun, standalone Yarn, SwiftPM, Cargo, Go, uv, Poetry, simple pip requirements, CocoaPods, Bundler, Dart and Flutter. Poetry and pip require an existing isolated project-local `.venv`; pip requirements with includes, options, extras, markers or URLs need a planned update. Updates respect declared constraints and may adjust necessary transitive lock entries. Modern Yarn workspaces, Gradle and Unity offer **Update with AI** in the menu before any change. A missing test command prevents native updates until it is configured.
- **Add to project** and **Remove** open a prefilled New job because they can require code changes. Once a job installs a package, it appears under **In this project**.

## Firebase Delivery

### Distribute build

Open **Delivery**. If a project can't send builds yet, the **Before you can send builds** checklist works out the setup from your project's own files and asks you to confirm it, instead of giving you a form to fill in. It reads, without running anything:

- the Firebase project, app ID and tester group, from a past upload receipt or build log, the app's `GoogleService-Info.plist` or `google-services.json`, `.firebaserc`, and your `AGENTS.md`, `CLAUDE.md`, README or docs;
- the script that builds the app (`tools/package_ios.sh`, a Gradle wrapper, or a Firebase Hosting setup), and the file it writes, from where the script says its output goes or from an earlier build.

Each value shows where it was found. Check it, fill in anything marked **needed**, and press **Use this setup**. After that the card is a single **Send build** button. Automatic delivery is never turned on for you; if your `AGENTS.md` says uploads must be requested explicitly, the card says so. An Xcode project uses the setup wizard's signing flow instead, and every individual option stays under **Advanced delivery settings**, collapsed.

### Signing keys

**Delivery** (under **Delivery setup**) has a **Signing** card that checks, for this computer, the secret that signs your builds. It shows one line per platform: **Ready**, **Not set up**, **Not on this computer**, or **Not needed**. Signing keys are secrets: they stay on the computer that builds and are never put in the project's files.

- **iOS.** Builds are signed with an App Store Connect key (a `.p8` file) kept in `~/.private_keys/`. **Set up…** walks you through it: open App Store Connect → Keys and create a key with the Developer role (Apple only lets you download it once; that step is yours), then pick the downloaded file (Orchestrator only looks in Downloads and on the Desktop when you press **Set up…**, and macOS may ask you to allow that the first time) and paste the Issuer ID (shown above the keys; if another project already has it you can reuse it). Orchestrator copies the key into `~/.private_keys/` as owner-only, fills in the key id and location, and leaves your download where it was so you can delete it once a build works. One key covers all your apps. You can also skip the key and sign in to Xcode with your Apple ID on this Mac.
- **Android.** If the project signs releases, the card checks that the keystore and the settings file that names it (such as `key.properties`) are here. Tester builds signed with the debug key need nothing, and the card says so. If the signing is read from environment variables it says that too, since Orchestrator can't check them.
- **The key is on another computer.** **Get it here…** offers two ways: use that computer (open Orchestrator there and send the build from it, nothing moves), or copy it here. Copying finds it on your computers that are set up for SSH, shows a warning (it makes a second copy of a secret that can sign as your team, so only copy between computers you own, never a shared or work one), and needs a tick before it goes. It travels over SSH between the two computers: not through the browser, Orchestrator's servers or GitHub. It's saved owner-only and checked afterwards, a different file already there is never replaced, and a file inside the project is only written to a git-ignored path. From a terminal: `orchestrator signing status`, `import-ios`, and `copy --platform ios|android --from <computer> --to local --i-understand`.
- **Who can do this.** Only the owner. A member sees the state but no buttons.

### Servers

If your project runs a server in Docker (a compose file such as `docker-compose.yml`, or one like `compose.profile.yml`,
including a server repository cloned inside your project), a **Server** card shows it on **Home** and at the top of
**App delivery**.

Each server row expands with one arrow on its left. **Online elsewhere** means the server is running on another computer; the line beneath its name identifies the computer.

**Reading the card.** The top line says whether the server is **Online**, **Offline**, starting or unhealthy, and for how
long it has been up. Under it, each fact has a plain label (hover a label for what it means):

- **Servers**: a project with more than one compose file has more than one server. The card lists them all, each
  with its status (and **Auto-starts for builds** when it does); tap one to make the card's facts and buttons about
  it. Picking one changes nothing about the others: they keep running or stay stopped as they are.
- **Ports**: where your app or game connects to the server on its computer (`localhost:11300`).
- **Code**: the version of the server's code that is running: its latest tag, how many commits since, the commit, and
  the branch (for example `v0.1.3-131-g661a3e4f2 on codex/two-faction-foundation`).
- **Computer**: which computer the server runs on, when you have more than one (change it under **Details**).
- **Auto-starts for builds**: this server is started automatically before a build or test run (see below).

**Buttons.** **Launch server** starts it (`docker compose up -d`); **Restart** restarts it; the square **Stop** button
stops it. Each asks first, naming the exact command, folder and computer, and runs as a normal run with its output.
Launching starts Docker on this Mac if it isn't running, waits until every service is up and healthy, and tells you if one
isn't, or which program already holds a port it needs. If Docker isn't installed, the button is **Install Docker**
(Colima, the Docker command line and Compose, through Homebrew; no Docker Desktop or password needed).

**Details** (it stays open once you open it) has the services, the Docker images they run from, the compose file it is set
up in, any rule your `AGENTS.md` or `CLAUDE.md` has about a live, baseline or production server (quoted), the
**Computer** menu, the **Also start it when I send a build** tick-box (once sending a build is set up), **View logs** (the
end of the server's output) and, on Home, a link to **Delivery**.

**Nothing is deleted.** It only starts, restarts and stops containers: never `down`, `-v` or `prune`, so data stays.
Environment values in compose files, such as passwords, are never read or shown.

**Servers for job tests.** Before a job starts, Orchestrator checks the server containers declared by per-job test commands. If one is stopped, it offers to start a matching server or skip it. Skipped tests stay blocked until their requirements are available.

**First-time DAoC profile setup.** On the Servers card, select the computer and choose **Setup**. Before asking you to launch, Orchestrator checks that computer and its configured peers for the baseline snapshot and profile image and tells you if either is missing. Confirm **Launch** to create its development database. Orchestrator then copies missing inputs over SSH, builds the server from the project's locked source and downloads its base images if no copy is available, validates the snapshot, and runs the project's setup script. Existing profile data blocks a fresh restore. Once provisioned, use the usual launch, stop and restart controls.

**Starting it for a build.** Tick **Also start it when I send a build** and **Send build** makes sure the server is running
first: it starts it if needed, waits until it is healthy, and only then builds and sends. If the server won't come up,
nothing is sent. Nothing is started for a build unless you ticked it (you may not want a live server touched); the Send
form says which servers it will start, and the confirmation names both steps. From a terminal: `orchestrator distribute
--with-servers`. The choice is saved as `servers_for_app` in `.orchestrator/project.json`.

**Another computer.** Pick a computer in the **Computer** menu under Details to manage its copy of the project over SSH.
It lists the machines in `machines.json` that have an SSH address and a project folder; the SSH login must work without
a password prompt. From a terminal: `orchestrator server status`, `orchestrator server start <id> --machine <name>`,
`stop`, `restart`, `logs`. With more than one server in the project, `start` asks you to name it instead of guessing.

### The options behind it

Firebase delivery is opt-in:

```json
{
  "delivery_provider": "firebase",
  "firebase_distribution": true,
  "distribution_script_path": "scripts/distribute_ios.sh",
  "firebase_plist_path": "MyApp/GoogleService-Info.plist",
  "firebase_groups": "internal-testers"
}
```

`check-config` fails early if Firebase delivery is enabled but the distribution script or plist path is missing.

The delivery workflow archives and signs the iOS app, uploads the IPA to Firebase App Distribution, and releases it to configured tester emails or groups. If no recipients are configured, Orchestrator uses the `internal-testers` group. Each successful delivery writes a receipt under `.orchestrator/output/delivery/` with the app version, build number, IPA path, recipients, and SHA-256 checksum.

### Android and web projects

You can set this up on **Delivery** (under **Delivery setup** → **Where builds go**) or in `project.json`.

`delivery_platform` picks where a finished build goes: `ios` (the default, described above), `android` or `web`. The Android and web options need the `firebase` command installed and signed in (`npm install -g firebase-tools`, then `firebase login`, or set `FIREBASE_TOKEN`). Neither needs a distribution script or a plist.

```json
{
  "firebase_distribution": true,
  "delivery_platform": "android",
  "delivery_build_command": "./gradlew assembleDebug",
  "delivery_artifact": "app/build/outputs/apk/debug/*.apk",
  "firebase_app_id": "1:1234567890:android:abc123",
  "firebase_groups": "internal-testers"
}
```

- **Android** runs `delivery_build_command` (optional), takes the newest `.apk` or `.aab` that matches `delivery_artifact` and was written by that build, and uploads it to App Distribution with `firebase_app_id`. Find the app ID in the Firebase console under Project settings. Recipients are `firebase_groups` and `firebase_testers`, as for iOS. A Unity project can use the same fields, with a command that runs its batch-mode Android build.
- **Web** runs `delivery_build_command` (optional), then deploys a Firebase Hosting preview channel named after the job, which expires after 7 days. The receipt and the console show the preview URL. It needs a `firebase.json` in the project; set `firebase_project_id` or `firebase_hosting_target` when the project has more than one.
- Both write a receipt under `.orchestrator/output/delivery/`, like iOS, and `check-config` reports what is missing. Verified jobs deliver automatically, the same as iOS jobs that change iOS files. Delivery is confirmed only when Firebase exits cleanly; the log, `distribution_<job>.log`, leaves out release notes and tester emails.
- **A file your own script builds** (`"delivery_platform": "file"`) uploads an `.ipa`, `.apk` or `.aab` that your own script makes, to Firebase App Distribution. It is for projects Orchestrator can't build itself, such as a Unity project with its own iOS script. `delivery_build_command` is your script (`tools/package_ios.sh`), `delivery_artifact` is the file it writes (`.local/release-*/ios/*.ipa`), and `firebase_app_id` is the Firebase app it goes to (use the iOS app's ID for an `.ipa`). Orchestrator doesn't build or sign the app: your script does, and Orchestrator uploads the file it wrote.
- **Automatic delivery is optional.** Leave **Deliver automatically** off if each upload has to be asked for. **Build & send** on the Delivery page then sends one build per press, and nothing is sent after a job on its own.
- Not covered: Steam, desktop installers, TestFlight and Google Play. Firebase has no desktop option.

In the console, use **Quick Build & Distribution** to deliver the current branch. The live delivery test under **Firebase App Distro** also publishes a real release; it is not a dry run. A delivery job targeting another branch stops and asks you to switch explicitly so local changes are never discarded.

For an end-to-end workflow from iPhone or iPad, use [Secure ShellFish](https://secureshellfish.app/) to connect over SSH to the machine running Orchestrator. You can manage the coding workflow remotely, run builds and tests, and trigger Firebase delivery from the same terminal session.

## Web UI

The Web UI is how most people use Orchestrator. The work runs on your own computer; you reach it from a browser at **https://swift-orch-web-20260923.web.app**, which never changes. Your code, files and assets stay on your computer, never on our servers: the hosted site only knows your account, which computers are on it, and where to reach them (see [Control plane](control-plane.md)). Home starts with a short setup checklist until the basics are done, then shows what needs you next.

> **Setup checklist.** Four things make a computer ready: a project (with build & test commands), Git (including non-interactive remote authentication so `git fetch`/`pull` never hang waiting for a username or password), an AI model (a provider whose CLI login or API key is ready and not expired, **and** overlaps with the local computer's enabled `models` list in `machines.json`), and an enabled machine. Beyond those basics, Orchestrator checks five layers of build and test dependencies before spending AI tokens: host toolchains and pinned versions (`global.json`, `.nvmrc`, `.python-version`, `go.mod`, `rust-toolchain.toml`), unhydrated project lockfiles (`npm`, `pnpm`, `yarn`, `bun`, `uv`, `CocoaPods`, `Flutter`/`Dart`), platform SDKs and build modules (Xcode/Simulator, Unity license and iOS/Android playback modules, Android JDK/SDK), declarative `"requires"` in `project.json` (`docker`, `container:<name>`, `command:<name>`, `path:<path>`, `env:<NAME>`, `device:ios`), and peer machine capabilities. Missing dependencies surface one consolidated **Set up environment…** button (installing Homebrew toolchains, Unity Hub editors/modules, locked project packages, and Docker servers in a single pass) alongside capability-checked **Run on `<Peer>`** failover. Each setup row has one button that opens the right place, and preflight job checks block runs before start if `origin` cannot authenticate non-interactively; if credentials or an OAuth session still fail mid-run, the failure card offers an inline GitHub credential prompt or an on-the-spot AI sign-in button. Non-interactive re-plans also fall back to ready local models if `machines.json` has no overlap, and jobs missing `"builder"` fall back via `resolve_builder_model()`. The rest, such as role instructions and screens to review, is optional.

> **Product requirements.** Each project has one short document, `docs/product/prd.md`, that every planner, builder and reviewer reads first. You can write it, import one you already have (it is summarised into the sections, and the full file stays attached for jobs to read), or have it drafted from an existing project, and it is kept up to date as jobs finish, with a history you can undo. Every section is optional. Once there is something in it, **Break down** splits it into epics to approve or decline. Your computers share the document by default, through the project's own repository (a hidden ref, not Orchestrator's servers), so anyone who can read that repository can read it. You choose when you set the project up (a public repository asks first), and can change it on the Product page (**Stop sharing**). An edit on one computer appears on the others within seconds, as a version in each one's history, announced like an automatic update and undoable; designs and source documents travel too, and so do jobs (with their own **Stop sharing jobs**). If you changed the same section on two computers, both texts are kept (the other computer's marked **Also written on** its name) for you to tidy. A project with no Git remote stays on its computer. See [Sharing project state between computers](state-sync.md). **Home** shows a **Product** card in every state: until anything is written it offers the ways to start (Draft with AI, Write it, Import PRD, Reverse engineer); once some sections are written it shows how far along you are (**Partially completed**, with what is still to fill in and a **Finish it** button); and when all six are written it shows **Completed** with the pitch. Every card says when the document was **last updated** and by whom: you, AI help you accepted, a draft, an import, or **by AI after** the job that updated it automatically. A change made in another editor shows as **edited outside Orchestrator**. Hover the date for the exact time. See [Epics](#epics) and [Product requirements](product-requirements.md).

> **Ask AI.** The chat button on **Home** asks one question about the whole project without starting a job, with **Free**, **Balanced** or **Complex** AI. Its composer starts as a single row (expanding as you type, without a header clear button). It can't change anything. An AI that can open files may look further in the project, except at its keys and `.env` files. Others can't, so every question carries the files it is about, listed under the answer as **Looked up in … files**, and what is known about the project: the product requirements (when they are written), attached documents, the README and notes, what it is built with (language mix, `package.json`, Gradle, Swift package and similar), the folder structure, the start of the main source files, recent commits and jobs. A project whose requirements aren't written is described by its README, documents and code instead, and the answer says so. **Free** tries the best free model first, judged by what it really is: a model installed on your computer is rated by its actual size (a 1-billion-parameter model comes last, whatever its label says), and a decent one on your computer is tried before a hosted free one, so your question and project text stay on this computer when a local model is good enough. Local models (Ollama) have a fixed window, so the context is sized to fit it, and a prompt longer than Ollama's default window is sent through its API with a bigger one rather than being cut off at the start. What is sent goes to the model you pick, hosted ones included: keys, `.env` files, certificates and anything that looks like a token are never included. When a model can't answer, the message says why in its own words, and the tier moves on to its next model.

> **New project.** The wizard asks for a name and platforms, then one question for each section of the product requirements (pitch, who it's for, core features, look and feel, what to exclude). Everything after the name and platforms can be skipped. For new projects, an architecture proposal step (`.orchestrator/architecture-proposal.json`) weighs candidate stacks against the requirements and machine capabilities; once approved, `docs/architecture.json` and `docs/architecture.md` steer planning, building, and verification. Its last step offers **Break it down** into epics, and can be skipped.

> **Documentation.** There is no Docs page. Orchestrator's own guides are on the **Help** page. A job's page, written from the live project (what it is, what was decided, what was built, how it was tested, what the review said), is under **Documentation** in the job's More menu, and the PRD's Markdown file is linked from the Product page. See [Product requirements](product-requirements.md) for the PRD.

> **How each computer helps.** In a computer's **⋯** menu on **Manage computers…**, **Computer settings** sets when it takes jobs from your other computers: **Whenever available**, **When plugged in** (default), **When idle** (after 10 minutes without use) or **Never**. It never limits jobs you start on that computer.

> **Your computers.** **Manage computers…** shows each computer as a short card: its name, one status (**Connected**, **Checking connection**, **Repairing connection**, **Setup required**, **Connection unavailable** or **Offline**) and one main button for the next step. The **⋯** menu has **Computer settings**, **Computer details** (chip, cores, memory, AI tools, disk, version, how it's connected, what would slow it down), connection help, update and **Remove computer**. The card itself only warns when a computer is of little use: no AI tool signed in, or very little free disk. An offline computer with a saved copy offers **View saved work**, which is read-only and may be out of date. Computers on the same Claude, Codex or Gemini CLI subscription also share usage limits, recognised without sending your account details: when one runs out, the others wait for the reset too. For a tool it can't recognise (Antigravity, OpenCode, Poolside, an API key) signed in on two or more computers, **AI subscriptions** asks whether they share it: **Same subscription** or **Separate subscriptions**.

`orchestrator ui` is the part that runs on your computer. With the one-command install it starts at login and keeps a tunnel open, so you rarely run it yourself. To run it by hand, or to use it only on this computer, start it for the current project:

```bash
orchestrator ui                  # http://127.0.0.1:8765/?token=...
orchestrator ui --project Thirteen --port 9000 --no-open
```

- **Home** shows what **needs you**: a question from the planner, a plan to approve, failing tests to fix, or a PR ready to merge. Each has a button for its next step; tap the row to open the job. A request whose planning stopped is a row here too, with why in a sentence (**Planning failed**, **Planning paused**, **Waiting for AI availability**…). **Retry planning** starts it again exactly as you asked. If it waits for an AI or a computer it starts by itself, so it has no button. Tap the row to read the request and what went wrong, or to **Keep in history**, which takes it off the list. If jobs you already have may cover it, it says **Check before retrying** and **Review jobs** shows them first, so you don't plan the same work twice. Below that are jobs in progress and recently finished ones. **New job** is always one tap away, and less frequent actions (pull device logs, build, test, distribute the current branch, setup check, full console) sit under **More**.
- **Jobs** filters by Needs you / In progress / Done. A job page states what it's waiting on (surfacing the primary problem first—expired sign-in, blocked writes, `No tests ran`, failing tests, or build errors—before running a fix), shows one primary action for its status (Start, Run now, Answer, Run fix, Merge & complete), and puts everything else under More. Clicking **Resume** (or any action) shows **Starting…** immediately and opens the live run view, where **Timeline** (with animated rail extension and step pop-in) and **Terminal** tabs sit in the streaming container's header, and completed run banners omit redundant **Back to job** buttons. On jobs with an error, **Attempt fix** runs a debug/fix iteration directly (hidden while waiting on **Answer**). Builder verification (`builder_check`) also stops if writes were blocked or a test command targets missing files / runs zero tests. **Answer** prompts only pause for real questions (`?` or decision requests): empty/advisory notes are ignored so execution continues, and environment/sandbox/auth blockers (such as missing write access) fail immediately with an error instead of asking for an answer (Codex builder/debugger runs receive `--full-auto` workspace write access automatically). The job's **Changes** card shows workspace uncommitted status with an **Open Git setup** link (replacing the separate Scope check card). **Deliver to testers** builds *that job's* branch. **Merge & complete** merges the PR, deletes the AI branch and archives the job, the same as in the console.
- **App logs** (opened from **Integrations → Sentry** or `#/devlogs`) lists recent app launches from the log store, with Pull and Follow buttons (see [Device Logs](#device-logs)).
- A job page also has the approvals the planning loop needs (**Approve plan**, **Approve design**, **Accept suggestions** from the architect review), **Revise plan** to re-plan with requested changes, the job's **Changes** (why, the files it touched, uncommitted workspace status, and a diffstat against the base branch), its **Brief** / builder summary / investigations, and links to its issue and PR on GitHub.
- **Tests** (under Tools, or Home → More) lists test plans and suites with a Run button each, runs everything, and measures coverage. A coverage number is marked *Estimate* when measuring failed and the console fell back to an estimate from the test count.
- **Git** shows branch controls (Pull, Push with confirmation, Switch branch, New branch, Fetch updates) and uncommitted changes directly on the Git setup page (alongside connection, Source control, and workflow integration). Home's branch name links here.
- **Home → More** also has Setup check, Config check, Worker check and the Setup wizard.
- **Activity** lists every command started from the UI. Runs started from a job are named after it and appear on that job's page. When a run finishes, it offers the next step, such as **Open job** after creating one.
- **Connections & Alerts** lists plugins, Git, and all four notification channels (**Slack & chat webhooks**, **Email alerts**, **Browser & phone push**, **Desktop notifications**) with **Configure** buttons. On **Alerts**, **This browser or phone** offers a **Show steps** guide on iOS Safari before adding to the Home Screen; **Slack & chat alerts** has **Connect Slack** (pick a channel on Slack's consent screen; the card then shows the workspace and channel, with **Pause**, **Send test message**, **Change channel**, **Disconnect** and **Manage in Slack**) once the server has a Slack app configured, **Manual setup** for pasting an existing webhook, and a pre-filled **Create Slack App ↗** manifest link (`incoming-webhook` scope); **Email** groups sender settings and recipients in one card; and **Desktop notifications** uses a single on/off switch.

Pages refresh themselves every few seconds, but never while you're typing, have a menu open, or have a dialog up. Leaving a page closes any dialog that was open on it.

Every action runs the same CLI command you would type, inside a real terminal that is shown in the page. Prompts that need you (y/n, menus, pasted logs, passwords) appear there, and you answer them by typing into the terminal. On a phone, use the key bar under it (Enter, Esc, arrows, y/n/q, Ctrl-C, Ctrl-D). **Open full console** runs the regular `orchestrator console` in the browser for what has no page of its own: Ask AI about changes, reset & rerun, discard & revert, export context, model and API-key settings, the machine fleet, email recipients, Xcode Cloud and archived jobs. Each run's output is also saved to `.orchestrator/logs/ui/`.

On the creation page, the plus button offers product requirements, design specs, files, logs and available connected-app links, along with individual context fields. Advanced contains project selection, shortcuts and a link to manage app connections. Example prompts rotate in the empty request field.

On the Tests page, the main automated test suite runs after every job. Open **Additional checks** to review discovered checks and choose which to add. Each shows whether it runs manually or after every job, and its schedule can be changed after adding it. Checks that may change server data appear under **Requires review**.

Use it from anywhere:

The hosted app lists computers connected to your account, including computers in other locations. To add your first Mac or another remote Mac, follow these steps:

1. Sign in to [Orchestrator](https://swift-orch-web-20260923.web.app). If computers are already listed, open **Add computer**.
2. On the Mac you want to add, open Terminal and run:

   ```bash
   curl -fsSL https://swift-orch-web-20260923.web.app/install.sh | sh
   ```

3. Follow the installer prompts. It displays a connection code and a link. Open the link and confirm the Mac while signed in to the account you want to use. Alternatively, on the website, open **Connect a Mac that has Orchestrator**, enter the code and select **Connect Mac**.
4. Let the installer finish. It starts Orchestrator at login. The Mac appears in your computer list when its connection is ready. You can then open the hosted app on your computer or phone.

The profile menu on the computer list opens **Account settings** (your avatar), **Preferences** (appearance and notifications on this device), documentation, support and sign out. Appearance and avatars are saved in the current browser. When no computer is connected, support opens your email app with the message addressed to the support team.

The same process works for your first Mac. Each remote Mac connects over the internet, so neither SSH access nor Tailscale is required for account pairing and hosted access. Other machine-to-machine tasks may require their own network access.

The installer checks for Python 3.11+, Git, pipx and cloudflared, and installs missing dependencies where supported. To skip the login service, append `-s -- --no-service` to the `sh` command. Use `-s -- --dry-run` to see the planned steps. Running the command again on a Mac that is set up and running changes nothing; add `-s -- --reinstall` to install it again.

**A Mac that already has Orchestrator** doesn't need installing again. Open the website on that Mac: if it finds Orchestrator there, select **Connect to this account** (or **Connect this Mac**) and then **Connect** in the box that appears on the Mac. Your browser may first ask to let the site reach apps on this device. If it doesn't find it, use the steps below. Run `orchestrator connect` on it and confirm in the browser page it opens (or type its code on the website). If it is connected to a different account, it says which one and asks before moving (`--switch` skips the question). Your projects, settings and AI sign-ins stay on the Mac. Nothing changes until the new account confirms; the previous account then loses the Mac, and whoever uses the new account can open its projects, jobs and logs. Emails listed under **Who can sign in**, and the git email, keep their access. Sharing one Mac between two accounts isn't supported; to give someone else access, add their email under **Who can sign in**.

`orchestrator connect --status` shows which account the computer is on, and `orchestrator disconnect` removes it. See [Control plane](control-plane.md) for how it works.

Access and security:

- The server listens on `127.0.0.1` only. The printed URL carries the access token, kept in `~/.orchestrator/ui_token` (delete the file and restart to change it). Opening the URL once stores the token in a cookie, and every API call needs it. The access token is the owner's key: anyone holding it can do everything, so don't share it.
- On the hosted app, a link can never supply a backend address or an access token: it only talks to computers your account vouches for, and the sign-in token for your account goes only to those. A link with `?backend=` or `?token=` in it is ignored there. (On a computer's own address, `?token=` still works, as above.)
- Signing in with Google, Apple, GitHub or email works for the emails listed under **Configuration → Who can sign in**: your git `user.email`, `ORCHESTRATOR_ALLOWED_EMAILS`, `allowed_emails` in `project.json`, and emails added on that page. Each sign-in gets its own token, never the access token. It lasts 30 days, is listed on that page, and stops working as soon as its email is no longer allowed. Only a hash of each is stored, in `~/.orchestrator/ui_sign_ins.json`.
- Browsers can call the server only from its own pages, pages on this computer, and the hosted app. Add other origins (a custom domain, say) with `ORCHESTRATOR_ALLOWED_ORIGINS`, comma-separated.
- The browser can only start a fixed set of actions. It never sends a command line, and file reads are limited to `.orchestrator/`.
- **One address from anywhere:** connect this computer to your account once (`orchestrator connect`, or the install
  command above) and run `orchestrator ui --tunnel`. Then https://swift-orch-web-20260923.web.app is the address to use
  on any device: it never changes, and after you sign in it finds this computer, because the computer reports its
  current tunnel address every 60 seconds. The tunnel's own `trycloudflare.com` link changes on every restart. When the
  page loses the computer it keeps retrying quietly and looks the computer up again by account, so a changed tunnel
  address needs nothing from you; a notice appears only if the computer stays unreachable. The startup output no longer
  prints a link with your token in it.
- **Starting at login:** `orchestrator service install` runs `orchestrator ui --tunnel` as a background service, and
  `orchestrator service uninstall` removes it. `orchestrator service status` shows whether it is running.
- From a phone without an account, either tunnel over SSH: `ssh -L 8765:127.0.0.1:8765 <mac>`, then open the printed URL on the phone. Or bind to a private network address such as Tailscale: `orchestrator ui --host 100.x.y.z`. Don't bind to a public interface.
- Stopping the server (Ctrl-C) also stops the commands it started.

## Epics

**Epics** (the second half of the Product page, below the requirements) breaks the product requirements down into epics, the big pieces of the product, for you to approve or decline. It is offered once, the first time the requirements have something in them, as the last step of the new project wizard, and is always there at the bottom of the Product page.

- **Break down from the PRD** uses the technique that fits what you've written (a story map for the flows people follow, a top-down work breakdown for technical products, a short list when there's little to go on), or the one you pick in the Technique menu. A short PRD gets a few broad epics and questions; a detailed one gets a finer breakdown with requirements.
- **Approve** the ones you want (ticking one ticks what it builds on). Each approved epic becomes a feature and a **job marked Epic** that waits in the Backlog filter on Home. **Make a plan** runs the usual planning for it; nothing runs, and nothing is asked of you, until you do. Once the plan is written the epic says **Plan ready**, and **Review plan** opens it for your approval. Declined epics are kept and can be brought back.
- **Jira.** With Jira connected and a project key set, **Send to Jira** creates them there (a Jira icon and key then appear on the epic and its job), and **Import from Jira** brings the project's open epics in as approved epics with waiting jobs. Only the owner of the computer can do either, and nothing is sent until you press the button. See [Product requirements](product-requirements.md#jira).

## Device Logs

Builds running on a phone (Firebase App Distribution, TestFlight) can't be read over a cable from an SSH session, so the app ships its logs to a central store and Orchestrator pulls them back. Sentry Logs is the supported store: the app sends each log entry with a per-launch `app_session` attribute, plus one `remote_log.session_start` entry per launch carrying its build channel, version and build.

One-time setup, from the project root:

```bash
orchestrator logs setup
```

This finds the Sentry DSN in the repo, writes a `remote_logs` block to `.orchestrator/project.json`, asks for a read token and saves it to `.orchestrator/.env` (chmod 600), then makes a live query to confirm access. Create the token under Sentry **User Settings → Personal Tokens** with scopes `org:read`, `project:read` and `event:read`. It is stored as `SENTRY_LOGS_TOKEN` because `SENTRY_AUTH_TOKEN` is usually an upload-only token for dSYMs.

```json
{
  "remote_logs": {
    "provider": "sentry",
    "api_base": "https://us.sentry.io",
    "org": "4510342215434240",
    "project": "4510342216941568",
    "token_env": "SENTRY_LOGS_TOKEN",
    "session_attribute": "app_session"
  }
}
```

Day to day:

```bash
orchestrator logs sessions                        # recent app launches: id, time, channel, version, device
orchestrator logs pull --latest                   # newest launch -> .orchestrator/output/cloud_logs/<ts>-<session>/cloud.log
orchestrator logs pull --session 1a2b3c4d --level warn --query 'category:LobbyViewModel'
orchestrator logs tail                            # follow the newest launch live (polls every 5s)
```

In the console, **Link Logs → Pull Device Logs (cloud)...** lists recent launches and links the pulled logs to the job. Choosing **Always newest launch** links `cloud:latest` instead, which re-pulls the newest launch on every debug iteration — reproduce on the phone, then rerun the debug loop without relinking. `cloud:latest` and `cloud:<session>` also work anywhere `debug_job.py --logs` takes a path.

Logs reach Sentry within about 5 seconds, and immediately when the app is backgrounded. Sentry keeps them for 30 days.

## Adaptive Planning & Prototype-First Experience Loop (`Build → Experience → Refine`)

Orchestrator combines an **Adaptive Specification & Planning Pipeline** with a **Prototype-First Experience Loop**:

1. **Say It Your Way (Default Entry Point)**:
   - The **New job** page starts with one box, **What do you want to build or do?**, which takes anything from a one-sentence idea to a complete PRD (up to 20,000 characters for any kind of job; the first line becomes the title). **Shortcuts** under **Advanced** (Feature, Bug fix, Design, Tests, Quick change) are optional: each picks how the job is planned and shows the details that kind of job usually needs (Bug fix: repro steps, expected result, recent logs and a list of bugs; Feature: who it's for, what counts as done, constraints; Design: look and feel, a design link; Tests: the area to test and specific test cases). Tap a chosen shortcut again to clear it; with none, the request is planned as you wrote it (freestyle). The **+** menu beside the request adds product requirements, design specs, logs, files, connected-app links, or other context to any job, so a feature can carry a crash log or a bug a design link; **Remove** takes added context away again, and only the context on screen is sent. What you typed, your files and your links stay when you change the shortcut. Look and feel starts at **Match this project's existing look**, and no log is ticked for you: the newest log from the last day is marked *recent: probably this problem*. **Suggested** context appears under the shortcuts as you type: a crash or error suggests logs and repro steps, a redesign suggests a look and feel and a design link, tests or regressions suggest an area and test cases, and rankings, payments, sign-in or privacy suggest saying what counts as done and what to leave out. Tap a suggestion to add it or ✕ to dismiss it; nothing is added by itself. These come from simple word rules, so they're instant and free, and a request they don't recognise just gets none. Several problems pasted together get **Use Bug fix**, which makes each its own job, and a request for something new gets the *define the product first* prompt when nothing says what the product is. **Continue** asks one AI model to read the request before the job is made: it shows how it read it (for example *working product · engineering + design · feature*), more context that could help, and up to three optional questions about things that change what gets built (which attempts count toward a ranking, who can see something), each with a recommended answer, **Let AI decide** and **Something else…**. It never plans, and it asks nothing for a small, clear request. Your answers go to the planner as already answered, so it won't ask them again. If what the job should make is unclear (change the app, a mockup only, or tests only) and no shortcut says, that one question must be answered before the job is created; a mockup or tests answer makes it a Design or Tests job, which can't change app code. **Skip refinement and create job** skips the reading. With **YOLO** on there's no Continue, and with **Use free AI only** the reading uses a free model, or is skipped if none is set up. If the reading fails, the job is created as written. **Which planner a job goes to.** A shortcut always decides. With none, an answer to *What should this job make?* decides (a mockup or tests only makes a Design or Tests job). Otherwise Continue's reading may send a plain fix (something broken, no new feature or design) to the bug planner; everything else is planned from your own words. The reading never makes a job mockup-only, tests-only or a quick change by itself: those change what a job may do or skip the plan you approve, so only you choose them. The job page says which it was and why, under the job's header (for example *Continue read it as fixing something broken, so it's planned as a bug fix*). **If planning doesn't finish.** A job is only saved once its plan is made, so what you asked for is kept from the moment you press Create until then (`.orchestrator/ui/new-job-requests/`). If the planning stops without making the job (the computer restarted, no AI model had usage left), Home shows **A new job's planning didn't finish** with what you asked for and its options (YOLO, starts by itself): **Resume** starts planning again exactly as you asked. Nothing starts again by itself. **Files for context.** Choose **+ → Add files**. Every kind of job can be given files: drop them on the box or choose them (images, PDFs, documents and spreadsheets, text, data or code files, Figma or HTML mockups, logs; up to 25 MB each), or pick one the project already has from **Add a file from this project…**: its documents (README, AI-tool notes, the markdown under `docs/`, the product requirements) and files attached to earlier jobs. Each shows as a chip you can remove. The planner is pointed at every file to open in full; a log ticked under **Attach logs** has its end pasted in for any job, and so does an uploaded log in a bug report or tests job. A project document is referred to where it is, and only the documents the menu lists can be chosen. **Report-only requests.** If Continue reads a request as asking for an answer or a report rather than a change, *What should this job make?* also offers **An answer or report only: nothing changed**. Choosing it opens **Ask AI** with your request instead of making a job (the button says **Ask AI**): Ask AI reads the project and can't change anything, so nothing is planned or built. **Your draft is kept.** What you type on New job is kept in this browser, per project, until the job is made, so a reload or a closed tab doesn't lose it; it comes back with *Your unsent draft from … is back* and **Start empty** to clear it (a link that fills the form in wins, and a draft over a week old is dropped; attachments aren't kept). **Several bugs, their own evidence.** When a pasted report is split into several bugs, each bug in the list has **Evidence: n of m**: the logs, files and links that go with it. One a bug's text names (by file name) starts ticked for that bug only; one no bug names starts ticked for all; change either before creating. **How New job is doing**, under the form, sums up the jobs made from it: typical time to make one, how many were read first with Continue, questions answered, questions the planner asked again, jobs routed by the reading that then changed kind, and the reading's typical time, retries and free-only use. **A request that says nothing may change** ("a mockup only", "tests only", "just investigate…", "without changing the code") is never planned as a change by mistake: pressing create without Continue, or after Continue read it as a change, shows *What should this job make?* first, and the job is made only once you answer (or pick the Design or Tests shortcut). If the wording doesn't give it away, the planner is the backstop: it says what the request asks the job to make, and when it reads a request typed without a shortcut as a mockup, tests or a report only (and you hadn't said), the job waits under Needs you with *The planner read this as … What should this job make?* and four choices, even in YOLO (it's never answered for you): **Change the app** lets its plan go on (a YOLO job carries on by itself); **A mockup only** or **Tests only** starts a Design or Tests job in its place, linked as superseding it, and puts this one away; **An answer or report only** opens Ask AI with your request and puts this one away.
2. **Adaptive Rolling-Wave Planning (Single-Pass Fast-Track + Two-Pass Epics)**:
   - **Pass A (Living Feature Spec & Ambiguity Assessment)**: Synthesizes a versioned `LivingFeatureSpec` (`.orchestrator/output/<job_id>/spec.json` and `spec.md`) with provenance tags (`[explicit]`, `[code_derived]`, `[inferred]`), checks for outdated/renamed repository paths, and evaluates uncertain decisions across **Confidence**, **Impact**, and **Reversibility**. For single-slice requests ($\le 3$ tasks, no deferred stories, no blocking ambiguity), Pass A collapses into a **single-pass fast-track** (`"pass": "combined"`) and generates tasks and test cases directly without a second Pass B LLM call.
   - **Time to First Experience (TTFE) Optimization**: Unsafe or irreversible choices (privacy/PII, security/auth, billing, destructive data loss, or costly schema changes) pause at the **Intent Gate**, whereas reversible product-behavior defaults (such as initial scoring or tie-breaker rules) are recorded as v0.1 **Product Hypotheses** (`spec.product_hypotheses`) so the first playable slice builds immediately.
   - **Pass B (Repository-Aware Execution Planning)**: Runs for multi-story epics or post-clarification plans to plan tasks and automated test cases for only the first ready vertical story slice, while turning remaining `deferred` stories into waiting `status: "backlog"` jobs linked to the same feature. Each is a **part** of the original job: it keeps its story's "done when" list and what it waits for, and its plan is made knowing what the original rules out (a plan that would build it anyway stops with a question). Parts say why they haven't started (**Waiting for Part 2**, **Ready to plan**, **Planned for later**); ready ones get their plans made automatically, three at a time, each waiting for your approval. The original job's **Parts** section and headline ("2 of 5 parts complete") keep it in progress until every part is done, every requirement is evidenced (its part's review marked it **Met**), and **Final verification** passes: a build, the full tests and one review of the whole change on the combined code. A failure offers **Make a part to fix it**. A plan too big for one job, with two or more outcomes, offers **Split into parts** (each outcome becomes a part; the job itself never builds); plan review says up front "This is 3 parts…" and shows the parts it will make before you approve. A job in parts keeps the whole outcome's title; its plan is "Part 1 of N". Parts go at most three levels deep. A part split into parts of its own is complete only when they all are; a part waiting on its own job starts once that job's Part 1 is built. A part that can't be found stays listed (*This part can't be found*) and keeps the job open; parts that wait for each other, or for a job that doesn't exist, show *Can't start* with the reason. Parts keep their job's YOLO and *Use free AI only*. Home shows each job with parts as one row with a chevron ("1 of 4 required parts complete · 1 needs you"); open it for its parts in order, completed and archived ones included. It opens by itself when a part needs you, and otherwise remembers your choice; counts are of these groups. **Evidence and decisions.** A requirement is fulfilled when its part's review marked *every* one of the part's criteria Met (one of three isn't enough). If a part was set aside, its requirements wait for you: **Waive…** one (you say why; it stays on record and can be undone), or revise the plan so another part owns it; the headline says how many need a decision. A part that can't be found can be **Set aside on purpose…** the same way. Final verification needs proof each part's changes are in the combined code: a part whose branch was deleted counts only if its changes are found in the base branch (a squash merge) or you press **Part N was merged**. A passed check belongs to the requirements it checked: amend them and it runs again; a check from before this was recorded says so. A job too deep to have parts keeps what it left for later in a **Left for later** card: make each a separate job, or **Drop…** it with a reason. **On the job pages.** A job with parts builds Part 1 itself, so its Plan, Tasks and Changes cards say **Part 1 · Tasks** and so on: they're that part's, not the whole job's. A part's page says where it sits ("Part 3 of Lobby · in Multiplayer", each a link) and has a **From the job this is part of** card: the requirements it owns, and the non-goals and constraints from every job above it. **Related work** lists jobs linked to this one that aren't part of its outcome and never count in it, each with its state: a bug job made from a defect a Tests job found (**Found here** on the Tests job, **Found in** on the bug job; the Tests job never becomes its parent), a **Follow-up** (a finished job stays finished), and work that **Supersedes** it. **Create related job…** (in a job's More menu) opens New job linked to it. If that job isn't finished and could take parts, you're asked "Is this needed for … to be done?" before it's created: **Yes, it's part of that job** adds a new required part (your request becomes a new requirement on that job, marked as added by you, so its final verification runs again; a job without parts becomes its own Part 1 first, and the new part waits for it while it's being built), and **No, it's a follow-up** makes a separate job linked as a Follow-up. A finished job, a tests-only job, or one too deep for parts only takes follow-ups, and the page says why. **Make separate job** in Left for later is linked the same way. **Safeguards.** A job split into parts counts as done once its parts are and its final verification passed (it builds nothing itself), so work waiting on it starts. A completed job with parts can stay on Home for final verification after its parts are archived. A job explicitly set aside stays in Archived when all its parts are archived; if a part is still active, its archived parent can still appear above it. A job whose own Part 1 is built but whose outcome isn't can still take a new required part. A mockup-only or tests-only job, and any job under one, never gets parts that would change the product: what it leaves for later goes to **Left for later**, and a fix for it is a separate job. Final verification passes only when the whole-change review approves, finds no blockers, and marks every criterion Met: a verdict it can't read, a criterion it couldn't tell about or left out, all fail it, and the Parts section says which.
   - **Auto-Passing Lightweight Gates**: Small, low-risk, reversible slices with clean test cases and no manifest changes automatically pass the Intent and Plan gates (`auto_passed_gates: true`).
3. **Success Criteria, KPIs & Guardrail / Counter-KPI Metrics**:
   - Every feature spec includes explicit or implied `success_criteria`.
   - When an analytics or monitoring app (Mixpanel, Amplitude, PostHog, Sentry, Datadog, New Relic) is connected, `spec.kpi_metrics` ties those success criteria to a **Primary KPI** and at least one **Guardrail / Counter-KPI** metric (e.g., error rate, latency, or abandonment counter-KPI).
   - When no analytics app is connected, Orchestrator recommends setting up analytics/KPIs **once** and then stays silent on KPIs until analytics is connected in setup.
4. **Experience & Refine (`v0.1 → v0.2 → v0.3`)**:
   - When a build reaches `review-needed`, the Job page folds **Version history** (with **Assumed defaults** (only what the AI had to guess, each with a pencil button to change it) and **Undo iteration**) into the top lifecycle stepper, paired with a natural feedback prompt in the hero card.
   - Every reaction runs through a 5-way **Change-Impact Classifier** (`visual_or_copy`, `behavior_change`, `new_capability`, `fundamental_rethink`, `undo`), locks previously accepted criteria against regression (`locked_behaviors`), and triggers an **Architectural Refactor Guardrail** when three or more attempts really changed the same files (planned files, undone attempts and trims of unplanned files don't count; the job's version history says so in one line).
   - The **Analytics** page tracks the 5 **Intent-Convergence Metrics**: **Time to first experience (TTFE)**, **Time per feedback iteration**, **Iterations to acceptance**, **Rework & regression rate**, and **User interaction burden**.
5. **Lean LLM Execution & Prompt Guardrails**:
   - Plan quality checks (test cases, size budget, and vertical slicing) run together with at most **1 combined self-correction retry**.
   - **Unfinished planning.** Feature planning checks for an actionable task and a test or acceptance criterion before review. If a model gives an unusable plan or review, Orchestrator asks it once to correct the response, then can try one other available model allowed by the job. When a new-job run still cannot produce a plan or review, Home keeps the request and offers **Resume**, with the recorded error when available. The run output has the details. A genuine question about what to build still goes to you as a question.
   - **Senior Architect review.** Every feature plan gets a Senior Architect review, including small, grounded plans. The architect compares the original request with the job title, planned tasks and acceptance criteria, and flags missing or different outcomes. This adds a model call; the review can still miss a mismatch, so check the plan before approving it. Other job types use the existing risk-based review rules. The architect is a model from another family than the planner when a capable one is allowed. If it asks for changes, the plan is revised and reviewed again (YOLO does this by itself; otherwise **Approve** integrates the suggestions). In YOLO the architect's concerns are sorted: those a plan can fix (a missing or vague acceptance criterion, a test, a file) are corrected without asking you and the revision is reviewed again; notes that don't block never start a revision; something that has to happen outside Orchestrator (a key, an account) or a decision only you can make is not guessed at. A revision that fixes something earns another attempt; one that fixes nothing makes YOLO change its approach once (a focused edit of only what is still unresolved) before it gives up, so a job makes at most two automatic revisions. When it can't clear them the job page says which of three things happened. **Plan couldn't pass review** means the revisions didn't resolve the gaps: it lists what it tried and what is still unresolved, and **Retry planning** starts again from the latest plan and those findings (**Approve** still builds the plan as it is). **AI usage limit reached** means the improvements are known but no AI you allow had usage left to apply them: nothing is lost, and **Retry planning** applies them once an AI is available (an earlier limit error doesn't hide a review that finished since). **Question for you** appears only for a real decision, with its options, what each means and the recommended choice. A revision that would silently change requirements you approved is never made on its own. The plan card says what happened (*Senior Architect: Approved after one revision · gpt-5.5 · approved by the architect*). An approval covers the plan as it was approved: if its tasks, its requirements or the approved architecture change before it starts, it shows **Approve again** and won't start, here or on another computer, until you do.
   - **Each part knows what it's for.** The AI building a part, the one reviewing it, and the Senior Architect checking its plan are all told what the job above it owns, rules out and constrains, so a part can't quietly build something the job excluded. The architect also checks how a plan is split: every requirement owned by one part, each part with its own "done when", the order and the interfaces between parts, and complexity the request doesn't need. If you approved a plan over the architect's objection, the builder is told those concerns (don't make them worse) and the reviewer says whether the change did. A part missing its "done when", or waiting for a job that can't be found, says so in the Parts section.
   - **Architect checkpoints between parts.** In a job with three parts or more, whenever more parts have finished and others are about to be planned on top of them, the Senior Architect first looks at what the finished parts actually built (their code, summaries, files and reviews) against the job's requirements, what it rules out and the approved architecture. It answers **Proceed**, **Fix a finished part first**, **Revise the remaining parts**, **Needs evidence** or **Your decision**, with findings. Proceed changes nothing. A blocker holds only the parts it names from being planned (they show *Held*), and the job waits for you under **Architect checkpoint**: **Go ahead anyway…** (you say why; it stays on record) or **Revise remaining parts…**. Smaller jobs never get a checkpoint, and if no architect model is available, or its answer can't be read, nothing is held. Reviews now judge the change against the approved architecture too, the final check also looks for logic duplicated between parts and broken contracts between them, and a replan can't silently drop an approved requirement.
   - **A wrong approach isn't patched.** The reviewer separates code that's wrong from an approach that's wrong (duplicating something that exists, logic in the wrong layer, departing from the approved architecture). Code problems go to the automatic fix as before. A wrong approach goes back to planning instead of another fix of the same code: the job waits for you as **Approach needs re-planning** with the reviewer's findings, and **Re-plan with these findings** hands them to the planner (the new plan is reviewed and approved like any other). YOLO doesn't do this by itself: changing the approach is your call. When an architect checkpoint says a finished part must be fixed first, **Make a part to fix it** turns its findings into the new part's "done when" (so the fix is judged against them, not just a passing build), and the held parts wait for that part. After the architect has objected twice, the button says **Go ahead with this plan** rather than *Accept suggestions*.
   - **Questions that don't need you.** When the AI building a job asks something, Orchestrator first looks at what kind of question it is, in every job, not only YOLO: asking permission to carry on ("Should I proceed with task 2?") is answered "yes, carry on"; asking you to test something by hand is answered "carry on: Orchestrator builds and runs the tests, and writes what only a person can check in the summary"; a technical choice the code settles (which file, reuse the existing view or not) is the AI's to make from the code and the approved architecture. A decision that is high-impact or costly to reverse (pricing, privacy, security, a database migration, a public API) always waits for you, even in YOLO. Anything else waits for you as before, or is answered by YOLO. These answers are limited to 5 a job, never repeat (the same question asked again comes to you), don't count against YOLO's 3, and the job's questions show each one as **↪️ Answered without stopping** with why.
   - **Use free AI only for the whole project.** On **Configuration → AI tools**, **Use free AI only → Turn on** keeps the whole project on free models with one switch: every new job is free-only (the box on New job is ticked and locked), a job's **Job settings…** can't turn it off, **Ask AI** offers Free only, and job chat and the architecture alignment check use free models. Jobs made before keep their own choice. Whatever the switch, a free-only job stays free all the way through: its plan review, checkpoints, final check review and chat, and a report-only request from a free-only New job opens Ask AI on Free. If no free model is ready on the computer, those steps say so instead of using a paid one.
   - When an AI tool reports that its CLI version is too old, Orchestrator tries its updater once and retries the model. It uses the installation's package manager when it can identify one. If an update fails or the installation cannot be identified, the run explains what happened and tries other allowed models. Ollama on macOS may need a restart to apply its downloaded update; a deactivated hosted model must be restored by its provider.
   - **Unexpected task growth.** Before starting the next task, the Senior Architect can inspect the task commit and confirm that the remaining work fits the approved plan. If that check is unavailable or needs your judgment, the job pauses.
   - **It carries on instead of stopping.** Orchestrator, not the AI, decides when work is done: from the build, the project's tests and the task's acceptance criteria. If the builder leaves the task unwritten or identifies an unmet acceptance criterion after editing files, it's told why the task isn't done (with the reason it gave) and carries on, up to 2 more times; the AI is asked to say exactly why if it stops early ("stopped because"). Only then does the job wait for you, and the message says how many times it was asked to carry on and its reason. It isn't retried when the AI said its file edits were blocked (retrying can't help), in a fix attempt, or when another computer built it.
   - **Notifications say what was reached.** A part that's built notifies **Part 3 built** with how far its job is ("Multiplayer: in progress · 2 of 5 parts complete") and a reminder that the job isn't done until all its parts are; a job with parts whose own first part is built says **Part 1 built**; a job without parts says **Ready for review**. Only a passed final check says **Outcome verified**, and the job then shows that instead of just *Completed*; a failed one says **Final check failed** with why. A part waiting for review says it's one part of its job. Push notifications to phones and the webhook say the same.
   - **How jobs are running** (a fold at the bottom of **Activity**) adds up, over every job here: questions answered without stopping, answers YOLO gave, your own answers and approvals, times a builder was told to carry on, plans the Senior Architect reviewed twice, outcomes verified and final checks failed, the typical time from a job's creation to its verified outcome, and your typical interventions per verified outcome (across the job and its parts). It's read from what the jobs already record: nothing extra is stored and no AI is asked.
   - Small cohesive tasks touching overlapping files ($\le 4$ unique files) batch into a single builder pass; failed builds capture output on the first run and extract compiler/test errors deterministically (including MSBuild `error :` diagnostics, ignoring `Passed! - Failed: 0` lines); UI screenshot instructions only appear for UI-touching tasks or configured `ui_review` projects; and visual/copy or undo refinements skip redundant post-job PRD update LLM calls.
   - Each task's **Details** say where it would run best (**Where it runs**) and why your other computers were left out; a job that isn't a plan shows it under its status. **Settings → Machines → Where work runs** chooses **Off**, **Explain** (the default: it only says so) or **Act** (a task goes to a computer whose **Runs AI tasks** box is ticked when it would clearly finish sooner there, and comes back checked). The same card sets **Checks** to **Measure** or **Use helpers** for extra checks marked **Can run on another computer** on the Tests page.
   - The Analytics page's **Work across computers** card shows whether it pays off: time to a passing result, waits for the project folder, tasks on other computers and what moving one costs, guardrails (work sent elsewhere that had to run again here, results that wouldn't apply, full disks, plans that passed task by task but not together, review findings left for you, and computers you said felt slow: **Settings → Machines → Felt slow just now**), how far off the estimates have been, what **Act** would have changed, each model's first-time pass rate, and in **Trial** mode (half the jobs act) the two halves side by side.
   - A plan of several tasks is checked once more as a whole: once every task has passed, the build and the project's full tests run on all of them together (tasks can still break each other). If they already passed on exactly this code, nothing runs twice; if they fail together, the usual fix attempt starts on the combined code.
6. **Resilient AI Sign-In Fallback & Streamlined Workspace**:
   - When a job's models fail and Orchestrator picked them, it continues through eligible models that are ready on the same computer, up to 20 additional candidates. When you chose the list yourself, no model outside it is used. It logs each attempt and skips tools whose authentication was rejected. Builder and debugger fallbacks must be able to edit files. Free-only runs stay on free models, and individual model availability probes do not use fallback. If several models return the same error, the summary shows the error once and points to the run output for individual attempts.
   - `.NET` test auto-detection (`dotnet_test_projects`) skips projects that enforce external MSBuild `-p:` properties so bare `dotnet test` commands stay green.
   - Failure heroes include a one-click top-right log-copy icon (`#i-log`), Run pages place rerun (`#i-refresh`) and share-log (`#i-share`) icons in the upper-right header, Documentation **Gaps** offer a **Fix** modal (Use AI, Write manually, or Import file), and AI Tools starts fully collapsed with background-only capability scanning.

## Troubleshooting

Run both checks first:

```bash
orchestrator check
orchestrator check-config
```

Common issues:

- `orchestrator: command not found`: install the package in the active Python environment or use the virtualenv's `bin/orchestrator`.
- `orchestrator: command not found` after `pipx install`: run `pipx ensurepath`, open a new terminal, then retry.
- `Configure xcode_project, xcode_workspace, or build_command`: run `init` from the Swift project root or set `build_command`.
- `scheme is required`: set `scheme` in `.orchestrator/project.json`.
- `No AI providers found`: authenticate a provider CLI or export a supported API key.
- SSH worker is `NOT READY`: run `orchestrator worker-install --machine NAME`, then rerun `worker-check`.
- Remote worker imports fail after package changes: rerun `worker-install` to refresh the source copy.
- GitHub actions fail: install `gh` and run `gh auth login`, or set `"code_host": "git"` to work without GitHub ([Code hosts](code-hosts.md)).
- `orchestrator logs` reports `Sentry refused the token (403)`: the token lacks `org:read`, `project:read` or `event:read`. Create a new one and rerun `orchestrator logs setup`.
- `No app sessions found`: the build predates remote logging, the app was never opened, or it is an App Store build (errors only). Open the app, wait a few seconds, and retry.

## Generated Ignore Rules

`orchestrator init` writes `.orchestrator/.gitignore`:

```gitignore
jobs/
logs/
output/
state/
*.pyc
__pycache__/
```

This lets the project commit orchestrator config while keeping runtime output local.

## Suggested Project Docs

The setup checker looks for grounding docs that help AI agents work consistently:

```text
AGENTS.md
docs/architecture.md
docs/coding-standards.md
docs/build-test-commands.md
```

You don't write `docs/architecture.md` by hand: the Architecture section of the Product page writes it when you approve or skip. The setup checklist's recommended **Choose or describe the architecture** item takes you there, and counts as done once the project has an approved architecture or a working assumption.

Minimal `AGENTS.md` snippet:

```md
# AGENTS.md

Use `docs/build-test-commands.md` for canonical validation commands.
Prefer minimal, reviewable diffs.
Do not commit secrets, generated runtime logs, or unrelated changes.
Run `orchestrator check-config` after changing `.orchestrator/project.json`.
```

## From a request to a verified app

Use **Add computer** on Computers to connect a machine. On the product card, use the main action to start work. The menu holds the other ways to start.

### Choose a model and architecture

The model picker separates local Ollama models from remote providers. It checks the configured server for installed models and compares candidates with the machine's memory, memory pressure, task and context size. Installed models get priority. A recommendation does not give a model the ability to edit files or run commands.

Each architecture option carries its own language, framework and build and test commands. Choose **Work out details** to expand an alternative. If the AI returns a different option or design system, the page warns you and asks for confirmation before approval.

For an interface, review the proposed design system alongside the stack. For example, an Android app might use Material and an iOS app might use native controls. A game can use custom controls. A service with no screens can omit a design system. The planner, builder and reviewer use the decision for UI work. Your explicit instructions and supplied designs take priority.

### Understand the completion decision

New projects select checks from the files the builder creates. A web app can require ESLint, Prettier, TypeScript and Playwright. Other supported stacks have their own checks. Imported projects keep their existing settings. On the Tests page, review suggested checks and select the ones marked **Require** to enforce them after each job. Install their tools first. YOLO keeps required checks in force.

After a successful build, look in the job's review report under **Completion checks**.

- **Intent** explains how a changed file supports the requested behavior, including approved changes to the request. Each part is judged within its scope. The final review checks how the parts fit together.
- **Design** compares UI changes with the design guidance and records any justified exception.
- **Visual** requires a current screenshot for a UI change. Orchestrator tries a branch preview or a detected device. If capture fails or automatic review is off, verification stays incomplete. Enable UI review, check the preview and retry.
- **Behavior** uses named passing tests when required checks provide structured reports. New web and Python projects collect these through Playwright and pytest. Give each test a descriptive name tied to the requirement. A missing citation calls for another verification pass.

For example, if you ask for a bill splitter that includes the tip, a calculator that divides only the subtotal can pass its own tests. The reviewer should identify the missing tip in the calculation and request a correction. If the reviewer cannot tell, verification stays incomplete.

For a confirmed mismatch, inspect the cited file or screenshot and the requested fix. For missing evidence, retry verification. For a missing screen, check the capture target, start the current build and rerun UX review before retrying verification. A changed request needs a fresh review. A review is an assessment of the available evidence, not a guarantee that every interaction was exercised.

### Choosing a free model for a job

Use **Free AI only** to limit work to zero-cost routes. Check **AI tools** on the computer that will run the job. A model in the catalog may still require a connection or have exhausted its allowance. The web server checks the model cache every 90 minutes and refreshes it once it is over three hours old. A successful provider listing takes models it no longer offers out of automatic selection. If a provider cannot be reached, the last successful list stays available.

| Model | Free access through | Suggested use |
| --- | --- | --- |
| GLM 5.3 | OpenRouter | Planning and complex code |
| INTELLECT-4 | OpenRouter | Reasoning and review |
| Nemotron 3.5 Super VL | Zen or OpenRouter | Screenshot review |
| Flint 1.1 | Zen or OpenRouter | Coding and fixes |
| Nemotron 3.5 Lightning | Zen or OpenRouter | Routine implementation |
| DeepSeek V4.1 Flash | Zen | Review and coding |
| MiMo V2.6 Flash | Zen | Implementation |
| Gemma 4 31B IT | OpenRouter | Review and image input |

These are starting points. The installed OpenCode CLI determines which routes it offers. To add a second allowance, connect OpenRouter on the machine and refresh the model list. A Zen quota failure skips other Zen models and allows an eligible OpenRouter route within the job's model choices. If there is no eligible alternative, the job can pause until capacity returns. A second model on the same provider may share the exhausted allowance.

OpenRouter routes must end in `:free`. Zen routes must end in `-free` or be Big Pickle. A free trial or a provider's limited monthly credit does not qualify a billed endpoint. Google AI Studio and GitHub Copilot connections do not change this rule. Groq is excluded from automatic routing and recovery suggestions. Local Ollama remains available for compatible work. Direct Ollama cannot run shell commands or edit files.


### How builder recommendations learn

A complete independent benchmark can break close ties after five results across at least two different prompts. Matching the request matters most. False completions lower the score. Faster successful builds earn a small bonus. Local model suggestions also take available memory, disk space and observed speed into account. Running the benchmark uses free provider quota and requires a connected computer.
