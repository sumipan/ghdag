# ghdag

ghdag is a local workflow foundation for agent work. It does three things, and only these three:

- **Intake** — turn a request into queued tasks. `ghdag watch` polls labelled Issues (GitHub, or a file-backed `LocalForge`), `ghdag trigger` dispatches one Issue, and the MCP tool `ghdag_enqueue` accepts tasks from an agent. All of them append lines to `exec.jsonl`.
- **Execution** — `ghdag run` reads `exec.jsonl` and starts each task on your machine once its dependencies have succeeded. Tasks are local engine CLIs (`claude`, `cursor-agent`, `codex`, `gemini`) or `bash`.
- **Recording** — every task leaves a `done/<uuid>` marker, lifecycle events in `audit.jsonl`, and a result file, so a run can be inspected and recovered after the fact. ([Guarantees and limits](#guarantees-and-limits))

Intake and execution are separate processes that share nothing but files on disk. There is no server, no hosted runner and no database: coordination is the queue file, a few runtime directories and `fcntl` locks.

## Status

![stability](https://img.shields.io/badge/stability-pre--1.0-orange)
[![version](https://img.shields.io/github/v/tag/sumipan/ghdag?sort=semver&label=version)](https://github.com/sumipan/ghdag/releases)
![python](https://img.shields.io/badge/python-%3E%3D3.14-blue)
![license](https://img.shields.io/badge/license-MIT-green)

| Item | Value |
|---|---|
| Releases | Git tags `vX.Y.Z`, listed on [GitHub releases](https://github.com/sumipan/ghdag/releases) |
| Stability | pre-1.0 (`0.Y.Z`): public symbols, CLI options and file formats may change in any minor release |
| Python | `>=3.14` (classifiers: 3.14, 3.15) |
| Platform | POSIX (`fcntl` locks, process groups) |
| License | MIT (SPDX: `MIT`) |

[llms.txt](./llms.txt) is a short overview for LLM readers. [TESTING.md](./TESTING.md) describes what the tests pin. [CHANGELOG.md](./CHANGELOG.md) lists every release. [SECURITY.md](./SECURITY.md) explains how to report a vulnerability privately.

## Installation

Prerequisites:

- Python 3.14 or newer on a POSIX system.
- For LLM steps, the engine CLI on `PATH`: `claude`, `cursor-agent`, `codex` or `gemini`. Shell steps need only `bash`.
- `git` for `ghdag.vcs` sinks and for `LocalForge`. `docker` only when a permission uses `sandbox="container"`.

Install a release tag from GitHub. Replace `<tag>` with a tag from [GitHub releases](https://github.com/sumipan/ghdag/releases) (for example the latest one):

```bash
pip install "git+https://github.com/sumipan/ghdag.git@<tag>"
ghdag version
```

Install from a checkout with the development tools:

```bash
git clone https://github.com/sumipan/ghdag.git
cd ghdag
pip install -e ".[dev]"
```

| Item | Value |
|---|---|
| Console script | `ghdag` -> `ghdag.cli:main` (also `python -m ghdag`) |
| Runtime dependencies | `pyyaml>=6.0.3` |
| `dev` extra | `pytest>=7.0.0`, `pytest-timeout>=2.3.1`, `pytest-cov>=4.0.0`, `mypy>=1.10.0`, `ruff>=0.4.0`, `import-linter>=2.0`, `types-PyYAML>=6.0`, `jsonschema>=4.0` |
| Package data | `ghdag/py.typed`, `ghdag/ui/static/*` |

GitHub access uses the standard library (`urllib`). ghdag needs neither `requests` nor the `gh` CLI.

## Quick Start

### End to end without GitHub

This script needs no token. It uses `GHDAG_FORGE=local` with a throwaway git checkout as the forge, defines a one-step shell workflow, creates a labelled Issue, enqueues it with `ghdag watch --once`, and lets a background `ghdag run` execute it.

<!-- ghdag-localforge-quick-start -->
```bash
set -euo pipefail
unset GITHUB_TOKEN GH_TOKEN GITHUB_REPOSITORIES
ROOT="${GHDAG_QUICKSTART_WORKDIR:-$(mktemp -d)}"
cd "$ROOT"
export GHDAG_FORGE=local
export GHDAG_FORGE_ROOT="$ROOT"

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

### Run a queue file directly

Each line of `exec.jsonl` is one task; `depends` lists the UUIDs of upstream tasks.

```bash
mkdir -p jobs
cat > jobs/exec.jsonl <<'EOF'
{"uuid":"demo-0001","command":"echo hello from ghdag","depends":[]}
{"uuid":"demo-0002","command":"echo second","depends":["demo-0001"]}
EOF
ghdag run jobs/exec.jsonl   # long-running; stop with Ctrl-C (SIGINT) or SIGTERM
```

`demo-0002` starts only after `demo-0001` succeeds. The runner keeps watching the file, so lines appended later run without a restart.

### Dispatch from GitHub Issue labels

`workflows/sample-pipeline/workflow.yml`:

```yaml
name: sample-pipeline
triggers:
  - label: "pipeline:develop-ready"
    handler: impl
handlers:
  impl:
    steps:
      - template: impl
        model: claude-sonnet-4-6
polling_interval: 30
```

Each step `template` must exist as `<template_dir>/<template>.md`. This example sets no `template_dir`, so the template is `workflows/sample-pipeline/impl.md`; that file is the order text handed to the engine.

```bash
export GITHUB_TOKEN="<token>"            # or GH_TOKEN
export GITHUB_REPOSITORIES="owner/repo"
ghdag validate workflows
ghdag watch workflows --exec-jsonl jobs/exec.jsonl --once
ghdag status --issue 12 --handler impl --workflow sample-pipeline
```

`watch` appends the steps of every Issue labelled `pipeline:develop-ready` to `jobs/exec.jsonl`; a running `ghdag run jobs/exec.jsonl` executes them.

### Call an engine from Python

`validate_engine_model` checks an engine / model pair without launching anything (the same check `ghdag llm` uses):

```python
from ghdag.llm import validate_engine_model

model = validate_engine_model("claude", None)
assert model
```

`ghdag.llm.call(prompt, route=[("claude", None)])` runs the prompt and returns an `LLMResult`. The same call from the shell:

```bash
ghdag llm --engine claude --permission text_only "Summarize this repo in one line."
```

### Commit owned paths through a git sink

`LocalGitSink.create` builds a throwaway bare remote plus a clone, which is handy for trying the sink:

```python
from pathlib import Path
from tempfile import mkdtemp

from ghdag.vcs import LocalGitSink

sink = LocalGitSink.create(Path(mkdtemp()), owner="host", allow_prefixes=["notes/"])
(sink.repo_root / "notes").mkdir()
(sink.repo_root / "notes" / "entry.md").write_text("entry\n", encoding="utf-8")

result = sink.commit(["notes/entry.md"], "host(notes): add entry")
print(result.committed, result.pushed, result.sha)
```

In production, use `ghdag.vcs.get_sink(name)` with a [VCS sink config](#vcs-sink-config-vcsyml).

## CLI Reference

Global options: `--verbose` / `-v` (DEBUG logging) and `--quiet` / `-q` (WARNING and above).

Every leaf command accepts `--json`. With `--json`, success is one JSON object or array on stdout, and a `GhdagError` is one line on stdout: `{"error": {"code", "message", "hint", "exit_code"}}`. Without it, errors go to stderr as `error[<CODE>]: <message>`, followed by `  hint: <hint>` when there is one. Either way the process exits with the exception's `exit_code` (see [Error Reference](#error-reference)).

### Commands

| Command | Description |
|---|---|
| `ghdag run` | Execute `exec.jsonl` with `DagEngine` (long-running) |
| `ghdag watch` | Poll Issues and enqueue the handlers their labels trigger |
| `ghdag trigger` | Enqueue one handler for one Issue (one-shot) |
| `ghdag status` | Show the step states of an Issue run and / or the running tasks |
| `ghdag validate` | Validate every workflow YAML file in a directory |
| `ghdag llm` | One-shot engine call without a workflow |
| `ghdag mcp` | Run the stdio MCP server |
| `ghdag ui` | Serve the Web UI dashboard (HTTP + SSE) |
| `ghdag cleanup` | Archive completed and orphaned queue tasks |
| `ghdag audit-query` | Query `audit.jsonl` by correlation ID, or detect correlation-ID bursts |
| `ghdag version` | Print the installed version |
| `ghdag dag` | Group: `recover`, `cancel` |
| `ghdag dag recover` | Reset the failed and pending steps of a handler run so they run again |
| `ghdag dag cancel` | Request cancellation of a running task |
| `ghdag quota` | Group: `report`, `clear`, `drain`, `resume`, `status`, `probe` |
| `ghdag quota report` | Report an engine as `available` or `paused` |
| `ghdag quota clear` | Clear the quota state of an engine |
| `ghdag quota drain` | Stop new launches for an engine |
| `ghdag quota resume` | Take an engine out of drain mode |
| `ghdag quota status` | Print a per-engine quota / drain / queue snapshot as JSON |
| `ghdag quota probe` | Probe engine quota usage via a minimal LLM call and record windows in the quota gate |
| `ghdag node` | Group: `drain`, `resume`, `status` |
| `ghdag node drain` | Exclude a node from new task launches |
| `ghdag node resume` | Allow a drained node to receive tasks again |
| `ghdag node status` | Show drained and unreachable nodes |
| `ghdag schema` | Group: `list`, `show` |
| `ghdag schema list` | List the bundled JSON Schema names |
| `ghdag schema show` | Print one bundled JSON Schema |
| `ghdag tools` | Group: `list` |
| `ghdag tools list` | List the tool definitions found in a directory |

### Arguments and defaults

`--json` is omitted from the rows.

| Command | Arguments (defaults) |
|---|---|
| `run` | `exec_jsonl`; `--interval-sec SEC` (`1.0`); `--task-timeout SEC` (no limit); `--max-concurrency N` (unlimited); `--quota-state-path PATH` (`<exec.jsonl parent>/quota-gate.json`); `--hooks MODULE` (repeatable; `AuditHooks` when omitted); `--nodes PATH` (YAML file of [execution nodes](#execution-nodes); none by default); `--no-recorder` (do not install the built-in audit / metrics recorder that is used when `--hooks` is omitted) |
| `watch` | `workflows_dir`; `--interval-sec SEC` (`30`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--once`; `--pause-file PATH` (disabled); `--pipeline-state-dir PATH` (`<exec.jsonl parent's parent>/.pipeline-state`) |
| `trigger` | `issue_number`; `--handler NAME` (required); `--workflows-dir PATH` (`workflows`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--workflow NAME` (auto-detected when the directory has one workflow); `--redispatch`; `--reason TEXT`; `--pipeline-state-dir PATH` (as `watch`) |
| `status` | `--issue N` and / or `--running` (at least one); `--handler NAME` and `--workflow NAME` (both required with `--issue`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--pipeline-state-dir PATH` (`.pipeline-state`); `--done-dir PATH` / `--running-dir PATH` (`<exec.jsonl parent>/done` / `running`); `--audit-path PATH` (optional; adds `started_at` / `elapsed_sec` to completed steps) |
| `validate` | `workflows_dir` |
| `llm` | `[prompt]` (stdin when omitted); `--engine` / `-e` (`claude`); `--model` / `-m` (engine default); `--timeout-sec SEC` (no limit); `--permission {text_only,json_only,web_research,dangerous_full_access,readonly_observe}`; `--stdin` (also pipe stdin to the engine); `--list-engines`; `--list-models`; `--audit-path PATH` (`audit_path` in `.ghdag/config.yml`; no audit when unset); `--correlation-id ID`; `--request-id ID` |
| `mcp` | `--repo-root PATH` (`.`); `--exec-jsonl PATH` (`jobs/exec.jsonl` under the repo root); `--pipeline-state-dir PATH` (derived as for `watch`); `--read-path PATH` (repeatable; repo-relative allowlist for `ghdag_read`) |
| `ui` | `--repo-root PATH` (`.`); `--host HOST` (`127.0.0.1`); `--port PORT` (`8080`); `--interval-sec SEC` (SSE poll, `3.0`); `--max-visible N` (`30`) |
| `cleanup` | `repo_root`; `--dry-run`; `--cutoff-days N` (`1`); `--orphan-days N` (`7`); `--auto-repair` (fix orphan and dead entries; detect-only by default) |
| `audit-query` | `--correlation-id ID`; `--burst-detect` (exit `1` when a burst is found); `--since ISO8601` (correlation-ID mode only); `--audit-path PATH` (`audit_path` in `.ghdag/config.yml`, else `jobs/audit.jsonl`); `--window-sec SEC` (`600`); `--threshold N` (`10`) |
| `version` | none |
| `dag recover` | `--issue N` (required); `--handler NAME` (required); `--from STEP` (only this step and its downstream steps); `--dry-run`; `--keep-results`; `--workflows-dir PATH` (`workflows`); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--workflow NAME` (auto-detected); `--pipeline-state-dir PATH` (`.pipeline-state`) |
| `dag cancel` | `uuid`; `--state-dir DIR` (`jobs`) |
| `quota report` | `engine`; `--status {available,paused}` (required); `--observed-at ISO8601` (required, with timezone); `--resume-at ISO8601`; `--reason TEXT`; `--state-dir DIR` (`jobs`; contains `quota-gate.json`) |
| `quota clear` | `engine`; `--observed-at ISO8601` (required); `--state-dir DIR` (as above) |
| `quota drain` | `engine`; `--reason TEXT`; `--state-dir DIR` (as above) |
| `quota resume` | `engine`; `--state-dir DIR` (as above) |
| `quota status` | `--state-dir DIR` (as above); `--exec-jsonl PATH` (`jobs/exec.jsonl`); `--done-dir PATH` (`<exec.jsonl parent>/done`) |
| `quota probe` | `engine`; `--model MODEL` (probe-specific default); `--timeout SEC` (`120`); `--state-dir DIR` (as above) |
| `node drain` | `name`; `--nodes PATH` (required; the name must be defined there); `--reason TEXT`; `--state-dir DIR` (`jobs`; contains `node-drain.json`) |
| `node resume` | `name`; `--state-dir DIR` (as above) |
| `node status` | `--state-dir DIR` (as above) |
| `schema list` | none |
| `schema show` | `name` (logical name without `.schema.json`) |
| `tools list` | `--path PATH` (required) |

### Behavior notes

| Topic | Behavior |
|---|---|
| Working directory of tasks | `ghdag run` starts tasks with `cwd` set to the parent of the directory that holds `exec.jsonl` (for `jobs/exec.jsonl`, the repository root) |
| One runner per queue | `DagEngine` holds `<queue dir>/.ghdag.lock`; a second runner on the same queue logs "Another DagEngine is already running", then exits with `error[RUNNER_LOCKED]: ...` (or the JSON error object with `--json`) and exit code 1 |
| `run --hooks` | Each module is imported with the current directory on `sys.path` and supplies `HOOKS_CLASS`, or else its first public class with `on_task_success`. Several modules are chained in order: lifecycle methods call every hook, and `check_promote_target` uses the first non-`None` return. Hooks cannot change how a task is closed; see [Reply block](#runner-lifecycle). A failed import raises `HOOKS_IMPORT_FAILED`; a missing hook class raises `HOOKS_CLASS_NOT_FOUND`. A missing `exec.jsonl` raises `EXEC_JSONL_NOT_FOUND`, a directory or other non-regular file raises `EXEC_JSONL_NOT_A_FILE`, and a file that cannot be opened raises `EXEC_JSONL_UNREADABLE`, all before the runner starts |
| `watch` and rate limits | `watch` never sleeps on a rate limit. After a `RateLimitError` it skips polls until the reset time (log: `rate limited: skip poll until <ISO8601>`), and it doubles the polling interval while the remaining quota is low. Pause-file checks and workflow hot reload keep running |
| `trigger --redispatch` | Increments the handler generation and starts a new run, for when `dag recover` is not possible; `--reason` is written to `audit.jsonl` |
| `dag recover` | Clears the done markers of failed and pending steps so the runner runs them again; running steps are left alone. Existing result files are first moved to `<result>.prev-<timestamp>` unless `--keep-results` is given |
| `dag cancel` | Creates `cancel/<uuid>` only when `running/<uuid>.json` exists (or the task is a waiting exclusive gate); otherwise raises `GhdagError` with `code="TASK_NOT_RUNNING"` (`error[TASK_NOT_RUNNING]: ...` on stderr, or JSON with `--json`). The CLI never signals a process: the runner sees the marker, stops the task's process group and writes `CANCELLED` |
| `llm` exit codes | Exits with the engine's exit code; `124` on timeout (partial output is printed), `127` when the engine binary is missing, `126` when it is not executable |
| `validate` | Exits `3` when one or more workflow files fail validation, `2` when the directory does not exist or the path is not a directory |
| `ui` start-up | Loads the language pack before binding, so an invalid [`language.yml`](#language-pack-languageyml) fails the command. `.ghdag/` is read from the process working directory, not from `--repo-root` |
| Failed `shell` tasks | A non-zero `shell` task writes its stdout (stderr merged) plus a final `EXIT_CODE: <n>` line to its result file; the done marker keeps the exit code |

### Module entry points

| Command | Purpose |
|---|---|
| `python -m ghdag.github_cli <command> ...` | `gh`-style client over `get_forge()`: `issue {view,edit,comment,close,create}`, `pr {list,view,edit,diff,create,merge,checks,ready}`, `run {view,rerun}`, `repo view`, `api`. Command names are checked before the forge is built. Every error is printed as `error[<CODE>]:` with a `hint:` line when there is one; usage errors (unknown arguments, unknown or missing commands or subcommands) exit `2` and all other errors exit `1`. `issue create`, `issue edit` and `pr create` accept `--body-file` |
| `python -m ghdag.workflow.state_machine transition --workflow YAML ISSUE TARGET_LABEL` | Check a label transition against the workflow's `transitions` / `reset_label` and apply it. Exits `0`, `1` (`TRANSITION_REFUSED`), `2` (`CLI_USAGE`), `3` (missing or invalid workflow, no `transitions`), or the `exit_code` of a forge `GhdagError`; errors print `error[<CODE>]:` and a `hint:` line |
| `python -m ghdag.workflow.render TEMPLATE [key=value ...]` | Expand a `render: live` template at run time and run it with `bash -o pipefail` Exits `0`, `2` (usage and template errors, printed as `error[<CODE>]:` and a `hint:` line), otherwise the bash exit code |

## Public API

Supported import paths are `ghdag` and one-segment `ghdag.<package>`. Deeper paths (`ghdag.<package>.<module>`) are implementation detail and may change without notice; deeper paths are private, are not documented here, and may change in any release. Names starting with `_` are private.

The top-level package exports `GhdagError` (the base class of every ghdag domain error) and `EnginePausedError`, plus `ghdag.__version__` (`"unknown"` when the distribution is not installed).

### Package `__all__`

| Package | Public symbols |
|---|---|
| `ghdag` | `GhdagError`, `EnginePausedError` |
| `ghdag.cli` | `main` |
| `ghdag.config` | `LanguagePack`, `STATE_IDS`, `UI_KEYS`, `get_language_pack`, `ghdag_task_records`, `load_language_pack`, `load_project_config`, `resolve_runtime_paths`, `resolve_settings` |
| `ghdag.dag` | `AuditHooks`, `DagConfig`, `DagEngine`, `DagHooks`, `DONE_SUCCESS`, `FanOutSpec`, `NodeState`, `PIPELINE_REPLY_BLOCK_FAILED`, `PIPELINE_WAIT_QUOTA`, `PIPELINE_WAIT_SLOT`, `REPLY_BLOCK_INFO`, `ReplyBlockError`, `Task`, `WaitQuotaSignal`, `audit_node_drain_resumed`, `audit_node_drain_started`, `execute_recover`, `load_nodes`, `split_reply_block`, `parse_fanout_spec`, `parse_wait_quota_signal`, `pipeline_status_from_reply_block`, `plan_recover`, `request_cancel`, `running_uuids_from_queue_dir`, `DONE_ORPHANED_ON_RESTART`, `DONE_REJECTED_FINAL`, `DONE_FANOUT_CHILD_FAILED`, `DONE_RESUME_FAILED`, `DONE_RESUME_UNAVAILABLE_PREFIX`, `ENV_TASK_UUID`, `pick_node` |
| `ghdag.files` | `md_read`, `md_write` |
| `ghdag.forge` | `ForgePort`, `GitHubApiError`, `GitHubClient`, `LocalForge`, `get_forge`, `get_forges` |
| `ghdag.io` | `append_audit_record`, `append_jsonl`, `atomic_write_bytes`, `atomic_write_json`, `atomic_write_text`, `file_lock`, `RateLimitSnapshot`, `read_audit_records`, `read_jsonl`, `read_latest_rate_limit`, `append_exec_records`, `check_idempotency`, `DuplicateTaskError`, `extract_uuid`, `interpret_done`, `is_done`, `mark_done`, `parse_idempotency_key`, `QUEUE_FILE_RE`, `read_done_content`, `write_rate_limit_audit` |
| `ghdag.llm` | `ENGINE_DEFAULTS`, `ENGINE_SPECS`, `EngineError`, `EngineErrorKind`, `EngineModelError`, `EngineCapabilityError`, `EngineOutputAdapter`, `EngineSpec`, `InputMode`, `PERMISSIONS`, `PromptFlag`, `classify_common_failure`, `container_prefix`, `register_engine`, `supports_capability`, `Permission`, `LLMResult`, `SessionRecord`, `TEXT_ONLY`, `DANGEROUS_FULL_ACCESS`, `call`, `list_engines`, `validate_engine_model`, `looks_like_question`, `reconstruct_assistant_turns` |
| `ghdag.mcp` | `McpServer` |
| `ghdag.metrics` | `FailureClass`, `MetricsRecorder`, `QuotaWindow`, `read_metrics_records`, `TaskMetrics`, `TokenUsage`, `ghdag_task_records` |
| `ghdag.pipeline` | `AuditContext`, `TaskQueue`, `OrderBuilder`, `InlineOrderBuilder`, `TemplateVariableError`, `get_command_adapter`, `TaskResult`, `TaskOutcome`, `read_result`, `wait_result`, `build_permission_flags`, `render_exec_command`, `QUEUE_FILE_RE` |
| `ghdag.quota` | `QuotaGate`, `QuotaSnapshot`, `EngineQuotaState`, `EngineUsage`, `AdmissionDecision`, `QuotaReportLine`, `read_quota_reports`, `task_quota`, `apply_task_reports`, `build_task_view` |
| `ghdag.status` | `EXCLUSIVE_STATE_FILE`, `StepStatus`, `compute_step_status`, `issue_status`, `issue_statuses`, `read_exclusive_gate`, `read_step_records`, `to_recover_status`, `running_tasks` |
| `ghdag.tool` | `ToolDef` |
| `ghdag.vcs` | `CommitResult`, `ConflictError`, `GitCommandError`, `LocalGitSink`, `NullSink`, `OwnershipError`, `get_sink`, `git_enabled` |
| `ghdag.workflow` | `HandlerConfig`, `StepConfig`, `TriggerConfig`, `WorkflowConfig`, `load_workflows`, `WorkflowDispatcher`, `transition`, `collect_workflows`, `load_workflow_file`, `trigger`, `TriggerResult` |

`ghdag.io` exports atomic writes (`atomic_write_bytes`, `atomic_write_text`, `atomic_write_json`), `file_lock`, `append_jsonl` / `read_jsonl`, `append_audit_record`, `read_audit_records` / `read_latest_rate_limit`, done markers (`interpret_done`, `is_done`, `mark_done`, `read_done_content`) and exec.jsonl helpers (`append_exec_records`, `check_idempotency`, `extract_uuid`, `parse_idempotency_key`, `DuplicateTaskError`).

### Key signatures

Intake:

| Callable | Signature |
|---|---|
| `ghdag.workflow.load_workflows` | `(directory) -> list[WorkflowConfig]` |
| `ghdag.workflow.WorkflowDispatcher` | `(workflows, github_client, task_queue, queue_dir="queue", pause_file=None, workflows_dir=None)`; `github_client` is one `GitHubIssuePort` or a list of them |
| `ghdag.workflow.trigger` | `(issue_number, handler, *, workflows_dir, exec_jsonl_path, workflow=None, state_dir=None, redispatch=False, reason=None, forge=None) -> TriggerResult`; dispatches one handler once, like `ghdag trigger`. `TriggerResult` has `status` (`dispatched`, `skipped` or `reset`), `reason` (`str \| None`), `exec_line_count`, `handler` and `workflow`. It prints nothing to stdout and never exits; errors raise `GhdagError` subclasses. `.ghdag/` settings and the handler's `context_hook` resolve from the working directory at call time |
| `ghdag.pipeline.TaskQueue` | `(state_dir, exec_jsonl_path, *, queue_dir="queue", order_builder=None, order_builders=None, timezone=None)`; `timezone` is the IANA name used for order / result file name timestamps (`None` = machine local time). Also `TaskQueue.from_repo_root(repo_root, **kwargs)` |
| `TaskQueue.enqueue` | `(steps, base_context, *, idempotency_key=None, audit_context, metadata=None, order_builder=None) -> list[str]`; returns the task UUIDs |
| `TaskQueue.enqueue_records` | `(records, audit_context=None) -> None`; appends pre-built exec records |
| `TaskQueue.write_order` | `(ts, order_uuid, content, queue_dir, engine="claude", order_footer_fn=None) -> str` |
| `TaskQueue.set_order_builders` | `(mapping) -> None`; replaces the per-workflow builders |
| `ghdag.forge.get_forge` | `(repo=None) -> ForgePort` |
| `ghdag.forge.GitHubClient` | `(token=None, repo=None, etag_cache_path=None, rate_limit_max_wait_sec=None, api_base=None, sleep=None)`; `api_base` is the REST base URL (GraphQL is `<api_base>/graphql`, default `https://api.github.com`), `sleep` is the wait function used for retry backoff and rate-limit waits (default `time.sleep`) |
| `ghdag.forge.LocalForge` | `(root, *, repo="local/forge", checks_command=None)` |

Execution and inspection:

| Callable | Signature |
|---|---|
| `ghdag.dag.DagEngine` | `(config: DagConfig, hooks: DagHooks \| None = None)`; `.run()` blocks until shutdown |
| `ghdag.pipeline.TaskOutcome` | `StrEnum` with the values `success`, `rejected`, `empty_result`, `engine_error`, `failed_exit` and `other` |
| `ghdag.pipeline.wait_result` | `(exec_done_dir, jobs_dir, uuid, *, timeout) -> TaskResult`; waits for the done marker and raises `TaskResultTimeoutError` (a `TimeoutError`) after `timeout` seconds; `TaskResult.outcome` is a `TaskOutcome` |
| `ghdag.pipeline.read_result` | `(exec_done_dir, jobs_dir, uuid) -> TaskResult \| None`; never waits, and returns `None` while there is no done marker; `TaskResult.outcome` is a `TaskOutcome` |
| `ghdag.dag.split_reply_block` | `(text) -> tuple[str, ReplyBlock \| None]`; the text without its last reply block, and that block. Without a closed block it returns `(text, None)`; a closed block followed by an unclosed reply-block fence is returned and removed (the unclosed fence stays in the text); an invalid block raises `ReplyBlockError` whose `remainder` attribute holds the text without that block |
| `ghdag.dag.pipeline_status_from_reply_block` | `(block: ReplyBlock) -> str \| None`; `ok` -> the block code, `rejected` -> `None`, `wait_quota` -> `PIPELINE_WAIT_QUOTA`, `wait_slot` -> `PIPELINE_WAIT_SLOT`, otherwise `<code>_FAILED` (`REPLY_FAILED` without a code) |
| `ghdag.dag.plan_recover` | `(*, state_dir, exec_jsonl_path, workflow_name, handler_name, issue_number, queue_dir, done_dir, from_step=None, running_uuids=None) -> RecoverPlan` |
| `ghdag.dag.request_cancel` | `(queue_dir, uuid, *, require_running=False) -> Path`; writes the empty `cancel/<uuid>` marker without checking state. With `require_running=True` it raises `GhdagError` (`TASK_NOT_RUNNING`) unless the task is running or the waiting exclusive gate, like `ghdag dag cancel` |
| `ghdag.dag.execute_recover` | `(plan, *, queue_dir, done_dir, dry_run=False, running_uuids=None, keep_results=False, now=None) -> RecoverResult` |
| `ghdag.status.issue_status` | `(issue_number, *, handler=None, workflow=None, exec_jsonl_path, state_dir, done_dir, running_uuids=None, audit_path=None, running_dir=None) -> IssueStatus` |
| `ghdag.status.issue_statuses` | `(*, workflow, exec_jsonl_path, state_dir, done_dir, running_uuids=None, audit_path=None, running_dir=None) -> dict[tuple[str, int], IssueStatus]`; the key is `(handler, issue_number)`, and each value equals `issue_status` for that pair |
| `ghdag.status.running_tasks` | `(running_dir) -> list[RunningTask]` |
| `ghdag.status.read_exclusive_gate` | `(queue_dir) -> tuple[str, str] \| None`; the `(uuid, state)` of the exclusive gate, `None` when `exclusive.json` is absent or invalid |
| `ghdag.status.compute_step_status` | `(uuid, done_dir, *, depends=None, running_uuids=None, deferred_uuids=None) -> str` |
| `ghdag.status.read_step_records` | `(*, state_dir, exec_jsonl_path, workflow_name, handler_name, issue_number, done_dir, running_uuids=None) -> tuple[int, str, list]` |
| `ghdag.status.to_recover_status` | `(core_status) -> str` |
| `ghdag.quota.QuotaGate` | `(state_path, audit_path=None, pause_ttl_seconds=3600, limits=None)`; methods `report`, `clear`, `drain`, `resume`, `admit`, `begin_run`, `finish_run`, `refresh`, `snapshot`, `observe` |
| `ghdag.io.append_audit_record` | `(audit_path, record) -> None`; rotates when large, redacts strings, then appends one JSON line |
| `ghdag.io.read_audit_records` | `(audit_path, *, event_type=None) -> list[dict]`; chronological order across rotated files |
| `ghdag.io.read_latest_rate_limit` | `(audit_path) -> RateLimitSnapshot \| None` |
| `ghdag.mcp.McpServer` | `(tools, *, name="ghdag", version=<package version>, instructions=None)`; `tools` needs `list_tools()` and `call_tool(name, arguments)`; `instructions` is returned by `initialize` when set; `call_tool` may return any JSON value, which is always sent as JSON text in `content[0].text`, and `structuredContent` is included only when the value is a dict |
| `ghdag.metrics.read_metrics_records` | `(path) -> list[TaskMetrics]` |
| `ghdag.quota.read_quota_reports` | `(path) -> list[QuotaReportLine]` |

Engines:

| Callable | Signature |
|---|---|
| `ghdag.llm.call` | `(prompt, *, route, timeout=None, stdin_text=None, cwd=None, permission=TEXT_ONLY, resume_session_id=None, isolation=None, permission_overrides=None, quota_gate=None, additional_tags=None) -> LLMResult`; `route` is an ordered list of `(engine, model)` pairs, and `model=None` selects the engine default |
| `ghdag.llm.validate_engine_model` | `(engine, model) -> str`; returns the resolved model or raises `EngineModelError` |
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
| `GitSink.commit` | `(paths, message, *, trailers=None) -> CommitResult`; `GitSink.flush() -> CommitResult`. `NullSink` has the same two methods and always returns `skipped=True` |

Top-level modules without `__all__`:

| Module | Names |
|---|---|
| `ghdag.maintenance` | `validate_exec_jsonl(exec_jsonl_path)`, `repair_exec_jsonl(exec_jsonl_path, *, dry_run=False)`, `repair_jobs_done(exec_jsonl_path, done_dir, *, dry_run=False)` |
| `ghdag.github_client` | `create_github_client`, `create_github_clients(*, token=None, rate_limit_max_wait_sec=None)` |

### `TaskResult`

A frozen dataclass returned by `wait_result` and `read_result`. `jobs_dir` is the queue directory; only result files named the way `TaskQueue` names them are found.

| Field | Type | Meaning |
|---|---|---|
| `outcome` | `TaskOutcome` | The coarse outcome of the task; see the values below |
| `done` | `str` | First line of the done marker |
| `body` | `str` | Result text without the reply block, stripped; empty when there is no result file |
| `reply` | `ReplyBlock \| None` | The parsed reply block (`status`, `reason`, `code`, `engines`, `after`, `children`, `problems`, `skip_downstream`); `None` when it is absent or invalid |
| `output_tail` | `str` | For a task that did not succeed, the last 2000 characters of `body`, or of the newest stderr log when `body` is empty; otherwise empty |
| `stderr_path` | `str \| None` | Newest stderr log of a task that did not succeed |

| Value | Meaning |
|---|---|
| `success` | The task succeeded |
| `rejected` | The task was rejected |
| `empty_result` | The task produced an empty result |
| `engine_error` | The engine failed |
| `failed_exit` | Non-zero exit code |
| `other` | Every other [done marker](#done-markers), such as `TIMEOUT` or `PIPELINE_FAILED:<reason>` |

`TaskOutcome` is a `StrEnum`, so members compare equal to their string values. `TaskResult` converts a plain string to a `TaskOutcome`; an unknown string raises `ConfigError` (`TASK_OUTCOME_INVALID`).

The done marker can appear before the stderr log is written, so `output_tail` and `stderr_path` may be empty or out of date right after completion; call `read_result` again to refresh them.

### `LLMResult`

Return type of `ghdag.llm.call`. `call` does not raise on timeouts or missing binaries; it reports them here.

| Field / member | Type | Meaning |
|---|---|---|
| `body` | `str` | Result text extracted by the output adapter (or the validated JSON text); empty when `error` is set |
| `stdout` | `str` | Process stdout after normalization (for codex streams, the raw JSONL) |
| `stderr` | `str` | Process stderr; on timeout it ends with `TIMEOUT: <cli> timed out after <n>s` |
| `returncode` | `int` | Process exit code; `124` on timeout, `127` when the binary is missing, `126` when it is not executable |
| `raw_stdout` | `str \| None` | For claude and cursor stream calls, the JSONL before normalization |
| `latency_ms` | `float` | Wall-clock latency |
| `session_id` | `str \| None` | Engine session ID when the adapter can extract one |
| `failure_class` | `FailureClass \| None` | Set by `call` itself (for example `TIMEOUT`); `None` when the caller has to classify the output |
| `error` | `EngineError \| None` | Structured adapter error |
| `usage` | `TokenUsage \| None` | Token usage when the adapter can extract it |
| `engine_used` / `model_used` | `str` | The route entry launched last |
| `attempts` | `int` | Number of route entries launched |
| `quota_reported` | `bool` | Whether this call reported a pause to the quota gate |
| `additional_tags` | `dict[str, str]` | The tags passed to `call` |
| `ok` | property | `returncode == 0 and error is None` |
| `timed_out` | property | `failure_class is FailureClass.TIMEOUT` |

With a `quota_gate`, `call` walks `route` front to back. Engines the gate marks paused are skipped without launching. After `QUOTA_EXHAUSTED` or `AUTH` the gate may record a pause and the next entry is tried; after `ENGINE_ENVIRONMENT_ERROR` the next entry is tried without a pause; any other failure ends the walk. `resume_session_id` is used only for the first route entry.

### Permissions

`Permission` (a frozen dataclass) says what an engine may do. Fields and defaults: `permission_mode="default"`, `output_format="text"` (or `"json"`), `allowed_tools=()`, `disallowed_tools=()`, `stream=False`, `sandbox="off"` (or `"readonly"` / `"container"`), `resume=False`, `web_search=False`, and the container fields below.

Presets live in `PERMISSIONS`. Workflow YAML names a preset in `permission`; steps without one get the built-in `text_only` preset at enqueue time. Code that builds `StepConfig` in Python may pass a `Permission` value instead of a name, for example to set a per-job tool allow-list.

| Name | Settings |
|---|---|
| `text_only` | Text output; `disallowed_tools=("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch")` |
| `json_only` | As `text_only`, with `output_format="json"` |
| `web_research` | `web_search=True`; `disallowed_tools=("Bash", "Edit", "Write", "NotebookEdit")` |
| `dangerous_full_access` | `permission_mode="bypassPermissions"` |
| `readonly_observe` | `sandbox="readonly"` (claude: `--permission-mode plan`; cursor: `--sandbox enabled`); `disallowed_tools=("Edit", "NotebookEdit")` |

Engines do not all honour every field; `supports_capability(engine, capability)` reports what an engine supports. gemini supports none of the tool, sandbox, resume, stream and Web search fields, and `call` raises `EngineCapabilityError` (a `NotImplementedError`, code `ENGINE_CAPABILITY_UNSUPPORTED`) for a non-default value an engine cannot honour.

`web_search=True` asks for Web search in an engine-neutral way: claude gets the Web tools on its allow-list, codex gets `--search`, and cursor uses its built-in Web tools with no extra flag.

With `sandbox="container"`, the commands written to `exec.jsonl` wrap the claude / cursor / codex CLI in a `docker run` prefix built by `container_prefix`. Only the worktree (`"$PWD"`, mounted at `/work`), `container_mounts` and the variables named in `container_env` reach the container. `ghdag.llm.call` and `build_llm_cmd` reject the container sandbox with `ConfigError` (code `SANDBOX_CONTAINER_UNSUPPORTED`, still a `ValueError`), and so does the `shell` engine. No preset uses it; derive one with `dataclasses.replace`.

| Field | Default | Meaning |
|---|---|---|
| `container_image` | `""` | Image to run; empty raises `ValueError` |
| `container_readonly` | `False` | Adds `--read-only` and mounts the worktree `:ro` |
| `container_mounts` | `()` | Extra `host:container[:ro]` mounts (`~` is expanded) |
| `container_env` | `()` | Variable **names** passed as `-e NAME`; values never go on argv, and `NAME=value` raises `ValueError` |
| `docker_bin` | `"docker"` | docker executable; when it is a path, its directory is prepended to `PATH` |

### Engines

`ENGINE_SPECS` is the single source of engine command lines.

| Engine | CLI | Default model |
|---|---|---|
| `claude` | `claude` | `claude-sonnet-4-6` |
| `codex` | `codex exec -` | `gpt-5.6-terra` |
| `cursor` | `cursor-agent` | `auto` |
| `gemini` | `gemini` | `gemini-2.5-flash` |
| `shell` | `bash -o pipefail` | none (pass a model such as `bash`; runs the order file as a script; no LLM call) |

claude, cursor, codex and gemini receive the prompt on stdin, which avoids the per-argument size limit; `shell` gets the order path on argv. ghdag has no built-in model lists: any non-empty model ID is passed to the engine CLI, and an unknown model reported by the CLI is classified as `REJECTED` (not retried). To restrict models, add [`models.yml`](#models-file-modelsyml).

The gemini integration is defined but not exercised in day-to-day maintenance (`EngineSpec.verified` is `False`), so it may lag the upstream CLI. Launching gemini logs a one-time warning.

#### Registering engines

Built-in engines live in `ENGINE_SPECS`. To add engines in your own code, call `register_engine` with an `EngineSpec` before any ghdag command that resolves models (import time in a plugin module is typical). List the plugin modules under `engine_modules` in [`.ghdag/config.yml`](#project-settings-ghdag); ghdag imports each module once per process (current working directory is prepended to `sys.path` while loading). A failed import raises `ConfigError` (`ENGINE_MODULE_IMPORT_FAILED`); duplicate names or invalid identifiers also raise `ConfigError`.

### Protocols

These are the extension points. All are `typing.Protocol` classes.

| Protocol | Defined in | Implement to |
|---|---|---|
| `DagHooks` | `ghdag.dag` | React to task lifecycle events: `on_task_start`, `on_task_success`, `on_task_failure`, `on_task_rejected`, `on_task_dep_failed`, `on_task_empty_result`, `on_task_cancelled`, `on_task_skipped_by_upstream`, `on_task_progress`, `on_shutdown`, and name a file to promote a result to with `check_promote_target`. Write a class with these methods and load its module with `ghdag run --hooks` |
| `ForgePort` | `ghdag.forge` | Provide an Issue / PR backend (`GitHubClient` and `LocalForge` implement it) |
| `GitHubIssuePort` | not exported | The smaller Issue client that `WorkflowDispatcher` needs (`get_issue`, `list_issues`, `update_label`, `add_comment`, ...) |
| `OrderBuilder` | `ghdag.pipeline` | Build order text: `build_order(step_id, context) -> str` |
| `EngineOutputAdapter` | `ghdag.llm` | Parse engine output: `extract_result_text`, `extract_token_usage`, `extract_quota_windows`, `extract_session_id`, `extract_error`, `classify_failure` |
| `EngineAdapter` | not exported | Build the command line of a built-in or registered engine; use `register_engine` with an `EngineSpec` that points at the adapter |

## Design and extension points

ghdag stays small on purpose: intake, execution and recording are fixed, and you extend behavior through hooks and registries rather than forking core code.

| Extension | Entry point | What you plug in |
|---|---|---|
| Task lifecycle | `ghdag run --hooks MODULE` and `DagHooks` | Subclass `DefaultHooks`; the module must expose `HOOKS_CLASS` or a public hook class |
| Handler context | workflow `context_hook` | Shell that prints JSON (schema `context-hook-output`) merged into template variables before enqueue |
| Order text | `OrderBuilder` on `TaskQueue` | Replace or augment how step templates become order files |
| Engines | `register_engine` and `engine_modules` in `.ghdag/config.yml` | Register an `EngineSpec` from an importable module listed in the project settings |
| Issue backend | `GHDAG_FORGE` or `forge` in `.ghdag/config.yml` | `github` (default) or `local` with `GHDAG_FORGE_ROOT` or `forge_root` |
| UI strings and state labels | `.ghdag/language.yml` | YAML language pack loaded at process start |
| Capacity / pause | `ghdag quota drain` / `ghdag quota resume` | Stop or allow new launches per engine without stopping the runner |

Order templates receive `${workflow_dir}`, the resolved `template_dir` of the workflow (see [Workflow YAML](#workflow-yaml)).

## Architecture

### Processes and files

```
Issues and labels (GitHub, or LocalForge)        agent (MCP client)
        |                                               |
        v                                               v
 intake: ghdag watch / ghdag trigger               ghdag mcp
        |            (workflow/ + pipeline/)            |
        +----------------- TaskQueue.enqueue -----------+
                                |
                                v
                         jobs/exec.jsonl
                                |
                                v
 execution: ghdag run  (dag/ DagEngine)  ---> engine CLIs / bash
                                |
                                v
 recording: done/<uuid>, jobs/audit.jsonl, result files
```

The intake side and the execution side never import each other; `import-linter` contracts in `pyproject.toml` enforce this, along with `ghdag.core` depending on no other ghdag package and `io` / `files` / `llm` / `quota` not importing orchestration code.

| File | Written by | Read by | Contents |
|---|---|---|---|
| `jobs/exec.jsonl` | `TaskQueue.enqueue`, `DagEngine.append_task` | `DagEngine` | One task record per line ([fields](#execjsonl-task-fields)) |
| `jobs/audit.jsonl` | `AuditHooks`, `ghdag.io.audit`, git sinks | `ghdag audit-query`, `ghdag.io.read_audit_records`, `ghdag.io.read_latest_rate_limit`, Web UI | Lifecycle events (rotated by size) |
| `done/<uuid>` | the runner | dispatcher, `ghdag status`, `ghdag dag recover`, Web UI | [Done marker](#done-markers) |
| `running/<uuid>.json` | the runner at launch | `ghdag dag cancel`, `ghdag status --running`, restart adoption | `pgid`, `started_at`; optional `interrupted_at`, `interrupted_reruns`. Removed when the task exits |
| `cancel/<uuid>` | `ghdag dag cancel`, `ghdag.dag.request_cancel`, Web UI | the runner | Empty marker requesting cancellation |
| `events/<uuid>.jsonl` | the runner | Web UI progress | Engine stream events of one task |
| `stderr/<uuid>/` | the runner | people | Stderr of failed tasks ([details](#reviewing-task-runs)) |
| `exclusive.json` | the runner | `ghdag status`, MCP | The current [exclusive](#exclusive-tasks) gate |
| `fanout-pending/<uuid>.json` | the runner | the runner on restart | Children a fan-out parent is waiting for |
| `quota-waiting/<uuid>.json` | the runner | the runner on restart | Engines a task is waiting on after `WAIT_QUOTA` |
| `.sessions/` | the runner | `resume_from` steps | Engine session IDs per task |
| `quota-gate.json` | `QuotaGate`, `ghdag quota` | launch admission | [Quota state](#quota-state-quota-gatejson) |
| `.pipeline-state/` | `TaskQueue` | dispatcher, `ghdag status`, `ghdag dag recover` | Which tasks belong to which Issue / handler run |
| `node-groups.json` | the runner | the runner | [Node group](#execution-nodes) bindings: node, label, whether the group holds a slot, last launch time |
| `node-drain.json` | `ghdag node drain` / `resume` | the runner, `ghdag node status` | Drained nodes with reason and time |
| `node-unreachable.json` | the runner | the runner, `ghdag node status` | Nodes skipped after an `ssh` failure, with the end time and the last stderr lines |

`exec.jsonl` and `audit.jsonl` live in the queue directory (`jobs/`). The runtime state (`done/`, `running/`, `cancel/`, `events/`, `.sessions/`, `quota-gate.json`, `node-*.json`) lives next to `exec.jsonl` in the same directory, and `.pipeline-state/` lives one level above it (for `jobs/exec.jsonl`, the repository root). To put state elsewhere, pass `--pipeline-state-dir` (watch, trigger, status, mcp, dag recover) or `--state-dir` (dag cancel, quota, node) to each command.

### Runner lifecycle

| Phase | Behavior |
|---|---|
| Launch | A task starts when every task in `depends` has succeeded and `QuotaGate.admit` admits its engine. Each task runs in its own process group, with the environment described under [Task environment](#task-environment) |
| Dependency failure | Tasks downstream of a failed task get `DEP_FAILED` |
| Dependency skip | Tasks downstream of a task whose reply block has `skip_downstream: true`, directly or transitively, are not launched and get `SKIPPED_BY_UPSTREAM`; `on_task_skipped_by_upstream` is called once per skipped task and one `task_skipped_by_upstream` audit line is written. A task with any failed dependency still gets `DEP_FAILED` |
| Timeout / cancel | SIGTERM to the process group, SIGKILL after `DagConfig.kill_grace`; done marker `TIMEOUT` / `CANCELLED` |
| Reply block | A result may end with a fenced YAML block whose info string is `ghdag` (schema `reply-block`). When the process exits `0` without an engine error, this block is the only part of the result text that decides how the task is closed: `status: rejected` gives `REJECTED_FINAL`, `status: failed` gives `PIPELINE_FAILED:<code>_FAILED`, an invalid block gives `PIPELINE_FAILED:REPLY_BLOCK_FAILED`, `status: wait_quota` keeps the task pending, and `status: ok` or no block is a success unless the result is [empty](#done-markers). `status: ok` with `children` declares fan-out: the runner enqueues the children and the parent completes when they do. `status: ok` with `skip_downstream: true` and a one-sentence `reason` (not combined with `code` or `children`) closes the task with `0` and closes every task that depends on it, directly or transitively, with `SKIPPED_BY_UPSTREAM` instead of launching it; `DEP_FAILED` wins when any dependency failed. ghdag moves no labels when a run ends, so a step that sends `skip_downstream` must perform any finishing label transition itself (or the workflow places that step so it does not depend on the skipped branch). |
| Repair turn | When the reply block or fan-out is invalid and the task has a stored session, the runner resumes that session once with a repair order (`DagConfig.max_repair_turns`, audit event `llm.repair_turn`). The relaunch goes through quota admission like any launch; if it is refused, the original failure stands |
| Quota wait | A task whose reply block reports `status: wait_quota` stays pending without a done marker. The named engines are paused in the quota gate and the task is relaunched when one of them is available again |
| Retry | Retryable engine errors are relaunched up to `DagConfig.max_retry` times |
| Engine quarantine | An engine whose environment is broken (missing binary, for example) is temporarily blocked from launching |
| Circuit breaker | The runner stops after `max_consecutive_failures` failures in a row (audit event `circuit_breaker_tripped`); the count resets when failures are more than `failure_window_sec` apart |
| Stall guard | For cursor tasks, a `cat` child that sits at zero CPU for 180 seconds is sent SIGTERM (audit event `stall_guard`). The limit is fixed and the guard cannot be turned off |
| First SIGTERM / SIGINT | Stops launching, records `interrupted_at` for the running tasks, and waits for them up to `task_timeout` (no wait when it is `None`); whatever remains is terminated |
| Second SIGTERM / SIGINT | Exits immediately |
| Restart | On startup, live tasks in `running/` are adopted; dead non-exclusive tasks are relaunched once with the same UUID (`GHDAG_PREVIOUS_ATTEMPT=interrupted`), then closed with `ORPHANED_ON_RESTART`; exclusive tasks are not rerun. See [Guarantees and limits](#guarantees-and-limits) |

### Execution nodes

Some steps can run on a machine other than the one running `ghdag run`. Pass a nodes file with `ghdag run --nodes PATH`; without it every task runs locally. The bundled schema `nodes-file` describes the file; the rules that span fields stay with the loader.

```yaml
nodes:
  - name: controller
    local: true
    labels: {review: 2}
  - name: build-a
    ssh: build-a.example.internal
    workdir: /srv/ghdag
    labels: {impl: 2, review: 1}
    max_parallel: 2
  - name: gpu-1
    ssh: gpu-1.example.internal
    workdir: /srv/ghdag
    labels: {gpu: 1}
```

| Key | Rule |
|---|---|
| `name` | Required non-empty string, unique in the file |
| `labels` | Required. Label -> number of tasks with that label the node runs at once (integer >= 0). At least one label needs a value >= 1; a label with `0` is never picked |
| `max_parallel` | Optional integer >= 1: tasks the node runs at once across all labels. Defaults to the sum of the `labels` values |
| `local` | Optional. `true` means the machine running `ghdag run`; tasks picked for it run as local subprocesses. At most one node per file, and not together with `ssh` / `workdir` |
| `spill` | Optional bool. A spill node is picked only after non-spill candidates |
| `unavailable_engines` | Optional list of registered engine names the node cannot run; not allowed on a local node |
| `session` | Optional, only `gui`; not allowed on a local node |
| `ssh` / `workdir` | Required unless `local: true`: the `ssh` destination and the directory on the node that tasks run in |

Unknown top-level or entry keys raise `GhdagError` with `code="NODES_FILE_UNKNOWN_KEY"` (the hint lists the allowed keys); any other error raises `code="NODES_FILE_INVALID"` with a hint describing the expected file or entry shape. A step opts in with `node_label` and, optionally, `node_group` ([Workflow YAML](#workflow-yaml)); both accept `${...}` template variables, are expanded at enqueue, and are inherited by fan-out children.

```yaml
steps:
  - id: impl
    template: impl
    model: <model>
    node_label: impl
    node_group: "issue-${issue_number}"
  - id: test
    template: test
    model: <model>
    depends: [impl]
    node_label: impl
    node_group: "issue-${issue_number}"
```

| Topic | Behavior |
|---|---|
| Picking a node | A task without `node_label` runs locally as before. Otherwise the runner walks the nodes in file order and picks the first one that has the label, has room under that label's limit, and has room under `max_parallel`. When none has room, the task waits. When no node has the label at all, the task fails with `UNKNOWN_FAILURE` and `no node has label '<label>'`; if such nodes exist but are all drained or unreachable, it waits instead |
| Node groups | Tasks with the same `node_group` run on the node the first of them was given. While any task of the group is unfinished, the group holds one slot of its label on that node, whatever the number of its tasks. After the last task finishes, the binding is kept for 30 days from its last launch: a later task with the same group waits for room on the same node. If the bound node is drained or unreachable, the task waits; if the node is no longer defined or no longer has the label, the task fails. Bindings are stored in `node-groups.json` |
| Inputs on the node | Before an SSH launch, the runner sends the non-empty result files of the task's dependencies and, for engines that take the order file as an argument, the order file, to the same paths relative to `workdir`. Both must be inside the runner's working directory. The node needs only `bash`, `ssh` access and POSIX tools; pushed files are removed when the task ends |
| Unreachable nodes | When `ssh` exits with `255` before the task started (or while pushing inputs), the task is not failed: it goes back to waiting, and the node is skipped for 60 seconds (`node-unreachable.json`, audit event `node_unreachable`) |
| Draining | `ghdag node drain <name> --nodes PATH` stops new launches on a node; running tasks continue. `ghdag node resume <name>` undoes it, and `ghdag node status` lists drained and unreachable nodes (`node-drain.json`, audit events `node_drain_started` / `node_drain_resumed`) |
| Reloading | Before each launch the runner re-reads the nodes file when its modification time or size has changed, without a restart. If the new file is invalid, the previous definition stays in use and the audit event `nodes_reload_failed` is written |

### Exclusive tasks

Some work, such as replacing the runner's own code, must not overlap with any other task. Mark such a task exclusive with `annotations._exclusive: "true"` on its `exec.jsonl` line, `"exclusive": true` on a `ghdag_enqueue` step, or `StepConfig(exclusive=True)` in Python. Workflow YAML has no key for it.

- The first eligible exclusive task in queue order becomes the **gate**. While a gate exists, no other task is launched.
- The gate starts when nothing else is running, and nothing else starts until it finishes. Several exclusive tasks run one after another.
- The runner writes `exclusive.json` as `{"uuid": "<gate>", "state": "waiting" | "running"}`. `ghdag status` and `ghdag_status` report `blocked_by` on the tasks the gate is holding back.
- `ghdag dag cancel <uuid>` works on a gate that is still waiting.
- On shutdown, a running exclusive task is not signalled; it keeps running and the next runner adopts it. An exclusive task is never rerun after an interruption: if its process is gone, it is closed with `ORPHANED_ON_RESTART`.

### Engine output and failure classification

| Topic | Behavior |
|---|---|
| Progress events | For claude, cursor and codex tasks with a result path, stdout is read line by line into `events/<uuid>.jsonl`, with secrets redacted |
| Interactive prompts | A failed run whose last non-empty output line ends with `?` (or a suffix from the language pack) is `INTERACTIVE_PROMPT`: permanent, never retried |
| Missing engine binary | `command not found`, `No such file or directory` or `permission denied` for the engine's CLI, or exit `127`, is `ENGINE_ENVIRONMENT_ERROR` |
| Authentication | Auth wording in the output (`unauthorized`, `not logged in`, `invalid api key`, `authentication_error`, ...) is classified `AUTH` |
| Quota exhaustion | `QUOTA_EXHAUSTED` pauses the engine in the quota gate until the reported reset time, or for a fixed 18000 seconds (5 hours) when the engine gives none |
| cursor `RetriableError:` | `[resource_exhausted]` is a rate limit, other codes are capacity errors; both are retried |

### Reviewing task runs

What each artifact or interface tells you about a handler run (Issue + workflow + handler) or about one task:

| Artifact or interface | Look up by | What it shows |
|---|---|---|
| `exec.jsonl` | task UUID (field `uuid`) | The command, the `depends` edges and the intake metadata |
| `done/<uuid>` | task UUID | The outcome: `0`, or one of the [done markers](#done-markers) |
| `audit.jsonl` | task UUID and event type (`task_started`, `task_exit`, ...) | The timeline, durations, correlation IDs, and `stderr_path` for failures |
| result file | `result_path` on the task line | The text the engine or shell step produced |
| `stderr/<uuid>/...` | task UUID | The redacted stderr of a failed or empty-result task |
| `ghdag status` | Issue, handler and workflow, or `--running` | Step states, done values and failure classes; `--json` output follows the `issue-status` schema |
| `ghdag_status` (MCP) | task UUIDs, or Issue + handler + workflow | The same snapshot for agents without a shell |

Failure stderr is kept under the queue directory as `stderr/<uuid>/<UTC-timestamp>-r<retry>.log`, and that path is recorded as `stderr_path` in `audit.jsonl`. The file is redacted like audit records, capped at 1 MiB (the tail is kept), and never overwritten. Successful, cancelled and dependency-failed tasks leave no file.

### Done markers

`done/<uuid>` holds one of these values (constants in `ghdag.core.vocabulary`, schema `done-marker`). Any other content is the task's non-zero exit code.

| Value | Meaning | `FailureClass` |
|---|---|---|
| `0` | Success | none |
| `REJECTED_FINAL` | The task was rejected: its reply block says `status: rejected`. The result file is kept and the runner does not retry the task | `REJECTED` |
| `REJECTED` | Not written by current versions; still read as a rejection so that older done markers keep their meaning | `REJECTED` |
| `ENGINE_ERROR` / `ENGINE_ERROR_FINAL` | Retryable engine error (retries remain / exhausted) | `ENGINE_ERROR` |
| `ENGINE_ENVIRONMENT_ERROR` | Engine environment problem, such as a missing binary | same name |
| `INTERACTIVE_PROMPT` | The engine stopped to ask a question | same name |
| `TIMEOUT` | Task timeout | same name |
| `EMPTY_RESULT` | An LLM task exited `0` but its result is empty or only whitespace. A task that runs no LLM engine (for example `shell`) succeeds with an empty result | same name |
| `DEP_FAILED` | An upstream task failed | same name |
| `PIPELINE_FAILED:<reason>` | The task reported a failure status | `PIPELINE_FAILED` |
| `FANOUT_CHILD_FAILED` / `FANOUT_PARSE_FAILED` | Fan-out failures | same name |
| `UNKNOWN_FAILURE` | Unclassified failure | same name |
| non-zero integer | Process exit code | `PROCESS_ERROR` |
| `CANCELLED` | Cancelled through `cancel/<uuid>` | none (terminal, not a failure class) |
| `SKIPPED_MISSING_INPUT` | A required input is missing | none |
| `SKIPPED_BY_UPSTREAM` | An upstream task finished with `status: ok` and `skip_downstream: true`; the task was not launched | none |
| `ORPHAN_ARCHIVED` | Archived by `ghdag cleanup` as an orphan | none |
| `ORPHANED_ON_RESTART` | Lost across a runner restart; recover with `ghdag dag recover` | none |
| anything else | | `UNKNOWN_FAILURE` |

`ghdag.io.done.done_failure_class(raw)` implements the third column. `issue_status` exposes it as `StepStatus.failure_class`, together with the `cause` and `retry_policy` of that class.

### MCP server

`ghdag mcp` serves newline-delimited JSON-RPC 2.0 on stdio (protocol version `2025-06-18`), so an agent can enqueue and inspect tasks on the same queue. Enqueues go through `TaskQueue.enqueue`, the same path `watch` uses.

| Tool | Input | Output (`structuredContent`) |
|---|---|---|
| `ghdag_enqueue` | `steps` (1 to 20; each needs `engine` and `command` or `prompt`; optional `id`, `model`, `depends`, `permission`, `exclusive`) | `{"uuids": {<step id>: <uuid>}}` |
| `ghdag_status` | `uuids` (1 to 100, optional `include_result`) **or** `issue` + `handler` + `workflow` | `{"tasks": [...]}` with `pending` / `running` / `success` / `failed`, or the Issue run snapshot |
| `ghdag_read` | `path` (repo-relative; must be allowed by `--read-path`) | `{"path", "content", "truncated", "reason"}`; read-only, capped at 64 KiB |

The tool list and the reasons why other CLI commands are not exposed are kept in `src/ghdag/operations.py`.

Domain failures return `isError: true` with `structuredContent` shaped like `GhdagError.to_dict()`. Other exceptions raised by a tool return `isError: true` with code `TOOL_FAILED`. Unknown tool names return JSON-RPC error `-32602`. The accepted engines and permissions are listed as enums in the `tools/list` schemas.

```json
{
  "mcpServers": {
    "ghdag": {
      "command": "ghdag",
      "args": ["mcp", "--repo-root", "/path/to/repo"]
    }
  }
}
```

### GitHub client and forges

`get_forge()` picks the Issue / PR backend from `GHDAG_FORGE`, or from `forge` in `.ghdag/config.yml` when the variable is unset:

| `GHDAG_FORGE` / `forge` | Backend | Requirement |
|---|---|---|
| unset / `github` | `GitHubClient` | A token and `GITHUB_REPOSITORIES` or `repositories` |
| `local` | `LocalForge` | `GHDAG_FORGE_ROOT` or `forge_root`, a git checkout; Issues and PRs are JSON files under `<root>/.forge/` |

Any other value, or `local` without `GHDAG_FORGE_ROOT` or `forge_root`, raises `ConfigError`.

`GitHubClient` is a `urllib`-based REST / GraphQL client:

| Feature | Behavior |
|---|---|
| Authentication | `token` argument, else `GITHUB_TOKEN`, else `GH_TOKEN`; `AuthError` when none is set |
| Repository | `repo` argument, else the first entry of `GITHUB_REPOSITORIES` or `repositories`; `GhdagError` when neither is set |
| Pagination | List calls follow `Link: rel="next"` to the end |
| ETag cache | Conditional requests (`If-None-Match`, 304) are cached in memory. With `etag_cache_path` or `etag_cache` in `.ghdag/config.yml`, entries are also stored one file per entry in that directory, shared across processes and pruned oldest-first above 256 MiB |
| Rate limits | On a rate-limit 403 the client sleeps until the reset and retries once, if the wait is at most `rate_limit_max_wait_sec` (argument, else `900`); otherwise it raises `RateLimitError(reset_at=...)`. `0` means never sleep |

### Git sinks

A sink commits a fixed set of path prefixes on behalf of one owner. `GitSink.commit(paths, message)` commits only the given paths, then runs `fetch`, `rebase --autostash` and `push`, retrying a rejected push up to twice. All sinks on one repository take turns through a lock file in the git directory.

| Topic | Behavior |
|---|---|
| Ownership | Every path must be relative, contain no `..` and start with one of `allow_prefixes`; the commit subject must start with `<owner>(`. Violations raise `OwnershipError` before git is touched |
| Trailers | Each commit gets `Layer: <layer or owner>` and `Host: <hostname>`, plus any `trailers` passed in |
| Push policy | `immediate` (default), `debounce:<sec>` (push at most once per interval) or `manual`; `flush()` pushes what was left behind |
| No changes | Returns `CommitResult(skipped=True, reason="no changes")` |
| Conflicts | A rebase conflict saves the local versions under `<repo_root>/inbox/`, resets to the remote, and raises `ConflictError` (`inbox_paths`) |
| Leftover rebase | Before staging, `commit()` and `flush()` look for a `rebase-merge/` or `rebase-apply/` directory left by an interrupted run. Without unmerged paths it is cleared with `git rebase --quit` (HEAD, index and working tree are kept), its autostash stays in the stash list and is not applied, and the result has `recovered_rebase=True` and `autostash_ref=<stash commit SHA>` (restore with `git stash apply <sha>`). With unmerged paths the sink raises `GitCommandError` naming the directory and the paths, and changes nothing |
| Audit | With an audit path, writes `vcs_commit`, `vcs_skipped` or `vcs_conflict` events; each record includes `recovered_rebase` and `autostash_ref` |
| `get_sink(name)` | Returns a `NullSink` when `.ghdag/` has no [`vcs`](#vcs-sink-config-vcsyml) file; raises `ConfigError` (`VCS_CONFIG_INVALID`) when the config has no `sinks.<name>`, and `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`) when the file has an unknown top-level or sink key |

### Web UI

`ghdag ui` serves one page plus a JSON / SSE API over `<repo-root>/jobs/`. The page takes its strings and state labels from the active language pack.

| Endpoint | Response |
|---|---|
| `GET /` | The dashboard page |
| `GET /api/rows` | Task rows, newest first (`?max_visible=N`, default 30). Each row has `uuid`, `state_id`, `state` (label), `cmd_preview`, `tree_ts`, `engine_model`, `order_path`, `result_path`, and `progress` when events exist. `?state=<name>` filters by state (repeatable or comma-separated) |
| `GET /api/stream` | SSE stream of the same rows, sent when they change |
| `GET /api/config` | `{"github_base_url", "i18n": {"ui", "state_labels"}}` |
| `GET /api/dashboard/status` | Task status counts from `audit.jsonl` (`?since=<sec>`, default `86400`) |
| `GET /api/dashboard/tokens` | Token usage (`?since=<sec>`, `?threshold=N`; default `500000`) |
| `GET /api/dashboard/cb-firing` | Circuit breaker firings (`?since=<sec>`, `?window=<minutes>`) |
| `GET /api/correlation-bursts` | The busiest correlation IDs (`?hours=1`, `?top_n=20`) |
| `POST /api/retry` | Body `{"uuid": "..."}`; deletes the done marker so the runner runs the task again (`404` when there is none) |
| `POST /api/stop` | Body `{"uuid": "..."}`; writes the cancel marker of a running task (`404` otherwise) |

The two `POST` endpoints require `Content-Type: application/json` and reject cross-site requests (`Origin` must match the `Host`; `Sec-Fetch-Site` is checked when `Origin` is absent). No endpoint sends CORS headers.

### Module inventory

Every Python module under `src/ghdag/`.

| Module | Role |
|---|---|
| `__init__.py` | `GhdagError`, `EnginePausedError` and `__version__` |
| `__main__.py` | `python -m ghdag` entry point |
| `github_cli.py` | `gh`-style CLI over `get_forge()` |
| `github_client.py` | `GitHubClient`: REST / GraphQL client with ETag cache, pagination and rate-limit handling |
| `maintenance.py` | Validation and repair of `exec.jsonl` and done markers |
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
| `cli/commands/__init__.py` | Package marker |
| `cli/commands/audit_query.py` | `ghdag audit-query` |
| `cli/commands/cancel.py` | `ghdag dag cancel` |
| `cli/commands/cleanup.py` | `ghdag cleanup` |
| `cli/commands/llm.py` | `ghdag llm` |
| `cli/commands/mcp.py` | `ghdag mcp` |
| `cli/commands/metrics.py` | `python -m ghdag.cli.commands.metrics`: summarizes `metrics.jsonl` (module entry, not a `ghdag` subcommand) |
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
| `core/result_text.py` | What counts as an empty result, and for which engines it is a failure |
| `core/stall_guard.py` | Stall detection for cursor tasks (`StallTracker`) |
| `core/vocabulary.py` | Done markers, queue file naming, reply-block and fan-out conventions |
| `core/models/__init__.py` | Package marker |
| `core/models/dag.py` | `Task`, `DagConfig` |
| `core/models/files.py` | Markdown file models and `PathTraversalError` |
| `core/models/metrics.py` | `TaskMetrics`, `TokenUsage`, `FailureClass`, `QuotaWindow` |
| `core/models/workflow.py` | Workflow YAML dataclasses |
| `core/ports/__init__.py` | Exports `ForgePort` |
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
| `dag/audit_hooks.py` | `AuditHooks`: `DefaultHooks` plus `audit.jsonl` writes |
| `dag/cancel.py` | `request_cancel`: writes the `cancel/<uuid>` marker |
| `dag/circuit_breaker.py` | `CircuitBreakerPolicy`: consecutive-failure breaker |
| `dag/completion.py` | `decide_completion`: the pure decision of how a finished task is closed |
| `dag/completion_apply.py` | Applies the decision: done marker, hooks, metrics, promotion |
| `dag/completion_facts.py` | Reads the exit code, engine output and reply block that `decide_completion` needs |
| `dag/engine.py` | `DagEngine`: main loop, signal handling, dependency resolution |
| `dag/engine_quarantine.py` | `EngineQuarantine`: temporary launch block for broken engines |
| `dag/fanout.py` | Fan-out spec parsing and child record building (`FanoutError`) |
| `dag/fanout_manager.py` | `FanOutManager`: child generation and join |
| `dag/hooks.py` | `DefaultHooks` and the `DagHooks` re-export |
| `dag/launch_gates.py` | Pre-launch gate chain (`run_gates`): engine quarantine, quota waits, node picking (`NodeGate`), route admission |
| `dag/models.py` | `Task` / `DagConfig` re-export and the internal process record |
| `dag/orphans.py` | `OrphanAdopter`: adopts or closes tasks left in `running/` after a runner restart |
| `dag/parser.py` | `parse_jsonl` for `exec.jsonl` |
| `dag/recover.py` | `plan_recover` / `execute_recover` (`RecoverError`) |
| `dag/redo_manager.py` | `RedoManager`: runs a check step's redo range again after a `rejected` reply |
| `dag/repair_turn.py` | Repair-turn preparation for reply-block and fan-out contract violations (`prepare_repair_turn`) |
| `dag/task_launcher.py` | `TaskLauncher`: process launch, streaming, completion, orphan adoption |
| `files/__init__.py` | Markdown file operations API |
| `files/append.py` | `md_append`: idempotent section append (`AppendRecoverError`) |
| `files/promote.py` | `md_promote` |
| `files/reader.py` | `md_read` |
| `files/writer.py` | `md_write` |
| `files/links/__init__.py` | Wiki-link helper exports |
| `files/links/obsidian.py` | Obsidian wiki-link helpers |
| `forge/__init__.py` | `get_forge` backend factory |
| `forge/local.py` | `LocalForge`: file-backed forge |
| `io/__init__.py` | Filesystem I/O facade |
| `io/_rotate.py` | Size-based `audit.jsonl` rotation |
| `io/atomic.py` | Atomic write, `file_lock`, JSONL append / read |
| `io/audit.py` | `audit.jsonl` writers |
| `io/audit_query.py` | Read-only `audit.jsonl` queries |
| `io/done.py` | Done-marker I/O, `interpret_done` / `TaskOutcome` and `done_failure_class` |
| `io/exec_jsonl.py` | `exec.jsonl` read / append / validate / repair (`DuplicateTaskError`) |
| `io/queue.py` | `QueueTask`, `QueueTaskStore`: queue directory scan |
| `io/redact.py` | Secret redaction for audit records and task events |
| `io/redo_state.py` | Redo state files, attempt numbers and protected uuids |
| `io/task_counts.py` | `TaskCounts`: per-task repair and interrupted-rerun counters (`task-counts/<uuid>.json`) |
| `llm/__init__.py` | One-shot engine call API |
| `llm/_config.py` | Models file loading (`ConfigLoadError`); `MODELS_FILE_KEYS` |
| `llm/engines.py` | `call`, `LLMResult`, the model allow-list, `supports_capability` (`EngineModelError`) |
| `llm/json_extract.py` | JSON extraction from engine stdout |
| `llm/ndjson_prompt.py` | `wrap_prompt`: wraps prompt text as one NDJSON user event for stream-json stdin |
| `llm/observers.py` | Call observers run after each LLM candidate attempt (`CallObservation`, `notify_call_observers`) |
| `llm/quota_probe.py` | `probe_quota_windows`: one-shot CLI probe for quota usage windows (`QuotaProbeUnsupportedError`) |
| `llm/registry.py` | `register_engine`, `load_engine_modules`: engine registration and module loading |
| `llm/session.py` | `SessionRecord`, `SessionStore` |
| `llm/adapters/__init__.py` | `get_output_adapter` |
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

## Configuration

### Project settings (`.ghdag/`)

Project settings live in files under `.ghdag/` in the **working directory of the process**. ghdag does not search parent directories; when `.ghdag/` (or a file in it) is missing, the built-in default applies. `ghdag ui --repo-root` and `ghdag mcp --repo-root` do not change where `.ghdag/` is read from.

`ghdag run` starts tasks in the parent of the directory that holds `exec.jsonl`, so a `ghdag` command run inside a task reads the `.ghdag/` of that directory.

Paths in the settings are resolved against the working directory (not against `.ghdag/`), and `~` is expanded. Precedence is: explicit CLI options and API arguments, then `.ghdag/`, then the built-in defaults. Moved environment variables are not read at all (see [Moved environment variables](#moved-environment-variables)). For `forge`, `forge_root` and `repositories`, the environment variables `GHDAG_FORGE`, `GHDAG_FORGE_ROOT` and `GITHUB_REPOSITORIES` win over `.ghdag/config.yml` when set.

| File | Decides | When it is missing |
|---|---|---|
| `config.yml` | The keys in the next table | Every key takes its default |
| `models.yml` | Optional engine -> allowed-model lists ([format](#models-file-modelsyml)) | No restriction |
| `language.yml` | State labels, Web UI strings and question suffixes ([format](#language-pack-languageyml)) | The bundled English pack |
| `redact.txt` | Secret patterns for audit records, task events and stderr artifacts ([format](#task-environment)) | The built-in patterns |
| `vcs.yml` | Git sinks for `ghdag.vcs.get_sink` ([format](#vcs-sink-config-vcsyml)) | `get_sink` returns `NullSink` |

`config.yml` keys (the bundled schema `project-config` describes the document):

| Key | Type | Default | Meaning |
|---|---|---|---|
| `engine_modules` | list of strings | `[]` | Modules that call `register_engine`; each is imported once per process. A failed import raises `ENGINE_MODULE_IMPORT_FAILED` |
| `task_env_deny` | list of strings | `[]` | `fnmatch` patterns; matching variables are not passed to tasks ([Task environment](#task-environment)) |
| `call_observers` | list of `module:callable` strings | `[]` | Called once for every route entry `ghdag.llm.call` tries. A failed import raises `CALL_OBSERVER_IMPORT_FAILED` |
| `etag_cache` | path | in-memory only | **Directory** of the persistent GitHub ETag cache. A file at that path is removed and replaced by a directory |
| `audit_path` | path | Web UI and `ghdag audit-query`: `jobs/audit.jsonl`; `ghdag llm`: no audit | Audit log written or read by the Web UI, `ghdag audit-query`, `ghdag llm`, git sinks and `md_write` |
| `models` | path | `.ghdag/models.yml` | Use only to keep the models file elsewhere |
| `language` | path | `.ghdag/language.yml` | Use only to keep the language pack elsewhere |
| `redact` | path | `.ghdag/redact.txt` | Use only to keep the redact patterns elsewhere |
| `vcs` | path | `.ghdag/vcs.yml` | Use only to keep the VCS sink config elsewhere |
| `forge` | string | `github` | Issue backend: `github` or `local`; overridden by `GHDAG_FORGE` when set |
| `forge_root` | path | none | Data directory for `LocalForge`; overridden by `GHDAG_FORGE_ROOT` when set |
| `repositories` | list of `owner/repo` strings | `[]` | GitHub repositories; the first entry is the default; overridden by `GITHUB_REPOSITORIES` when set |

```yaml
# .ghdag/config.yml
engine_modules: [my_engines]
task_env_deny: ["AWS_*", "*_SECRET"]
etag_cache: ~/.cache/ghdag/etag
audit_path: jobs/audit.jsonl
```

These raise `ConfigError` (exit code 3):

- `PROJECT_CONFIG_UNKNOWN_KEY`: `config.yml` has a key not listed above.
- `PROJECT_CONFIG_TYPE`: a value has the wrong type (for example a path that is not a non-empty string).
- `PROJECT_CONFIG_INVALID`: `config.yml` is not valid YAML, its top level is not a mapping, a `call_observers` entry is not `module:callable`, or a `repositories` entry is not `owner/repo`.
- `PROJECT_FILE_RENAMED`: `.ghdag/redact.yml` exists and `config.yml` has no `redact` key; rename it to `redact.txt`.

A `models` path that points at a missing file raises `ConfigLoadError` (`LLM_MODELS_CONFIG_INVALID`). An `llm-models.yml` in the working directory with no models file under `.ghdag/` raises `ConfigError` (`LLM_MODELS_FILE_MOVED`).

### Moved environment variables

These variables are no longer read. If any of them is set, even to an empty string, every `ghdag` command stops with `ConfigError` code `ENV_MOVED` (exit code 3).

| Variable | Use instead |
|---|---|
| `GHDAG_LLM_MODELS` | `.ghdag/models.yml` (or `models` in `.ghdag/config.yml`) |
| `GHDAG_LANGUAGE_PACK` | `.ghdag/language.yml` (or `language` in `.ghdag/config.yml`) |
| `GHDAG_REDACT_PATTERNS` | `.ghdag/redact.txt` (or `redact` in `.ghdag/config.yml`) |
| `GHDAG_VCS_CONFIG` | `.ghdag/vcs.yml` (or `vcs` in `.ghdag/config.yml`); the git sink is on when it exists |
| `GHDAG_ENGINE_MODULES` | `engine_modules` in `.ghdag/config.yml` |
| `GHDAG_TASK_ENV_DENY` | `task_env_deny` in `.ghdag/config.yml` |
| `GHDAG_ETAG_CACHE` | `etag_cache` in `.ghdag/config.yml` |
| `GHDAG_AUDIT_PATH` | `audit_path` in `.ghdag/config.yml` |
| `GHDAG_STATE_DIR` | No `.ghdag/` setting. State lives next to `exec.jsonl`; pass `--pipeline-state-dir` to move the pipeline state of `watch`, `trigger`, `status`, `mcp` and `dag recover`, or `--state-dir` to move the queue directory of `dag cancel`, `quota` and `node` |
| `GHDAG_EXEC_JSONL` | `ghdag status --exec-jsonl` (default `jobs/exec.jsonl`) |
| `GHDAG_RUN_RECORDER` | `ghdag run --no-recorder` (replaces `GHDAG_RUN_RECORDER=0`) |
| `GHDAG_ENGINE_ISOLATION` | Pass `isolation=True` to the engine call |

To fix `ENV_MOVED`, unset the variables and write the settings under `.ghdag/`. As long as a shell profile, an `.env` file or a process manager keeps passing a variable, the commands keep stopping: fix the place that sets it, then restart the process.

`ENABLE_GIT` is no longer read either, but setting it is not an error. The git sink is on when the `vcs` file exists.

### Environment variables

The variables ghdag still reads. Explicit CLI options and API arguments win over these.

| Variable | Default | Read by | Meaning |
|---|---|---|---|
| `GITHUB_TOKEN` | none | `config.env.github_token` | GitHub token; required by the GitHub forge |
| `GH_TOKEN` | none | `config.env.github_token` | Fallback when `GITHUB_TOKEN` is unset |
| `GITHUB_REPOSITORIES` | `""` | `config.env.github_repositories_raw` | Comma-separated `owner/repo` list; when unset, `repositories` in `.ghdag/config.yml` is used; the first entry is the default repository, and `ghdag watch` polls all of them |
| `GHDAG_FORGE` | `github` | `forge.get_forge` | Forge backend: `github` or `local`; when unset, `forge` in `.ghdag/config.yml` is used |
| `GHDAG_FORGE_ROOT` | none | `forge.get_forge` | Data root of `LocalForge`; when unset, `forge_root` in `.ghdag/config.yml` is used; required when the backend is `local` |
| `CODEX_HOME` | `~/.codex` | `config.env.codex_home` | Directory of the codex configuration |

### Task environment

The runner builds each task's environment from its own, then drops the variables that match a `task_env_deny` pattern in `.ghdag/config.yml`. This applies to `GHDAG_*` variables too. A workflow step can exempt names from the deny list with `env_passthrough`; `TaskQueue.enqueue` copies the list to `annotations.env_passthrough` on the task line. Names listed in `env_passthrough` and the variables the runner sets at launch (below) are always kept. The number of dropped variables is recorded on the `task_started` audit event.

The runner adds these variables:

| Variable | Set for | Value |
|---|---|---|
| `GHDAG_TASK_UUID` | Every task | The task UUID (the name is available as `ghdag.dag.ENV_TASK_UUID`) |
| `GHDAG_RESULT_PATH` | Every task | The task's `result_path`, or `""` |
| `GHDAG_PREVIOUS_ATTEMPT` | Tasks relaunched after an interrupted run | `interrupted` |
| `GHDAG_WORKFLOW_DIR` | Workflow-handler tasks | Absolute path of the workflow's resolved `template_dir`; also available as `${workflow_dir}` in order templates |
| `GHDAG_QUOTA_VIEW` | Tasks sent to an [execution node](#execution-nodes) | Path of the quota snapshot ghdag passes to the node. Not a setting: ghdag sets it, and `config/env.py` reads it inside the task |

Secrets are redacted before anything is written to `audit.jsonl`, `events/<uuid>.jsonl` or the stderr artifacts. The built-in patterns cover GitHub tokens, Slack tokens and common API key shapes. When `.ghdag/redact.txt` holds at least one pattern, it **replaces** the built-in patterns (it does not add to them); copy the built-in patterns into the file if you still need them. Each line is `name<TAB>regex` or a single regex; empty lines and lines starting with `#` are skipped. Matches become `[REDACTED:<name>]`.

### Workflow YAML

Workflow definitions live under one directory, one definition per subfolder at `<dir>/<folder>/workflow.yml`. A `*.yml` or `*.yaml` file directly under `<dir>` is an error (`WORKFLOW_FILE_MISPLACED`); move it to `<dir>/<name>/workflow.yml`. The bundled schema `workflow-config` describes the document.

`ghdag validate <dir>` loads every file via `collect_workflows`: valid definitions are listed and invalid files are reported, then skipped. `load_workflows(dir)` loads the same paths but raises `ValidationError` on the first invalid file (useful when you want a hard failure). `ghdag watch` and hot reload log warnings for files that fail validation and continue with the rest. `template_dir` defaults to the folder that holds `workflow.yml`; a relative value is resolved against that folder. Order templates receive `${workflow_dir}`, and tasks receive `GHDAG_WORKFLOW_DIR`, both pointing at the resolved `template_dir`.

| Object | Key | Type | Required | Default | Meaning |
|---|---|---|---|---|---|
| workflow | `name` | string | yes | | Workflow name |
| | `triggers` | list | yes | | Label -> handler pairs; earlier entries take precedence |
| | `handlers` | map | yes | | Handler definitions by name |
| | `polling_interval` | int | no | `30` | Seconds between polls |
| | `template_dir` | string | no | the folder that holds `workflow.yml` | Order template directory, relative to that folder |
| | `label_namespace` | string | no | none | Label prefix |
| | `transitions` | map of lists | no | none | Allowed label transitions |
| | `reset_label` | string | no | none | Label reachable from any state |
| | `nonterminal_closed` | map | no | none | What to do with closed Issues that have no terminal label |
| `nonterminal_closed` | `action` | string | yes | | `reopen` or `trigger` |
| | `terminal_labels` | list | yes | | Closed Issues with any of these labels are ignored |
| | `trigger` | string | with `action: trigger` | none | Trigger label to fire |
| trigger | `label` | string | yes | | Issue label to match |
| | `handler` | string | yes | | Key in `handlers` |
| handler | `steps` | list | yes | | Steps to enqueue |
| | `on_trigger` | map | no | none | `issue_context: true` writes the Issue body and comments to `design.md` |
| | `type` | string | no | none | Special handler type (for example `reset`) |
| | `context_hook` | string | no | none | Shell command run before enqueue. Its stdout must be a JSON object (schema `context-hook-output`) and is merged into the template variables; empty stdout means no extra context. A non-zero exit raises `ContextHookError` and nothing is enqueued |
| step | `template` | string | yes | | Template name without `.md`; the file must exist |
| | `model` | string | except for `shell` | none | Model ID |
| | `id` | string | no | none | Step ID, referenced by `depends` and `resume_from` |
| | `engine` | string | no | `claude` | Engine name |
| | `depends` | list | no | `[]` | IDs of the steps this one waits for |
| | `resume_from` | string | no | none | Step whose engine session to resume (same engine required) |
| | `permission` | string | no | `text_only` at enqueue | Permission preset name |
| | `skill_name` | string | no | none | Skill the step invokes (used by the static I/O type check) |
| | `render` | string | no | `frozen` | `frozen` expands the template at enqueue; `live` expands it when the task runs |
| | `env_passthrough` | list | no | `[]` | Host variables exempt from `task_env_deny` |
| | `node_label` | string | no | none | Run the step on an [execution node](#execution-nodes) with this label; `${...}` is expanded |
| | `node_group` | string | no | none | Run steps with the same expanded name on the same [execution node](#execution-nodes) |

Templates use `${name}` variables. `${result_filename}` is the step's own result file name, and `${<id>_result_filename}` is that of a step listed in `depends`; read the upstream result from `jobs/${<id>_result_filename}` at run time. An undefined variable raises `TemplateVariableError`.

Step validation errors carry these codes:

| Code | Raised when |
|---|---|
| `STEP_ENGINE_UNKNOWN` | `engine` is not a known engine |
| `STEP_MODEL_REQUIRED` | `model` is missing on a non-`shell` step |
| `STEP_PERMISSION_UNKNOWN` | `permission` is not a preset name |
| `STEP_DEPENDENCY_UNKNOWN` | `depends` names an unknown step |
| `STEP_DEPENDENCY_CYCLE` | `depends` has a cycle |
| `STEP_RESUME_FROM_INVALID` | `resume_from` is unknown or uses a different engine |
| `STEP_NODE_LABEL_INVALID` / `STEP_NODE_GROUP_INVALID` | `node_label` / `node_group` is not a string, is blank or has invalid `${...}` syntax |

### exec.jsonl task fields

One JSON object per line (schema `exec-record`). When a UUID appears on several lines, the last line wins.

| Field | Type | Required | Default | Meaning |
|---|---|---|---|---|
| `uuid` | string | yes | | Task ID |
| `command` | string | yes | | Shell command |
| `depends` | list | no | `[]` | Upstream task UUIDs |
| `retry` | int | no | `0` | Retry depth |
| `annotations` | map of strings | no | `{}` | Metadata: `timeout_sec` (overrides the default task timeout), `step_name`, `env_passthrough`, `_exclusive` (`"true"`), ... |
| `result_path` | string | no | none | Result file |
| `idempotency_key` | string | no | none | De-duplication key across enqueues |
| `engine` | string | no | none | Engine name (selects the output adapter and the quota bucket) |
| `model` | string | no | none | Model ID |
| `result_finalize` | string | no | none | `preserve_nonempty` or `stdout_only` |

### `DagConfig`

The configuration of `DagEngine`. `<queue dir>` is the directory that contains `exec_jsonl_path`.

| Field | Type | Default | Meaning |
|---|---|---|---|
| `exec_jsonl_path` | `str \| Path` | required | Queue file |
| `exec_done_dir` | `str \| Path` | `<queue dir>/done` | Done-marker directory; its parent also holds the other runtime directories |
| `poll_interval` | `float` | `1.0` | Poll interval (seconds) |
| `launch_stagger` | `float` | `0.5` | Delay between launches (seconds) |
| `max_retry` | `int` | `1` | Engine-error retry budget |
| `max_repair_turns` | `int` | `1` | Repair turns per task; `0` disables them |
| `max_concurrency` | `int \| None` | `None` | Concurrent task cap |
| `engine_limits` | `dict[str, int]` | `{}` | Concurrent task cap per engine |
| `serialize_mutating` | `bool` | `False` | Run mutating tasks one at a time |
| `task_timeout` | `float \| None` | `None` | Default task timeout, and how long a shutdown waits for running tasks |
| `kill_grace` | `float` | `10.0` | SIGTERM -> SIGKILL grace (seconds) |
| `max_consecutive_failures` | `int` | `5` | Circuit breaker threshold |
| `failure_window_sec` | `float` | `60.0` | Circuit breaker window (seconds) |
| `cwd` | `str \| Path \| None` | `None` | Task working directory |
| `timezone` | `str \| None` | `None` | IANA time zone of file name and audit timestamps; `None` = machine local time |
| `lock_file` | `str \| Path \| None` | `<queue dir>/.ghdag.lock` | Single-runner lock |
| `quota_state_path` | `str \| Path \| None` | `<queue dir>/quota-gate.json` | Quota state file |
| `quota_pause_ttl_seconds` | `int \| None` | `3600` | How long a pause without a resume time lasts |
| `quota_audit_path` | `str \| Path \| None` | `<queue dir>/audit.jsonl` | Quota audit file |
| `audit_path` | `Path \| None` | `<queue dir>/audit.jsonl` | Task audit file |

### Models file (`models.yml`)

Optional engine -> allowed-model lists. Without a models file, ghdag accepts any non-empty model ID and leaves validation to the engine CLI. When a file is found, a model outside its list for that engine is rejected before launch (`EngineModelError`, `MODEL_NOT_ALLOWED`). The file is looked up in this order: an explicit path argument, `.ghdag/models.yml` (or the `models` key of `.ghdag/config.yml`); if neither applies, models are unrestricted. `load_engine_models(root=...)` looks up `<root>/.ghdag/` the same way as the working-directory search; passing both a path and `root` raises `TypeError`.

```yaml
engines:
  claude:
    - claude-sonnet-4-6
  codex:
    - gpt-5.5
  cursor:
    - auto
```

The top-level `engines` key is required and every value must be a list of strings (`ConfigLoadError` otherwise). A file that cannot be read or has a YAML syntax error also raises `ConfigLoadError`. Any top-level key other than `engines` raises `ConfigLoadError` with code `LLM_MODELS_UNKNOWN_KEY` (engine names under `engines` stay open). `ghdag llm --list-models` lists the effective allow-list per engine after the models file and any `register_engine` additions; an empty list means the engine's models are unrestricted. The bundled schema `models-file` describes the document.

### VCS sink config (`vcs.yml`)

Read by `get_sink(name)` from `.ghdag/vcs.yml` (or the `vcs` key of `.ghdag/config.yml`); git sinks are on when this file exists. Each `sinks.<name>` mapping becomes the arguments of one `GitSink`. A file that cannot be read or is not valid YAML, a top level that is not a mapping, a `sinks` or `sinks.<name>` value that is not a mapping, a missing `sinks.<name>` or a sink missing a required key raises `ConfigError` (`VCS_CONFIG_INVALID`). Unknown top-level keys (allowed: `sinks`, `audit_path`) and unknown keys in any sink raise `ConfigError` (`VCS_CONFIG_UNKNOWN_KEY`) on every `get_sink` call, whichever sink is requested. The bundled schema `vcs-config` describes the document.

```yaml
audit_path: jobs/audit.jsonl        # optional; defaults to audit_path in .ghdag/config.yml
sinks:
  notes:
    repo_root: /path/to/repo
    branch: main
    owner: host
    allow_prefixes: ["notes/"]
    push: "debounce:60"             # immediate | debounce:<sec> | manual
```

| Key | Required | Default | Meaning |
|---|---|---|---|
| `repo_root` | yes | | Repository working tree |
| `branch` | yes | | Branch to rebase onto and push |
| `owner` | yes | | Required commit subject prefix `<owner>(` |
| `allow_prefixes` | yes | | Path prefixes the sink may commit |
| `remote` | no | `origin` | Remote name |
| `push` | no | `immediate` | Push policy |
| `layer` | no | `owner` | Value of the `Layer:` trailer |

### Quota state (`quota-gate.json`)

Written by `QuotaGate` and by `ghdag quota`. Top-level keys: `schema_version` (always `1`), `engines`, `draining_engines`, `running_tasks`, and optionally `limits`, `usage` and `auth_strikes`. The bundled schema `quota-gate` describes the document.

An engine is unavailable while it is draining or while any active pause source says so. Each `engines.<name>` entry keeps a `sources` list; a source has a `kind` (`budget`, `failure`, `manual` or `drain`), `reason`, `until`, `set_by`, `observed_at` and `available`. `QuotaGate.report(kind=...)` adds or updates the source of that kind. `ghdag quota report` always records a `failure` source.

`usage.<engine>` holds the latest utilization windows an engine reported (`window_minutes`, `used_percent`, `resets_at`); today only claude reports them. They are informational and never pause an engine. `ghdag quota status` prints them together with per-engine `queued` / `running` / `idle` counts.

### Language pack (`language.yml`)

State labels, Web UI strings and extra question suffixes come from a language pack. ghdag ships English only; put a YAML file at `.ghdag/language.yml` (or name it with the `language` key of `.ghdag/config.yml`) to replace it. CLI, log and exception messages are not part of the pack. The bundled schema `language-pack` describes the document.

```yaml
state_labels:
  pending_deps: "Pending (waiting on deps)"
  pending_run: "Pending (ready)"
  running: "Running"
  deferred: "Deferred"
  ok: "Done (success)"
  fail: "Done (failed)"
  rejected: "Done (REJECTED)"
  empty: "Done (EMPTY_RESULT)"
  engine_error: "Done (ENGINE_ERROR)"
  unknown: "Done (other)"
ui:
  page_size_option: "{n} rows"
  tab_tasks: "Tasks"
  tab_bursts: "Bursts"
  col_time_tree: "Time / Tree"
  col_state: "State"
  col_engine_model: "Engine / Model"
  col_label: "Label"
  empty_tasks: "No tasks"
  col_count: "Count"
  col_last_seen: "Last seen"
  empty_bursts: "No burst data"
  confirm_stop: "Force-stop the agent process?"
question_suffixes:          # optional
  extra: []
```

`state_labels` and `ui` must contain exactly the keys shown, with non-empty string values. `question_suffixes.extra` lists line endings that, like `?`, mark engine output as a question. An unreadable or invalid-YAML file raises `GhdagError` with `code="LANGUAGE_PACK_UNREADABLE"`, unknown-key-only problems raise `code="LANGUAGE_PACK_UNKNOWN_KEY"`, and other validation errors raise `code="LANGUAGE_PACK_INVALID"`; each error carries a hint (listing the allowed keys for `LANGUAGE_PACK_UNKNOWN_KEY`).

### Schemas

Bundled JSON Schemas describe the file formats. `ghdag schema list` prints the names and `ghdag schema show <name>` prints one schema.

| Name | Describes |
|---|---|
| `workflow-config` | A workflow YAML document |
| `exec-record` | One `exec.jsonl` task line |
| `done-marker` | The body of `done/<uuid>` |
| `reply-block` | The reply block at the end of an engine result |
| `issue-status` | The output of `ghdag status --issue ... --json` |
| `context-hook-output` | The stdout of a handler `context_hook` |
| `project-config` | `.ghdag/config.yml` |
| `models-file` | `.ghdag/models.yml` |
| `vcs-config` | `.ghdag/vcs.yml` |
| `nodes-file` | The `ghdag run --nodes` file |
| `language-pack` | `.ghdag/language.yml` |
| `quota-gate` | `quota-gate.json` |

## Error Reference

Every exception type defined in ghdag. `except GhdagError` catches all of them. Each type has a default `code` and `exit_code`; `GhdagError.to_dict()` returns `code`, `message`, `hint` and `exit_code`.

| Exception | Parent(s) | Code | Exit | Defined in | Raised when |
|---|---|---|---|---|---|
| `GhdagError` | `Exception` | `GHDAG_ERROR` | 1 | `ghdag.core.exceptions` (also `ghdag`) | Base class; also raised directly, for example for a missing default repository (`FORGE_REPO_MISSING`), an invalid language pack (`LANGUAGE_PACK_*`) or nodes file (`NODES_FILE_*`) |
| `ConfigError` | `GhdagError`, `ValueError` | `CONFIG_INVALID` | 3 | `ghdag.core.exceptions` | Invalid configuration or input |
| `CliUsageError` | `GhdagError` | `CLI_USAGE` | 2 | `ghdag.core.exceptions` | Invalid CLI argument combination |
| `GitHubApiError` | `GhdagError` | `GITHUB_API_ERROR` | 4 | `ghdag.core.exceptions` (also `ghdag.forge`) | A GitHub API call failed; has `status_code` |
| `AuthError` | `GitHubApiError` | `GITHUB_AUTH` | 4 | `ghdag.core.exceptions` | 401, or no token configured |
| `RateLimitError` | `GitHubApiError` | `GITHUB_RATE_LIMIT` | 4 | `ghdag.core.exceptions` | Rate limit exhausted; has `reset_at` (epoch seconds) |
| `PermissionDeniedError` | `GitHubApiError` | `GITHUB_PERMISSION_DENIED` | 4 | `ghdag.core.exceptions` | 403 / 404 on a private resource |
| `NetworkError` | `GitHubApiError` | `GITHUB_NETWORK` | 4 | `ghdag.core.exceptions` | Timeout, DNS or connection failure |
| `RunnerLockedError` | `GhdagError`, `BlockingIOError` | `RUNNER_LOCKED` | 1 | `ghdag.core.exceptions` | Another runner holds the queue lock (`<queue dir>/.ghdag.lock`) |
| `TaskResultTimeoutError` | `GhdagError`, `TimeoutError` | `TASK_RESULT_TIMEOUT` | 1 | `ghdag.core.exceptions` | `wait_result` timed out before the task's done marker appeared |
| `EngineCapabilityError` | `GhdagError`, `NotImplementedError` | `ENGINE_CAPABILITY_UNSUPPORTED` | 3 | `ghdag.core.exceptions` (also `ghdag.llm`) | The engine cannot honour a `Permission` field or `resume_session_id` |
| `InputFileNotFoundError` | `GhdagError`, `FileNotFoundError` | `INPUT_FILE_NOT_FOUND` | 3 | `ghdag.core.exceptions` | `md_read` / `md_append` target or `TemplateOrderBuilder` template (`<step_id>.md`) does not exist, a bundled `ghdag ui` static file is missing, or a workflow, tool or `exec.jsonl` path passed to a loader does not exist |
| `ForgeLockTimeoutError` | `GhdagError`, `TimeoutError` | `FORGE_LOCK_TIMEOUT` | 1 | `ghdag.core.exceptions` | A `LocalForge` counter or comment lock was not acquired within 30 seconds |
| `ForgeCapabilityError` | `GhdagError`, `NotImplementedError` | `FORGE_CAPABILITY_UNSUPPORTED` | 3 | `ghdag.core.exceptions` | The forge backend does not support the operation (`LocalForge.graphql`) |
| `GitHubGraphQLError` | `GitHubApiError`, `RuntimeError` | `GITHUB_GRAPHQL_ERROR` | 4 | `ghdag.core.exceptions` | `GitHubClient.pr_ready` got a GraphQL `errors` response, or the PR has no `node_id` (code `GITHUB_NODE_ID_MISSING`) |
| `GitHubCliError` | `GhdagError`, `RuntimeError` | `GITHUB_CLI_ERROR` | 1 | `ghdag.core.exceptions` | A `python -m ghdag.github_cli` command failed outside argument parsing (also wraps uncoded `ValueError` / `KeyError` / `RuntimeError`) |
| `LLMParseError` | `GhdagError` | `LLM_OUTPUT_NOT_JSON` | 3 | `ghdag.core.exceptions` | Engine output does not match `output_format`; has `raw`, `reason` |
| `ValidationError` | `ConfigError` | `WORKFLOW_INVALID` | 3 | `ghdag.workflow.loader` | Invalid workflow YAML |
| `ContextHookError` | `ConfigError` | `CONTEXT_HOOK_FAILED` | 3 | `ghdag.workflow.dispatcher` | A `context_hook` exited non-zero or printed invalid JSON |
| `TemplateVariableError` | `ConfigError`, `KeyError` | `TEMPLATE_UNDEFINED_VARIABLE` | 3 | `ghdag.pipeline.order` (also `ghdag.pipeline`) | A template variable is undefined |
| `DependencyError` | `ConfigError` | `STEP_DEPENDENCY_INVALID` | 3 | `ghdag.pipeline.llm_pipeline` | Invalid step dependencies |
| `ModelValidationError` | `GhdagError` | `STEP_MODEL_INVALID` | 3 | `ghdag.pipeline.config` | Invalid model configuration |
| `DuplicateTaskError` | `GhdagError`, `ValueError` | `EXEC_DUPLICATE_TASK` | 3 | `ghdag.io.exec_jsonl` | An append would duplicate an active task UUID or idempotency key |
| `EngineModelError` | `ConfigError` | `ENGINE_MODEL_INVALID` | 3 | `ghdag.llm.engines` (also `ghdag.llm`) | Unknown engine, or model not in the allow-list |
| `ConfigLoadError` | `GhdagError`, `ValueError` | `LLM_MODELS_CONFIG_INVALID`, `LLM_MODELS_UNKNOWN_KEY` | 3 | `ghdag.llm._config` | Models file missing (given path), unreadable, not valid YAML, or invalid structure, or the `models` path in `.ghdag/config.yml` does not exist |
| `AdapterNotFoundError` | `GhdagError`, `ValueError` | `ADAPTER_NOT_FOUND` | 3 | `ghdag.core.command` | No command adapter for an engine name |
| `ReplyBlockError` | `ConfigError` | `REPLY_BLOCK_INVALID` | 3 | `ghdag.core.reply_block` | Invalid reply block in an engine result |
| `FanoutError` | `ConfigError` | `FANOUT_INVALID` | 3 | `ghdag.dag.fanout` | Invalid fan-out specification |
| `RecoverError` | `GhdagError` | `RECOVER_NOT_POSSIBLE` | 1 | `ghdag.dag.recover` | A recover plan, or its execution, is not possible |
| `ToolRegistryError` | `GhdagError` | `TOOL_REGISTRY_INVALID` | 3 | `ghdag.tool.exceptions` | Tool definition naming violation, duplicate name, a file that fails to import, or a missing or invalid module-level tool variable |
| `PathTraversalError` | `GhdagError`, `ValueError` | `PATH_TRAVERSAL` | 3 | `ghdag.core.models.files` | A Markdown path escapes the repository root |
| `AppendRecoverError` | `GhdagError`, `ValueError` | `APPEND_RECOVER_FAILED` | 1 | `ghdag.files.append` | `md_append` cannot recover a partial append |
| `NodeInputError` | `ConfigError` | `NODE_INPUT_INVALID` | 3 | `ghdag.dag._process_host` | A DAG node input file is outside the base directory, missing, empty or contains NUL; has `path`, `reason` |
| `OwnershipError` | `GhdagError`, `ValueError` | `VCS_OWNERSHIP` | 1 | `ghdag.vcs.sink` (also `ghdag.vcs`) | A sink path is absolute, contains `..` or is outside `allow_prefixes`, no paths were given, or the commit subject does not start with `<owner>(` |
| `ConflictError` | `GhdagError`, `RuntimeError` | `VCS_CONFLICT` | 1 | `ghdag.vcs.sink` (also `ghdag.vcs`) | The rebase onto the remote conflicted; the local versions were saved under `inbox/` (`inbox_paths`) |
| `GitCommandError` | `GhdagError`, `RuntimeError` | `GIT_COMMAND_FAILED` | 1 | `ghdag.vcs.sink` (also `ghdag.vcs`) | A git command inside a sink failed, a rebase refused to start, or a leftover rebase state has unmerged paths |

The public API also raises standard exceptions: `ValueError` (unknown permission preset, invalid container settings, invalid push policy).

### CLI exit codes

| Exit code | Meaning |
|---|---|
| 0 | Success |
| 1 | Operational failure (for example `RecoverError`, a trigger that dispatched nothing, a burst found by `audit-query --burst-detect`) |
| 2 | CLI usage (`CliUsageError`, argparse errors, a command group such as `dag`, `tools`, `quota`, `node` or `schema` called without a subcommand) |
| 3 | Configuration or input validation (`ConfigError` and its subclasses such as `NodeInputError`, `EngineCapabilityError`, `InputFileNotFoundError`, `ForgeCapabilityError`) |
| 4 | GitHub API errors (`GitHubApiError` and its subclasses) |

`ghdag llm` is the exception: it exits with the engine's own code (see [Behavior notes](#behavior-notes)).

Some errors use a base exception type with a more specific `code`:

| Code | Exception | Exit | Raised when |
|---|---|---|---|
| `FORGE_UNKNOWN` | `ConfigError` | 3 | `GHDAG_FORGE` or `forge` in `.ghdag/config.yml` is neither `github` nor `local` |
| `FORGE_REPO_MISSING` | `GhdagError` | 1 | No repository can be determined: no `repo` argument, `GITHUB_REPOSITORIES` or `repositories` in `.ghdag/config.yml` |
| `STEP_CWD_INVALID` | `ConfigError` | 3 | A step `cwd` is relative, or `queue_dir` is relative while a step sets `cwd` |
| `FORGE_ROOT_MISSING` | `ConfigError` | 3 | `local` backend without `GHDAG_FORGE_ROOT` or `forge_root` in `.ghdag/config.yml` |
| `WORKFLOW_TRANSITIONS_MISSING` | `ConfigError` | 3 | `python -m ghdag.workflow.state_machine` with a workflow that has no `transitions` |
| `TRANSITION_REFUSED` | `GhdagError` | 1 | `python -m ghdag.workflow.state_machine` when the transition is refused or the label is not applied |
| `RENDER_TEMPLATE_NOT_FOUND` | `CliUsageError` | 2 | `python -m ghdag.workflow.render` with a template file that does not exist |
| `RENDER_TEMPLATE_UNDEFINED_VARIABLE` | `CliUsageError` | 2 | `python -m ghdag.workflow.render` with a template variable that is not passed as `key=value` |
| `SCHEMA_UNKNOWN` | `ConfigError` | 3 | `ghdag schema show` with an unknown name |
| `MCP_ARGUMENT_INVALID` | `ConfigError` | 3 | An MCP `tools/call` with unknown keys, invalid types or conflicting shapes; a `ghdag_read` path that `--read-path` does not allow |
| `UI_REPO_ROOT_NOT_FOUND` | `CliUsageError` | 2 | `ghdag ui --repo-root` names a path that is not an existing directory |
| `UI_BIND_FAILED` | `GhdagError` | 1 | `ghdag ui` cannot bind `--host` / `--port` (for example the port is already in use) |
| `WORKFLOWS_DIR_NOT_FOUND` | `CliUsageError` | 2 | `ghdag validate`, `ghdag watch` or `ghdag trigger` when the workflows directory does not exist |
| `WORKFLOWS_DIR_NOT_A_DIRECTORY` | `CliUsageError` | 2 | `ghdag validate` when the workflows path exists but is not a directory (for example a workflow file) |
| `WORKFLOW_NONE_FOUND` | `ConfigError` | 3 | `ghdag trigger` when the workflows directory has no workflow YAML files |
| `WORKFLOW_NOT_FOUND` | `CliUsageError` | 2 | `ghdag trigger --workflow` names a workflow that is not present |
| `WORKFLOW_AMBIGUOUS` | `CliUsageError` | 2 | `ghdag trigger` when more than one workflow matches and `--workflow` was omitted |
| `HANDLER_NOT_FOUND` | `CliUsageError` | 2 | `ghdag trigger --handler` names a handler that the workflow does not define |
| `STATUS_TARGET_REQUIRED` | `CliUsageError` | 2 | `ghdag status` without `--issue` or `--running` |
| `STATUS_HANDLER_WORKFLOW_REQUIRED` | `CliUsageError` | 2 | `ghdag status --issue` without both `--handler` and `--workflow` |
| `STATUS_INPUT_INVALID` | `ConfigError` | 3 | `issue_status()` without both `handler` and `workflow` |
| `TASK_QUEUE_INPUT_INVALID` | `ConfigError` | 3 | `TaskQueue.write_order` with an empty `engine` |
| `TASK_OUTCOME_INVALID` | `ConfigError` | 3 | `TaskResult` built with an `outcome` that is not a `TaskOutcome` value |
| `LLM_ROUTE_EMPTY` | `ConfigError` | 3 | `ghdag.llm.call` with an empty `route` |
| `ENGINE_INPUT_MODE_INVALID` | `ConfigError` | 3 | `render_exec_command` with an `EngineSpec` whose `input_mode` is unknown |
| `SANDBOX_CONTAINER_UNSUPPORTED` | `ConfigError` | 3 | `build_llm_cmd` (and so `ghdag.llm.call`) with `sandbox="container"` |
| `ENGINE_UNKNOWN` | `ConfigError` | 3 | `build_permission_flags` with an engine that is not registered |
| `TASK_RESULT_TIMEOUT` | `TaskResultTimeoutError` | 1 | `wait_result` timed out before the task's done marker appeared |
| `DAG_QUOTA_STATE_PATH_MISSING` | `ConfigError` | 3 | `DagConfig.quota_state_path` is not set when the DAG engine starts |
| `FORGE_LOCK_TIMEOUT` | `ForgeLockTimeoutError` | 1 | A `LocalForge` counter or comment lock was not acquired in time |
| `GITHUB_CLI_JQ_MISSING` | `GitHubCliError` | 1 | `github_cli` `--jq` query too complex for the built-in evaluator and no `jq` binary |
| `GITHUB_CLI_API_UNSUPPORTED` | `GitHubCliError` | 1 | `github_cli api` path is not a typed route and the forge has no `api_request` |
| `GITHUB_CLI_REPO_NOT_FOUND` | `GitHubCliError` | 1 | `github_cli repo view` target repository does not exist |
| `EXEC_JSONL_NOT_FOUND` | `GhdagError` | 1 | `ghdag run` when `exec.jsonl` does not exist |
| `EXEC_JSONL_NOT_A_FILE` | `GhdagError` | 1 | `ghdag run` when the `exec.jsonl` path is a directory or another non-regular file |
| `EXEC_JSONL_UNREADABLE` | `GhdagError` | 1 | `ghdag run` when `exec.jsonl` is a regular file that cannot be opened |
| `QUEUE_DIR_NOT_FOUND` | `GhdagError` | 1 | `ghdag cleanup` or `cleanup_queue` when the queue directory does not exist |
| `TOOLS_DIR_NOT_FOUND` | `GhdagError` | 1 | `ghdag tools list` when the `--path` directory does not exist |
| `TOOLS_PATH_NOT_A_DIRECTORY` | `ToolRegistryError` | 3 | `ghdag tools list` (and `ToolRegistry.discover`) when the `--path` exists but is not a directory |
| `HOOKS_IMPORT_FAILED` | `GhdagError` | 1 | `ghdag run --hooks` when a hook module cannot be imported |
| `HOOKS_CLASS_NOT_FOUND` | `GhdagError` | 1 | `ghdag run --hooks` when no suitable hook class is found in a module |
| `TASK_NOT_RUNNING` | `GhdagError` | 1 | `ghdag dag cancel` when the UUID is not in `running/` and not a waiting exclusive gate |
| `LANGUAGE_PACK_INVALID` | `GhdagError` | 1 | Language pack top level is not a mapping, has missing keys, empty values or a malformed `question_suffixes` |
| `LANGUAGE_PACK_UNKNOWN_KEY` | `GhdagError` | 1 | Language pack has only unknown-key problems; the hint lists the allowed keys |
| `LANGUAGE_PACK_UNREADABLE` | `GhdagError` | 1 | Language pack file cannot be read or is not valid YAML |
| `NODES_FILE_INVALID` | `GhdagError` | 1 | The nodes file cannot be read or is invalid |
| `NODES_FILE_UNKNOWN_KEY` | `GhdagError` | 1 | The nodes file has a top-level or entry key that is not allowed; the hint lists the allowed keys |
| `QUOTA_INVALID_INPUT` | `GhdagError` | 1 | `ghdag quota *` when a datetime or engine name argument is invalid |
| `QUOTA_INVALID_INPUT` | `ConfigError` | 3 | `QuotaGate` methods and quota report ops given an invalid argument |
| `LLM_PROMPT_REQUIRED` | `CliUsageError` | 2 | `ghdag llm` with no prompt argument, and stdin is a terminal or empty |
| `AUDIT_QUERY_MODE_REQUIRED` | `CliUsageError` | 2 | `ghdag audit-query` without `--correlation-id` or `--burst-detect` |
| `AUDIT_QUERY_MODE_CONFLICT` | `CliUsageError` | 2 | `ghdag audit-query` with both `--correlation-id` and `--burst-detect` |
| `AUDIT_QUERY_INVALID_SINCE` | `CliUsageError` | 2 | `ghdag audit-query --correlation-id` with an unparseable `--since` value |
| `ENV_MOVED` | `ConfigError` | 3 | A [moved environment variable](#moved-environment-variables) is set |
| `PROJECT_CONFIG_INVALID` | `ConfigError` | 3 | `.ghdag/config.yml` is not valid YAML, is not a mapping, or has a `call_observers` entry that is not `module:callable` |
| `PROJECT_CONFIG_TYPE` | `ConfigError` | 3 | A `.ghdag/config.yml` value has the wrong type |
| `PROJECT_CONFIG_UNKNOWN_KEY` | `ConfigError` | 3 | `.ghdag/config.yml` has an unknown key |
| `LLM_MODELS_FILE_MOVED` | `ConfigError` | 3 | `./llm-models.yml` exists and no models file is configured under `.ghdag/`; move it to `.ghdag/models.yml` |
| `PROJECT_FILE_RENAMED` | `ConfigError` | 3 | `.ghdag/redact.yml` exists without a `redact` key; rename it to `redact.txt` |
| `VCS_CONFIG_INVALID` | `ConfigError` | 3 | The VCS sink config cannot be read, is not valid YAML, is not a mapping, has a `sinks` or `sinks.<name>` value that is not a mapping, lacks `sinks.<name>`, or a sink lacks a required key |
| `VCS_CONFIG_UNKNOWN_KEY` | `ConfigError` | 3 | The VCS sink config has a top-level key other than `sinks` / `audit_path`, or a sink key not in the key table; the hint lists the allowed keys |
| `LLM_MODELS_UNKNOWN_KEY` | `ConfigLoadError` | 3 | The models file has a top-level key other than `engines`; the hint lists the allowed keys |
| `LLM_MODELS_CONFIG_INVALID` | `ConfigLoadError` | 3 | Models file missing (given path), unreadable, not valid YAML, or invalid structure, or the `models` path in `.ghdag/config.yml` does not exist |
| `ENGINE_MODULE_IMPORT_FAILED` | `ConfigError` | 3 | A module in `engine_modules` cannot be imported |
| `CALL_OBSERVER_IMPORT_FAILED` | `ConfigError` | 3 | A `call_observers` entry cannot be imported or is not callable |
| `WORKFLOW_FILE_MISPLACED` | `ValidationError` | 3 | A workflow YAML file sits directly in the workflows directory instead of `<folder>/workflow.yml` |

The `STEP_*` codes of workflow validation are listed under [Workflow YAML](#workflow-yaml).

### Related types that are not exceptions

| Type | Defined in | Meaning |
|---|---|---|
| `FailureClass` | `ghdag.core.models.metrics` (also `ghdag.metrics`) | Enum of task failure classes: `TIMEOUT`, `REJECTED`, `ENGINE_ERROR`, `QUOTA_EXHAUSTED`, `AUTH`, `ENGINE_ENVIRONMENT_ERROR`, `INTERACTIVE_PROMPT`, `PROCESS_ERROR`, `PIPELINE_FAILED`, `EMPTY_RESULT`, `FANOUT_CHILD_FAILED`, `FANOUT_PARSE_FAILED`, `DEP_FAILED`, `UNKNOWN_FAILURE` |
| `EngineError` | `ghdag.core.ports.output` (also `ghdag.llm`) | Dataclass returned by `EngineOutputAdapter.extract_error` (`kind`, `message`, `retryable`, `resume_at`) |
| `EngineErrorKind` | `ghdag.core.ports.output` | Enum: `CAPACITY`, `RATE_LIMIT`, `AUTH`, `QUOTA_EXHAUSTED`, `UNKNOWN` |
| `QuotaWindow` | `ghdag.core.models.metrics` | One utilization window an engine reported (`window_minutes`, `used_percent`, `resets_at`) |
| `TypeCheckError` | `ghdag.workflow.typecheck` | Dataclass describing a skill I/O mismatch between steps |
| `WaitQuotaParseError` | `ghdag.dag._util` | Dataclass describing a `status: wait_quota` reply block that could not be parsed (or a missing one); the task is then treated as failed |
| `CommitResult` | `ghdag.vcs.sink` (also `ghdag.vcs`) | Outcome of a sink call (`committed`, `pushed`, `skipped`, `reason`, `sha`, `paths`, `recovered_rebase`, `autostash_ref`) |

## Guarantees and limits

ghdag documents what the current code actually does. The guarantees below apply **on one machine** (the host where the runner and queue directory live). They are not a promise beyond that scope.

### One machine

| Topic | What the runner does |
|---|---|
| Scope | Guarantees cover the queue directory, its runtime state and the local or SSH-launched processes the runner controls on that deployment |
| One runner per queue | `DagEngine` takes an exclusive `fcntl` lock on `<queue dir>/.ghdag.lock`; a second runner on the same queue raises `RunnerLockedError` (`RUNNER_LOCKED`, exit code 1) immediately |
| Done markers | `mark_done` writes `done/<uuid>` under an `fcntl` lock on the marker file |
| Execution nodes | Task state stays on the runner machine. When `ssh` fails before a task starts, the task returns to waiting and the node is skipped for 60 seconds (`node-unreachable.json`) |
| Multiple machines | ghdag does not coordinate queues across hosts. There is no cross-machine recovery or ownership guarantee |

### Runner restart

When the runner starts, it reads `running/<uuid>.json` and decides whether to adopt the process, relaunch the task or close it (`OrphanAdopter.adopt` / `reap` in `orphans.py`). Outcomes depend on the file, whether `interrupted_at` was recorded at shutdown, whether the process group still exists, and whether the task is exclusive (`annotations._exclusive` / `"true"`).

| State in `running/` | Non-exclusive task | Exclusive task (`_exclusive`) |
|---|---|---|
| Corrupt or unreadable JSON | `ORPHANED_ON_RESTART` | `ORPHANED_ON_RESTART` |
| Interrupted (`interrupted_at` set), process still alive | Stop it (SIGTERM, then SIGKILL after `kill_grace`), then relaunch | Adopt (keep running) |
| Interrupted, process already dead | Relaunch | `ORPHANED_ON_RESTART` (not rerun) |
| No interruption record, process alive | Adopt | Adopt |
| No interruption record, process dead | Relaunch | `ORPHANED_ON_RESTART` |

- **Relaunch** reuses the same task UUID once. The runner sets `GHDAG_PREVIOUS_ATTEMPT=interrupted` on that attempt. After `_MAX_INTERRUPTED_RERUNS` (1) relaunch, the task is closed with `ORPHANED_ON_RESTART`.
- **Adopt** means the new runner does not own the task's stdout or exit code. When the adopted process eventually exits, `reap` applies the same rules as for a dead process (non-exclusive tasks may still be relaunched once).
- Non-exclusive task commands may therefore run **twice** (at least once, at most twice). Commands should tolerate a second run; use `GHDAG_PREVIOUS_ATTEMPT` to handle leftovers from an interrupted attempt.

### Records

What typically remains after tasks finish:

- Done markers under `done/<uuid>`
- Lifecycle lines in `audit.jsonl` (and rotated `audit.<UTC timestamp>.jsonl` files)
- Result files and stderr logs where a task wrote them

Audit and metrics files are ordinary append-only logs. Lines are not chained with hashes or signatures.

When a record cannot be written (`OSError`, including rotation failure), ghdag emits a `logging` record at level WARNING (message starting `[audit] warning: …`, `[md_write] warning: …` or `[md_promote] warning: …`) and continues the run. The logger names are `ghdag.io.audit`, `ghdag.io._rotate`, `ghdag.files.writer`, `ghdag.files.promote` and `ghdag.metrics.recorder` (metrics write failures log a WARNING; a failure to write `<output>.errors.log` logs an ERROR). Gaps in the audit trail are possible. Operators who cannot tolerate missing records should watch their configured log handlers (and disk space) for those warnings. Without any logging configuration, Python's last-resort handler still prints WARNING records to stderr.

### Retention

**How long to keep records, and where, is the operator's decision.** ghdag rotates and archives but does not delete audit history by itself.

| Mechanism | Behavior |
|---|---|
| `audit.jsonl` rotation | When the file exceeds 64 MiB it is renamed to `audit.<UTC timestamp>.jsonl` (for example `audit.2026-01-31T09-00-00.jsonl`). ghdag does not delete `audit.jsonl` or any rotated audit file |
| `ghdag cleanup` | Moves completed task orders, results and stderr under `<archive>/YYYY-MM/` (orphans under `<archive>/YYYY-MM/orphan/`). It removes the matching `exec.jsonl` lines and done markers for archived tasks. It does **not** modify `audit.jsonl` or existing archive contents |
| Deletion and off-site copy | Outside ghdag: operators choose retention, storage location and when to remove old audit or archive files |

## Not in Scope

- Not a hosted CI service: ghdag runs where you start it and uses no hosted runners.
- Not an LLM SDK: engines are invoked through their own CLIs, and ghdag never calls a model HTTP API.
- Not a distributed scheduler: one runner per queue directory, coordinated through local files and `fcntl` locks. See [Guarantees and limits](#guarantees-and-limits) for what is guaranteed on one machine.
- Not a general git client: `ghdag.vcs` commits only owned path prefixes and never resolves a conflict for you.
- No agents, personas or chat integrations: applications build those on top of the intake and execution primitives.

## API Stability

ghdag is pre-1.0 (`0.Y.Z`) and follows SemVer's rule for major version zero: anything may change.

- A `Y` release contains incompatible changes: removing or renaming public symbols, CLI options or file format fields, or changing them incompatibly. Removals and breaking changes are listed under "Removed", "Breaking" or "Changed" in the changelog.
- A `Z` release contains everything else: additions to the public surface (new symbols, CLI options, file format fields), fixes, internal changes and documentation.
- The public surface is what this README documents: the `__all__` of `ghdag` and of each `ghdag.<package>`, the CLI, the file formats and their bundled schemas, and the environment variables.

Pin an exact tag in production and read [CHANGELOG.md](./CHANGELOG.md) before upgrading.

## License

MIT License (SPDX: `MIT`), matching `pyproject.toml` `license = "MIT"`. See [`LICENSE`](LICENSE).
