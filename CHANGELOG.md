# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

### Breaking

- An engine output adapter or a DAG hooks object that lacks a method is now refused instead of being skipped at run time. `register_engine` raises `ENGINE_SPEC_INVALID` for an `output_adapter` class that lacks a method of `EngineOutputAdapter` (now twelve methods, including `command_streams`, `extract_result_event_count`, `reconstruct_stream_text`, `usage_probe_argv`, `quota_windows_from_usage` and `extract_final_text`). `DagEngine`, `ghdag run --hooks` and each member of a hook chain raise the new `HOOKS_INCOMPLETE` (exit code 3) for a hooks object that lacks a method of `DagHooks` (now thirteen methods, including `on_task_records` and `set_engine`). Migration: inherit `ghdag.llm.EngineOutputAdapterBase` for adapters, and `ghdag.dag.AuditHooks` or `ghdag.dag.hooks.DefaultHooks` for hooks; override only what you need. `optional_adapter_method` is replaced by `overrides_adapter_default`.

- `ghdag.dag.split_reply_block` now raises `ReplyBlockError` (with `remainder` equal to the input) for a text that ends in an open `ghdag` fence, where it returned `(text, None)` or the earlier closed block. Migration: catch `ReplyBlockError`, as for any other invalid block.

### Fixed

- A reply block with a non-string key or an impossible date (`after: 2026-13-45`) now raises `ReplyBlockError` and gets a repair turn instead of closing as `UNKNOWN_FAILURE`. A result cut off inside its reply block no longer succeeds.

### Added

- `GHDAG_REDO_MAX` is set for every launch of a step with a valid `redo` definition, the first run included. It holds the `max` of the definition (number of reruns allowed). `ghdag.dag.ENV_MAX` exports the name.
- `ghdag.llm.EngineOutputAdapterBase`, a base class for engine output adapters with a documented default for all eleven methods (an inherited default behaves like a missing method). Built-in adapters inherit it. `DefaultHooks` and `AuditHooks` have a no-op `on_task_records`.

### Removed

- `ghdag.maintenance` (`repair_exec_jsonl`, `repair_jobs_done`). Use `ghdag.io.exec_jsonl.repair` instead of `repair_exec_jsonl`; it takes the same arguments and returns the same count. `repair_jobs_done` has no replacement.
- `LocalForge._force_next_number` and the error code `LOCAL_FORGE_NUMBER_INVALID`, which only that test seam raised.

## 0.171.3 - 2027-01-02

### Changed

- WARNING messages under `src/ghdag` now end with the next step. These records are lowered: `ghdag.dag.orphans`: "invalid `started_at`" → INFO; `ghdag.dag.redo_manager`: "interrupted redo rewind" → INFO; `ghdag.dag.task_launcher`: "stall guard SIGTERM" → INFO; `ghdag.dag.task_launcher`: "SIGKILL after grace period" → INFO; `ghdag.github_client`: "failed to serialize ETag cache entry" → DEBUG; `ghdag.llm.engines`: "[stall-guard] engine=cursor sent SIGTERM" → INFO; `ghdag.workflow.dispatcher`: "poll_once: list_all_issues(open) rate limited" → INFO.
- dag: share runner path, first-line and timestamp helpers

### Fixed

- `read_audit_records`, `read_task_exit_events` and `read_quota_reports` now log a warning (path, count, first reason) for unreadable lines they skip; an unfinished last line is logged at debug. `read_task_exit_events` no longer returns non-object lines or raises `AttributeError` on them.
- io: log skipped unreadable lines in audit and quota JSONL readers
- dag: keep TaskLauncher._pid_path delegate and restore tests
- dag: end warning messages with the next step and lower handled records to info
- dag: end launcher, gate and record warnings with the next step
- io: end audit, atomic, done, counts and exec warnings with the next step
- logging: end warnings in client, engines, dispatcher, render and metrics with the next step

## 0.171.2 - 2027-01-01

### Changed

- **Breaking:** `StepStatus.status`, the return value of `compute_step_status`, `AdmissionDecision.status` and `TriggerResult.status` are now `StrEnum` members of `IssueStepStatus`, `CoreStepStatus` (both in `ghdag.status`), `AdmissionStatus` (`ghdag.quota`) and `TriggerStatus` (`ghdag.workflow`). The values are unchanged, so keep comparing with the same strings; use `str(...)` before YAML output or a `type(...) is str` check. A plain string is converted; an unknown `status` raises `ConfigError` (`STEP_STATUS_INVALID`, `ADMISSION_STATUS_INVALID`, `TRIGGER_STATUS_INVALID`).
- **Breaking:** `DagConfig` now refuses a negative or non-integer `max_consecutive_failures` and a negative or non-finite `failure_window_sec` with `ConfigError` (`DAG_CONFIG_INVALID`); `0` is still accepted. `EngineSpec` now raises `ConfigError` (`ENGINE_INPUT_MODE_INVALID`) when built with an `input_mode` that is not an `InputMode`, instead of failing later when a command is rendered.
- **Breaking:** the workflow loader now type-checks every key of `workflow.yml` (as the `workflow-config` schema states). A wrong-typed value, `key: null`, an empty handler entry, or a negative or boolean `polling_interval` fails to load with `ValidationError` (`WORKFLOW_INVALID`, or `STEP_ROUTE_INVALID` inside `route`) that names the key path; the hint shows the form. Write the form from the hint or remove the key. `polling_interval: 0` still loads. `load_workflow_file` on a missing path raises `InputFileNotFoundError` (`INPUT_FILE_NOT_FOUND`). `sinks:` with no value (null) in `.ghdag/vcs.yml` raises `ConfigError` (`VCS_CONFIG_INVALID`); remove the key or write a mapping. An empty `engine_modules` entry in `.ghdag/config.yml` raises `ConfigError` (`PROJECT_CONFIG_INVALID`).

- **Breaking:** `DagConfig` now refuses out-of-range numbers with `ConfigError` (`DAG_CONFIG_INVALID`): `max_concurrency` must be an integer >= 1 or `None`, `poll_interval` and `task_timeout` a finite number >= 0.01 (`task_timeout` may be `None`), `launch_stagger` and `kill_grace` a finite number >= 0.
- **Breaking:** `TaskQueue.enqueue` and the workflow loader now refuse two steps with the same `id` in one enqueue or one handler with `DependencyError` / `ValidationError` (`STEP_ID_DUPLICATE`). The same id in two different handlers still loads.
- **Breaking:** `ghdag run` reports an out-of-range `--interval-sec`, `--task-timeout` or `--max-concurrency` as `DAG_CONFIG_INVALID` (exit code 2) instead of `CLI_USAGE`. Text that is not a number stays `CLI_USAGE`.
- **Breaking:** the audit log path is set only by `audit_path` in `.ghdag/config.yml`. A top-level `audit_path` in `.ghdag/vcs.yml` now raises `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`). Move it to `.ghdag/config.yml`, where it is resolved against the project root and `~` is expanded.
- **Breaking:** `ghdag_task_records` is no longer exported from `ghdag.metrics` and `QUEUE_FILE_RE` is no longer exported from `ghdag.pipeline`. Import `ghdag_task_records` from `ghdag.config` and `QUEUE_FILE_RE` from `ghdag.io`.
- **Breaking:** `Permission` now refuses unknown `sandbox`, `permission_mode` and `output_format` values with `ConfigError` (`PERMISSION_INVALID`) instead of running without the requested restriction. Use `sandbox` `off` / `readonly` / `container`, `output_format` `text` / `json` (use `stream=True` instead of `stream-json`), and `permission_mode` `default`, `acceptEdits`, `auto`, `bypassPermissions`, `dontAsk`, `manual` or `plan`.
- `ghdag.llm.call` now tries the next route entry when the engine reports the model is not available (`REJECTED`), without a pause or auth strike, and logs a warning. `stderr` starts with one `ROUTE_ENTRY_SKIPPED: engine=<e> model=<m> reason=model_not_available` line per skipped entry. Other `REJECTED` failures still end the walk.
- llm: document skipped route entries in call; tighten stderr test

