"""CLI mcp --repo-root reads settings from the repository root (#10471)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest


def _write_audit_config(base: Path, audit_filename: str) -> None:
    ghdag_dir = base / ".ghdag"
    ghdag_dir.mkdir(parents=True, exist_ok=True)
    ghdag_dir.joinpath("config.yml").write_text(
        f"audit_path: {audit_filename}\n",
        encoding="utf-8",
    )


def _prepare_mcp_repo(root_dir: Path) -> None:
    jobs = root_dir / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / "exec.jsonl").touch()
    (jobs / "done").mkdir()
    (jobs / "running").mkdir()


def test_mcp_repo_root_reads_root_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10471 AC1."""
    from ghdag.cli import main

    cwd_dir = tmp_path / "cwd"
    root_dir = tmp_path / "root"
    cwd_dir.mkdir()
    root_dir.mkdir()
    _write_audit_config(cwd_dir, "audit-cwd.jsonl")
    _write_audit_config(root_dir, "audit-root.jsonl")
    _prepare_mcp_repo(root_dir)

    recorded: dict[str, str | None] = {}

    class FakeMcpServer:
        def __init__(self, registry: object) -> None:
            from ghdag.config.project import resolve_settings

            recorded["audit_path"] = resolve_settings().audit_path

        def serve(self, stdin: object, stdout: object) -> None:
            pass

    monkeypatch.chdir(cwd_dir)
    with patch("ghdag.cli.commands.mcp.McpServer", FakeMcpServer):
        main(
            [
                "mcp",
                "--repo-root",
                str(root_dir),
                "--exec-jsonl",
                "jobs/exec.jsonl",
            ]
        )

    assert Path(recorded["audit_path"]).resolve() == (
        root_dir / "audit-root.jsonl"
    ).resolve()


def test_mcp_relative_state_dir_stays_relative_to_launch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10471 AC3."""
    from ghdag.cli import main
    from ghdag.pipeline.task_queue import TaskQueue as RealTaskQueue

    cwd_dir = tmp_path / "cwd"
    root_dir = tmp_path / "root"
    cwd_dir.mkdir()
    root_dir.mkdir()
    _write_audit_config(cwd_dir, "audit-cwd.jsonl")
    _write_audit_config(root_dir, "audit-root.jsonl")
    _prepare_mcp_repo(root_dir)

    recorded: dict[str, str] = {}

    def wrapping_task_queue(**kwargs: object) -> RealTaskQueue:
        recorded["state_dir"] = str(kwargs["state_dir"])
        return RealTaskQueue(**kwargs)

    class FakeMcpServer:
        def __init__(self, registry: object) -> None:
            pass

        def serve(self, stdin: object, stdout: object) -> None:
            pass

    monkeypatch.chdir(cwd_dir)
    with (
        patch("ghdag.cli.commands.mcp.TaskQueue", wrapping_task_queue),
        patch("ghdag.cli.commands.mcp.McpServer", FakeMcpServer),
    ):
        main(
            [
                "mcp",
                "--repo-root",
                str(root_dir),
                "--exec-jsonl",
                "jobs/exec.jsonl",
                "--state-dir",
                "state",
            ]
        )

    expected = (cwd_dir / "state").resolve()
    assert Path(recorded["state_dir"]).resolve() == expected
