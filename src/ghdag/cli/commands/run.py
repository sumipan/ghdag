"""ghdag run command."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ghdag.config.env import resolve_runtime_paths
from ghdag.core.exceptions import CliUsageError, ConfigError, GhdagError
from ghdag.core.models.dag import DAG_CONFIG_LIMITS, check_dag_config_number

if TYPE_CHECKING:
    from ghdag.core.models.metrics import TaskMetrics
    from ghdag.dag.hooks import DagHooks
    from ghdag.dag.models import Task


class _RunRecorder:
    """Private audit + metrics recorder for ``ghdag run`` (issue sumipan/ghdag#8060)."""

    def __init__(
        self,
        audit_path: Path,
        metrics_path: Path,
        *,
        tz_name: str | None,
        cwd: str | Path | None = None,
    ) -> None:
        from ghdag.dag.audit_hooks import AuditHooks
        from ghdag.metrics.recorder import MetricsRecorder

        self._audit = AuditHooks(audit_path=audit_path, tz_name=tz_name, cwd=cwd)
        self._metrics = MetricsRecorder(metrics_path, tz_name=tz_name or "UTC")

    def on_task_start(self, uuid: str, task: Task) -> None:
        self._audit.on_task_start(uuid, task)

    def on_task_success(self, uuid: str, task: Task, metrics: TaskMetrics) -> None:
        self._audit.on_task_success(uuid, task, metrics)
        self._metrics.record(metrics)

    def on_task_failure(
        self,
        uuid: str,
        task: Task,
        returncode: int,
        stderr_text: str,
        metrics: TaskMetrics,
    ) -> None:
        self._audit.on_task_failure(uuid, task, returncode, stderr_text, metrics)
        self._metrics.record(metrics)

    def on_task_rejected(
        self,
        uuid: str,
        task: Task,
        retry_depth: int,
        is_final: bool,
        metrics: TaskMetrics,
    ) -> None:
        self._audit.on_task_rejected(uuid, task, retry_depth, is_final, metrics)
        self._metrics.record(metrics)

    def on_task_dep_failed(self, uuid: str, task: Task, failed_dep: str) -> None:
        self._audit.on_task_dep_failed(uuid, task, failed_dep)

    def on_task_empty_result(
        self,
        uuid: str,
        task: Task,
        stderr_text: str,
        metrics: TaskMetrics,
    ) -> None:
        self._audit.on_task_empty_result(uuid, task, stderr_text, metrics)
        self._metrics.record(metrics)

    def on_task_cancelled(self, uuid: str, task: Task) -> None:
        self._audit.on_task_cancelled(uuid, task)

    def on_task_skipped_by_upstream(
        self, uuid: str, task: Task, source_uuid: str, reason: str,
    ) -> None:
        self._audit.on_task_skipped_by_upstream(uuid, task, source_uuid, reason)

    def on_task_progress(self, uuid: str, event: dict) -> None:
        self._audit.on_task_progress(uuid, event)

    def on_task_records(
        self, uuid: str, task: Task, node: str, records: list[dict],
    ) -> None:
        for record in records:
            self._metrics.append_record(record)

    def on_shutdown(self, signum: int) -> None:
        self._audit.on_shutdown(signum)

    def check_promote_target(self, result_path: str) -> str | None:
        return None

    def set_engine(self, engine: object) -> None:
        return None


class _HookChain:
    """Compose multiple DagHooks: forward lifecycle calls; aggregate check_* hooks."""

    def __init__(self, hooks: list[DagHooks]) -> None:
        for hook in hooks:
            _require_complete_hooks(hook)
        self._hooks = hooks

    def set_engine(self, engine) -> None:
        for hook in self._hooks:
            hook.set_engine(engine)

    def _call_all(self, method: str, *args, **kwargs) -> None:
        for hook in self._hooks:
            getattr(hook, method)(*args, **kwargs)

    def on_task_start(self, uuid: str, task) -> None:
        self._call_all("on_task_start", uuid, task)

    def on_task_success(self, uuid: str, task, metrics) -> None:
        self._call_all("on_task_success", uuid, task, metrics)

    def on_task_failure(self, uuid: str, task, returncode: int, stderr_text: str, metrics) -> None:
        self._call_all("on_task_failure", uuid, task, returncode, stderr_text, metrics)

    def on_task_rejected(
        self, uuid: str, task, retry_depth: int, is_final: bool, metrics,
    ) -> None:
        self._call_all("on_task_rejected", uuid, task, retry_depth, is_final, metrics)

    def on_task_dep_failed(self, uuid: str, task, failed_dep: str) -> None:
        self._call_all("on_task_dep_failed", uuid, task, failed_dep)

    def on_task_empty_result(self, uuid: str, task, stderr_text: str, metrics) -> None:
        self._call_all("on_task_empty_result", uuid, task, stderr_text, metrics)

    def on_task_cancelled(self, uuid: str, task) -> None:
        self._call_all("on_task_cancelled", uuid, task)

    def on_task_skipped_by_upstream(
        self, uuid: str, task, source_uuid: str, reason: str,
    ) -> None:
        self._call_all("on_task_skipped_by_upstream", uuid, task, source_uuid, reason)

    def on_task_progress(self, uuid: str, event: dict) -> None:
        self._call_all("on_task_progress", uuid, event)

    def on_task_records(
        self, uuid: str, task, node: str, records: list[dict],
    ) -> None:
        self._call_all("on_task_records", uuid, task, node, records)

    def on_shutdown(self, signum: int) -> None:
        self._call_all("on_shutdown", signum)

    def check_promote_target(self, result_path: str) -> str | None:
        for hook in self._hooks:
            target = hook.check_promote_target(result_path)
            if target is not None:
                return target
        return None


def cmd_run(args) -> None:
    """Thin wrapper that builds a DagConfig and calls DagEngine.run().

    Host consumers whose custom hooks already record audit and metrics can pass
    ``--no-recorder`` to skip the built-in recorder.
    """
    if not os.path.exists(args.exec_jsonl):
        raise GhdagError(
            f"file not found: {args.exec_jsonl}",
            code="EXEC_JSONL_NOT_FOUND",
            hint=(
                "create the file (an empty file is valid) or pass "
                "the path of an existing exec.jsonl"
            ),
        )
    if not os.path.isfile(args.exec_jsonl):
        raise GhdagError(
            f"not a regular file: {args.exec_jsonl}",
            code="EXEC_JSONL_NOT_A_FILE",
            hint="pass the path of an exec.jsonl file, not a directory or special file",
        )
    try:
        with open(args.exec_jsonl, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise GhdagError(
            f"cannot open {args.exec_jsonl}: {exc.strerror or exc}",
            code="EXEC_JSONL_UNREADABLE",
            hint="check that the file is readable by the user running ghdag run",
        ) from exc
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GhdagError(
            f"{args.exec_jsonl} is not valid UTF-8: {exc.reason} at byte {exc.start}",
            code="EXEC_JSONL_UNREADABLE",
            hint="re-save the file as UTF-8 text (one JSON object per line)",
        ) from exc

    from ghdag.dag.engine import DagEngine
    from ghdag.dag.models import DagConfig

    cwd = getattr(args, "cwd", None) or str(Path(args.exec_jsonl).resolve().parent.parent)
    config = DagConfig(
        exec_jsonl_path=args.exec_jsonl,
        poll_interval=args.interval,
        cwd=cwd,
        max_concurrency=args.max_concurrency,
        task_timeout=args.task_timeout,
        quota_state_path=args.quota_state_path,
        nodes_path=getattr(args, "nodes", None),
    )
    hook_modules = args.hooks
    if getattr(args, "recorder", True):
        runtime = resolve_runtime_paths(args.exec_jsonl)
        recorder = _RunRecorder(
            cast(Path, config.audit_path),
            runtime.state_dir / "metrics.jsonl",
            tz_name=config.timezone,
            cwd=config.cwd,
        )
        recorder_hook = cast("DagHooks", recorder)
        if hook_modules:
            loaded: list[DagHooks] = [
                _load_hooks(module_path) for module_path in hook_modules
            ]
            hooks: DagHooks = _HookChain([recorder_hook, *loaded])
        else:
            hooks = _HookChain([recorder_hook])
    elif hook_modules:
        loaded = [_load_hooks(module_path) for module_path in hook_modules]
        hooks = loaded[0] if len(loaded) == 1 else _HookChain(loaded)
    else:
        from ghdag.dag.audit_hooks import AuditHooks

        hooks = AuditHooks(
            audit_path=config.audit_path, tz_name=config.timezone, cwd=config.cwd
        )
    engine = DagEngine(config, hooks)
    if hooks is not None:
        hooks.set_engine(engine)
    engine.run()


def _require_complete_hooks(hooks: object) -> DagHooks:
    from ghdag.core.ports.contract import require_methods
    from ghdag.dag.hooks import HOOKS_INCOMPLETE_HINT, DagHooks

    require_methods(
        hooks,
        DagHooks,
        kind="hooks class",
        code="HOOKS_INCOMPLETE",
        hint=HOOKS_INCOMPLETE_HINT,
    )
    return cast(DagHooks, hooks)


def _load_hooks(module_path: str) -> DagHooks:
    """Instantiate and return a DagHooks implementation class from a module path.

    Class lookup order:
    1. If the module has a `HOOKS_CLASS` attribute, use it
    2. Otherwise, use the first public class that has `on_task_success`

    Raises:
        GhdagError: If the module or the class cannot be found
    """
    import importlib
    import inspect

    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise GhdagError(
            f"cannot import hooks module '{module_path}': {exc}",
            code="HOOKS_IMPORT_FAILED",
            hint=(
                "pass --hooks as an importable module path (for example mypkg.hooks) "
                "reachable from the current directory or PYTHONPATH"
            ),
        ) from exc

    if hasattr(module, "HOOKS_CLASS"):
        return _require_complete_hooks(module.HOOKS_CLASS())

    for _, obj in inspect.getmembers(module, inspect.isclass):
        if obj.__module__ == module.__name__ and hasattr(obj, "on_task_success"):
            return _require_complete_hooks(obj())

    raise GhdagError(
        f"no DagHooks-compatible class found in module '{module_path}'",
        code="HOOKS_CLASS_NOT_FOUND",
        hint=(
            "define HOOKS_CLASS or a class with on_task_success "
            f"in module '{module_path}'"
        ),
    )


def _dag_config_option(name: str, option: str):
    """Return an argparse ``type=`` converter that applies the ``DagConfig`` limit."""
    limit = DAG_CONFIG_LIMITS[name]

    def convert(text: str):
        try:
            value = limit.kind(text)
        except (ValueError, OverflowError):
            raise argparse.ArgumentTypeError(
                f"invalid value {text!r}: expected {limit.describe()}"
            ) from None
        try:
            check_dag_config_number(name, value)
        except ConfigError as exc:
            raise CliUsageError(
                f"argument {option}: invalid value {text!r}: expected {limit.describe()}",
                code=exc.code,
                hint=f"pass {option} as {limit.describe()}",
            ) from None
        return value

    convert.__name__ = limit.kind.__name__
    return convert


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    run_parser = subparsers.add_parser(
        "run", allow_abbrev=False, help="Run exec.jsonl via DagEngine",
    )
    run_parser.add_argument("exec_jsonl", help="Path to exec.jsonl file")
    run_parser.add_argument(
        "--interval-sec",
        type=_dag_config_option("poll_interval", "--interval-sec"),
        default=1.0,
        dest="interval",
        metavar="SEC",
        help="Poll interval in seconds (default: 1.0)",
    )
    run_parser.add_argument(
        "--task-timeout",
        type=_dag_config_option("task_timeout", "--task-timeout"),
        default=None,
        dest="task_timeout",
        metavar="SEC",
        help="Per-task timeout in seconds (default: no limit)",
    )
    run_parser.add_argument(
        "--quota-state-path",
        default=None,
        dest="quota_state_path",
        metavar="PATH",
        help=(
            "Path to quota gate state JSON "
            "(default: <exec.jsonl parent>/quota-gate.json)"
        ),
    )
    run_parser.add_argument(
        "--hooks",
        action="append",
        default=None,
        metavar="MODULE",
        help="Python module path for DagHooks implementation (repeatable)",
    )
    run_parser.add_argument(
        "--max-concurrency",
        type=_dag_config_option("max_concurrency", "--max-concurrency"),
        default=None,
        metavar="N",
        help="Maximum number of concurrent tasks (default: unlimited)",
    )
    run_parser.add_argument(
        "--nodes",
        default=None,
        dest="nodes",
        metavar="PATH",
        help="YAML file listing remote SSH execution nodes",
    )
    run_parser.add_argument(
        "--no-recorder",
        action="store_false",
        dest="recorder",
        help="Disable the built-in audit/metrics recorder",
    )
    run_parser.set_defaults(func=cmd_run, recorder=True)
    return cast(argparse.ArgumentParser, run_parser)
