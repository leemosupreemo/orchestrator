# Context management

**Purpose.** What each AI call is sent, what may be left out, and what it cost.

**Canonical implementation.** `orchestrator/scripts/llm.py` (budgeting, retries, handoffs, the attempt log),
`orchestrator/living_spec.py` (intent and spec), `orchestrator/design_system.py` (design context).

## Invariants

- Essential context is never dropped: blocks marked essential, and anything outside a context block.
- The person's request and approved requirements are quoted, never summarized away.
- Nothing is invented to make a reply pass a check.
- Free-only and allowed-model limits hold through every retry and fallback.

## Selection and size

Context blocks carry a priority (`essential`, `relevant`, `supplementary`) and a category.

1. Design blocks that aren't essential are left out of non-UI work, and supplementary ones out of small jobs.
2. Unless the work is complex, a prompt over about 60,000 characters drops supplementary blocks (project documents and the
   test list), largest first. The prompt says to read those files directly.
3. Past the model's own capacity, relevant blocks go too, in the order the role can best spare.

## Saying things once

- Identical blocks are sent once.
- Planning refers to requirements already quoted in the intent block by id instead of rewording them.
- A review drops the brief's criteria list when its own criteria block states every line.
- A large diff is reviewed in sections; sections without interface files carry no design rules.
- The builder's brief leaves out the notes that only help a person read it.

## Handoffs and fallback

When a call fails over to another model, the next one is told what was observed, what failed and what remains; stale
entries are dropped. An independent plan verifier is given evidence rather than earlier conclusions.

## Retries

| What went wrong | What happens |
|---|---|
| Trailing commas in the JSON | Fixed without another call |
| Broken JSON, or a builder reporting in prose | A small formatting-only request with the reply and the expected shape; no editing |
| Cut off, described, written to a file, or missing required content | The task is asked again in full |
| Still unusable, timeout, quota, sign-in | The next allowed model |

## Token use

`.orchestrator/logs/model-attempts.jsonl` records, per attempt, the calls made, characters and estimated tokens sent and
received (by context category), and `provider_tokens` when the provider reports them. Only Codex does in the mode used
here. Estimates are characters divided by three and don't include a tool's own reading while it works.

## Project instructions

`project_instructions.effective` is the one answer to which instructions apply: the person's own, then the project's, then those of each
folder the work touches, the nearest last. `llm.run_llm` adds them once per call, before choosing a model, so every fallback attempt and
every provider gets the same text. They are read at the commit the job started from, fetched when this computer doesn't have it; if it can't be had, the AI and the run are told so and no other version is given. Limits are 8,000 characters a file and 16,000 in
all, the nearest folder first; what doesn't fit is named. The run event `instructions` and `model-attempts.jsonl` record each file and
its hash. Questions outside a job, connection checks and calls in a scratch folder get none.

A [workflow](user-guide.md#workflows) is text in the job's request (`workflows.request_block`), so it is never a separate section.

## Retrieving documents

Planning gets the openings of the first few project documents (README, documentation map and architecture
first), plus the section names of any cut short. Open the file for the section that matters.

## Finding the relevant part of a project

`project_lookup.look(root, text, budget=…)` finds what a question or task is about without a model: the paths, code names and less
common words in the text, where those names are defined and used, the tests beside them, the nearest folder's `AGENTS.md` or
`CLAUDE.md`, and the files' recent commits. It returns numbered excerpts within the budget, and `evidence`: path, lines and a hash of
each file read. Text that names nothing specific finds nothing, so a general question costs nothing extra.

- **Ask AI** puts the result in place of the general look at main files, in at most 30% of its context, and keeps the evidence on
  the answer (`sources`). A follow-up that names nothing itself starts from the last answer's files if they haven't changed. Where the
  boundary can be enforced, the question runs inside the project, read-only, so a tool that opens files can look further.
- **A model that can't open files** gets the result as a `relevant` section when it reviews, plans, verifies or debugs for a job, and
  what was read is recorded in the handoff as inspected. A model with tools gets nothing: it looks for itself.
- **Planning** gets paths and line numbers only, instead of the list of workspace files.

A result is reused while the commit and the working tree are unchanged. Secrets, dependencies, build output, links and files git
ignores are never read, and token-shaped text is removed. Outside a git repository nothing is looked up.

## Verification

`tests/test_context_budgeting.py`, `tests/test_llm_json_retry.py`, `tests/test_prompt_duplication.py`,
`tests/test_project_docs.py`. Fallback and convergence rules in full: [AI workflow](ai-workflow.md).
