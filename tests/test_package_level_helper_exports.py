"""Package-level exports are the same objects as their deep-path names."""

from __future__ import annotations

import importlib

import pytest

EXPORTS = [
    ("ghdag.io", "interpret_done", "ghdag.io.done", "interpret_done"),
    ("ghdag.io", "is_done", "ghdag.io.done", "is_done"),
    ("ghdag.io", "mark_done", "ghdag.io.done", "mark_done"),
    ("ghdag.io", "read_done_content", "ghdag.io.done", "read_done_content"),
    ("ghdag.io", "DuplicateTaskError", "ghdag.io.exec_jsonl", "DuplicateTaskError"),
    ("ghdag.io", "check_idempotency", "ghdag.io.exec_jsonl", "check_idempotency"),
    ("ghdag.io", "extract_uuid", "ghdag.io.exec_jsonl", "extract_uuid"),
    ("ghdag.io", "parse_idempotency_key", "ghdag.io.exec_jsonl", "parse_idempotency_key"),
    ("ghdag.io", "append_exec_records", "ghdag.io.exec_jsonl", "append"),
    ("ghdag.io", "write_rate_limit_audit", "ghdag.io.audit", "write_rate_limit_audit"),
    ("ghdag.io", "QUEUE_FILE_RE", "ghdag.core.vocabulary", "QUEUE_FILE_RE"),
    ("ghdag.config", "ghdag_task_records", "ghdag.config.env", "ghdag_task_records"),
    ("ghdag.config", "resolve_runtime_paths", "ghdag.config.env", "resolve_runtime_paths"),
    ("ghdag.config", "load_project_config", "ghdag.config.project", "load_project_config"),
    ("ghdag.config", "resolve_settings", "ghdag.config.project", "resolve_settings"),
    ("ghdag.config", "LanguagePack", "ghdag.config.language", "LanguagePack"),
    ("ghdag.config", "STATE_IDS", "ghdag.config.language", "STATE_IDS"),
    ("ghdag.config", "UI_KEYS", "ghdag.config.language", "UI_KEYS"),
    ("ghdag.config", "get_language_pack", "ghdag.config.language", "get_language_pack"),
    ("ghdag.config", "load_language_pack", "ghdag.config.language", "load_language_pack"),
    ("ghdag.dag", "DONE_ORPHANED_ON_RESTART", "ghdag.core.vocabulary", "DONE_ORPHANED_ON_RESTART"),
    ("ghdag.dag", "DONE_REJECTED_FINAL", "ghdag.core.vocabulary", "DONE_REJECTED_FINAL"),
    ("ghdag.dag", "pick_node", "ghdag.dag._nodes", "pick_node"),
    ("ghdag.pipeline", "build_permission_flags", "ghdag.core.command", "build_permission_flags"),
    ("ghdag.pipeline", "render_exec_command", "ghdag.core.command", "render_exec_command"),
    ("ghdag.workflow", "collect_workflows", "ghdag.workflow.loader", "collect_workflows"),
    ("ghdag.workflow", "load_workflow_file", "ghdag.workflow.loader", "load_workflow_file"),
    ("ghdag.workflow", "trigger", "ghdag.workflow.oneshot", "trigger"),
    ("ghdag.workflow", "TriggerResult", "ghdag.workflow.oneshot", "TriggerResult"),
    ("ghdag.workflow", "TriggerStatus", "ghdag.workflow.oneshot", "TriggerStatus"),
    ("ghdag.llm", "looks_like_question", "ghdag.llm.adapters.failure_classification", "looks_like_question"),
    ("ghdag.llm", "reconstruct_assistant_turns", "ghdag.llm.adapters.cursor_stream", "reconstruct_assistant_turns"),
    ("ghdag", "EnginePausedError", "ghdag.core.exceptions", "EnginePausedError"),
    ("ghdag.dag", "DONE_RESUME_FAILED", "ghdag.core.vocabulary", "DONE_RESUME_FAILED"),
    ("ghdag.dag", "DONE_RESUME_UNAVAILABLE_PREFIX", "ghdag.core.vocabulary", "DONE_RESUME_UNAVAILABLE_PREFIX"),
    ("ghdag.dag", "DONE_FANOUT_CHILD_FAILED", "ghdag.core.vocabulary", "DONE_FANOUT_CHILD_FAILED"),
    ("ghdag.dag", "ENV_TASK_UUID", "ghdag.dag._process_host", "ENV_TASK_UUID"),
]


@pytest.mark.parametrize(
    ("package", "exported_name", "source_module", "source_name"), EXPORTS
)
def test_package_export_is_source_object(
    package: str, exported_name: str, source_module: str, source_name: str
) -> None:
    pkg = importlib.import_module(package)
    src = importlib.import_module(source_module)
    assert exported_name in pkg.__all__
    assert getattr(pkg, exported_name) is getattr(src, source_name)


def test_names_exported_from_one_package_only() -> None:
    metrics = importlib.import_module("ghdag.metrics")
    pipeline = importlib.import_module("ghdag.pipeline")
    assert not hasattr(metrics, "ghdag_task_records")
    assert not hasattr(pipeline, "QUEUE_FILE_RE")
    assert "ghdag_task_records" in importlib.import_module("ghdag.config").__all__
    assert "QUEUE_FILE_RE" in importlib.import_module("ghdag.io").__all__


def test_bare_append_is_not_in_io_all() -> None:
    io = importlib.import_module("ghdag.io")
    assert "append_exec_records" in io.__all__
    assert "append" not in io.__all__


def test_env_task_uuid_value() -> None:
    dag = importlib.import_module("ghdag.dag")
    assert dag.ENV_TASK_UUID == "GHDAG_TASK_UUID"


@pytest.mark.parametrize(
    "module", ["ghdag.dag._process_host", "ghdag.dag.task_launcher"]
)
def test_no_literal_task_uuid_env_subscript(module: str) -> None:
    import inspect

    source = inspect.getsource(importlib.import_module(module))
    assert 'env["GHDAG_TASK_UUID"]' not in source
