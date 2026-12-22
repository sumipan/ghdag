# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).


## [Unreleased]

- A second `ghdag run` on a queue whose lock is held now exits with `error[RUNNER_LOCKED]` (exit code 1, JSON error object with `--json`) instead of a traceback. The new `RunnerLockedError` subclasses both `GhdagError` and `BlockingIOError`.
- `ghdag cleanup` (and `cleanup_queue`) now raise `error[QUEUE_DIR_NOT_FOUND]` and `ghdag tools list` raises `error[TOOLS_DIR_NOT_FOUND]` for a missing directory, with a hint and the JSON error object for `--json`. An invalid tool registry in `ghdag tools list` now exits 3 with `TOOL_REGISTRY_INVALID` (was 1), matching the Error Reference.

## 0.165.2 - 2026-12-22

- The history of this repository starts at this version; earlier changes are not recorded here. The test suite is being rewritten and is not included yet.