### Fixed

- The task wrapper no longer prints `kill: ... invalid signal specification` to stderr when a command exits with a code above 128 that is not a signal (for example `ssh` exiting with 255). The exit code is unchanged.
- llm: skip route entries whose model is not available
- process-host: re-raise exit code as signal only when it is a real signal

## 0.171.1 - 2026-12-31

### Fixed

- Numeric options now reject values outside their range, and `nan` and `inf`, with `CLI_USAGE` (exit code 2) instead of failing later: `--interval-sec`, `--task-timeout`, `--max-concurrency`, `--timeout-sec`, `quota probe --timeout`, `--max-visible`, `--cutoff-days`, `--orphan-days`, `--window-sec` and `--threshold`.
- `ghdag run` reports an `exec.jsonl` that is not valid UTF-8 as `EXEC_JSONL_UNREADABLE`.
- `ghdag mcp --repo-root` that is not an existing directory now stops with `MCP_REPO_ROOT_NOT_FOUND` (exit code 2) and leaves the working directory unchanged.
- Secrets in task stdout are now redacted in the result file, the final-text file, the failed shell task result and the engine error summary written by ghdag.
- redact: redact secrets in result and final-text files written from task output
- recover: skip running steps fully and read reply fence after nested generic fence
- cli: range-check numeric options and validate mcp --repo-root
- run: range-check numeric options and reject non-UTF-8 exec.jsonl

## 0.171.0 - 2026-12-30

### Changed

- **Breaking:** ghdag no longer reads `GHDAG_FORGE`, `GHDAG_FORGE_ROOT` and `GITHUB_REPOSITORIES`. If any of them is set, every command stops with `ENV_MOVED` (exit code 3). Use the keys in `.ghdag/config.yml` instead: `GHDAG_FORGE` -> `forge`, `GHDAG_FORGE_ROOT` -> `forge_root`, `GITHUB_REPOSITORIES` -> `repositories`. To migrate, unset the variable and write the key; `GITHUB_REPOSITORIES=a/b,c/d` becomes `repositories: [a/b, c/d]`. `GitHubClient(...)` also refuses the variables, even with an explicit `repo`. The `ENV_MOVED` message now starts with `ghdag no longer reads these environment variables:` (was `environment variables moved:`).

### Fixed

- A runner killed while writing `running/<uuid>.json` left an empty `.<uuid>.json.<random>.tmp` file in `running/` for good. The restarted runner now removes such files when it adopts orphans; other files in `running/` are not touched.
- config: align ENV_MOVED hint and FORGE_REPO_MISSING docs with design
- config: reword ENV_MOVED hint so it is not parsed as a ghdag command

### Added

- **Breaking:** config: refuse GHDAG_FORGE, GHDAG_FORGE_ROOT and GITHUB_REPOSITORIES

## 0.170.0 - 2026-12-29

### Added

- `result_event_count` on the terminal task records (`task_complete`, `task_failed`, `task_rejected`, `task_empty_result`) and on `llm_call` records in `audit.jsonl`: the number of result events in the claude output of the run. It is left out for other engines. `EngineSpec` has the field `launch_env` (name and value pairs set in the environment of every process started for the engine), with `engine_launch_env()` and `launch_env_names()`.
- `task_enqueued` records in `audit.jsonl` now have `requested_by` (supplied by the caller, not verified, `unknown` when missing). `AuditContext` has the optional field `requested_by`, and `ghdag_enqueue` takes an optional `requested_by` string.
- Terminal records in `audit.jsonl` written by `AuditHooks` (`task_complete`, `task_failed`, `task_rejected`, `task_empty_result`, `task_cancelled`, `task_dep_failed`, `task_skipped_by_upstream`) now have `order_sha256` and `result_sha256`: the full SHA-256 of the order file and the result file when the record is written, or `unknown` when a file cannot be read (always for `result_sha256` of `task_dep_failed` and `task_skipped_by_upstream`). After a repair turn or a redo, `order_sha256` is the digest of the original order. `AuditHooks` takes a keyword `cwd` for relative paths.
- `audit.jsonl` now has a `task_node_assigned` record (`uuid`, `node`, and `correlation_id` when set) after each successful spawn of a task: the first launch, the retry without the resumed session, and the repair-turn relaunch. `node` is the node's name, the name of the `local: true` node, or `local`; the last record for a UUID shows where the final attempt ran.
- The bundled schema `audit-record` describes one line of `audit.jsonl` (`ghdag schema show audit-record`). It requires `event_type`, `schema_version` and a UTC `timestamp`, and accepts unknown keys and event types.
- Every record in `audit.jsonl` now has `host`, `os_user` and `ghdag_version` (`unknown` when a value cannot be read). A `host` set by the caller is kept. Old lines without them are still read as before.
- `ghdag audit-query --check-gaps` lists tasks whose `audit.jsonl` records are incomplete (a start older than 60 seconds with no closing record that is no longer running, or a done marker with no terminal record). It prints a JSON array and exits with 1 if it is not empty. `--state-dir` sets the queue directory.
- tests: check guided ghdag commands exist and code five bare raises
- mcp: bundle ghdag-mcp skill and return server instructions pointing to it
- audit: give every audit record an event_type and schema_version
- audit: write every audit timestamp in UTC
- audit-query: add --check-gaps to find missing audit records
- audit: record the node a task was spawned on
- schemas: publish the audit-record schema for audit.jsonl lines
- audit: add host, os_user and ghdag_version to every audit record
- audit: add order_sha256 and result_sha256 to terminal task records
- audit: record requested_by on task_enqueued records
- dag: relaunch a task after a retryable engine error below max_retry
- cli: print one JSON value with --json for cleanup, dag cancel, llm lists and audit-query
- dag: drain running tasks when the circuit breaker trips
- dag: keep one-off shell tasks from ghdag_enqueue out of the circuit breaker
- **Breaking:** audit: check event_type and schema_version when writing audit records
- dag: close tasks from the exit code recorded by the task wrapper after a runner restart
- workflow: refuse order template variables in context_hook
- llm: join all claude result texts and count result events
- audit: write result_event_count on terminal task and llm_call lines
- engines: set launch env for claude and record result_event_count in llm_call
- dag: apply engine launch env to local and SSH node tasks

### Changed

