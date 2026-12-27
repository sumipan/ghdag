from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ghdag.cli.main import main
from ghdag.io import audit_query
from ghdag.io.audit_query import find_audit_gaps

A = "aaaaaaaa-0000-0000-0000-000000000001"
B = "bbbbbbbb-0000-0000-0000-000000000002"
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
NOW = BASE + 10_000


def _ts(offset: float) -> str:
    return datetime.fromtimestamp(BASE + offset, tz=timezone.utc).isoformat()


def _rec(event: str, uuid: str, offset: float = 0) -> dict:
    return {"event_type": event, "uuid": uuid, "timestamp": _ts(offset)}


def _write(path: Path, recs: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")


def _marker(state: Path, name: str, body: str, offset: float) -> None:
    d = state / "done"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body, encoding="utf-8")
    os.utime(p, (BASE + offset, BASE + offset))


def _state_file(state: Path, sub: str, name: str) -> None:
    d = state / sub
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text("{}", encoding="utf-8")


@pytest.fixture
def q(tmp_path):
    return tmp_path, tmp_path / "audit.jsonl"


def _gaps(q, **kw):
    state, audit = q
    return find_audit_gaps(audit, state_dir=state, now=NOW, **kw)


def test_kind1_reported(q):
    _write(q[1], [_rec("task_started", A, 1)])
    g = _gaps(q)
    assert [(x["uuid"], x["kind"]) for x in g] == [(A, "started_without_terminal")]
    assert g[0]["observed_at"] == _ts(1)


def test_kind2_reported(q):
    _write(q[1], [_rec("task_started", B, 1)])
    _marker(q[0], B, "0", 100)
    g = _gaps(q)
    assert len(g) == 1
    assert g[0]["kind"] == "done_without_terminal"
    assert g[0]["uuid"] == B
    assert g[0]["done"].strip() == "0"


def test_complete_log_and_missing_log(q):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_complete", A, 2)])
    assert _gaps(q) == []
    q[1].unlink()
    assert _gaps(q) == []


def test_missing_log_ignores_markers(q):
    _marker(q[0], B, "0", 100)
    assert _gaps(q) == []


@pytest.mark.parametrize("sub", ["running", "fanout-pending", "quota-waiting"])
def test_state_files_not_reported(q, sub):
    _write(q[1], [_rec("task_started", A, 1)])
    _state_file(q[0], sub, A)
    assert _gaps(q) == []


def test_waiting_not_reported(q):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_waiting", A, 2)])
    assert _gaps(q) == []


def test_archived_without_marker_not_reported(q):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_failed", A, 2)])
    assert _gaps(q) == []


def test_old_marker_not_reported(q):
    _write(q[1], [_rec("task_started", A, 500), _rec("task_complete", A, 501)])
    _marker(q[0], B, "0", 100)
    assert _gaps(q) == []


@pytest.mark.parametrize("body", ["ORPHAN_ARCHIVED", "SKIPPED_MISSING_INPUT"])
def test_excluded_markers(q, body):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_complete", A, 2)])
    _marker(q[0], B, body, 100)
    assert _gaps(q) == []


def test_settle_window(q):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_complete", A, 2)])
    _marker(q[0], B, "0", NOW - BASE - 30)
    assert _gaps(q) == []
    _marker(q[0], B, "0", NOW - BASE - 61)
    assert len(_gaps(q)) == 1


def test_rotated_file(q):
    state, audit = q
    _write(state / "audit.20260101T000000.jsonl", [_rec("task_started", A, 1)])
    _write(audit, [_rec("task_complete", A, 2)])
    assert _gaps(q) == []


def test_redo_and_retry(q):
    _write(
        q[1],
        [
            _rec("task_started", A, 1),
            _rec("task_rejected", A, 2),
            _rec("task_redo", A, 3),
            _rec("task_started", A, 4),
            _rec("task_complete", A, 5),
        ],
    )
    assert _gaps(q) == []
    _write(
        q[1],
        [_rec("task_started", A, 1), _rec("task_failed", A, 2), _rec("task_started", A, 3)],
    )
    g = _gaps(q)
    assert [x["kind"] for x in g] == ["started_without_terminal"]
    assert g[0]["observed_at"] == _ts(3)


def test_case_insensitive(q):
    upper = A.upper()
    _write(q[1], [_rec("task_started", upper, 1)])
    _state_file(q[0], "running", A)
    assert _gaps(q) == []
    (q[0] / "running" / f"{A}.json").unlink()
    _marker(q[0], upper, "0", 100)
    _write(q[1], [_rec("task_started", A, 1), _rec("task_complete", upper, 2)])
    assert _gaps(q) == []


def test_marker_and_open_run_single_entry(q):
    _write(q[1], [_rec("task_started", B, 1)])
    _marker(q[0], B, "0", 100)
    assert [x["kind"] for x in _gaps(q)] == ["done_without_terminal"]


def test_since(q):
    _write(q[1], [_rec("task_started", A, 10), _rec("task_started", B, 1)])
    _marker(q[0], B, "0", 200)
    assert len(_gaps(q, since=BASE)) == 2
    assert len(_gaps(q, since=BASE + 10)) == 2
    assert _gaps(q, since=BASE + 201) == []
    kinds = [x["kind"] for x in _gaps(q, since=BASE + 11)]
    assert kinds == ["done_without_terminal"]


