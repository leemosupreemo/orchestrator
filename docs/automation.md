# Running Orchestrator from other programs

Ask a question, create a job, follow it and read its verified outcome, as JSON. These commands make and run jobs with the same code
as the app (`orchestrator/automation.py`), so the project's AI settings, permissions and checks apply unchanged.

```bash
orchestrator ask "How is sign-in built?" --json
orchestrator job create --request "Fix the crash when rejoining" --json    # plans it, doesn't build it
git log -5 | orchestrator job create --request - --workflow project:code-review --start --json
orchestrator job status JOB_ID --json
orchestrator job wait JOB_ID --timeout 3600 --json
orchestrator job wait JOB_ID --events        # one JSON line per change, then {"event": "result", …}
orchestrator workflows --json
orchestrator instructions --file web/app.js --json
```

Add `--project <name or folder>` to work on a project from anywhere. `-` reads the text from standard input. With `--json`, standard
output holds JSON and nothing else; planning progress goes to standard error.

## What you get

`job create`, `job status` and `job wait` print the same object:

| Field | Meaning |
|---|---|
| `job`, `title`, `status`, `state` | The job, and the state its page shows |
| `running`, `finished` | Whether a run has it now; whether there is nothing left to do |
| `verified`, `verification` | Whether the completion gate has proof of every requirement, and why not |
| `needs` | What it waits for, see below |
| `tasks`, `branch`, `commit`, `pull_request` | The work so far |
| `computer` | Only when the job is kept on another computer |

`job wait` adds `result`: the word for its exit code.

| Exit code | `result` or `error.code` | Meaning |
|---|---|---|
| 0 | `ok` | Done. For `wait`: the outcome is verified (merging it may still be yours to do) |
| 1 | `error` | It couldn't be done; `error.message` says why |
| 2 | `usage` | Wrong arguments |
| 3 | `needs_person` | A person's decision or something only they have is needed: read `needs` |
| 4 | `unverified` | The job ended without a verified outcome |
| 5 | `timeout` | `--timeout` passed. The job goes on |

## Decisions stay with a person

Running without a person is never taken as their approval:

- `job create` only plans. `--start` builds the plan once it passes the project's checks, and stops where a person is needed.
  `--yolo` (only with `--start`) goes on without the approvals you would give, like YOLO in the app.
- A request that looks like an open job isn't made twice unless you say `--allow-duplicate`.
- Free AI only applies when the project has it on, or with `--free`.

Each entry of `needs` has a `kind` (`question`, `approval`, `confirmation`, `action`, `reference`, `setup`), a `message` and, where a
command answers it, that `command` as a list of arguments. For a question, replace `ANSWER`. Run it only when the person has said so.

Closing the calling program doesn't stop a job that was started. Nothing is installed or left running in the background by these
commands themselves.