- claude now runs with background commands off: `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` (from `EngineSpec.launch_env`) is set in `call`, local tasks, tasks on nodes and the container sandbox, and it overrides a value from the parent environment. To opt out, register a replaced spec with `register_engine` and `launch_env=()`. Container commands rendered into `exec.jsonl` before the upgrade do not forward the variable.
- `ghdag validate` and workflow loading refuse a `context_hook` that uses an order template variable such as `${workflow_dir}` or `${issue_number}` (`CONTEXT_HOOK_TEMPLATE_VARIABLE`); ghdag never expanded them there, so the hook failed on every dispatch. Use `$GHDAG_WORKFLOW_DIR` and the last argument instead.
- After a runner restart, a shell task whose process group ended while no runner watched it is now closed with the exit code recorded by its wrapper (`running/<uuid>.exit`) instead of being relaunched, unless `interrupted_at` was recorded, the task is an engine task, the result was the captured stdout, the code is `141`, or it is `255` on an SSH node. Without a usable exit code nothing changes. The task wrapper no longer replaces itself with the command, so it stays in the process group until the command ends.
- **Breaking:** `append_audit_record` is no longer exported from `ghdag.io` (it stays in `ghdag.io.audit`), and it now raises `AuditRecordError` (a `ValueError`, not an `OSError`) for an `event_type` that is not in the `audit-record` schema `enum`, or a missing or invalid `schema_version`; nothing is written then. The schema `event_type` now has an `enum` of all event types ghdag writes, and the schema refuses other types. Readers still accept old lines and unknown types. Migration: write your own records to your own file with `ghdag.io.append_jsonl`.
- A `shell` task queued through `ghdag_enqueue` no longer counts toward the circuit breaker when it ends with exit code `0` or a plain non-zero exit, and a success no longer resets the count. `ghdag_enqueue` writes `annotations._source: "mcp"` to each line; timeouts, engine and environment errors, and non-`shell` engines count as before.
- When the circuit breaker trips, the runner now waits for running and adopted tasks to finish and records their outcome before it exits, instead of leaving them behind to be run again by the next runner. It starts no new process meanwhile: a repair turn or resume fallback that would start is left for the next runner.
- **Breaking:** a failed write of a required audit record is no longer only logged. `write_audit_log`, `write_task_exit_audit` and `write_task_skipped_by_upstream_audit` raise `ghdag.io.audit.AuditWriteError` (an `OSError`) when `audit.jsonl` cannot be appended to. `exec_jsonl.append` writes the `task_enqueued` record before the lines, so a failed write queues nothing. The runner calls `on_task_start` before it starts the process; an `AuditWriteError` from it stops the launch and the runner, while other exceptions from `on_task_start` are still logged and do not stop the launch. If the process then fails to start it writes a `task_spawn_failed` record. The runner writes each done marker only after the terminal hook (`mark_done_after`), so when the terminal record fails the task has no marker, the runner stops, and the task is handled as interrupted on the next start. Hooks that write terminal records must let `AuditWriteError` propagate. Other audit records (for example `task_waiting` or `task_retry`) still only log a warning when the write fails.
- `max_retry` now takes effect: when a task ends with a retryable engine error (not a quota error) and its retry count is below `max_retry`, ghdag starts the same task again (same uuid, same `exec.jsonl` line) with the retry count raised by 1, kept in `task-counts/<uuid>.json` as `engine_retries`. The failed attempt writes no done marker, calls no `on_task_failure` hook, moves its result to `<result>.prev-<ts>` and writes one `task_retry` record; at the limit the task ends with `ENGINE_ERROR_FINAL` as before, and the hook is called once. The marker `ENGINE_ERROR` is no longer written (it is still read). Applications that enqueue such tasks again by themselves should stop doing so.
- `ghdag cleanup`, `ghdag dag cancel`, `ghdag llm --list-engines` / `--list-models` and `ghdag audit-query --correlation-id` now print one JSON value on stdout with `--json`: `cleanup` an object with the `CleanupResult` fields plus `dry_run`, `dag cancel` `{"uuid", "cancel_requested"}`, `llm --list-engines` `{"engines"}`, `llm --list-models` `{"engine", "models"}`, and `audit-query` an array of events (`[]` when none match). Output without `--json` is unchanged.
- Every record in `audit.jsonl` now has a `timestamp` in UTC (`+00:00`). Before, `timestamp` followed `tz_name` / the configured `timezone` (or machine local time) depending on the writer, and `node_drain_started`, `node_drain_resumed`, `nodes_reload_failed`, both `task_waiting` records, `circuit_breaker_tripped` and `node_unreachable` had no `timestamp`. `tz_name` is still accepted but no longer affects audit records. Code that compares `timestamp` as text across old and new lines has to parse it.
- The enqueue record in `audit.jsonl` now has `event_type: "task_enqueued"`, and the `github_rate_limit`, `vcs_commit`, `vcs_skipped`, `vcs_conflict`, `md_write` and `md_promote` records now have `schema_version: 1`; no key was removed or renamed.
- core: remove unused names with no callers
- testing: state that there is no coverage floor in T12
- dag: correct the repeat-check claim for the runner crash restart test
- readme: correct repo-root and engine-error retry descriptions
- readme: correct audit-query, schema, --json, timezone and stall guard descriptions
- readme: describe relaunch below max_retry after retryable engine errors
- io: state the enqueue record order and its leftover in append
- readme: describe audit records, gap check and required lifecycle writes
- readme: fix Engines anchor link
- readme: explain reply block, redo range, templates, labels and completion order
- readme: correct completion table for retried engine errors
- core: add timefmt as the single owner of time-to-string formatting
- core: route all time formatting through timefmt

### Fixed

- When claude prints several result events in one run, all replies are now joined (in printed order, a blank line between, empty replies left out) instead of only the last one being used. The reply block and its `status` come from the last closed block in the joined text. Token usage, session id and error still come from the last reply.
- A line in `exec.jsonl` that is valid JSON but not an object (such as `[1]` or `"x"`) no longer makes idempotency checks, `append`, `remove_by_uuids`, `remove_by_predicate` and `repair_jobs_done` fail with `AttributeError`. Such lines are skipped (kept in place with a warning by the rewriters), `validate` now reports them, and `repair` removes them.
- `ghdag metrics`, `ghdag audit-query` and `ghdag status` no longer end with a traceback when an input file is a directory, is not readable or is not valid UTF-8. They print `error[INPUT_FILE_UNREADABLE]:` with the path and a hint (a JSON `error` object with `--json`) and exit with 1. `METRICS_INVALID_DATE` now has a hint with an example date.
- A runner killed while it was starting a task no longer starts a second copy after restart. The launch is recorded in `running/<uuid>.json` before the process starts, and the process writes its own id to `running/<uuid>.pid`; a restart adopts a live process and relaunches a task that never started.
- `GitSink` no longer runs `git rebase --autostash`. When the remote has not moved it pushes without rebasing; otherwise it rebases in a temporary linked work tree and moves the branch with `git reset --keep`, so lines appended to tracked files such as `audit.jsonl` during a call are neither refused nor lost in a stash. A local change to a file that the incoming commits also change raises `GitCommandError` and stays in the work tree.
- Concurrent writers no longer lose or misplace `audit.jsonl` records during rotation. The size check, the rotation and the append run under one lock on `audit.jsonl.lock`. Two rotations in the same second create `audit.<ts>_001.jsonl` and so on, instead of overwriting.
- A task that has a done marker but no terminal record (the runner stopped between the two) now gets its `task_complete`, `task_failed` or `task_cancelled` record at the next start. `running/<uuid>.json` is now removed after the completion is applied, so the restart can find the task; in rare cases a task whose record was already written can get a second one.
- Codex output whose `model_not_found` code is inside an escaped JSON string (as codex 0.147.0 prints it) is now classified as `REJECTED` instead of unclassified.
- ci: launch pytest console script and collect full suite in affected tests stage
- tests: collect every ghdag command in a chunk and strip trailing punctuation
- llm: classify codex escaped model_not_found as REJECTED and add codex CLI fixtures
- tests: fall back to ps when /proc is unavailable in alive helper
- files: write md_append atomically and remove the dead recovery path
- dag: write the missing terminal record at restart from the done marker
- dag: pass a Path to read_done_content for type safety
- audit-query: drop gap candidates relaunched between log reads
- schemas: copy writer key sets into audit-record examples
- audit: replace empty or non-str origin values and return a dict from _origin_fields
- audit: lock rotation and append together and never overwrite rotated files
- audit: type file digest helper result as a TypedDict
- vcs: rebase in a temporary linked work tree instead of autostashing
- dag: record the launch before the task process starts so a restart finds it
- dag: narrow the optional pgid before adopting or terminating a live orphan
- audit: raise on a failed required audit write and close tasks only after their record
- audit: make AuditWriteError an OSError and stop only on audit failures
- audit: keep result unlink before the hook, restore command in finally, real-file tests
- exec-jsonl: skip JSON lines that are not objects in readers, rewriters, validate and repair
- cli: report unreadable input files in metrics, audit-query and status as coded errors
- dag: close explicit shell-engine tasks from the recorded exit code after a restart