def test_sorted(q):
    _write(q[1], [_rec("task_started", B, 5), _rec("task_started", A, 5)])
    assert [x["uuid"] for x in _gaps(q)] == [A, B]


def test_in_all():
    assert "find_audit_gaps" in audit_query.__all__


# CLI


def _cli(argv, capsys):
    with pytest.raises(SystemExit) as ei:
        main(argv)
    cap = capsys.readouterr()
    return ei.value.code, cap.out, cap.err


def test_cli_gaps_exit_codes(tmp_path, capsys):
    audit = tmp_path / "audit.jsonl"
    _write(audit, [_rec("task_started", A, 1)])
    state = tmp_path / "s"
    state.mkdir()
    code, out, _ = _cli(
        ["audit-query", "--check-gaps", "--audit-path", str(audit), "--state-dir", str(state)],
        capsys,
    )
    assert code == 1
    assert json.loads(out)[0]["uuid"] == A
    _write(audit, [_rec("task_started", A, 1), _rec("task_complete", A, 2)])
    try:
        main(["audit-query", "--check-gaps", "--audit-path", str(audit), "--state-dir", str(state)])
    except SystemExit as e:
        assert e.code in (0, None)
    assert json.loads(capsys.readouterr().out) == []


def test_cli_missing_log_empty(tmp_path, capsys):
    main(["audit-query", "--check-gaps", "--audit-path", str(tmp_path / "audit.jsonl")])
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize("other", [["--correlation-id", "x"], ["--burst-detect"]])
def test_cli_conflict(tmp_path, capsys, other):
    code, _, err = _cli(
        ["audit-query", "--check-gaps", *other, "--audit-path", str(tmp_path / "a.jsonl")],
        capsys,
    )
    assert code == 2
    assert "error[AUDIT_QUERY_MODE_CONFLICT]" in err


def test_cli_mode_required(tmp_path, capsys):
    code, _, err = _cli(["audit-query", "--audit-path", str(tmp_path / "a.jsonl")], capsys)
    assert code == 2
    assert "error[AUDIT_QUERY_MODE_REQUIRED]" in err


def test_cli_existing_modes(tmp_path, capsys):
    audit = tmp_path / "audit.jsonl"
    _write(audit, [{**_rec("task_started", A, 1), "correlation_id": "X"}])
    main(["audit-query", "--correlation-id", "X", "--audit-path", str(audit)])
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["correlation_id"] == "X"
    main(["audit-query", "--burst-detect", "--audit-path", str(audit)])
    assert json.loads(capsys.readouterr().out) == []


@pytest.mark.parametrize(("cid", "count"), [("X", 1), ("nomatch", 0)])
def test_cli_correlation_id_json(tmp_path, capsys, cid, count):
    audit = tmp_path / "audit.jsonl"
    _write(audit, [{**_rec("task_started", A, 1), "correlation_id": "X"}])
    main(["audit-query", "--correlation-id", cid, "--audit-path", str(audit), "--json"])
    events = json.loads(capsys.readouterr().out)
    assert isinstance(events, list) and len(events) == count


def test_relaunch_between_reads_not_reported(q, monkeypatch):
    state, audit = q
    _write(audit, [_rec("task_started", A, 1)])
    real = audit_query._list_state_stems
    calls = []

    def fake(directory):
        calls.append(directory.name)
        if len(calls) == 3:  # after the state listing, before the second read
            _write(
                audit,
                [
                    _rec("task_started", A, 1),
                    _rec("task_failed", A, 2),
                    _rec("task_retry", A, 3),
                    _rec("task_started", A, 4),
                ],
            )
        return real(directory)

    monkeypatch.setattr(audit_query, "_list_state_stems", fake)
    assert _gaps(q) == []


def test_task_node_assigned_rows_do_not_change_result(q):
    base = [
        _rec("task_started", A, 1),
        _rec("task_started", B, 2),
        _rec("task_complete", B, 3),
    ]
    with_rows = [
        base[0],
        _rec("task_node_assigned", A, 2),
        base[1],
        _rec("task_node_assigned", B, 2.5),
        base[2],
        _rec("task_node_assigned", B, 4),
    ]
    _marker(q[0], B, "0", 100)
    _write(q[1], base)
    without = _gaps(q)
    _write(q[1], with_rows)
    assert _gaps(q) == without
    assert [(x["uuid"], x["kind"]) for x in without] == [(A, "started_without_terminal")]


def test_spawn_failed_closes_run(q):
    _write(q[1], [_rec("task_started", A, 1), _rec("task_spawn_failed", A, 2)])
    assert _gaps(q) == []


def test_fresh_start_is_settled(q):
    _write(q[1], [_rec("task_started", A, 10_000 - 30)])
    assert _gaps(q) == []
    _write(q[1], [_rec("task_started", A, 10_000 - 61)])
    assert [g["uuid"] for g in _gaps(q)] == [A]
