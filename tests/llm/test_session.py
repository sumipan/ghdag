from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from ghdag.llm.session import SessionStore


def test_lookup_returns_none_when_missing(tmp_path):
    store = SessionStore(tmp_path / ".sessions")

    assert store.lookup("missing") is None


def test_lookup_respects_max_age(tmp_path):
    store = SessionStore(tmp_path / ".sessions")
    store.record("k1", "claude", "sess-abc")

    assert store.lookup("k1", max_age=timedelta(seconds=0)) is None


def test_invalidate_removes_record(tmp_path):
    store = SessionStore(tmp_path / ".sessions")
    store.record("k1", "claude", "sess-abc")

    assert store.invalidate("k1") is True
    assert store.lookup("k1") is None
    assert store.invalidate("k1") is False


def test_gc_deletes_only_expired_sessions(tmp_path):
    store = SessionStore(tmp_path / ".sessions")
    store.record("new", "claude", "sess-new")

    store_dir = tmp_path / ".sessions"
    old_path = store_dir / "old.json"
    old_created = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    old_data = {
        "engine": "claude",
        "session_id": "sess-old",
        "created_at": old_created.isoformat(),
    }
    old_path.write_text(json.dumps(old_data), encoding="utf-8")

    deleted = store.gc(max_age=timedelta(days=7))

    assert deleted == 1
    assert store.lookup("old") is None
    assert store.lookup("new") is not None


def test_lookup_legacy_record_falls_back_to_mtime(tmp_path):
    store_dir = tmp_path / ".sessions"
    store_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = store_dir / "legacy.json"
    legacy_path.write_text(
        json.dumps({"engine": "claude", "session_id": "sess-legacy"}),
        encoding="utf-8",
    )
    expected = datetime(2024, 6, 1, 9, 0, 0, tzinfo=timezone.utc)
    os.utime(legacy_path, (expected.timestamp(), expected.timestamp()))

    store = SessionStore(store_dir)
    resolved = store.lookup("legacy")

    assert resolved is not None
    assert resolved.engine == "claude"
    assert resolved.session_id == "sess-legacy"
    assert resolved.created_at == expected


def test_record_cwd_roundtrip(tmp_path) -> None:
    """Refs sumipan/ghdag#8339 AC6."""
    target = tmp_path / "work"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    store = SessionStore(tmp_path / ".sessions")
    store.record("k", "claude", "sess-1", cwd=str(link))
    resolved = store.lookup("k")
    assert resolved is not None
    assert resolved.cwd == os.path.realpath(target)


def test_lookup_keeps_23_hour_old_record_without_max_age(tmp_path) -> None:
    """Refs #10306 AC8 — stale records remain visible without max_age."""
    store_dir = tmp_path / ".sessions"
    store_dir.mkdir(parents=True, exist_ok=True)
    reference_now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    old_created = reference_now - timedelta(hours=23)
    old_path = store_dir / "old.json"
    old_path.write_text(
        json.dumps(
            {
                "engine": "claude",
                "session_id": "sess-old",
                "created_at": old_created.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    store = SessionStore(store_dir)
    resolved = store.lookup("old")
    assert resolved is not None
    assert resolved.session_id == "sess-old"


def test_legacy_record_without_cwd(tmp_path) -> None:
    """Refs sumipan/ghdag#8339 AC6."""
    store = SessionStore(tmp_path / ".sessions")
    store.record("legacy", "claude", "sess-old")
    resolved = store.lookup("legacy")
    assert resolved is not None
    assert resolved.cwd is None
