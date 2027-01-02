"""Inspection and repair of exec.jsonl."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ghdag.core.exceptions import InputFileNotFoundError
from ghdag.core.models.dag import Task
from ghdag.io import exec_jsonl
from ghdag.io.audit import AuditContext

def _rec(uuid: str, command: str = "echo", **extra: object) -> str:
    return json.dumps({"uuid": uuid, "command": command, **extra})


def _write(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# --- validate -------------------------------------------------------------


def test_validate_reports_invalid_lines_with_one_based_numbers(tmp_path: Path) -> None:
    p = _write(tmp_path / "exec.jsonl", _rec("a"), "", "{bad", "   ", "nope", _rec("b"))
    assert exec_jsonl.validate(p) == [(3, "{bad"), (5, "nope")]


def test_validate_returns_empty_for_clean_file(tmp_path: Path) -> None:
    p = _write(tmp_path / "exec.jsonl", _rec("a"), "", _rec("b"))
    assert exec_jsonl.validate(p) == []


def test_validate_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(InputFileNotFoundError):
        exec_jsonl.validate(tmp_path / "missing.jsonl")



# --- repair ---------------------------------------------------------------


def _messy(tmp_path: Path) -> tuple[Path, list[str]]:
    valid = [_rec("a"), _rec("b"), _rec("c")]
    p = _write(tmp_path / "exec.jsonl", valid[0], "{bad", "", valid[1], "   ", "x", valid[2])
    return p, valid


def test_repair_removes_invalid_and_blank_lines_keeping_order(tmp_path: Path) -> None:
    p, valid = _messy(tmp_path)
    assert exec_jsonl.repair(p) == 4
    assert p.read_text(encoding="utf-8").splitlines() == valid
    assert exec_jsonl.repair(p) == 0


def test_repair_dry_run_counts_without_touching_file(tmp_path: Path) -> None:
    p, _ = _messy(tmp_path)
    before = p.read_bytes()
    assert exec_jsonl.repair(p, dry_run=True) == 4
    assert p.read_bytes() == before


def test_repair_leaves_clean_file_unchanged(tmp_path: Path) -> None:
    p = _write(tmp_path / "exec.jsonl", _rec("a"))
    before = p.read_bytes()
    assert exec_jsonl.repair(p) == 0
    assert p.read_bytes() == before


# --- parse_with_skipped ---------------------------------------------------


def test_parse_with_skipped_duplicate_uuid_last_wins() -> None:
    text = "\n".join([_rec("a", "first"), _rec("b", "other"), _rec("a", "second")])
    tasks, skipped = exec_jsonl.parse_with_skipped(text)
    assert skipped == []
    assert sorted(t.uuid for t in tasks) == ["a", "b"]
    assert {t.uuid: t.command for t in tasks}["a"] == "second"


def test_parse_with_skipped_reports_each_skip_code() -> None:
    text = "\n".join(
        [
            "{bad",
            "",
            "[1]",
            json.dumps({"command": "echo"}),
            json.dumps({"uuid": "u"}),
            _rec("ok"),
        ]
    )
    tasks, skipped = exec_jsonl.parse_with_skipped(text)
    assert [t.uuid for t in tasks] == ["ok"]
    assert [(s.lineno, s.code) for s in skipped] == [
        (1, "EXEC_LINE_INVALID_JSON"),
        (3, "EXEC_LINE_NOT_OBJECT"),
        (4, "EXEC_LINE_MISSING_UUID"),
        (5, "EXEC_LINE_MISSING_COMMAND"),
    ]


# --- find_records_by_idempotency_key --------------------------------------


def test_find_records_matches_key_exactly(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "exec.jsonl",
        _rec("a", idempotency_key="k1"),
        _rec("b", idempotency_key="k1-longer"),
        _rec("c", idempotency_key="k1"),
        _rec("d"),
    )
    found = exec_jsonl.find_records_by_idempotency_key(p, "k1")
    assert [r["uuid"] for r in found] == ["a", "c"]


def test_find_records_duplicate_uuid_returns_last_only(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "exec.jsonl",
        _rec("a", "old", idempotency_key="k"),
        _rec("a", "new", idempotency_key="k"),
    )
    found = exec_jsonl.find_records_by_idempotency_key(p, "k")
    assert [(r["uuid"], r["command"]) for r in found] == [("a", "new")]


def test_find_records_skips_missing_uuid_and_invalid_json(tmp_path: Path) -> None:
    p = _write(
        tmp_path / "exec.jsonl",
        json.dumps({"command": "x", "idempotency_key": "k"}),
        "{bad",
        "",
        _rec("a", idempotency_key="k"),
    )
    found = exec_jsonl.find_records_by_idempotency_key(p, "k")
    assert [r["uuid"] for r in found] == ["a"]


def test_find_records_missing_file_returns_empty(tmp_path: Path) -> None:
    assert exec_jsonl.find_records_by_idempotency_key(tmp_path / "none.jsonl", "k") == []


def test_find_records_skips_non_object_line(tmp_path: Path) -> None:
    p = _write(tmp_path / "exec.jsonl", "[1]", _rec("a", idempotency_key="k"))
    found = exec_jsonl.find_records_by_idempotency_key(p, "k")
    assert [r["uuid"] for r in found] == ["a"]


# --- non-object lines -----------------------------------------------------


def _mixed(tmp_path: Path) -> Path:
    return _write(
        tmp_path / "exec.jsonl",
        _rec("a", idempotency_key="k"),
        "[1]",
        '"x"',
        "not json",
        _rec("b", idempotency_key="k2"),
    )


def test_readers_skip_non_object_lines(tmp_path: Path) -> None:
    p = _mixed(tmp_path)
    assert exec_jsonl.check_idempotency(p, "k") is False
    assert exec_jsonl.check_idempotency(p, "missing") is True
    assert [r["uuid"] for r in exec_jsonl.find_records_by_idempotency_key(p, "k2")] == ["b"]


def test_remove_by_uuids_keeps_non_object_lines(tmp_path: Path) -> None:
    p = _mixed(tmp_path)
    assert exec_jsonl.remove_by_uuids(p, {"a"}) == 1
    assert p.read_text(encoding="utf-8").splitlines() == ["[1]", '"x"', "not json", _rec("b", idempotency_key="k2")]


def test_append_with_non_object_lines(tmp_path: Path) -> None:
    from ghdag.io.exec_jsonl import DuplicateTaskError
    from ghdag.io.audit import AuditContext

    p = _mixed(tmp_path)
    aud = tmp_path / "audit.jsonl"
    exec_jsonl.append(p, [{"uuid": "c", "command": "true"}], AuditContext(), audit_path=aud)
    assert "c" in exec_jsonl._uuids_in_jsonl_text(p.read_text(encoding="utf-8"))
    with pytest.raises(DuplicateTaskError):
        exec_jsonl.append(p, [{"uuid": "a", "command": "true"}], AuditContext(), audit_path=aud)


def test_validate_and_repair_non_object_lines(tmp_path: Path) -> None:
    p = _mixed(tmp_path)
    assert exec_jsonl.validate(p) == [(2, "[1]"), (3, '"x"'), (4, "not json")]
    assert exec_jsonl.repair(p, dry_run=True) == 3
    assert exec_jsonl.repair(p) == 3
    assert p.read_text(encoding="utf-8").splitlines() == [
        _rec("a", idempotency_key="k"),
        _rec("b", idempotency_key="k2"),
    ]


def test_round_trip_task_list(tmp_path):
    values = {
        "uuid": "u-1",
        "command": "echo hi",
        "depends": ["u-0"],
        "retry": 2,
        "annotations": {"k": "v"},
        "result_path": "out/result.txt",
        "idempotency_key": "key-1",
        "engine": "claude",
        "model": "sonnet",
        "result_finalize": "stdout_only",
        "cwd": "/work/dir",
    }
    path = tmp_path / "exec.jsonl"
    exec_jsonl.append(
        path,
        [dict(values)],
        AuditContext(),
        audit_path=tmp_path / "audit.jsonl",
        done_dir=tmp_path / "done",
    )
    assert exec_jsonl.parse(exec_jsonl.read(path)) == [Task(**values)]