### Removed

- **Breaking:** `md_append` no longer takes `allow_recover`, and `AppendRecoverError` (`APPEND_RECOVER_FAILED`) and `AppendStatus.RECOVERED` are removed. `md_append` now writes atomically (temp file, `fsync`, `os.replace`) and keeps the file's permission bits, so a failed write leaves the old file intact and there is nothing to recover. Migration: drop `allow_recover=` from calls, and drop `except AppendRecoverError` and comparisons with `AppendStatus.RECOVERED`.

### Added

- The `ghdag-mcp` skill, bundled at `ghdag/mcp/skills/ghdag-mcp/SKILL.md`, explains how to use the MCP tools and what to do after a timeout. `ghdag mcp` now returns `initialize` instructions that name the skill and its installed path.
- Codex CLI output fixtures under `tests/fixtures/cli_output/codex/` and a test that parses them through the codex output adapter.

### Removed

- Unused code with no callers: `SubmittedStep`, `parse_frontmatter`, `TemplateOrderBuilder.get_template_hash`, `TaskLauncher._quota_waiting_path`, `WaitQuotaParseError`, `QueueTask`, `QueueTaskStore.list_tasks` and `QueueTaskStore._done_uuids`. The `QueueTaskStore` constructor is unchanged.

### Changed

- `file_lock` (negative `timeout`), `load_engine_models` (both `config_path` and `root`), `parse_context`, and `render_template` (missing file, undefined variable) raise coded `GhdagError` subclasses with hints instead of bare built-in exceptions. Codes: `FILE_LOCK_TIMEOUT_NEGATIVE`, `LLM_MODELS_ARGUMENT_CONFLICT` (new `EngineModelsArgumentError`), `RENDER_CONTEXT_ARG_INVALID`, `INPUT_FILE_NOT_FOUND`, `TEMPLATE_UNDEFINED_VARIABLE`. Each is still an instance of the built-in type it raised before, and messages are unchanged.
- A new convention test checks that every `ghdag` command named in `README.md`, `llms.txt` and error hints exists in the CLI tree.

## 0.169.0 - 2026-12-26

### Changed

- **Breaking:** `ghdag status` and `ghdag dag recover` now derive the default pipeline state directory from `--exec-jsonl` the same way as `watch`, `trigger` and `mcp` (`<exec.jsonl parent's parent>/.pipeline-state` when it is in a `jobs` directory), instead of `.pipeline-state` under the current directory. Pass `--pipeline-state-dir .pipeline-state` to keep the old lookup. Both commands now print a `hint:` line to stderr when the resolved directory does not exist.
- **Breaking:** `python -m ghdag.cli.commands.metrics STATE_DIR` is removed. Use `ghdag metrics STATE_DIR` instead.

### Added

- `file_lock(..., timeout=...)` gives up after the timeout (`0` tries once) and raises `FileLockTimeoutError` (code `FILE_LOCK_TIMEOUT`, also a `TimeoutError`). Without `timeout` it still waits without limit.
- `ghdag metrics` summarizes `metrics.jsonl` under a state directory and is listed in `ghdag --help`.
- `GitHubClient` accepts optional `api_base` (REST base URL; GraphQL is `<api_base>/graphql`) and `sleep` (wait function for retry backoff and rate-limit waits) arguments. Defaults are unchanged: `https://api.github.com` and `time.sleep`.
- `Operation.no_cli_reason` states why an operation without a CLI command (`enqueue`, `read`) has none; the operations table test requires it.

### Fixed

- The README error-code table lists `RENDER_TEMPLATE_NOT_A_FILE` and `WORKFLOW_NOT_A_FILE`.
- `ghdag watch` without a configured repository now reports `FORGE_REPO_MISSING` with a hint instead of a traceback. The error is a `GhdagError` and still an `OSError`.
- `python -m ghdag.workflow.render` and `python -m ghdag.workflow.state_machine transition` report a directory path as `RENDER_TEMPLATE_NOT_A_FILE` and `WORKFLOW_NOT_A_FILE` instead of an `IsADirectoryError` traceback.
- `ghdag.workflow.transition` raises `TransitionRefusedError` (code `TRANSITION_REFUSED`, with a hint) instead of a bare `ValueError`. It is still a `ValueError`.

### Changed

- `read_latest_rate_limit` reads from the end of the log and stops at the first valid row, so its cost no longer grows with the log size. A line that is not valid UTF-8 is now skipped instead of raising `UnicodeDecodeError`.
- `LocalForge` counter and comment locks use `fcntl.flock` through `file_lock`, so a lock file left by a dead process no longer blocks. Lock files stay on disk after release; `ForgeLockTimeoutError` is unchanged.
- `read_metrics_records` logs one warning (path, count, first reason) when it skips unreadable rows. The returned rows are unchanged.
- Incompatible: the models file now rejects engine names under `engines` that are not registered, with `LLM_MODELS_UNKNOWN_ENGINE` and a hint (registered names, close match). Fix the misspelled name, or register the custom engine with `register_engine` in a module listed in `engine_modules` of `.ghdag/config.yml`.
- The vcs file now checks every sink for missing required keys and wrongly typed values when it loads, and reports `VCS_CONFIG_INVALID` with a hint naming `sinks.<sink>.<key>`, instead of only when that sink is requested. `push: null` now reports this error instead of an `AttributeError`.
- The four models-file structure errors (missing `engines`, `engines` not a mapping, an engine value not a list, a model id not a string) now carry a hint.
- `ENABLE_GIT` is not read; setting it is not an error. The git sink is on when the `vcs` file exists.
- ghdag does not write the `REJECTED` done marker; it is still read as a rejection.
- `ghdag dag`, `tools`, `quota` and `schema` without a subcommand now exit `2` with `error[CLI_USAGE]` and list the subcommands, instead of printing help with exit `0`. `ghdag node` lists its subcommands the same way instead of naming `node_cmd`. Hints for unrecognized arguments name the deepest command (for example `ghdag node status --help`).

