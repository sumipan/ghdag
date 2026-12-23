# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

- Input errors in `QuotaGate` (`report`, `clear`, `admit`) and quota report ops now raise `ConfigError` (`QUOTA_INVALID_INPUT`), `issue_status()` without `handler` / `workflow` raises `ConfigError` (`STATUS_INPUT_INVALID`), and `TaskQueue.write_order` with an empty `engine` raises `ConfigError` (`TASK_QUEUE_INPUT_INVALID`), each with a hint. `wait_result` now raises the new `TaskResultTimeoutError` (`TASK_RESULT_TIMEOUT`, exit code 1). Messages are unchanged, and `except ValueError` / `except TimeoutError` still catch these errors.
- A second `ghdag run` on a queue whose lock is held now exits with `error[RUNNER_LOCKED]` (exit code 1, JSON error object with `--json`) instead of a traceback. The new `RunnerLockedError` subclasses both `GhdagError` and `BlockingIOError`.
- `ghdag cleanup` (and `cleanup_queue`) now raise `error[QUEUE_DIR_NOT_FOUND]` and `ghdag tools list` raises `error[TOOLS_DIR_NOT_FOUND]` for a missing directory, with a hint and the JSON error object for `--json`. An invalid tool registry in `ghdag tools list` now exits 3 with `TOOL_REGISTRY_INVALID` (was 1), matching the Error Reference.
- A missing, unreadable or invalid-YAML models file now raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`, exit code 3) with a hint naming the file, so `ghdag llm --list-engines` prints `error[LLM_MODELS_CONFIG_INVALID]` instead of a traceback. `load_engine_models` no longer raises `FileNotFoundError` or `yaml.YAMLError`; catch `ConfigLoadError` (or `GhdagError` / `ValueError`) instead.
- An unreadable or invalid-YAML VCS sink config now raises `ConfigError` (`VCS_CONFIG_INVALID`) with a hint naming the file, instead of a raw `OSError` or `yaml.YAMLError`.

## 0.165.2 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
