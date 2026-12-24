# AGENTS.md

Repository guidance for coding agents working on swift-orchestrator.

- Use `docs/build-test-commands.md` for canonical validation commands.
- Follow `docs/web-ui-conventions.md` for any Web UI (`orchestrator/web/static/`) changes, and read the section of `docs/web-ui-reference.md` for the page you change. Draw new buttons with `Html.button` and job or run states with `Html.statusCard`; a test caps hand-written ones.
- To see a UI change in every job and run state, run `python3 tests/ui_gallery.py`; add a state there when you add one to the app. `tests/test_real_pages.py` opens whole pages: add a page or a dialog to its lists when you add one.
- Pull requests run the whole test suite on Linux (`.github/workflows/tests.yml`) and fail on any failure not in `tests/known_failures.txt` or, for what needs a Mac, `tests/known_failures_linux.txt`.
- Prefer minimal, reviewable diffs.
- Do not modify unrelated files.
- Do not commit secrets, generated runtime logs, or unrelated environment changes.
- Run `orchestrator check-config` after changing `.orchestrator/project.json`.
- Project content shared between computers travels through the project's repository (`refs/orchestrator/state`, `docs/state-sync.md`), not the control plane: don't add project content to Firestore.
- Republish the hosted web app with `python3 scripts/republish.py` (it checks committed static files and new test failures), never a bare `firebase deploy --only hosting`.
- Raise `breaking` in `orchestrator/release.json` (and add a `breaking_changes` line saying why) when a change needs every computer to update before they work together again: a new sync or job-file format, a data migration, or a raised `account.API_VERSION`. Everything else is a minor update, which computers install by themselves.

## Engineering Quality Requirements

- Before implementing, locate existing implementations, callers, tests, and shared abstractions for the affected behavior. Reuse or consolidate before introducing new logic.
- Maintain one authoritative implementation of each domain rule. Do not independently recreate business logic in the UI, CLI, or workers.
- Preserve existing requirements, dependencies, identities, and permissions during state changes, recovery, and synchronization.
- Make persistent state changes atomic, concurrency-safe, and idempotent (use `orchestrator.private_files` for JSON/text persistence).
- Never silently suppress critical failures or truncate authoritative execution data. Report recoverable failures with actionable diagnostic context.
- Validate external data and LLM outputs at system boundaries.
- Enforce security and permissions programmatically, not through prompts alone; fail closed when visibility or authorization is unknown.
- Prefer small, cohesive modules. When modifying an oversized module, consider extracting the affected responsibility without changing unrelated behavior.
- Remove superseded code when replacing an implementation, after verifying callers and compatibility requirements.
- Test observable behavior, failure paths, and recovery, not merely implementation details.
- Run relevant baseline and regression tests. Report unrelated pre-existing failures separately.
- Review the final diff for duplication, unnecessary complexity, architectural consistency, and unintended side effects before marking work complete.
