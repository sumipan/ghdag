"""Tests for ghdag.io.exec_jsonl — exec.jsonl I/O consolidation (host Issue #2674)."""

from __future__ import annotations

from pathlib import Path


class TestCheckIdempotency:
    def test_missing_file_is_unprocessed(self, tmp_path: Path) -> None:
        from ghdag.io.exec_jsonl import check_idempotency

        assert check_idempotency(tmp_path / "missing.jsonl", "any") is True


def test_parse_idempotency_key_roundtrips_build():
    from ghdag.io.exec_jsonl import build_idempotency_key, parse_idempotency_key

    assert parse_idempotency_key("wf:h:3:2") == ("wf", "h", 3, 2)
    assert parse_idempotency_key(build_idempotency_key("wf", "h", 3)) == ("wf", "h", 3, 0)
    assert parse_idempotency_key(build_idempotency_key("wf", "h", 3, 2)) == ("wf", "h", 3, 2)


def test_parse_idempotency_key_rejects_malformed():
    from ghdag.io.exec_jsonl import parse_idempotency_key

    for bad in ("garbage", "wf:h:x", "wf::3", "wf:h:3:2:9"):
        assert parse_idempotency_key(bad) is None


def test_parse_with_skipped_reports_lineno_and_code():
    """Refs #9152 AC1."""
    from ghdag.io.exec_jsonl import parse_with_skipped

    text = (
        '{"uuid": "u1", "command": "echo ok", "depends": []}\n'
        "not json\n"
        '{"command": "echo"}\n'
        '{"uuid": "u2"}\n'
    )
    tasks, skipped = parse_with_skipped(text)

    assert [t.uuid for t in tasks] == ["u1"]
    assert [(s.lineno, s.code) for s in skipped] == [
        (2, "EXEC_LINE_INVALID_JSON"),
        (3, "EXEC_LINE_MISSING_UUID"),
        (4, "EXEC_LINE_MISSING_COMMAND"),
    ]


def test_parse_reads_cwd():
    """Refs #10077 AC1."""
    from ghdag.io.exec_jsonl import parse_with_skipped

    with_cwd, _ = parse_with_skipped(
        '{"uuid": "u1", "command": "echo ok", "cwd": "/notes"}\n'
    )
    without, _ = parse_with_skipped(
        '{"uuid": "u2", "command": "echo ok", "depends": []}\n'
    )
    assert with_cwd[0].cwd == "/notes"
    assert without[0].cwd is None


def test_parse_skips_non_object_json_line():
    """Refs #9152 AC2."""
    from ghdag.io.exec_jsonl import parse, parse_with_skipped

    text = (
        "5\n"
        '{"uuid": "u1", "command": "echo ok", "depends": []}\n'
    )
    tasks = parse(text)
    assert [t.uuid for t in tasks] == ["u1"]

    _tasks, skipped = parse_with_skipped(text)
    assert [(s.lineno, s.code) for s in skipped] == [(1, "EXEC_LINE_NOT_OBJECT")]
