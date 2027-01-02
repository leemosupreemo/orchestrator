# Orchestrator User Guide

This guide covers using Orchestrator with supported project stacks. Swift and Xcode support is the most mature; support for additional languages is in beta.

If you are new to Orchestrator, start with [Getting Started](getting-started.md) for the short overview and first-run path.

## Install

Quickest, on your Mac: one command installs what's missing, installs Orchestrator, adds the computer to your account and starts it at login (see [Web UI](#web-ui) for what that gives you):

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
- AI providers: at least one of `codex`, `antigravity`, `claude`, `opencode`, `ollama`, `muse` (Meta Muse Code, using `MODEL_API_KEY` / `META_API_KEY` for `muse-spark-1.3` and `muse-spark-1.2`), or matching API key configuration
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

## Trying Setup From Scratch

To go through first-time setup as a new user would, as often as you like, without touching your own setup:

```bash
orchestrator sandbox            # opens the web app as on a brand-new Mac
orchestrator sandbox --sample   # ...with a small sample git project to try "Add existing" on the Projects page
orchestrator sandbox --reset    # start over from a blank slate
orchestrator sandbox --wipe     # delete it
```

It runs the web app the way the Mac app does on a first launch: no project yet, so setup asks for one. It uses a throwaway home folder at `~/.orchestrator-sandbox/<name>/home`, so projects, settings, sign-ins and anything setup installs (OpenCode, for example) stay there. It also can't see the AI and developer tools you've installed, so setup installs what it needs from scratch, as on a new Mac. `--keep-tools` lets it see them. Use `--name` to keep several sandboxes, for example one per scenario. It runs on port 8799, so the browser's sign-in for it is separate from your real one. Stop it with Ctrl+C; running the same command again carries on where you left off.

Not isolated: the macOS Keychain, where Claude Code and GitHub's `gh` keep their sign-ins, so those may already show as signed in. An installer that starts a login shell can also see `/usr/local/bin`.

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

### Importing an Existing Project

To bring an existing project under Orchestrator in one step — detect the stack, write config, generate starter docs, and optionally draft a PRD from the code — use `import`:

```bash
cd /path/to/YourProject
orchestrator import              # full flow with PRD drafting
orchestrator import --no-prd     # config + docs only, no PRD
orchestrator import --check      # also run orchestrator check afterward
orchestrator import --force      # overwrite existing config and docs
```

