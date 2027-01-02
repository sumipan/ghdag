# ghdag

ghdag is a local workflow foundation for agent work, for one machine and files only. It does three things, and only these three:

- **Intake** — turn a request into queued tasks. `ghdag watch` polls labelled Issues (GitHub, or a file-backed `LocalForge`), `ghdag trigger` dispatches one Issue, and the MCP tool `ghdag_enqueue` accepts tasks from an agent. All of them append lines to `exec.jsonl`.
- **Execution** — `ghdag run` reads `exec.jsonl` and starts each task on your machine once its dependencies have succeeded. Tasks are local engine CLIs (the `claude`, `codex` and `cursor` engines) or `shell` (`bash`) steps.
- **Recording** — every task leaves a `done/<uuid>` marker, lifecycle events in `audit.jsonl`, and a result file, so a run can be inspected and recovered after the fact. ([Guarantees and limits](#guarantees-and-limits))

Intake and execution are separate processes that share nothing but files on disk. There is no server, no hosted runner and no database: coordination is the queue file, a few runtime directories and `fcntl` locks.

### What ghdag is not

- Not a hosted CI service: ghdag runs where you start it and uses no hosted runners.
- Not an LLM SDK: engines are invoked through their own CLIs, and ghdag never calls a model HTTP API.
- Not a distributed scheduler: see [Guarantees and limits](#guarantees-and-limits).
- Not a general git client: `ghdag.vcs` commits only owned path prefixes and never resolves a conflict for you.
- No agents, personas or chat integrations: applications build those on top of the intake and execution primitives.

## Status

![stability](https://img.shields.io/badge/stability-pre--1.0-orange) [![version](https://img.shields.io/github/v/tag/sumipan/ghdag?sort=semver&label=version)](https://github.com/sumipan/ghdag/releases) ![python](https://img.shields.io/badge/python-%3E%3D3.14-blue) ![license](https://img.shields.io/badge/license-MIT-green)

| Item | Value |
|---|---|
| Releases | Git tags `vX.Y.Z`, listed on [GitHub releases](https://github.com/sumipan/ghdag/releases) |
| Stability | pre-1.0 (`0.Y.Z`): public symbols, CLI options and file formats may change in any minor release |
| Platform | POSIX (`fcntl` locks, process groups) |

[llms.txt](./llms.txt) is a short overview for LLM readers. [TESTING.md](./TESTING.md) describes what the tests pin. [CHANGELOG.md](./CHANGELOG.md) records releases from its first entry onward; earlier changes are not recorded. [SECURITY.md](./SECURITY.md) explains how to report a vulnerability privately.

## Installation

Prerequisites:

- Python `>=3.14` on a POSIX system.
- For LLM steps, the engine CLI on `PATH` (see [Engines](#engines-and-permissions)). Shell steps need only `bash`.
- `git` for `ghdag.vcs` sinks and for `LocalForge`. `docker` only when a permission uses `sandbox="container"`.

Install a release tag from GitHub. Replace `<tag>` with a tag from [GitHub releases](https://github.com/sumipan/ghdag/releases), or install from a checkout with the development tools:

```bash
pip install "git+https://github.com/sumipan/ghdag.git@<tag>"
ghdag version
# from a checkout:
git clone https://github.com/sumipan/ghdag.git && cd ghdag
pip install -e ".[dev]"
```

| Item | Value |
|---|---|
| Console script | `ghdag` -> `ghdag.cli:main` (also `python -m ghdag`) |
| Dependencies | `[project]` and `[project.optional-dependencies]` in `pyproject.toml` (the `dev` extra holds the test and lint tools) |
| Package data | `ghdag/py.typed`, `ghdag/ui/static/*`, `ghdag/schemas/*.json`, `ghdag/mcp/skills/ghdag-mcp/SKILL.md` |

GitHub access uses the standard library (`urllib`). ghdag needs neither `requests` nor the `gh` CLI.

## Quick Start

This script needs no token. It uses a local forge (`forge: local` in `.ghdag/config.yml`) with a throwaway git checkout as the forge, defines a one-step shell workflow, creates a labelled Issue, enqueues it with `ghdag watch --once`, and lets a background `ghdag run` execute it. Set `GHDAG_QUICKSTART_WORKDIR` to choose the working directory.

<!-- ghdag-localforge-quick-start -->
```bash
set -euo pipefail
unset GITHUB_TOKEN GH_TOKEN GITHUB_REPOSITORIES GHDAG_FORGE GHDAG_FORGE_ROOT
ROOT="${GHDAG_QUICKSTART_WORKDIR:-$(mktemp -d)}"
cd "$ROOT"
mkdir -p .ghdag
printf 'forge: local\nforge_root: "%s"\n' "$ROOT" > .ghdag/config.yml

git init -q
git config user.email "quickstart@example.com"
git config user.name "ghdag quickstart"
printf 'init\n' > README.md
git add README.md
git commit -q -m init
git branch -M main

mkdir -p workflows/sample/templates jobs
cat > workflows/sample/workflow.yml <<'YAML'
name: local-quickstart
template_dir: templates
triggers:
  - label: "pipeline:develop-ready"
    handler: run
handlers:
  run:
    steps:
      - id: write-out
        template: write-out
        engine: shell
YAML
cat > workflows/sample/templates/write-out.md <<'MD'
printf 'quickstart-ok\n' > quickstart.out
printf 'quickstart-ok\n' > "jobs/${result_filename}"
MD
touch jobs/exec.jsonl

ISSUE="$(python -m ghdag.github_cli issue create --title quickstart --body body)"
python -m ghdag.github_cli issue edit "$ISSUE" --add-label pipeline:develop-ready

python -m ghdag run jobs/exec.jsonl &
RUNNER_PID=$!
python -m ghdag watch workflows --exec-jsonl jobs/exec.jsonl --once

for _ in $(seq 1 300); do
  if compgen -G "jobs/done/*" > /dev/null && [[ "$(cat jobs/done/*)" == "0" ]]; then
    break
  fi
  sleep 0.05
done
kill "$RUNNER_PID" 2>/dev/null || true
wait "$RUNNER_PID" 2>/dev/null || true

test -f quickstart.out
test "$(grep -cve '^[[:space:]]*$' jobs/exec.jsonl || true)" -eq 1
```

Afterwards `jobs/exec.jsonl` holds one task line, `jobs/done/<uuid>` contains `0`, and `jobs/audit.jsonl` holds the lifecycle events.

## Concepts

### Processes and files

Intake (`ghdag watch`, `ghdag trigger`, `ghdag mcp`) and execution (`ghdag run`) never import each other and meet only in `jobs/exec.jsonl`, one task per line; `depends` lists upstream UUIDs. A hand-written file runs the same way, and lines appended later run without a restart:

```bash
mkdir -p jobs && echo '{"uuid":"demo-0001","command":"echo hello","depends":[]}' > jobs/exec.jsonl
ghdag run jobs/exec.jsonl   # long-running; stop with Ctrl-C (SIGINT) or SIGTERM
```

| Entry | Written by | Read by | Contents |
|---|---|---|---|
| `exec.jsonl` | `TaskQueue.enqueue`, `DagEngine.append_task` | `DagEngine` | One task record per line ([fields](#execjsonl-task-fields)) |
| order and result files | intake (order), the runner (result) | the engine, people | The order text a task runs, and the text it produced (`result_path`) |
| `audit.jsonl` | `AuditHooks`, `ghdag.io.audit`, git sinks | `ghdag audit-query`, `ghdag.io.read_audit_records`, Web UI | Who asked for a task, where it ran and how it ended, with correlation IDs and `stderr_path` ([Audit records](#audit-records)); rotated by size |
| `metrics.jsonl`, `task-records/<uuid>.jsonl` | `ghdag run`; running tasks | people; the runner | One metrics record per finished task; records a running task appends, which the runner forwards to `audit.jsonl` and then removes |
| `done/<uuid>` | the runner | dispatcher, `ghdag status`, `ghdag dag recover`, Web UI | [Done marker](#done-markers): `0` or a failure class |
| `running/<uuid>.json`, `cancel/<uuid>` | the runner at launch; `ghdag dag cancel`, `ghdag.dag.request_cancel`, Web UI | the runner, `ghdag status --running` | `started_at`, `pgid` (added once the process has started), optional `interrupted_at` and `interrupted_reruns`, removed when the task exits; `running/<uuid>.pid` holds the process id written by the task process itself; `running/<uuid>.exit` holds the exit status of the command, written by the task wrapper when the command ends and removed when the task is closed; an empty cancel request |
| `events/<uuid>.jsonl`, `stderr/<uuid>/` | the runner | Web UI progress, people | Engine stream events; redacted stderr of failed tasks ([details](#reviewing-task-runs)) |
| `fanout-pending/`, `quota-waiting/`, `redo/`, `.sessions/` | the runner | the runner, `resume_from` steps | Children a fan-out parent waits for; engines a task waits on after `wait_quota`; [redo](#runner-lifecycle) state; engine session IDs |
| `quota-gate.json`, `quota-gate.json.lock` | `QuotaGate`, `ghdag quota` | launch admission | [Quota state](#quota-state-quota-gatejson) and its lock file |
| `node-groups.json`, `node-drain.json`, `node-unreachable.json` | the runner, `ghdag node drain` / `resume` | the runner, `ghdag node status` | [Execution node](#execution-nodes) bindings, drained nodes, nodes skipped after an `ssh` failure |
| `.pipeline-state/` | `TaskQueue` | dispatcher, `ghdag status`, `ghdag dag recover` | Which tasks belong to which Issue / handler run |

These entries live in the queue directory (`jobs/`, next to `exec.jsonl`), except `.pipeline-state/`, which lives one level above it. To put state elsewhere, pass `--pipeline-state-dir` (watch, trigger, status, mcp, dag recover) or `--state-dir` (dag cancel, quota, node) to each command. `.ghdag.lock` is the runner lock ([One machine](#one-machine)).

### Runner lifecycle

| Phase | Behavior |
|---|---|
| Launch | A task starts when every task in `depends` has succeeded and `QuotaGate.admit` admits its engine. Each task runs in its own process group with the [task environment](#task-environment) |
| Dependency failure or skip | Tasks downstream of a failed task get `DEP_FAILED`. Tasks downstream of a task whose reply block has `skip_downstream: true` are not launched and get `SKIPPED_BY_UPSTREAM` (hook `on_task_skipped_by_upstream`, audit line `task_skipped_by_upstream`, once per task); `DEP_FAILED` wins when any dependency failed |
| [Reply block](#reply-block) | A result may end with a fenced YAML block whose info string is `ghdag` (schema `reply-block` lists the keys). When the process exits `0` without an engine error, this block alone decides how the task is closed: `status: rejected` gives `REJECTED_FINAL` (unless a redo applies), `status: failed` gives `PIPELINE_FAILED:<code>_FAILED`, an invalid block gives `PIPELINE_FAILED:REPLY_BLOCK_FAILED`, and `status: ok` or no block succeeds unless the result is [empty](#done-markers) |
| [Reply block](#reply-block): `wait_quota`, `wait_slot`, `children`, `skip_downstream` | `wait_quota` keeps the task pending without a done marker, pauses the named engines in the quota gate and relaunches the task when one is available again. `ok` with `children` declares fan-out: the runner enqueues the children and the parent completes when they do. `ok` with `skip_downstream: true` and a one-sentence `reason` (no `code` or `children`) closes the task with `0`. ghdag moves no labels when a run ends, so such a step must make any finishing label transition itself |
| [Redo](#redo-range) | A step with `redo: {from: <step id>, max: <n>}` that replies `status: rejected` while attempts remain gets no done marker. The steps from `from` through the check step run again, previous results are kept as `<result>.prev-<timestamp>`, state is in `redo/<uuid>.json`, and the rerun steps receive `GHDAG_REDO_*` variables. Without `redo`, or once `max` is used up, the step closes with `REJECTED_FINAL` and its dependents get `DEP_FAILED` |
| Repair turn | When the reply block or fan-out is invalid and a session is stored, the runner resumes it once with a repair order (`DagConfig.max_repair_turns`, audit event `llm.repair_turn`), through quota admission; if refused, the original failure stands |
| Retry and circuit breaker | while the retry count is below `DagConfig.max_retry` (default `1`), ghdag starts the same task again after a retryable engine error (same uuid, same `exec.jsonl` line); the count is the `retry` field of the record plus `engine_retries` in `task-counts/<uuid>.json`. A relaunched attempt writes no done marker and calls no `on_task_failure` hook; its result is kept as `<result>.prev-<timestamp>`, one `task_retry` record goes to `audit.jsonl`, and dependents keep waiting. The failure still counts toward `max_consecutive_failures`. At the limit, or when the error is not retryable, the task ends with `ENGINE_ERROR_FINAL` and the hook is called once. `ENGINE_ERROR` is no longer written, but it is still read, so old markers keep their meaning. `QUOTA_EXHAUSTED` is separate: it pauses the engine and does not use `max_retry`. An engine with a broken environment (missing binary) is temporarily blocked. After `max_consecutive_failures` (5) failures in a row the runner stops launching tasks (audit event `circuit_breaker_tripped`), waits for running and adopted tasks to finish (each with its own timeout; cancel requests are still applied), writes their done markers and terminal records, and then exits. No `interrupted_at` is recorded and no task is terminated because of the breaker. A repair turn or resume fallback that would start during this wait is not started; the next runner launches the task again; the count resets when failures are more than `failure_window_sec` (60 s) apart. A `shell` task queued through `ghdag_enqueue` that ends with exit code `0` or a plain non-zero exit neither counts as a failure nor resets the count (timeouts and engine or environment errors still count) |
| Stall guard | A cursor task's `cat` child or recursive `grep` child (under the shell state-snapshot shell) at zero CPU for 180 seconds gets SIGTERM (audit event `stall_guard`); the limit is fixed |
| Timeout, cancel, SIGTERM / SIGINT | A timeout or cancel sends SIGTERM to the process group and SIGKILL after `DagConfig.kill_grace` (10 s); done marker `TIMEOUT` / `CANCELLED`. The first SIGTERM / SIGINT to the runner stops launching, records `interrupted_at`, waits for running tasks up to `task_timeout` and terminates the rest; the second exits immediately. The same applies to a first signal during the circuit-breaker wait (see "Retry and circuit breaker"): it records `interrupted_at`, waits up to `task_timeout` and terminates the rest, and a second signal exits immediately. [Runner restart](#runner-restart) |

### Reply block

A step can end its result with a fenced YAML block whose info string is `ghdag`. If there are several, the last block counts; if it is not closed, the block is invalid. For claude, every reply of the run is joined first (in printed order, a blank line between, empty replies left out), so the last block in the joined text counts and its `status` is used: a block in a later reply wins over one in an earlier reply, and a block in the first reply is found when later replies have none. It is read only when the process exits `0` and the engine output reports no error.

````text
```ghdag
status: failed
code: SOURCE_MISSING
reason: the referenced file does not exist
```
````

| `status` | Use it when | Required | Optional | What happens |
|---|---|---|---|---|
| `ok` | The work is done | | `code`, or `children`, or `skip_downstream: true` with `reason` | Dependents run. With `children`, the children are enqueued and the task closes when they finish. With `skip_downstream`, dependents get `SKIPPED_BY_UPSTREAM` |
| `rejected` | A check did not pass, and redoing the work may help | `reason` | | A [redo](#redo-range) if the step has one and reruns remain, otherwise `REJECTED_FINAL` |
| `failed` | The work cannot be finished, and redoing it would not help | `code` | `reason`, `problems` | `PIPELINE_FAILED:<code>_FAILED`; a code that already ends in `_FAILED` is used as it is |
| `wait_quota` | The quota of an engine is used up | `engines` | `after` (with time zone), `reason` | No done marker. The engines are paused until `after`, or for `DagConfig.quota_pause_ttl_seconds` (3600 s) without it. The task starts again when the quota gate admits one of them |
| `wait_slot` | An engine has no free slot | `engines` | `reason` | No done marker. The engines are not paused. The task starts again when one of them has a free slot |

- `ghdag schema show reply-block` prints the schema. An unknown key, or a key that the table does not allow for that `status`, makes the block invalid, as does a block that is not closed, a key that is not a string, or a value YAML cannot read (such as an impossible date): `PIPELINE_FAILED:REPLY_BLOCK_FAILED` after one [repair turn](#runner-lifecycle) when a session is stored. An engine name that ghdag does not know in `wait_quota` / `wait_slot` gives `PIPELINE_FAILED:WAIT_QUOTA_INVALID` / `PIPELINE_FAILED:WAIT_SLOT_INVALID`.
- Without a block, exit code `0` means success, except for an empty LLM result (`EMPTY_RESULT`). So an LLM that only writes "I could not do it" in prose succeeds. Tell it in the order which block to return in that case, or check the result in a later step.

### Redo range

With `redo: {from: <step id>, max: <n>}` on a check step, a `rejected` reply runs a range of steps again. The range is the `from` step, the check step, and every step that depends on the `from` step and that the check step depends on, directly or through other steps. `ghdag validate` prints the range of each check step.

- `max` counts reruns, so `max: 1` allows two runs in total. A rerun also needs every step of the range to still have its `exec.jsonl` line.
- The `from` step must be an ancestor of the check step. A step outside the range that depends on a step in the range other than the check step must also depend on the check step, directly or through other steps. Two ranges must be separate, or one must contain the other. Otherwise loading fails with `STEP_REDO_INVALID`.
- When an outer range runs again, the rerun count of each check step inside it starts again from zero.
- Each step in the range keeps its previous result as `<result>.prev-<timestamp>`. In a rerun, the step gets `GHDAG_REDO_ATTEMPT` (`2` in the first rerun; not set in the first run), `GHDAG_REDO_REASON_PATH` (the result of the check step) and `GHDAG_REDO_PREVIOUS_RESULT` (its own previous result). An LLM step that reads its order from stdin also runs `<order>-redo<N>.md`: the original order followed by the attempt number and these two paths.
- A step with `redo` gets `GHDAG_REDO_MAX` (the `max` of its definition) in every run, the first included. It counts reruns, so `1` allows two runs in total. A check step that is not inside another redo range is in its last attempt when `GHDAG_REDO_ATTEMPT` equals `GHDAG_REDO_MAX` + 1. For a check step inside another range this does not hold: its attempt number keeps growing while its rerun count starts again from zero.
- After the last allowed rerun, a `rejected` reply closes the check step with `REJECTED_FINAL`, and its dependents get `DEP_FAILED`. To continue with an imperfect result, let the check step return `ok` in its last attempt (for a check step not inside another range, when `GHDAG_REDO_ATTEMPT` equals `GHDAG_REDO_MAX` + 1).

### Order templates and `context_hook`

`<template_dir>/<template>.md` is a Python `string.Template`. For a `shell` step the expanded text is the bash script, so write `$$` for each dollar sign that bash should see (`$${VAR}`, `$$(cmd)`).

| Variable | Value |
|---|---|
| `issue_number`, `workflow_name`, `handler_name` | The Issue and handler being dispatched |
| `workflow_dir` | Absolute `template_dir` |
| `ts`, `order_uuid`, `result_uuid`, `result_filename` | Timestamp of the dispatch, UUID of the step (both names hold the same value), and its result file name |
| `<id>_result_filename` | Result file name of a step listed in `depends`, without the directory |
| `<id>_result_content` | Content of that result file at enqueue; empty for steps of the same dispatch, so `ghdag validate` refuses it for an earlier step of the same handler (`STEP_RESULT_CONTENT_SAME_HANDLER`) |
| any other name | A key printed by `context_hook` |

- With `render: frozen` (the default), the template is expanded at enqueue. An undefined variable means that no step of the handler is enqueued, and the label stays, so `ghdag watch` tries again at the next poll.
- With `render: live`, the order is a command that reads the template again when the step runs and expands it with the variables fixed at enqueue. Use it only for `shell` steps; it cannot be combined with `route`. An undefined variable then fails the step.
- Earlier results of the same dispatch do not exist at enqueue. Read them from `jobs/${<id>_result_filename}` when the step runs.
- The Issue text is not in the variables. `on_trigger: {issue_context: true}` writes the title, body and comments to `issue-<number>-design.md` in the queue directory.

`context_hook` runs as the shell command `<context_hook> <issue number>` before enqueue. It runs in the working directory of the ghdag process, with `GHDAG_WORKFLOW_DIR` set to `template_dir`. It must exit `0` within 30 seconds and print one JSON object, or nothing. The variables of the table above are not expanded in `context_hook`; use `$GHDAG_WORKFLOW_DIR` and the last argument (the issue number).

- Values are converted with Python `str()`: `true` becomes `True`, and `null` becomes `None`. Print a flat object of strings, numbers and booleans (schema `context-hook-output`).
- If the hook fails, nothing is enqueued, the label stays, and `audit.jsonl` gets a `dispatcher_dispatch_failed` line. `ghdag watch` tries again at the next poll.
- Do not reuse the names in the table. The hook wins over `issue_number`, `workflow_name` and `handler_name`, and ghdag wins over the hook for the rest.

### Labels, repeated runs and `reset`

The order of `triggers` is the order of the phases. For a trigger label that ends in `-ready` or `:ready`, ghdag replaces `ready` with `running` after the enqueue. Other labels are left as they are. ghdag changes no label when a run ends, so the last step sets the final label itself.

- **No way back.** While an Issue has the `running` label of a trigger, that trigger and all earlier ones are skipped (`backward transition`). This also applies to `ghdag trigger`, with or without `--redispatch`; it uses the first trigger of the handler.
- **One run per handler and Issue.** A second dispatch is skipped (`already dispatched`).

| To do this | Use |
|---|---|
| Continue from the failed steps | `ghdag dag recover` |
| Run again from the start and keep the earlier records | `ghdag trigger <issue> --handler <name> --redispatch` |
| Forget the runs of an Issue and clear its labels | A handler with `type: reset` |

A `reset` handler has no steps. It removes the `exec.jsonl` lines of that workflow and Issue for all handlers. It also removes every label of the Issue that starts with `<label_namespace>:`. Without `label_namespace`, the prefix is the part of the reset label up to its last `:`; a reset label without `:` removes no label. Labels with that prefix are removed even if ghdag did not set them, so give other labels another prefix. List the reset trigger last, because the first rule applies to it too.

### What `ghdag validate` does not check

`ghdag validate` checks the YAML, its keys and the type of every value, engines, permission presets, dependencies and redo ranges. It also checks that every template file exists, and that a template which uses `<id>_result_filename` of an earlier step lists that step in `depends`. It also refuses a `context_hook` that uses an order template variable from the table in [Order templates and `context_hook`](#order-templates-and-context_hook) (`CONTEXT_HOOK_TEMPLATE_VARIABLE`); use `$GHDAG_WORKFLOW_DIR` instead of `${workflow_dir}`, and read the issue number from the last argument instead of `${issue_number}`. It does not check:

- the other template variables; an undefined one is found at enqueue, or at run time with `render: live`
- the `context_hook` command; if it is not on `PATH`, only a warning is logged
- whether a model is allowed by [`models.yml`](#models-file-modelsyml)

To test a workflow without using quota, replace the LLM steps with `shell` steps that print fixed text, and set `forge: local` (with `forge_root`) in `.ghdag/config.yml`.

`ghdag watch` reloads changed workflow files. If a changed file is invalid, the last valid version stays in use. `watch` takes its interval from `--interval-sec` (default `30`), not from `polling_interval`.

### Exclusive tasks

Some work, such as replacing the runner's own code, must not overlap with any other task. Mark such a task exclusive with `annotations._exclusive: "true"` on its `exec.jsonl` line, `"exclusive": true` on a `ghdag_enqueue` step, or `StepConfig(exclusive=True)` in Python. Workflow YAML has no key for it.

- The first eligible exclusive task in queue order becomes the **gate**. While a gate exists no other task is launched, and it starts when nothing else is running. Several exclusive tasks run one after another.
- The runner writes `exclusive.json` as `{"uuid": "<gate>", "state": "waiting" | "running"}`; `ghdag status` and `ghdag_status` report `blocked_by` on held-back tasks. `ghdag dag cancel <uuid>` works on a waiting gate.

### Engine output and failure classification

- For claude, cursor and codex tasks with a result path, stdout is read line by line into `events/<uuid>.jsonl`, with secrets redacted.
- For claude, token usage, session id and error come from the last reply of the run.
- A failed run whose last non-empty output line ends with `?` (or a language pack suffix) is `INTERACTIVE_PROMPT`: permanent, never retried.
- `command not found`, `No such file or directory` or `permission denied` for the engine's CLI, or exit `127`, is `ENGINE_ENVIRONMENT_ERROR`. Auth wording (`unauthorized`, `not logged in`, `invalid api key`, ...) is `AUTH`.
- `QUOTA_EXHAUSTED` pauses the engine in the quota gate until the reported reset time, or for a fixed 18000 seconds (5 hours) when none is given. For cursor `RetriableError:`, `[resource_exhausted]` is a rate limit and other codes are capacity errors; both are retryable engine errors, so they are relaunched while the retry count is below `max_retry` (see "Retry and circuit breaker"); they do not pause the engine.

### Reviewing task runs

- `ghdag status` (by Issue, handler and workflow, or `--running`) shows step states, done values and failure classes; `--json` follows the `issue-status` schema. `ghdag_status` (MCP) gives agents the same snapshot, and `ghdag audit-query` the timeline of `audit.jsonl` events.

Failure stderr is kept under the queue directory as `stderr/<uuid>/<UTC-timestamp>-r<retry>.log`, recorded as `stderr_path` in `audit.jsonl`. The file is redacted like audit records, capped at 1 MiB (the tail is kept), and never overwritten. Successful, cancelled and dependency-failed tasks leave no file.

### Audit records

`audit.jsonl` has one JSON object per line. `ghdag schema show audit-record` prints the schema. ghdag writes only the event types listed in the schema, and unknown keys are accepted. Readers should still ignore keys and event types they do not know (old files and other writers).

Every record has `event_type`, `schema_version` and `timestamp` (UTC). ghdag also adds `host`, `os_user` and `ghdag_version` when the record does not set them; a value that cannot be read is `unknown`. Records written by older versions may lack some of these fields.

| Question | Record | Fields |
|---|---|---|
| Who asked for the work? | `task_enqueued` | `requested_by`, `source`, `correlation_id`, `request_id`, `task_uuids` |
| Which tasks got a default permission? | `task_enqueued` | `default_permission_uuids` (restricted to `text_only`), `full_access_default_uuids` (full access because no permission was passed; each also logs a warning) |
| Which machine and account wrote the record? | every record | `host`, `os_user` |
| Where did the task run? | `task_node_assigned` | `node`; one record per launch, so the last one of a task is its final attempt |
| How did it end? | terminal records: `task_complete`, `task_failed`, `task_rejected`, `task_empty_result`, `task_cancelled`, `task_dep_failed`, `task_skipped_by_upstream` | `status`, `failure_class`; `stderr_path` (not on `task_skipped_by_upstream`) |
| Which files belong to the run? | the same terminal records | `order_sha256`, `result_sha256` |

- `default_permission_uuids` and `full_access_default_uuids` are left out when empty. `full_access_default_uuids` is meant to reach zero before the default is tightened.
- `requested_by` is given by the caller, and ghdag does not verify it. It is `unknown` when the caller gives none.
- `result_event_count` (an integer, 0 or more) is on terminal task lines (`task_complete`, `task_failed`, `task_rejected`, `task_empty_result`) and on `llm_call` lines for claude: the number of result events in the engine output. It is left out for other engines.
- The two hashes are full SHA-256 digests taken when the terminal record is written. After a repair turn or a redo, `order_sha256` is the hash of the original order. A hash is `unknown` when the file cannot be read; `result_sha256` is also `unknown` for `task_dep_failed` and `task_skipped_by_upstream`, whose task never ran.

### Checking the audit log

`ghdag audit-query --check-gaps` compares the audit log with the queue directory and prints a JSON array of `uuid`, `kind` and `observed_at`. The exit code is 1 when the array is not empty. It reports two kinds of gaps:

- `started_without_terminal`: the last `task_started` of a task is more than 60 seconds old, no record closed that run (a terminal record, `task_waiting`, `task_retry`, `task_redo` or `task_spawn_failed`), the task has no done marker, and it is not in `running/`, `fanout-pending/` or `quota-waiting/`.
- `done_without_terminal`: a task has a done marker older than 60 seconds but no terminal record in any audit file.

Done markers older than the oldest audit record are not reported, and neither are markers `ORPHAN_ARCHIVED` and `SKIPPED_MISSING_INPUT`, which have no record by design. A missing done marker alone is not a gap, because `ghdag cleanup` removes markers. The check does not detect records that were edited or removed by hand.

## Configuration

### Project settings (`.ghdag/`)

Project settings live in files under `.ghdag/` in the **working directory of the process** (not searched upward; a missing file means the built-in default; `ui` and `mcp` change the working directory to `--repo-root` first and then read `.ghdag/` there). `ghdag run` starts tasks in the parent of the directory that holds `exec.jsonl`, so a `ghdag` command run inside a task reads the `.ghdag/` of that directory. Paths are resolved against the working directory and `~` is expanded. Precedence: explicit CLI options and API arguments, then `.ghdag/`, then the built-in defaults.

`config.yml` keys (schema `project-config`); the other files are `models.yml`, `language.yml`, `redact.txt` and `vcs.yml` (formats below):

| Key | Type | Default | Meaning |
|---|---|---|---|
| `engine_modules`, `call_observers` | list | `[]` | Modules that call `register_engine` (each imported once per process); `module:callable` entries called for every route entry `ghdag.llm.call` tries |
| `task_env_deny` | list of strings | `[]` | `fnmatch` patterns of variables not passed to tasks ([Task environment](#task-environment)) |
| `etag_cache` | path | in-memory only | **Directory** of the persistent GitHub ETag cache; a file there is replaced by a directory |
| `audit_path` | path | `jobs/audit.jsonl` (Web UI, `audit-query`); none for `ghdag llm` | Audit log read or written by the Web UI, `audit-query`, `llm`, git sinks and `md_write` |
| `models`, `language`, `redact`, `vcs` | path | `.ghdag/models.yml`, `language.yml`, `redact.txt`, `vcs.yml` | Keep that file elsewhere |
| `forge`, `forge_root` | string, path | `github`, none | Issue backend `github` or `local` and the data directory of `LocalForge` |
| `repositories` | list of `owner/repo` | `[]` | GitHub repositories, the first is the default |

```yaml
# .ghdag/config.yml
engine_modules: [my_engines]
task_env_deny: ["AWS_*", "*_SECRET"]
```

Invalid settings raise `ConfigError` (exit code 3); the codes are in the [Error Reference](#error-reference).

### Environment variables

| Variable | Default | Read by | Meaning |
|---|---|---|---|
| `GITHUB_TOKEN`, `GH_TOKEN` | none | `config.env.github_token` | GitHub token (`GH_TOKEN` is the fallback); required by the GitHub forge |
| `CODEX_HOME` | `~/.codex` | `config.env.codex_home` | Directory of the codex configuration |
| `GHDAG_QUOTA_VIEW`, `GHDAG_TASK_RECORDS` | none | `config.env.ghdag_quota_view`, `config.env.ghdag_task_records` | Set by the runner for the task; not a user setting |

### Task environment

The runner drops the variables that match `task_env_deny` (`GHDAG_*` included) unless a step lists them in `env_passthrough`; the count is recorded on `task_started`. It always adds:

| Variable | Set for | Value |
|---|---|---|
| `GHDAG_TASK_UUID`, `GHDAG_RESULT_PATH` | Every task | The task UUID (`ghdag.dag.ENV_TASK_UUID`); the task's `result_path` or `""` |
| `GHDAG_PREVIOUS_ATTEMPT`, `GHDAG_WORKFLOW_DIR` | Tasks relaunched after an interrupted run; workflow-handler tasks | `interrupted`; absolute `template_dir` of the workflow (also `${workflow_dir}` in templates) |
| `GHDAG_QUOTA_VIEW`, `GHDAG_TASK_RECORDS` | Tasks sent to an [execution node](#execution-nodes); tasks run on the runner machine | Path of the quota snapshot passed to the node; path of the task's metrics records file |
| `GHDAG_REDO_MAX` | Every task of a step that has `redo`, the first run included | The `max` of its `redo` definition (number of reruns allowed) |
| `GHDAG_REDO_ATTEMPT`, `GHDAG_REDO_REASON_PATH`, `GHDAG_REDO_PREVIOUS_RESULT` | Tasks of a step rerun by `redo` | Attempt number; paths of the rejection reason and of the previous result (when present) |

Secrets are redacted in `audit.jsonl`, `events/<uuid>.jsonl`, stderr artifacts, and the result files and final-text files ghdag writes from task output. Result files a task writes itself are kept as they are. Patterns in `.ghdag/redact.txt` (`name<TAB>regex` or a regex per line; `#` comments) **replace** the built-in ones; matches become `[REDACTED:<name>]`.

### Workflow YAML

Workflow definitions live at `<dir>/<folder>/workflow.yml` (schema `workflow-config`); a `*.yml` file directly under `<dir>` raises `WORKFLOW_FILE_MISPLACED`. `template_dir` defaults to the folder of `workflow.yml`. `ghdag validate` (via `collect_workflows`) reports invalid files and skips them, `load_workflows` raises `ValidationError` on the first invalid file, and `watch` logs a warning and continues.

| Object | Key | Type | Required | Default | Meaning |
|---|---|---|---|---|---|
| workflow | `name`, `triggers`, `handlers` | string, list, map | yes | | Workflow name; label -> handler pairs (earlier wins); handler definitions by name (a handler entry must be a mapping, an empty one is refused) |
| | `polling_interval`, `template_dir` | int, string | no | `30`, folder of `workflow.yml` | Seconds between polls (an integer `>= 0`; booleans, strings and negative numbers are refused) (`ghdag watch` does not use it and takes `--interval-sec`, see [What `ghdag validate` does not check](#what-ghdag-validate-does-not-check)); order template directory |
| | `label_namespace`, `reset_label`, `transitions` | string, string, map of lists | no | none | Label prefix; label reachable from any state; allowed label transitions |
| | `nonterminal_closed` | map | no | none | What to do with closed Issues that have no terminal label |
| `nonterminal_closed` | `action`, `terminal_labels`, `trigger` | string, list, string | `trigger` only with `action: trigger` | none | `reopen` or `trigger`; closed Issues with any of these labels are ignored; trigger label to fire |
| trigger | `label`, `handler` | string | yes | | Issue label to match; key in `handlers` |
| handler | `steps`, `on_trigger`, `type` | list, map, string | `steps` | none | Steps to enqueue; `issue_context: true` writes the Issue body and comments to `issue-<number>-design.md` in the queue directory; special handler type (for example `reset`, see [Labels, repeated runs and `reset`](#labels-repeated-runs-and-reset)) |
| | `context_hook` | string | no | none | Shell command run before enqueue; stdout is a JSON object (schema `context-hook-output`) merged into template variables ([rules](#order-templates-and-context_hook)). A non-zero exit raises `ContextHookError` |
| step | `template`, `model` | string | `model` except `shell` | none | Template name without `.md` (the file must exist); model ID |
| | `id`, `env_passthrough` | string, list | no | none, `[]` | Step ID, used by `depends`, `resume_from` and `redo.from`; host variables exempt from `task_env_deny` |
| | `engine`, `route` | string, list | no | `claude`, none | Engine name; ordered `engine` / `model` candidates when quota blocks the preferred engine |
| | `depends`, `resume_from` | list, string | no | `[]`, none | IDs of the steps this one waits for; step whose engine session to resume (same engine) |
| | `resume_from_task`, `resume_required` | string, bool | no | none, `false` | UUID of a completed task from another dispatch whose session is continued; fail instead of starting fresh when the resume cannot be resolved |
| | `permission`, `render` | string | no | `text_only` at enqueue, `frozen` | Permission preset name; `render: frozen` expands the template at enqueue, `live` when the task runs |
| | `node_label`, `node_group` | string | no | none | Run on an [execution node](#execution-nodes) with this label; keep steps with the same name on one node (`${...}` is expanded) |
| | `redo` | map | no | none | Check step ([Redo range](#redo-range)): `from` (ancestor step where the rerun range starts), `max` (`>= 1` reruns after `status: rejected`) |

Templates use `${name}` variables; see [Order templates and `context_hook`](#order-templates-and-context_hook) for all of them. `${result_filename}` is the step's own result file name, and `${<id>_result_filename}` is that of a step listed in `depends`; read the upstream result from `jobs/${<id>_result_filename}` at run time. An undefined variable raises `TemplateVariableError`. Validation errors carry the codes in [Error codes](#error-codes).

### exec.jsonl task fields

One JSON object per line (schema `exec-record`); for a repeated UUID the last line wins.

| Field | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `uuid`, `command`, `depends`, `retry` | string, string, list, int | `uuid`, `command` | `[]`, `0` for the last two | Task ID; shell command; upstream task UUIDs; retry depth |
| `annotations` | map of strings | no | `{}` | `timeout_sec`, `step_name`, `env_passthrough`, `_exclusive` (`"true"`), `_source` (`"mcp"`), ... |
| `result_path`, `idempotency_key`, `engine`, `model` | string | no | none | Result file; de-duplication key across enqueues; engine name (selects the output adapter and quota bucket); model ID |
| `cwd` | string | no | none | Absolute task working directory (Python API; relative raises `STEP_CWD_INVALID`) |
| `result_finalize` | string | no | `preserve_nonempty` | `preserve_nonempty` or `stdout_only` |

The schema `exec-record` does not list `result_finalize`, but the runner reads it.

### Models file (`models.yml`)

Decides which models each engine accepts; a model outside the list is rejected before launch (`MODEL_NOT_ALLOWED`). Read from an explicit path argument, else `.ghdag/models.yml` (or the `models` key), else unrestricted; invalid files raise `ConfigLoadError` (`LLM_MODELS_*`). `ghdag llm --list-models` lists the effective allow-list. The bundled schema `models-file` describes the document.

### VCS sink config (`vcs.yml`)

Read by `get_sink(name)` from `.ghdag/vcs.yml` (or the `vcs` key); each `sinks.<name>` mapping becomes the arguments of one `GitSink`, and git sinks are on when the file exists. Invalid files raise `ConfigError` (`VCS_CONFIG_*`). The bundled schema `vcs-config` describes the document. The audit log path comes from `audit_path` in `.ghdag/config.yml`; a top-level `audit_path` in `vcs.yml` raises `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`).

### Language pack (`language.yml`)

State labels, Web UI strings and question suffixes come from `.ghdag/language.yml` (or the `language` key), which **replaces** the bundled English pack; CLI, log and exception messages are not part of it. Invalid files raise `GhdagError` (`LANGUAGE_PACK_*`). The bundled schema `language-pack` describes the document.


### Schemas

`ghdag schema list` prints the bundled schema names and `ghdag schema show <name>` prints one.

| Name | Describes |
|---|---|
| `workflow-config` | A workflow YAML document |
| `exec-record` | One `exec.jsonl` task line |
| `done-marker` | The body of `done/<uuid>` |
| `reply-block` | The reply block at the end of an engine result |
| `audit-record` | One `audit.jsonl` line |
| `issue-status` | The output of `ghdag status --issue ... --json` |
| `context-hook-output` | The stdout of a handler `context_hook` |
| `project-config` | `.ghdag/config.yml` |
| `models-file` | `.ghdag/models.yml` |
| `vcs-config` | `.ghdag/vcs.yml` |
| `nodes-file` | The `ghdag run --nodes` file |
| `language-pack` | `.ghdag/language.yml` |
| `quota-gate` | `quota-gate.json` |

## CLI Reference

Global options: `--verbose` / `-v` (DEBUG logging) and `--quiet` / `-q` (WARNING and above). Every leaf command accepts `--json`, and a `GhdagError` is `{"error": {"code", "message", "hint", "exit_code"}}` on stdout; without it errors go to stderr as `error[<CODE>]: <message>` plus a `hint:` line. On success, with `--json` every leaf command prints one JSON object or array on stdout, except the long-running `ghdag run`, `ghdag watch`, `ghdag ui` and `ghdag mcp` (stdio JSON-RPC), which print no result on stdout. `ghdag cleanup` prints the `CleanupResult` fields plus `dry_run` (detections still go to stderr), `ghdag dag cancel` prints `{"uuid", "cancel_requested"}`, `ghdag llm --list-engines` / `--list-models` print `{"engines"}` / `{"engine", "models"}`, and `ghdag audit-query --correlation-id` prints an array of events. Exit codes are in [CLI exit codes](#cli-exit-codes); module entry points print `error[<CODE>]:` and a `hint:` line, `state_machine` also uses `TRANSITION_REFUSED` and `WORKFLOW_TRANSITIONS_MISSING`, and `render` exits with the bash exit code.

### Commands

| Command | Description |
|---|---|
| `ghdag run` | Execute `exec.jsonl` with `DagEngine` (long-running); each `--hooks` module supplies `HOOKS_CLASS` or its first public class with `on_task_success`, and several are chained in order |
| `ghdag watch` | Poll Issues and enqueue the handlers their labels trigger; after a rate limit it skips polls until the reset time and never sleeps |
| `ghdag trigger` | Enqueue one handler for one Issue (one-shot) |
| `ghdag status` | Show the step states of an Issue run and / or the running tasks |
| `ghdag validate` | Validate every workflow YAML file in a directory |
| `ghdag llm` | One-shot engine call without a workflow |
| `ghdag mcp` | Run the stdio MCP server |
| `ghdag ui` | Serve the Web UI dashboard (HTTP + SSE); `.ghdag/` comes from the working directory and an invalid `language.yml` fails start-up |
| `ghdag cleanup` | Archive completed and orphaned queue tasks |
| `ghdag audit-query` | Query `audit.jsonl` by correlation ID, detect correlation-ID bursts, or report tasks with missing audit records (`--check-gaps`) |
| `ghdag metrics` | Summarize metrics.jsonl under a state directory |
| `ghdag version` | Print the installed version |
| `ghdag dag recover` | Reset the failed and pending steps of a handler run so they run again; results move to `<result>.prev-<timestamp>` unless `--keep-results` |
| `ghdag dag cancel` | Request cancellation of a running task (only running ones; the runner stops the process group) |
| `ghdag quota report` | Report an engine as `available` or `paused` |
| `ghdag quota clear` | Clear the quota state of an engine |
| `ghdag quota drain` | Stop new launches for an engine |
| `ghdag quota resume` | Take an engine out of drain mode |
| `ghdag quota status` | Print a per-engine quota / drain / queue snapshot as JSON |
| `ghdag quota probe` | Probe engine quota usage via a minimal LLM call and record windows in the quota gate |
| `ghdag node drain` | Exclude a node from new task launches |
| `ghdag node resume` | Allow a drained node to receive tasks again |
| `ghdag node status` | Show drained and unreachable nodes |
| `ghdag schema list` | List the bundled JSON Schema names |
| `ghdag schema show` | Print one bundled JSON Schema |
| `ghdag tools list` | List the tool definitions found in a directory |


### Arguments and defaults

| Command | Arguments (defaults) |
|---|---|
| `run` | `exec_jsonl`; `--interval-sec SEC` (`1.0`; `>= 0.01`); `--task-timeout SEC` (no limit; `>= 0.01`); `--max-concurrency N` (unlimited; `>= 1`); `--quota-state-path PATH` (`<exec.jsonl parent>/quota-gate.json`); `--hooks MODULE` (repeatable; `AuditHooks` when omitted); `--nodes PATH` (YAML file of [execution nodes](#execution-nodes); none by default); `--no-recorder` (do not install the built-in audit / metrics recorder that is used when `--hooks` is omitted) |
| `watch` | `workflows_dir`; `--interval-sec SEC` (`30`; `>= 0.01`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--once`; `--pause-file PATH` (disabled); `--pipeline-state-dir PATH` (`<exec.jsonl parent's parent>/.pipeline-state`) |
| `trigger` | `issue_number`; `--handler NAME` (required); `--workflows-dir PATH` (`workflows`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--workflow NAME` (auto-detected when the directory has one workflow); `--redispatch` (new run with the next handler generation, for when `dag recover` is not possible); `--reason TEXT` (written to `audit.jsonl`); `--pipeline-state-dir PATH` (as `watch`) |
| `status` | `--issue N` and / or `--running` (at least one); `--handler NAME` and `--workflow NAME` (both required with `--issue`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--pipeline-state-dir PATH` (derived as for `watch`); `--done-dir PATH` / `--running-dir PATH` (`<exec.jsonl parent>/done` / `running`); `--audit-path PATH` (optional; adds `started_at` / `elapsed_sec` to completed steps) |
| `validate` | `workflows_dir` |
| `llm` | `[prompt]` (stdin when omitted); `--engine` / `-e` (`claude`); `--model` / `-m` (engine default); `--timeout-sec SEC` (no limit; integer `>= 1`); `--permission {text_only,json_only,web_research,dangerous_full_access,readonly_observe}`; `--stdin` (also pipe stdin to the engine); `--list-engines`; `--list-models`; `--audit-path PATH` (`audit_path` in `.ghdag/config.yml`; no audit when unset); `--correlation-id ID`; `--request-id ID` |
| `mcp` | `--repo-root PATH` (`.`); `--exec-jsonl PATH` (`jobs/exec.jsonl` under the repo root); `--pipeline-state-dir PATH` (derived as for `watch`); `--read-path PATH` (repeatable; repo-relative allowlist for `ghdag_read`) |
| `ui` | `--repo-root PATH` (`.`); `--host HOST` (`127.0.0.1`); `--port PORT` (`8080`); `--interval-sec SEC` (SSE poll, `3.0`; `>= 0.01`); `--max-visible N` (`30`; integer `>= 1`) |
| `cleanup` | `repo_root`; `--dry-run`; `--cutoff-days N` (`1`; integer `>= 0`); `--orphan-days N` (`7`; integer `>= 0`); `--auto-repair` (fix orphan and dead entries; detect-only by default) |
| `audit-query` | exactly one of the exclusive modes `--correlation-id ID`, `--burst-detect` and `--check-gaps`; `--since ISO8601` (`--correlation-id` and `--check-gaps`); `--state-dir DIR` (`--check-gaps` only; the queue directory with `done/`, `running/`, `fanout-pending/` and `quota-waiting/`; default: the parent directory of the audit file); `--audit-path PATH` (`audit_path` in `.ghdag/config.yml`, else `jobs/audit.jsonl`); `--window-sec SEC` (`600`; `>= 0.01`) and `--threshold N` (`10`; integer `>= 1`) (both `--burst-detect` only) |
| `metrics` | `STATE_DIR`; `--since DATE`; `--until DATE`; `--group-by {correlation,engine,model,day}` (`correlation`); `--json` |
| `version`, `schema list` | none |
| `dag recover` | `--issue N` (required); `--handler NAME` (required); `--from STEP` (only this step and its downstream steps); `--dry-run`; `--keep-results`; `--workflows-dir PATH` (`workflows`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--workflow NAME` (auto-detected); `--pipeline-state-dir PATH` (derived as for `watch`) |
| `dag cancel` | `uuid`; `--state-dir DIR` (`jobs`) |
| `quota report` | `engine`; `--status {available,paused}` (required); `--observed-at ISO8601` (required, with timezone); `--resume-at ISO8601`; `--reason TEXT`; `--state-dir DIR` (`jobs`; contains `quota-gate.json`) |
| `quota clear` | `engine`; `--observed-at ISO8601` (required); `--state-dir DIR` (as above) |
| `quota drain`, `quota resume` | `engine`; `--reason TEXT` (`drain` only); `--state-dir DIR` (as above) |
| `quota status` | `--state-dir DIR` (as above); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--done-dir PATH` (`<exec.jsonl parent>/done`) |
| `quota probe` | `engine`; `--model MODEL` (probe-specific default); `--timeout SEC` (`120`; integer `>= 1`); `--state-dir DIR` (as above) |
| `node drain` | `name`; `--nodes PATH` (required; the name must be defined there); `--reason TEXT`; `--state-dir DIR` (`jobs`; contains `node-drain.json`) |
| `node resume` | `name`; `--state-dir DIR` (as above) |
| `node status` | `--state-dir DIR` (as above) |
| `schema show` | `name` (logical name without `.schema.json`) |
| `tools list` | `--path PATH` (required) |

### Module entry points

| Command | Purpose |
|---|---|
| `python -m ghdag.github_cli <command> ...` | `gh`-style client over `get_forge()`: `issue {view,edit,comment,close,create}`, `pr {list,view,edit,diff,create,merge,checks,ready}`, `run {view,rerun}`, `repo view`, `api`. Command names are checked before the forge is built. `issue create`, `issue edit` and `pr create` accept `--body-file` |
| `python -m ghdag.workflow.state_machine transition --workflow YAML ISSUE TARGET_LABEL` | Check a label transition against the workflow's `transitions` / `reset_label` and apply it | 
| `python -m ghdag.workflow.render TEMPLATE [key=value ...]` | Expand a `render: live` template at run time and run it with `bash -o pipefail`. |


## Public API

Supported import paths are `ghdag` and the one-segment packages `ghdag.<package>` listed below; `ghdag.__version__` is `"unknown"` when the distribution is not installed. Deeper paths (`ghdag.<package>.<module>`) and names starting with `_` are private and may change in any release.

### Package `__all__`

| Package | Public symbols |
|---|---|
| `ghdag` | `EnginePausedError`, `GhdagError` |
| `ghdag.cli` | `main` |
| `ghdag.config` | `LanguagePack`, `STATE_IDS`, `UI_KEYS`, `get_language_pack`, `ghdag_task_records`, `load_language_pack`, `load_project_config`, `resolve_runtime_paths`, `resolve_settings` |
| `ghdag.dag` | `AuditHooks`, `DONE_FANOUT_CHILD_FAILED`, `DONE_ORPHANED_ON_RESTART`, `DONE_REJECTED_FINAL`, `DONE_RESUME_FAILED`, `DONE_RESUME_UNAVAILABLE_PREFIX`, `DONE_SUCCESS`, `DagConfig`, `DagEngine`, `DagHooks`, `ENV_ATTEMPT`, `ENV_MAX`, `ENV_PREVIOUS_RESULT`, `ENV_REASON_PATH`, `ENV_TASK_UUID`, `FanOutSpec`, `NodeState`, `PIPELINE_REPLY_BLOCK_FAILED`, `PIPELINE_WAIT_QUOTA`, `PIPELINE_WAIT_SLOT`, `REPLY_BLOCK_INFO`, `ReplyBlockError`, `Task`, `WaitQuotaSignal`, `audit_node_drain_resumed`, `audit_node_drain_started`, `execute_recover`, `load_nodes`, `parse_fanout_spec`, `pick_node`, `pipeline_status_from_reply_block`, `plan_recover`, `request_cancel`, `running_uuids_from_queue_dir`, `split_reply_block` |
| `ghdag.files` | `md_read`, `md_write` |
| `ghdag.forge` | `ForgePort`, `GitHubApiError`, `GitHubClient`, `LocalForge`, `get_forge`, `get_forges` |
| `ghdag.io` | `DuplicateTaskError`, `QUEUE_FILE_RE`, `RateLimitSnapshot`, `append_exec_records`, `append_jsonl`, `atomic_write_bytes`, `atomic_write_json`, `atomic_write_text`, `check_idempotency`, `extract_uuid`, `file_lock`, `interpret_done`, `is_done`, `mark_done`, `parse_idempotency_key`, `read_audit_records`, `read_done_content`, `read_jsonl`, `read_latest_rate_limit`, `write_rate_limit_audit` |
| `ghdag.llm` | `CallObservation`, `DANGEROUS_FULL_ACCESS`, `ENGINE_DEFAULTS`, `ENGINE_SPECS`, `EngineCapabilityError`, `EngineError`, `EngineErrorKind`, `EngineModelError`, `EngineOutputAdapter`, `EngineOutputAdapterBase`, `EngineSpec`, `InputMode`, `LLMResult`, `PERMISSIONS`, `Permission`, `PromptFlag`, `SessionRecord`, `TEXT_ONLY`, `call`, `classify_common_failure`, `container_prefix`, `list_engines`, `load_engine_models`, `looks_like_question`, `reconstruct_assistant_turns`, `register_engine`, `supports_capability`, `validate_engine_model` |
| `ghdag.mcp` | `McpServer` |
| `ghdag.metrics` | `FailureClass`, `MetricsRecorder`, `QuotaWindow`, `TaskMetrics`, `TokenUsage`, `read_metrics_records` |
| `ghdag.pipeline` | `AuditContext`, `InlineOrderBuilder`, `OrderBuilder`, `TaskOutcome`, `TaskQueue`, `TaskResult`, `TemplateVariableError`, `build_permission_flags`, `get_command_adapter`, `read_result`, `render_exec_command`, `wait_result` |
| `ghdag.quota` | `AdmissionDecision`, `AdmissionStatus`, `EngineQuotaState`, `EngineUsage`, `QuotaGate`, `QuotaReportLine`, `QuotaSnapshot`, `apply_task_reports`, `build_task_view`, `read_quota_reports`, `task_quota` |
| `ghdag.schemas` | `SCHEMA_NAMES`, `load_schema` |
| `ghdag.status` | `CoreStepStatus`, `EXCLUSIVE_STATE_FILE`, `IssueStepStatus`, `StepStatus`, `compute_step_status`, `issue_status`, `issue_statuses`, `read_exclusive_gate`, `read_step_records`, `running_tasks`, `to_recover_status` |
| `ghdag.tool` | `ToolDef` |
| `ghdag.vcs` | `CommitResult`, `ConflictError`, `GitCommandError`, `LocalGitSink`, `NullSink`, `OwnershipError`, `get_sink`, `git_enabled` |
| `ghdag.workflow` | `HandlerConfig`, `StepConfig`, `TriggerConfig`, `TriggerResult`, `TriggerStatus`, `WorkflowConfig`, `WorkflowDispatcher`, `collect_workflows`, `load_workflow_file`, `load_workflows`, `transition`, `trigger` |

### Key signatures

Intake:

| Callable | Signature |
|---|---|
| `ghdag.workflow.load_workflows` | `(directory) -> list[WorkflowConfig]` |
| `ghdag.workflow.WorkflowDispatcher` | `(workflows, github_client, task_queue, queue_dir="queue", pause_file=None, workflows_dir=None)`; `github_client` is `ForgePort \| list[ForgePort]` |
| `ghdag.workflow.trigger` | `(issue_number, handler, *, workflows_dir, exec_jsonl_path, workflow=None, state_dir=None, redispatch=False, reason=None, forge=None) -> TriggerResult`; dispatches one handler once, like `ghdag trigger`; never prints or exits |
| `ghdag.pipeline.TaskQueue` | `(state_dir, exec_jsonl_path, *, queue_dir="queue", order_builder=None, order_builders=None, timezone=None)`; also `TaskQueue.from_repo_root(repo_root, **kwargs)` |
| `TaskQueue.enqueue` | `(steps, base_context, *, idempotency_key=None, audit_context, metadata=None, order_builder=None) -> list[str]`; the task UUIDs |
| `TaskQueue.enqueue_records` | `(records, audit_context=None) -> None`; appends pre-built exec records |
| `TaskQueue.write_order` | `(ts, order_uuid, content, queue_dir, engine="claude", order_footer_fn=None) -> str` |
| `TaskQueue.set_order_builders` | `(mapping) -> None`; sets the per-workflow builders |
| `ghdag.forge.get_forge` | `(repo=None) -> ForgePort` |
| `ghdag.forge.GitHubClient` | `(token=None, repo=None, etag_cache_path=None, rate_limit_max_wait_sec=None, api_base=None, sleep=None)`; GraphQL is `<api_base>/graphql` |
| `ghdag.forge.LocalForge` | `(root, *, repo="local/forge", checks_command=None)` |

Execution and inspection:

| Callable | Signature |
|---|---|
| `ghdag.dag.DagEngine` | `(config: DagConfig, hooks: DagHooks \| None = None)`; `.run()` blocks until shutdown |
| `ghdag.pipeline.wait_result` | `(exec_done_dir, jobs_dir, uuid, *, timeout) -> TaskResult`; raises `TaskResultTimeoutError` after `timeout` seconds |
| `ghdag.pipeline.read_result` | `(exec_done_dir, jobs_dir, uuid) -> TaskResult \| None`; `None` while there is no done marker |
| `ghdag.dag.split_reply_block` | `(text) -> tuple[str, ReplyBlock \| None]`; text without its last reply block, and that block; an invalid block, or an open last `ghdag` fence, raises `ReplyBlockError` |
| `ghdag.dag.pipeline_status_from_reply_block` | `(block: ReplyBlock) -> str \| None`; maps a reply status to a pipeline status |
| `ghdag.dag.plan_recover` | `(*, state_dir, exec_jsonl_path, workflow_name, handler_name, issue_number, queue_dir, done_dir, from_step=None, running_uuids=None) -> RecoverPlan` |
| `ghdag.dag.execute_recover` | `(plan, *, queue_dir, done_dir, dry_run=False, running_uuids=None, keep_results=False, now=None) -> RecoverResult` |
| `ghdag.dag.request_cancel` | `(queue_dir, uuid, *, require_running=False) -> Path`; writes `cancel/<uuid>`; with `require_running=True` raises `TASK_NOT_RUNNING` like `ghdag dag cancel` |
| `ghdag.status.issue_status` | `(issue_number, *, handler=None, workflow=None, exec_jsonl_path, state_dir, done_dir, running_uuids=None, audit_path=None, running_dir=None) -> IssueStatus` |
| `ghdag.status.issue_statuses` | `(*, workflow, exec_jsonl_path, state_dir, done_dir, running_uuids=None, audit_path=None, running_dir=None) -> dict[tuple[str, int], IssueStatus]`; keys are `(handler, issue_number)` |
| `ghdag.status.running_tasks` | `(running_dir) -> list[RunningTask]` |
| `ghdag.status.read_exclusive_gate` | `(queue_dir) -> tuple[str, str] \| None`; `(uuid, state)` of the exclusive gate |
| `ghdag.status.compute_step_status` | `(uuid, done_dir, *, depends=None, running_uuids=None, deferred_uuids=None) -> CoreStepStatus` |
| `ghdag.status.read_step_records` | `(*, state_dir, exec_jsonl_path, workflow_name, handler_name, issue_number, done_dir, running_uuids=None) -> tuple[int, str, list]` |
| `ghdag.status.to_recover_status` | `(core_status) -> str` |
| `ghdag.quota.QuotaGate` | `(state_path, audit_path=None, pause_ttl_seconds=3600, limits=None)`; methods `admit`, `begin_run`, `clear`, `drain`, `finish_run`, `increment_auth_strike`, `modify`, `observe`, `read_state`, `refresh`, `report`, `reset_auth_strike`, `resume`, `snapshot` |
| `ghdag.quota.read_quota_reports` | `(path) -> list[QuotaReportLine]`; unreadable lines are skipped and logged as one warning per file (path, count, first reason); an unfinished last line is logged at debug |
| `ghdag.io.read_audit_records` | `(audit_path, *, event_type=None) -> list[dict]`; chronological across rotated files; unreadable lines are skipped and logged as one warning per file (path, count, first reason); an unfinished last line is logged at debug |
| `ghdag.io.read_latest_rate_limit` | `(audit_path) -> RateLimitSnapshot \| None`. Newest valid `github_rate_limit` row, read from the end of the current file and then the rotated files; broken lines are skipped; `None` when there is none. |
| `ghdag.metrics.read_metrics_records` | `(path) -> list[TaskMetrics]` |
| `ghdag.mcp.McpServer` | `(tools, *, name="ghdag", version=<package version>, instructions=None)`; `tools` has `list_tools()` and `call_tool(name, arguments)` |

Engines:

| Callable | Signature |
|---|---|
| `ghdag.llm.call` | `(prompt, *, route, timeout=None, stdin_text=None, cwd=None, permission=TEXT_ONLY, resume_session_id=None, isolation=None, permission_overrides=None, quota_gate=None, additional_tags=None) -> LLMResult`; `route` is an ordered list of `(engine, model)` pairs, `model=None` selects the default |
| `ghdag.llm.validate_engine_model` | `(engine, model, *, models=None) -> str`; the resolved model, or `EngineModelError` |
| `ghdag.llm.supports_capability` | `(engine, capability) -> bool` |
| `ghdag.llm.container_prefix` | `(permission, *, workdir='"$PWD"') -> list[str]` |

Files and git:

| Callable | Signature |
|---|---|
| `ghdag.files.md_read` | `(path, *, repo_root=None) -> MdFile` |
| `ghdag.files.md_write` | `(path, content, *, repo_root=None, source=None, correlation_id=None) -> WriteResult` |
| `ghdag.vcs.get_sink` | `(name) -> GitSink \| NullSink` |
| `ghdag.vcs.git_enabled` | `() -> bool` |
| `ghdag.vcs.LocalGitSink.create` | `(tmp_dir, *, owner, allow_prefixes, branch="main", push="immediate", audit_path=None) -> GitSink` |
| `GitSink.commit` | `(paths, message, *, trailers=None) -> CommitResult`; `GitSink.flush() -> CommitResult`; `NullSink` has both and always returns `skipped=True` |

<a id="engines"></a><a id="permissions"></a>
### Engines and permissions

`ENGINE_SPECS` is the single source of engine command lines; `list_engines()` returns its names.

| Engine | CLI | Default model |
|---|---|---|
| `claude` | `claude` | `claude-sonnet-4-6` |
| `codex` | `codex exec -` | `gpt-5.6-terra` |
| `cursor` | `cursor-agent` | `auto` |
| `shell` | `bash -o pipefail` | none (pass any model name; runs the order file as a script, no LLM call) |

claude, codex and cursor receive the prompt on stdin; `shell` gets the order path on argv. Any non-empty model ID is passed to the engine CLI, and an unknown model reported by the CLI is classified `REJECTED` (not retried). To restrict models, add [`models.yml`](#models-file-modelsyml). The engine CLI must be on `PATH` (a missing binary is `ENGINE_ENVIRONMENT_ERROR`).

Background commands are turned off for claude: `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` (from `EngineSpec.launch_env`) is set in `call`, local tasks, tasks on nodes and the container sandbox. The engine value overrides a value from the parent environment, also after `task_env_deny` and `env_passthrough`. To opt out, register a replaced spec from an `engine_modules` module: `register_engine(replace(ENGINE_SPECS["claude"], launch_env=()))`.

`Permission` (a frozen dataclass) says what an engine may do: `permission_mode="default"`, `output_format="text"` (or `"json"`), `allowed_tools=()`, `disallowed_tools=()`, `stream=False`, `sandbox="off"` (or `"readonly"` / `"container"`), `resume=False`, `web_search=False`, and the container fields `container_image=""`, `container_readonly=False`, `container_mounts=()`, `container_env=()`, `docker_bin="docker"`. `sandbox` accepts only `"off"`, `"readonly"` and `"container"`; `output_format` only `"text"` and `"json"` (use `stream=True` to stream); `permission_mode` only `"default"`, `"acceptEdits"`, `"auto"`, `"bypassPermissions"`, `"dontAsk"`, `"manual"` and `"plan"`. Any other value, including a non-string, raises `ConfigError` (`PERMISSION_INVALID`) when the `Permission` is built or derived with `dataclasses.replace`. Workflow YAML names a preset in `permission`; steps without one get `text_only`. Python code that builds `StepConfig` may pass a `Permission` instead of a name.

| Preset (`PERMISSIONS`) | Settings |
|---|---|
| `text_only` | Text output; `disallowed_tools=("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch")` |
| `json_only` | As `text_only`, with `output_format="json"` |
| `web_research` | `web_search=True`; `disallowed_tools=("Bash", "Edit", "Write", "NotebookEdit")` |
| `dangerous_full_access` | `permission_mode="bypassPermissions"` |
| `readonly_observe` | `sandbox="readonly"` (claude: `--permission-mode plan`; cursor: `--sandbox enabled`); `disallowed_tools=("Edit", "NotebookEdit")` |

`supports_capability(engine, capability)` reports what an engine honours; `call` raises `EngineCapabilityError` (`ENGINE_CAPABILITY_UNSUPPORTED`) for a non-default field the engine cannot honour. `web_search=True` gives claude its Web tools, codex `--search` and cursor its built-in Web tools.

`sandbox="container"` wraps the claude / cursor / codex CLI in the `docker run` prefix from `container_prefix`; only the worktree (`"$PWD"` at `/work`), `container_mounts` and the variables named in `container_env` reach the container (`container_readonly` adds `--read-only`; a `docker_bin` path is prepended to `PATH`). An empty `container_image` or a `NAME=value` entry in `container_env` raises `ConfigError` (`PERMISSION_INVALID`); `call`, `build_llm_cmd` and the `shell` engine reject the container sandbox (`SANDBOX_CONTAINER_UNSUPPORTED`). No preset uses it; derive one with `dataclasses.replace`.

`register_engine(spec)` adds an `EngineSpec` to `ENGINE_SPECS` (name `^[a-z][a-z0-9_-]*$`; duplicates raise `ConfigError`). An `output_adapter` class that lacks a method of `EngineOutputAdapter` raises `ConfigError` `ENGINE_SPEC_INVALID` and the engine is not registered. Call it from a module listed under `engine_modules` in [`.ghdag/config.yml`](#project-settings-ghdag); ghdag imports each module once per process, with the working directory on `sys.path`.

`validate_engine_model` checks an engine / model pair without launching anything, the same check `ghdag llm` uses:

```python
from ghdag.llm import validate_engine_model

model = validate_engine_model("claude", None)
assert model
```

`call(prompt, route=[("claude", None)])` runs the prompt and returns an `LLMResult`. From the shell:

```bash
ghdag llm --engine claude --permission text_only "Summarize this repo in one line."
```

### Result types

`TaskResult` is the frozen dataclass returned by `wait_result` and `read_result`; `jobs_dir` is the queue directory.

| Field | Type | Meaning |
|---|---|---|
| `outcome` | `TaskOutcome` | Coarse outcome (values below); a plain string is converted, an unknown one raises `ConfigError` (`TASK_OUTCOME_INVALID`) |
| `done` | `str` | First line of the done marker |
| `body` | `str` | Result text without the reply block, stripped; empty without a result file |
| `final_body` | `str` | Result text from the task's final-result file when a successful task has one; otherwise `body` |
| `reply` | `ReplyBlock \| None` | Parsed reply block (`status`, `reason`, `code`, `engines`, `after`, `children`, `problems`, `skip_downstream`); `None` when absent or invalid |
| `output_tail` | `str` | For a task that did not succeed, the last 2000 characters of `body`, or of the newest stderr log; otherwise empty |
| `stderr_path` | `str \| None` | Newest stderr log of a task that did not succeed |
| `resumed` | `bool` | Whether a successful task resumed an engine session (default `False`) |

`TaskOutcome` is a `StrEnum`:

| Value | Meaning |
|---|---|
| `success`, `rejected`, `empty_result` | Succeeded; rejected; empty result |
| `engine_error`, `failed_exit` | The engine failed; non-zero exit code |
| `other` | Any other [done marker](#done-markers), such as `TIMEOUT` or `PIPELINE_FAILED:<reason>` |

`StepStatus.status` is an `IssueStepStatus` and `compute_step_status` returns a `CoreStepStatus`; both are `StrEnum`s that equal their strings. A plain string given to `StepStatus` is converted; an unknown one raises `ConfigError` (`STEP_STATUS_INVALID`).

| Type | Values |
|---|---|
| `IssueStepStatus` (`StepStatus.status`) | `success`, `failed`, `pending`, `running`, `skipped`, `cancelled`, `dep_failed` |
| `CoreStepStatus` (`compute_step_status`) | `success`, `running`, `deferred`, `pending`, `dep_failed`, `cancelled`, `skipped`, `rejected`, `empty_result`, `engine_error`, `failed_exit`, `other` |

`AdmissionDecision.status` is an `AdmissionStatus` (`ALLOWED`, `DEFERRED`; unknown raises `ADMISSION_STATUS_INVALID`) and `TriggerResult.status` is a `TriggerStatus` (`dispatched`, `skipped`, `reset`; unknown raises `TRIGGER_STATUS_INVALID`). Both are `StrEnum`s that equal their strings.

The done marker can appear before the stderr log is written, so `output_tail` and `stderr_path` may lag; call `read_result` again to refresh them.

`LLMResult` is the return type of `ghdag.llm.call`, which reports timeouts and missing binaries here instead of raising.

| Field / member | Type | Meaning |
|---|---|---|
| `body`, `stdout`, `stderr` | `str` | Extracted result text (empty when `error` is set); stdout after normalization; stderr, starting with one `ROUTE_ENTRY_SKIPPED: engine=<e> model=<m> reason=model_not_available` line per route entry skipped because its model is not available, and ending with `TIMEOUT: <cli> timed out after <n>s` on timeout |
| `returncode` | `int` | Exit code; `124` on timeout, `127` when the binary is missing, `126` when not executable |
| `raw_stdout` | `str \| None` | JSONL before normalization for claude and cursor stream calls |
| `latency_ms` | `float` | Wall-clock latency |
| `session_id` | `str \| None` | Engine session ID when the adapter can extract one |
| `failure_class`, `error`, `usage` | `FailureClass \| None`, `EngineError \| None`, `TokenUsage \| None` | Class set by `call` itself (for example `TIMEOUT`); structured adapter error; token usage |
| `engine_used`, `model_used` | `str` | The route entry launched last |
| `attempts`, `quota_reported` | `int`, `bool` | Route entries launched; whether this call reported a pause to the quota gate |
| `additional_tags` | `dict[str, str]` | The tags passed to `call` |
| `ok`, `timed_out` | properties | `returncode == 0 and error is None`; `failure_class is FailureClass.TIMEOUT` |

With a `quota_gate`, `call` walks `route` front to back and skips paused engines. After `QUOTA_EXHAUSTED` or `AUTH` it may record a pause and try the next entry; after `ENGINE_ENVIRONMENT_ERROR` it tries the next entry without a pause; any other failure ends the walk. With or without a `quota_gate`, a `REJECTED` failure because the model is not available tries the next entry without a pause or auth strike and logs a warning, while any other `REJECTED` failure still ends the walk. `resume_session_id` applies to the first entry only.

### `DagConfig`

The configuration of `DagEngine`. `<queue dir>` is the directory that contains `exec_jsonl_path`.
| Field | Type | Default | Meaning |
|---|---|---|---|
| `exec_jsonl_path` | `str \| Path` | required | Queue file |
| `exec_done_dir` | `str \| Path` | `<queue dir>/done` | Done-marker directory; its parent also holds the other runtime directories |
| `poll_interval` | `float` | `1.0` | Poll interval (seconds) (limit: a finite number >= 0.01) |
| `launch_stagger` | `float` | `0.5` | Delay between launches (seconds) (limit: a finite number >= 0) |
| `max_retry` | `int` | `1` | Number of relaunches after a retryable engine error; counted as `retry` plus `engine_retries`; at the limit the marker is `ENGINE_ERROR_FINAL` |
| `max_repair_turns` | `int` | `1` | Repair turns per task; `0` disables them |
| `max_concurrency` | `int \| None` | `None` | Concurrent task cap (limit: an integer >= 1 or `None`) |
| `engine_limits` | `dict[str, int]` | `{}` | Concurrent task cap per engine |
| `serialize_mutating` | `bool` | `False` | Run mutating tasks one at a time |
| `task_timeout` | `float \| None` | `None` | Default task timeout, and how long a shutdown waits for running tasks (limit: a finite number >= 0.01 or `None`) |
| `kill_grace` | `float` | `10.0` | SIGTERM -> SIGKILL grace (seconds) (limit: a finite number >= 0) |
| `max_consecutive_failures` | `int` | `5` | Circuit breaker threshold (limit: an integer >= 0; one-off `shell` tasks from `ghdag_enqueue` are not counted) |
| `failure_window_sec` | `float` | `60.0` | Circuit breaker window (seconds; limit: a finite number >= 0) |
| `cwd` | `str \| Path \| None` | `None` | Task working directory |
| `timezone` | `str \| None` | `None` | IANA time zone of queue file names; `None` = machine local time. The `timestamp` of audit records is always UTC. |
| `lock_file` | `str \| Path \| None` | `<queue dir>/.ghdag.lock` | Single-runner lock |
| `quota_state_path` | `str \| Path \| None` | `<queue dir>/quota-gate.json` | Quota state file |
| `quota_pause_ttl_seconds` | `int \| None` | `3600` | How long a pause without a resume time lasts |
| `quota_audit_path` | `str \| Path \| None` | `<queue dir>/audit.jsonl` | Quota audit file |
| `audit_path` | `Path \| None` | `<queue dir>/audit.jsonl` | Task audit file |
| `nodes_path` | `str \| Path \| None` | `None` | [Execution nodes](#execution-nodes) file (`ghdag run --nodes`) |

## Error Reference

Every exception type is a `GhdagError` subclass, so `except GhdagError` catches all of them. Each type has a default `code` and `exit_code`, and `GhdagError.to_dict()` returns `code`, `message`, `hint` and `exit_code`. The public re-export of a class is shown in parentheses; the standard `ValueError` is also raised for an unknown permission preset or an invalid push policy.

| Exception | Parent(s) | Code | Exit | Defined in | Raised when |
|---|---|---|---|---|---|
| `GhdagError` | `Exception` | `GHDAG_ERROR` | 1 | `ghdag.core.exceptions` (public: `ghdag`) | Base class; also raised directly, for example for a missing default repository (`FORGE_REPO_MISSING`), an invalid language pack (`LANGUAGE_PACK_*`) or nodes file (`NODES_FILE_*`) |
| `ConfigError` | `GhdagError`, `ValueError` | `CONFIG_INVALID` | 3 | `ghdag.core.exceptions` | Invalid configuration or input |
| `ReplyBlockError` | `ConfigError` | `REPLY_BLOCK_INVALID` | 3 | `ghdag.core.reply_block` (public: `ghdag.dag`) | Invalid reply block in an engine result |
| `NodeInputError` | `ConfigError` | `NODE_INPUT_INVALID` | 3 | `ghdag.dag._process_host` | A DAG node input file is outside the base directory, missing, empty or contains NUL; has `path`, `reason` |
| `EngineModelError` | `ConfigError` | `ENGINE_MODEL_INVALID` | 3 | `ghdag.llm.engines` (public: `ghdag.llm`) | Unknown engine, or model not in the allow-list |
| `FanoutError` | `ConfigError` | `FANOUT_INVALID` | 3 | `ghdag.dag.fanout` | Invalid fan-out specification |
| `TemplateVariableError` | `ConfigError`, `KeyError` | `TEMPLATE_UNDEFINED_VARIABLE` | 3 | `ghdag.pipeline.order` (public: `ghdag.pipeline`) | A template variable is undefined (`ghdag.workflow.render.render_template` too) |
| `DependencyError` | `ConfigError` | `STEP_DEPENDENCY_INVALID` | 3 | `ghdag.pipeline.llm_pipeline` | Invalid step dependencies, `resume_from` or `redo` at enqueue |
| `ValidationError` | `ConfigError` | `WORKFLOW_INVALID` | 3 | `ghdag.workflow.loader` | Invalid workflow YAML |
| `ContextHookError` | `ConfigError` | `CONTEXT_HOOK_FAILED` | 3 | `ghdag.workflow.dispatcher` | A `context_hook` exited non-zero or printed invalid JSON |
| `CliUsageError` | `GhdagError` | `CLI_USAGE` | 2 | `ghdag.core.exceptions` | Invalid CLI argument combination |
| `GitHubApiError` | `GhdagError` | `GITHUB_API_ERROR` | 4 | `ghdag.core.exceptions` (public: `ghdag.forge`) | A GitHub API call failed; has `status_code` |
| `AuthError` | `GitHubApiError` | `GITHUB_AUTH` | 4 | `ghdag.core.exceptions` | 401, or no token configured |
| `RateLimitError` | `GitHubApiError` | `GITHUB_RATE_LIMIT` | 4 | `ghdag.core.exceptions` | Rate limit exhausted; has `reset_at` (epoch seconds) |
| `PermissionDeniedError` | `GitHubApiError` | `GITHUB_PERMISSION_DENIED` | 4 | `ghdag.core.exceptions` | 403 / 404 on a private resource |
| `NetworkError` | `GitHubApiError` | `GITHUB_NETWORK` | 4 | `ghdag.core.exceptions` | Timeout, DNS or connection failure |
| `GitHubGraphQLError` | `GitHubApiError`, `RuntimeError` | `GITHUB_GRAPHQL_ERROR` | 4 | `ghdag.core.exceptions` | `GitHubClient.pr_ready` got a GraphQL `errors` response, or the PR has no `node_id` (`GITHUB_NODE_ID_MISSING`) |
| `EnginePausedError` | `GhdagError` | `ENGINE_PAUSED` | 1 | `ghdag.core.exceptions` (public: `ghdag`) | Every candidate engine of a step is paused by the quota gate during enqueue |
| `RunnerLockedError` | `GhdagError`, `BlockingIOError` | `RUNNER_LOCKED` | 1 | `ghdag.core.exceptions` | Another runner holds the queue lock (`<queue dir>/.ghdag.lock`) |
| `TaskResultTimeoutError` | `GhdagError`, `TimeoutError` | `TASK_RESULT_TIMEOUT` | 1 | `ghdag.core.exceptions` | `wait_result` timed out before the task's done marker appeared |
| `EngineCapabilityError` | `GhdagError`, `NotImplementedError` | `ENGINE_CAPABILITY_UNSUPPORTED` | 3 | `ghdag.core.exceptions` (public: `ghdag.llm`) | The engine cannot honour a `Permission` field or `resume_session_id` |
| `InputFileNotFoundError` | `GhdagError`, `FileNotFoundError` | `INPUT_FILE_NOT_FOUND` | 3 | `ghdag.core.exceptions` | `md_read` / `md_append` target or `TemplateOrderBuilder` template (`<step_id>.md`) does not exist, a bundled `ghdag ui` static file is missing, a workflow (`load_workflow_file`), tool or `exec.jsonl` path passed to a loader does not exist, or `ghdag.workflow.render.render_template` gets a missing template path |
| `FileLockTimeoutError` | `GhdagError`, `TimeoutError` | `FILE_LOCK_TIMEOUT` | 1 | `ghdag.core.exceptions` | `file_lock(..., timeout=...)` did not take the lock within the timeout |
| `ForgeLockTimeoutError` | `GhdagError`, `TimeoutError` | `FORGE_LOCK_TIMEOUT` | 1 | `ghdag.core.exceptions` | A `LocalForge` counter or comment lock was not acquired within 30 seconds |
| `ForgeCapabilityError` | `GhdagError`, `NotImplementedError` | `FORGE_CAPABILITY_UNSUPPORTED` | 3 | `ghdag.core.exceptions` | The forge backend does not support the operation (`LocalForge.graphql`) |
| `GitHubCliError` | `GhdagError`, `RuntimeError` | `GITHUB_CLI_ERROR` | 1 | `ghdag.core.exceptions` | A `python -m ghdag.github_cli` command failed outside argument parsing (also wraps uncoded `ValueError` / `KeyError` / `RuntimeError`) |
| `LLMParseError` | `GhdagError` | `LLM_OUTPUT_NOT_JSON` | 3 | `ghdag.core.exceptions` | Engine output does not match `output_format`; has `raw`, `reason` |
| `AdapterNotFoundError` | `GhdagError`, `ValueError` | `ADAPTER_NOT_FOUND` | 3 | `ghdag.core.command` | No command adapter for an engine name |
| `PathTraversalError` | `GhdagError`, `ValueError` | `PATH_TRAVERSAL` | 3 | `ghdag.core.models.files` | A Markdown path escapes the repository root |
| `DuplicateTaskError` | `GhdagError`, `ValueError` | `EXEC_DUPLICATE_TASK` | 3 | `ghdag.io.exec_jsonl` (public: `ghdag.io`) | An append would duplicate an active task UUID or idempotency key |
| `ConfigLoadError` | `GhdagError`, `ValueError` | `LLM_MODELS_CONFIG_INVALID` | 3 | `ghdag.llm._config` | Models file missing (given path), unreadable, not valid YAML or invalid, or the `models` path in `.ghdag/config.yml` does not exist |
| `EngineModelsArgumentError` | `GhdagError`, `TypeError` | `LLM_MODELS_ARGUMENT_CONFLICT` | 3 | `ghdag.llm._config` | `load_engine_models` got both `config_path` and `root` |
| `QuotaProbeUnsupportedError` | `GhdagError` | `QUOTA_PROBE_UNSUPPORTED_ENGINE` | 2 | `ghdag.llm.quota_probe` | A quota probe is requested for an engine that has none |
| `RecoverError` | `GhdagError` | `RECOVER_NOT_POSSIBLE` | 1 | `ghdag.dag.recover` | A recover plan, or its execution, is not possible |
| `ToolRegistryError` | `GhdagError` | `TOOL_REGISTRY_INVALID` | 3 | `ghdag.tool.exceptions` | Tool definition naming violation, duplicate name, a file that fails to import, or a missing or invalid module-level tool variable |
| `OwnershipError` | `GhdagError`, `ValueError` | `VCS_OWNERSHIP` | 1 | `ghdag.vcs.sink` (public: `ghdag.vcs`) | A sink path is absolute, contains `..` or is outside `allow_prefixes`, no paths were given, or the commit subject does not start with `<owner>(` |
| `GitCommandError` | `GhdagError`, `RuntimeError` | `GIT_COMMAND_FAILED` | 1 | `ghdag.vcs.sink` (public: `ghdag.vcs`) | A git command inside a sink failed, a rebase refused to start, a leftover rebase state has unmerged paths, or local changes block the rebased branch |
| `ConflictError` | `GhdagError`, `RuntimeError` | `VCS_CONFLICT` | 1 | `ghdag.vcs.sink` (public: `ghdag.vcs`) | The rebase onto the remote conflicted; the local versions were saved under `inbox/` (`inbox_paths`) |

### CLI exit codes

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Operational failure: `GhdagError` and subclasses without another exit code (for example `RecoverError`, `RunnerLockedError`, `EnginePausedError`), a trigger that dispatched nothing, a burst found by `audit-query --burst-detect`, gaps found by `audit-query --check-gaps` |
| 2 | CLI usage: `CliUsageError`, `QuotaProbeUnsupportedError`, argparse errors, a command group such as `dag`, `tools`, `quota`, `node` or `schema` called without a subcommand |
| 3 | Configuration or input validation: `ConfigError` and its subclasses, plus `EngineCapabilityError`, `InputFileNotFoundError`, `ForgeCapabilityError`, `LLMParseError` and the other `GhdagError` subclasses that set exit code 3 in the table above |
| 4 | GitHub API errors: `GitHubApiError` and its subclasses |

`ghdag llm` exits with the engine's own exit code: `124` on timeout (partial output is printed), `127` when the engine binary is missing, `126` when it is not executable.

### Error codes

Codes that a class does not carry as its default. The exception is the type raised, or a subclass of it.

| Code(s) | Exception | Exit | Raised when |
|---|---|---|---|
| `FORGE_UNKNOWN` | `ConfigError` | 3 | `forge` in `.ghdag/config.yml` is neither `github` nor `local` |
| `FORGE_ROOT_MISSING` | `ConfigError` | 3 | `forge: local` without `forge_root` in `.ghdag/config.yml` |
| `FORGE_REPO_MISSING` | `GhdagError` | 1 | No repository: no `repo` argument and no `repositories` in `.ghdag/config.yml` |
| `FORGE_REPO_INVALID`, `FORGE_CLOSE_REASON_INVALID` | `ConfigError` | 3 | A repository is not `owner/repo`; an Issue close reason is not allowed |
| `GITHUB_NODE_ID_MISSING` | `GitHubGraphQLError` | 4 | `GitHubClient.pr_ready` found a PR without `node_id` |
| `GITHUB_CLI_JQ_MISSING`, `GITHUB_CLI_API_UNSUPPORTED` | `GitHubCliError` | 1 | `github_cli` got a `--jq` query the built-in evaluator cannot run and no `jq` binary exists; `github_cli api` path is not a typed route and the forge has no `api_request` |
| `GITHUB_CLI_REPO_NOT_FOUND` | `GitHubCliError` | 1 | `github_cli repo view` got 404; other lookup failures carry the code of the underlying `GitHubApiError` |
| `WORKFLOW_FILE_MISPLACED`, `WORKFLOW_YAML_PARSE`, `WORKFLOW_UNKNOWN_KEY`, `WORKFLOW_NAME_DUPLICATE`, `TRIGGER_HANDLER_UNDEFINED` | `ValidationError` | 3 | A workflow YAML file sits directly in the workflows directory; a file is not valid YAML or UTF-8; a key is not allowed (the message lists the path); two files define one workflow name; a trigger names an undefined handler |
| `WORKFLOW_INVALID` | `ValidationError` | 3 | A required key is missing, or a value has the wrong type or is out of range (the message names the key path, the hint shows the form) |
| `STEP_ENGINE_UNKNOWN`, `STEP_MODEL_REQUIRED`, `STEP_TEMPLATE_REQUIRED`, `STEP_ROUTE_INVALID`, `STEP_RESULT_CONTENT_SAME_HANDLER`, `CONTEXT_HOOK_TEMPLATE_VARIABLE` | `ValidationError` | 3 | A step's `engine` is unknown; `model` is missing on a non-`shell` step; `template` is missing; `route` is malformed or combined with `engine` / `model` / `render: live`; a template reads the result content of a prior step of the same handler; `context_hook` uses an order template variable |
| `STEP_PERMISSION_UNKNOWN` | `ValidationError`, `ConfigError` | 3 | `permission` is not a preset name |
| `STEP_DEPENDENCY_UNKNOWN`, `STEP_DEPENDENCY_CYCLE` | `DependencyError`, `ConfigError` | 3 | `depends` names an unknown step, or has a cycle |
| `STEP_RESUME_FROM_INVALID`, `STEP_REDO_INVALID` | `ValidationError`, `DependencyError` | 3 | `resume_from` is unknown or uses a different engine; `redo` is malformed, its `from` is not an ancestor step, a side-branch step depends on a step in the range without depending on the check step, or two ranges overlap without one containing the other |
| `STEP_CWD_INVALID` | `ConfigError` | 3 | A step `cwd` is relative, or `queue_dir` is relative while a step sets `cwd` |
| `WORKFLOW_TEMPLATE_DIR_MISSING`, `ORDER_BUILDER_MISSING`, `TEMPLATE_SYNTAX_INVALID` | `ConfigError` | 3 | A workflow has no `template_dir` (load it with `load_workflows`); no order builder is configured; a template cannot be rendered |
| `WORKFLOW_TRANSITIONS_MISSING` | `ConfigError` | 3 | `python -m ghdag.workflow.state_machine` with a workflow that has no `transitions` |
| `WORKFLOW_NOT_A_FILE` | `ConfigError` | 3 | `python -m ghdag.workflow.state_machine` when `--workflow` is not a regular file |
| `TRANSITION_REFUSED` | `GhdagError` | 1 | `python -m ghdag.workflow.state_machine` when the transition is refused or the label is not applied |
| `RENDER_TEMPLATE_NOT_FOUND`, `RENDER_TEMPLATE_NOT_A_FILE`, `RENDER_TEMPLATE_UNDEFINED_VARIABLE` | `CliUsageError` | 2 | `python -m ghdag.workflow.render` with a missing template file, or when the template path is not a regular file, or a variable not passed as `key=value` |
| `WORKFLOWS_DIR_NOT_FOUND`, `WORKFLOWS_DIR_NOT_A_DIRECTORY` | `CliUsageError` | 2 | `ghdag validate`, `watch` or `trigger` when the workflows directory does not exist; `validate` when the path is not a directory |
| `WORKFLOW_NONE_FOUND` | `ConfigError` | 3 | `ghdag trigger` when the workflows directory has no workflow YAML files |
| `WORKFLOW_NOT_FOUND`, `WORKFLOW_AMBIGUOUS`, `HANDLER_NOT_FOUND` | `CliUsageError` | 2 | `ghdag trigger` names a workflow or handler that is not defined, or more than one workflow matches and `--workflow` was omitted |
| `STATUS_TARGET_REQUIRED`, `STATUS_HANDLER_WORKFLOW_REQUIRED` | `CliUsageError` | 2 | `ghdag status` without `--issue` or `--running`; `--issue` without both `--handler` and `--workflow` |
| `STATUS_INPUT_INVALID` | `ConfigError` | 3 | `issue_status()` without both `handler` and `workflow` |
| `SCHEMA_UNKNOWN` | `ConfigError` | 3 | `ghdag schema show` with an unknown name |
| `MCP_ARGUMENT_INVALID` | `ConfigError` | 3 | An MCP `tools/call` with unknown keys, invalid types or conflicting shapes; a `ghdag_read` path that `--read-path` does not allow |
| `MCP_REPO_ROOT_NOT_FOUND` | `CliUsageError` | 2 | `ghdag mcp --repo-root` is not an existing directory |
| `UI_REPO_ROOT_NOT_FOUND` | `CliUsageError` | 2 | `ghdag ui --repo-root` is not an existing directory |
| `UI_BIND_FAILED` | `GhdagError` | 1 | `ghdag ui` cannot bind `--host` / `--port` |
| `TASK_QUEUE_INPUT_INVALID`, `TASK_OUTCOME_INVALID` | `ConfigError` | 3 | `TaskQueue.write_order` with an empty `engine`; `TaskResult` built with an `outcome` that is not a `TaskOutcome` value |
| `STEP_STATUS_INVALID` | `ConfigError` | 3 | `StepStatus` built with a `status` that is not an `IssueStepStatus` value |
| `ADMISSION_STATUS_INVALID` | `ConfigError` | 3 | `AdmissionDecision` built with a `status` that is not an `AdmissionStatus` value |
| `TRIGGER_STATUS_INVALID` | `ConfigError` | 3 | `TriggerResult` built with a `status` that is not a `TriggerStatus` value |
| `LLM_ROUTE_EMPTY` | `ConfigError` | 3 | `ghdag.llm.call` with an empty `route` |
| `LLM_PROMPT_REQUIRED` | `CliUsageError` | 2 | `ghdag llm` with no prompt argument, and stdin is a terminal or empty |
| `ENGINE_UNKNOWN`, `MODEL_NOT_ALLOWED` | `ConfigError`, `EngineModelError` | 3 | An engine is not registered; a model is not in the allow-list or is empty |
| `ENGINE_INPUT_MODE_INVALID`, `ENGINE_SPEC_INVALID` | `ConfigError` | 3 | An `EngineSpec` is built with an `input_mode` that is not an `InputMode` (raised when it is built), an `output_adapter` / `permission_flag_builder` reference that is malformed, unimportable or not callable, or an output adapter class with missing methods (`register_engine` refuses it; the message lists them and a close match) |
| `ENGINE_NAME_INVALID`, `ENGINE_ALREADY_REGISTERED` | `ConfigError` | 3 | `register_engine` with a name outside `^[a-z][a-z0-9_-]*$`, or a name already registered |
| `ENGINE_MODULE_IMPORT_FAILED`, `CALL_OBSERVER_IMPORT_FAILED` | `ConfigError` | 3 | A module in `engine_modules` cannot be imported; a `call_observers` entry cannot be imported or is not callable |
| `PERMISSION_INVALID` | `ConfigError` | 3 | A `sandbox`, `permission_mode` or `output_format` value outside the accepted words, empty `container_image`, `NAME=value` in `container_env`, `sandbox="readonly"` combined with bypass permissions, or `sandbox="container"` on an engine without stdin input |
| `SANDBOX_CONTAINER_UNSUPPORTED` | `ConfigError` | 3 | `build_llm_cmd` (and so `ghdag.llm.call`) with `sandbox="container"` |
| `DAG_CONFIG_INVALID` | `ConfigError` (from `DagConfig`), `CliUsageError` (from `ghdag run`) | 3 (`DagConfig`), 2 (`ghdag run`) | A `DagConfig` number is outside its limit (see the `DagConfig` table); `ghdag run` reports the same code for `--interval-sec`, `--task-timeout` and `--max-concurrency` |
| `STEP_ID_DUPLICATE` | `DependencyError`, `ConfigError` | 3 | Two steps of one enqueue or one workflow handler have the same `id` |
| `DAG_QUOTA_STATE_PATH_MISSING` | `ConfigError` | 3 | `DagConfig.quota_state_path` is not set when the DAG engine starts |
| `QUOTA_INVALID_INPUT` | `GhdagError` (`ghdag quota *`), `ConfigError` (`QuotaGate`, quota report ops) | 1, 3 | A datetime, engine name or other argument is invalid |
| `LLM_MODELS_ARGUMENT_CONFLICT` | `EngineModelsArgumentError` | 3 | `load_engine_models` called with both `config_path` and `root` |
| `FILE_LOCK_TIMEOUT_NEGATIVE` | `ConfigError` | 3 | `file_lock` called with a negative `timeout` |
| `RENDER_CONTEXT_ARG_INVALID` | `ConfigError` | 3 | `ghdag.workflow.render.parse_context` got an argument that is not `key=value` (the CLI reports it as `CLI_USAGE`) |
| `LLM_MODELS_UNKNOWN_KEY` | `ConfigLoadError` | 3 | The models file has a top-level key other than `engines`; the hint lists the allowed keys |
| `LLM_MODELS_UNKNOWN_ENGINE` | `ConfigLoadError` | 3 | A name under `engines` in the models file is not a registered engine (built-in, or registered with `register_engine` in a module listed in `engine_modules`); the hint lists the registered names and a close match |
| `LLM_MODELS_FILE_MOVED` | `ConfigError` | 3 | `./llm-models.yml` exists and no models file is configured; move it to `.ghdag/models.yml` |
| `PROJECT_CONFIG_INVALID`, `PROJECT_CONFIG_TYPE`, `PROJECT_CONFIG_UNKNOWN_KEY` | `ConfigError` | 3 | `.ghdag/config.yml` is not a valid mapping (or a `call_observers` entry is not `module:callable`, or an `engine_modules` entry is empty); a value has the wrong type; a key is unknown |
| `PROJECT_FILE_RENAMED` | `ConfigError` | 3 | `.ghdag/redact.yml` exists without a `redact` key; rename it to `redact.txt` |
| `ENV_MOVED` | `ConfigError` | 3 | A [moved environment variable](#moved-environment-variables) is set |
| `VCS_CONFIG_INVALID`, `VCS_CONFIG_UNKNOWN_KEY` | `ConfigError` | 3 | The VCS sink config cannot be read, is not a valid mapping, `sinks` is present but not a mapping (also null), lacks `sinks.<name>`, lacks a required sink key or has a wrong-typed value (every sink is checked); a top-level or sink key is not allowed |
| `LANGUAGE_PACK_INVALID`, `LANGUAGE_PACK_UNKNOWN_KEY`, `LANGUAGE_PACK_UNREADABLE` | `GhdagError` | 1 | The language pack has missing keys, empty values or a malformed `question_suffixes`; has only unknown keys (the hint lists the allowed ones); cannot be read or is not valid YAML |
| `NODES_FILE_INVALID`, `NODES_FILE_UNKNOWN_KEY` | `GhdagError` | 1 | The nodes file cannot be read or is invalid; has a top-level or entry key that is not allowed |
| `NODE_UNKNOWN` | `GhdagError` | 1 | `ghdag node drain` / `resume` names a node that the nodes file does not define |
| `EXEC_JSONL_NOT_FOUND`, `EXEC_JSONL_NOT_A_FILE`, `EXEC_JSONL_UNREADABLE` | `GhdagError` | 1 | `ghdag run` when `exec.jsonl` does not exist, is not a regular file, cannot be opened, or is not valid UTF-8 |
| `QUEUE_DIR_NOT_FOUND` | `GhdagError` | 1 | `ghdag cleanup` or `cleanup_queue` when the queue directory does not exist |
| `TOOLS_DIR_NOT_FOUND` | `GhdagError` | 1 | `ghdag tools list` when the `--path` directory does not exist |
| `TOOLS_PATH_NOT_A_DIRECTORY` | `ToolRegistryError` | 3 | `ghdag tools list` (and `ToolRegistry.discover`) when `--path` exists but is not a directory |
| `HOOKS_IMPORT_FAILED`, `HOOKS_CLASS_NOT_FOUND` | `GhdagError` | 1 | `ghdag run --hooks` cannot import the module, or finds no hook class in it |
| `HOOKS_INCOMPLETE` | `ConfigError` | 3 | A hooks object (`DagEngine`, `ghdag run --hooks`, or a member of a chain) lacks a method of `DagHooks`; the message lists them, the hint says to inherit `AuditHooks` or `DefaultHooks` |
| `TASK_NOT_RUNNING` | `GhdagError` | 1 | `ghdag dag cancel` when the UUID is not in `running/` and not a waiting exclusive gate |
| `METRICS_INVALID_DATE` | `CliUsageError` | 2 | `ghdag metrics` with a `--since` / `--until` that is not `YYYY-MM-DD` |
| `INPUT_FILE_UNREADABLE` | `GhdagError` | 1 | `ghdag metrics`, `ghdag audit-query` or `ghdag status` cannot read an input file: it is a directory, it is not readable, or it is not valid UTF-8 |
| `METRICS_NOT_FOUND` | `GhdagError` | 1 | `ghdag metrics` when `metrics.jsonl` is not under the state directory |
| `AUDIT_QUERY_MODE_REQUIRED`, `AUDIT_QUERY_MODE_CONFLICT` | `CliUsageError` | 2 | `ghdag audit-query` without any of, or with more than one of, `--correlation-id`, `--burst-detect` and `--check-gaps` |
| `AUDIT_QUERY_INVALID_SINCE` | `CliUsageError` | 2 | `ghdag audit-query --correlation-id` or `--check-gaps` with an unparseable `--since` |

### Done markers

`done/<uuid>` holds one of these values (constants in `ghdag.core.vocabulary`, schema `done-marker`). Any other content is the task's non-zero exit code.

| Value | Meaning | `FailureClass` |
|---|---|---|
| `0` | Success | none |
| `REJECTED_FINAL` | The reply block says `status: rejected`; the result file is kept and the runner does not retry | `REJECTED` |
| `REJECTED` | Read as a rejection; never written | `REJECTED` |
| `ENGINE_ERROR` / `ENGINE_ERROR_FINAL` | `ENGINE_ERROR_FINAL` is written when the retry limit is reached or the error is not retryable; `ENGINE_ERROR` is only read (written by older versions) | `ENGINE_ERROR` |
| `ENGINE_ENVIRONMENT_ERROR` | Engine environment problem, such as a missing binary | same name |
| `INTERACTIVE_PROMPT` | The engine stopped to ask a question | same name |
| `TIMEOUT` | Task timeout | same name |
| `EMPTY_RESULT` | An LLM task exited `0` with an empty or whitespace-only result (a `shell` task succeeds with an empty result) | same name |
| `DEP_FAILED` | An upstream task failed | same name |
| `PIPELINE_FAILED:<reason>` | The task reported a failure status | `PIPELINE_FAILED` |
| `FANOUT_CHILD_FAILED` / `FANOUT_PARSE_FAILED` | Fan-out failures | same name |
| `RESUME_FAILED` | Resuming the engine session failed | `UNKNOWN_FAILURE` |
| `RESUME_UNAVAILABLE:<reason>` | A required resume could not be resolved (`resume_required: true`) | `UNKNOWN_FAILURE` |
| `UNKNOWN_FAILURE` | Unclassified failure | same name |
| non-zero integer | Process exit code | `PROCESS_ERROR` |
| `CANCELLED` | Cancelled through `cancel/<uuid>` | none |
| `SKIPPED_MISSING_INPUT` | A required input is missing | none |
| `SKIPPED_BY_UPSTREAM` | An upstream task finished with `status: ok` and `skip_downstream: true`; not launched | none |
| `ORPHAN_ARCHIVED` | Archived by `ghdag cleanup` as an orphan | none |
| `ORPHANED_ON_RESTART` | Lost across a runner restart; recover with `ghdag dag recover` | none |
| anything else | | `UNKNOWN_FAILURE` |

`issue_status` exposes the third column as `StepStatus.failure_class`, together with the `cause` and `retry_policy` of that class. A non-zero `shell` task writes its stdout (stderr merged) plus a final `EXIT_CODE: <n>` line to its result file; the done marker keeps the exit code.

### Related types that are not exceptions

| Type | Defined in | Meaning |
|---|---|---|
| `FailureClass` | `ghdag.core.models.metrics` (public: `ghdag.metrics`) | Enum of task failure classes: `TIMEOUT`, `REJECTED`, `ENGINE_ERROR`, `QUOTA_EXHAUSTED`, `AUTH`, `ENGINE_ENVIRONMENT_ERROR`, `INTERACTIVE_PROMPT`, `PROCESS_ERROR`, `PIPELINE_FAILED`, `EMPTY_RESULT`, `FANOUT_CHILD_FAILED`, `FANOUT_PARSE_FAILED`, `DEP_FAILED`, `UNKNOWN_FAILURE` |
| `EngineError` | `ghdag.core.ports.output` (public: `ghdag.llm`) | Dataclass returned by `EngineOutputAdapter.extract_error` (`kind`, `message`, `retryable`, `resume_at`) |
| `EngineErrorKind` | `ghdag.core.ports.output` (public: `ghdag.llm`) | Enum: `CAPACITY`, `RATE_LIMIT`, `AUTH`, `QUOTA_EXHAUSTED`, `UNKNOWN` |
| `QuotaWindow` | `ghdag.core.models.metrics` (public: `ghdag.metrics`) | One utilization window an engine reported (`window_minutes`, `used_percent`, `resets_at`) |
| `CommitResult` | `ghdag.vcs.sink` (public: `ghdag.vcs`) | Outcome of a sink call (`committed`, `pushed`, `skipped`, `reason`, `sha`, `paths`, `recovered_rebase`, `autostash_ref`) |

## Optional components

### Execution nodes

Pass a nodes file with `ghdag run --nodes PATH` to run steps on other machines; without it every task runs locally. `ghdag schema show nodes-file` prints the file format. Bad files raise `NODES_FILE_UNKNOWN_KEY` or `NODES_FILE_INVALID`, each with a hint.

- A step opts in with `node_label` and optionally `node_group` ([Workflow YAML](#workflow-yaml)); both accept `${...}` variables, are expanded at enqueue and are inherited by fan-out children.
- A task without `node_label` runs locally. Otherwise the first node in file order that has the label and room runs it, and the task waits when none has room. If no node defines the label, it fails with `UNKNOWN_FAILURE`.
- Tasks with the same `node_group` run on the node the first of them got, and the group holds one slot of its label there until its last task ends. The binding then lasts 30 days from its last launch (`node-groups.json`). If the bound node is drained or unreachable the task waits; if it is gone or lost the label the task fails.
- Before an SSH launch the runner pushes the dependency results, and the order file where the engine needs it, under `workdir`. The node needs only `bash`, `ssh` and POSIX tools.
- An `ssh` exit of `255` before the task started sends the task back to waiting and skips the node for 60 seconds (audit event `node_unreachable`).
- `ghdag node drain <name> --nodes PATH` stops new launches on a node, `ghdag node resume <name>` undoes it and `ghdag node status` lists drained and unreachable nodes.
- The runner re-reads a changed nodes file before each launch. An invalid new file leaves the old one in use and writes `nodes_reload_failed`.

### MCP server

`ghdag mcp` serves newline-delimited JSON-RPC 2.0 on stdio (protocol version `2025-06-18`). Enqueues go through `TaskQueue.enqueue`, the same path `watch` uses.

| Tool | Input |
|---|---|
| `ghdag_enqueue` | `steps`: 1 to 20, each with `engine` and `command` or `prompt`; returns `{"uuids": {<step id>: <uuid>}}` |
| `ghdag_status` | `uuids`: 1 to 100, or `issue` + `handler` + `workflow`; returns task states or the Issue run snapshot |
| `ghdag_read` | `path` allowed by `--read-path`; read-only, capped at 64 KiB |

The package ships the skill `ghdag-mcp` at `ghdag/mcp/skills/ghdag-mcp/SKILL.md`. It says when to use each tool, what to check before the call, how to read the result, and what to do after a timeout (poll `ghdag_status`, or run `ghdag audit-query --correlation-id <id>`; do not enqueue again). `initialize` returns short instructions with the absolute path of the installed file. To print the path on the host:

```bash
python -c "import importlib.resources as r; print(r.files('ghdag.mcp') / 'skills/ghdag-mcp/SKILL.md')"
```

Domain failures return `isError: true` with a `GhdagError.to_dict()` body, other tool exceptions the code `TOOL_FAILED`, and unknown tools JSON-RPC error `-32602`. `tools/list` has the full input schemas; `src/ghdag/operations.py` explains why other commands are not exposed.

### GitHub client and forges

`get_forge()` reads `forge` in `.ghdag/config.yml`. `github` (default) gives `GitHubClient` and needs a token and `repositories`. `local` gives `LocalForge`: Issues and PRs are JSON files under `<root>/.forge/` of a git checkout named by `forge_root`. Any other value raises `ConfigError`.

- `GitHubClient` uses `urllib` for REST and GraphQL, takes its token from the argument, `GITHUB_TOKEN` or `GH_TOKEN`, and follows `Link: rel="next"` pagination.
- With `etag_cache_path` or `etag_cache` it keeps one file per ETag entry, shared across processes and pruned oldest-first above 256 MiB.
- On a rate-limit 403 it sleeps until the reset when that is within `rate_limit_max_wait_sec` (default `900`, `0` never sleeps) and retries once; otherwise it raises `RateLimitError(reset_at=...)`.

### Git sinks

A sink commits fixed path prefixes for one owner. `.ghdag/vcs.yml` is described by `ghdag schema show vcs-config` ([VCS sink config](#vcs-sink-config-vcsyml)); `get_sink(name)` returns a `NullSink` when the file is absent.

- `commit(paths, message)` accepts only relative paths under `allow_prefixes`, with no `..`, and a subject starting `<owner>(`; otherwise `OwnershipError` is raised before git runs.
- It commits only those paths with `Layer:` and `Host:` trailers, then fetches and pushes directly when the remote has not moved; otherwise it rebases in a temporary linked work tree and moves the branch with `git reset --keep`, without stashing (a local change to a file that the incoming commits also change stops the call with `GitCommandError`). A rejected push is retried twice. Sinks on one repository take turns through a lock file. Nothing to commit returns `CommitResult(skipped=True, reason="no changes")`. The push policy is `immediate`, `debounce:<sec>` or `manual`, and `flush()` pushes what was held back.
- A rebase conflict saves the local files under `<repo_root>/inbox/`, resets to the remote and raises `ConflictError` (`inbox_paths`). Audit events are `vcs_commit`, `vcs_skipped` and `vcs_conflict`.
- A rebase left by an interrupted run is cleared with `git rebase --quit` before staging; the result has `recovered_rebase=True` and `autostash_ref` (restore with `git stash apply <sha>`). With unmerged paths the sink raises `GitCommandError` and changes nothing.

```python
from pathlib import Path
from tempfile import mkdtemp

from ghdag.vcs import LocalGitSink

sink = LocalGitSink.create(Path(mkdtemp()), owner="docs", allow_prefixes=["docs/"])
(sink.repo_root / "docs").mkdir()
(sink.repo_root / "docs" / "entry.md").write_text("entry\n", encoding="utf-8")
print(sink.commit(["docs/entry.md"], "docs(entry): add entry"))
```

### Web UI

`ghdag ui` serves a page and a JSON / SSE API over `<repo-root>/jobs/`, with strings from the active language pack.

| Path | Response |
|---|---|
| `GET /`, `GET /api/config` | The dashboard page; `github_base_url` and the language pack strings |
| `GET /api/rows`, `GET /api/stream` | Task rows, newest first (`max_visible` 30, `state` filter); the same rows as SSE when they change |
| `GET /api/dashboard/status`, `/tokens`, `/cb-firing` | Audit and metrics aggregates (`since` 86400 seconds; `window` 60 minutes for `cb-firing`) |
| `GET /api/correlation-bursts` | The busiest correlation IDs (`hours` 1, `top_n` 20) |
| `POST /api/retry`, `POST /api/stop` | Body `{"uuid": "..."}`: delete the done marker, or write the cancel marker; `404` when there is no such task |

The `POST` endpoints require `Content-Type: application/json` and reject cross-site requests. No endpoint sends CORS headers.

### Quota state (`quota-gate.json`)

`QuotaGate` and `ghdag quota` write it, and it decides whether an engine may launch. `ghdag schema show quota-gate` prints the format, and `ghdag quota status` the per-engine snapshot.

## Extending

| Extension | Entry point | What you plug in |
|---|---|---|
| Task lifecycle | `DagHooks` (`ghdag.dag`); `ghdag run --hooks MODULE` | Implement all 13 methods (`on_task_start`, `on_task_success`, `on_task_failure`, `on_task_rejected`, `on_task_dep_failed`, `on_task_empty_result`, `on_task_cancelled`, `on_task_skipped_by_upstream`, `on_task_progress`, `on_task_records`, `on_shutdown`, `check_promote_target`, `set_engine`) or subclass `AuditHooks` (also writes `audit.jsonl`) or `ghdag.dag.hooks.DefaultHooks` (logging only) and override what you need. A hooks object that lacks a method is refused with `HOOKS_INCOMPLETE` when it is handed to `DagEngine` or loaded by `--hooks`. `on_task_records(uuid, task, node, records)` receives the valid records a task wrote (notification only). The module exposes `HOOKS_CLASS`, or its first public class with `on_task_success` is used |
| Handler context | workflow `context_hook` | Shell command that prints a JSON object (schema `context-hook-output`) merged into template variables before enqueue |
| Order text | `OrderBuilder` (`ghdag.pipeline`) on `TaskQueue` | `build_order(step_id, context) -> str`; swaps or extends how step templates become order files |
| Engines | `register_engine`, `EngineSpec`, `EngineOutputAdapter` (`ghdag.llm`); `engine_modules` in `.ghdag/config.yml` | Register an `EngineSpec` from a module listed in the project settings; the adapter class implements all twelve methods of `EngineOutputAdapter`: `extract_result_text`, `extract_token_usage`, `extract_quota_windows`, `extract_session_id`, `extract_error`, `classify_failure` and the six below. `register_engine` refuses a class that lacks one (`ENGINE_SPEC_INVALID`). Subclass `EngineOutputAdapterBase` (`ghdag.llm`), which gives a default for every method. Six have a useful default: `command_streams` (the command has the flags for stream output), `extract_result_event_count` (count of result events), `reconstruct_stream_text` (body rebuilt from stream-json), `usage_probe_argv` (command for the quota probe), `quota_windows_from_usage` (windows parsed from its output) and `extract_final_text` (last assistant utterance). An inherited default returns the "not supported" answer (`False` / `None` / `()`). |
| Issue backend | `ForgePort` (`ghdag.forge`); `forge` in `.ghdag/config.yml` | `GitHubClient` (`github`, default) and `LocalForge` (`local`, with `forge_root`) implement it |
| UI strings and state labels | `.ghdag/language.yml` | YAML language pack loaded at process start |
| Capacity / pause | `ghdag quota drain` / `ghdag quota resume` | Stop or allow new launches per engine without stopping the runner |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `error[ENV_MOVED]` on every command | Unset the variable named in the message and write the setting as shown in [Moved environment variables](#moved-environment-variables) |
| `error[RUNNER_LOCKED]` from `ghdag run` | Another runner holds `<queue dir>/.ghdag.lock`; stop it, or point this runner at its own queue directory |
| `error[FORGE_REPO_MISSING]` | Set `repositories` in `.ghdag/config.yml` or pass `repo` |
| `error[GITHUB_AUTH]`, `error[GITHUB_RATE_LIMIT]` | Export `GITHUB_TOKEN` (or `GH_TOKEN`) with access to the repository; for a rate limit, wait until `reset_at` or use another token |
| `error[ENGINE_MODEL_INVALID]` or `error[MODEL_NOT_ALLOWED]` | Run `ghdag llm --list-models`; use a listed model, or edit `.ghdag/models.yml` |
| `error[WORKFLOW_FILE_MISPLACED]` | Move `<dir>/<name>.yml` to `<dir>/<name>/workflow.yml`, then run `ghdag validate <dir>` |
| A task stays pending after `wait_quota`, or an engine is drained | `ghdag quota status` shows the pause; `ghdag quota resume <engine>` lifts a drain; a pause ends at its reported reset time |
| Done marker `ORPHANED_ON_RESTART` | The runner restarted while the task ran; `ghdag dag recover --issue <n> --handler <name>` (add `--dry-run` to preview) |
| Done marker `ENGINE_ENVIRONMENT_ERROR` | The engine CLI is not on the runner's `PATH`, or is not executable; install it or fix `PATH`, then recover the step |
| Done marker `DEP_FAILED` | An upstream step failed; find it with `ghdag status --issue <n> --handler <name> --workflow <name>` and fix or recover that step |
| Done marker `RESUME_FAILED` or `RESUME_UNAVAILABLE:<reason>` | The session to resume is gone or belongs to another engine; remove `resume_from` / `resume_required`, or fix the reference |

Other markers and codes are in the [Error Reference](#error-reference).

### Moved environment variables

If any variable below is set, even to an empty string, every `ghdag` command stops with `ENV_MOVED` (exit code 3). Unset it where it is set (shell profile, `.env` file, process manager) and use the setting in the second column.

| Variable | Where the setting lives now |
|---|---|
| `GHDAG_LLM_MODELS` | `.ghdag/models.yml` (or `models` in `.ghdag/config.yml`) |
| `GHDAG_LANGUAGE_PACK` | `.ghdag/language.yml` (or `language` in `.ghdag/config.yml`) |
| `GHDAG_REDACT_PATTERNS` | `.ghdag/redact.txt` (or `redact` in `.ghdag/config.yml`) |
| `GHDAG_VCS_CONFIG` | `.ghdag/vcs.yml` (or `vcs` in `.ghdag/config.yml`); the git sink is on when the file exists |
| `GHDAG_ENGINE_MODULES` | `engine_modules` in `.ghdag/config.yml` |
| `GHDAG_TASK_ENV_DENY` | `task_env_deny` in `.ghdag/config.yml` |
| `GHDAG_ETAG_CACHE` | `etag_cache` in `.ghdag/config.yml` |
| `GHDAG_AUDIT_PATH` | `audit_path` in `.ghdag/config.yml` |
| `GHDAG_FORGE` | `forge` in `.ghdag/config.yml` |
| `GHDAG_FORGE_ROOT` | `forge_root` in `.ghdag/config.yml` |
| `GITHUB_REPOSITORIES` | `repositories` in `.ghdag/config.yml` (list of `owner/repo`); ghdag refuses this variable even when another tool sets it, so unset it where ghdag runs |
| `GHDAG_STATE_DIR` | No `.ghdag/` setting; state lives next to `exec.jsonl`. Pass `--pipeline-state-dir` (`watch`, `trigger`, `status`, `mcp`, `dag recover`) or `--state-dir` (`dag cancel`, `quota`, `node`) |
| `GHDAG_EXEC_JSONL` | `ghdag status --exec-jsonl` (default `jobs/exec.jsonl`) |
| `GHDAG_RUN_RECORDER` | `ghdag run --no-recorder` |
| `GHDAG_ENGINE_ISOLATION` | Pass `isolation=True` to the engine call |

## Guarantees and limits

### One machine

| Topic | What the runner does |
|---|---|
| One runner per queue | The runner takes an exclusive `fcntl` lock on `<queue dir>/.ghdag.lock`. A second runner on the same queue logs "Another DagEngine is already running" and exits at once with `RunnerLockedError` (`error[RUNNER_LOCKED]: ...`, or the JSON error object with `--json`) and exit code 1 |
| Done markers | `mark_done` writes `done/<uuid>` under an `fcntl` lock on the marker file |
| Execution nodes | Task state stays on the runner machine. When `ssh` fails before a task starts, the task returns to waiting and the node is skipped for 60 seconds (`node-unreachable.json`) |
| Multiple machines | Guarantees cover the queue directory, its runtime state and the local or SSH-launched processes the runner controls. ghdag does not coordinate queues across hosts: there is no cross-machine recovery or ownership guarantee |

### Runner restart

| `running/<uuid>.json` | Non-exclusive task | [Exclusive task](#exclusive-tasks) |
|---|---|---|
| Corrupt or unreadable | `ORPHANED_ON_RESTART` | `ORPHANED_ON_RESTART` |
| Launch recorded (no `pgid`), process not started | Relaunch | `ORPHANED_ON_RESTART` (not rerun) |
| Process still alive | Adopt it; if `interrupted_at` was recorded at shutdown, stop it (SIGTERM, then SIGKILL after `kill_grace`, 10 s) and relaunch | Adopt (keep running) |
| Process dead, recorded exit code usable | Close with that outcome | Close with that outcome |
| Process dead, no usable exit code | Relaunch | `ORPHANED_ON_RESTART` (not rerun) |

- Before the table is applied, the restarted runner removes leftover temp files of `running/<uuid>.json` (`.<uuid>.json.<random>.tmp`, left when a runner is killed during a write). Other files in `running/` are not touched. A removal failure is logged as a warning and does not stop the runner.
- A relaunch reuses the task UUID once and sets `GHDAG_PREVIOUS_ATTEMPT=interrupted`; a task interrupted again is closed with `ORPHANED_ON_RESTART`. The new runner does not own the output of an adopted process; when that process exits, the same rules apply as for a dead one, including the recorded exit code.
- The exit code is not used (the task is relaunched or orphaned as in the last row) when `interrupted_at` was recorded at shutdown, for engine tasks (their outcome is decided from output that is lost), for shell tasks whose result was the captured stdout (no `result_path`-file with content), when the code is `141` (`SIGPIPE`, the output pipe died with the runner), and when it is `255` on an SSH node (a connection failure). Known limit: a shell task that does not die from `SIGPIPE` but exits non-zero because its output pipe closed with the runner (for example a program that catches `EPIPE`) is closed as failed instead of relaunched.
- Without a usable exit code, non-exclusive commands may run twice (at least once, at most twice). Make them tolerate a second run, and use `GHDAG_PREVIOUS_ATTEMPT` to handle leftovers.

### Records

- Done markers, `audit.jsonl` lines (and rotated `audit.<UTC timestamp>.jsonl` files), result files and stderr logs remain after tasks finish. Audit and metrics files are append-only logs; lines are not chained with hashes or signatures.
- **Task lifecycle records must be written.** `task_enqueued`, `task_started` and the terminal records are written before the step they describe takes effect. When one cannot be written, `AuditWriteError` (a subclass of `OSError`) is raised: an enqueue adds nothing to `exec.jsonl`, a start does not launch the process, and an end leaves no done marker. The runner stops, and the task stays open, so the next `ghdag run` handles it again (a kept `running/<uuid>.json` follows [Runner restart](#runner-restart)).
- **Other records are best effort.** For example, when a `task_retry`, `task_node_assigned`, `llm_call` or `github_rate_limit` record cannot be written, ghdag logs a WARNING and continues. A failed rotation is also only logged, and the record is then appended to the current file. Most messages start with `[audit] warning: …`, `[md_write] warning: …` or `[md_promote] warning: …`; the logger names are `ghdag.io.audit`, `ghdag.io._rotate`, `ghdag.dag.task_launcher`, `ghdag.files.writer`, `ghdag.files.promote` and `ghdag.metrics.recorder` (metrics write failures log a WARNING; a failure to write `<output>.errors.log` logs an ERROR). Without any logging configuration, Python's last-resort handler still prints WARNING records to stderr.

### Retention

- When `audit.jsonl` exceeds 64 MiB it is renamed to `audit.<UTC timestamp>.jsonl` (for example `audit.2026-01-31T09-00-00.jsonl`). ghdag does not delete `audit.jsonl` or any rotated audit file.
- `ghdag cleanup` moves completed task orders, results and stderr under `<archive>/YYYY-MM/` (orphans under `<archive>/YYYY-MM/orphan/`) and removes the matching `exec.jsonl` lines and done markers. It does **not** modify `audit.jsonl` or existing archive contents. How long to keep records, where, and when to delete or copy them off-site is the operator's decision.

## API Stability

The public surface is what this README documents: the `__all__` of `ghdag` and of each `ghdag.<package>`, the CLI, the file formats and their bundled schemas, and the environment variables. Anything else may change in any release.

Pin an exact tag in production and read [CHANGELOG.md](./CHANGELOG.md) before upgrading. Breaking changes are listed under "Removed", "Breaking" or "Changed".

## Architecture

### How a finished task is closed

`decide_completion` checks these cases from top to bottom, and the first match decides. [Done markers](#done-markers) explains the values.

| # | Case | Result |
|---|---|---|
| 1 | Cancelled | `CANCELLED` |
| 2 | Timed out | `TIMEOUT` |
| 3 | The engine output reports an error, with any exit code | Quota used up: no marker, the engine is paused and the task waits. Retryable and `retry` below `max_retry`: no marker, and the same task is relaunched (see Retry and circuit breaker). Otherwise `ENGINE_ERROR_FINAL` |
| 4 | Exit `0`, reply `rejected` | No marker while a redo is possible, otherwise `REJECTED_FINAL` |
| 5 | Exit `0`, reply `wait_quota` or `wait_slot` | No marker, the task waits. An unknown engine name or a bad `after` gives `PIPELINE_FAILED:WAIT_QUOTA_INVALID` / `PIPELINE_FAILED:WAIT_SLOT_INVALID` |
| 6 | Exit `0`, invalid reply block | One repair turn when possible, otherwise `PIPELINE_FAILED:REPLY_BLOCK_FAILED` |
| 7 | Exit `0`, reply `failed` | `PIPELINE_FAILED:<code>_FAILED`; a code that already ends in `_FAILED` is used as it is |
| 8 | Exit `0`, LLM task, result is only whitespace | `EMPTY_RESULT` |
| 9 | Exit `0`, reply `ok` with `children` | The children are enqueued, and the parent closes when they finish. An invalid list gets a repair turn, otherwise `FANOUT_PARSE_FAILED` |
| 10 | Exit `0`, anything else | `0` |
| 11 | Other exit code, and resuming the session failed | `RESUME_FAILED` |
| 12 | Other exit code | By failure class: quota used up waits as in 3; `ENGINE_ENVIRONMENT_ERROR`, and the engine is blocked for 300 s; `INTERACTIVE_PROMPT`; an engine error is handled as in 3 (relaunch without a marker, or `ENGINE_ERROR_FINAL`); `AUTH` and everything else keep the exit code |

A task without a marker is still open, so its dependents keep waiting.

### Module inventory

Every Python module under `src/ghdag/`.

| Module | Role |
|---|---|
| `__init__.py` | `GhdagError`, `EnginePausedError` and `__version__` |
| `__main__.py` | `python -m ghdag` entry point |
| `github_cli.py` | `gh`-style CLI over `get_forge()` |
| `github_client.py` | `GitHubClient`: REST / GraphQL client with ETag cache, pagination and rate-limit handling |
| `operations.py` | `Operation`, `OPERATIONS`, `mcp_operations`: CLI command and MCP tool table |
| `quota.py` | `QuotaGate`: engine pauses, drain mode, per-engine limits, launch admission |
| `status.py` | `issue_status`, `issue_statuses`, `running_tasks`, `read_exclusive_gate` and their dataclasses; step status helpers `compute_step_status`, `read_step_records`, `to_recover_status` |
| `cleanup/__init__.py` | `CleanupResult` (`actions`, `detections` stdout/stderr line lists), `file_timestamp` |
| `cleanup/archiver.py` | `QueueArchiver`: moves order / result / stderr files to `<archive>/YYYY-MM/` |
| `cleanup/link_rewriter.py` | `LinkRewriter`: rewrites wiki links in queue files to archived paths |
| `cleanup/orchestrator.py` | `cleanup_queue`: the cleanup phases and the catch-all sweep |
| `cleanup/orphan_detector.py` | `OrphanDetector`: finds orphaned queue tasks |
| `cleanup/pruner.py` | `ExecJsonlPruner`: removes archived task lines from `exec.jsonl` |
| `cli/__init__.py` | Exports `main` |
| `cli/main.py` | Top-level argparse tree, `--json` on leaf commands and `GhdagError` reporting |
| `cli/argtypes.py` | `number_at_least`: argparse converter that rejects non-finite and too small numbers |
| `cli/commands/__init__.py` | Package marker |
| `cli/commands/audit_query.py` | `ghdag audit-query` |
| `cli/commands/cancel.py` | `ghdag dag cancel` |
| `cli/commands/cleanup.py` | `ghdag cleanup` |
| `cli/commands/llm.py` | `ghdag llm` |
| `cli/commands/mcp.py` | `ghdag mcp` |
| `cli/commands/metrics.py` | `ghdag metrics`: summarizes `metrics.jsonl` |
| `cli/commands/node.py` | `ghdag node` subcommands |
| `cli/commands/quota.py` | `ghdag quota` subcommands |
| `cli/commands/recover.py` | `ghdag dag recover` |
| `cli/commands/run.py` | `ghdag run` and `--hooks` loading |
| `cli/commands/schema_show.py` | `ghdag schema list` / `ghdag schema show` |
| `cli/commands/status.py` | `ghdag status` |
| `cli/commands/trigger.py` | `ghdag trigger` |
| `cli/commands/ui.py` | `ghdag ui` |
| `cli/commands/validate.py` | `ghdag validate` |
| `cli/commands/watch.py` | `ghdag watch` |
| `config/__init__.py` | Exports `env` |
| `config/env.py` | Environment variable accessors, the moved-variable check (`MOVED_ENV`) and runtime path resolution |
| `config/project.py` | Project settings from `.ghdag/` (`load_project_config`, `resolve_settings`) |
| `config/language.py` | Language packs: state labels, UI strings, question suffixes |
| `core/__init__.py` | Primitives shared by intake and execution |
| `core/capabilities.py` | `Permission` and the `PERMISSIONS` presets |
| `core/command.py` | Engine command lines (`render_exec_command`, `build_llm_cmd`, `build_permission_flags`) and command adapters (`AdapterNotFoundError`) |
| `core/container.py` | `container_prefix`: the `docker run` prefix of the container sandbox |
| `core/engine_spec.py` | `EngineSpec`, `InputMode`, `PromptFlag`, `ENGINE_SPECS` |
| `core/exceptions.py` | `GhdagError` and the GitHub API exception hierarchy |
| `core/parsers.py` | Token usage parsing helpers |
| `core/reply_block.py` | Reply-block parsing (`ReplyBlockError`) |
| `core/result_text.py` | What counts as an empty result, for which engines it is a failure, and the first line of a result text |
| `core/stall_guard.py` | Stall detection for cursor tasks (`StallTracker`) |
| `core/timefmt.py` | Turning a time into a string: record (ISO-8601, ISO date and UTC `Z` whole-second), file name and display forms, and `resolve_tz` |
| `core/vocabulary.py` | Done markers, queue file naming, reply-block and fan-out conventions |
| `core/models/__init__.py` | Package marker |
| `core/models/dag.py` | `Task`, `DagConfig` |
| `core/models/files.py` | Markdown file models and `PathTraversalError` |
| `core/models/metrics.py` | `TaskMetrics`, `TokenUsage`, `FailureClass`, `QuotaWindow` |
| `core/models/workflow.py` | Workflow YAML dataclasses |
| `core/ports/__init__.py` | Exports `ForgePort` |
| `core/ports/contract.py` | `protocol_methods`, `require_methods`: completeness check of an adapter class or hooks object against its Protocol |
| `core/ports/dag_hooks.py` | `DagHooks` Protocol |
| `core/ports/forge.py` | `ForgePort` Protocol |
| `core/ports/order.py` | `OrderBuilder` Protocol |
| `core/ports/output.py` | `EngineOutputAdapter` Protocol, `EngineError`, `EngineErrorKind` |
| `core/ports/quota.py` | `QuotaAdmissionPort` and `QuotaCallPort` Protocols |
| `dag/__init__.py` | Runner public API |
| `dag/_node_groups.py` | `NodeGroups`: persistent node-group bindings (`node-groups.json`) |
| `dag/_node_launch.py` | `NodeLaunch`, `NodePrep`: node-specific steps around a task launch |
| `dag/_node_records.py` | Forwards task records from node and local runs to controller hooks (`forward_task_records`) |
| `dag/_node_state.py` | `NodeState`: drained and unreachable nodes (`node-drain.json`, `node-unreachable.json`) and their audit events |
| `dag/_nodes.py` | `NodeSpec`, `NODES_FILE_KEYS`, `NODE_KEYS`, `load_nodes`, `pick_node`, `NodesFile` (reload on change): execution node definitions from YAML |
| `dag/_process_host.py` | `LocalProcessHost` and `SshProcessHost`: local and SSH subprocess launch, process-group control, and pushing task inputs to a node |
| `dag/_util.py` | Internal runner helpers |
| `dag/audit_hooks.py` | `AuditHooks`: the default hooks plus `audit.jsonl` writes |
| `dag/cancel.py` | `request_cancel`: writes the `cancel/<uuid>` marker |
| `dag/circuit_breaker.py` | `CircuitBreakerPolicy`: consecutive-failure breaker |
| `dag/completion.py` | `decide_completion`: the pure decision of how a finished task is closed |
| `dag/completion_apply.py` | Applies the decision: done marker, hooks, metrics, promotion |
| `dag/completion_facts.py` | Reads the exit code, engine output and reply block that `decide_completion` needs |
| `dag/engine.py` | `DagEngine`: main loop, signal handling, dependency resolution |
| `dag/engine_quarantine.py` | `EngineQuarantine`: temporary launch block for broken engines |
| `dag/fanout.py` | Fan-out spec parsing and child record building (`FanoutError`) |
| `dag/fanout_manager.py` | `FanOutManager`: child generation and join |
| `dag/hooks.py` | The default hook implementation and the `DagHooks` re-export |
| `dag/launch_gates.py` | Pre-launch gate chain (`run_gates`): engine quarantine, quota waits, node picking (`NodeGate`), route admission |
| `dag/models.py` | `Task` / `DagConfig` re-export and the internal process record |
| `dag/orphans.py` | `OrphanAdopter`: adopts or closes tasks left in `running/` after a runner restart |
| `dag/parser.py` | `parse_jsonl` for `exec.jsonl` |
| `dag/recover.py` | `plan_recover` / `execute_recover` (`RecoverError`) |
| `dag/redo_manager.py` | `RedoManager`: runs a check step's redo range again after a `rejected` reply |
| `dag/repair_turn.py` | Repair-turn preparation for reply-block and fan-out contract violations (`prepare_repair_turn`) |
| `dag/task_launcher.py` | `TaskLauncher`: process launch, streaming, completion, orphan adoption |
| `files/__init__.py` | Markdown file operations API |
| `files/append.py` | `md_append`: idempotent section append, written atomically under a lock on the target |
| `files/promote.py` | `md_promote` |
| `files/reader.py` | `md_read` |
| `files/writer.py` | `md_write` |
| `files/links/__init__.py` | Wiki-link helper exports |
| `files/links/obsidian.py` | Obsidian wiki-link helpers |
| `forge/__init__.py` | `get_forge` backend factory |
| `forge/local.py` | `LocalForge`: file-backed forge |
| `io/__init__.py` | Filesystem I/O facade |
| `io/_rotate.py` | Size-based `audit.jsonl` rotation |
| `io/atomic.py` | Atomic write, `file_lock` (optional `timeout`), JSONL append / read |
| `io/audit.py` | `audit.jsonl` writers |
| `io/audit_query.py` | Read-only `audit.jsonl` queries |
| `io/done.py` | Done-marker I/O, `interpret_done` / `TaskOutcome` and `done_failure_class` |
| `io/exec_jsonl.py` | `exec.jsonl` read / append / validate / repair (`DuplicateTaskError`) |
| `io/queue.py` | `QueueTaskStore`: queue directory scan and result lookup |
| `io/redact.py` | Secret redaction for audit records, task events, stderr artifacts and result files |
| `io/redo_state.py` | Redo state files, attempt numbers and protected uuids |
| `io/task_counts.py` | `TaskCounts`: per-task repair, interrupted-rerun and engine-retry (`engine_retries`) counters (`task-counts/<uuid>.json`) |
| `llm/__init__.py` | One-shot engine call API |
| `llm/_config.py` | Models file loading (`ConfigLoadError`); `MODELS_FILE_KEYS` |
| `llm/engines.py` | `call`, `LLMResult`, the model allow-list, `supports_capability` (`EngineModelError`) |
| `llm/json_extract.py` | JSON extraction from engine stdout |
| `llm/ndjson_prompt.py` | `wrap_prompt`: wraps prompt text as one NDJSON user event for stream-json stdin |
| `llm/observers.py` | Call observers run after each LLM candidate attempt (`CallObservation`, `notify_call_observers`) |
| `llm/quota_probe.py` | `probe_quota_windows`: one-shot CLI probe for quota usage windows (`QuotaProbeUnsupportedError`) |
| `llm/registry.py` | `register_engine`, `load_engine_modules`: engine registration and module loading |
| `llm/session.py` | `SessionRecord`, `SessionStore` |
| `llm/adapters/__init__.py` | `get_output_adapter`, `resolve_output_adapter_class`, `EngineOutputAdapterBase` re-export |
| `llm/adapters/base.py` | `EngineOutputAdapterBase` and `overrides_adapter_default` |
| `llm/adapters/claude_json.py` | claude JSON / stream-json output adapter |
| `llm/adapters/codex.py` | codex `--json` output adapter |
| `llm/adapters/codex_jsonl.py` | codex JSONL stream helpers |
| `llm/adapters/cursor_stream.py` | cursor stream-json adapter and `RetriableError:` classification |
| `llm/adapters/failure_classification.py` | Shared failure classification (`classify_common_failure`, `looks_like_question`) |
| `mcp/__init__.py` | `McpServer` export |
| `mcp/server.py` | JSON-RPC 2.0 stdio server |
| `mcp/tools.py` | `ghdag_enqueue` / `ghdag_status` / `ghdag_read` handlers |
| `metrics/__init__.py` | Metrics exports |
| `metrics/parsers.py` | Engine / model detection and token count parsing |
| `metrics/recorder.py` | `MetricsRecorder`: locked JSONL append |
| `pipeline/__init__.py` | Intake public API |
| `pipeline/llm_pipeline.py` | `build_order_builders`, `validate_depends` (`DependencyError`) |
| `pipeline/order.py` | Order builders (`TemplateVariableError`) |
| `pipeline/state.py` | Idempotency key and front matter helpers |
| `pipeline/status.py` | Task state identifiers (`task_status`, `STATE_*`) and `state_label` |
| `pipeline/task_queue.py` | `TaskQueue` |
| `pipeline/task_result.py` | `TaskResult`, `wait_result`, `read_result`: a finished task's done marker, result body and reply block |
| `schemas/__init__.py` | Bundled JSON Schema loader |
| `tool/__init__.py` | Tool definition API |
| `tool/cli.py` | `ghdag tools list` handler |
| `tool/exceptions.py` | `ToolRegistryError` |
| `tool/registry.py` | `ToolRegistry`: tool definition discovery |
| `tool/schema.py` | `ToolDef`, `FallbackEntry`, `TOOL_EXIT_CODES` |
| `ui/__init__.py` | Package marker |
| `ui/dashboard.py` | `audit.jsonl` aggregation for the dashboard |
| `ui/monitor.py` | Display rows built from queue files |
| `ui/server.py` | HTTP + SSE server (`run_server`) |
| `vcs/__init__.py` | Git sink public API |
| `vcs/factory.py` | `get_sink` / `git_enabled`; `VCS_CONFIG_KEYS` / `VCS_SINK_KEYS` |
| `vcs/local.py` | `LocalGitSink.create`: throwaway remote plus clone |
| `vcs/sink.py` | `GitSink`, `NullSink`, `CommitResult` (`OwnershipError`, `ConflictError`, `GitCommandError`) |
| `workflow/__init__.py` | Workflow public API |
| `workflow/dispatcher.py` | `WorkflowDispatcher`: polling and dispatch (`ContextHookError`) |
| `workflow/oneshot.py` | One-shot trigger API (`trigger`, `TriggerResult`) |
| `workflow/loader.py` | Workflow YAML loading and validation (`ValidationError`) |
| `workflow/render.py` | `render: live` template runner (`python -m`) |
| `workflow/state_machine.py` | Label transition state machine (`python -m`) |

## License

MIT License (SPDX: `MIT`), matching `pyproject.toml` `license = "MIT"`. See [`LICENSE`](LICENSE).