### Fixed

- `GitHubClient.repo_exists` now returns `False` only on a 404 and raises the `GitHubApiError` (or subclass) for any other failure, where it used to return `False`. `repo view` and `api repos/<owner>/<name>` now report such a failure with its own error code and a hint instead of "not found".
- The models file, vcs file, `.ghdag/config.yml`, `workflow.yml`, nodes file and language pack now report `error[<code>]` with a hint instead of a traceback when the file is not valid UTF-8.
- The `shell` engine command now shell-quotes the order path, so order paths that contain spaces or quotes run as one argument.

### Removed

- **Breaking:** Removed the unused functions `ghdag.io.exec_jsonl.parse_as_dict`, `ghdag.io.audit_query.get_latest_status`, `ghdag.llm.json_extract.extract_json`, `ghdag.maintenance.validate_exec_jsonl` and `ghdag.github_client.create_github_client`. Migration: for `parse_as_dict`, build the mapping from the tasks returned by `ghdag.io.exec_jsonl.parse(text)`; for `get_latest_status`, read `status` of the last item of `read_task_exit_events(audit_path, correlation_id=...)`; for `extract_json`, use `json.loads(extract_json_text(text))`; for `validate_exec_jsonl`, use `ghdag.io.exec_jsonl.validate(path)`; for `create_github_client`, use `create_github_clients(...)[0]` or `GitHubClient(token=..., repo="owner/name")`.
- **Breaking:** Removed the unused methods `TaskQueue.remove_idempotency_for_handler`, `SessionStore.invalidate`, `SessionStore.gc`, `QuotaGate.auth_strike_count` and `LocalForge._write_pull`. Migration: read `QuotaGate.read_state()["auth_strikes"]` (a missing engine means 0) instead of `auth_strike_count`. The other four have no replacement.
- **Breaking:** `ghdag.pipeline.status.label_for_done` (also re-exported from `ghdag.ui.monitor`) and `ghdag.dag.parse_wait_quota_signal` are removed; nothing in the package called them. Use `ghdag.pipeline.status.task_status` / `ghdag.status` instead of `label_for_done`, and `ghdag.dag._util.parse_wait_reply_signal` (check `kind == "quota"`) instead of `parse_wait_quota_signal`.

### Fixed

- `GET /api/correlation-bursts` answers `400` for a non-numeric, negative or non-finite `hours` / `top_n`, and `POST /api/retry` / `POST /api/stop` answer `400 Invalid JSON` for a JSON body that is not an object, instead of dropping the connection.
- Workflow validation errors from the loader (`ghdag validate`) now print a `hint:` line with the expected shape of the key or a pointer to `ghdag schema show workflow-config`. A handler `steps` that is not a list is now reported as `WORKFLOW_INVALID` naming `steps` instead of a bogus `step[0]` error.
- `ghdag tools list` reports a `--path` that is a file as `TOOLS_PATH_NOT_A_DIRECTORY` (exit 3) instead of printing nothing, reports a tool file that fails to import as `TOOL_REGISTRY_INVALID` with the file path instead of a traceback, and every tool registry error now prints a hint.
- Ten commonly hit errors now print a `hint:` line (missing GitHub token, undetermined repository, unknown forge, missing local forge root, hooks import and class lookup failures, `status` without `--handler`/`--workflow`, invalid `audit-query --since`, and relative step `cwd` / `queue_dir`); the undetermined-repository error now has code `FORGE_REPO_MISSING` (still `GhdagError`, exit 1, same message).
- `python -m ghdag.github_cli` checks the command name before building the forge (an unknown command no longer reports a missing token) and prints every error as `error[<CODE>]:` with a `hint:` line. Usage errors exit `2`, everything else `1`. New `GitHubCliError` (`GITHUB_CLI_ERROR`, `GITHUB_CLI_JQ_MISSING`, `GITHUB_CLI_API_UNSUPPORTED`, `GITHUB_CLI_REPO_NOT_FOUND`) replaces the bare `RuntimeError` raises; `except RuntimeError` still catches it.
- `ghdag validate` given a path that is not a directory (for example a workflow file) now raises `WORKFLOWS_DIR_NOT_A_DIRECTORY` (exit 2) instead of reporting `validated 0 file(s), 0 error(s)` with exit 0.
- `ghdag run` reports a directory or unopenable `exec.jsonl` path as `EXEC_JSONL_NOT_A_FILE` / `EXEC_JSONL_UNREADABLE` instead of a traceback.
- `ghdag ui` no longer ends in a traceback for three startup failures. A missing `--repo-root` directory raises `UI_REPO_ROOT_NOT_FOUND` (exit 2), a bind failure such as a port in use raises `UI_BIND_FAILED` (exit 1), and a missing bundled static file raises `InputFileNotFoundError` (`INPUT_FILE_NOT_FOUND`, exit 3). Each prints `error[<CODE>]:` with a `hint:` line.
- Remaining bare built-in raises in the workflow loader, tool registry, `exec_jsonl`, DAG engine and `LocalForge` now use coded errors: missing paths raise `InputFileNotFoundError` (`INPUT_FILE_NOT_FOUND`), a missing `quota_state_path` raises `ConfigError` (`DAG_QUOTA_STATE_PATH_MISSING`), and lock waits raise the new `ForgeLockTimeoutError` (`FORGE_LOCK_TIMEOUT`, exit 1). Messages are unchanged except `exec_jsonl.validate`, which now uses `File not found: <path>`, and `except FileNotFoundError` / `except ValueError` / `except TimeoutError` still catch these errors.

## 0.168.0 - 2026-12-25

### Fixed

- `McpServer` no longer sends a non-object tool result as `structuredContent`, which validating clients rejected. `call_tool` may return any JSON value; it is always sent as JSON text in `content[0].text`, and `structuredContent` is included only when the value is a dict.

### Changed

- The runtime PyYAML floor is now `pyyaml>=6.0.3`, the first release with a Linux wheel for Python 3.14. CI gains a `min-deps` job that installs that exact floor and runs the tests.

### Added

- `ghdag.status.issue_statuses`: returns the status of every Issue x handler in a workflow as a `(handler, issue_number)` dict, reading `exec.jsonl` once; each value equals `issue_status` for that pair.
- Package-level exports (same objects; deep paths still work): `ghdag.EnginePausedError`; `ghdag.dag.DONE_FANOUT_CHILD_FAILED`, `DONE_RESUME_FAILED`, `DONE_RESUME_UNAVAILABLE_PREFIX` and `ENV_TASK_UUID` (the `GHDAG_TASK_UUID` environment variable name); `ghdag.pipeline.QUEUE_FILE_RE`; `ghdag.metrics.ghdag_task_records`.
- `load_engine_models(root=...)` looks up `<root>/.ghdag/` instead of the working directory; passing both `config_path` and `root` raises `TypeError`.
- `ghdag.workflow.trigger` and `TriggerResult`: a public API that dispatches one workflow handler once, with the same behaviour as `ghdag trigger`. It prints nothing and raises on errors. `.ghdag/` settings and `context_hook` resolve from the working directory at call time. `ghdag trigger` now calls it; its output and flags are unchanged.

