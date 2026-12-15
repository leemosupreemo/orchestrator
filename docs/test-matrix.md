# Swift Orchestrator: Comprehensive Test Matrix & Quality Assurance Guide

This document catalogs the complete test matrix for Swift Orchestrator and its Web UI. It establishes acceptance criteria, covers edge cases and boundary conditions, outlines failure recovery modes, and evaluates end-to-end workflows from distinct user perspectives (POV).

---

## 1. System Architecture & Testing Taxonomy

```
+----------------------------------------------------------------------------------------------------+
|                                         USER INTERFACE (WEB UI)                                    |
|   +-------------------+  +-----------------------+  +--------------------+  +------------------+   |
|   | Project Explorer  |  | Language Pill & Cards |  | Jobs & Quick Fix   |  | Interactive TTY  |   |
|   +-------------------+  +-----------------------+  +--------------------+  +------------------+   |
+----------------------------------------------------------------------------------------------------+
                                             │ HTTP / SSE / Token / Cookies
+--------------------------------------------▼-------------------------------------------------------+
|                                  LOCAL WEB SERVER (Python 3.14)                                    |
|   +-------------------+  +-----------------------+  +--------------------+  +------------------+   |
|   | Project Switcher  |  | GitHub / Local Scanner|  | Job State Engine   |  | PTY Process Mgr  |   |
|   +-------------------+  +-----------------------+  +--------------------+  +------------------+   |
+----------------------------------------------------------------------------------------------------+
                                             │ CLI Subprocesses & Filesystem
+--------------------------------------------▼-------------------------------------------------------+
|   Git Repositories    │    Xcode / SPM / Generic    │    Firebase & CI    │    Fleet Machines      |
+----------------------------------------------------------------------------------------------------+
```

### Test Case Classification
- **BFT (Basic Functionality Test)**: Happy path, canonical behavior, standard workflows.
- **EC (Edge Case & Boundary)**: Null states, unicode paths, giant buffers, empty lists, rate limits.
- **FM (Failure Mode & Recovery)**: Missing tools, network outages, interrupted processes, unhandled exits.
- **POV (User Perspective & UX)**: Ergonomics, responsive design, keyboard flow, focus retention, latency.
- **SEC (Security & Threat Mitigation)**: Token leak prevention, CSRF headers, CSP directives, traversal defense.

---

## 2. Test Matrix by Functional Area

### Category A: Project Management & Source Tracking

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-PROJ-01** | Active Project Detection & Display | BFT | Orchestrator initialized on target repo | Open Web UI at root (`#/`) | Sidebar dropdown and topbar header display the active project name. | Automated (`test_state`) |
| **TC-PROJ-02** | GitHub vs. Local Source Classification | BFT | Repository with git remote vs. local repo without remote | Navigate to `#/projects` | Projects with GitHub remotes display `GitHub Tracked` badge with `owner/repo`. Local-only repos display `Local` badge. | Automated (`test_detect_project_source_github_and_local`) |
| **TC-PROJ-03** | Source Filter Switching | BFT | Multiple tracked projects (mix of GitHub and Local) | Click "GitHub (N)" and "Local (N)" filter chips on Projects page | Project grid instantly filters cards without reloading; counters match source counts. | Manual / E2E |
| **TC-PROJ-04** | Active Project Switching via Sidebar | BFT | At least 2 projects in recent history | Select alternate project in sidebar dropdown | UI sends `POST /api/project`, triggers state refresh, updates active project name, and reloads current view. | Automated (`test_projects_endpoint_lists_all_projects_and_active`) |
| **TC-PROJ-05** | Manage Projects Option in Dropdown | BFT | UI loaded | Select "📁 Manage all projects..." at the bottom of sidebar dropdown | Dropdown resets to active project; view navigates directly to `#/projects`. Option has distinct muted background. | Manual / E2E |
| **TC-PROJ-06** | Filesystem Project Discovery Scanner | BFT | Adjacent directories contain Xcode, Swift, or Git projects | Open "Add Project" dialog; allow scan to run | Discovered codebases appear in list; already-tracked projects are excluded; projects show type badges. | Automated (`test_projects_scan_finds_projects`, `test_project_picker_excludes_tracked_projects_from_discovery_rows`) |
| **TC-PROJ-07** | Manual Path Project Ingestion | BFT | Valid directory on host with git or Xcode project | Enter path in "Project Directory Path" input and submit | Project is verified, appended to tracked list, and made available in dropdown. | Automated (`test_projects_add_and_forget`) |
| **TC-PROJ-08** | Untracking / Forgetting Project | BFT | Project is currently tracked (not active) | Click "Forget" on project card in `#/projects` | Project is removed from tracked list; filesystem remains intact. | Automated (`test_projects_add_and_forget`) |
| **TC-PROJ-09** | Missing / Deleted Project Folder on Disk | EC / FM | Tracked project directory deleted from filesystem | Restart server or switch to project in UI | UI displays graceful fallback ("Cannot find directory on disk"); does not crash; allows user to Forget it. | Manual |
| **TC-PROJ-10** | Path Traversal Prevention in Project Switch | SEC | Attacker supplies `../../../../etc` in project root | Issue `POST /api/project` with `{"root": "/etc"}` | Server validates path, verifies orchestrator configuration, and returns 400 Bad Request. | Automated (`test_switch_project_rejects_unknown_dirs`) |
| **TC-PROJ-11** | Detached HEAD & Dirty File Indicator | EC | Project in detached HEAD state with 5 unstaged files | View project card and Home status subline | Displays commit SHA instead of branch name; shows `5 uncommitted` files indicator with warning tone. | Automated (`test_git_state`) |

---

