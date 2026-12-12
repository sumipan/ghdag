"""Runtime-side checks for curated package ``__all__`` and import boundaries."""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any

import pytest

# Issue Refs #6587 — runtime modules and their public ``__all__`` contracts.
CURATED_RUNTIME_EXPORTS: dict[str, frozenset[str]] = {
    "ghdag.cleanup": frozenset(),
    "ghdag.config": frozenset(),
    "ghdag.core": frozenset(),
    "ghdag.dag": frozenset(
        {
            "AuditHooks",
            "DagConfig",
            "DagEngine",
            "DagHooks",
            "DONE_SUCCESS",
            "FanOutSpec",
            "PIPELINE_WAIT_QUOTA",
            "Task",
            "WaitQuotaSignal",
            "check_pipeline_status",
            "default_check_rejected",
            "execute_recover",
            "extract_tee_target",
            "find_reply_block",
            "split_reply_block",
            "parse_fanout_spec",
            "parse_reply_block",
            "parse_wait_quota_signal",
            "PIPELINE_REPLY_BLOCK_FAILED",
            "plan_recover",
            "REPLY_BLOCK_INFO",
            "ReplyBlockError",
            "running_uuids_from_queue_dir",
        }
    ),
    "ghdag.files": frozenset({"md_read", "md_write"}),
    "ghdag.github_cli": frozenset(),
    "ghdag.io": frozenset({"done", "exec_jsonl", "queue", "redact", "sessions"}),
    "ghdag.llm": frozenset(
        {
            "ENGINE_DEFAULTS",
            "ENGINE_SPECS",
            "EngineError",
            "EngineErrorKind",
            "EngineModelError",
            "EngineOutputAdapter",
            "EngineSpec",
            "InputMode",
            "PERMISSIONS",
            "PromptFlag",
            "CallObservation",
            "classify_common_failure",
            "container_prefix",
            "register_engine",
            "supports_capability",
            "Permission",
            "LLMResult",
            "SessionRecord",
            "TEXT_ONLY",
            "DANGEROUS_FULL_ACCESS",
            "call",
            "list_engines",
            "load_engine_models",
            "validate_engine_model",
        }
    ),
    "ghdag.mcp": frozenset(),
    "ghdag.schemas": frozenset(),
    "ghdag.status": frozenset(
        {"EXCLUSIVE_STATE_FILE", "StepStatus", "issue_status", "read_exclusive_gate"}
    ),
    "ghdag.tool": frozenset({"ToolDef"}),
    "ghdag.vcs": frozenset(
        {
            "CommitResult",
            "ConflictError",
            "LocalGitSink",
            "NullSink",
            "OwnershipError",
            "get_sink",
            "git_enabled",
        }
    ),
    "ghdag.metrics": frozenset(
        {
            "FailureClass",
            "MetricsRecorder",
            "QuotaWindow",
            "TaskMetrics",
            "TokenUsage",
        }
    ),
    "ghdag.quota": frozenset(
        {
            "QuotaGate",
            "QuotaSnapshot",
            "EngineQuotaState",
            "EngineUsage",
            "AdmissionDecision",
        }
    ),
}

# package import path, symbol, definition module for ``from ... import symbol``.
REMOVED_REEXPORTS: tuple[tuple[str, str, str], ...] = (
    ("ghdag.cleanup", "cleanup_queue", "ghdag.cleanup.orchestrator"),
    ("ghdag.cleanup", "QUEUE_FILE_RE", "ghdag.core.vocabulary"),
    ("ghdag.dag", "DefaultHooks", "ghdag.dag.hooks"),
    ("ghdag.dag", "parse_jsonl", "ghdag.dag.parser"),
    ("ghdag.files", "AppendResult", "ghdag.core.models.files"),
    ("ghdag.files", "AppendStatus", "ghdag.core.models.files"),
    ("ghdag.files", "MdFile", "ghdag.core.models.files"),
    ("ghdag.files", "PathTraversalError", "ghdag.core.models.files"),
    ("ghdag.files", "PromoteResult", "ghdag.core.models.files"),
    ("ghdag.files", "PromoteStatus", "ghdag.core.models.files"),
    ("ghdag.files", "WriteResult", "ghdag.core.models.files"),
    ("ghdag.files", "md_append", "ghdag.files.append"),
    ("ghdag.files", "md_promote", "ghdag.files.promote"),
    ("ghdag.github_cli", "API_BASE", "ghdag.github_client"),
    ("ghdag.github_cli", "GRAPHQL_URL", "ghdag.github_client"),
    ("ghdag.github_cli", "GitHubClient", "ghdag.github_client"),
    ("ghdag.llm", "JSON_ONLY", "ghdag.core.capabilities"),
    ("ghdag.llm", "LLMParseError", "ghdag.core.exceptions"),
    ("ghdag.llm", "SessionStore", "ghdag.llm.session"),
    ("ghdag.llm", "WEB_RESEARCH", "ghdag.core.capabilities"),
    ("ghdag.llm", "build_llm_cmd", "ghdag.llm.engines"),
    ("ghdag.llm", "list_models", "ghdag.llm.engines"),
    ("ghdag.mcp", "McpServer", "ghdag.mcp.server"),
    ("ghdag.mcp", "McpToolRegistry", "ghdag.mcp.tools"),
    ("ghdag.mcp", "TOOL_NAMES", "ghdag.mcp.tools"),
    ("ghdag.pipeline", "SubmittedStep", "ghdag.pipeline.llm_pipeline"),
    ("ghdag.pipeline", "get_latest_status", "ghdag.io.audit_query"),
    ("ghdag.pipeline", "parse_frontmatter", "ghdag.pipeline.state"),
    ("ghdag.pipeline", "read_task_exit_events", "ghdag.io.audit_query"),
    ("ghdag.tool", "FallbackEntry", "ghdag.tool.schema"),
    ("ghdag.tool", "TOOL_EXIT_CODES", "ghdag.tool.schema"),
    ("ghdag.tool", "ToolRegistry", "ghdag.tool.registry"),
    ("ghdag.vcs", "GitSink", "ghdag.vcs.sink"),
    ("ghdag.workflow", "DispatchResult", "ghdag.core.models.workflow"),
    ("ghdag.workflow", "OnTriggerConfig", "ghdag.core.models.workflow"),
)


