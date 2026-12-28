from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import ghdag.core.timefmt as tf
import ghdag.io.audit as audit

T = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
T9 = T.astimezone(timezone(timedelta(hours=9)))


def test_record_ts_keeps_offset():
    assert tf.record_ts(T) == "2026-01-02T03:04:05.678901+00:00"
    assert tf.record_ts(T9) == "2026-01-02T12:04:05.678901+09:00"


def test_record_utc():
    assert tf.record_utc(T9) == "2026-01-02T03:04:05.678901+00:00"


def test_record_epoch():
    assert tf.record_epoch(0) == "1970-01-01T00:00:00+00:00"
    assert tf.record_epoch(0, ZoneInfo("Asia/Tokyo")) == "1970-01-01T09:00:00+09:00"


def test_record_now_tz():
    out = datetime.fromisoformat(tf.record_now(ZoneInfo("Asia/Tokyo")))
    assert out.utcoffset() == timedelta(hours=9)


def test_file_stamp_patterns():
    assert tf.file_stamp(T) == "20260102030405"
    assert tf.file_stamp(T, tf.FILE_STAMP_UTC_Z) == "20260102T030405Z"
    assert tf.file_stamp(T, tf.FILE_STAMP_UTC_MICRO) == "20260102T030405.678901Z"
    assert tf.file_stamp(T, tf.FILE_STAMP_ROTATE) == "2026-01-02T03-04-05"


def test_file_stamp_rejects_unknown_pattern():
    with pytest.raises(ValueError):
        tf.file_stamp(T, "%Y")


def test_display_ts():
    assert tf.display_ts(T) == "2026-01-02 03:04"


def test_resolve_tz():
    assert tf.resolve_tz("UTC") == ZoneInfo("UTC")
    assert audit.resolve_tz is tf.resolve_tz


def test_record_date():
    from datetime import date

    assert tf.record_date(date(2026, 1, 2)) == "2026-01-02"


def test_record_utc_z():
    assert tf.record_utc_z(T9) == "2026-01-02T03:04:05Z"


def test_record_epoch_local():
    assert tf.record_epoch_local(0) == datetime.fromtimestamp(0, tz=timezone.utc).astimezone().isoformat()


def test_file_stamp_local_t():
    assert tf.file_stamp(T, tf.FILE_STAMP_LOCAL_T) == "20260102T030405"
    assert "FILE_STAMP_LOCAL_T" in tf.__all__
