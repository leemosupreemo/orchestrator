# Documentation map

Where each subject is described. When two pages disagree, the code is right: fix the page named here.

## Using Orchestrator

| Subject | Page |
|---|---|
| First setup | [Getting started](getting-started.md) |
| Everything the app does | [User guide](user-guide.md) |
| Product requirements & PRD sharing | [Product requirements](product-requirements.md) |
| Architecture step & design systems | [Architecture step](architecture-step.md) |
| Optional MCP servers & plugins | [Recommended MCP plugins](recommended-mcp-plugins.md) |
| Projects that aren't Swift; Unity | [Generic projects](generic-projects.md), [Unity](unity.md) |
| Another Mac; a Mac mini | [Code hosts](code-hosts.md), [Mac mini](mac-mini.md) |
| From scripts and other programs | [Command line](automation.md) |
| Upgrading | [Migration guide](migration-guide.md) |

## How it works

| Subject | Page |
|---|---|
| Architecture, the product-to-task hierarchy, who owns each rule | [Architecture](architecture.md) |
| Planning, models, fallback, review | [AI workflow](ai-workflow.md) |
| What a model is sent and what it costs | [Context management](context-management.md) |
| Stopping, recovery and ownership of jobs | [Job recovery](job-recovery.md) |
| The hosted app and account | [Control plane](control-plane.md) |
| Project content shared between computers | [State sync](state-sync.md) |
| Security and privacy | [Security](security.md) |

## Working on Orchestrator

| Subject | Page |
|---|---|
| Rules for coding agents | [AGENTS.md](../AGENTS.md) |
| Build and test commands; test coverage | [Commands](build-test-commands.md), [test matrix](test-matrix.md), [workflow reliability testing](workflow-reliability-testing.md) |
| Detailed workflow & preview test plans | [Project workflow test plan](testing/project-workflow-test-plan.md), [preview update recovery](testing/preview-update-recovery.md) |
| Judging a change to the orchestration | [Evaluation](orchestration-evaluation.md) |
| Judging whether a short prompt becomes the app that was meant | [Intent evaluation](intent-evaluation.md) |
| Coding standards | [Coding standards](coding-standards.md) |
| Mac app and its releases | [macOS desktop](macos-desktop.md) |

## Interface design: whose rules are whose

| Applies to | Page |
|---|---|
| Orchestrator's own web app | [Web UI conventions](web-ui-conventions.md), and [how each page works](web-ui-reference.md) |
| Apps built with Orchestrator, where nothing else says | [UX defaults](../orchestrator/prompts/ux_defaults.md) |
| One product | Its own `docs/design-system.md`, which outranks the defaults; the request and supplied designs outrank both |
| Evaluating a screen | `orchestrator/prompts/ux_reviewer.md` |

## History, not current behavior

`superpowers/` (specs and plans), [Web UI audit](web-ui-audit.md), [GitHub audit](web-ui-github-audit.md),
[heuristics](web-ui-heuristics.md), [principles checklist](web-ui-principles-checklist.md),
[add-computer plan](add-computer-plan.md), [quality benchmark](engineering-quality-benchmark.md).