### Category B: Codebase Language Analytics & Visualizations

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-LANG-01** | GitHub API Language Fetching | BFT | GitHub tracked project with `gh` CLI authenticated | Load project state in UI | Backend queries `gh api repos/{repo}/languages`, computes byte percentages, and returns structured language array. | Automated (`test_get_project_languages_github_api`) |
| **TC-LANG-02** | Local Filesystem Language Scanner Fallback | BFT | Project without GitHub remote or when offline | Load project state | Scanner walks directory, tallies bytes by extension, skips `.git`/`Pods`/`DerivedData`, and computes accurate percentages. | Automated (`test_scan_local_languages`) |
| **TC-LANG-03** | Topbar Language Breakdown Pill | BFT | Project loaded with languages on Home screen | Inspect topbar title row next to `#page-title` | Multi-segment colored bar and top language pills appear adjacent to project name with matching Linguist colors. | Manual / E2E |
| **TC-LANG-04** | Topbar Tooltip Completeness | BFT | Multi-language project (e.g., Swift 86.1%, Python 12.0%, Shell 1.0%) | Hover over topbar language pill | Tooltip displays full list of languages and percentages (`Swift: 86.1% · Python: 12.0% · Shell: 1.0%`). | Manual / E2E |
| **TC-LANG-05** | Topbar Language Hiding on Other Pages | BFT | Topbar language pill active on Home | Navigate to `#/activity` or `#/git` | Language pill is hidden (`hidden=true`) so it does not falsely label other page titles. | Manual / E2E |
| **TC-LANG-06** | Project Cards Language Visualization | BFT | Multiple projects with diverse languages | Open `#/projects` | Every card displays a 100% width proportional segmented bar and top colored dot tags above git metadata. | Manual / E2E |
| **TC-LANG-07** | In-Memory Cache & TTL | BFT | Project languages calculated once | Trigger 10 rapid state refreshes within 1 hour | Subsequent queries return cached languages without spawning subprocesses or re-scanning disks. | Automated (`test_get_project_languages_github_api`) |
| **TC-LANG-08** | 100% Single-Language Codebase | EC | Project contains only Python files | View language pill and card bar | Bar renders as a single uninterrupted solid segment (100.0%) with no visual seams. | Manual |
| **TC-LANG-09** | Empty or Non-Code Directory | EC | Project with only README.md or no recognized extensions | Load project | Language pill gracefully returns empty string; `#topbar-languages` remains hidden without errors. | Automated (`test_scan_local_languages`) |
| **TC-LANG-10** | GitHub API Rate Limit or Network Timeout | FM | Block network or exhaust GitHub API token | Load GitHub project | Backend catches timeout (2.0s), falls back silently to local scanner; user experiences no hanging. | Manual |

---

### Category C: Job Management & Task Execution

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-JOB-01** | Canonical Job Status Labels | BFT | Jobs in various states (`completed`, `review-needed`, `debugging`, `planned`) | Open Home jobs table | Badges display canonical terminology (`Completed`, `Review needed`, `Debugging`, `Planned`) with correct color tones. | Automated (`test_kind_labels_are_plain_language`) |
| **TC-JOB-02** | Filter Empty State Clarity | BFT | Filter with 0 jobs vs. brand new project with 0 jobs | Switch filter to "Action required" when none waiting | Table displays `No jobs match this filter.` when filtered; displays onboarding description when completely empty. | Manual / E2E |
| **TC-JOB-03** | Sorting by Last Modified and Status | BFT | Multiple jobs in list | Click `Status` and `Last modified` column headers | Table sorts in ascending/descending order; active sort direction arrow reflects state. | Manual / E2E |
| **TC-JOB-04** | "Still broken?" Quick Fix | BFT | A job exists that did not fix the problem | Open the job, choose "Still broken?", enter what you saw, submit | Creates run with action `fix`, launches live terminal stream, opens run view immediately. | Automated (`test_new_job_validates_input`) |
| **TC-JOB-05** | New Job Creation (`#/new`) | BFT | Active project loaded | Navigate to `#/new`, enter title, prompt, select model, submit | Backend writes job spec to `.orchestrator/jobs/`, launches planner run, links run to job ID. | Automated (`test_new_job_writes_spec_file_and_passes_flags`) |
| **TC-JOB-06** | Active Run Indicator on Job Row | BFT | A job has an active running process | View Home jobs list | Job row displays flashing green dot `<span class="dot"></span>Working` badge. | Automated (`test_jobs_list_marks_jobs_with_a_running_run`) |
| **TC-JOB-07** | Human Clarification Prompt | BFT / POV | Job enters `human-needed` with clarification question | View job in list and job detail view | Job grouped under "Action required" with primary "Answer" button; clicking opens dialog displaying question. | Automated (`test_question_needs_an_answer`) |
| **TC-JOB-08** | Review-Needed Merge Guard | BFT / EC | Job in `review-needed` status | Check available action buttons | Offers "Merge PR" only if a PR URL is recorded; otherwise offers "Review changes" and "Approve". | Automated (`test_review_needed_offers_merge_only_with_a_pr`) |
| **TC-JOB-09** | Malformed Job JSON Resilience | FM | Corrupted JSON file in `.orchestrator/jobs/` | Load jobs list | Server skips or flags invalid job file; valid jobs render normally without 500 Internal Server Error. | Manual |
| **TC-JOB-10** | Job Archival and Restore | BFT | Completed job | Open job menu, click "Archive job"; navigate to archived menu | Job disappears from active table; appears in archived list; can be restored to active list. | Manual |

---

### Category B: Interactive Terminal (PTY) & Streaming Runs

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-TERM-01** | Real PTY Spawning & TTY Verification | BFT | Valid action invoked (e.g. `check` or `test`) | Start run via `POST /api/runs` | Subprocess executes in genuine pseudo-terminal (`isatty() == True`), preserving color and cursor control. | Automated (`test_runs_in_a_real_tty_and_takes_input`) |
| **TC-TERM-02** | SSE Real-Time Terminal Streaming | BFT | Running process emitting stdout | Client opens `/api/runs/{id}/stream` | Server sends Server-Sent Events (`data: <base64>`); xterm.js decodes and renders in real time. | Automated (`test_start_stream_and_input`) |
| **TC-TERM-03** | Terminal Keybar Input | BFT | Interactive run prompting for input (e.g. `[y/N]`) | Click `y`, `Enter`, or `Ctrl-C` in terminal keybar | Input bytes are posted to `/api/runs/{id}/input` and received by running process stdin immediately. | Automated (`test_start_stream_and_input`) |
| **TC-TERM-04** | Dynamic Terminal Resizing | BFT | Window size changed on desktop or mobile | Resize browser viewport | FitAddon calculates new column/row dimensions; client debounces and sends `POST /api/runs/{id}/resize`. | Automated (`test_run_starts_at_requested_terminal_size`) |
| **TC-TERM-05** | Clean Process Group Termination | BFT | Running long build or script | Click "Stop" button on run page | Server sends `SIGTERM` / `SIGKILL` to entire process group (`os.killpg`); status updates to failed/stopped. | Automated (`test_stop_terminates_process_group`) |
| **TC-TERM-06** | Late Reader Stream Catch-Up | EC | Process started 10 seconds ago | Open run page midway through execution | Client requests `/stream?offset=0`; server replays all historical output from offset 0 before streaming live. | Automated (`test_late_reader_catches_up_from_offset_zero`) |
| **TC-TERM-07** | Fallback Terminal for Unsupported Browsers | EC | Browser where `window.Terminal` fails to load | Navigate to active run | Page falls back to preformatted text block (`<pre class="term-fallback">`) without throwing unhandled exceptions. | Automated (client logic) |
| **TC-TERM-08** | High-Volume Output Flooding | EC / Stress | Script emits 100,000 lines of logs | Monitor UI memory and terminal responsiveness | Terminal remains stable; memory does not crash browser tab; transcript persists to `.orchestrator/logs/ui/`. | Manual / Stress |
| **TC-TERM-09** | Run Page Recovery Follows the Job | BFT / EC / NEG | A job with several runs; a completed job; a job moved to another computer; a run with no job | Open the latest, an older and a stopped run; start a recovery from an older run's page | Only the latest run of an active job offers the job's next step and **Job settings**; older, completed, moved and unreadable cases offer a link or nothing; the server refuses a stale `recovery_of` with 409 and records `recovery_of_run_id` otherwise; a run with no job keeps **Run again** | Automated (`tests/test_run_recovery.py`, `tests/test_run_page_recovery.py`) |
| **TC-TERM-10** | Run Outcome Wording | BFT / EC | Runs that were stopped by the user, hit a usage limit, lost connection, failed to build, failed tests, or ended with no recorded reason | Open each run's page, then change the job's state | The card says what happened to that attempt (**Stopped by you**, **Run interrupted**, **Connection lost**, **Build failed**, **Tests failed**), with **Job now** from the job; "Completed work is saved" only when recorded; never "Job complete" from a run | Automated (`tests/test_run_page_recovery.py`) |

