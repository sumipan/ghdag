# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

### Added

- Added `ghdag.dag.request_cancel(queue_dir, uuid, *, require_running=False)`, which writes the `cancel/<uuid>` marker; `ghdag dag cancel` now calls it with `require_running=True`, and its output and errors are unchanged.
- Added a convention test that checks the property names in the bundled workflow-config, reply-block and project-config schemas against the loader key constants.


### Changed

- **Breaking:** the models file and the VCS sink config now reject unknown keys. `load_engine_models` raises `ConfigLoadError` (`LLM_MODELS_UNKNOWN_KEY`) for a top-level key other than `engines` (`MODELS_FILE_KEYS` in `ghdag.llm._config`). `get_sink` validates the whole file on every call and raises `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`) for unknown top-level keys or unknown keys in any sink (`VCS_CONFIG_KEYS` / `VCS_SINK_KEYS` in `ghdag.vcs.factory`), and `ConfigError` (`VCS_CONFIG_INVALID`) when `sinks` or a `sinks.<name>` value is not a mapping. Migration: remove or correct the extra keys (check spelling against the README key tables); move data that other tools keep in the same file to a file of their own.
- **Breaking:** `load_nodes`, `ghdag run --nodes` and `ghdag node drain --nodes` now reject unknown top-level or entry keys in the nodes file with `GhdagError` (`NODES_FILE_UNKNOWN_KEY`); new constants `NODES_FILE_KEYS` / `NODE_KEYS` in `ghdag.dag._nodes`. Migration: remove or correct the extra keys (check spelling against the README key table).
- **Breaking:** `TaskResult.outcome` is now a `TaskOutcome` (a `StrEnum`, exported from `ghdag.pipeline` and `ghdag.io.done`), and `interpret_done` returns `TaskOutcome | None`. `TaskResult` built with an unknown outcome string now raises `ConfigError` (`TASK_OUTCOME_INVALID`); a valid string is converted to the member. Migration: keep comparing with the same string values, or switch to `TaskOutcome` members. Use `str(result.outcome)` before YAML output or `type(...) is str` checks.


### Removed

- **Breaking:** `./llm-models.yml` is no longer read; when it exists and no models file is configured under `.ghdag/`, `load_engine_models` raises `ConfigError` (`LLM_MODELS_FILE_MOVED`). A `models` key in `.ghdag/config.yml` that points at a missing file now raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`) instead of falling back. Migration: move the file to `.ghdag/models.yml` (or set `models` in `.ghdag/config.yml`), and fix or delete a `models` key that points at a missing file.
- **Breaking:** `default_check_rejected` is no longer exported from `ghdag.dag`, and `write_task_exit_audit` and `TemplateOrderBuilder` are no longer exported from `ghdag.pipeline`. `from ghdag.dag import default_check_rejected`, `from ghdag.pipeline import write_task_exit_audit` and `from ghdag.pipeline import TemplateOrderBuilder` now fail. Use `InlineOrderBuilder` or `ghdag.pipeline.llm_pipeline.build_order_builders` for order builders; the two helper functions have no replacement. The definitions are unchanged.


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

### Changed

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

- the `ghdag.workflow.conditional_step` module and its `python -m ghdag.workflow.conditional_step` command, with no replacement; use a workflow step with an explicit `permission` instead.
- `GHDAG_EXEC_JSONL` is no longer read; if it is set, every `ghdag` command stops with `ENV_MOVED`. Pass `ghdag status --exec-jsonl` instead of the variable. The public helper `ghdag.config.env.ghdag_exec_jsonl` was removed without a replacement.

## 0.165.2 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