### Removed

- **Breaking:** `find_reply_block` and `parse_reply_block` are no longer exported from `ghdag.dag`. Migration: `_, block = split_reply_block(text)` replaces `parse_reply_block(text)`; `split_reply_block(text)[1] is None` replaces `find_reply_block(text) is None`. There is no public replacement for the raw YAML body. The deep path `ghdag.core.reply_block` still works but is not a public contract.
- **Breaking:** deep import paths (`ghdag.<package>.<module>`) are no longer documented and are private. `ghdag.io.__all__` no longer lists `atomic`, `done`, `exec_jsonl`, `queue` and `redact`; the submodules stay importable. Use the package-level names:

| Old deep path | Package-level name |
|---|---|
| `ghdag.io.done.interpret_done` | `ghdag.io.interpret_done` |
| `ghdag.io.done.is_done` | `ghdag.io.is_done` |
| `ghdag.io.done.mark_done` | `ghdag.io.mark_done` |
| `ghdag.io.done.read_done_content` | `ghdag.io.read_done_content` |
| `ghdag.io.exec_jsonl.DuplicateTaskError` | `ghdag.io.DuplicateTaskError` |
| `ghdag.io.exec_jsonl.check_idempotency` | `ghdag.io.check_idempotency` |
| `ghdag.io.exec_jsonl.extract_uuid` | `ghdag.io.extract_uuid` |
| `ghdag.io.exec_jsonl.parse_idempotency_key` | `ghdag.io.parse_idempotency_key` |
| `ghdag.io.exec_jsonl.append` | `ghdag.io.append_exec_records` |
| `ghdag.io.audit.write_rate_limit_audit` | `ghdag.io.write_rate_limit_audit` |
| `ghdag.core.vocabulary.QUEUE_FILE_RE` | `ghdag.io.QUEUE_FILE_RE` |
| `ghdag.config.env.ghdag_task_records` | `ghdag.config.ghdag_task_records` |
| `ghdag.config.env.resolve_runtime_paths` | `ghdag.config.resolve_runtime_paths` |
| `ghdag.config.project.load_project_config` | `ghdag.config.load_project_config` |
| `ghdag.config.project.resolve_settings` | `ghdag.config.resolve_settings` |
| `ghdag.config.language.LanguagePack` | `ghdag.config.LanguagePack` |
| `ghdag.config.language.STATE_IDS` | `ghdag.config.STATE_IDS` |
| `ghdag.config.language.UI_KEYS` | `ghdag.config.UI_KEYS` |
| `ghdag.config.language.get_language_pack` | `ghdag.config.get_language_pack` |
| `ghdag.config.language.load_language_pack` | `ghdag.config.load_language_pack` |
| `ghdag.core.vocabulary.DONE_ORPHANED_ON_RESTART` | `ghdag.dag.DONE_ORPHANED_ON_RESTART` |
| `ghdag.core.vocabulary.DONE_REJECTED_FINAL` | `ghdag.dag.DONE_REJECTED_FINAL` |
| `ghdag.dag._nodes.pick_node` | `ghdag.dag.pick_node` |
| `ghdag.core.command.build_permission_flags` | `ghdag.pipeline.build_permission_flags` |
| `ghdag.core.command.render_exec_command` | `ghdag.pipeline.render_exec_command` |
| `ghdag.workflow.loader.collect_workflows` | `ghdag.workflow.collect_workflows` |
| `ghdag.workflow.loader.load_workflow_file` | `ghdag.workflow.load_workflow_file` |
| `ghdag.llm.adapters.failure_classification.looks_like_question` | `ghdag.llm.looks_like_question` |
| `ghdag.llm.adapters.cursor_stream.reconstruct_assistant_turns` | `ghdag.llm.reconstruct_assistant_turns` |

## 0.167.0 - 2026-12-24

### Changed

- **Breaking:** for a text with a closed reply block followed by an unclosed reply-block fence, `split_reply_block` now returns and removes the closed block (and raises `ReplyBlockError` when it is invalid) instead of returning `(text, None)`; `TaskResult.reply` and `TaskResult.body` change in the same case. `ReplyBlockError` gains a `remainder` attribute (the text without the invalid block, `None` otherwise). Migration: none unless a caller relied on `None` for such a text.
- **Breaking:** `ghdag watch`, `trigger`, `status`, `mcp` and `dag recover` now take `--pipeline-state-dir` for the pipeline state directory; `--state-dir` is rejected on them with a usage error (exit `2`). Replace `--state-dir` with `--pipeline-state-dir` on those five commands. `--state-dir` keeps meaning the queue directory on `dag cancel`, `quota` and `node`; those commands are unchanged.

### Added

- Added package-level exports for helpers that were only importable from deep modules; each is the same object as before and the deep paths still work. `ghdag.io`: `interpret_done`, `is_done`, `mark_done`, `read_done_content`, `DuplicateTaskError`, `check_idempotency`, `extract_uuid`, `parse_idempotency_key`, `append_exec_records`, `write_rate_limit_audit`, `QUEUE_FILE_RE`. `ghdag.config`: `ghdag_task_records`, `resolve_runtime_paths`, `load_project_config`, `resolve_settings`, `LanguagePack`, `STATE_IDS`, `UI_KEYS`, `get_language_pack`, `load_language_pack`. `ghdag.dag`: `DONE_ORPHANED_ON_RESTART`, `DONE_REJECTED_FINAL`, `pick_node`. `ghdag.pipeline`: `build_permission_flags`, `render_exec_command`. `ghdag.workflow`: `collect_workflows`, `load_workflow_file`. `ghdag.llm`: `looks_like_question`, `reconstruct_assistant_turns`. `ghdag.io.append_exec_records` is the package name of `ghdag.io.exec_jsonl.append`.

## 0.166.0 - 2026-12-24

### Added