def _import_from(module: str, name: str) -> Any:
    mod = importlib.import_module(module)
    return getattr(mod, name)


def test_runtime_public_exports_match_curated_contract() -> None:
    """Issue Refs #6587 — runtime packages expose only the curated ``__all__`` set."""
    for module_name, expected in CURATED_RUNTIME_EXPORTS.items():
        mod = importlib.import_module(module_name)
        assert frozenset(mod.__all__) == expected, module_name


def test_removed_agy_has_no_source_reference() -> None:
    """The removed built-in engine is absent from the public source tree."""
    source_root = Path(__file__).parents[2] / "src" / "ghdag"
    references = [
        path
        for path in source_root.rglob("*.py")
        if re.search(r"\bagy\b", path.read_text(encoding="utf-8"), re.IGNORECASE)
    ]
    assert references == []

    for module_name in ("ghdag.llm", "ghdag.metrics"):
        module = importlib.import_module(module_name)
        assert frozenset(module.__all__) == CURATED_RUNTIME_EXPORTS[module_name]


def test_dag_reply_block_exports_are_core_objects() -> None:
    """Issue #8424 — ``ghdag.dag`` reply-block names are re-exports of ``ghdag.core`` objects."""
    from ghdag import dag
    from ghdag.core import reply_block, vocabulary

    assert dag.find_reply_block is reply_block.find_reply_block
    assert dag.parse_reply_block is reply_block.parse_reply_block
    assert dag.ReplyBlockError is reply_block.ReplyBlockError
    assert dag.REPLY_BLOCK_INFO is vocabulary.REPLY_BLOCK_INFO
    assert dag.PIPELINE_REPLY_BLOCK_FAILED is vocabulary.PIPELINE_REPLY_BLOCK_FAILED


def test_removed_reexports_require_definition_module() -> None:
    """Issue Refs #6587 — former re-exports are not package attributes."""
    for package, name, definition_module in REMOVED_REEXPORTS:
        pkg = importlib.import_module(package)
        assert name not in pkg.__all__, f"{package}.{name} still listed in __all__"
        assert not hasattr(pkg, name), f"{package} still exposes {name!r}"
        snippet = f"from {package} import {name}"
        with pytest.raises(ImportError):
            exec(snippet, {"__name__": "__test__"})
        canonical = _import_from(definition_module, name)
        assert canonical is not None


def test_retained_explicit_imports_remain_available() -> None:
    """Issue Refs #6587 — module-defined and submodule symbols stay importable."""
    from ghdag.cleanup import CleanupResult, file_timestamp
    from ghdag.cli.main import main as cli_main
    from ghdag.config import env
    from ghdag.core import command
    from ghdag.dag import AuditHooks
    from ghdag.github_cli import get_forge
    from ghdag.io import audit, audit_query
    from ghdag.llm import _config
    from ghdag.schemas import SCHEMA_NAMES, load_schema
    from ghdag.status import IssueStatus, RunningTask, running_tasks

    assert CleanupResult is not None
    assert callable(file_timestamp)
    assert env is not None
    assert command is not None
    assert AuditHooks is not None
    assert callable(get_forge)
    assert audit is not None
    assert audit_query is not None
    assert _config is not None
    assert SCHEMA_NAMES
    assert callable(load_schema)
    assert IssueStatus is not None
    assert RunningTask is not None
    assert callable(running_tasks)
    assert callable(cli_main)
