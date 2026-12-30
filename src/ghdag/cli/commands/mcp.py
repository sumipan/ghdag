"""ghdag mcp — stdio MCP server for queue operations."""

from __future__ import annotations

import argparse
import importlib.resources
import os
import sys
from pathlib import Path, PurePosixPath
from typing import cast

from ghdag.config.env import resolve_pipeline_state_dir, resolve_runtime_paths
from ghdag.core.exceptions import CliUsageError, ConfigError
from ghdag.mcp import McpServer
from ghdag.mcp.tools import McpRuntime, McpToolRegistry
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue

SKILL_NAME = "ghdag-mcp"


def skill_path() -> Path:
    """Absolute path of the installed ghdag-mcp skill file."""
    return Path(
        str(importlib.resources.files("ghdag.mcp").joinpath("skills", SKILL_NAME, "SKILL.md"))
    )


def server_instructions() -> str:
    """Short MCP server instructions that point to the bundled skill."""
    return "\n".join(
        [
            "ghdag queues shell commands and agent runs on this repository and runs them in dependency order.",
            "ghdag_enqueue returns task uuids at once and does not wait for the work; follow them with ghdag_status.",
            "After a timeout or a lost reply, do not call ghdag_enqueue again; check first whether the tasks were queued.",
            f"Read the skill {SKILL_NAME} before using these tools: {skill_path()}",
        ]
    )


def _normalize_read_paths(paths: list[str] | None) -> frozenset[str]:
    if not paths:
        return frozenset()
    normalized: set[str] = set()
    for raw in paths:
        if Path(raw).is_absolute() or raw.startswith("/"):
            raise ConfigError(
                "Invalid MCP startup arguments",
                code="MCP_ARGUMENT_INVALID",
                hint="path must be relative to --repo-root",
            )
        if ".." in PurePosixPath(raw).parts:
            raise ConfigError(
                "Invalid MCP startup arguments",
                code="MCP_ARGUMENT_INVALID",
                hint="path must not contain '..'",
            )
        normalized.add(str(PurePosixPath(raw)))
    return frozenset(normalized)


def cmd_mcp(args) -> None:
    """Run the MCP JSON-RPC server on stdin/stdout."""
    repo_root = Path(args.repo_root).resolve()
    if not repo_root.is_dir():
        raise CliUsageError(
            f"directory not found: {repo_root}",
            code="MCP_REPO_ROOT_NOT_FOUND",
            hint="pass --repo-root PATH pointing to an existing directory",
        )
    exec_jsonl = Path(args.exec_jsonl)
    if not exec_jsonl.is_absolute():
        exec_jsonl = (repo_root / exec_jsonl).resolve()
    queue_dir = str(exec_jsonl.parent)

    state_dir = resolve_pipeline_state_dir(
        args.pipeline_state_dir, exec_jsonl, base_dir=repo_root
    ).resolve()

    read_paths = _normalize_read_paths(getattr(args, "read_path", None))
    os.chdir(repo_root)

    paths = resolve_runtime_paths(exec_jsonl)
    task_queue = TaskQueue(
        state_dir=str(state_dir),
        exec_jsonl_path=str(exec_jsonl),
        order_builder=InlineOrderBuilder(),
        queue_dir=queue_dir,
    )
    runtime = McpRuntime(
        task_queue=task_queue,
        queue_dir=queue_dir,
        done_dir=paths.done_dir,
        running_dir=paths.running_dir,
        repo_root=repo_root,
        read_paths=read_paths,
    )
    server = McpServer(McpToolRegistry(runtime), instructions=server_instructions())
    server.serve(sys.stdin, sys.stdout)


def add_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    mcp_parser = subparsers.add_parser(
        "mcp",
        allow_abbrev=False,
        help="Run MCP JSON-RPC server on stdio",
    )
    mcp_parser.add_argument(
        "--repo-root",
        default=".",
        metavar="PATH",
        help="Repository root (default: .)",
    )
    mcp_parser.add_argument(
        "--exec-jsonl",
        default="jobs/exec.jsonl",
        metavar="PATH",
        help="Path to exec.jsonl (default: <repo-root>/jobs/exec.jsonl)",
    )
    mcp_parser.add_argument(
        "--pipeline-state-dir",
        dest="pipeline_state_dir",
        default=None,
        metavar="PATH",
        help="Pipeline state directory, the TaskQueue state (default: derived like ghdag watch)",
    )
    mcp_parser.add_argument(
        "--read-path",
        action="append",
        default=None,
        metavar="PATH",
        help="Repo-relative path allowed for ghdag_read (repeatable)",
    )
    mcp_parser.set_defaults(func=cmd_mcp)
    return cast(argparse.ArgumentParser, mcp_parser)