- `python -m ghdag.workflow.state_machine` and `python -m ghdag.workflow.render` now report failures as `error[<CODE>]: <message>` plus a `  hint:` line on stderr, with no traceback, like the `ghdag` command. `state_machine.main` takes `argv`; a missing or invalid workflow exits `3`, bad arguments exit `2` (`CLI_USAGE`), and a refused transition exits `1`. New codes: `WORKFLOW_TRANSITIONS_MISSING`, `TRANSITION_REFUSED`, `RENDER_TEMPLATE_NOT_FOUND`, `RENDER_TEMPLATE_UNDEFINED_VARIABLE`. The `render` exit codes are unchanged.
- Added `McpServer` to `ghdag.mcp.__all__` and an `instructions` argument that `initialize` returns when set. A tool that raises a non-`GhdagError` exception now returns an `isError: true` result with code `TOOL_FAILED` instead of JSON-RPC `-32603`; unknown tool names still return `-32602`.
- Added `get_forges` (`ghdag.forge`), `file_ts` and `write_task_redo_audit` (`ghdag.io.audit`), `extract_final_text` (`ghdag.llm.adapters`), `read_ps` (`ghdag.llm.engines`), `apply_task_reports` and `build_task_view` (`ghdag.quota`), `SCHEMA_NAMES` and `load_schema` (`ghdag.schemas`) and `running_tasks` (`ghdag.status`) to their modules' `__all__`; behavior is unchanged.
- Added public read helpers for on-disk JSONL artifacts: `ghdag.io.read_audit_records`, `ghdag.io.read_latest_rate_limit` (`RateLimitSnapshot`), `ghdag.metrics.read_metrics_records`, and `ghdag.quota.read_quota_reports` (`QuotaReportLine`). `ghdag.io.append_audit_record` is now exported from `ghdag.io` as well.
- Added `ghdag.io.atomic` helpers `atomic_write_bytes`, `atomic_write_text`, `atomic_write_json`, `file_lock`, `append_jsonl` and `read_jsonl`; `SessionStore._atomic_write`, `_node_state._atomic_write_json` and `completion_facts._atomic_write_bytes` now call them (session store and node state writes also `fsync` before replace).
- Added `ghdag.operations`: a single table of CLI commands and MCP tools; the MCP tool list is built from it; `tools/list` output is unchanged.
- Added `forge`, `forge_root` and `repositories` to `.ghdag/config.yml` as fallbacks when `GHDAG_FORGE`, `GHDAG_FORGE_ROOT` and `GITHUB_REPOSITORIES` are unset; environment variables still win when set.
- `pipeline_status_from_reply_block` and `PIPELINE_WAIT_SLOT` are now exported from `ghdag.dag`; behavior is unchanged.
- `NodeState`, `audit_node_drain_started`, `audit_node_drain_resumed` and `load_nodes` are now exported from `ghdag.dag`, and the `ghdag node` commands import them from there.
- The `cursor` engine now allows `composer-2.5`; the default model stays `auto`.
- Added `ghdag.core.command.build_permission_flags(engine, permission, dangerously_skip_permissions)`, which returns the permission flags `build_llm_cmd` adds for an engine and raises `ConfigError` (`ENGINE_UNKNOWN`) for an engine that is not registered. `_build_claude_flags`, `_build_codex_flags` and `_build_cursor_flags` are no longer in the `__all__` of `ghdag.core.command` or `ghdag.llm.engines`, and `ghdag.llm.engines` no longer imports them.
- Added `SECURITY.md`, which explains how to report a vulnerability privately; README links to it.
- A test suite is included again under `tests/`, and `TESTING.md` describes what the tests pin.
- Added `ghdag.dag.request_cancel(queue_dir, uuid, *, require_running=False)`, which writes the `cancel/<uuid>` marker; `ghdag dag cancel` now calls it with `require_running=True`, and its output and errors are unchanged.
- Added a convention test that checks the property names in the bundled workflow-config, reply-block and project-config schemas against the loader key constants.
- Added bundled schemas `models-file`, `vcs-config`, `nodes-file`, `language-pack` and `quota-gate` (listed by `ghdag schema list`), the key constants `LANGUAGE_PACK_KEYS` (`ghdag.config.language`) and `QUOTA_STATE_KEYS` (`ghdag.quota`), and pairs for the new schemas in the schema-keys convention test.

### Changed