---

### Category E: Security, Authentication & Session Integrity

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-SEC-01** | Unauthorized Request Rejection | SEC | No token or cookie provided | Issue `GET /api/state` | Server responds with `HTTP 401 Unauthorized`. | Automated (`test_api_requires_token`) |
| **TC-SEC-02** | URL Token Exchange for HttpOnly Cookie | SEC | Valid access token in URL query parameter | Navigate to `http://localhost:8765/?token=<TOKEN>` | Server returns `Set-Cookie` with `HttpOnly; SameSite=Strict`; client strips token from address bar. | Automated (`test_url_token_is_exchanged_for_http_only_cookie`) |
| **TC-SEC-03** | Invalid / Expired Token Rejection | SEC | Forged or invalid token | Navigate with `?token=invalid-secret` | Server returns 401; user redirected to Sign In gate. | Automated (`test_wrong_url_token_rejected`) |
| **TC-SEC-04** | CSRF Header Requirement on Mutations | SEC | Request with valid token but missing custom header | Issue `POST /api/runs` without `X-Orchestrator-UI: 1` | Server rejects request with `HTTP 403 Forbidden`. | Automated (`test_post_requires_ui_header`) |
| **TC-SEC-05** | Content Security Policy & Clickjacking Guard | SEC | Load `/` HTML | Inspect response headers | Header contains `frame-ancestors 'none'`, restrictive script-src, and secure connect-src directives. | Automated (`test_static_index_served_with_csp`) |
| **TC-SEC-06** | Static File Path Traversal Defense | SEC | Malicious URL path requested | Issue `GET /../server.py` or `GET /%2e%2e/server.py` | Server rejects path and returns `HTTP 404 Not Found`. | Automated (`test_static_traversal_blocked`) |
| **TC-SEC-07** | Firebase ID Token Authentication | SEC | Firebase configured; valid user ID token | Post ID token to `/api/auth` | Server validates token against Google Identity Toolkit; checks email against allowed list; logs in. | Automated (`test_auth_endpoint_valid_id_token`) |
| **TC-SEC-08** | Unverified Email Address Rejection | SEC | Firebase account with unverified email | Attempt login with unverified token | Server refuses login with `email isn't verified` error (HTTP 403). | Automated (`test_auth_refuses_accounts_without_a_verified_email`) |
| **TC-SEC-09** | Sign Out Button | BFT / SEC | User logged in | Click "Sign out" in sidebar | Client clears local token; state resets; sign-in gate modal immediately blocks screen. | Manual |
| **TC-SEC-10** | Non-Localhost Binding Warning | SEC | Server started with `--host 0.0.0.0` | Observe terminal output on startup | Server displays high-visibility warning advising token requirement and private network (Tailscale) usage. | Manual |

---

### Category F: Developer Tools & Platform Views

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-TOOL-01** | Git Status & Branch Switcher View | BFT | Git repository with multiple branches | Open `#/git` | Lists local branches, current commit hash, dirty files diff preview, and branch checkout dropdown. | Automated (`test_git_state`) |
| **TC-TOOL-02** | Safe Branch Checkout Parameterization | SEC | Branch name with shell metacharacters (`main; rm -rf /`) | Attempt checkout of branch | Server passes branch as structured argument to git without shell interpolation; invalid names rejected. | Automated (`test_git_actions_validate_branches`, `test_stash_checkout_keeps_branch_out_of_the_shell_string`) |
| **TC-TOOL-03** | Test Suite Runner View | BFT | Project with tests configured | Open `#/tests`, click "Run Tests" | Spawns test action; terminal streams live test execution; shows pass/fail summary upon completion. | Automated (`test_actions_run_the_package_that_serves_the_ui_not_the_projects_copy`) |
| **TC-TOOL-04** | Device Logs Viewer | BFT | Project configured for device logging | Open `#/devlogs` | Displays recent device log sessions, crash reports, and pull trigger button. | Automated (`test_directories_expand_to_log_files_and_cloud_refs_are_described`) |
| **TC-TOOL-05** | Unconfigured Device Logs Guidance | EC | Project without remote logs enabled | Open `#/devlogs` | Renders clean explanatory card detailing setup steps rather than throwing errors. | Automated (`test_devlogs_reports_unconfigured`) |
| **TC-TOOL-06** | Configuration Submenus Navigation | BFT | Active project | Click configuration submenus trigger | Context menu opens with all configuration areas (API keys, fleet, Firebase, audit, update). | Manual / E2E |
| **TC-TOOL-07** | Onboarding Setup Wizard Checklist | BFT | New project without full configuration | Open Home view | Setup banner / wizard appears with actionable steps (Machines, AI Keys, Project Settings). | Automated (`test_config_settings_roundtrip_and_validation`) |
| **TC-TOOL-08** | Master Config Sync Across Machines | BFT | Account signed in on multiple machines | Click **Sync master config** or **Set as master** in Setup panel | Shows syncing/pushing progress, updates portable project settings from master or promotes current machine, and surfaces errors inline and via toast. | Automated (`test_master_config_pull_and_push`, `test_master_config_error_raises_on_manual_sync_and_records_status`, `test_setup_panel_master_sync_loading_and_error_ui`, `test_master_setup_sync_and_get`) |

---

