"""CLI ui --repo-root reads settings from the repository root (#10471)."""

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


def test_ui_repo_root_reads_root_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #10471 AC2."""
    from ghdag.cli import main

    cwd_dir = tmp_path / "cwd"
    root_dir = tmp_path / "root"
    cwd_dir.mkdir()
    root_dir.mkdir()
    _write_audit_config(cwd_dir, "audit-cwd.jsonl")
    _write_audit_config(root_dir, "audit-root.jsonl")

    recorded: dict[str, Path] = {}

    def fake_run_server(repo_root: Path, **kwargs: object) -> None:
        from ghdag.ui.dashboard import resolve_audit_path

        recorded["audit_path"] = resolve_audit_path(repo_root)

    monkeypatch.chdir(cwd_dir)
    with patch("ghdag.ui.server.run_server", fake_run_server):
        main(["ui", "--repo-root", str(root_dir)])

    assert recorded["audit_path"].resolve() == (root_dir / "audit-root.jsonl").resolve()