- **Breaking:** the models file and the VCS sink config now reject unknown keys. `load_engine_models` raises `ConfigLoadError` (`LLM_MODELS_UNKNOWN_KEY`) for a top-level key other than `engines` (`MODELS_FILE_KEYS` in `ghdag.llm._config`). `get_sink` validates the whole file on every call and raises `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`) for unknown top-level keys or unknown keys in any sink (`VCS_CONFIG_KEYS` / `VCS_SINK_KEYS` in `ghdag.vcs.factory`), and `ConfigError` (`VCS_CONFIG_INVALID`) when `sinks` or a `sinks.<name>` value is not a mapping. Migration: remove or correct the extra keys (check spelling against the README key tables); move data that other tools keep in the same file to a file of their own.
- **Breaking:** `load_nodes`, `ghdag run --nodes` and `ghdag node drain --nodes` now reject unknown top-level or entry keys in the nodes file with `GhdagError` (`NODES_FILE_UNKNOWN_KEY`); new constants `NODES_FILE_KEYS` / `NODE_KEYS` in `ghdag.dag._nodes`. Migration: remove or correct the extra keys (check spelling against the README key table).
- **Breaking:** `TaskResult.outcome` is now a `TaskOutcome` (a `StrEnum`, exported from `ghdag.pipeline` and `ghdag.io.done`), and `interpret_done` returns `TaskOutcome | None`. `TaskResult` built with an unknown outcome string now raises `ConfigError` (`TASK_OUTCOME_INVALID`); a valid string is converted to the member. Migration: keep comparing with the same string values, or switch to `TaskOutcome` members. Use `str(result.outcome)` before YAML output or `type(...) is str` checks.
- Internal writers, locks, and JSONL appends now use the `ghdag.io.atomic` helpers (temp files are fsynced and named `.<name>.<random>.tmp`; audit appends now take a lock), with no public API change.
- Previously silent `except` paths in `GitHubClient` ETag cache handling and post-merge branch deletion now emit log records on `ghdag.github_client`: a failed removal of an oversized ETag cache entry and a failed post-merge branch deletion are WARNING records; failed ETag temp-file cleanup and failed cache-entry touch are DEBUG records. Behavior is otherwise unchanged.
- Queue cleanup no longer calls `print()` from library code. `cleanup_queue` returns per-line `actions` and `detections` on `CleanupResult`; optional `actions` arguments on `exec_jsonl.prune`, `redo_state.remove_stale_states`, `QueueArchiver.archive_files`, `OrphanDetector.sweep` and `ExecJsonlPruner.prune` collect the same lines without printing. `ghdag cleanup` prints those lists before the summary line.
- Previously silent `except` paths in `ghdag.ui.server`, `ghdag.io.exec_jsonl`, `ghdag.io.done` and `ghdag.workflow.render` now emit log records or carry an inline reason comment. Corrupt exec.jsonl lines kept during `remove_by_predicate` / `remove_by_uuids` are WARNING records on `ghdag.io.exec_jsonl`; unreadable done markers in `load_succeeded_from_dir` are WARNING records on `ghdag.io.done`; a failed temporary render-script cleanup is a WARNING on `ghdag.workflow.render`; expected UI client disconnects are DEBUG records on `ghdag.ui.server`. Behavior is otherwise unchanged.
- DAG stream readers, orphan adoption fallbacks and process-group termination no longer swallow errors silently. Unexpected stdout/stderr read failures, `on_event` callback failures and stream reader setup errors are `logging` WARNING records on `ghdag.dag._util` and `ghdag.dag.task_launcher` (with tracebacks where useful). Invalid `timeout_sec` annotations and orphan `started_at` / quota `finish_run` failures are WARNING records on `ghdag.dag.task_launcher` and `ghdag.dag.orphans`. Denied `killpg` calls are WARNING records on `ghdag.dag._process_host`; a missing process group is still ignored. Control flow is unchanged.
- `MetricsRecorder` write failures are `logging` WARNING records on `ghdag.metrics.recorder` instead of `warnings.warn`, and a failure to write `<output>.errors.log` is an ERROR record instead of being swallowed.
- `GitHubClient` ETag cache failures and the `pr_get` truncated file list warning, and the engine isolation skip warning (`auth.json` missing), no longer print to stderr. They are now `logging` WARNING records on the `ghdag.github_client` and `ghdag.llm.engines` loggers, without the `ghdag:` / `WARN:` / `warning:` prefix, so callers can filter, route or silence them. The CLI still shows them on stderr. Behavior is otherwise unchanged.
- Audit write failures no longer print to stderr directly. `ghdag.io.audit`, `ghdag.io._rotate`, `ghdag.files.writer` and `ghdag.files.promote` now emit the same warning messages as `logging` WARNING records on their module loggers, so callers can filter, route or silence them. The failure is still swallowed and the run continues.
- `GitSink.commit()` and `GitSink.flush()` now recover from a rebase state left by an interrupted run. Before staging, a leftover `rebase-merge/` or `rebase-apply/` directory without unmerged paths is cleared with `git rebase --quit`; its autostash is kept in the stash list and not applied. `CommitResult` has two new fields, `recovered_rebase` (default `False`) and `autostash_ref` (the autostash commit SHA, default `None`), and `vcs_commit` / `vcs_skipped` / `vcs_conflict` audit records include both as keys. A leftover rebase with unmerged paths raises `GitCommandError` naming the directory and the paths, and nothing is staged, committed or pushed. Previously every later commit failed with `git rebase failed: ...`.
- The step status helpers in `ghdag.status` are now public and listed in `__all__`: `compute_step_status` (was `_step_status_core`), `read_step_records` (was `_read_step_records`) and `to_recover_status` (was `_to_recover_status`). Signatures and behavior are unchanged. The old private names were removed without aliases.
- Language pack errors from `load_language_pack` now set specific error codes (`LANGUAGE_PACK_UNREADABLE`, `LANGUAGE_PACK_UNKNOWN_KEY`, `LANGUAGE_PACK_INVALID`) and hints (listing the allowed keys for `LANGUAGE_PACK_UNKNOWN_KEY`), and every `NODES_FILE_INVALID` error from `load_nodes` now carries a hint describing the expected file or entry shape. Messages and the `GhdagError` exception class are unchanged.
- Remaining bare built-in raises now use `GhdagError` subclasses with a code and hint: a missing `md_read` / `md_append` file or `TemplateOrderBuilder` template raises the new `InputFileNotFoundError` (`INPUT_FILE_NOT_FOUND`, exit code 3), `LocalForge.graphql` raises the new `ForgeCapabilityError` (`FORGE_CAPABILITY_UNSUPPORTED`, exit code 3), an invalid `LocalForge` number raises `ConfigError` (`LOCAL_FORGE_NUMBER_INVALID`), `GitHubClient.pr_ready` raises the new `GitHubGraphQLError` (`GITHUB_GRAPHQL_ERROR`, or `GITHUB_NODE_ID_MISSING`), and a failed git command in a sink raises the new `GitCommandError` (`GIT_COMMAND_FAILED`, exported from `ghdag.vcs`). `NodeInputError` is now a `ConfigError` (`NODE_INPUT_INVALID`). Messages are unchanged, and `except FileNotFoundError` / `except NotImplementedError` / `except ValueError` / `except RuntimeError` still catch these errors.
- Engine capability and resume checks in `ghdag.llm.call` now raise the new `EngineCapabilityError` (`ENGINE_CAPABILITY_UNSUPPORTED`, exit code 3), an empty `route` raises `ConfigError` (`LLM_ROUTE_EMPTY`), `build_llm_cmd` with `sandbox="container"` raises `ConfigError` (`SANDBOX_CONTAINER_UNSUPPORTED`) and `render_exec_command` with an unknown `input_mode` raises `ConfigError` (`ENGINE_INPUT_MODE_INVALID`), each with a hint. `ghdag llm` prints `error[ENGINE_CAPABILITY_UNSUPPORTED]` instead of a traceback. Messages are unchanged, and `except NotImplementedError` / `except ValueError` still catch these errors.
- Input errors in `QuotaGate` (`report`, `clear`, `admit`) and quota report ops now raise `ConfigError` (`QUOTA_INVALID_INPUT`), `issue_status()` without `handler` / `workflow` raises `ConfigError` (`STATUS_INPUT_INVALID`), and `TaskQueue.write_order` with an empty `engine` raises `ConfigError` (`TASK_QUEUE_INPUT_INVALID`), each with a hint. `wait_result` now raises the new `TaskResultTimeoutError` (`TASK_RESULT_TIMEOUT`, exit code 1). Messages are unchanged, and `except ValueError` / `except TimeoutError` still catch these errors.
- A second `ghdag run` on a queue whose lock is held now exits with `error[RUNNER_LOCKED]` (exit code 1, JSON error object with `--json`) instead of a traceback. The new `RunnerLockedError` subclasses both `GhdagError` and `BlockingIOError`.
- `ghdag cleanup` (and `cleanup_queue`) now raise `error[QUEUE_DIR_NOT_FOUND]` and `ghdag tools list` raises `error[TOOLS_DIR_NOT_FOUND]` for a missing directory, with a hint and the JSON error object for `--json`. An invalid tool registry in `ghdag tools list` now exits 3 with `TOOL_REGISTRY_INVALID` (was 1), matching the Error Reference.
- A missing, unreadable or invalid-YAML models file now raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`, exit code 3) with a hint naming the file, so `ghdag llm --list-engines` prints `error[LLM_MODELS_CONFIG_INVALID]` instead of a traceback. `load_engine_models` no longer raises `FileNotFoundError` or `yaml.YAMLError`; catch `ConfigLoadError` (or `GhdagError` / `ValueError`) instead.
- An unreadable or invalid-YAML VCS sink config now raises `ConfigError` (`VCS_CONFIG_INVALID`) with a hint naming the file, instead of a raw `OSError` or `yaml.YAMLError`.

### Removed

- **Breaking:** `./llm-models.yml` is no longer read; when it exists and no models file is configured under `.ghdag/`, `load_engine_models` raises `ConfigError` (`LLM_MODELS_FILE_MOVED`). A `models` key in `.ghdag/config.yml` that points at a missing file now raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`) instead of falling back. Migration: move the file to `.ghdag/models.yml` (or set `models` in `.ghdag/config.yml`), and fix or delete a `models` key that points at a missing file.
- **Breaking:** `default_check_rejected` is no longer exported from `ghdag.dag`, and `write_task_exit_audit` and `TemplateOrderBuilder` are no longer exported from `ghdag.pipeline`. `from ghdag.dag import default_check_rejected`, `from ghdag.pipeline import write_task_exit_audit` and `from ghdag.pipeline import TemplateOrderBuilder` now fail. Use `InlineOrderBuilder` or `ghdag.pipeline.llm_pipeline.build_order_builders` for order builders; the two helper functions have no replacement. The definitions are unchanged.
- the `ghdag.workflow.conditional_step` module and its `python -m ghdag.workflow.conditional_step` command, with no replacement; use a workflow step with an explicit `permission` instead.
- `GHDAG_EXEC_JSONL` is no longer read; if it is set, every `ghdag` command stops with `ENV_MOVED`. Pass `ghdag status --exec-jsonl` instead of the variable. The public helper `ghdag.config.env.ghdag_exec_jsonl` was removed without a replacement.

## 0.165.2 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
