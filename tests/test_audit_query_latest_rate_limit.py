from __future__ import annotations

import builtins
import json

import pytest

from ghdag.io import audit_query
from ghdag.io.audit_query import read_latest_rate_limit


def _row(remaining=5, **extra):
    rec = {
        "event_type": "github_rate_limit",
        "remaining": remaining,
        "limit": 100,
        "reset": 1,
        "used": 95,
        "timestamp": "2026-01-01T00:00:00+00:00",
        "correlation_id": "c",
    }
    rec.update(extra)
    return json.dumps(rec, ensure_ascii=False)


class _Counter:
    def __init__(self):
        self.bytes = 0
        self.opened = []


@pytest.fixture
def counter(monkeypatch):
    c = _Counter()

    class _Wrapped:
        def __init__(self, f):
            self._f = f

        def read(self, *a):
            data = self._f.read(*a)
            c.bytes += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._f, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._f.close()

    def fake_open(path, *a, **k):
        c.opened.append(str(path))
        return _Wrapped(builtins.open(path, *a, **k))

    monkeypatch.setattr(audit_query, "open", fake_open, raising=False)
    return c


def test_byte_bound(tmp_path, counter):
    path = tmp_path / "audit.jsonl"
    other = json.dumps({"event_type": "other", "n": 1})
    lines = [other] * 999_990
    lines += [other] * 4 + [_row(remaining=7)] + [other] * 5
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    snap = read_latest_rate_limit(path)
    assert snap is not None and snap.remaining == 7
    assert counter.bytes < 4 * audit_query._TAIL_BLOCK_SIZE


def test_rotated_not_opened_when_current_has_row(tmp_path, counter):
    (tmp_path / "audit.20250101.jsonl").write_text(_row(remaining=1) + "\n")
    cur = tmp_path / "audit.jsonl"
    cur.write_text(_row(remaining=2) + "\n")
    assert read_latest_rate_limit(cur).remaining == 2
    assert counter.opened == [str(cur)]


def test_rotated_newest_first(tmp_path):
    cur = tmp_path / "audit.jsonl"
    cur.write_text(json.dumps({"event_type": "other"}) + "\n")
    (tmp_path / "audit.20250101.jsonl").write_text(
        _row(remaining=1) + "\n" + _row(remaining=2) + "\n"
    )
    (tmp_path / "audit.20250201.jsonl").write_text(
        _row(remaining=3) + "\n" + _row(remaining=4) + "\n"
    )
    assert read_latest_rate_limit(cur).remaining == 4


def test_only_older_rotated_has_row(tmp_path):
    cur = tmp_path / "audit.jsonl"
    cur.write_text("")
    (tmp_path / "audit.20250101.jsonl").write_text(_row(remaining=1) + "\n")
    (tmp_path / "audit.20250201.jsonl").write_text('{"event_type": "x"}\n')
    assert read_latest_rate_limit(cur).remaining == 1


def test_broken_last_line(tmp_path):
    cur = tmp_path / "audit.jsonl"
    cur.write_text(_row(remaining=8) + "\n{broken\n\n")
    assert read_latest_rate_limit(cur).remaining == 8


def test_empty_and_missing(tmp_path):
    cur = tmp_path / "audit.jsonl"
    assert read_latest_rate_limit(cur) is None
    cur.write_text("")
    assert read_latest_rate_limit(cur) is None


def test_long_line_across_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_query, "_TAIL_BLOCK_SIZE", 16)
    cur = tmp_path / "audit.jsonl"
    cur.write_text(_row(remaining=9, correlation_id="x" * 200) + "\n")
    snap = read_latest_rate_limit(cur)
    assert snap.remaining == 9 and snap.correlation_id == "x" * 200


@pytest.mark.parametrize("pad", range(0, 4))
def test_multibyte_across_boundary(tmp_path, monkeypatch, pad):
    monkeypatch.setattr(audit_query, "_TAIL_BLOCK_SIZE", 16)
    cur = tmp_path / "audit.jsonl"
    cid = "a" * pad + "\u65e5\u672c\u8a9e\u00e9" * 5
    cur.write_text(_row(correlation_id=cid) + "\n", encoding="utf-8")
    assert read_latest_rate_limit(cur).correlation_id == cid


def test_no_trailing_newline(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_query, "_TAIL_BLOCK_SIZE", 16)
    cur = tmp_path / "audit.jsonl"
    cur.write_text(_row(remaining=1) + "\n" + _row(remaining=6))
    assert read_latest_rate_limit(cur).remaining == 6


def test_invalid_utf8_line_skipped(tmp_path):
    cur = tmp_path / "audit.jsonl"
    cur.write_bytes(_row(remaining=3).encode() + b"\n" + b"\xff\xfe\x80\n")
    assert read_latest_rate_limit(cur).remaining == 3


def test_missing_optional_fields(tmp_path):
    cur = tmp_path / "audit.jsonl"
    rec = json.loads(_row())
    del rec["used"], rec["correlation_id"]
    cur.write_text(json.dumps(rec) + "\n")
    snap = read_latest_rate_limit(cur)
    assert snap.used is None and snap.correlation_id is None
