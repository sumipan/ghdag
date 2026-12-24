"""Cleanup library output is captured in CleanupResult; CLI prints it."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

from ghdag.cleanup.orchestrator import cleanup_queue
from ghdag.cli.main import main
from ghdag.core.vocabulary import DONE_SUCCESS

KEY = "wf:h:7"

@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _layout(tmp_path: Path, via_cli: bool) -> tuple[Path, Path]:
    if via_cli:
        root = tmp_path / "repo"
        root.mkdir()
        (root / "jobs").mkdir()
        return root / "jobs", root
    q = tmp_path / "q"
    q.mkdir()
    return q, q


def _seed_done(queue_dir: Path) -> tuple[str, dict]:
    step_uuid = str(uuid_mod.uuid4())
    result = queue_dir / f"20260101000000-shell-result-{step_uuid}.md"
    record = {"uuid": step_uuid, "command": "true", "depends": [], "result_path": str(result), "idempotency_key": KEY}
    ts = time.time() - 2 * 86400
    result.write_text("done\n", encoding="utf-8")
    os.utime(result, (ts, ts))
    (queue_dir / "exec.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    done_dir = queue_dir / "done"
    done_dir.mkdir(parents=True, exist_ok=True)
    (done_dir / step_uuid).write_text(DONE_SUCCESS, encoding="utf-8")
    return step_uuid, record


@pytest.mark.parametrize("via_cli", [False, True])
def test_dry_run_actions(tmp_path: Path, capsys: pytest.CaptureFixture, via_cli: bool) -> None:
    queue_dir, root = _layout(tmp_path, via_cli)
    step_uuid, record = _seed_done(queue_dir)
    result_path = queue_dir / f"20260101000000-shell-result-{step_uuid}.md"
    dest = queue_dir / "archive" / "2026-01" / result_path.name
    dry_lines = [
        f"[dry] archive done: {result_path.name} → {dest}",
        f"[dry] prune exec entry: {json.dumps(record)[:80]}",
        f"[dry] remove jobs/done: {step_uuid}",
    ]
    if via_cli:
        main(["cleanup", str(root), "--dry-run"])
        out, err = capsys.readouterr()
        assert out.splitlines() == [*dry_lines, "cleanup: archived done=1, extras=0 [dry-run]"] and err == ""
    else:
        result = cleanup_queue(queue_dir, queue_dir / "archive", queue_dir / "done", queue_dir / "exec.jsonl", cutoff_days=1, orphan_days=7, dry_run=True)
        out, err = capsys.readouterr()
        assert out == "" and err == "" and result.actions == dry_lines