`import` supports the same stack detection as `init` (Swift, Xcode, SPM, Python, Rust, Node, Go, C#/Unity, etc.) and passes the detected build/test commands through. When a PRD is drafted, the model analysis runs as a background task that you can review and accept from the Product page or via the CLI diff.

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

Use `build_command` and `test_command` when a project needs custom build/test commands instead of the generated `xcodebuild` defaults or auto-detected stack commands (`detect_project_stack`: SwiftPM, npm/Node, Python, Go, Rust, Gradle, Unity, .NET). If neither `.orchestrator/project.json`, `docs/build-test-commands.md`, nor stack auto-detection provides both commands, the setup checklist and job preflight checks direct you to Onboarding checklist (`#/checkup`).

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

Run validation after edits:

```bash
orchestrator check-config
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

On **Tests**, expand **Test settings** to see the **Default test command**, such as `npm test`. When Orchestrator finds runnable tests, **Run all tests** starts the default test run. A configured command alone does not mean the project has tests.

**Test frameworks & tools** appears when Orchestrator recognizes a relevant framework or tool. **Detected** means it found evidence such as a test import, package dependency or test command. Expand the row to see the evidence. A dependency alone does not guarantee that the tool is installed or that tests are ready to run. **Suggested** means the tool fits the project, such as Vitest for Vite. Mixed projects can show tools for more than one language. Suggestions never install anything automatically.

To run a separate command, such as a linter or integration test, expand **Set up additional checks** and choose **Add check**. Choose whether it runs after each job, nightly or manually. Once configured, **Additional checks** shows each check’s schedule and latest result. Expand **Command** to see what it runs. **Run** starts that check alone. If a requirement is missing, resolve the listed problem and choose **Check requirements**. Owners can edit or remove a check from its **⋯** menu.

A check included in the default command uses that result and has no separate **Run** button. A check marked `required` always runs separately.

The **Delivery** page has **Delivery setup** (the gear icon) for the Android and web options below.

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

**Suggested test setup.** When a project is added, Orchestrator looks through it (it never runs anything) for tests it can use: .NET test projects anywhere in the repository (a Unity client with its protocol tests next to it), and scripts in `tools/`, `scripts/` or `ci/` named like tests or checks (`test-*`, `check-*`, `verify-*`). The **Tests** page shows the suggestion count under **Additional checks**. If no checks are configured, expand **Set up additional checks**. Choose **Review** to see them all: each has a plain name, when it runs, what it requires, and an **i** that explains it, with the command under **Technical details**. Only your project's own automated tests start ticked. **Add selected checks** saves your choice, and the line goes away once nothing is left to add. You can also use `orchestrator suggest-tests` and `orchestrator suggest-tests --accept all`. `orchestrator check-config` also points at the tests it found when no test command is set.

- Found .NET tests become the main test command, which runs after every job.
- Scripts only ever become **By hand** commands, and any that use Docker get `docker` as a requirement.
- A script that looks like it connects to a server (it names an address and opens a connection, or has "live" in its name) says **Be careful** and why, is not ticked, and is never included in `--accept all`. Make sure it points at a test server before you accept it.
- **Unity batch checks** are found too: static no-argument methods in a Unity project's `Editor` folders that exit the editor themselves (`EditorApplication.Exit`) and are named like a check (`Validate`, `Verify`, `Check`, `RunBatch`, in a class named like a verification). They are suggested as **By hand** commands marked **Be careful**: a Unity batch run takes a while, can change project files, and needs the project closed in the editor, so "accept all" never includes them. Methods that build or import things aren't offered.
- **Code quality checks** are detected from existing project tooling (`ruff.toml` / `[tool.ruff]`, `.flake8`, `pyproject.toml`, `package.json` `lint` script, ESLint, `tsconfig.json`, Biome, `.swiftlint.yml`, `Cargo.toml` Clippy, `go.mod` `go vet`) and offered as **Every job** (`per-job`) commands with `new_violations_only: true` so only newly introduced violations block a job.
- Skipped: Unity's `Assets` folder, build output, and other repositories cloned inside yours.

Run the ones that don't run with a job by hand with `orchestrator run-tests` (the `manual` tier), `orchestrator run-tests --tier nightly`, or by name: `orchestrator run-tests server`. Logs go to `output/manual-tests/<time>/`. The exit code is 0 when everything passed, 1 when something failed or timed out, and 2 when nothing could run (blocked, unknown name, or none configured).

`backend_test_command` is the same thing for a single command, named `backend`. Never point a `test_commands` entry at a live server or a shared database: a job may run it at any time.

### Measure verification time on one computer

On the Tests page, edit two to eight adjacent per-job extra commands and tick **Can run on another computer** (`"parallel_verify": true` in `test_commands`). Then, under **Settings → Machines → Where work runs**, set **Checks** to **Measure** (`verification_mode: observe` in `.orchestrator/project.json`); it's refused, with the reason, until such checks exist. Choose checks that can each run from a clean checkout and depend only on the candidate source and their declared prerequisites. Keep coverage in one place if a check is already part of the main test command.

Run `orchestrator check-config` and then run a job. After the main build and tests pass, the extra checks run in their configured order on the job's computer. Each invocation writes a local JSON record at `.orchestrator/output/<job-id>/verification/<invocation-id>.json` under the default runtime directory. The record gives the pair's elapsed time and each check's duration, status, retry information, and any missing prerequisite. If testing is skipped, only explicitly required checks run.

The default mode is `off`. Observation keeps the existing test verdict rules, including how blocked extra checks are reported.

To make a per-job extra command mandatory in any verification mode, add `"required": true` to that command in
`test_commands`. A blocked or failed required check prevents verification, even if the builder says no tests are needed.
If `results` names JUnit or TRX files, the command must produce a current readable report with tests and no failures or
skips. Common Python and .NET test summaries also report skips when available. A planned test case may name existing
required per-job commands in its optional `checks` list; each must produce a current JUnit or TRX report, and the case's
assigned qualified tests (suite and method) or suites must be reported as passed. An absent, optional, or unrelated command
cannot satisfy that mapping.
A required check fails on any skipped test unless the entry lists it in `optional_skips`: full test or suite names, written
as an assigned test is (`"suite.LiveTests"`, `"Core.Saves.test_live"`), for tests that legitimately skip on some computers
(live models, a missing device). The check's report must name its skipped tests, so `optional_skips` needs `results`; a skip
the report doesn't name, or one the list doesn't cover, fails the check and the failure names the test. Optional skips are
still listed in the check's result, and a check that only skipped has verified nothing and fails. A test assigned to a
requirement must still pass, whether or not it is listed.
Commands without structured reports can only be judged from their exit status and recognized output, so configure results
for checks whose individual execution must be verified. Run `orchestrator check-config` after editing the configuration.
A job records the build, test and check setup it was verified under. If that setup changes afterwards (a check is added,
made required or edited, or the build or test command changes), manually completing or merging the job is refused until
its checks run again. A job already completed or archived is history and is left alone. An active job whose evidence was
recorded before setups were recorded is refused the same way when required checks apply to it, and the missing record is
never filled in for it; when no required check applies, the ordinary rules decide. A project configuration that can't be
read authorizes nothing. Which checks are mandatory is decided in one place (`test_commands.is_mandatory`): a check marked
`required`, or, in assist mode, one of the split (`parallel_verify`) checks. A required check that has no result after the
checks run fails the job; it can never pass by being absent. A required check whose environment is unavailable is not a
failure of your code: the job keeps its work, says which check could not run, and waits for **Verify**, which
runs the build and checks again without planning, building or fixing anything.
A plan's test case can name only a required check that writes a JUnit or TRX report. Other names are removed when the plan is
saved, and **Plan notes** (**Plan details** once building starts) says which. If one is found later, the job waits in the same way and no AI fix is started: edit the test
case's **Required checks**, then **Verify**.
The project's own test command follows the same rules with what its output can show: a run that only skipped tests verified
nothing, and when planned automated cases depend on the run any skip fails it, because the output names no tests that could be
shown optional. To allow a skip there, run those tests as a required check with a JUnit or TRX report and list them in `optional_skips`.
Skips elsewhere are allowed and noted in the job's technical details.

**Tests that were already failing.** When a job's tests fail, Orchestrator runs the same tests once more on the commit the job
started from, in a separate copy that is deleted afterwards. A test that failed there too, for the same reason, isn't the job's to
fix: the job carries on, no AI is spent on it, and the job says **1 test was already failing before this job** and which. If the
job broke something as well, the fix attempt is told which tests to leave alone. This never applies to a bug fix, a job about tests,
a test the plan relies on, or a test file the job changed. It works with unittest, pytest, Jest, Vitest and Node's test runner, run
directly or from a `package.json` script, when the tests take under 10 minutes; anything else fails the job as before. That includes
a command that chains several tools or stops at the first failure, because some tests may never have run.

Only ten of an architecture's (up to thirty) invariants are shown to a planner or builder for one request. They are the ones
sharing the most words with the request and the files its plan names, in the order they were recorded, so a late invariant
reaches the change it governs.

A job page shows its verification in one card under the headline, as one of **Verified**, **Checking** (Orchestrator is
checking, or retrying by itself), **Tests failed** (**Fix issues**), **Verification incomplete**, **Verification blocked** (a
required check's environment is unavailable; resolve it, then **Verify**), **Verification outdated** (the code,
requirements or checks changed; **Verify**) or **Decision needed** (what you must decide and what each choice
costs). While work is left it says **Not started**: checks run when the work is
finished. It says **Checking** only while a run is building, testing or reviewing the finished work, not while it does something
else, such as opening a pull request. The highlighted phase at the top shows **Planning**, **Execution** or **Verification**.
The checklist counts requirements done and remaining, with waived items counted separately. A check mark means verified.
An open circle means pending. Failed and blocked items appear first. Passing tools alone do not prove a requirement.
Open one for its acceptance criteria and the evidence for each; it passes only when all of them do. **Passed with waiver**
means the rest passed and you waived a condition, which was accepted without being verified. What the last review said
about a waived condition no longer holds the job; anything else it raised still does, such as changes it asked for or files it
didn't read. An acceptance criterion from an older
plan that doesn't clearly belong to one requirement gets a line of its own. A finished job also lists its
**Known limitations**: what passing doesn't prove. What to do next is at the top of the page, not here.
Orchestrator's own notes to the AI, such as what to try differently after a stalled attempt, are never requirements.
If the project's test settings change while a job is open, the job stops and asks, showing the old and new values: keep them by
saying why, or answer **revert**. Setting the test command Orchestrator already picks for the project, where there was none, doesn't stop it.
Test names, commands, execution machines, skipped-test declarations, evidence and logs are under **Test results and evidence**, which
also says when a required check passed on its exit status alone because it has no `results` report to show which tests ran.
A final verification whose review failed to run is retried once automatically, ten minutes later, and checks that were run
under a setup that has since changed are rerun once by themselves before the job asks you, both before you are asked.
For a bug fix the details also say how its reproduction stands: reproduced before the fix, verified after the fix (the test
passes now, but nothing shows it failed first, and it is never called a reproduction), unable to reproduce or not applicable (the
plan states why, with `reproduction` and a reason, instead of a regression case).

A job planned with test cases must still account for every acceptance criterion when it is completed or merged: each
criterion listed in some case's `covers`, and each automated case with `tests` assigned. This is judged on the plan as it is
then, so a plan approved with "Test cases need attention", or edited or re-planned since, cannot complete until **Edit plan**
fixes its cases. A bug fix must also keep its reproduction: at least one automated case with purpose `regression`, with the `steps` that make
the bug happen and the `expected` result. Without it the job cannot be completed or merged. Jobs planned without test cases are not judged. Only cases tied to a required check, through `checks`, are
proved to have executed; for the others the mapping shows the assigned test exists, and the project's tests passing is the
evidence they ran.

For a multi-task job, a task with a narrower test command can defer the project-wide suite only when its planned cases
are backed by passing required-check reports and the task is not high risk. Other tasks retain the full-suite check.
Orchestrator still runs the combined project verification after the tasks; release checks remain the project's configured
release process. Reusable verification is bound to the code, project configuration, planned outcomes and check definitions.

### Try assisted verification

Set `verification_mode` to `assist` to make the opted-in checks required. They run even if the builder skips its main test command. If a required check cannot run on either computer, the job reports it in the test log and remains unverified.

Set **Checks** to **Use helpers** (`assist`), and on **Settings → Machines** tick **Runs checks** for an enabled SSH worker (`"verification_helper": true` in the owner's `.orchestrator/config/machines.json`) (add `"takes_jobs": false` if it should never be handed a whole job). The runner considers every opted-in helper the job allows, places each check on this computer or a helper to finish soonest, and asks each helper it chose for a lease first: a helper that refuses (short of memory, disk or cores, or its role on the Computers page says no) keeps none of the checks, which run here instead. Helpers work through their checks at the same time as this computer, each in a copy of the project it keeps between checks so builds stay incremental. The helper needs Orchestrator on its SSH shell's Python path, access to the same Git origin, at least 1 GiB free on the repository and temporary checkout volumes, and matching opted-in command definitions in its local project configuration. A helper can run checks without any enabled AI models. Run `orchestrator check-config` after changing project settings.

Speed-based placement learns by itself: every time the opted-in checks run, in observe or assist mode, here or on a helper, their durations are added to the owner's `.orchestrator/config/verification-timings.json` under the computer that ran them (the newest 20 per check), with each helper's setup and round-trip time as `setup`. You can also seed it by hand, for example after a calibration run, in this format: Use each machine's configured name and replace the example digest keys below with the two digests from the observation records. Values are lists of elapsed seconds. Include a helper `setup` list for the cost of preparing one candidate on that machine.

```json
{
  "local": {
    "first-check-digest": [58, 60, 61],
    "second-check-digest": [58, 59, 60]
  },
  "air": {
    "first-check-digest": [62, 65, 67],
    "second-check-digest": [47, 49, 50],
    "setup": [5, 6, 7]
  }
}
```

Each estimate needs at least three samples. The owner dispatches for speed when the predicted saving exceeds both 10 seconds and 10% of the local pair time. A uniquely capable helper can run a required check without calibration. The run log records the placement and any fallback. A dirty shared checkout uses local checks. Job-owned worktrees can send their uncommitted candidate when they started clean.

To return to observation, set `verification_mode` to `observe` before the next job starts. Use `off` to disable measurements as well.

The Pro-to-Air pilot still needs live validation. See the [two-Mac verification implementation plan](superpowers/plans/2026-11-21-two-mac-verification.md).

## Configure AI Providers

**Speed vs AI usage** (on the AI tools page, under the role models) decides which tasks of a plan may use a cheaper model: **Finish fastest** uses the Builder for every task, **Balanced** (the default) gives small tasks to a free or lower-cost coding model, and **Save AI usage** does the same for medium tasks. Risky work (sign-in, payments, privacy, data formats) and work that needs strong reasoning always uses the Builder, and only models whose tool can edit files are used to build. So a cheaper model isn't left to work out the design, the planning AI writes exact steps for each task that isn't large: what to change and where, what to copy, what to avoid and how to check it. They are part of the plan (no extra AI call), folded under the task as **Steps for the AI**. Editing the task by hand removes them, because they were written for the task as it was.

On **Manage AI tools**, **Connect** shows a guided checklist for Claude, Codex and Antigravity. It installs the tool if needed, prepares user-local Node.js/npm for Codex when missing, and shows the browser approval link and any code. Installer terms require your explicit agreement. When it is time to sign in, the checklist steps aside and the dialog shows only what to do: **Open sign-in** (or **Copy link** to sign in on another device), then either enter the approval code it shows, or, when the tool gives you a code back (Claude's does), paste it into the box and press **Submit code**. No terminal is involved. When the installer asks you to agree to terms, the question is shown above **Agree and continue**. Closing the dialog keeps the sign-in running under Running now; its terminal there answers anything else a tool asks.

**Keeping the AI going.** Two things stop an AI partway, and Orchestrator handles both:

- **It stops to ask.** In a YOLO job nobody is waiting to answer, so when the planner or builder asks a question, Orchestrator answers for you: decide from the product requirements, the architecture and the code, prefer the smallest change, note the assumption, and carry on (a "should I continue?" is answered "yes, carry on"). It does this up to 3 times a job; after that the job waits for you, so an AI that keeps asking can't loop. You can always tell: the job says **🤖 Answered for you** with how many, and its questions list each one as **Answered for you (YOLO)**, never as yours. The run log shows it as it happens. Jobs that aren't YOLO still wait for your answer, except for questions that don't need a person (asking permission to carry on, asking for a manual check, a technical choice): those are answered in any job, and a high-impact or costly decision always waits for you, YOLO or not.
- **It runs out of usage.** When a tool says its usage limit, quota or credits ran out (or it's rate limited), Orchestrator sets that tool aside for every job until the reset time it gave (an hour if it didn't say, a few minutes for a rate limit), and a Claude or Codex limit covers all of that tool's models, since it's the account's. OpenCode and OpenRouter run many companies' models, so a passing rate limit there leaves out only the model that hit it. OpenRouter's free daily allowance covers all its free models and is back at midnight UTC. A free-AI job tries every free model it may use before it stops, including ones connected after it was created unless you chose its models yourself. For a review, a model on this computer that can't open files comes last, and Orchestrator looks up the files for it. If all of them are out, the job says **AI usage limit reached** and resumes when the first is back. Home then says the plan above the jobs: when work resumes, which AI is back first, and which job goes first (the one closest to done). "Around" means the service didn't say when, so the time is an estimate. Jobs go on within seconds of an AI returning, or of you connecting another one, as long as this computer is awake with Orchestrator running. A job that finds the AI still out tries again after 5 minutes, then 10, 20, 40 and at most an hour. You are told when work restarts, and not about each try. A job that a limit stopped during a build before the December 30, 2026 update doesn't restart by itself: tap **Resume** on it once. The job carries on with the next allowed model, which is told another model started the work and to pick up from the files with `git diff` rather than start over. If every available model hits a usage or rate limit, Orchestrator pauses the job with a usage-limit blocker showing when it resets (and why each tried model failed) and **automatically resumes the job** once the reset time passes. Once the reset time passes the tool is back in rotation by itself. **Manage AI tools** says which tools are out of usage and until when.

- **Only the strong AI ran out.** The job keeps going with what the others do well. It builds the tasks a lighter model can handle and saves the rest: large tasks, risky ones such as sign-in or payments, medium tasks when only the lightest models are left, and tasks that build on any of these. When only saved tasks remain, the job says which AI it is **Waiting for** and when that AI is back, and goes on by itself then. If you would rather not wait, tap **Resume** and the AI that is available builds them. The task being built when the AI runs out is finished by another model, so nothing is left half done. A task is never saved for more than a day, on **Finish fastest**, or when another AI you allowed is just as strong, and a free-only job waits only for free models.
- **No allowed AI can do a step.** Some models can't change files, run commands or look at images. Orchestrator doesn't send them that work: it uses another model the job allows. If none can, the job says what's missing and what would help, such as signing in to a tool or allowing a model. Tasks that don't need it carry on, and a free-only job is never moved to a paid model.

YOLO decides who answers questions. It doesn't let an AI change more: an AI may write in the project only while building or debugging, whichever AI it is. See [Security](security.md#what-ai-agents-can-do).

On Home, a job that waits for you has a slim coloured edge: amber for a decision or an answer, red for something that failed, green for work ready to review.

**YOLO and Free AI only** (on **New job**, one choice per job)

- **YOLO** lets the job plan, build, test and review automatically. Manually paused jobs stay paused.
- **Free AI only** limits model choices across the project, including existing jobs, Ask AI, job chat and architecture checks. A model request already in progress can finish. If no free model is available for the next request, the job waits or reports the blocker. Turning this off restores each job’s saved choice.

Choose **Create → New job** and select a project in the heading. The current project is selected initially. Use the **YOLO** and **Free AI only** switches to adjust the defaults for this job. You can also change them later from the job’s **⋯ → Job settings…**. Home has no project-wide switch for either, and a job has no Settings page. A project requiring free models locks **Free AI only** on. Enabling YOLO on an existing job can approve and start a ready plan immediately. Missing prerequisites and permissions can still stop progress.

In **AI providers & models**, expand a supported tool and open **Advanced settings → Auto-approve commands**. This controls whether that tool can run commands without asking, including on jobs with YOLO off. YOLO can prefer a tool that already has permission. It never changes those permissions.

**Which setting wins?**

- **I want to review one plan myself.** Choose **YOLO → Off** on **New job**. Other jobs keep the project default or their own saved choice.
- **I turned off Free AI only, but my job still uses free models.** A job created while the restriction was on saved that choice. Once the run finishes, open the job’s **Settings** and choose **Free AI only → Off** to allow paid models.
- **I want to know what a past run used.** Open **Run info** for its launch settings and models. Changing YOLO or Free AI only on Home doesn't rewrite what a past run used.

**Jobs, tasks and runs.** A **job** is the outcome you want. A **task** is a step needed to get there. A **run** is one attempt at the work, and can involve one or more tasks. You manage jobs and tasks; Orchestrator decides the runs.

**Where the tasks stand.** A job's Tasks list says how far it is ("2 of 5 complete") and where each task stands: **Not started** (the plan isn't approved yet), **Queued**, **Running**, **Blocked**, **Failed** or **Complete**. What a task waits for is under its title, such as *After task 2* or *Waiting on required resources*. A task that waits is never dropped to make the job look finished: the job stays unfinished until every requirement is met. Open a task for its implementation instructions, what it is done when, the files it touches and the requirements it covers. Its number of runs opens **Job history** with only that task's runs, each with how the task went in it; the list there shows every run again, or another task's.

**Adding a task.** Press **Add task** and say what else needs to be done, in your own words. The AI first checks that the job needs it to be complete:

- **It does:** the job's plan is revised for it. The AI writes the task's instructions, files and completion criteria, and works out again what depends on what, which task covers which requirement and how it is checked. Finished tasks and earlier runs are kept.
- **It looks like separate work:** the plan is left alone and the job page says why. Choose **Add to this job anyway** or **Dismiss**.
- **The plan couldn't be updated:** nothing is changed and your words are kept, with **Try again**.

Adding a task never starts a run, not even on a YOLO job. A finished job's plan can't be changed: use **Reopen** to edit it.

**Diagnostics of a run.** A run's **Export diagnostics (JSON)** now has a `run_events` list besides its model calls: who took control of the job (`ownership_acquired`, `ownership_refused`, `ownership_released`, `ownership_lost`, with the run, computer and ownership number), which computer each task was handed to (`task_dispatched`), whether a parallel task's result was put into the project (`result_accepted`), set aside because it overlapped another task's (`result_deferred`) or could not be put in (`integration_failed`), and each task's recorded outcome (`task_attempt`, `task_stopped`). They are kept apart from the model calls, so a long run doesn't push them out. When you stop a job while parallel tasks are building, each task's run ends as **Stopped**, not as an unseen ending.

**What your AI tools can do.** Manage AI tools lists each installed tool's own slash commands, skills, plugins and commands, as the tool reports them on this computer (Claude Code reports everything it has loaded in the project; the others list their commands and the folders they keep custom commands and skills in). It rescans when you open the page and the last scan is over 15 minutes old, or on **Rescan**. A few of these are a button on a job, in its More menu, once the job has changes: **Code review by Claude** (`/code-review`), **Security review by Claude** (`/security-review`), **Code review by Codex** (`codex review`), and **Deep cloud review (Claude ultra)** (`/code-review ultra`, billed to your Claude account, so only the owner can start it, after a confirmation, and it opens in the run's terminal because Claude asks before it starts). A review runs on the job's branch in a scratch checkout, so your folder is never touched, and its text is saved with the job's documents. Each appears only when the scan found it and the tool is signed in.

**When a job stops because an AI tool's sign-in expired**, its failure card (titled *AI sign-in expired*) and job hero offer a **Sign in to Claude** button (or Codex, Antigravity or Pool, whichever tool the job was using). It opens the same guided sign-in dialog over the page without starting a separate job. As soon as sign-in succeeds, Orchestrator closes the dialog and **automatically retries the job** (or resumes any jobs waiting on that sign-in when signed in from Home's **Blocked** card or **Manage AI tools**).

The orchestrator can use model provider CLIs or API keys. The setup check looks for common CLIs and environment keys:

```bash
orchestrator check
```

Model definitions are bundled with the installed package. Registry sync is optional and only refreshes those defaults when a remote registry is available.
Live discovery can also query provider APIs from environment keys and can query Antigravity through the signed-in `agy` CLI; no `GEMINI_API_KEY` is required for that Antigravity path.

Practical options:

- Install and authenticate a CLI, such as `codex login`, `claude auth login`, or the equivalent command for your provider.
- Export API keys in the shell where the console runs, such as `OPENAI_API_KEY`, `GEMINI_API_KEY`, or `ANTHROPIC_API_KEY`.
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

On **Settings → Machines**, each SSH worker has three boxes, saved at once: **Runs checks** (`verification_helper`), **Runs AI tasks** (`task_helper`) and **Can be given whole jobs** (`takes_jobs`). A computer that should only help, never be handed a whole job, has the last one unticked (`"takes_jobs": false`): the scheduler passes over it and **Build the plan** doesn't count it. With `"verification_helper": true` it can run opted-in checks (see [Try assisted verification](#try-assisted-verification)), and explain mode weighs it for each task when its name matches the computer's name on your account. With `"task_helper": true` it may also run plan tasks for this project, with its own AI sign-ins, when `placement_mode` is `act` (below). If its SSH shell's `python3` is an old system one, set `"python"` to the Python Orchestrator runs on there (for example `/Library/Frameworks/Python.framework/Versions/3.13/bin/python3`).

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

### Draft project documentation

On the Documentation page, choose **Resolve → Draft with AI** beside a gap. For multiple plans, select one file.
AI reads project context and proposes Markdown using the default Ask AI tier and the project's Free AI only setting.
Answer questions, ask for revisions or edit the text directly. **Preview** shows the formatted document.
Only **Save document** writes the selected file. Cancel discards the draft. These exchanges stay out of shared
Ask AI history and create no job. Use **Set up** for product requirements and architecture.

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

- **On the job page**, the status card (`#job-hero`) surfaces the live run directly with **View progress** and **Stop** actions, the current `Now:` phase, the latest meaningful AI/tool activity line, and remaining disk space on the connected computer. The **Runs** card lists every run of the job, newest first, with what it did, how it ended and how long it took.
- **The job's stages show its runs.** The stage a run is working on says so ("Fix attempt 2 running"), a stage that took several runs shows how many, and the hero says which step the run is on. If a run fails before it can update the job, the job page says so and links to that run's log. When a job stops automatically (e.g. disk space, sign-in, or blocker), the status card focuses strictly on the stop reason and recovery action, while unanswered questions auto-expand in the **Questions** card marked **Paused: needs answer** (the job has stopped until you reply) or **Optional** (it hasn't), and `auto-answered` where YOLO replied.
- **On a run's page**, the line under the title says which job it belongs to and where it sits ("Run 3 of 5 of the job …", or "The only run of the job …"), with links to the runs before and after it. Back returns to the job.
- Runs are remembered after they end and after Orchestrator restarts, so a job keeps its full list.

**What a finished run's page says.** The card answers three questions from the top down, without opening anything:

1. **What happened?** One heading and one sentence. When something blocks the job, that is the heading (**Unity license
   required**, **Reference missing**). Otherwise it is how the run ended: **Stopped by you**, **AI usage limit reached**,
   **Connection lost**, **Build failed**, **2 tests failed**, **Verification blocked** or **Run interrupted** (it was cut off, for
   example by a restart; when no error was recorded, it says so). A run that got the job to review says what it built, such as
   **1 task built**, and names the tasks. Something to set up is amber; a build or tests that really failed are red.
2. **Is my work saved?** **Your changes are saved** appears when the job has recorded work.
3. **What do I do next?** The job's own next step, as one main button: **Fix issues**, **Resume job**, **Try again**…

Under the button is one closed section, **Run details**: the computer, how long the run took, the models used and skipped,
disk space and the technical error text. Open **Run info** to see **YOLO** and **Free AI only** as recorded at launch. Older runs without a record omit these values. Change them for new jobs on Home or when you start a job.

An older run, or a run of a finished job or one on another computer, never offers the next step or the settings. It shows
**Job now** with where the job stands, and one button: **View progress** (**Job now** then links to the job), **Open job** or **Open remote job**. A run that
belongs to no job still offers **Run again**. The page re-reads the job about every 10 seconds, so the card always matches it.

### The job page

The page is what needs you now: the status box says where the job is and holds its one next step (Approve, Merge &
complete, Run fix…), and Verification says what is checked. The rest is on pages of its own, listed below with where each
stands. **Back** returns to the job.

- **Plan**: the brief, tasks, plan notes, assumptions, what the job builds on and its references. Once building starts, **Risks and
  gaps** takes the place of the plan's risks: what still needs you, must be settled before the job finishes, is worth fixing or is minor,
  most important first. It follows the latest tests, reviews and design checks. Something a review found leaves the list only when its code
  changed and a later review no longer finds it; it then moves to **Resolved**. The plan's other notes stay in **Plan details**.
- **Changes**: the files, their diffs, and documentation it updated.
- **Tests**: test cases, new test files and requirement evidence.
- **Design check**: findings, screenshots and the checklist.
- **History**: the stage the job is at (tap a stage to open its page), runs, earlier questions and output files.

A plan waiting for your approval, the parts of a job that was split up, and references the job is waiting for stay on the
job page itself.

What you can do there:

- **Tell the AI what to change.** Below the status, one box for asking the AI for more, whatever the stage. Its button
  says what will happen:

  | When the job is | Button | What it does |
  |---|---|---|
  | Planned, not built yet | **Re-plan** | Re-plans with your note; you approve the new plan before anything is built |
  | Ready to merge | **Request changes** | Builds the change on the job's branch, runs the tests and updates the pull request; you review again before merging |
  | Failed or needing a fix | **Run fix** | Starts a fix attempt. Add any feedback in the job page's **Tell the AI what to change** field when it appears. |
  | Merged | **Reopen** | Reopens the job with your note and builds it |

  Enter sends, Shift+Enter starts a new line, and a half-written note survives the page refreshing itself. The box is
  hidden while a run works, while the AI waits for an answer (the status card takes it), and while you review a plan
  (the plan card has Revise).
- **Questions.** When a job needs an answer, its status card asks and is the one place to reply: **Send answer**, or
  **Let AI decide** to go on with its best guess. When a check stopped the job, **Keep it** accepts the change (say why if you like)
  and **Undo it** has the AI put it back. Questions already settled are under **Earlier questions**.
- **Verification.** One line says how many requirements passed and how many are still to check; tap it for the list. Only
  the ones that failed, are blocked or need your review are always shown.
- **Changes.** The files the job changes compared with its base branch, and their diffs. What the AI says it did is folded
  below them: it is its own account, and nothing checks it. The status box keeps only the file count and the pull request link.
- **Documentation.** Lists the project's docs that concern this job: the ones it changed, then those that mention the
  files it changed, each with why. All project docs are a click away.
- **Screenshots.** When the job changed visual files and screens can be captured (see
  [UX And Design Review](#ux-and-design-review)), the UX and design check's screenshots are shown under Changes.

### Quick changes

A **Quick** job skips the full planning stage, but still gets a short **fast-tracked plan**: one model call writes one to
three tasks, the acceptance criteria, what it assumed, the files it will likely touch, and test cases, from your
description plus the project's PRD, architecture and docs. It never stops to ask questions. The Plan card marks it
**Fast-tracked**, and the build pass gets the plan. If that call fails, the job carries on as before, with your
description as the brief.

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
silence as approval. See [Running Orchestrator from other programs](automation.md).

### When the build changes nothing

The Build step only counts as done when the builder changed files. If it finishes without changing any, the job stops as **Nothing was built**: it doesn't go on to test unchanged code or start fix attempts. The timeline marks Build with "No files changed", and **Run the build again** retries it. The usual cause is an AI tool that refused to edit files; the message says so when the builder reported it. Claude, when building or fixing, is allowed to edit files in the project (its other roles stay read-only). A fix attempt that changes nothing stops the same way, and an investigation may change nothing.

### Running a fix

The job page shows what failed and any available context. **Run fix** starts a repair directly. If **Tell the AI what to change** appears on the job page, you can add reproduction steps, what you saw, or what you expect. Leave it blank to use the recorded failure. If device logging is configured, the direct button requests the latest device log. The inline form lets you choose whether to include it.

When a build or its tests fail, the work steps up one rung at a time. First a strong model finds the cause: the least costly of the job's own models that is strong enough for it. It reviews the brief, acceptance criteria, logs, and previous attempts, and writes the fix step by step; the builder that did the work applies it on the job's existing branch. If that fails too, the strongest of the job's models that can be asked now finds the cause and builds it itself, once, without waiting for you. After that the job stops and **Fix issues** starts another attempt. Only models already in the job's roles step up, and a free-only job stays free. If the debugger hits something that genuinely requires a human decision, missing hardware/device captures, or subjective visual confirmation, it pauses with **Paused: needs answer** in the **Questions** card and raises an in-app notification banner (even in YOLO mode); replying there resumes the fix attempt directly. Orchestrator runs the build and tests again, then follows the job's normal review flow when they pass. An initial build or test failure can start one repair automatically. If that repair still fails, use **Run another fix** or add new evidence on the job page. Repeated hypotheses or unchanged failures can pause automatic fixing for review; running a manual **Run fix** (with or without new guidance) resets the pause gate so your next attempt runs fresh.

**Speed vs AI usage** (AI tools page, under the role models) decides which tasks of a plan may use a cheaper model: **Finish fastest** uses the Builder for every task, **Balanced** (the default) gives small tasks to a free or lower-cost coding model, and **Save AI usage** does the same for medium tasks. Risky work (sign-in, payments, privacy, data formats and the like) and work that needs strong reasoning always uses the Builder, and only models whose tool can edit files and run commands are used to build. A cheaper model that has failed most tasks like the one in hand on this project the first time (at least five of them) isn't given another; a new model gets a chance until it has a record.

**AI calls at once.** Each computer runs at most two AI calls at a time per paid subscription (Claude, Codex, Gemini) and one per free tier, counting calls your other computers are making on the same subscription, so tasks running side by side don't hit the provider's rate limit. A call that has to wait says so in the run log.

Choose **Free AI only** on **New job** or under **Settings** on an existing job. On **Configuration → AI tools**, any provider whose API key was rejected shows what the provider said, a **How to fix** link (the page the provider's own error points to, or its key page), the sign-in command, **Check again** and **Dismiss** (hiding the notice while keeping that provider's broken models out of Ask AI). A model that stops answering altogether, as a shut-down service does, shows there as **not answering** once it has failed three times in a row over more than a day: it is left out of Ask AI and of every job for a week, then asked once more, and one answer brings it back. **Check again** asks it right away.

**Use free AI only for the whole project.** A project that requires free models (its saved `free_only` setting) locks **Free AI only** on for every job, and the restriction applies to every new model request. Otherwise choose it per job on **New job**.

When an AI tool reports that its CLI version is too old, Orchestrator tries its updater once and retries the model. It uses the installation's package manager when it can identify one. If an update fails or the installation cannot be identified, the run explains what happened and tries other allowed models. Ollama on macOS may need a restart to apply its downloaded update; a deactivated hosted model must be restored by its provider. For machine problems, follow the action shown on the job. Use **Free space** for storage and **Sign in** when the AI tool's session expired. A rejected CLI flag such as `unexpected argument '--full-auto'` is an AI tool error. Check the Orchestrator backend and Codex CLI on the computer running the job before retrying. On a job that already passed its checks, use **Request changes** to refine the result or **Revise plan** to change the agreed scope.

See [the full fix workflow](job-recovery.md#how-a-fix-runs) for how attempts, blockers, and recovery are recorded.

## Running Several Jobs

You can start as many jobs as you like. This section explains what happens when they would get in each other's way.

### One job at a time in a project folder

Each job builds on its own branch, but on any one computer all jobs share the project folder. Before a job starts, it checks out its branch in that folder. If two jobs ran at once, each would switch the branch under the other and throw away the other's unsaved work. So **one job works in a project folder at a time**, and the others wait their turn:

- A job that has to wait shows **Waiting** on Home and on its page, with which job it's waiting for. Its log says the same: `Waiting for “Add login page” to finish`.
- It starts on its own when the job ahead finishes, stops or fails. You don't need to start it again.
- This covers every way of starting work: **Start**, **Run now**, **Resume**, **Run fix**, **Update existing jobs…**, **Build the plan**, and the console. Jobs on different computers each have their own folder, so they run at the same time.
- While a job is working, **Switch branch**, **New branch** and **Pull** on Home and the Git page are refused, with the name of the job that's working. Use them once it finishes.
- The same job can't run twice at once. Starting it again says it already has a run in progress.

If a job crashes, the folder is free again at once. The computer releases the lock when the job's process ends, however it ends.

### Jobs at once

On the Git page, **Jobs at once** (1 to 4, default 1) lets more than one job build in a project together. It's the same number **Build the plan** uses, so raising it also builds independent features of a plan at the same time. Above 1, a job that would wait builds alongside in its own checkout instead: a separate copy of its branch, kept outside the project (in `~/.orchestrator/worktrees`), so your folder and its branch are never touched. The job page says so. Its checkout is removed when the job is merged, completed, discarded or deleted. One with uncommitted changes is only kept when you finish the job; discarding removes it.

**Build the plan** starts first the features the most others are waiting on, when it can't start them all at once.

Some jobs still wait their turn:

- **Jobs on the current branch** (or with branch switching off): git can't check out one branch in two places.
- **Jobs that change the same files as a running job**: building them side by side would end in conflicting branches.
- **When this computer is already busy**: a second job only builds alongside if the computer can take it now. It waits for the project folder instead, and its log says why, when memory is nearly full or the Mac is swapping, the disk is nearly full, the cores and memory already promised to running work are used up, or it needs the Unity editor another job is using. Heavy work, such as a Unity scene, also waits while memory is under pressure or the Mac is slowed down by heat. The same goes for the tasks of one job that could run at the same time: a busy Mac runs them one after another. A job on its own always runs.
- **A job whose project folder holds another job's uncommitted work.** It pauses as **Blocked** ("“…” has uncommitted work here") rather than take that work as its own, then starts by itself once that work is committed.

The job page also says when an open job **overlaps** another by files, including jobs on your other computers (named, for example "Rework grass on Mac"), with one plain next step for the closest one. When a job starts while one building on another computer changes the same files, its log says so too; it still carries on, since the other computer may be busy for hours:

- **The same request twice** (the titles match, typos and all): "This looks like the same request as …". **Keep this one**
  archives the other (its branch and files stay; restore it from Home), and **Open the other** compares them first.
- **The other job is building now**: **Merge** waits, greyed out, until it finishes.
- **This job is ready to merge**: merge it first, then finish the other; its pull request may need updating.
- **The other job is ready to merge**: merge that one first, then come back.

Which files overlap is behind **Which files?**. A new job that looks like one still open asks before it's created, even with a typo in it.

### Jobs that look like the same work

Before a job is created, its description is compared with the jobs still open. If it looks like one of them, Orchestrator asks first and lists the matching jobs. *Add a login page* and *Login page with Google sign-in* match; *Fix the login bug* and *Add a login page* don't.

- Open a listed job to carry on with it, or choose **Don't create**.
- Choose **Create anyway** when it really is separate work.

The check compares the meaningful words of the descriptions, so it won't catch the same work described in completely different words. Jobs created automatically (from a plan run or a defect found by tests) aren't asked about.

### Jobs that change the same code

Two different jobs can still need to change the same files. The **Features** page flags features that claim the same paths, and jobs in progress that change the same file. Each job's branch is merged on its own, so the second one to merge may have a merge conflict to resolve first.

## Visual Simulator Checks

Visual checks require an app bundle and bundle identifier. Configure:

```json
{
  "app_bundle_id": "com.example.MyApp",
  "visual_app_path": "/absolute/path/to/MyApp.app"
}
```

If `visual_app_path` is omitted, the visual check flow searches the configured derived data path for a built `.app`.

## Unneeded Code Check

AI coding agents tend to add more than a change needs: a second copy of a helper the project already has, a function
nothing calls, the same block pasted twice, debug leftovers. Each one is small; together they are how a codebase gets
harder to change. The job page's **Unneeded code** card looks for them in what the job changed. It sits after the Scope
check, which asks a different question: whether the job stayed inside its plan.

The card appears once the job has a branch to compare with its base branch, and it reads only the lines the job
**added**, so debt that was already in the project is never counted against the job. It flags:

| Finding | Severity | What it means |
|---|---|---|
| **`name` already exists** | medium | A new top-level function, class or constant has the same name as one the project already defines elsewhere (the file is named). Call the existing one instead. Only definitions that start at the beginning of a line in source files outside test folders count, so a method of the same name, or code quoted inside a test, is not a duplicate. |
| **The same code was added twice** | medium | A run of five or more lines was added in two places, in one file or across files. Move it into one function. |
| **`name` is never used** | low | Nothing else in the project mentions a new top-level definition. Remove it, or wire it in if it was meant to be called. Functions with a decorator are skipped, since the decorator registers them. |
| **Debug leftovers** | low | `console.log`, `debugger`, `breakpoint()`, `pdb.set_trace()`, or a `FIXME`, `XXX` or `HACK` marker was added. |
| **Commented-out code** | low | Two or more added lines are code in comments. Git keeps the history, so delete them. |

Each finding gives the file and line. **Keep it** accepts a finding as intended; it is remembered on the job
(`cruft_accepted` in the job file) and counted in the card. **Create a job to remove it** opens a pre-filled quick job
that lists every open finding and asks for them to be fixed by deleting, reusing or merging, without adding anything.
**Reset kept** brings accepted findings back. The reviewer's instructions (`reviewer.md`) also ask it to search the
project for each new helper or dependency before accepting it, so the model review and this check back each other up.

### Telling the builder what already exists

The cheapest unneeded code to remove is the code never written. Before the builder starts a task, Orchestrator lists
the project's own top-level definitions (functions, classes, constants) whose names share words with the task's title,
description and acceptance criteria, and adds the closest eight to the builder's prompt under **EXISTING CODE TO
REUSE**. It also names any file the plan expects to change that already exists, so the builder extends it instead of
adding a parallel one. The prompt says the list is a guess to ignore where it doesn't apply, asks the builder to read
the closest entry and call or extend it before writing a new helper, class or dependency, and asks it to say why in its
summary if it adds one anyway.

It is plain name matching over a single `git grep`, so there is nothing to set up or keep up to date and no extra model
call (about 0.2 s on a project with two thousand definitions). It sees files from earlier tasks in the same job, even
before they are committed. Tests, lockfiles and non-source files are left out, as are bug fixes and investigations,
which edit existing code by nature. If the search fails the build carries on without the section.

The job records what it suggested (`reuse_suggested` in the job file), and the Unneeded code card reports it: "The
builder was pointed at 8 existing definitions; the change uses 3 (write_json_file, ...)". A name counts as used when the
added lines mention it other than by defining it, so a builder that writes its own second copy is not credited. Compare
the "uses" count across jobs to see whether the brief is helping.

How well it works, measured once: run over 40 recent commits of this project (stand-ins for jobs, 20 to 800 added
source lines each) with every finding checked by hand, the first version reported 11 findings, 8 of them wrong (it
matched JavaScript quoted inside Python tests, and methods with the same name). After the fixes above it reports 3: a
pasted block, an identical `read_cache` and a similar `write_cache`, which are the ones worth acting on. That is
high precision on a small sample from one project, and quiet by design: it examined 169 definitions across those
commits and found no unused ones and no leftovers. It has not yet been measured on your jobs or on a project with
more cruft. For the reuse list, the names it suggested for a commit's title were mentioned in that commit's changes
51% of the time, against 10% for names suggested for a different commit. That shows the suggestions are relevant, not
yet that they prevent duplicates.

What it deliberately does not do:

- **It is a prompt to look, never a gate.** Nothing blocks a merge, and unlike the Scope check the hero does not yet warn
  about it. Every check is a heuristic that errs toward staying quiet.
- **It judges a narrow slice.** Python, JavaScript and TypeScript, Swift, Go, Rust and Kotlin source files only; tests,
  lockfiles and Orchestrator's own files are skipped. Only top-level definitions with specific names (eight or more
  characters, with an underscore or inner capital, like `format_date` or `ScoreService`) are looked up, so ordinary
  method names that every class has are never flagged.
- **It matches names and text, not meaning.** A new function that does the same job under a different name is not
  found, and a repeated block inside a string (such as prompt text) can be flagged. On a very large change it reports
  more pasted blocks than a normal job would.
- **It does not remove or refactor anything itself.** Fixing a finding is a normal job you choose to create.

Lookups cost a Git call each (at most 40 per job), so the answer is kept until the job's branch moves. The code is
`orchestrator/cruft_check.py` (pure over the diff, with tests in `tests/test_cruft_check.py`), its repository lookups in
`quality_gate.cruft_result` (shared with the quality gate below), `job_cruft` in `orchestrator/web/server.py`, and
`orchestrator/reuse_brief.py` for the builder prompt (tests in `tests/test_reuse_brief.py`).

## Engineering Quality Gate

The production worker compares the job’s starting Git commit with its committed result before delivery, pull
request creation, and review. This applies to CLI, web, and remote jobs, including YOLO. The worker can still back up
unfinished branches for recovery.

| Check | What the gate does |
| --- | --- |
| Python complexity | Holds jobs that introduce or worsen a function above the configured thresholds. Records reductions with before and after values. |
| Python dependencies | Holds jobs that introduce module-level import cycles. |
| Oversized files | By default, holds new production modules over 800 lines and files already at least 1,500 lines that grow by 50 or more. |
| Project analyzers | Reuses per-job `test_commands` marked `new_violations_only`. Runs the configured command on both committed snapshots and counts new or worsened file diagnostics. |
| Duplication and unused definitions | Reports findings from the existing Unneeded Code Check. |
| Quality policy | Holds changes to protected files, test and analyzer configuration, and generated-code exemptions. |

Each finding identifies new, worsened, or pre-existing debt and includes location and evidence. Pre-existing debt
never blocks completion.

The code health checker reads JSON from Ruff, ESLint, Pyright and SwiftLint, as well as text in
`path:line[:column]: message` format. Use an existing per-job command with `new_violations_only: true` and have it emit
the report on standard output. These are example commands for projects where the tools are already available.

| Analyzer | Example command |
| --- | --- |
| Ruff | `ruff check --output-format json .` |
| Pyright | `pyright --outputjson` |
| ESLint | `eslint --format json .` |
| SwiftLint | `swiftlint lint --reporter json --quiet` |

Open **Verification → Test results and evidence** to see the job’s latest quality summary and remediation for new findings. A result from another commit is marked out of date. In a Ruff-configured project with Ruff on PATH, the normal builder cleans Python whitespace once before testing. It skips files already dirty at the start and skips assist mode. Adjust `new_module_lines`, `oversized_file_lines` and `oversized_file_grew_by` in the baseline `.quality-gate.json` to tune size limits.

**Playwright** is an optional browser integration in the MCP catalog. It launches with an isolated browser profile. To let a job use it, explicitly include `playwright` in `agent_mcp_servers` in `.orchestrator/config/settings.json`. Browser access can interact with sites. Use test accounts and only grant access to projects you trust. Automated browser checks run independently of MCP.

The gate compares diagnostic counts by repository-relative path, rule, and message. A line shift alone does not count
as a regression. Findings retain the analyzer's source location and severity when available. A rise in error count can
hold a job even when the total diagnostic count stays the same. Checks with unavailable requirements or unrecognized
output are reported as unchecked. Analyzer commands run on the worker in temporary checkouts of both committed snapshots. Git checkout hooks are disabled.
The gate protects direct analyzer scripts and package-manager manifests. List any indirect scripts, plugins, or
extra analyzer configuration under `protected` in `.quality-gate.json`.

Jobs without Git history record an unsupported verdict. The production gate does not cover standalone Design and Tests jobs.

The gate reads `.quality-gate.json` and generated-file exemptions from the baseline. Orchestrator’s own
[reference policy](../.quality-gate.json) protects the evaluator, production integration and regression tests.
The worker pins the job baseline and configured checks in its private user state outside the project. The job JSON
mirrors the result for display and sync. Keep the supervisor's user state outside the builder’s writable sandbox.
An unrestricted process running under the worker’s operating-system account can alter files owned by that account.

An owner can answer a quality hold with a reason or ask the builder to revert the change. Approvals apply to the
evaluated baseline and result commits. The CLI accepts a reason with
`orchestrator script job_actions.py quality-accept <job file> --reason "Why this exception is needed"`.
After approval, rerun the job to continue from the gate. If a verified change was saved for a commit-only retry,
the worker checks the committed result before proceeding.

The [regression suite](build-test-commands.md) runs the production worker against an offline project with real Git
commits. One scripted builder introduces a 21-decision function and the worker holds it before review. Another
reduces an existing function from 21 decision points to two and the worker proceeds to review.

## Code Health Supervision And Review

Between tasks, the worker measures the committed changes with the same gate. New findings such as complexity
growth, duplication, oversized file growth, and forbidden dependencies can trigger a Senior Architect consultation.
The worker asks at most twice per job and deduplicates findings. The architect can recommend continuing, simplifying,
refactoring, or pausing for a person. A between-task check supplies guidance. The final gate still decides whether the
job can proceed.

Reviews record the commit, tree, and acceptance criteria they judged. Large diffs are split into up to four sections.
Files that exceed the review budget are recorded as missing evidence. Split jobs run the quality gate on the combined
commit, where changes that passed separately can introduce a regression together.

## Module Boundaries

The architecture record (`docs/architecture.json`) can also say how the code is divided up, so new work goes where it
belongs and stays out of where it doesn't. Three optional lists sit beside the stack it already holds, and share its
approval, versions and history:

```json
{
  "modules": [
    {"name": "core", "responsibility": "Domain rules and shared services", "paths": ["orchestrator/*.py"],
     "public": ["orchestrator.private_files"], "shared": true},
    {"name": "web", "responsibility": "The local web server and browser app", "paths": ["orchestrator/web/**"]}
  ],
  "rules": [{"kind": "forbidden", "source": "core", "forbidden": ["web"], "why": "domain rules work from every entry point"}],
  "invariants": ["Persistent JSON and text state is written through orchestrator.private_files."]
}
```

- **modules**: a name, what it is responsible for, the paths it owns (globs; the most specific match owns a file), its
  public interface, and `shared` for services meant to be reused rather than re-implemented.
- **rules**: which way dependencies may point, in import-linter's terms: `forbidden` (a source module must not import
  the listed ones), `layers` (each imports only those after it) and `independence` (none of the listed import each
  other). A rule that names a module that doesn't exist is dropped and reported, never silently ignored.
- **invariants**: short statements every planner, builder and reviewer is shown.

Keep it proportionate: a small project can have two modules and no rules, or no map at all.

**What agents are told.** Before planning, the planner is given the module most likely to own the request (from its
words and, once there is a plan, the files it names), what that module may not depend on, its public interface, which
modules use it and which tests exercise it, the shared services, the rules and invariants, and the closest existing
definitions. Only the relevant modules, never the whole repository. The architect gets the same for the plan's files,
and the builder for its task.

**What is checked.** The quality gate compares module-level Python imports against the rules in the job's starting
commit. A forbidden import holds the job when the architecture is approved. Rules in a provisional record produce
advisory findings. The gate reports existing debt separately and detects additional forbidden imports even where a
file already violates the same rule. Changes to the module map, rules, invariants, or approval status require owner
review. Without rules the architecture dimension is unchecked. Non-Python code has ownership information but no
dependency analysis.

**Observed versus approved.** `python3 -m orchestrator.boundaries check` compares the map with the code as it is now:
source no module owns, modules whose paths match nothing, the dependencies between modules, and the ones that break a
rule. It never changes the map. `python3 -m orchestrator.boundaries draft` prints a starting map from the folder layout
(no rules: allowed directions are a decision, not something to read off the code) for a person to edit and approve.

Saving the architecture record no longer overwrites a hand-written `docs/architecture.md`: the page is regenerated
only when it is the generated one.

Limits: dependencies are read from Python imports only (module level, not lazy imports inside functions); there is no
editor for the map on the Architecture page yet, so it is edited in the record and approved like any other change to it.

The code is `orchestrator/boundaries.py` and `orchestrator/import_graph.py`, with tests in `tests/test_boundaries.py`.

## Technical Debt

The **Technical debt** card in the Onboarding checklist shows hotspots on the committed project base branch.
It uses the quality gate's thresholds and exemptions to find oversized source files, complex Python functions, and
Python import cycles. It ranks files by how often they changed in the latest 100 first-parent commits, then by
the number of signals. The report updates as refactoring reaches the base branch. **Draft refactor** fills in
a proposed job so you can review its scope before submitting it.

The card shows up to ten files. It marks partial scans when source files exceed the scan budget, Python files cannot
be parsed, or Git history is unavailable. It reads committed files and uses static checks. To see the results of
configured analyzers, open the job's quality gate report.

## Evaluating The Engineering Safeguards

The [engineering quality benchmark](engineering-quality-benchmark.md) runs paired production jobs against identical
code changes. It measures how many regressions get to review and whether the gate delays acceptable changes.

## UX And Design Review

**UX defaults.** For work that touches the interface, planning (including fast-tracked Quick changes), building and both
reviews share one short set of good practice (`orchestrator/prompts/ux_defaults.md`): menus that close on an outside tap,
forms that keep what you typed, visible pressed states, hover-gated mobile touch controls (so buttons never need two taps),
status that is true, and so on. It only fills what you left open. Your request and the designs you attach as designs come
first, then your project's design rules, then these defaults; a screenshot of a problem isn't treated as a design.

A checklist review of your product's screens, in two parts: **UX** (how it works: status, wording, a clear action hierarchy,
progressive disclosure, navigation and a way back from every detail page, empty states, errors, forms, short action
labels, long content behind "Show more") and **Design** (how it looks: hierarchy, tokens, spacing, alignment, sizes,
section headers that read as titles, one header layout, consistent field labels, no unstyled browser controls,
overlap, responsiveness, contrast, dark mode, focus). The checklist is
`orchestrator/prompts/ux_reviewer.md`; your own UI conventions file, if you have one, takes precedence over it.

- **Product pass.** Web UI > UX review > Run a pass, or `orchestrator script ux_review_run.py pass`. It captures every
  configured screen, runs a UX pass and a design pass (two model calls), and writes one report with findings ranked by
  severity, the checklist, and the screenshots, under `.orchestrator/output/ux-pass/<when>/`. Each finding leads with the
  UX shortcoming it breaks (the checklist item, by name), then where it is, what's wrong and the fix, each in a sentence;
  **Fix top issues** turns the major ones into a job. A pass that couldn't capture screenshots finishes as "Completed with notes" (yellow)
  and says only the code was read; in a project with no interface files it skips the model calls and reports
  "Nothing to review".
- **Change check.** Before the code review, every job whose diff touches interface files (HTML, CSS, JSX/TSX, Vue,
  Svelte, SwiftUI views, storyboards, scripts in UI folders, or anything matching `ui_review.paths`) gets the same
  checklist on just what it changed. The job's **Design check** page shows it, and the status card warns before you
  merge when something major was found. When screen capture and automatic change review are configured, the completion check requires a current screenshot citation. Missing proof pauses verification.
  It judges the change next to the screens around it, and for a meaningful change to an existing screen it also shows
  the reviewer how the same screens looked before. Only findings that name the screen, element and state, say what
  it costs the person using it, and rest on a screenshot of this exact version or on code the job changed can ask for a
  fix; opinions and polish are listed and left alone.

Screens come from `ui_review` in `.orchestrator/project.json` (or Web UI > UX review > Screens). Until you save them, the
Screens form starts from what the project says it runs on: the product requirements' "Built for" line and its files (a
`package.json` with Vite, Next and the like gives the web address and start command; an Xcode project, iOS; an Android
`build.gradle`, the app id and build command), ticked and filled in for you to check and Save. Its options: a **design
rules file** (your spacing, type, colour and wording rules, which screens are checked against), **Check dark mode too**
(each screen again in dark mode, for contrast) and **Check each job's UI changes** (the change check above).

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
`project.json`, like `build_command`, and runs with your permissions. Setting it turns off the devices found for you
(below). Saving the **Screens** form in the Web UI leaves `capture` and `paths` alone, so they live in the file.

**Devices found for you.** For a job's change check, when `ui_review` names no native target, the iOS simulator is used
if the project is an Xcode app and Xcode's tools are installed, and Android if the project has an app id and `adb` is
found. The capture limits say a device was picked this way. Setting `"simulator": false` (or `"android": false`) in
`ui_review` turns that off.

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

## Servers

If your project runs a server in Docker (a compose file such as `docker-compose.yml`, or one like `compose.profile.yml`,
including a server repository cloned inside your project), a **Server** card shows it on **Home** and at the top of
**App delivery**.

Each server row expands with one arrow on its left. **Online elsewhere** means the server is running on another computer; the line beneath its name identifies the computer.

**Reading the card.** The top line says whether the server is **Online**, **Offline**, starting or unhealthy, and for how
long it has been up. Under it, each fact has a plain label (hover a label for what it means):

- **Servers**: a project with more than one compose file has more than one server. The card lists them all, each
  with its status (and **Starts with builds** when it does); tap one to make the card's facts and buttons about
  it. Picking one changes nothing about the others: they keep running or stay stopped as they are.
- **Ports**: where your app or game connects to the server on its computer (`localhost:11300`).
- **Code**: the version of the server's code that is running: its latest tag, how many commits since, the commit, and
  the branch (for example `v0.1.3-131-g661a3e4f2 on codex/two-faction-foundation`).
- **Computer**: which computer the server runs on, when you have more than one (change it under **Details**).
- **Starts with builds**: this server is started before a build is sent (see below).

**Buttons.** **Launch server** starts it (`docker compose up -d`); **Restart** restarts it; the square **Stop** button
stops it. Each asks first, naming the exact command, folder and computer, and runs as a normal run with its output.
Launching starts Docker on this Mac if it isn't running, waits until every service is up and healthy, and tells you if one
isn't, or which program already holds a port it needs. If Docker isn't installed, the button is **Install Docker**
(Colima, the Docker command line and Compose, through Homebrew; no Docker Desktop or password needed).

**Details** (it stays open once you open it) has the services, the Docker images they run from, the compose file it is set
up in, any rule your `AGENTS.md` or `CLAUDE.md` has about a live, baseline or production server (quoted), the
**Computer** menu, the **Also start it when I send a build** tick-box (once sending a build is set up), **View logs** (the
end of the server's output) and, on Home, a link to **App delivery**.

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

> **Setup checklist.** Five things make a computer ready: a project, build & test commands (configured, documented, or auto-detected), Git, an AI model (a provider you can use, with a model selected), and an enabled machine. Each row has one button that opens the right place, and the rest, such as role instructions and screens to review, is optional.

> **Copy setup from another computer.** When another computer on your account has already set this project up further, the checklist offers **Copy setup** with a list of those computers (the furthest along first). It copies build and test commands, the code host, delivery and Firebase choices, notification emails, model choices and custom role prompts. It never copies API keys, passwords, signing keys or folder paths, and sign-ins (GitHub CLI, an AI tool, Xcode's licence) are per computer. After a copy those steps stay to do on this computer, marked "Done on <computer>", so the shield only turns green when this computer can really run a job. Computers share this through your account (see [Control plane](control-plane.md)); a computer that isn't signed in to an account shares nothing.

> **Master config sync.** For computers signed into the same account, the first configured computer (or the most recent one where settings are saved or **Set as master** is clicked in the Setup panel) becomes the project's shared master config. Other computers automatically pull newer portable settings (`project.json`, `settings.json`, `prompts/*.md`) when checking setup or clicking **Configure** / **Sync master config**. While syncing or pushing, the Setup panel shows a live progress status and surfaces any sync error inline and as an error toast.

> **Product requirements.** Each project has one short document, `docs/product/prd.md`, that every planner, builder and reviewer reads first. You can write it, import one you already have (it is summarised into the sections, and the full file stays attached for jobs to read), or have it drafted from an existing project, and it is kept up to date as jobs finish, with a history you can undo. Every section is optional. On **Home**, before anything is written, the **Product** card puts **Write it** and **Draft with AI** in its action row and **Import PRD** / **Reverse engineer** in the `⋯` menu on the right side of the **Product** header row. Once there is something in it, **Break down** splits it into epics to approve or decline. Your computers share the document by default, through the project's own repository (a hidden ref, not Orchestrator's servers), so anyone who can read that repository can read it. You choose when you set the project up (a public repository asks first), and can change it on the Product page (**Stop sharing**). An edit on one computer appears on the others within seconds, as a version in each one's history, announced like an automatic update and undoable; designs and source documents travel too, and so do jobs (with their own **Stop sharing jobs**). If you changed the same section on two computers, both texts are kept (the other computer's marked **Also written on** its name) for you to tidy. A project with no Git remote stays on its computer. See [Sharing project state between computers](state-sync.md). See [Epics](#epics) and [Product requirements](product-requirements.md).

> **New project.** The wizard asks for a name and platforms, then one question for each optional section of the product requirements, including project success measures. Everything after the name and platforms can be skipped. Its last step offers **Break it down** into epics, and can be skipped.

> **Documentation.** There is no Docs page. Orchestrator's own guides are on the **Help** page. A job's page, written from the live project (what it is, what was decided, what was built, how it was tested, what the review said), is under **Documentation** in the job's More menu, and the PRD's Markdown file is linked from the Product page. See [Product requirements](product-requirements.md) for the PRD.

`orchestrator ui` is the part that runs on your computer. With the one-command install it starts at login and keeps a tunnel open, so you rarely run it yourself. To run it by hand, or to use it only on this computer, start it for the current project:

```bash
orchestrator ui                  # http://127.0.0.1:8765/?token=...
orchestrator ui --project Thirteen --port 9000 --no-open
```

- **Home** is the project at a glance. See [Home](#home) below for each part.
- **Jobs** filters by Needs you / In progress / Done. A job page states what it's waiting on, shows one primary action for its status (Start, Run now, Answer, Run fix, Merge & complete), and puts everything else under More. **Deliver to testers** builds *that job's* branch. **Merge & complete** merges the PR, deletes the AI branch and archives the job, the same as in the console.
- **Device logs** lists recent app launches from the log store, with Pull and Follow buttons (see [Device Logs](#device-logs)).
- **Analytics** shows this project's connected analytics platform, feature KPIs and manually logged results, plus project success measures from the PRD. Link a feature to a job to pass its KPIs into planning; a job report then names the event tests and their results. **Numbers from Mixpanel.** Sending events needs only the project token; reading them back needs its own login. Under **Integrations → Success metrics → Mixpanel numbers**, connect a Mixpanel service account (Mixpanel → Organization settings → Service accounts, with the lowest role that can view reports) and your project ID. Each metric then says whether its event is arriving (*128 events in 7 days*, or *No events in 7 days* when the app isn't sending it or the name is wrong). Press **Choose report** and paste the link to a saved Insights report that shows that one number: it appears here as Mixpanel has it, with when it was read. For a report over time that is the last finished day, week or month. Numbers are read when you look at your metrics and the last reading is over four hours old. Nothing is ever changed in Mixpanel, and its number can't be typed over; the target is yours to set here, on the scale Mixpanel uses. Without that login (or with Amplitude or PostHog, which aren't read yet), use **Log result**. A metric behind its target offers **Plan an improvement**.
- A job page also has the approvals the planning loop needs (**Approve & build**, **Approve design**, **Accept suggestions** from the architect review), **Revise plan** to re-plan with requested changes, the job's **Changes** (why, the files it touched, and a diffstat against the base branch), its **Brief** / builder summary / investigations, and links to its issue and PR on GitHub.
- **Tests** (under Tools, or Home → More) lists test plans and suites with a Run button each, runs everything, and measures coverage. A coverage number is marked *Estimate* when measuring failed and the console fell back to an estimate from the test count. The back button beside **Tests** returns to Home when you open the page directly.
- **Git** shows the branch, what there is to push and pull, and uncommitted files, with Pull, Push (with confirmation), Switch branch and New branch. Home's branch name links here.
- **Home → More** also has Setup check, Config check, Worker check and the Setup wizard.
- **Activity** lists commands started from the UI. Use **Archive** beside a finished or earlier run to move it to **Archived** in this browser. Choose **Undo** immediately or **Restore** later. The job and its logs stay unchanged. Runs started from a job are named after it and appear on that job's page. When a run finishes, it offers the next step, such as **Open job** after creating one.
- **A run's page** shows the run's steps, with one line above them: how far it is, how long it has gone and on which computer, and a progress bar with the percentage done. Numbered runs (`Step 1 of 3`, `Task 1 of 2`) show the percentage bar immediately starting at `0%` and advance smoothly across planning/task milestones plus bounded real AI/tool activity (spinner noise and stalls never move it). The percentage only moves forward: a retry or another model starting a step over doesn't lower it. Steps like *Opening the pull request* report how far through them the run is, and while a model works on a step the bar eases along by how long that model's turns usually take on your computer (once it has run at least three), slowing before the end of the step so a slow call never shows as finished. Planning's stages are writing the spec, writing the plan and reviewing it. The job's row on Home shows the same bar. The **i** button beside **Timeline** and **Terminal** shows **Run details**, recorded launch settings, the computer, duration, models, stage, disk space, and any technical error output—both while running and after the run ends. A status box appears at the top only when something needs you (a question, low disk space, a lost connection, a stop), and once the run ends, with what happened and what to do next (single-tap **Retry** and **Resume** buttons sit top-right on the title row). When a live run actually pauses for input, the question is shown and answerable right inside that status card (with quick **Yes**/**No** buttons for yes/no prompts); model heartbeat `[waiting]` lines do not trigger false prompts. If you select text in the panel, it waits to update until you let go. Below it, **Timeline** shows the run as steps, such as *Preparing git branch*, each task of the plan, *Building project* and *Running tests*: Each step of the timeline says how it went: **Complete**, **Failed**, **Stopped**, **Blocked** (something outside the code, such as a Unity license) or **Skipped**, with the reason. Tests and the checks of the finished product that follow them are separate steps: **Running tests** says how many passed, **Acceptance checks** names the check that failed and what it found.
  - each step shows how long it took and, for a task, which one it is ("2 of 3");
  - the AI model calls made during a step are listed under it ("Asked claude-sonnet-4-6 · 48s"), including a model that timed out and was replaced;
  - while a step is running, up to 3 recent meaningful AI/tool activity updates (MCP calls, shell commands, build/import steps) appear under the active model call, with spinner and hook noise filtered out;
  - error lines in a step's output are counted beside it;
  - open a step to see just its own output;
  - a failed run opens the step it failed in.

  **Terminal** shows the full output as it was printed. A run that asks something switches to the Terminal by itself, so you can answer it there.

Pages refresh themselves every few seconds, but never while you're typing, have a menu open, or have a dialog up. Leaving a page closes any dialog that was open on it.

### Slack alerts

In **Configuration → Alerts**, select **Connect Slack** and pick a channel on Slack’s consent screen. The Slack card
shows the workspace and channel and lets you pause delivery, send a test message, change channels, or disconnect.
**Manual setup** accepts an existing webhook URL. **Disconnect** stops Orchestrator from sending and leaves the
workspace app installation in place. Use **Manage in Slack** to remove the webhook in Slack.

To enable **Connect Slack**, create a [Slack app](https://api.slack.com/apps), enable Incoming Webhooks, and add the
`incoming-webhook` bot scope. Register your browser-facing HTTPS origin plus `/slack-auth.html` under **OAuth &
Permissions → Redirect URLs**. Set `ORCHESTRATOR_SLACK_CLIENT_ID`, `ORCHESTRATOR_SLACK_CLIENT_SECRET`, and
`ORCHESTRATOR_SLACK_REDIRECT_URI` in the Orchestrator server environment, then restart the server. Use the registered
HTTPS address when connecting, including when the web app is using a remotely accessed computer. Loopback-only setups
can use **Manual setup**. For installs across workspaces, configure distribution and follow the workspace’s app approval
rules. The auth exchange runs on the Orchestrator server and the webhook is stored in the server’s private user state.
If you run a reverse proxy, omit query strings from its access logs for `/slack-auth.html`.

### Email alerts

Open **Configuration → Alerts**, choose **Configure sender**, and select Gmail or Resend. **Connect** opens the provider’s
consent screen. Gmail uses the email address on the account you authorize. For Resend, enter a sender on a domain already
verified for the Resend account you connect. The display name defaults to **Orchestrator** and can be changed under
**Advanced**.

Keep using the existing alert recipients. **Send test email** sends through the connected provider and reports rejected
sender addresses or credentials. **Disconnect** stops sending and revokes OAuth access when the provider is reachable.
If a grant expires or is revoked, open Alerts and connect again. Gmail app passwords and Resend API keys are available
under **Manual setup**, and existing manual configurations continue working.

#### Gmail setup for deployment administrators

Enable the Gmail API for your Google OAuth project. Configure its consent screen for
`https://www.googleapis.com/auth/gmail.send`, `openid`, and `email`. The server reads client configuration from its process
environment.

| Access | Google client type | Environment variables |
|---|---|---|
| Browser on the Orchestrator computer, using a loopback address | Desktop app | `ORCHESTRATOR_GMAIL_DESKTOP_OAUTH_CLIENT_ID`, `ORCHESTRATOR_GMAIL_DESKTOP_OAUTH_CLIENT_SECRET` |
| Hosted app or self-hosted HTTPS site | Web application | `ORCHESTRATOR_GMAIL_WEB_OAUTH_CLIENT_ID`, `ORCHESTRATOR_GMAIL_WEB_OAUTH_CLIENT_SECRET`, `ORCHESTRATOR_GMAIL_WEB_OAUTH_REDIRECT_URI` |

For remote access, register the browser-facing HTTPS origin plus `/email-auth.html` as an exact redirect URI in Google Cloud
and set the redirect environment variable to the same URL. Use that origin when connecting. Public deployments should
complete Google’s consent verification for the Gmail sending scope. Resend registers its client automatically using the
browser’s loopback or HTTPS address.

The browser returns to Alerts after consent. The Orchestrator server handles token exchange and refresh. New credentials
are kept in a user-only file under the server’s Orchestrator user state directory. Keep that directory outside the
project repository. If you run a reverse proxy, omit query strings from its access logs for `/email-auth.html`.

### Home

From the top:

- **Top bar.** The project's name, which is also a project switcher. On the right is the **setup health** button. The health button is a round button with a coloured light: green when everything required is set up, red when something required is missing, and half green, half amber when only optional items are left. Tap it for the checklist, with a button beside each item that isn't done. On a phone it sits at the right of the header bar. **New job** is the **+** at the right of the Jobs heading, and in the tab bar on a phone.
- **Branch.** The branch picker, with the **Ask AI** chat button opposite it (see [Ask AI](#ask-ai)).
- **Project status.** How many jobs need attention and what they need, for example **1 job needs attention** and, under it, **Unity license required**. When they need different things, each status has its own count. Tap a count to filter the list to those jobs and scroll down to it, without reloading the page. It also says how many runs are in progress; tap that to go to **Running now**. When nothing needs you, it says **No jobs need attention**. The last commit is on the Git page, past runs are under Activity, and what stopped a job, with the button that fixes it, is on the job's page.
- **Preview** (web projects). The app as it is on the current branch. See [Live preview](#live-preview).
- **Paused planning requests.** In Needs you, swipe left and tap **Archive**, or open the request and choose **⋯ → Archive**. Use **Undo** or **Archived → Restore** on the same computer within 14 days. Restoring brings the saved request back without starting another planning run.
- **Jobs.** Everything not finished, in three sections: **Needs you**, **In progress** (also what waits for a computer) and **Backlog**. In each, jobs from your product plan come in the order they build on each other. With more than ten jobs, buttons above the list show one section at a time. Each row shows its title and status. Tap it to open the job. A job that needs you also has a button for its next step, and one whose computer is offline says so. A job with parts also says how far it is (**2 of 5 parts complete**) and opens to show them. Its computer is only named when that computer is offline; **See options** then opens the job, where **Continue here** moves it to this computer. A request whose planning stopped is a row here too, with why in a sentence (**Planning failed**, **Planning paused**, **Waiting for AI availability**…). **Retry** starts it again exactly as you asked. If retrying would only stop at the same place, the button opens the reason instead: **See what's missing** for a tool, license or disk space, **Add details** when planning needs to know more. A job whose plan its review sent back has **See fixes**, which opens the list with **Retry planning** beside it. If it waits for an AI or a computer it starts by itself, so it has no button. Tap the row to read the request and what went wrong, or to delete it. If jobs you already have may cover it, it says **Check before retrying** and **Review jobs** shows them first, so you don't plan the same work twice. A second **Build project** for a product whose plan already has all its jobs isn't listed. Branch, tasks and everything else are on the job's page. Finished jobs are listed below, and archived ones under that. **Archive** puts a job away with its branch and files kept: swipe a row left (a short flick is enough), swipe sideways with two fingers on a trackpad, click the archive icon that appears when you point at a row, or use the job's menu. The row leaves the list in place, without Home reloading, and **Undo** puts it back where it was. A job that lives on another of your computers ("on Mac") can be archived the same way: that computer archives its copy when it next syncs with your account, and Home stops showing it meanwhile (this computer must be signed in to your account). Only a job with a run going can't be swiped; a job with a run going can't be archived, and Home says so. Archiving or restoring a job does the same on all your computers.

The sidebar's **Computer** dropdown switches between your computers. The page then shows the project as that computer has it: jobs you start run there, and its jobs, run logs and settings are kept in its copy of the project (`.orchestrator/`). Any of your computers can start work; a job belongs to one computer at a time, and opening it on another moves it there (see below).

Each computer on **Manage computers…** is a short card: its name, one status (**Connected**, **Checking connection**, **Repairing connection**, **Setup required**, **Connection unavailable** or **Offline**), when it takes jobs from your other computers, and one main button for what to do next: **Open**, **Set up connection** or **Enable Funnel**, **Fix connection**, or **View saved work** for an offline computer that has a saved copy. While a check or repair is running there is no repair button, and a check that hasn't finished after three minutes is shown as **Connection unavailable**. The **⋯** menu on the card holds everything else: **Computer settings**, **Computer details**, **Connection help**, **Set up stable connection**, **Update Orchestrator**, **Unattended setup** (when a setting needs changing) and **Remove computer**.

In **Computer settings**, **Take jobs from my other computers** is **Whenever available** (when it has room), **When plugged in** (the default), **When idle** (after 10 minutes without keyboard or mouse use) or **Never**. It only limits work other computers ask it to do; jobs you start on it are never held back. Even when it allows, a computer still turns work down when it's short of memory or disk, and says why.

**Computer details** (in the card's **⋯** menu) shows what the card leaves out: its chip, cores and memory, the AI tools signed in there, local models, free disk, operating system, Orchestrator version, how it is connected, when it was last seen and when its saved copy was taken. Under **Right now** is anything that would slow it down or stop it taking work: memory under pressure or swapping, slowed down by heat, on battery or in Low Power Mode, builds running or Unity open. The card itself only warns when the computer is of little use: no AI tool signed in, or very little free disk. Each computer reports this every few minutes; nothing is shown for an offline computer or a report more than 15 minutes old. A saved copy of an offline computer is read-only and may be out of date or incomplete; it says when it was taken. Computers on the same AI subscription (Claude, Codex or the Gemini CLI, recognised without sending your account details) also share usage limits: when one runs out, the others wait for the reset too instead of hitting the same wall. For a tool it can't recognise (Antigravity, OpenCode, or one signed in with an API key) that's signed in on two or more computers, **AI subscriptions** below the list asks whether they share it: **Same subscription** shares their usage limits too, **Separate subscriptions** undoes it. If you later sign one of them in to a different account, choose **Separate subscriptions** for it. See [Control plane](control-plane.md#ai-usage-pools).

**Jobs on your other computers.** Home also lists the jobs your other computers run in this project, with the same state their own job page shows ("Blocked: Git is locked", "Tests passed, not committed", the run working now and its step), usually within 10 seconds of a change. The computer running a job is its one source of truth; your account only holds a read-only copy for the others. While a job runs, each finished task is pushed to the job's own branch (never the base branch), so if that computer fails, at most the task in progress is lost. Opening an idle job from another online computer automatically brings the job's latest record, branch, and unfinished work here and opens it locally (toast: *Latest job info synced*). When a run is actively executing on another computer your browser can reach, opening the job switches to that computer and opens the live run. Use the **Computer** menu to switch back. If the browser can't reach it, the job instead offers **Switch to `<Machine>`** or **Stop & take over**.

### When a computer is offline

Your other computers never need the one that has a job to be online: what a job needs is on your account or on GitHub
before that computer goes away.

- **One owner per job.** Each job has an ownership number; picking a job up on another computer raises it. The computer holding the
  highest number owns the job, and any other copy steps aside (**Last worked on <computer>**), even if its computer was offline during
  the move and syncs late. Copies brought over by an old project download never win.
- **A job runs where it can.** Each computer tells the others, through the project's repository, what it has for the project: build tools,
  Unity versions, a Unity license. A job whose build needs something this computer lacks isn't started here, with no AI asked. If
  another of your computers has it, the job moves there by itself within a minute or two (**Switching computers**), with its finished and
  unfinished work, in YOLO or not. If that computer is off, the job says **Waiting for computer** and moves when it's back. You are only asked to
  install or activate something when none of your computers has it. a moved job says why it moved, and **Job settings…** in the job's `⋯` menu limits which computers may run it. A job stays where it is while it can run there, and one
  limited to certain computers never leaves them. It needs jobs shared between your computers for this project, and Orchestrator running
  on both; without that, set the computer up or use **Continue on**. If its work can't be uploaded, it stays and says so.
- **Machine-agnostic switching.** Opening an online, idle job from another computer automatically brings it to the machine
  you're using (latest record, branch and unfinished work) and opens it locally.
  A job on another computer is the same job page, read-only until it is brought here: its state, plan, tasks, runs and
  documents are the last shared copy, with the same wording as for a job kept on this computer (the state is worked out
  here by the page's own rules, not copied from the other computer's label). A strip above it says where the job is and how
  fresh the copy is, with one button, **Continue here**. Pressing a job's own next step (Fix plan, Approve,
  Resume…) does the same and then runs it. While another computer is running the job, opening it
  takes you to that computer and its live run; to continue elsewhere, stop the run there first.
- **Every job is reachable.** Each computer sends your account a record of every job that changed, not only the newest
  ones, so you can continue any unfinished job from another computer.
- **Unfinished work.** About once a minute, a paused or failed job's uncommitted files are backed up to GitHub, on a
  hidden ref of the job's own (your files, what's staged and the branch are never touched). Picking the job up elsewhere
  brings them back too, unless that would overwrite files changed there; then the job page offers **Bring the unfinished
  work here** once those are dealt with.
- **Freshness.** The strip says three things apart, because they are different: the computer's connection ("Work was
  interrupted when Mac went offline", "Mac, which was handling this job, is offline", "Can't connect to Mac"), whether
  sharing works ("Sync is off", "Sync failed. You're viewing the last saved version", "Some recent work may be missing",
  "Unable to confirm whether all changes are available", and "All saved work is up to date" only for a computer that is
  online and was written to within five minutes), and how old the job information and the unfinished-file backup are
  (shown separately). An offline computer is never described as up to date. **Continue here** asks first
  when the other computer isn't reachable, showing the age of both, and not at all when it is.
- **Newer work on a reconnecting computer.** A computer that comes back with commits or files it never uploaded, for a job
  that moved on without it, tries to save them to a side branch, `<branch>-from-<computer>`, rather than overwrite the
  newer copy, and the job's page there says where, or that it couldn't. Orchestrator doesn't promise more than that.
- **Archive and Restore** apply on every computer.

**When syncing fails.** If this computer can't check in with your account, send its job updates, or back up a job's
branch or unfinished work for more than 10 minutes, Home shows a warning: since when, what your other computers see
instead, and what to do (back online, sign in again, or fix the GitHub sign-in). **Sync details** lists each kind of
sync and when it last worked. A job whose latest commits or unfinished files couldn't be backed up says so on its page.
Brief blips (a laptop waking, a Wi-Fi hop) aren't shown, and everything retries by itself.

The one thing no design can fix: work done while a computer was cut off reaches the others only once it reconnects.

### Stopping, crashes, resuming and taking a job over

- **One run at a time.** A job is worked on by one run at a time. If you press Continue, Approve, Revise or Answer while it is, you are told which run has it and nothing is started or changed. Wait for it to finish or stop it first. Discarding or deleting a job is always allowed.
- **Stop and Continue.** Stopping ends the run and everything it started. What was finished and committed stays; the tasks that were still being built are built again from the start, in fresh copies, so half-finished edits are never carried over. Continue right after Stop is safe.
- **If the app or the computer crashes.** Nothing the run started carries on without it: its task workers and AI calls end with it. Work already committed is kept. When you continue the job, only the unfinished tasks are built, once.
- **Recovering from a run's page.** A button on a run's page acts on the job, not on that run, so the server checks
  it. If the job has finished, or a newer run has taken over, the request is refused ("This job is already complete." or "This run is out of date: the job has had a newer run since.
  Open the job to see what to do now.") and nothing starts. A started recovery records which run it came from.
- **Continue here on another computer.** The job moves only if the computer that had it has not been working on it recently. If it has, you are told which computer and roughly how many minutes to wait; nothing is moved. If it is switched off or has lost its connection, wait for that time to pass and try again. A computer that was cut off and comes back cannot change the job or add results to it afterwards, but it may have kept working until it noticed; Orchestrator treats a computer that has gone quiet as probably gone, not as confirmed stopped. When the record of who has a job is damaged, the job is not started or moved, and you are told how to clear it.

### Job page

Each job page is focused on getting the feature realized and reviewed, with plumbing tucked out of the way:

- **Agile iterative lifecycle stepper.** Shows the current iteration badge (`↻ Iter N`) alongside **Plan → Build → Verify → Document → Decide** (automatically omitting **Document** on quick, bug, and tests-only jobs when no docs are affected) on the job's **History** page (the Run page is only that run: its status, steps and logs). **Plan** stays approved across fix and change cycles; when a new iteration loops back into **Build** or **Verify**, downstream stages partially reset (`Pending re-verify` / `Pending re-check`) until the new iteration passes. In **Decide**, the hero shows the recommended next action (release/merge) alongside direct routing controls: **Build again** (fix an implementation issue while keeping the goal), **Frame again** (revise the goal/plan before editing code), **Try again** (re-verify without code changes when evidence is inconclusive), or **Pause / Close** (archive and move on).
- **Hero status, Plan correction & Stop/Pause lifecycle.** Shows the job's current state and primary action. When the Senior Architect flags a correctable plan gap, the status card shows how many fixes the plan needs, each problem in plain words, one-click **Fix plan**, the **Reviewer's notes** (the technical wording), and **Add a note for the planner** (sent with the list). Stopping a run transitions the status card and AI orb from **Stopping…** (frozen progress bar) to **Paused by you** (static pause icon, timestamp, preserved progress, **View run**, and a context-aware primary action such as **Resume planning**, **Resume job**, **Resume debugging**, or **Retry**) while preventing Autopilot or background schedulers from restarting it automatically. Unexpected worker exits show **Interrupted** or **Needs attention** with `last_error`, unreported run failure headline, or structured problem summary while skipping already-cleared blockers, and starting a new run clears stale `last_error`. When ready for review, a structured summary separates the file count and `+add/-del` diffstat, compact file chips, and **Inspect diff ↓** / **Open PR ↗** actions.
- **Job blocked.** When something has to be set up or provided before a job can go on, its status card lists everything in the way: a
  license, a missing program, a file or folder. It says how many prerequisites remain, and lists exactly those. Each has its own line with what it's for, which tasks wait for it and what you can do:
  **Check license**, **Add reference**, **Install** (a program Orchestrator knows how to install), or a link to the owner's official page
  with its terms. None comes before another, and each is ticked off as soon as it's there. The job carries on by itself once the last one
  is; until then it doesn't, whichever you solve first. A missing thing that only some tasks need holds just those tasks; it isn't counted, and is listed
  under **Needed by some tasks only**.
  Amber means something is missing and nothing failed. Red is for work that failed. **Computers and technical details** says which of your
  computers could run it, and why not. Orchestrator never downloads from an address an AI suggested; you do that, then add the folder.
  Planning lists what the job needs before any work starts: source files, access, licenses, reference material, tools and what proving
  it takes. Before asking you, Orchestrator looks on this computer and in what earlier jobs of the project found. A job that is stopped
  is searched for again by itself, once, when it moves to another computer or gets new references: first without an AI, then with a
  short AI run that only reads and also looks for a way to do without it.
  **Verification** checks the result against your requirements using tests and code review. **Blocked** means a prerequisite is missing. For example, a coverage job may be waiting for another job to create the source files. **View requirements** jumps to the missing items on this job. Expand **What needs checking** to inspect the individual conditions. Once checking starts, the list of requirements opens by itself. While a run is building, testing or reviewing the finished work, the card says which of these it is doing now and marks each unproven requirement **Checking**. One review judges them together, so they usually settle at the same time. If you close the list, it stays closed. Pending checks have no verdict yet.

  **Find alternative** asks the AI again whether the job can be done in full without it. The answer is shown under it. If there is a way,
  **Update plan** takes it; your requirements stay as they are, and the job keeps asking until a plan works without it.
  Tasks that don't need a missing thing still run. Nothing that stopped for one is tried again until it's there.
  **Once it's added**, a job that stopped for it goes on by itself: the AI looks whether it's really there (a short run that only reads),
  and the job resumes if so. If it isn't, or the AI can't tell, the job says so and waits for you. A job you paused stays paused.
  **Found once, kept for the project.** A file or folder found to have what a job needed becomes a project reference, with what it has and
  which computer it's on. Later jobs that need the same thing get it without asking. Remove it on the Product page to stop that.
  **Missing on one computer isn't missing on all.** When a job changes computers, what it lacked is looked for again. A project file its
  plan called absent that is here counts as found, and the job offers **Update plan** rather than building a plan made without it. A folder outside the
  project that the project's docs name is shown with **Use it**: nothing reads it until you agree, and only an owner can.
- **References.** Everything the AI was given to work from: files, project documents, links, connected-app items and logs. They're on the job's Plan view, where the fields to add one
  are laid out: it works at any point in the job, with an optional note on what it's for. Nothing is re-planned, and nothing runs unless the job stopped for it (see **Job blocked**): one added during a run
  is read at the next step, one added to a plan waiting for you is read if you revise it, and a finished job stays finished.
  **⋯** edits, replaces or removes one; the original file is never deleted. One whose file is gone says so.
  When you add one for something the job needs, tick everything the reference contains: one folder can have several of them. If something already on the job has it, **Use existing
  reference** says which, so you don't attach it twice. Each reference lists what it's said to contain and whether that was found. The AI finds out for
  each one by itself when it plans or builds, or when the job is stopped for it. The status card says why the last run stopped and, apart from that, what is
  missing. Its button is **Resume** while something can be done without it. A job that finishes a smaller
  plan while something is missing says the original request isn't fully met. Adding something never counts as proof: checks still have to pass.
  Adding what a stopped job was missing any other way changes its button too. When the name or note matches what was missing, the job says what can be
  checked again and what is still missing, and offers **Resume work**. If its plan was made without it, it offers **Update plan**. If
  only another computer has it, it offers **Continue on** that computer. Finished work and an
  approved plan are kept, and the work still has to pass its checks. So say what a reference is for: that's what is matched.
  Files you upload go with the job to your other computers, through the project's private repository. A job doesn't start where one
  hasn't arrived; it says which. They are never sent through a public repository: attach them again on the other computer.
  **File or folder on a computer** uses something where it is, such as a game's client folder: nothing is uploaded or copied. First allow
  the folder on that computer (none is allowed to begin with; whole home folders and folders with keys are refused), then choose it or
  anything inside it. Pick another of your computers at the top of that list when it's connected. Work that needs it starts only on a
  computer that has it; the job says so, and **Choose on this computer…** adds where it is there. If the plan says only some tasks need
  it, the others can run elsewhere: the job does what it can, then stops and says which computer to continue on. One saved for the
  project isn't opened to every job: only to those you add it to, and those that need something it was found to have. AI tools can read it but not change it: macOS or Linux refuses the write. They can still send what
  they read to their provider. An AI tool working under this rule can't run commands that start a macOS sandbox of their own, such as
  `swift build`; Orchestrator's own build and tests aren't affected.
  **Project references**, on the Product page, are saved once for every job: tick **Make available to other jobs in this project** when
  adding one to a job, or add it there. The AI is told each one's name, purpose and location on every job, and opens it when the work
  needs it. They stay on the computer you add them on. Removing one leaves the jobs already using it as they are.
- **Tasks & Runs.** **Tasks** appear above Plan with completion, details, editing controls, and how many runs worked on each task (unattributed work runs attach to the job's current task). Feature-task runs also show each task's outcome and the checks or changed files behind it. Directly below Tasks, the **Runs** table uses the same layout as the Jobs table, showing the latest 5 runs with a **Show more** button up to 25 runs.
- **Plan.** The opening bullets summarize the job's scope, acceptance criteria, and constraints. **Full brief** opens the complete Markdown and lets you download it. **Edit brief** updates the saved brief the reviewer reads. When the job is ready for a revision, select **Revise the plan using this brief** to send your edits to the planner. Approve the revised plan before the builder runs it.
- **Revise plan** opens one field. Describe the change, where it applies and how to check it. Choose **Update plan** to replan the same job. Completed work carries forward. With YOLO off you review the plan first. With YOLO on, work continues automatically when the checks pass. Expand **Last revision** in the plan to see added, modified and removed tasks.
- **Job settings** opens with **YOLO** and **Free AI only**. Saving with YOLO newly enabled can start a ready plan immediately. A project-wide free-only rule stays locked. Expand **AI models** to choose a planner, builder or reviewer, or **Reset to automatic** to clear all three choices. **Computers** appears when there are multiple computers. The current computer always stays included. **Organization → Feature** appears when the project has features. **Save** applies only changed settings.
- **A job's `⋯` menu** holds its secondary actions; what to do next is always the button in the status card. It shows only what fits the job's stage: **Revise plan…** (while there is a plan to change), **Review changes…** (ready for review: have one of your AI tools review them), **Save as workflow…** (ready for review or completed), **Share & export…** (choose the ZIP bundle or Markdown snapshot, then select **Download**), **Job settings…**, then **Archive** (or **Reopen**) and, last, **Delete job…**. The job's GitHub issue, pull request and tickets are links beside its title. **Download ZIP** fetches the job bundle with authentication whether you're using localhost or the hosted web app.
- **YOLO** and **Free AI only** are chosen when you start a job and can be changed in **Job settings…**; a job has no Settings page.
- **Finishing a job always goes through verification.** **Merge & complete** and **Mark complete** are refused while a required outcome is unmet or unverified, from the web app and the console alike. Marking a job complete also closes its GitHub issue. Closing the issue on GitHub yourself doesn't finish the job: it stays where it is until it is verified or put away. A job you archive before it is finished is shown as **Abandoned**, never Completed, and Restore brings it back. In the console, **Close issue** on an unfinished job offers to abandon it, closing the issue as *not planned*. Restoring a job doesn't reopen its issue.
- **Lean behind-the-scenes execution.** Non-overlapping jobs run up to 2 at once in isolated git worktrees by default; internal `.orchestrator/` and AI-tool dotfiles (`.claude/`, `.codex/`, `.gemini/`, `.poolside/`, `.cursor/`) are filtered out of review diffs and unsaved-file counts; fix loops pass a compact **Iteration Ledger** (ruled-out hypotheses, failing tests, modified files) so models don't re-explore dead ends; and planners follow YAGNI minimal vertical-slice scoping.

### Updates, local Ollama models, disk cleanup & navigation

- **Updates & machine failover (`Settings → Updates` & `Settings → Machines`).** `Settings → Updates` shows all paired computers in a **Machines** table (`Machine`, `Version`, and right-hand action slot with a disabled **Up to date** button or active **Update** button, plus a **Local** badge on the connected computer). Opening the page automatically checks every online computer for updates. **Update all** checks reachable machines and skips current installations. The page stays open and reports confirmed updates, current versions, unreachable machines and failures. If a restart prevents confirmation, the result says so. Check again once the machine reconnects. Auto-update toggles (**Auto-install minor updates**, checked every 5 minutes when idle, and **Auto-install breaking updates**) sync across all online paired computers. When a job stops on a machine blocker (low disk space — whether from a structured blocker, `last_error`, a failed run headline, or live `state.disk_low` taking priority before showing **Run fix** / **Resume** / **Start** on local jobs — expired sign-in, missing tool, or simulator) and another online paired Mac has the same project with ≥15 GB free, the job hero offers **Free space** and a 1-click **`Run on <Mac>`** failover button; enabling **Auto-handoff jobs on low disk space** in **Settings → Machines** automatically moves and runs those jobs on the ready peer.
- **Disk cleanup (`Free up disk space`).** Recognizes and safely clears Xcode `DerivedData` (including `CompilationCache.noindex` and `Index.noindex`), iOS Simulator caches, VS Code caches, per-project Unity/Gradle/SwiftPM caches, and global developer caches (`npm`/`npx`, `pip`, `uv`, `Homebrew`, `CocoaPods`, `SwiftPM`, `Hugging Face`). Unity cache cleanup checks for active `Unity`, `UnityShaderCompiler`, and `UnityPackageManager` processes while ignoring the persistent background `Unity.Licensing.Client` daemon.
- **Sidebar & connectors.** **Xcode Cloud** lives under **Build & ship**; **Git setup** lives under **Configuration → This project** (with simplified 3-step source control instructions, collapsed pros/trade-offs, and a yellow warning with explanation for missing GitHub job labels); **Tester build setup** is linked directly from **App delivery**. Connector modals show a primary blue **Login ↗** button with divider spacing and a **`Get token ↗`** link next to every token field, and **Sentry** auto-detects your organization slug from your auth token (`GET /api/0/organizations/`) so you don't need to enter it manually.

### Choosing a local model

On the Mac running Orchestrator, install and start Ollama. As the owner, open **Settings → AI providers & models → Ollama → Manage models**. Suggestions appear here instead of on Home.

1. Choose **Ask AI**, **Coding advice** or **Reasoning**. Direct Ollama models can suggest code. For **Edit files**, choose an agent with repository and shell access.
2. Choose a **Context** size to estimate how much memory a conversation needs. Larger contexts leave less room for other work. Changing either selector only updates the estimate. It does not assign a model to a job.
3. Check **Installed** first. **Recommended** marks the best fit among eligible installed models. **Lightweight** marks a smaller alternative when available. **Top benchmark** highlights a distinct eligible option with the highest published score for the task. A faster model that leaves more memory free may still be recommended.

   Coding advice uses LiveCodeBench v6. Reasoning uses GPQA Diamond. Ask AI averages the two. These are published results, not measurements on your Mac. Models without comparable scores can still appear.
4. If you need another model, look for **Suggested download**, filter by size or enter a custom tag. Only curated models receive recommendations. A custom model can still appear under Installed.

If no model fits, try a smaller context or check again after a build finishes. Suggested downloads leave at least 15 GiB free for builds at the time of the estimate. Manual downloads can use that space. If Ollama is unreachable, start it and reopen the list.

Other online Macs may show an installed count. Switch to that Mac to inspect its models. A remote Ollama server shows its inventory without a fit estimate based on this Mac.

For example, on a 16 GB Mac, compare `qwen3.5:4b`, `qwen3.5:9b` and `gemma4:12b`. If you are building a project at the same time, the smaller model may be the only one recommended. A missing benchmark score does not mean a model failed.

See the [full catalog and memory thresholds](ai-workflow.md#local-catalog-reference). For details, see [How Ollama suggestions work](ai-workflow.md#how-ollama-suggestions-work).

### Ask AI

The chat button on Home opens a conversation about the project. Ask anything: what the product is, what changed last week, what's left in the requirements, or why something was built the way it was. It can't change code or files. When something should change, it says what, and you start a job for it.

Choose the kind of AI at the top of the panel. Each option shows the model it will use on this computer:

| Option | Which models | Good for |
|---|---|---|
| **Free** | Models that cost nothing to run: local ones (Ollama), free hosted ones (OpenCode), or ones a subscription already includes | Quick questions. Answers may be simpler |
| **Balanced** | Good paid models that aren't the most expensive, such as Claude Sonnet | Most questions |
| **Complex** | The strongest models, such as Claude Opus | Hard questions. Costs the most |

Only models that are ready on this computer count. An option with nothing set up is greyed out and says what to set up. Your choice is remembered. If the chosen option's model doesn't answer, up to two others **of the same kind** are tried. A Free question never ends up answered by a paid model: if no free model answers, you get an error, not a more expensive answer.

Every question goes to the model with the project as it is right now, so whichever model answers knows the same things:

- the product requirements and the documents attached to them;
- the README, AGENTS.md and the files under `docs/`;
- the current branch, recent commits, uncommitted changes and branches;
- the jobs;
- the conversation so far;
- the files your question is about, if it names a file, a function or a subject found in the code. **Looked up in … files** under the answer lists them, with the lines read.

An AI that can open files may also look further in the project. It can read it, not change it, and it can't open keys or `.env` files.

Free models get a smaller share of all this, because they handle less text. The conversation is saved with the project, so it's there on any device. **Clear** removes it for everyone on the project, so it takes a second tap. While an answer is coming, it shows which model is working and for how long, and **Stop** cancels it.

### Preview on a job's page

When a web job has something built and its branch is the one checked out, its page shows a **Preview** card under its progress: a screenshot from the
last design check, what is included. Choose the screenshot to open the app. It opens the app running on this computer, else
the published link, else the Preview page, which starts the app. **Updating** means work is under way; **Older build** means the published
link is behind the branch. Once the card scrolls away, a **Preview** button stays in view. Nothing is shown until there is something to open.

### Live preview

For a web project, choose **Preview** beside the chat icon in the upper right of Home. Preview shows the current branch in the project header and runs the app with local changes included. It starts by itself when you open it. Use **Back** to return or switch pages from the project navigation. The frame says what's going on:

- **Starting live preview:** the dev server is starting. **Show log** shows its output.
- **Live preview couldn't start:** **Try again**, or **Show log** to see why.
- **Live preview stopped responding:** **Try again** restarts the dev server, or **Dismiss**.
- **The preview isn't running:** **Start live preview**.
- **cloudflared is needed to open the preview on another device:** opening the preview from a phone or another computer gives it a private link through `cloudflared`. If the computer running Orchestrator doesn't have it, the preview says so first. The owner chooses **Install cloudflared**, confirms in the dialog, which shows the exact command (`brew install cloudflared`) and which computer it runs on, and the preview opens once it's installed. Without Homebrew the card links to it instead; other members are told to ask the owner.

In the header, choose **UX review** to inspect the interface. Project owners can choose **Public link** or **Manage public link** to publish or update a shared link, copy its address, see its expiry date, and choose whether to publish automatically when a job is ready for review. A public link uses the last commit; uncommitted work stays in your private live preview. It needs the Firebase CLI signed in (`firebase login`) and nothing else: if the project has no Firebase setup, the first publish creates a free Firebase project for it and reuses it.

To report a problem, choose **UI Select** (the blue button in **Quick actions**, at the top of the page, while the live preview is running), then click the part of the page that's wrong and **Add to message**. It becomes a chip, with a small screenshot, above the text box. Remove a chip with ×. Describe what's wrong and **Send**. It becomes a new job, planned straight away, and you stay in the preview. **Follow it** in the message opens the job. Problems the page detects by itself, such as errors in the browser console, are listed under the frame with **Fix with AI**.

The live preview isn't a job: it isn't counted among running work or listed on Activity.

If Preview needs a newer Orchestrator, a supported Mac app can update automatically. A modal shows the computer's reported progress, waits for running jobs, and reconnects before trying Preview again. **Cancel update** cancels the request on the computer; the modal stays on **Cancelling…** until the computer confirms. During final installation, cancellation is disabled so the app can finish safely.

Older CLI installations and Mac apps without the cancellable updater need a one-time upgrade first. The modal directs you to **Computers** rather than claiming an update has started. A failed, cancelled, or unavailable update does not start over by itself; **Try update again** explicitly starts another attempt when supported.

### Adding an existing project

**Add existing**, on the Projects page, has three tabs:

- **Discovered:** projects already on this computer. It looks up to three folders deep in `~/Developer`, `~/Projects`, `~/Documents`, `~/Code`, `~/src`, `~/Desktop` and your home folder. It finds Git repositories, Xcode and Swift projects, and folders already set up for Orchestrator. Several folders of one project, such as its worktrees, are listed by folder name, and a worktree says which checkout it belongs to. Projects you've already added aren't listed. Looking usually takes a few seconds. If it takes more than a minute it stops and offers **Try again**.
- **GitHub:** the repositories your GitHub account and its organisations can open, newest first, private ones included. Ones already on this computer are marked **On this computer**. **Clone & add** downloads one into `~/Projects`, or `~/Developer` if you use that, and adds it. It never downloads over an existing folder. This needs the GitHub CLI (`gh`) signed in on the computer.
- **Custom Path:** type the path of any folder.

A project found in a folder that isn't set up for Orchestrator yet goes through the setup steps first.

Something not listed? Check whether it's deeper than three folders, inside another Git repository, or in a folder macOS hasn't let Orchestrator see (Documents or Desktop). Add it under **Custom Path**.

### Messages

What the app has to tell you appears in the message bar at the top of the page: something you did worked, something failed, or a note. Errors are written in plain words with what to do next. Sign-in errors are reworded too: for example, "This sign-in method isn't turned on yet" instead of Firebase's own text. Each message has a close button, and hovering over one keeps it open.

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

3. Follow the installer prompts. It displays a connection code and a link. Open the link and confirm the Mac while signed in to the account you want to use. Alternatively, on the website, go to **Connect a Mac that already has Orchestrator**, enter the code and select **Connect Mac**.
4. Let the installer finish. It starts Orchestrator at login. The Mac appears in your computer list when its connection is ready. You can then open the hosted app on your computer or phone.

The profile button, always at the right of the top bar once you are signed in, opens **Account settings** (your avatar), **Preferences** (appearance and notifications on this device), documentation, support and sign out. Appearance and avatars are saved in the current browser. When no computer is connected, support opens your email app with the message addressed to the support team.

The same process works for your first Mac. Each remote Mac connects over the internet, so neither SSH access nor Tailscale is required for account pairing and hosted access. Other machine-to-machine tasks may require their own network access.

The installer checks for Python 3.11+, Git, pipx and cloudflared, and installs missing dependencies where supported. To skip the login service, append `-s -- --no-service` to the `sh` command. Use `-s -- --dry-run` to see the planned steps. Running the command again on a Mac that is set up and running changes nothing; add `-s -- --reinstall` to install it again.

**A Mac that already has Orchestrator** doesn't need installing again. Open the website on that Mac: if it finds Orchestrator there, select **Connect to this account** (or **Connect this Mac**) and then **Connect** in the box that appears on the Mac. Your browser may first ask to let the site reach apps on this device. If it doesn't find it, use the steps below. Run `orchestrator connect` on it and confirm in the browser page it opens (or type its code on the website). If it is connected to a different account, it says which one and changes nothing: the owner can share it under **Settings → Access & permissions → Add email** (accept the invitation on your computers screen), or `orchestrator connect --switch` moves it. Your projects, settings and AI sign-ins stay on the Mac. Nothing changes until the new account confirms; the previous account then loses the Mac, and whoever uses the new account can open its projects, jobs and logs. Emails listed under **Who can sign in**, and the git email, keep their access. A Mac has one owner account; the accounts it is shared with are members, who can use it but not change its settings, keys or access.

`orchestrator connect --status` shows which account the computer is on, and `orchestrator disconnect` removes it. See [Control plane](control-plane.md) for how it works.

Access and security:

- The server listens on `127.0.0.1` only. The printed URL carries the access token, kept in `~/.orchestrator/ui_token` (delete the file and restart to change it). Opening the URL once stores the token in a cookie, and every API call needs it. The access token is the owner's key: anyone holding it can do everything, so don't share it.
- On the hosted app, a link can never supply a backend address or an access token: it only talks to computers your account vouches for, and the sign-in token for your account goes only to those. A link with `?backend=` or `?token=` in it is ignored there. (On a computer's own address, `?token=` still works, as above.)
- Signing in with Google, Apple, GitHub or email works for the emails listed under **Settings → Access & permissions**: your git `user.email`, `ORCHESTRATOR_ALLOWED_EMAILS`, `allowed_emails` in `project.json`, and emails added on that page. Each sign-in gets its own token, never the access token. It lasts 30 days, is listed on that page, and stops working as soon as its email is no longer allowed. Only a hash of each is stored, in `~/.orchestrator/ui_sign_ins.json`.
- **Sessions** shows this browser first. **Other sessions** groups unexpired sign-ins by email. One person can have several sessions. **Sign out** ends only this browser’s session.
- Owners can expand **Recent activity** to review the latest 30 events. **Sign-ins & permissions** groups sign-ins, access changes, denials and settings changes. **Other activity** includes job runs and automated events. Each list starts with five entries.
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

- **Break down from the PRD** uses the technique that fits what you've written (a story map for the flows people follow, a top-down work breakdown for technical products, a short list when there's little to go on), or the one you pick in the Technique menu. A short PRD gets a few broad epics and questions; a detailed one gets a finer breakdown with requirements. For a complex or large product (several major capabilities that depend on each other, or a platform built over phases) the breakdown also proposes a **roadmap**: milestones, each a measurable outcome with acceptance criteria, in the order to deliver them, starting with the foundations and a thin end-to-end slice. Only the first milestone's epics get requirements, stories and code paths; the epics of later milestones are a name and a sentence, and are planned when their turn comes. The foundational decisions that define the product come back as questions with a recommendation. Approving epics creates the milestones, and no epic of a later milestone starts until the one before it has been demonstrated. A smaller product gets no milestones.
- **Approve** the ones you want (ticking one ticks what it builds on). Each approved epic becomes a feature and a **job marked Epic** that waits in the Backlog filter on Home. **Make a plan** runs the usual planning for it; nothing runs, and nothing is asked of you, until you do. Once the plan is written the epic says **Plan ready**, and **Review plan** opens it for your approval. Declined epics are kept and can be brought back.
- **Build the plan** (on the Approved card) plans and builds several approved epics for you, in the order they depend on each other, with the MVP ones ticked to start. Epics that don't depend on each other are built at the same time, up to **Jobs at once**. Tick **Approve plans automatically** to skip approving each plan (a plan with a question or the architect's concerns still waits). Its progress shows above the Approved card, with **Pause** and **Stop**; stopping starts nothing new and leaves running jobs to finish.
- **Check together** (on the plan's progress card) merges all of the plan's job branches in a scratch checkout (yours isn't touched) and runs the build and tests on the result, since each job only passed on its own. It names any branches that conflict, and says if the combination fails. When they work together, the combination is kept as the branch `integration/plan-<id>` and **Send to testers** sends it to your device through Firebase App Distribution, the same as **Distribute**. A build that is out of date (a branch or the base moved since the check) or didn't pass is never offered. With only one branch so far, that branch is the build. Sending a build switches the project folder to its branch while it builds, then back; it waits while a job is working in the folder.
- **An epic is complete only when its jobs work together.** If the last combined check of an epic's jobs found a conflict, a build that fails or failing tests, you can't mark the epic complete, and a complete epic whose next check fails is open again (so is a milestone that needed it). If the failure is about something else, such as a test that was already failing, you can set it aside with a reason; that covers that check only. An epic made of two or more jobs also needs a combined check that passed, really ran the build or tests and is still current: with none yet, one that couldn't run or ran nothing, or one that is out of date, it stays open and tells you to run **Check together** (or to set the check aside with a reason). Every one of the epic's jobs has to be in what was tested: its branch is merged into the combination, or its merged commit is already in your base branch. A job that isn't built yet, one whose changes never reached the base, or one merged on GitHub that you haven't pulled is named with the reason, and the check doesn't count until it is there; a job added after the check makes it out of date. Jobs merged before Orchestrator recorded their commit are found by their merge commit; one merged some other way (a squash merge, say) has to be set aside with a reason. Once a milestone's acceptance criteria are shown to be met (you say how each was met), it is complete and the work stops: anything that would make it better is kept as an optional improvement and never holds it open.
- **Product roadmap.** A product planned as milestones (a complex or large one) shows a **Product roadmap** card at the top of the Epics section. What is under way (Now) and what comes straight after (Next) show their progress, acceptance criteria, any decision they wait for, any failed check holding an epic open, and the one thing to do next; later milestones (Later) stay one line until their turn. When every epic the milestone needs is complete (an epic that is still only suggested or was declined keeps it open and the card says to approve it), **Show it…** asks how each acceptance criterion was met and marks it complete; if an epic is reopened and completed again, you show it again; things you'd like better go in as optional improvements and never hold it open. A small product or a quick change shows no roadmap.
- **Jira.** With Jira connected and a project key set, **Send to Jira** creates them there (a Jira icon and key then appear on the epic and its job), and **Import from Jira** brings the project's open epics in as approved epics with waiting jobs. Only the owner of the computer can do either, and nothing is sent until you press the button. See [Product requirements](product-requirements.md#jira).

## Jira & Figma Job Workflows

- **Automatic link detection in New job.** Pasting a Jira issue key or URL (`PROJ-142`), a Figma URL, or other supported integration link into **New job** detects the reference inline and offers **Preview** and **Attach**. If Figma isn't connected yet, **Connect Figma** saves your draft and pending reference, opens Figma sign-in, and returns to your draft to preview the design.
- **Jira requirements & linked designs.** Previewing a Jira ticket extracts its acceptance criteria (without truncating long lists), subtasks, and any Figma references (plain-text URLs, smart links, or hyperlinked text), letting you preview and attach linked Figma designs directly from the Jira card. Imported Jira acceptance criteria are stored on the job with content-addressed IDs (`<KEY>:AC-<hash>`) and enter **Verification** as explicit requirements.
- **Figma multi-frame picker & design fidelity.** On a Figma preview, **Choose frames** searches and selects one or more frames to attach, and **Design fidelity** lets you choose **Match design closely** (`custom`, which adds visual fidelity criteria when a Figma link is attached) or **Adapt to existing design system** (`match`).
- **Requirement evidence & Jira change review.** On the job page, **Requirement evidence** shows each requirement's source (`Jira <KEY>`, `Figma`, `Spec`, or `Plan`), collected evidence (distinguishing `Awaiting visual verification`, `Screenshot available`, `Visual differences found`, and `Visually verified`), and status. **Check Jira updates** compares live Jira acceptance criteria against the job (added, removed, reordered, or unchanged), preserves valid evidence for unchanged/reordered criteria, retains removed criteria in history, invalidates stale evidence on changed criteria, and recalculates completion eligibility without overwriting the approved plan. When a linked job's pull request merges, Orchestrator's merge comment includes a summary of verified requirement evidence.

## Device Logs

Builds running on a phone (Firebase App Distribution, TestFlight) can't be read over a cable from an SSH session, so the app ships its logs to a central store and Orchestrator pulls them back. Sentry Logs is the supported store: the app sends each log entry with a per-launch `app_session` attribute, plus one `remote_log.session_start` entry per launch carrying its build channel, version and build.

### Connecting Sentry from the web app

Under **Connections → Sentry**, **Sign in with Sentry** opens Sentry with a code filled in. Check that the code matches the one Orchestrator shows, pick your organization, and approve. Orchestrator then saves the connection itself: there's no token to create, and the organization comes with the sign-in. It asks for `org:read`, `project:read`, `event:read` and `event:write` (`event:write` lets jobs comment on and resolve issues). Sentry's sign-in tokens last 30 days; the usual reminder appears before it runs out, and you sign in again. Device Logs uses the same connection.

Self-hosted Sentry, or a computer where sign-in isn't set up, uses **Advanced: use a token instead**: a personal token with those scopes, plus the organization slug.

Sign-in needs Orchestrator registered once as a public OAuth application on sentry.io (in Sentry's developer or API application settings). It needs no redirect URL, because the device flow doesn't use one. Put its client ID in `ORCHESTRATOR_SENTRY_CLIENT_ID`, in the `sentry_client_id` setting, or in `CLIENT_ID` in `orchestrator/sentry_device.py` to turn it on for everyone. Orchestrator never needs the client secret.

### From the command line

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
   - The **New job** page starts with one box, **What do you want to build or do?**, which takes anything from a one-sentence idea to a complete PRD (up to 20,000 characters for any kind of job; the first line becomes the title). **Shortcuts** under **Advanced** (Feature, Bug fix, Design, Tests, Quick change) are optional: each picks how the job is planned and shows the details that kind of job usually needs (Bug fix: repro steps, expected result, recent logs and a list of bugs; Feature: who it's for, what counts as done, constraints; Design: look and feel, a design link; Tests: the area to test and specific test cases). Tap a chosen shortcut again to clear it; with none, the request is planned as you wrote it (freestyle). **Add context** beside the request adds references (files, project documents, links, connected-app items, pasted text or a pasted screenshot), product requirements, design specs, logs, or other context to any job, so a feature can carry a crash log or a bug a design link; **Remove** takes added context away again, and only the context on screen is sent. What you typed, your files and your links stay when you change the shortcut. Look and feel starts at **Match this project's existing look**, and no log is ticked for you: the newest log from the last day is marked *recent: probably this problem*. **Suggested** context appears under the shortcuts as you type: a crash or error suggests logs and repro steps, a redesign suggests a look and feel and a design link, tests or regressions suggest an area and test cases, and rankings, payments, sign-in or privacy suggest saying what counts as done and what to leave out. Tap a suggestion to add it or ✕ to dismiss it; nothing is added by itself. These come from simple word rules, so they're instant and free, and a request they don't recognise just gets none. Several problems pasted together get **Use Bug fix**, which makes each its own job, and a request for something new gets the *define the product first* prompt when nothing says what the product is. **Continue** asks one AI model to read the request before the job is made (one you are signed in to, and a free one with **Free AI only**; if it can't be read, **Create job** still plans it as you wrote it): it shows how it read it (for example *working product · engineering + design · feature*), more context that could help, and up to three optional questions about things that change what gets built (which attempts count toward a ranking, who can see something), each with a recommended answer, **Let AI decide** and **Something else…**. It never plans, and it asks nothing for a small, clear request. Your answers go to the planner as already answered, so it won't ask them again. If what the job should make is unclear (change the app, a mockup only, or tests only) and no shortcut says, that one question must be answered before the job is created; a mockup or tests answer makes it a Design or Tests job, which can't change app code. **Skip refinement and create job** skips the reading. With **YOLO** on there's no Continue, and with **Use free AI only** the reading uses a free model, or is skipped if none is set up. If the reading fails, the job is created as written. **Which planner a job goes to.** A shortcut always decides. With none, an answer to *What should this job make?* decides (a mockup or tests only makes a Design or Tests job). Otherwise Continue's reading may send a plain fix (something broken, no new feature or design) to the bug planner; everything else is planned from your own words. The reading never makes a job mockup-only, tests-only or a quick change by itself: those change what a job may do or skip the plan you approve, so only you choose them. The job page says which it was and why, under the job's header (for example *Continue read it as fixing something broken, so it's planned as a bug fix*). **If planning doesn't finish.** A job is only saved once its plan is made, so what you asked for is kept from the moment you press Create until then (`.orchestrator/ui/new-job-requests/`). If the planning stops without making the job (the computer restarted, no AI model had usage left), Home shows **A new job's planning didn't finish** with what you asked for and its options (YOLO, starts by itself): **Resume** starts planning again exactly as you asked. Nothing starts again by itself. **Files for context.** Choose **+ → Add files**. Every kind of job can be given files: drop them on the box or choose them (images, PDFs, documents and spreadsheets, text, data or code files, Figma or HTML mockups, logs; up to 25 MB each), or pick one the project already has from **Add a file from this project…**: its documents (README, AI-tool notes, the markdown under `docs/`, the product requirements) and files attached to earlier jobs. Each shows as a chip you can remove. The planner is pointed at every file to open in full; a log ticked under **Attach logs** has its end pasted in for any job, and so does an uploaded log in a bug report or tests job. A project document is referred to where it is, and only the documents the menu lists can be chosen. **Report-only requests.** If Continue reads a request as asking for an answer or a report rather than a change, *What should this job make?* also offers **An answer or report only: nothing changed**. Choosing it opens **Ask AI** with your request instead of making a job (the button says **Ask AI**): Ask AI reads the project and can't change anything, so nothing is planned or built. **Your draft is kept.** What you type on New job is kept in this browser, per project, until the job is made, so a reload or a closed tab doesn't lose it; it comes back with *Your unsent draft from … is back* and **Start empty** to clear it (a link that fills the form in wins, and a draft over a week old is dropped; attachments aren't kept). **Several bugs, their own evidence.** When a pasted report is split into several bugs, each bug in the list has **Evidence: n of m**: the logs, files and links that go with it. One a bug's text names (by file name) starts ticked for that bug only; one no bug names starts ticked for all; change either before creating. **How New job is doing**, under the form, sums up the jobs made from it: typical time to make one, how many were read first with Continue, questions answered, questions the planner asked again, jobs routed by the reading that then changed kind, and the reading's typical time, retries and free-only use. **A request that says nothing may change** ("a mockup only", "tests only", "just investigate…", "without changing the code") is never planned as a change by mistake: pressing create without Continue, or after Continue read it as a change, shows *What should this job make?* first, and the job is made only once you answer (or pick the Design or Tests shortcut). If the wording doesn't give it away, the planner is the backstop: it says what the request asks the job to make, and when it reads a request typed without a shortcut as a mockup, tests or a report only (and you hadn't said), the job waits under Needs you with *The planner read this as … What should this job make?* and four choices, even in YOLO (it's never answered for you): **Change the app** lets its plan go on (a YOLO job carries on by itself); **A mockup only** or **Tests only** starts a Design or Tests job in its place, linked as superseding it, and puts this one away; **An answer or report only** opens Ask AI with your request and puts this one away. A job made without choosing a shortcut is listed as what planning decided it is (**Feature**, **Bug fix**, **Design**, **Tests** or **Quick change**). Until then its title decides, and it has no type when that doesn't say. This only names the job: it never changes what the job may do.
2. **Adaptive Rolling-Wave Planning (Single-Pass Fast-Track + Two-Pass Epics)**:
   - **Pass A (Living Feature Spec & Ambiguity Assessment)**: Synthesizes a versioned `LivingFeatureSpec` (`.orchestrator/output/<job_id>/spec.json` and `spec.md`) with provenance tags (`[explicit]`, `[code_derived]`, `[inferred]`), checks for outdated/renamed repository paths, and evaluates uncertain decisions across **Confidence**, **Impact**, and **Reversibility**. Following a strict **Hierarchy of Truth (`Code & Manifests > README / Comments`)**, discrepancies between `README.md` or doc labels and verified repository code, manifests, or asset files (`zone-manifest.json`, `.asset`, source files) are automatically resolved in favor of the verified repository file and recorded in `spec.assumptions` (`spec.resolved_conflicts`) rather than pausing to ask the user. For single-slice requests ($\le 3$ tasks, no deferred stories, no blocking ambiguity), Pass A collapses into a **single-pass fast-track** (`"pass": "combined"`) and generates tasks and test cases directly without a second Pass B LLM call.
   - **Time to First Experience (TTFE) Optimization**: Unsafe or irreversible choices (privacy/PII, security/auth, billing, destructive data loss, or costly schema changes) and authoritative product/architecture contradictions (`prd.md#Not this`, `docs/architecture.json`) pause at the **Intent Gate**, whereas reversible product-behavior defaults (such as initial scoring or tie-breaker rules) are recorded as v0.1 **Product Hypotheses** (`spec.product_hypotheses`) so the first playable slice builds immediately.
   - **Pass B (Repository-Aware Execution Planning & Test Case Compendium Sync)**: Runs for multi-story epics or post-clarification plans to plan concise, plain-English tasks (with optional `depends_on` task dependencies) and automated test cases for only the first ready vertical story slice, while turning remaining `deferred` stories into waiting `status: "backlog"` jobs linked to the same feature. Each waiting job is a **part** of the original: it keeps its story's "done when" list and which other parts it waits for, and when you make its plan, the planner is told what the original job rules out, its constraints, and the requirements this part owns. A plan that would build something the original job rules out stops with a question instead. Each part says why it hasn't started: **Waiting for Part 2** (something it needs isn't complete; you can still make its plan), **Ready to plan**, **Planning**, **Planned for later** (its story was marked for later), **Waiting for your feedback**, **Complete** or **Set aside**. Parts whose dependencies are done get their plans made automatically, up to three at a time per job (each plan still waits for your approval); one whose planning fails waits for you. **Single shared branch (default).** By default, every part of a multi-part job builds sequentially on the parent job's single feature branch and pull request: once Part 1 passes its checks and review, the next part starts on that same branch automatically (one active child part at a time so commits never collide) with no intermediate merges required. Final verification runs once on the combined shared branch after all parts pass, and you merge a single pull request at the end (which also completes and archives the parts built on that branch). To give each part its own branch and pull request instead — requiring intermediate merges and allowing up to three independent parts to plan in parallel — turn off **Use a single shared branch for multi-part jobs** under **Settings → Repository → Job integration → Advanced** (`shared_branch_for_parts` in `.orchestrator/config/settings.json`). A part that was split into parts of its own counts as complete only when all of those are (and its own final verification passed), so work waiting on it waits for all of it; a part that waits on the job it belongs to starts once that job's own Part 1 is built. A part that can't be found (deleted, or not synced to this computer yet) stays in the list as *This part can't be found* and keeps the job from completing until it's restored or set aside on purpose. Parts that wait for each other, or for a job that doesn't exist, show *Can't start* with the reason instead of waiting forever. A part keeps its job's limits: YOLO, and *Use free AI only* (including a job allowed only free models). **Evidence and decisions.** A requirement is fulfilled when its part's review marked *every* one of the part's criteria Met (one of three isn't enough). If a part was set aside, its requirements wait for you: **Waive…** one (you say why; it stays on record and can be undone), or revise the plan so another part owns it; the headline says how many need a decision. A part that can't be found can be **Set aside on purpose…** the same way. Final verification needs proof each part's changes are in the combined code: a part whose branch was deleted counts only if its changes are found in the base branch (a squash merge) or you press **Part N was merged**. A passed check belongs to the requirements it checked: amend them and it runs again; a check from before this was recorded says so. A job too deep to have parts keeps what it left for later in a **Left for later** card: make each a separate job, or **Drop…** it with a reason. **On the job pages.** A job with parts builds Part 1 itself, so its Plan, Tasks and Changes cards say **Part 1 · Tasks** and so on: they're that part's, not the whole job's. A part's page says where it sits ("Part 3 of Lobby · in Multiplayer", each a link) and has a **From the job this is part of** card: the requirements it owns, and the non-goals and constraints from every job above it. **Related work** lists jobs linked to this one that aren't part of its outcome and never count in it, each with its state: a bug job made from a defect a Tests job found (**Found here** on the Tests job, **Found in** on the bug job; the Tests job never becomes its parent) and work that **Supersedes** it. **Make separate job** opens a standalone job. **Safeguards.** A job split into parts counts as done once its parts are and its final verification passed (it builds nothing itself), so work waiting on it starts. A completed job with parts can stay on Home for final verification after its parts are archived. A job explicitly set aside stays in Archived when all its parts are archived; if a part is still active, its archived parent can still appear above it. A job whose own Part 1 is built but whose outcome isn't can still take a new required part. A mockup-only or tests-only job, and any job under one, never gets parts that would change the product: what it leaves for later goes to **Left for later**, and a fix for it is a separate job. Final verification passes only when the whole-change review approves, finds no blockers, and marks every criterion Met: a verdict it can't read, a criterion it couldn't tell about or left out, all fail it, and the Parts section says which. The original job's page has a **Parts** section (Part 1 is the story it builds itself) and a headline such as "In progress · 2 of 5 parts complete"; Home lists the outcome, not each piece: a job with parts is one row with a chevron beside it, saying how many of its required parts are complete and how many need you ("1 of 4 required parts complete · 1 needs you"). Open it to see its parts in order, each as "Part 2 · …", with any parts of their own indented beneath, including completed and archived ones. A group opens by itself when a part needs you (and in the Needs you filter); otherwise it remembers whether you last opened or closed it. The filter counts and the Jobs count are of these groups, and Show all pages through groups without opening them. A part whose job isn't on this computer is grouped under a stand-in naming that job. The original job stays in progress, even once its own part is finished and archived, until its whole outcome is complete. A plan that is too big for one job and has two or more outcomes offers **Split into parts**: each outcome (a story of the spec, not a task) becomes a part with its own plan, review and pull request, the job shows "In progress" rather than "Running" and never builds itself, and parts that can start are planned straight away. A plan that is one outcome can't be split this way: use **Revise** to re-plan it as smaller parts. Plan review says up front how a request breaks down ("This is 3 parts. Part 1 is planned now; Part 2 can start alongside it; Part 3 waits for Part 1."), and the job page shows the **Parts** it will make before you approve ("Planned now", "Will wait for Part 1", "Starts once you approve", "Planned for later") with which part owns each requirement. A job in parts keeps the title of the whole outcome ("Complete Albion zones"), and its plan's summary starts "Part 1 of 6: …"; the architect reviewing the plan is given the parts too, so it judges Part 1 as part of the sequence rather than as the request cut down, and can still say the sequence itself is wrong. Parts go at most three levels deep (a large feature, a feature, a part); a part that repeats a job above it, or a part already waiting, isn't made; and a part that owns none of the job's requirements is marked "owns no requirement" so you can check it belongs. When every part is complete, the job isn't finished until it's proven: each requirement must be **fulfilled** (the part that owns it is complete and its review marked its criteria **Met**), and then **Final verification** runs once on the combined code (the job's branch when all parts were built on it, otherwise the base branch they were merged into, waiting for any part still on its own branch). It builds and runs the full tests there, unless they already passed on exactly that code, and reviews the job's own criteria against the whole change, because parts that each pass can still fail together. The Parts section shows each requirement with its owner and evidence and the final verification's result; **Run now** starts it by hand. If it fails, the job moves to Needs you with **Make a part to fix it**: what failed becomes a new part's "done when", planned like any other, and final verification runs again once that part is complete. Only then does the headline say **Complete**. Normalized `plan.test_cases` are automatically synced into the repository's **Test case library** compendium (`docs/test-cases/<area>/TC-<ref>-<nn>.json`) when a job is planned (`new_job.py`), edited in the Web UI (`POST /api/jobs/<id>/plan-test-cases`), or built and committed on the job's branch (`worker_run.py` / `test_cases.sync_job_cases`).
   - **Auto-Passing Lightweight Gates**: Small, low-risk, reversible slices with clean test cases and no manifest changes automatically pass the Intent and Plan gates (`auto_passed_gates: true`).
3. **Success Criteria, KPIs & Guardrail / Counter-KPI Metrics**:
   - Every feature spec includes explicit or implied `success_criteria`.
   - When an analytics or monitoring app (Mixpanel, Amplitude, PostHog, Sentry, Datadog, New Relic) is connected, `spec.kpi_metrics` ties those success criteria to a **Primary KPI** and at least one **Guardrail / Counter-KPI** metric (e.g., error rate, latency, or abandonment counter-KPI).
   - When no analytics app is connected, Orchestrator recommends setting up analytics/KPIs **once** and then stays silent on KPIs until analytics is connected in setup.
4. **Experience, Decide & Refine (`v0.1 → v0.2 → v0.3`)**:
   - Open **Version history** from the job. The newest entry is selected first. Select a dated version to see its summary, feedback, recorded files and commit. Selecting a version leaves the project unchanged.
   - Choose **Restore version** and confirm to restore tracked files across the job branch and any saved requirements. The owner must pause the job and use a clean job branch at the latest checkpoint. If two entries share a commit, only different saved requirements can be restored. Missing code checkpoints and identical versions cannot be restored.
   - Restoring adds a new entry, preserves later versions, resets task completion and requires review. To return to a later version, select that entry and restore it.
   - When a build reaches `review-needed`, the status card offers the recommended primary release action (**Merge & complete** / **Mark complete**) alongside explicit routes:
     - **Request changes**: say what to change in the box; the AI builds it on the same job.
     - In the **⋯** menu: **Revise plan…** when what it should do has changed, **Run tests again** to check this version without changing code, and **Archive** to stop here.
   - Every reaction runs through a 5-way **Change-Impact Classifier** (`visual_or_copy`, `behavior_change`, `new_capability`, `fundamental_rethink`, `undo`), locks previously accepted criteria against regression (`locked_behaviors`), and triggers an **Architectural Refactor Guardrail** when three or more attempts really changed the same files (planned files, undone attempts and trims of unplanned files don't count; the job's version history says so in one line).
   - The **Analytics** page tracks the 5 **Intent-Convergence Metrics**: **Time to first experience (TTFE)**, **Time per feedback iteration**, **Iterations to acceptance**, **Rework & regression rate**, and **User interaction burden**.
5. **Lean LLM Execution & Prompt Guardrails**:
   - Plan quality checks (test cases, size budget, and vertical slicing) run together with at most **1 combined self-correction retry**.
   - **Unfinished planning.** Feature planning checks for an actionable task and a test or acceptance criterion before review. If a model gives an unusable plan or review, Orchestrator asks it once to correct the response, then can try one other available model allowed by the job. An AI model that gives two unusable replies in one run is asked last for the rest of it. When a new-job run still cannot produce a plan or review, Home keeps the request and offers **Retry**, with the recorded error when available. The run output has the details. **Planning interrupted** means planning stopped before the plan was ready, for example because Orchestrator or the computer restarted: no job was made, so **Retry** is safe. A genuine question about what to build still goes to you as a question. A file the plan names that isn't in the project doesn't: the plan's review and the builder check it, and it doesn't use up the corrections YOLO can make to the plan by itself.
   - **Senior Architect review.** Every feature plan gets a Senior Architect review, including small, grounded plans. The architect compares the original request with the job title, planned tasks and acceptance criteria, and flags missing or different outcomes. This adds a model call; the review can still miss a mismatch, so check the plan before approving it. Other job types use the existing risk-based review rules. The architect is a model from another family than the planner when a capable one is allowed. If it asks for changes, the plan is revised and reviewed again (YOLO does this by itself; otherwise **Approve** integrates the suggestions). In YOLO the architect's concerns are sorted: those a plan can fix (a missing or vague acceptance criterion, a test, a file) are corrected without asking you and the revision is reviewed again; notes that don't block never start a revision; something that has to happen outside Orchestrator (a key, an account) or a decision only you can make is not guessed at. A revision that fixes something earns another attempt; one that fixes nothing makes YOLO change its approach once (a focused edit of only what is still unresolved) before it gives up, within what a request that size gets: one automatic revision for a quick change, two for a feature or a small product, three for anything bigger or high risk. There is a time budget too (5 to 30 minutes): past it, only a revision that fixed something earns another. A repeat review can use one of those rounds. What building spent, or an earlier plan that passed, doesn't count against a new plan. When it can't clear them the job page says which of three things happened. **Plan couldn't pass review** means the review asked for changes that weren't made: the job page says **Plan needs 2 fixes** (or however many), lists each problem once in plain words, and says what **Retry** does. The technical wording is under **Reviewer's notes**. **Retry** sends the planner all of it, with the findings behind each fix, and gives YOLO its automatic revisions back, so one more concern doesn't stop it straight away. YOLO's second automatic revision goes to the strongest other AI the job allows (a free one with **Free AI only**). If all that is open is what the builder can settle (how a test is set up, or a choice you didn't mention that is cheap to change, such as a starting position), the plan goes ahead at once: the builder settles each one and the code review checks them. The plan lists them under **Details for the builder**; without YOLO you see them there before you approve. When you re-plan a job that is already built, the architect is told which tasks are finished and judges only the rest. If the new plan only checks the result, YOLO still tries to fix what the architect raises, and then leaves any concern about the code to the code review instead of stopping the job. The run that ended there says the same. After a second review, **Approve** builds the plan as it is; before that, it asks for one more revision. **AI usage limit reached** means the improvements are known but no AI you allow had usage left to apply them: nothing is lost, and **Retry planning** applies them once an AI is available (an earlier limit error doesn't hide a review that finished since). **Paused: needs answer** appears only for a real decision, with its options, what each means and the recommended choice. A revision that would silently change requirements you approved is never made on its own. The plan card says what happened (*Senior Architect: Approved after one revision · gpt-5.5 · approved by the architect*). An approval covers the plan as it was approved: if its tasks, its requirements or the approved architecture change before it starts, it shows **Approve again** and won't start, here or on another computer, until you do.
   - **When a plan waits for you.** Without YOLO, a small plan that passes its checks is built straight away. The others stop at **Plan ready for approval**, with nothing built yet: plans larger than small, plans that change the project's packages or settings files, plans with a costly or hard to undo decision, plans whose tasks or tests need a look, and plans with details left to the builder. That is a finished planning run, not a failed one. Read the plan there or on the job, then choose **Approve & build** or **Revise**. To see every plan first, choose **Plan only** as the **Deliverable** under **Advanced** on the New job page.
   - **What the page shows while a plan waits.** The decision with its two buttons, what you will get, and the tasks. When the request has several parts, one line says which part this builds. Everything else is under **More about this plan**: the later parts, what was left out, what will be checked, the last revision and the plan's notes. A high risk is marked on that line, so you see it without opening it. The planning run's own page shows the same decision, goal and tasks, and links to the job for the rest.
   - **What YOLO decides by itself.** Once the Senior Architect approves a plan, YOLO builds it on the defaults the plan states, such as which technology a new app uses. It still stops for anything about privacy, payments, prices, logins, permissions, deleting data or database changes, and says which decision it needs, for example “Approve this decision: How do people log in?”.
   - **A new project's first packages.** YOLO may create the first `package.json` when all it adds is development tools for the checks your project requires (ESLint, Prettier, Playwright, TypeScript) or its test runner (Vitest). It names and asks about any other package. If the finished build contains one the plan didn't list, the job pauses and asks you.
   - **A new project's first ESLint settings.** The quality gate lets a job create `eslint.config.js` (or `.mjs`, `.cjs`) when your project requires ESLint and had no settings for it, as long as the file turns rules on and leaves no rule off and no code out. Any later change to it asks you, as does a first file that does otherwise.
   - **Reading Runs in YOLO.** Planning is one stage of the job. When a plan passes review and its requirements are ready, YOLO schedules the build automatically. Expand **planning attempts** to open earlier logs. The main row opens the latest attempt. **Failed** with “Plan couldn't pass review” means that attempt ended before building. Open the job to see the outstanding findings and choose **Retry planning**. **Blocked** with an AI usage limit means you need available model capacity. **Waiting for you** means the plan needs your input or approval. An earlier failure stays in history even after a later attempt succeeds. Check the current job for the latest verification result.
   - **Each part knows what it's for.** The AI building a part, the one reviewing it, and the Senior Architect checking its plan are all told what the job above it owns, rules out and constrains, so a part can't quietly build something the job excluded. The architect also checks how a plan is split: every requirement owned by one part, each part with its own "done when", the order and the interfaces between parts, and complexity the request doesn't need. If you approved a plan over the architect's objection, the builder is told those concerns (don't make them worse) and the reviewer says whether the change did. A part missing its "done when", or waiting for a job that can't be found, says so in the Parts section.
   - **Architect checkpoints between parts.** In a job with three parts or more, whenever more parts have finished and others are about to be planned on top of them, the Senior Architect first looks at what the finished parts actually built (their code, summaries, files and reviews) against the job's requirements, what it rules out and the approved architecture. It answers **Proceed**, **Fix a finished part first**, **Revise the remaining parts**, **Needs evidence** or **Your decision**, with findings. Proceed changes nothing. A blocker holds only the parts it names from being planned (they show *Held*), and the job waits for you under **Architect checkpoint**: **Skip** (goes ahead without changing anything; it stays on record) or **Revise** (re-plans the parts not yet built from the architect's findings). Smaller jobs never get a checkpoint, and if no architect model is available, or its answer can't be read, nothing is held. Reviews now judge the change against the approved architecture too, the final check also looks for logic duplicated between parts and broken contracts between them, and a replan can't silently drop an approved requirement.
   - **Work an earlier part already built isn't built twice.** Parts sometimes build more than their own share. The same architect checkpoint checks each waiting part's "done when" list against the finished code, with no extra model call. A part whose whole list is met becomes complete as **Already built in Part 1**, without being planned, built or reviewed, and what waits for it starts. One that's partly met says so (*1 of 2 already built*) and is planned only for what's left. You aren't asked: open **What's already built** for the files that show it, or choose **Build it anyway**. Final verification judges those points again on the combined code.
   - **A review that only lacks a formality finishes by itself.** When a reviewer approves but leaves out a line the completion check needs (how the change meets the request, or which passing test proves a criterion), it's asked once for just those lines, and its answer is checked like the rest. When the screenshots are taken but every AI that could check them is out of usage, the job says so, waits, and retries by itself when one is back. Code that was already reviewed isn't reviewed again.
   - **A wrong approach isn't patched.** The reviewer separates code that's wrong from an approach that's wrong (duplicating something that exists, logic in the wrong layer, departing from the approved architecture). Code problems go to the automatic fix as before. A wrong approach goes back to planning instead of another fix of the same code: the job waits for you as **Approach needs re-planning** with the reviewer's findings, and **Re-plan with these findings** hands them to the planner (the new plan is reviewed and approved like any other). YOLO doesn't do this by itself: changing the approach is your call. When an architect checkpoint says a finished part must be fixed first, **Make a part to fix it** turns its findings into the new part's "done when" (so the fix is judged against them, not just a passing build), and the held parts wait for that part. After the architect has objected twice, the button says **Go ahead with this plan** rather than *Accept suggestions*.
   - **Questions that don't need you.** When the AI building a job asks something, Orchestrator first looks at what kind of question it is, in every job, not only YOLO: asking permission to carry on ("Should I proceed with task 2?") is answered "yes, carry on"; asking you to test something by hand is answered "carry on: Orchestrator builds and runs the tests, and writes what only a person can check in the summary"; a technical choice the code settles (which file, reuse the existing view or not) is the AI's to make from the code and the approved architecture. A decision that is high-impact or costly to reverse (pricing, privacy, security, a database migration, a public API) always waits for you, even in YOLO. Anything else waits for you as before, or is answered by YOLO. These answers are limited to 5 a job, never repeat (the same question asked again comes to you), don't count against YOLO's 3, and the job's questions show each one as **↪️ Answered without stopping** with why.
   - **Unexpected task growth.** Before starting the next task, the Senior Architect can inspect the task commit and confirm that the remaining work fits the approved plan. If that check is unavailable or needs your judgment, the job pauses.
   - **It carries on instead of stopping.** Orchestrator, not the AI, decides when work is done: from the build, the project's tests and the task's acceptance criteria. If the builder leaves the task unwritten or identifies an unmet acceptance criterion after editing files, it's told why the task isn't done (with the reason it gave) and carries on, up to 2 more times; the AI is asked to say exactly why if it stops early ("stopped because"). Only then does the job wait for you, and the message says how many times it was asked to carry on and its reason. It isn't retried when the AI said its file edits were blocked (retrying can't help), in a fix attempt, or when another computer built it.
   - **Notifications say what was reached.** A part that's built notifies **Part 3 built** with how far its job is ("Multiplayer: in progress · 2 of 5 parts complete") and a reminder that the job isn't done until all its parts are; a job with parts whose own first part is built says **Part 1 built**; a job without parts says **Ready for review**. Only a passed final check says **Outcome verified**, and the job then shows that instead of just *Completed*; a failed one says **Final check failed** with why. A part waiting for review says it's one part of its job. Push notifications to phones and the webhook say the same.
   - **How jobs are running** (a fold at the bottom of **Activity**) adds up, over every job here: questions answered without stopping, answers YOLO gave, your own answers and approvals, times a builder was told to carry on, plans the Senior Architect reviewed twice, outcomes verified and final checks failed, the typical time from a job's creation to its verified outcome, and your typical interventions per verified outcome (across the job and its parts). It also shows whether the project is learning from unsuccessful work: outcomes verified without any correction, corrections per verified outcome, jobs that needed rework or hit a regression, lessons kept (how many recovered, and how many have an established remedy), problems that came back, and verified fixes that did not hold; and what choosing AI models cost on this computer: typical tokens per verified outcome, attempts by a model that couldn't do the work, and attempts that ruling a model out first would have saved; once there are six verified outcomes it compares the earlier half with the later half. These are observations over time, not proof that the lessons caused a change. It's read from what the jobs and the project's lessons already record: nothing extra is stored and no AI is asked.
   - **Lessons from unsuccessful work.** When a job stalls, runs out of corrections or has its approach rejected, Orchestrator keeps a short note of what happened, where, and how it mattered (never provider outages, usage limits or your own changes of mind). A note is only a warning until a later job finishes with everything verified; it then says that job recovered, and gives a "what worked" hint only when that job's own correction history shows the specific failure was resolved. Relevant, still-current notes are shown to the planner, builder, debugger and reviewer as background that never outranks your request, the approved requirements or the code as it is now. They are shared between your computers with the project's other shared state and never contain logs, conversations or secrets.
   - **Learning from work that went well.** When a job finishes with everything verified, what it was, the files it changed and how are kept too, and similar work later starts from them. If the code has changed since, the note says so; once its files are gone, it's dropped.
   - **Making a lesson last.** When a fix or a kind of work has proven itself in two or more jobs, the **Product** page shows it under **Learned from finished jobs**: add a line to the project's instructions (you edit the words first), or save a workflow. Nothing is written until you agree. If the problem comes back or the code is gone, removing the line is offered the same way.
   - Each job dynamically breaks down into runs (`job_runs.breakdown`): taskless jobs (`bug-fix`, `bug-investigate`, `test-audit`, `feature-design`), `quick-fix`, 1-task feature plans, and 2–3 small cohesive tasks touching overlapping files ($\le 4$ unique files) run as a single pass (`1 run` / `1 batched run`); multi-task feature plans with overlapping files or sequential dependencies run as `N sequential runs`; and multi-task feature plans with non-overlapping `likely_files` in the same dependency wave run concurrently in isolated git worktrees (`N runs · M waves (parallel)`), recording each task run and merging checkpoints back onto the job's branch. Failed builds capture output on the first run and extract compiler/test errors deterministically (including MSBuild `error :` diagnostics, ignoring `Passed! - Failed: 0` lines); UI screenshot instructions only appear for UI-touching tasks or configured `ui_review` projects; and visual/copy or undo refinements skip redundant post-job PRD update LLM calls.
   - **Where each task would run best.** When a plan's tasks start, Orchestrator works out, for each task, which of your computers would finish it soonest: how busy each one is, how ready its copy of the project is (its tools installed and build caches present; a first Unity import takes a long time; Unity, .NET, Node, Python, Swift, Xcode, Cargo, Go and Gradle/Android are recognised, and a project with none of them never counts as ready to go), how long tasks like it took there, and whether it may help with this project at all. Open a task to see it under **Where it runs** (for a job that isn't a plan, it is in **Job history**); it isn't shown when that computer can't run the job. It comes with the runner-up's estimate, with why the other computers were left out (offline, on battery, not set up to help with this project, its copy isn't ready, no AI tool signed in). By default this only explains: every task still runs on the computer that has the job. With **Settings → Machines → Where work runs → Tasks** set to **Act** (`placement_mode` in `.orchestrator/config/settings.json`), a task (in a parallel stage or one run step by step), or a whole job that isn't a plan (a bug fix or quick fix), that the decision sends to a computer set up with `"task_helper": true` really runs there, with that computer's own AI sign-ins, and its changes come back to this computer; the opened task then says **Ran on** that computer. Anything short of a clean result (the helper is busy or unreachable, the job moved to another computer meanwhile, the changes don't apply) runs the task here instead, and the whole plan is still built and tested together at the end. **Off** turns the decisions off.
   - **Is it paying off?** The Analytics page's **Work across computers** card shows the median time from a job's first step to a passing result (a wait for the project folder included; and the slowest tenth), how many jobs had to wait for the project folder and for how long, what moving a task costs beyond the task itself (the helper reports its own setup, run and hand-back), the **guardrails** (tasks sent elsewhere that had to run again here and the helper time lost, results that wouldn't apply here, helpers that ran out of disk, tasks that came back failing, tasks here that needed a fix-up attempt, plans whose tasks passed one by one but not together and review findings left for you, each for jobs that moved work next to jobs that didn't, and the times you said a computer felt slow; shown in orange when work was thrown away, trouble came with moved work, or a computer felt slow while working on a job). When a computer feels sluggish, press **Report slowness** on its row in **Settings → Machines** (this computer has one too); Analytics counts how many of those came while it was working on a job, what would have changed if **Act** had been on (the recorded decisions replayed, so estimated), and, in **Trial** mode (half the jobs act, half only explain, chosen by job so each stays in its half), the measured time to a result of each half, how many tasks ran on other computers, a typical task here and elsewhere, how far off the estimates have been and the saving now needed to move work, and each model's first-time pass rate on the project (last 30 days, from this computer's records).
   - **A plan of several tasks is checked once more as a whole.** Once every task has passed on its own, the build and the project's full tests run on all of them together, since tasks can still break each other. If the last task already ran them on exactly this code, that counts and nothing runs twice. If they fail together, the usual fix attempt starts on the combined code.
6. **Resilient AI Sign-In Fallback & Streamlined Workspace**:
   - When a job's models fail and Orchestrator picked them, it continues through eligible models that are ready on the same computer, up to 20 additional candidates. When you chose the list yourself, no model outside it is used. It logs each attempt and skips tools whose authentication was rejected. Builder and debugger fallbacks must be able to edit files. Free-only runs stay on free models, and individual model availability probes do not use fallback. If several models return the same error, the summary shows the error once and points to the run output for individual attempts.
   - When a build or task finishes with **0 files changed**, Orchestrator checks whether another completed job already modified the same target files (or whether the builder reported the work is already in place). If so, it pauses with a **stopping clarification question** naming the overlapping completed job and shared files (never auto-answered by YOLO) so you can either close the job or clarify what still needs to be built. Otherwise, the no-change stop message names the actual model that ran and includes the builder's concise summary.
   - Automatic minor updates (`auto_minor`) re-check for active runs right before restarting the local UI server so a run started while an update is downloading is never interrupted with `SIGTERM`. The server also records its boot commit (`_boot_commit`) and checks every 30 seconds whether `HEAD` on disk moved past it (from a deferred restart, a local commit, or a manual `git pull`), automatically restarting once idle and `orchestrator/` has no uncommitted edits.
   - `.NET` test auto-detection (`dotnet_test_projects`) skips projects that enforce external MSBuild `-p:` properties so bare `dotnet test` commands stay green.
   - Failure heroes include a one-click top-right log-copy icon (`#i-copy`) and a **Run on `<Peer Name>`** failover button when a machine-scoped blocker (such as low disk space) has an online peer with enough free space (plus an opt-in **Auto-handoff jobs on low disk space** toggle in **Settings → Machines**). The **Questions** fold (`#clarify-history`) places its `#i-download` chat export menu (**Copy chat** / **Export chat**) right-aligned in the title row, Run pages place a share-log (`#i-share`) icon in the upper-right header (and a rerun icon, `#i-refresh`, only for runs that belong to no job; a job's run page offers the job's own next step while that run is the latest, and otherwise a link to the job, to the run now working on it, or to the computer that has it, because the server refuses to recover a job from a run the job has moved past), Documentation **Gaps** offer a **Fix** modal (Use AI, Write manually, or Import file), and AI Tools starts fully collapsed with background-only capability scanning.

## Updating Orchestrator

Each computer keeps itself up to date. Every 5 minutes (`CHECK_SECONDS = 300`) it checks the branch it was installed from (`web-ui`), and
sorts what's new into one of two kinds:

- **Minor updates**: fixes and improvements. They install by themselves once no run is going, then Orchestrator restarts.
  Jobs carry on where they were.
- **Breaking updates**: changes your other computers or saved data depend on, such as a new way jobs sync. They wait for
  you, so you know when it happens and can update your other computers too. A breaking update says what changed.

**Automatic reload after code changes on disk:** On git installs, the UI server also records the commit it booted with (`_boot_commit`) and checks every 30 seconds whether `HEAD` on disk moved past it (for example after a deferred restart when a run finished, a local commit, or a manual `git pull`). When `auto_minor` is on, no run is active, and `orchestrator/` has no uncommitted edits, the server restarts itself automatically (`launchctl kickstart -k` on macOS LaunchAgents, or in-place `execv` otherwise) so running processes never stay stuck on stale code.

**Configuration > Updates** shows this computer's version and what's waiting, with **Check now**, **Update now**, what's
new in the update, and recent updates. Two settings: **Install minor updates by themselves** (on) and **Install breaking
updates by themselves too** (off). An update never installs while a run is going, and a copy of Orchestrator with edits of
its own (a development checkout) isn't updated over them; the page says so instead.

The Orchestrator Mac app updates itself through its own menu (Check for Updates). A computer too old to update itself
shows the command to run in **Your computers**.

For developers: a change is breaking when it raises `breaking` in `orchestrator/release.json` (see AGENTS.md).

## Build & Test Dependency Readiness

Before running a job or fix attempt, Orchestrator checks five layers of build and test readiness on the active computer (`orchestrator/preflight.py`, `orchestrator/build_tools.py`, `orchestrator/manifest_deps.py`):

1. **Host toolchains & version pins**: executables invoked by `build_command` and `test_command` (including `/opt/homebrew/bin`, `/usr/local/share/dotnet`, and `~/.dotnet`), plus pinned versions in `global.json` (`.NET`), `.nvmrc` / `.node-version` / `package.json` `engines.node`, `.python-version` / `pyproject.toml`, `go.mod`, `rust-toolchain.toml`, and `.ruby-version`.
2. **Project lockfiles & packages**: unhydrated lockfiles (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `bun.lock`, `uv.lock`, `Podfile.lock`, `pubspec.lock`, or `.venv` `requirements.txt`) when local package directories (`node_modules`, `.venv`, `Pods`, `.dart_tool`) are missing or out of sync.
3. **Platform SDKs, licenses & modules**: Xcode selection, first-launch setup, and CoreSimulator health on Apple apps; Unity editor, local license presence, and required iOS/Android playback modules (`PlaybackEngines/iOSSupport`, `AndroidPlayer`; a module only the delivery command needs is a warning, not something that stops builds and tests); and JDK + Android SDK / license checks on Android projects.
4. **Services, env & fixtures (`requires`)**: top-level `"requires"` in `.orchestrator/project.json` and `"per-job"` entries in `test_commands` (`docker`, `container:<name>`, `command:<name>`, `path:<path>`, `env:<NAME>`, `device:ios`).
5. **Capability-aware peer failover**: when a computer lacks required dependencies or disk space, **Run on `<Peer>`** checks online peers' preflight status and only offers computers that satisfy the project's requirements.

Instead of showing separate buttons for each missing dependency, the Web UI consolidates everything into a single **Set up environment…** (or **Install `<Tool>`…** when only one item is missing) action on the Job hero, Startup card, and Readiness page, backed by:

```bash
orchestrator setup-environment       # installs missing toolchains, hydrates lockfiles, and starts required Docker servers
orchestrator install-tool dotnet     # installs a single curated tool or Unity module (e.g. unity:6000.6.6f1, unity-module:ios:6000.6.6f1)
```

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
- `Stale Git index lock` (`.git/index.lock`): job pull recovery automatically removes lock files older than 10s when `lsof` confirms no process holds them. If a lock is newer or blocked, use **Unlock & rerun** in the web UI (or delete `.git/index.lock` manually once no Git process is running).
- `Untracked local files would be overwritten`: pull recovery automatically cleans up colliding untracked files whose contents already match `origin/<branch>`. Files with different local contents are preserved and can be stashed cleanly via **Stash & rerun** in the web UI without disturbing unrelated work.
- `Branch out of sync with remote`: use **Sync & rerun** in the web UI (after confirming) to abort any stuck rebase and reset the local branch to `origin/<branch>`.
- `<machine> wasn't set up with the Orchestrator app`: remote UI updates apply only to packaged Orchestrator `.app` installs. On CLI or LaunchAgent Macs, run `orchestrator update` locally (or `launchctl kickstart -k gui/$(id -u)/com.orchestrator.ui` to reload local edits).
- Web app feels slow: run `orchestrator perf` (`--hours N` to look further back). It ranks the API calls and the pages people waited longest on, leaving out background polling, from the same logs as `connection-log`. Page timings (`page_load`, `page_switch`) appear once the web app has been opened since you installed this version.
- Web app lost connection to a computer: run `orchestrator connection-log` (or `orchestrator connection-log -f` to follow live) to inspect recent server requests, browser failures, and Cloudflare tunnel output.
- Setting up a headless Mac over SSH: generate a one-time token from **Add computer** in the web app and run `orchestrator enroll --token <token> --project <path-or-git-url>` on the remote Mac (use `--token-stdin` to avoid putting the token in shell history).
- Unity Editor integration: run `orchestrator unity-plugin install [path]` (add `--force` to overwrite an existing copy) to install the Orchestrator Editor plugin into a Unity project's `Packages/` folder.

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
- **Visual** requires a current screenshot for a UI change. Orchestrator tries a branch preview or a detected device. If capture fails or automatic review is off, verification stays incomplete. Enable UX review, check the preview and retry.
- **Behavior** uses named passing tests when required checks provide structured reports. New web and Python projects collect these through Playwright and pytest. Give each test a descriptive name tied to the requirement. A missing citation calls for another verification pass.

For example, if you ask for a bill splitter that includes the tip, a calculator that divides only the subtotal can pass its own tests. The reviewer should identify the missing tip in the calculation and request a correction. If the reviewer cannot tell, verification stays incomplete.

For a confirmed mismatch, inspect the cited file or screenshot and the requested fix. For missing evidence, retry verification. For a missing screen, check the capture target, start the current build and rerun UX review before retrying verification. A changed request needs a fresh review. A review is an assessment of the available evidence, not a guarantee that every interaction was exercised.

### Connecting AI providers

Open **Settings → AI providers & models**. **Connected** shows configured tools and services, including any with usage limits. Under **Available to connect**, look for **Providers via OpenCode** and choose **Connect** beside OpenRouter or another service. Everything set up says **Ready**, unless its limit is reached or it has no models yet; open a connected provider to disconnect it. Open an AI tool to see its cost, number of models, API key and official instructions, with **Sign in** (or **Connect**, which installs it first) and **API key** below. **Supported models** and **Advanced settings**, which holds **Uninstall**, are folded at the bottom. If OpenCode is missing, expand it under **Not installed** and choose **Add free AI** first.

With **Use free AI only** on, the count shows free models currently available. OpenCode’s total includes its providers. A free tier alone does not qualify a provider for free-only jobs. Model lists refresh automatically; if a refresh fails, Orchestrator shows an error and keeps the previous list visible.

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
| Kilo Auto (Free) | Kilo Code (`@kilocode/cli`) | Independent free gateway pool (`kilo-auto/free`) |

These are starting points. The installed OpenCode CLI determines which routes it offers. To add a second allowance, connect OpenRouter on the machine and refresh the model list. A Zen quota failure skips other Zen models and allows an eligible OpenRouter route within the job's model choices. If there is no eligible alternative, the job can pause until capacity returns. A second model on the same provider may share the exhausted allowance.

OpenRouter routes must end in `:free`. Zen routes must end in `-free` or be Big Pickle. A free trial or a provider's limited monthly credit does not qualify a billed endpoint. Google AI Studio and GitHub Copilot connections do not change this rule. Groq is excluded from automatic routing and recovery suggestions. Local Ollama remains available for compatible work. Direct Ollama cannot run shell commands or edit files.


### More free providers through OpenCode

Open **Settings → AI providers & models → Providers via OpenCode** on the computer that will run the job. Select **Connect**, follow the key link and enter a key from the provider's free account. A connection check sends a short “Reply OK” request to the first listed model. It uses a small amount of quota and sends no repository content. Once connected, check **Supported models**. A working key does not guarantee that every model is available in your region.

| Provider | Approved models | Environment variable for unattended setup |
| --- | --- | --- |
| [dl.new Free](https://dl.new/free) | DeepSeek V4.1 Flash 1214 | `DL_FREE_API_KEY` |
| [Z.ai](https://docs.z.ai/guides/overview/pricing) | GLM-4.7-Flash, GLM-4.5-Flash, GLM-4.6V-Flash | `ZAI_FREE_API_KEY` |
| [Nous Portal](https://portal.nousresearch.com/) | Upstage Solar Mini 4.5 Free | `NOUS_FREE_API_KEY` |

Use a dedicated **Free** account for dl.new. The key test checks access, not your billing plan. Orchestrator never substitutes the general DL key or switches to a paid model when a free job reaches its limit. A weekly budget message that specifies Monday resets at midnight UTC. Each provider has a separate usage hold on the computer. All three Z.ai routes share one hold. Connections made in Settings belong to the current project. An environment variable takes precedence and must be removed from the environment to disconnect.

A connection allows jobs to send prompts and code to the provider. Review the provider's data terms before using private repositories. OpenCode gets the provider configuration for that call only. Existing server restrictions and read-only permissions still apply.

### How free models update

Use the model refresh action after installing or updating OpenCode. Background checks also refresh stale catalogs. Orchestrator asks OpenCode to refresh its upstream list first, and retries a plain listing on older versions. It keeps the last successful list if discovery fails. An explicit price above zero or an explicit lack of tool calling removes a free endpoint from job selection until OpenCode reports zero pricing and tool support again. Image support reported by the CLI takes precedence over the catalog.

- **Zen** can discover new `-free` IDs. The bundled suggestions include Hy4.1 Flash, Jev 1.13, Muse Ember 1.1 and Tidepool Alpha. DeepSeek V4.1 Flash 1214 uses the existing Zen ID.
- **OpenRouter** can discover new `:free` IDs. Bundled additions include Particle-1, Nemotron 3 Ultra, Nemotron 3 Nano Omni, Gemma 4 26B A4B and Liquid LFM-3 1.7B. They share the same OpenRouter allowance. Try Particle for code changes and Nano Omni for screenshots when the CLI confirms image support.
- **dl.new, Z.ai and Nous** use exact reviewed IDs in `orchestrator/free_gateways.py`. Updating Orchestrator updates those lists. OpenCode can list configured IDs even when an upstream model is unavailable. A new Flash name alone never qualifies it. A successful test of the first model does not benchmark the others.
- **Excluded from automatic coding** are Groq, trial-only Crux Alpha, LangChain Raven scores, ScaleDown Toolcall and Perplexity Decisions. These specialized APIs do not produce ordinary coding-agent responses. Cloudflare Workers AI and Ollama Cloud have account-dependent allowances and stay outside Free AI only. Local Ollama remains separate.

To maintain the catalog, verify pricing, privacy and tool support first. Update the gateway's exact IDs or the curated entries in `orchestrator/config/models.json`. Keep equivalent models together in `model_stats.identity` so a second gateway does not count as an independent judge. Run `python3 -m unittest tests.test_free_gateways tests.test_opencode_providers tests.test_free_routes tests.test_model_registry`. Then refresh on the target computer and test a disposable job before ranking a new builder.

### How builder recommendations learn

A complete independent benchmark can break close ties after five results across at least two different prompts. Matching the request matters most. False completions lower the score. Faster successful builds earn a small bonus. Local model suggestions also take available memory, disk space and observed speed into account. Running the benchmark uses free provider quota and requires a connected computer.
