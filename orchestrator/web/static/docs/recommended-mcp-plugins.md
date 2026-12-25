# Recommended MCP Servers, Plugins, and Extensions

These integrations are optional. Swift Orchestrator runs through local scripts and CLIs; it does not require MCP servers or Codex plugins at runtime. The items below improve the assistant experience when Codex is operating the repo, debugging apps, or inspecting external systems.

## Recommended

| Integration | Why it helps | Runtime requirement |
| --- | --- | --- |
| GitHub MCP or GitHub plugin | Inspect issues, PRs, review comments, and checks with richer context than shell output alone. | Optional; orchestrator runtime uses `gh`. |
| XcodeBuildMCP or build-ios-apps plugin | Build, run, inspect, and screenshot iOS Simulator apps from Codex workflows. | Optional; orchestrator runtime uses `xcodebuild` and `xcrun simctl`. |
| Sentry MCP or Sentry plugin | Inspect production issues, events, stack traces, and release health during debug jobs. | Optional; useful only if the project uses Sentry. |
| Playwright MCP | Inspect and automate web UIs, dashboards, docs portals, and browser-based admin tools. | Optional; useful only for web/browser workflows. |
| Unity MCP | Unity MCP: read the Editor console, run tests and inspect scenes in an open Unity Editor (for example MCP for Unity, or Unity's own MCP bridge). | Optional; useful only for Unity projects. The orchestrator runs Unity in batchmode itself. |
| REA MCP (`rea-agents`) | Reverse engineer binaries, mobile apps (APK/IPA), Electron packages, or network captures to recover architecture, screens, and product specs. | Optional; useful for reverse engineering existing applications into product requirements. |
| Cruft Code Sweep (Claude Code skill, `sean-sunagaku/claude-code-plugin`) | A whole-codebase sweep for dead code, deprecated logic and leftovers: checks git history and dependencies before rating each find Safe, Likely safe, Risky or Keep, in a report. Complements the AI bloat check Orchestrator runs on each job's changes. Install: `npx skillfish add sean-sunagaku/claude-code-plugin cruft-code-sweep` (third party, MIT; review the repository first). | Optional; a skill for the assistant, not an MCP server. |

## Detection

`orchestrator check` performs a best-effort optional audit for these Codex-side integrations by checking:

- `~/.codex/config.toml` for matching MCP server or plugin entries.
- `~/.codex/plugins/cache` for installed plugin cache directories.

Missing entries are reported as recommendations, not failures.

## Security

During a job and in Ask AI, an AI tool gets only the servers on Orchestrator's list, plus the ones you add for the project in
`agent_mcp_servers` ([security](security.md#what-ai-agents-can-do)). The Sentry, Playwright, GitHub and Unity servers above aren't on it.

Keep MCP/plugin access narrow. Prefer high-trust servers, project-scoped filesystem permissions, and read-only access where possible. Avoid broad connectors unless a workflow clearly needs them.
