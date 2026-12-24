# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

- `NodeState`, `audit_node_drain_started`, `audit_node_drain_resumed` and `load_nodes` are now exported from `ghdag.dag`, and the `ghdag node` commands import them from there.
- The `cursor` engine now allows `composer-2.5`; the default model stays `auto`.
- Added `ghdag.core.command.build_permission_flags(engine, permission, dangerously_skip_permissions)`, which returns the permission flags `build_llm_cmd` adds for an engine and raises `ConfigError` (`ENGINE_UNKNOWN`) for an engine that is not registered. `_build_claude_flags`, `_build_codex_flags` and `_build_cursor_flags` are no longer in the `__all__` of `ghdag.core.command` or `ghdag.llm.engines`, and `ghdag.llm.engines` no longer imports them.
- The step status helpers in `ghdag.status` are now public and listed in `__all__`: `compute_step_status` (was `_step_status_core`), `read_step_records` (was `_read_step_records`) and `to_recover_status` (was `_to_recover_status`). Signatures and behavior are unchanged. The old private names were removed without aliases.
- Language pack errors from `load_language_pack` now set specific error codes (`LANGUAGE_PACK_UNREADABLE`, `LANGUAGE_PACK_UNKNOWN_KEY`, `LANGUAGE_PACK_INVALID`) and hints (listing the allowed keys for `LANGUAGE_PACK_UNKNOWN_KEY`), and every `NODES_FILE_INVALID` error from `load_nodes` now carries a hint describing the expected file or entry shape. Messages and the `GhdagError` exception class are unchanged.
- Remaining bare built-in raises now use `GhdagError` subclasses with a code and hint: a missing `md_read` / `md_append` file or `TemplateOrderBuilder` template raises the new `InputFileNotFoundError` (`INPUT_FILE_NOT_FOUND`, exit code 3), `LocalForge.graphql` raises the new `ForgeCapabilityError` (`FORGE_CAPABILITY_UNSUPPORTED`, exit code 3), an invalid `LocalForge` number raises `ConfigError` (`LOCAL_FORGE_NUMBER_INVALID`), `GitHubClient.pr_ready` raises the new `GitHubGraphQLError` (`GITHUB_GRAPHQL_ERROR`, or `GITHUB_NODE_ID_MISSING`), and a failed git command in a sink raises the new `GitCommandError` (`GIT_COMMAND_FAILED`, exported from `ghdag.vcs`). `NodeInputError` is now a `ConfigError` (`NODE_INPUT_INVALID`). Messages are unchanged, and `except FileNotFoundError` / `except NotImplementedError` / `except ValueError` / `except RuntimeError` still catch these errors.
- Engine capability and resume checks in `ghdag.llm.call` now raise the new `EngineCapabilityError` (`ENGINE_CAPABILITY_UNSUPPORTED`, exit code 3), an empty `route` raises `ConfigError` (`LLM_ROUTE_EMPTY`), `build_llm_cmd` with `sandbox="container"` raises `ConfigError` (`SANDBOX_CONTAINER_UNSUPPORTED`) and `render_exec_command` with an unknown `input_mode` raises `ConfigError` (`ENGINE_INPUT_MODE_INVALID`), each with a hint. `ghdag llm` prints `error[ENGINE_CAPABILITY_UNSUPPORTED]` instead of a traceback. Messages are unchanged, and `except NotImplementedError` / `except ValueError` still catch these errors.
- Input errors in `QuotaGate` (`report`, `clear`, `admit`) and quota report ops now raise `ConfigError` (`QUOTA_INVALID_INPUT`), `issue_status()` without `handler` / `workflow` raises `ConfigError` (`STATUS_INPUT_INVALID`), and `TaskQueue.write_order` with an empty `engine` raises `ConfigError` (`TASK_QUEUE_INPUT_INVALID`), each with a hint. `wait_result` now raises the new `TaskResultTimeoutError` (`TASK_RESULT_TIMEOUT`, exit code 1). Messages are unchanged, and `except ValueError` / `except TimeoutError` still catch these errors.
- A second `ghdag run` on a queue whose lock is held now exits with `error[RUNNER_LOCKED]` (exit code 1, JSON error object with `--json`) instead of a traceback. The new `RunnerLockedError` subclasses both `GhdagError` and `BlockingIOError`.
- `ghdag cleanup` (and `cleanup_queue`) now raise `error[QUEUE_DIR_NOT_FOUND]` and `ghdag tools list` raises `error[TOOLS_DIR_NOT_FOUND]` for a missing directory, with a hint and the JSON error object for `--json`. An invalid tool registry in `ghdag tools list` now exits 3 with `TOOL_REGISTRY_INVALID` (was 1), matching the Error Reference.
- A missing, unreadable or invalid-YAML models file now raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`, exit code 3) with a hint naming the file, so `ghdag llm --list-engines` prints `error[LLM_MODELS_CONFIG_INVALID]` instead of a traceback. `load_engine_models` no longer raises `FileNotFoundError` or `yaml.YAMLError`; catch `ConfigLoadError` (or `GhdagError` / `ValueError`) instead.
- An unreadable or invalid-YAML VCS sink config now raises `ConfigError` (`VCS_CONFIG_INVALID`) with a hint naming the file, instead of a raw `OSError` or `yaml.YAMLError`.

## 0.165.2 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