### Category G: Adaptive Specification, KPI Guardrails & Prototype-First Experience Loop

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-ADAPT-01** | Living Feature Spec Provenance & Decision Depth | BFT | Sparse, partial, or detailed feature request | Run `living_spec.normalize` on request | Requirements carry `explicit`, `code_derived`, or `inferred` provenance; `planning_depth` reflects decision completeness rather than document length. | Automated (`test_provenance_tags_are_normalized_from_dicts_and_prefixed_strings`, `test_input_depth_measures_decision_resolution_not_just_length`) |
| **TC-ADAPT-02** | Dual-Pass Planning & Intent Gate Short-Circuit | BFT / EC | Feature request with high-impact/unsafe ambiguity vs. low-risk defaults | Run `new_job.py feature` | Pass A pauses at Intent Gate on conflicts or unsafe/high-impact ambiguity without running Pass B; low-risk defaults chain directly into Pass B and auto-pass gates when small and clean. | Automated (`test_two_pass_execution_runs_pass_a_then_pass_b_and_stops_early_on_intent_gate`, `test_small_clean_low_risk_plan_auto_passes_plan_gate`) |
| **TC-ADAPT-03** | Rolling-Wave Deferred Backlog Slices | BFT | Feature plan with `deferred` follow-up slices | Approve or auto-approve the parent job | `create_deferred_backlog_jobs` creates waiting `status: "backlog"` jobs linked via `deferred_from` and `feature`, displaying `Deferred slice · no plan yet`. | Automated (`test_deferred_slices_create_waiting_backlog_jobs_once`, `test_job_state_follows_deferred_slices_conflicts_and_replan_violations`) |
| **TC-ADAPT-03b** | Parts keep their story and inherit from the job | BFT / NEG | A multi-story spec with requirement ids, non-goals and constraints | Approve it; plan a part; plan a part whose plan builds a non-goal | Parts carry `parent_job_id`, story criteria, owned requirements and `depends_on`; requirement ids survive a replan; the part's planner gets the inherited block (non-goals never cut); a ruled-out plan becomes a question; review keeps Met criteria | Automated (`tests/test_job_parts.py`) |
| **TC-ADAPT-03c** | Outcome status and planning in waves | BFT / EC | A job that built its first story, with parts waiting, ready and Later | Open Home and the job page; let the background loop run | Parts say Waiting for Part N / Ready to plan / Planned for later; the ready wave is planned once, up to 3; the archived job stays in progress with "N of M parts complete" until every part is complete; a split job shows In progress | Automated (`tests/test_job_parts.py`) |
| **TC-ADAPT-03d** | Fulfilment and final verification | BFT / NEG | A job whose parts are complete, some without review evidence; parts on one branch and on separate branches | Let the loop run; fail the tests; make a fix part | Unevidenced requirements hold it; the check runs once on the integrated commit, reuses exact evidence, waits for an unmerged part, reviews the whole change; a failure blocks with Make a part to fix it, and the check reruns after the fix part completes | Automated (`tests/test_job_parts.py`) |
| **TC-ADAPT-03e** | Split into parts, guards, early scope | BFT / NEG | A too-big plan with several stories; a one-story plan; a job two levels down; a story repeating a job above | Split; review the plan | Each story becomes a part and the job only coordinates; a one-story plan is refused with the reason; no parts past three levels; repeats aren't made; a part owning no requirement is marked; plan review says how many parts and how they run | Automated (`tests/test_job_parts.py`, `tests/test_parallel_mece.py`) |
| **TC-ADAPT-03f** | Lifecycle integrity of parts | BFT / NEG | Nested parts; a missing part; parts waiting for each other; a split job; an archived job whose parts are archived | Work out the outcome; let the parts loop run | A part with parts is complete only when its outcome is; missing and looping parts are shown and never planned; a split job is done when its parts are; an unfinished archived job stays on Home and gets its final check | Automated (`tests/test_parts_integrity.py`, `tests/test_outcome_review_fixes.py`) |
| **TC-ADAPT-03g** | Evidence, decisions and a fail-closed final check | BFT / NEG | A part whose review marks 1 of 3 criteria Met; a deleted branch; amended requirements; a review with an unreadable verdict | Check fulfilment and run final verification | Every criterion must be Met; merges are proven or confirmed; a changed requirement makes the check stale; only an approving review with every criterion Met passes | Automated (`tests/test_parts_evidence.py`, `tests/test_outcome_review_fixes.py`) |
| **TC-ADAPT-03h** | Related work, part pages and required parts | BFT / POV | A defect found by a Tests job; a follow-up to a finished job; a part's page; new work on an open job | Open the pages; use New related job… | A defect is linked as Found in, never a part; follow-ups are listed apart from the outcome; a part shows its trail and what it inherits; new work is asked part or follow-up, never pre-chosen | Automated (`tests/test_related_work.py`) |
| **TC-ADAPT-03i** | Delegation contracts and checkpoints between parts | BFT / NEG | A job of 3+ parts with finished parts and more to plan; an architect answer with a blocker; an unreadable answer | Let the parts loop run; answer; go ahead or make a fix part | A part's builder, reviewer and architect get the parent's ownership, non-goals and constraints; a checkpoint runs before the next wave and holds only the parts a blocker names; no model or an unreadable answer holds nothing; a fix part is judged against the findings | Automated (`tests/test_delegation_contracts.py`, `tests/test_checkpoints.py`, `tests/test_corrective_routing.py`) |
| **TC-ADAPT-04** | Feature Success Criteria, Primary KPI + Guardrail Counter-KPI & One-Time Setup Recommendation | BFT / EC | Project with no connected analytics app, then Mixpanel + Sentry connected | Normalize two features while disconnected, then connect analytics and normalize a third | Every feature has `success_criteria` (explicit or implied); 1st disconnected run recommends KPI setup once, 2nd run ignores KPIs, and connected run pairs `primary_kpi` with `guardrail_kpis`. | Automated (`test_every_feature_has_success_criteria_and_kpi_guardrails_respect_recommend_once_then_ignore`, `test_kpi_guardrail_counter_metrics_and_recommend_once_then_ignore_policy`) |
| **TC-ADAPT-05** | Prototype-First Experience Loop (`v0.1 -> v0.2 -> v0.3`), 5-Way Change-Impact Classifier & Refactor Guardrail | BFT / POV | Job in `review-needed` (`v0.1`) | Submit `visual_or_copy`, `behavior_change`, `new_capability`, `fundamental_rethink`, and `undo` reactions; patch same file 3+ times | Classifies feedback accurately, evolves `LivingFeatureSpec`, locks prior accepted behaviors, triggers `ARCHITECTURAL REFACTOR GUARDRAIL` at $\ge 3$ patches, safely reverts on `undo`, and computes TTFE & convergence metrics. | Automated (`PrototypeFirstExperienceLoopTests`, `ExperienceApiAndUiTests`) |
| **TC-ADAPT-06** | Live Status Container & Timeline Tracking for Adaptive & Experience Phases | BFT / POV | Active planning or refinement run emitting phase headers and `[spec]`, `[gate]`, `[experience]` lines | Feed worker stream into `RunProgress`, `RunTimeline`, and `runStatus` | Live status container displays active phase label, `Pipeline stage`, `Gate status`, `Experience version`, and `Feedback impact`, then yields to completion headline when finished. | Automated (`test_adaptive_planning_phases_and_gates_tracked_in_run_progress`, `test_adaptive_planning_headers_and_spec_gate_signals_tracked_in_timeline`) |
| **TC-ADAPT-07** | Single-Pass Collapse & Combined Quality Retry | BFT / EC | Single-slice feature request returning `"pass": "combined"` with tasks; layered + untested plan | Run `new_job.py feature` | Single-slice combined response skips Pass B (1 LLM call total); a plan failing both test-case and slice checks triggers at most 1 combined self-correction retry instead of sequential retry loops. | Automated (`test_single_pass_collapse_and_combined_quality_retry_minimize_planner_calls`) |
| **TC-ADAPT-08** | Senior Architect verification, bounded, and cohesive task batching | BFT / EC / NEG | A consequential plan from an Extreme-tier planner; a small grounded plan from a paid planner; a plan the architect rejects twice; an approved plan edited before it starts; overlapping vs. disjoint small tasks | Plan each; accept the architect's suggestions; edit the plan; dispatch; call `worker_run.can_batch_cohesive_tasks` | Every consequential plan is verified whatever the planner's tier, by another model family where allowed; a small grounded plan costs no extra call; one revision and one re-verification, then the person decides (YOLO too); an edited plan shows Approve again and isn't dispatched or run until approved; overlapping small tasks batch, disjoint ones don't | Automated (`tests/test_architect_loop.py`, `tests/test_adaptive_planning.py`) |
| **TC-ADAPT-09** | Deterministic Failure Summaries & Smart PRD Sync Guardrails | BFT / EC | Build/test failure output; jobs with `visual_or_copy`/`undo` refinements or YOLO-only clarifications | Call `run_build_and_tests.analyze_failure` and `prd.should_check` | Failure summary extracts compiler/test error lines deterministically without calling an LLM; `prd.should_check` skips `visual_or_copy`/`undo` refinements and YOLO-only autoresponses on non-feature jobs. | Automated (`test_deterministic_failure_summary_and_prd_skip_guardrails`) |
| **TC-ADAPT-10** | Intake: one box, refinement, routing and its guards | BFT / NEG / POV | Requests with and without shortcuts; "a mockup only"; "just investigate"; a reload mid-draft; a pasted list of bugs | Type, Continue or skip, create | One request box; the scope question is required for no-change requests (page, server and the planner's backstop); report-only goes to Ask AI; the draft survives a reload; split bugs get their own evidence; measures are recorded | Automated (`tests/test_new_job_intake_js.py`, `tests/test_intake.py`, `tests/test_intake_extras.py`, `tests/test_planner_scope_gate.py`) |
| **TC-ADAPT-11** | Persistent execution: route, continue, report | BFT / NEG | A builder asking "should I proceed?", asking for a manual test, raising a pricing decision; a builder that ends without writing code; a part built; an outcome verified | Run the worker with these builder replies; finish a part; pass a final check | Routine questions are answered without stopping, material ones wait for the person in YOLO too, never twice; an unwritten task is carried on twice with its reason, then the person is told why; notifications say Part N built / Outcome verified; Activity sums it up | Automated (`tests/test_question_routing.py`, `tests/test_continuation.py`, `tests/test_status_notifications.py`, `tests/test_execution_measures.py`) |
| **TC-ADAPT-12** | Wrong approach vs. wrong code, and architecture alignment | BFT / NEG | A review listing an architectural problem; one listing a blocker; an approved architecture with drift in the code | Run the worker; re-plan from the review; check alignment | A wrong approach goes back to planning (never patched, YOLO too); a defect goes to the fix loop; the alignment check marks areas aligned, drift or unclear and never edits the architecture or makes a job | Automated (`tests/test_corrective_routing.py`, `tests/test_architecture_audit.py`) |
| **TC-ADAPT-13** | Efficiency safeguards: cooldowns, provenance checkpoints, fail-closed corrections & timeouts | BFT / EC / NEG | Timed-out model across worktrees; planning draft checkpoint; targeted correction failing ownership validation; `new_job` initial vs revision planning; spinner/repeated stdout | Run `run_llm`, `run_targeted_or_full_correction`, `_invalidate_stale_entries`, and `new_job` initialization | Timed-out model is cooled down for 15 minutes across worktrees; draft checkpoint is removed only after `write_json`; ownership validation errors fail closed and escalate; `reuse_existing_spec` initializes before workspace file listing; legacy string file references invalidate on dirty files; non-structured stdout noise does not extend hard timeout | Automated (`tests/test_model_attempts.py`, `tests/test_llm_call_limits.py`, `tests/test_plan_correction_ux.py`) |
| **TC-ADAPT-14** | Plan needs correction UX & guidance merging | BFT / POV | Job in `human-needed` with architect `rejected`/`concerns` at `round >= MAX_ROUNDS` (normal and `free_ai_exhausted`) | Render `job_state`, `#job-hero`, click **Fix plan**, and submit `#job-steer` guidance | Status card shows **Plan needs correction** with plain-language unmet-outcome summary, visible **Fix plan** CTA, **Review findings**, and **Add guidance** that prepends user notes to `s.state.next.params.change` without discarding architect findings | Automated (`tests/test_plan_correction_ux.py`, `tests/test_corrective_routing.py`) |
| **TC-ADAPT-15** | Unified Stopping… → Paused by you lifecycle & pause guards | BFT / EC / NEG | Running job/part stopped by user; exited run with `stop_reason: "user"`; multipart `parts_tick` / `oversight.dispatch_block` | Call `PtySession.stop`, inspect `job_state`, `runStatus`, `RunProgressView`, `job_runs._clean_sync_run`, and `parts_tick` | `stop()` sets `stopping=True` (`Stopping…` + frozen bar) and confirms `stopped=True` only on exit while preserving `result` & `progress`; `paused_by_user` blocks auto-dispatch (`dispatch_block`, `parts_tick`, `plan_tick`, `resume_cleared_jobs`); UI shows **Paused by you** with static pause orb, context-aware resume CTA, `SYNC_FIELDS` sync payload, and no `run-failed` styling | Automated (`tests/test_stop_lifecycle.py`, `tests/test_web_ui.py::test_ptysession_records_stopped`) |
| **TC-ADAPT-16** | Context Prioritization & Budgeting (3-tier, role/model-aware) | BFT / EC / NEG | Small vs. large jobs; UI vs. backend jobs; duplicate/semantic `source` sections; Ollama `window_chars` & unknown capacities; `ORCHESTRATOR_FREE_ONLY` | Run `budget_prompt_context`, `model_context_budget_chars`, and `run_llm` with fallback & correction | Small jobs omit supplementary sections; large jobs retain all essential requirements; UI jobs keep design guidance while backend jobs omit it; duplicates/semantic sources deduped; unclassified content protected; fallback recalculates budget; essential-exceeded defers to larger allowed model or fails explicitly; free-only stays in free pool; unknown capacities handled conservatively | Automated (`tests/test_context_budgeting.py`) |
| **TC-ADAPT-17** | Verification Integrity across completion, review, and parent checks | BFT / EC / NEG | Job with empty test runs, source-only claims for runtime requirements, unrelated passing tests, missing `outcome_base`, or stale commit/criteria | Call `acceptance.missing_completion_evidence`, `review_ready.parse_review_outcome`, `job_actions.complete`, `job_actions.merge`, and `final_check.check` | Empty test runs, unexecuted cited tests, unrelated tests, and stale code/wording fail closed across manual, auto, merge, and parent paths; unverified parent state persists without infinite retries until prerequisites restore | Automated (`tests/test_evidence_completion_convergence.py`) |
| **TC-ADAPT-18** | Completion Judgment, Materiality & Review Convergence | BFT / EC / NEG | Optional-only architect/reviewer findings; unsupported or fabricated blockers; reworded blockers across rounds; follow-up corrective reviews | Call `new_job.normalize_verification`, `new_job.format_architect_feedback`, `review_ready.parse_review_outcome`, `build_corrective_review_focus`, and `worker_run.execute_job` | Optional-only concerns normalize to approved and complete with `Complete with optional improvements.` without extra loops; unsupported blockers retry verification without code edits and stop as `Verification incomplete — evidence still needed.`; stable `blocker_ids` detect stagnation when findings are reworded; follow-up reviews preserve verified items and omit optional noise | Automated (`tests/test_evidence_completion_convergence.py`, `tests/test_worker_run.py`) |
| **TC-ADAPT-19** | Learning from unsuccessful jobs: lessons, recovery vs remedy, identity, sync, routing, measures | BFT / EC / NEG | A project with jobs that stalled, exhausted their correction budget, had an approach rejected, hit a usage limit or outage, or later finished verified; two computers sharing the project's state ref; a model with a mixed record | Record lessons through `experience_loop.record_failure_lesson` (and the `worker_run` hooks), complete jobs through `worker_run.execute_job`, build prompts with `relevant_lessons_block`, sync two computers with `job_sync.sync_project`, route with `model_router.builder_for_task`, summarise with `execution_measures.measures` | Only the agent's own consequential mistakes are recorded (never outages, usage limits, missing tools, the person's own feedback), redacted and bounded; a replayed attempt never inflates a count; a verified completion marks lessons *recovered* and records a *remedy* only where that job's correction history shows the lesson's own failing tests/findings were resolved by a progressing corrective step and stayed resolved; a remedy that later fails shows as *recurred*; two lessons merge only on a shared failing test or stable finding (or the same behavior in the same place), never on a shared file or a job-local requirement number; only relevant, current lessons reach the planner, builder, debugger and reviewer prompts, worded for the role and within budget; lessons survive sync without being overwritten, in any order, and an idle round pushes nothing; a model is ruled out only on recent failures across more than one job; Activity reports first-pass, corrections, rework and recurrence as observations, not causes; a damaged lessons file is kept aside, never fatal | Automated (`tests/test_experience_loop_lessons.py`, `tests/test_job_sync.py` `LessonSyncTests`, `tests/test_model_stats.py`, `tests/test_execution_measures.py`, `tests/test_worker_run.py`, `tests/test_rabbit_hole.py`, `tests/test_corrective_routing.py`, `tests/test_adaptive_planning.py`) |
| **TC-ADAPT-20** | Original intent preservation across job stages | BFT / NEG | Original request with mandatory requirements and constraints; subsequent clarification, approved amendment, child part or corrective replan | Build and compare the intent baseline and effective baseline; assemble planner, builder and reviewer prompts; run integrated final review | Original request remains distinct from later guidance; approved amendments change only authorized scope; effective mandatory requirements and inherited constraints reach actual prompts; a validation gate alone cannot substitute for the requested outcome | Automated (`tests/test_intent_preservation.py`) |
| **TC-ADAPT-21** | Grounded contextual discovery | BFT / EC / NEG | Current and stale tool observations; failed reads and discovery-only commands; new and existing files with reuse candidates and shared callers | Evaluate grounding, assemble corrective planning and builder prompts | Existence, command starts and model claims do not count as inspected content; stale observations are invalidated; task-level file references are considered; unresolved material assumptions reach the builder; localized discovery stays bounded | Automated (`tests/test_context_grounding.py`) |
| **TC-ADAPT-22** | Rabbit-hole detection and bounded recovery | BFT / EC / NEG | Repeated reads, productive edits, edit/revert cycles, unchanged failing tests, provider errors and committed scope expansion | Drive model stream and worker recovery; attempt another pivot while a correction is active | Productive work continues; unproductive cycles stop; resource failures do not consume correction budget; accumulated job scope is considered; recovery preserves valid work and failed approaches; a second unauthorized pivot stops incomplete | Automated (`tests/test_rabbit_hole.py`, `tests/test_worker_run.py`, `tests/test_corrective_routing.py`) |
| **TC-ADAPT-23** | Simplicity-first planning and implementation | BFT / EC / NEG | Existing implementation, legitimate replacement, justified dependency or abstraction, redundant state and optional simplification | Assemble actual planner, builder, debug and reviewer prompts; run reuse and quality checks; normalize findings | Prefer existing ownership and remove superseded behavior; material additions have rationale; lexical hints alone are not proof of duplication; necessary abstractions are permitted; optional improvements do not trigger corrective rounds | Automated (`tests/test_reuse_brief.py`, `tests/test_cruft_check.py`, `tests/test_quality_gate.py`, `tests/test_adaptive_planning.py`, `tests/test_evidence_completion_convergence.py`) |
| **TC-ADAPT-24** | Contextual UX evaluation and corrective evidence | BFT / EC / NEG / POV | Meaningful existing-screen change, localized copy change, new screen, missing or stale capture, and findings about different interaction states | Assemble builder and reviewer prompts; capture planned states and compare revision-bound screenshots where available; filter corrective UX findings | Surrounding context reaches prompts through bounded discovery; before/after capture is proportional and reports limitations; evidence must fit the claimed state and revision; unsupported or optional findings do not drive code changes | Automated (`tests/test_ux_review.py`, `tests/test_design_system.py`, `tests/test_ux_review_ui.py`, `tests/test_corrective_routing.py`) |
| **TC-ADAPT-25** | Continuing a stopped job with a reference that was missing | BFT / EC / NEG | Jobs stopped on one or two missing prerequisites, or on a plan that assumed something wasn't available; two computers sharing a project; uploads that are missing, altered or badly named | Add, rename, edit, replace and remove references; resume; move the job to another computer by sync, SSH or hand-off | The button matches what was supplied and names what is still missing; nothing starts by itself; finished work and the plan's approval are kept; unrelated references change nothing; a renamed reference keeps its tasks; uploads arrive checked, or the job says which is missing; nothing is sent through a public repository | Automated (`tests/test_resource_recovery.py`, `tests/test_handoff.py`, `tests/test_remote_tasks.py`) |

---

### Category H: Compute Placement Across Computers and AI Tools

| ID | Title | Type | Preconditions | Test Procedure | Expected Result | Automation |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **TC-PLACE-01** | Inventory and usage pools | BFT / SEC | Two computers on one account and one AI subscription | Refresh the inventory; send heartbeats with pool reports | Matching opaque pool ids; a usage hold on one reaches the other; no account id, email or secret leaves a computer | `test_inventory`, `test_usage_pools`, `test_placement_heartbeat` |
| **TC-PLACE-02** | Workspace readiness | BFT | Unity, .NET, node or Python project | Read readiness locally and over SSH | Cold, prepared, warm or ready, judged by the toolchains the project's commands use | `test_workspace_readiness` |
| **TC-PLACE-03** | Final verification and evidence reuse | BFT / EC | Plan of two tasks that pass alone | Run the plan; break them together; rerun on unchanged code | Combined build and tests run once; failure goes to the fix loop; identical code isn't tested twice | `test_worker_run`, `test_verified_evidence` |
| **TC-PLACE-04** | Speed vs AI usage and task profiles | BFT | Small, medium, risky and text-only cases | Choose builders under each setting | Risky or hard tasks keep the Builder; text-only models never build | `test_task_profile`, `test_compute_strategy` |
| **TC-PLACE-05** | Admission and roles | BFT / EC | Busy or calm computer; each role | Reserve local and remote leases | Refusals say why; a lone job always runs; roles limit only other computers' work | `test_admission`, `test_remote_leases` |
| **TC-PLACE-06** | Explain-mode placement | BFT | This computer and a helper in various states | Decide per task, with affinity and re-placement | Stays here unless clearly faster; each exclusion says why | `test_placement` |
| **TC-PLACE-07** | Distributed checks and kept copies | BFT / EC | Helpers with leases granted or refused; submodules | Split two to eight checks; reuse a kept copy | Checks spread to finish soonest; refused helpers keep none; caches survive; leftover refs are swept | `test_verification_placement`, `test_verification_worker`, `test_workspaces`, `test_verification_candidate` |
| **TC-PLACE-08** | Remote tasks | BFT / EC / SEC | Act mode, task helper | Run a task remotely; move the job mid-run; stop renewing | Only this attempt on this code for a job still here is applied; everything else runs here | `test_remote_tasks` |
| **TC-PLACE-09** | AI calls at once | BFT / EC | Several calls on one subscription across computers | Hold slots; report calls through the heartbeat | At most the limit run at once; other computers' calls count; never fewer than one slot | `test_ai_slots`, `test_placement_heartbeat` |
| **TC-PLACE-10** | Overlaps across computers | BFT / POV | Open job on another computer touching the same files | Open the job page; start the job | The page names the other computer; the log warns when that job is building | `test_job_overlap`, `test_worker_run` |
| **TC-PLACE-11** | Learning from history | BFT / EC | Step timings for several models, computers and decisions | Compute track records, confidence, calibrated margin and expected repairs; choose builders and placements | A cheap model failing most tasks of a kind is passed over; scattered or noisy estimates need a larger saving before work moves | `test_model_stats`, `test_calibration`, `test_placement` |
| **TC-PLACE-12** | Settings and success measures | BFT / POV | A project with an SSH worker | Change Where work runs, each helper box, and a check's Can run on another computer; open Analytics | Saved without file edits; split checks refused with the reason until checks are marked; editing a check keeps its flag; the Work across computers card shows time to a result, tasks elsewhere and estimate error | `test_placement_settings`, `test_placement_report` |
| **TC-PLACE-13** | Proving it helps | BFT / EC | Recorded decisions; Trial mode; waits for the folder | Replay decisions; split jobs in Trial; record a wait | The card says what Act would have changed, both Trial halves' times, and waits; each job stays in its Trial half; the runner-up appears in Why | `test_placement_report`, `test_worker_run`, `test_placement` |
| **TC-PLACE-14** | Remote overhead and guardrails | BFT / NEG | A helper that times its task; results that time out, are set aside or won't apply; a full disk | Run tasks remotely and read Analytics | The helper's setup/run/hand-back come back; each thrown-away attempt is recorded with its reason and lost time; the card shows the overhead and flags lost work | `test_remote_tasks`, `test_worker_run`, `test_placement_report` |
| **TC-PLACE-15** | Judged guardrails and other toolchains | BFT / NEG | Jobs with failed final checks or unresolved reviews, some that moved work; a Felt slow report; Gradle, Android and unrecognised projects | Read Analytics; press Felt slow just now; read readiness | Regressions and unresolved reviews split by moved work; slow reports matched to work running there; an Android app needs a JDK and the SDK, an unrecognised project is never warm | `test_placement_report`, `test_placement_settings`, `test_workspace_readiness` |

---

## 3. User Perspective (POV) Scenarios & Walkthroughs

### Scenario 1: First-Time Developer Onboarding (Zero Config)
- **Persona**: Alex, a new iOS engineer opening Orchestrator for the first time.
- **Journey**:
  1. Alex runs `orchestrator ui` in their terminal.
  2. Browser opens automatically to `http://127.0.0.1:8765/?token=...`.
  3. Token exchanges silently for an HttpOnly session cookie; URL cleanses.
  4. Setup Checklist appears indicating missing machine worker or API keys.
  5. Alex runs Setup Wizard, configures Gemini/Claude keys, and returns to Home.
- **Success Criteria**: Zero manual terminal file edits needed; clear wizard instructions; no ambiguous error codes.

### Scenario 2: Multi-Project Lead Developer
- **Persona**: Sarah, managing 3 customer projects and 1 internal tool.
- **Journey**:
  1. Sarah navigates to `#/projects`.
  2. She filters by "GitHub" to check remote repo synchronization.
  3. She observes language breakdown pills (e.g. Thirteen: Swift 86.1%, Python 12.0%).
  4. She checks uncommitted dirty file indicators on cards before switching.
  5. She switches to `Themis` with one click; topbar header and state instantly update.
- **Success Criteria**: Rapid context switching (< 200ms); zero project cross-contamination; dirty states immediately apparent.

### Scenario 3: Remote Mobile Operator over Cloudflare Tunnel
- **Persona**: Dave, monitoring automated test runs from his iPhone while away from his desk.
- **Journey**:
  1. Dave opens Cloudflare tunnel URL `https://...trycloudflare.com` on Safari iOS.
  2. Authenticates via Firebase Google sign-in with company email.
  3. Top bar displays project name and language pills formatted for compact mobile viewport.
  4. Terminal displays with touch-friendly keybar buttons (`Ctrl-C`, `Enter`, `Esc`).
  5. Dave taps "Sign out" when done to invalidate cached tokens on his phone.
- **Success Criteria**: Mobile-responsive layout (< 400px width); keyboard doesn't obscure terminal; sign-out clears the session securely.

### Scenario 4: Fast Bug Triage & Quick Fix
- **Persona**: Morgan, investigating a test failure reported on main branch.
- **Journey**:
  1. Morgan lands on Home dashboard; sees job marked `Debugging` in red.
  2. Clicks job row; reads test audit failure output and error trace.
  3. Clicks "Still broken?" on the job; types `Fix lobby seat index out of bounds`.
  4. Watches real-time streaming PTY output as the agent applies fix and verifies tests.
  5. Job status updates to `Completed` with green badge.
- **Success Criteria**: Entire cycle completed from web UI; live feedback during execution; clear next-action buttons.

---

## 4. Edge Cases, Failure Modes & Stress Matrix

| Failure / Edge Condition | Vulnerability or Symptom | Expected System Behavior & Mitigation |
| :--- | :--- | :--- |
| **Network Partition during GitHub API call** | Request hangs or UI freezes. | 2.0s strict timeout on `subprocess.run(["gh", ...])`; catches exception and falls back to local scanner. |
| **Corrupted `project.json`** | Python `json.JSONDecodeError` crashing server. | `read_json_file` catches `JSONDecodeError`, logs error, and returns empty dict default safely. |
| **Stale Git lock file (`.git/index.lock`)** | Branch checkout, pull, or commit commands fail. | Worker auto-removes locks >10s old only when `lsof` confirms no open handle (failing closed otherwise); UI offers modal-confirmed `git-unlock-index` recovery (`Remove lock & Rerun`). |
| **Untracked files blocking `git pull`** | Fast-forward or rebase pull aborts on colliding untracked paths. | Worker unlinks colliding regular files only when `git hash-object` matches `origin/<branch>:<path>` and retries; non-identical files stay intact and UI offers scoped `git-stash` (`Stash colliding files & Rerun`). |
| **Diverged local/remote branch** | Local and remote commits diverge and auto-rebase conflicts. | Worker aborts rebase cleanly and reports branch error; UI offers modal-confirmed `git-sync-branch` (`Sync with remote & Rerun`). |
| **Missing `build_command` / `test_command`** | Non-Xcode repo lacks `.orchestrator/project.json` commands and `docs/build-test-commands.md` blocks. | `extract_commands()` falls back to `detect_project_stack(ROOT)`; if still unresolved, `setup_checklist` (`build_test_commands`) and `job_blockers` block before execution and link to `#/checkup` (`test_extract_commands_falls_back_to_detected_stack`, `test_build_and_test_commands_checked_in_setup_and_job_blockers`). |
| **Rapid Polling while Typing** | User input in text field overwritten by background tick. | `tick()` explicitly checks `document.activeElement.matches("input, textarea, select")` and skips reload if active. |
| **Process Stalled in Infinite Loop** | Zombie process consuming CPU. | User clicks "Stop" button; server signals process group via `os.killpg(session.pgid, signal.SIGTERM)`. |
| **Expired AI OAuth during `debug_job`** | Fix loop crashes with exit 1 and wastes iteration counter. | `debug_job.py` catches LLM failure, rolls back `iteration`, records a structured `sign_in` blocker (`status: human-needed`), and the UI offers 1-click sign-in that auto-retries the job on completion (`test_auth_failure_in_propose_records_blocker_and_does_not_burn_iteration`, `test_on_connected_fires_only_on_success`). |
| **AI Tool Dotfiles Polluting Review Diff** | `.claude/` or `.orchestrator/` helper files show up as "unsaved (local)" on Ready-to-merge jobs. | `job_changes()` filters internal/AI-tool paths from `files`, `local_files`, `summary_line`, and `local_summary` (`test_job_changes_filters_internal_ai_tool_dotfiles`). |
| **Hosted Web App ZIP Download** | Relative `window.open("/api/...")` hits Firebase Hosting (404) without auth token. | `downloadApiFile()` fetches `${getBackendUrl()}/api/...` with `Authorization: Bearer`, extracts `Content-Disposition` filename, and downloads via Blob URL (`test_download_api_file_uses_backend_url_and_bearer_auth`). |
| **Parallel Job Collisions & Dropped Sibling Requirements (Loose MECE)** | Two parallel jobs collide on unplanned/adjacent files or drop a parent requirement between splintered siblings. | `parallel_mece` injects active peer lanes into planner/builder prompts, tiers `parallel_jobs.decide()` into hard/soft/disjoint, flags mid-run drift via `scope_check` (`peer_overlap`), and checks sibling CE coverage for splintered parents and Features (`tests/test_parallel_mece.py`). |
| **Ultra-narrow Mobile Viewport (< 340px)** | Elements overlap or break container width. | Responsive flexbox with `flex-wrap: wrap`, collapsible sidebar, and minified dot labels. |

---

## 5. Verification Commands & Test Execution

Run the canonical validation suite in terminal:

```bash
# 1. Syntax & compilation audit
python3 -m compileall -q orchestrator tests

# 2. Complete unit & integration test suite
python3 -m unittest discover -s tests -p "test_*.py"

# 3. Direct execution of web UI test suite
python3 -m unittest tests/test_web_ui.py

# 4. Project configuration schema verification
orchestrator check-config
```
