"""Cleanup library output is captured in CleanupResult; CLI prints it."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

from ghdag.cleanup import CleanupResult
from ghdag.cleanup.orchestrator import cleanup_queue
from ghdag.cli.main import main
from ghdag.dag.audit_hooks import AuditHooks
from ghdag.dag.engine import DagConfig, DagEngine

KEY = "wf:h:7"


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _age(paths: list[Path], days: float) -> None:
    ts = time.time() - days * 86400
    for path in paths:
        os.utime(path, (ts, ts))


class _MiniQueue:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.exec_jsonl = root / "exec.jsonl"
        self.done_dir = root / "done"
        self.records: list[dict] = []

    def result_path(self, uuid: str) -> Path:
        return self.root / f"20260101000000-shell-result-{uuid}.md"

    def add(self, *, body: str = "done\n") -> str:
        uuid = str(uuid_mod.uuid4())
        result = self.result_path(uuid)
        self.records.append(
            {
                "uuid": uuid,
                "command": f"cp /dev/null {result}",
                "depends": [],
                "result_path": str(result),
                "idempotency_key": KEY,
                "annotations": {"step_name": "step"},
            }
        )
        return uuid

    def write(self) -> None:
        self.exec_jsonl.write_text(
            "".join(json.dumps(r) + "\n" for r in self.records), encoding="utf-8"
        )

    def run(self) -> None:
        self.write()
        config = DagConfig(
            exec_jsonl_path=self.exec_jsonl,
            poll_interval=0.05,
            launch_stagger=0.0,
        )
        engine = DagEngine(config, AuditHooks())
        thread = threading.Thread(target=engine.run, daemon=True)
        thread.start()
        uuids = [r["uuid"] for r in self.records]
        deadline = time.monotonic() + 20.0
        try:
            while time.monotonic() < deadline:
                if all((self.done_dir / u).exists() for u in uuids):
                    break
                time.sleep(0.05)
        finally:
            engine._shutdown = True
            thread.join(timeout=10)


def test_cleanup_result_backward_compatible() -> None:
    result = CleanupResult(archived_done=0, archived_orphan=0, pruned_exec=0)
    assert result.actions == []
    assert result.detections == []


def test_dry_run_actions_and_silent_library(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    q = _MiniQueue(tmp_path)
    uuid = q.add()
    q.run()
    _age([q.result_path(uuid)], days=2)
    archive = tmp_path / "archive"

    result = cleanup_queue(
        q.root,
        archive,
        q.done_dir,
        q.exec_jsonl,
        cutoff_days=1,
        orphan_days=7,
        dry_run=True,
    )
    out, err = capsys.readouterr()
    assert out == "" and err == ""

    dest = archive / "2026-01" / q.result_path(uuid).name
    assert result.actions == [
        f"[dry] archive done: {q.result_path(uuid).name} → {dest}",
        f"[dry] prune exec entry: {json.dumps(q.records[0])[:80]}",
        f"[dry] remove jobs/done: {uuid}",
    ]


def test_detections_without_auto_repair(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    orphan_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    dead_uuid = "11111111-2222-3333-4444-555555555555"
    result_file = tmp_path / f"20260101000000-shell-result-{orphan_uuid}.md"
    result_file.write_text("orphan\n", encoding="utf-8")
    _age([result_file], days=10)

    exec_records = [
        {
            "uuid": orphan_uuid,
            "command": "true",
            "depends": [],
            "result_path": str(result_file),
            "idempotency_key": KEY,
        },
        {
            "uuid": dead_uuid,
            "command": "true",
            "depends": [],
            "result_path": str(tmp_path / "missing.md"),
            "idempotency_key": KEY,
        },
    ]
    exec_jsonl = tmp_path / "exec.jsonl"
    exec_jsonl.write_text("".join(json.dumps(r) + "\n" for r in exec_records), encoding="utf-8")
    done_dir = tmp_path / "done"
    done_dir.mkdir()

    result = cleanup_queue(
        tmp_path,
        tmp_path / "archive",
        done_dir,
        exec_jsonl,
        cutoff_days=1,
        orphan_days=7,
        dry_run=False,
        auto_repair=False,
    )
    out, err = capsys.readouterr()
    assert out == "" and err == ""
    assert result.detections == [
        "[cleanup] ORPHAN detected: uuid="
        f"{orphan_uuid}, files=['result'], age=10d (use --auto-repair to fix)",
        f"[cleanup] DEAD_ENTRY detected: uuid={dead_uuid} (use --auto-repair to fix)",
    ]
    assert result.detected_orphan == 1
    assert result.detected_dead == 1


def _jobs_layout(repo_root: Path) -> tuple[Path, Path, Path, Path]:
    jobs = repo_root / "jobs"
    jobs.mkdir(parents=True)
    exec_jsonl = jobs / "exec.jsonl"
    done_dir = jobs / "done"
    archive = jobs / "archive"
    return jobs, archive, done_dir, exec_jsonl


def test_cli_dry_run_stdout_and_summary(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    queue_dir, archive, done_dir, exec_jsonl = _jobs_layout(repo)
    q = _MiniQueue(queue_dir)
    uuid = q.add()
    q.run()
    _age([q.result_path(uuid)], days=2)

    main(["cleanup", str(repo), "--dry-run"])
    out, err = capsys.readouterr()
    dest = archive / "2026-01" / q.result_path(uuid).name
    expected_lines = [
        f"[dry] archive done: {q.result_path(uuid).name} → {dest}",
        f"[dry] prune exec entry: {json.dumps(q.records[0])[:80]}",
        f"[dry] remove jobs/done: {uuid}",
        "cleanup: archived done=1, extras=0 [dry-run]",
    ]
    assert out.splitlines() == expected_lines
    assert err == ""


def test_cli_detections_on_stderr(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    queue_dir, _archive, done_dir, exec_jsonl = _jobs_layout(repo)
    orphan_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    dead_uuid = "11111111-2222-3333-4444-555555555555"
    result_file = queue_dir / f"20260101000000-shell-result-{orphan_uuid}.md"
    result_file.write_text("orphan\n", encoding="utf-8")
    _age([result_file], days=10)
    exec_records = [
        {
            "uuid": orphan_uuid,
            "command": "true",
            "depends": [],
            "result_path": str(result_file),
            "idempotency_key": KEY,
        },
        {
            "uuid": dead_uuid,
            "command": "true",
            "depends": [],
            "result_path": str(queue_dir / "missing.md"),
            "idempotency_key": KEY,
        },
    ]
    exec_jsonl.write_text("".join(json.dumps(r) + "\n" for r in exec_records), encoding="utf-8")
    done_dir.mkdir(exist_ok=True)

    main(["cleanup", str(repo)])
    out, err = capsys.readouterr()
    assert err.splitlines() == [
        "[cleanup] ORPHAN detected: uuid="
        f"{orphan_uuid}, files=['result'], age=10d (use --auto-repair to fix)",
        f"[cleanup] DEAD_ENTRY detected: uuid={dead_uuid} (use --auto-repair to fix)",
    ]
    assert out.splitlines() == [
        "cleanup: archived done=0, extras=0 | detected: orphan=1, dead=1 "
        "(use --auto-repair to fix)",
    ]
