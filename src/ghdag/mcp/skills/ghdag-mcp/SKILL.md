---
name: ghdag-mcp
description: Use the ghdag MCP tools (ghdag_enqueue, ghdag_status, ghdag_read) to queue work on a ghdag runner, follow it to completion, and read allowed files.
---

# ghdag MCP tools

ghdag queues shell commands and agent runs on one repository and runs them in dependency order. `ghdag_enqueue` returns task uuids at once and does not wait for the work. Follow the uuids with `ghdag_status`.

## ghdag_enqueue

When to use:

- The user asked for the work and its effect is known.
- Before a command that deletes, overwrites or publishes (for example `rm`, `git push`, a release, an external API write), describe the effect to the user and queue it only after the user approves.
- Do not queue exploratory commands that could be run by reading files.

Before the call:

- `steps` holds 1 to 20 steps. Each needs `engine`, plus `command` for `shell` or `prompt` for other engines.
- Engines and permissions are the enums in `tools/list`. Choose the narrowest `permission` that does the job.
- `depends` lists sibling step `id` values in the same call. A step without `id` gets `step-<n>` (1-based position). Unknown ids fail with `STEP_DEPENDENCY_UNKNOWN`, cycles with `STEP_DEPENDENCY_CYCLE`.
- Use `exclusive: true` only for work that must not overlap with any other task.
- Always set a fresh, unique `correlation_id` (it is written to the enqueue audit record) and remember it.
- `requested_by` may be set to the name of the person or agent that asked for the work; it is written to the enqueue audit record and is not verified.

How to read the result:

- `{"uuids": {<step id>: <uuid>}}` means queued, not finished.
- Keep the uuids and follow them with `ghdag_status`.
- A non-zero exit of a `shell` step is an answer for the caller: it is not counted by the circuit breaker and does not stop the runner.

## ghdag_status

When to use:

- To follow uuids from `ghdag_enqueue`: pass `uuids` (1 to 100).
- Use `issue` + `handler` + `workflow` (all three, never together with `uuids`) only for tasks started by an Issue workflow.

Before the call:

- Set `include_result: true` only with `uuids`, and only when the result body is needed. The body is capped and `result_truncated` says so.

How to read the result:

- In uuid mode, `status` is `pending` (queued, not started), `running`, `success` or `failed`.
- `blocked_by` on a pending task names the exclusive task it waits for.
- On `failed`, read `failure_class`, `cause` (`transient` or `permanent`) and `retry_policy` (`safe` or `forbidden`). Re-enqueue only when `retry_policy` is `safe` and the user agrees. Never re-enqueue when it is `forbidden`.
- Issue mode returns a run snapshot with per-step `status` (also `skipped`), `depends`, `elapsed_sec` and the same failure fields.
- Poll with growing intervals, not in a tight loop.

## ghdag_read

When to use:

- To read a file the operator allowed with `ghdag mcp --read-path`.

Before the call:

- The path is repo-relative. Absolute paths and `..` are rejected.
- A path that is not listed is rejected, and the error lists the allowed ones.

How to read the result:

- `content` is capped at 64 KiB. When `truncated` is true the rest is missing, so do not draw conclusions from the end of the file.
- `reason` is set when the file could not be read.

## Timeouts and lost replies

- With the uuids: do not enqueue again. Poll `ghdag_status` with them.
- Without the uuids (the reply was lost): do not enqueue again before checking.
  - Enqueue first appends a record with `source: "mcp"`, the `correlation_id` and `task_uuids` to `audit.jsonl` in the same directory, then appends the task lines to `exec.jsonl`.
  - On the host, run `ghdag audit-query --correlation-id <id>` (or ask the user to run it). It prints every record with that id, including rotated files. If the server was started with a non-default `--exec-jsonl`, add `--audit-path <exec.jsonl dir>/audit.jsonl`.
  - A record means the tasks were queued: poll its `task_uuids`.
  - No record means they were not queued: the record is written before the lines, and a failed audit write makes the enqueue fail with an error and queues nothing.
  - This is why every call must set `correlation_id`.
- `ghdag_read` on `audit.jsonl` is not a reliable check: it returns only the first 64 KiB, and new records are at the end.

## Errors

A domain error returns `isError: true` with `code`, `message` and `hint`. Read the `code` and the `hint`, correct the call, and do not retry the same call blindly. `TOOL_FAILED` is an unexpected server error: report it to the user.

## Tools not used

None. All three tools are covered above.
