"""Skipped unreadable lines in the JSONL readers are logged."""

from __future__ import annotations

import json
import logging

import pytest

from ghdag.io.audit_query import (
    _UNREADABLE_HINT,
    read_audit_records,
    read_task_exit_events,
)
from ghdag.quota import read_quota_reports

AQ = "ghdag.io.audit_query"
QT = "ghdag.quota"

GOOD = json.dumps({"event_type": "task_exit", "uuid": "u1", "timestamp": "2026-01-01T00:00:00+00:00"})
QGOOD = json.dumps({"op": "report", "engine": "claude"})


def _warnings(caplog, name):
    return [r for r in caplog.records if r.name == name and r.levelno == logging.WARNING]


def _debugs(caplog, name):
    return [r for r in caplog.records if r.name == name and r.levelno == logging.DEBUG]


@pytest.mark.parametrize(
    ("reader", "good", "logger_name", "fname"),
    [
        (read_audit_records, GOOD, AQ, "audit.jsonl"),
        (read_task_exit_events, GOOD, AQ, "audit.jsonl"),
        (read_quota_reports, QGOOD, QT, "r.quota-reports.jsonl"),
    ],
)
def test_warns_once_for_broken_middle_line(tmp_path, caplog, reader, good, logger_name, fname):
    p = tmp_path / fname
    p.write_text(f"{good}\ngarbage\n{good}\n", encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    assert len(reader(p)) == 2
    warns = _warnings(caplog, logger_name)
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert str(p) in msg and "1" in msg and "line 2: not JSON" in msg
    assert _UNREADABLE_HINT in msg


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"uuid": "u1"},
        {"correlation_id": "c"},
        {"event_type": "task_exit"},
        {"since": 0.0},
        {"limit": 2},
    ],
)
def test_read_task_exit_events_skips_non_object_lines(tmp_path, kwargs):
    p = tmp_path / "audit.jsonl"
    p.write_text(f'"text"\n{GOOD}\n42\n[1]\n{GOOD}\n', encoding="utf-8")
    out = read_task_exit_events(p, **kwargs)
    assert all(isinstance(r, dict) for r in out)


@pytest.mark.parametrize(
    ("reader", "good", "logger_name", "fname"),
    [
        (read_audit_records, GOOD, AQ, "audit.jsonl"),
        (read_task_exit_events, GOOD, AQ, "audit.jsonl"),
        (read_quota_reports, QGOOD, QT, "r.quota-reports.jsonl"),
    ],
)
def test_unfinished_last_line_logs_debug_only(tmp_path, caplog, reader, good, logger_name, fname):
    p = tmp_path / fname
    p.write_text(good + '\n{"event_type": "task_st', encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    assert len(reader(p)) == 1
    assert _warnings(caplog, logger_name) == []
    debugs = _debugs(caplog, logger_name)
    assert len(debugs) == 1
    assert str(p) in debugs[0].getMessage()


def test_repeated_reads_warn_once(tmp_path, caplog):
    p = tmp_path / "audit.jsonl"
    p.write_text(f"{GOOD}\ngarbage\n", encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    for _ in range(3):
        read_audit_records(p)
    assert len(_warnings(caplog, AQ)) == 1
    with open(p, "a", encoding="utf-8") as f:
        f.write("more garbage\n")
    read_audit_records(p)
    assert len(_warnings(caplog, AQ)) == 2


def test_clean_file_logs_nothing(tmp_path, caplog):
    p = tmp_path / "audit.jsonl"
    p.write_text(f"{GOOD}\n", encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    assert read_audit_records(p, event_type="nope") == []
    assert read_task_exit_events(p, event_type="nope") == []
    assert read_task_exit_events(p, uuid="nope") == []
    assert _warnings(caplog, AQ) == []


def test_rotated_files_counted_separately(tmp_path, caplog):
    (tmp_path / "audit.1.jsonl").write_text(f"{GOOD}\ngarbage\n", encoding="utf-8")
    (tmp_path / "audit.jsonl").write_text(f"garbage\n{GOOD}\n", encoding="utf-8")
    caplog.set_level(logging.DEBUG)
    assert len(read_audit_records(tmp_path / "audit.jsonl")) == 2
    warns = _warnings(caplog, AQ)
    assert len(warns) == 2
    assert {str(tmp_path / "audit.1.jsonl"), str(tmp_path / "audit.jsonl")} == {
        next(p for p in (str(tmp_path / "audit.1.jsonl"), str(tmp_path / "audit.jsonl")) if p in w.getMessage())
        for w in warns
    }
