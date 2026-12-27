import json
import logging
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ghdag.cli.main import main
from ghdag.io import _rotate
from ghdag.io.audit import append_audit_record
from ghdag.io.audit_query import read_audit_records

SRC = str(Path(__file__).resolve().parent.parent / "src")

SCRIPT = """
import sys
from pathlib import Path
from ghdag.io import _rotate
from ghdag.io.audit import append_audit_record
_rotate._MAX_AUDIT_BYTES = 2000
sys.stdin.readline()
w = int(sys.argv[2])
for i in range(150):
    append_audit_record(Path(sys.argv[1]), {"event_type": "md_write", "schema_version": 1, "w": w, "i": i})
"""

TS = "2026-01-02T03-04-05"
FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=ZoneInfo("UTC"))


def _fix_clock(monkeypatch, max_bytes=0):
    monkeypatch.setattr(_rotate, "_MAX_AUDIT_BYTES", max_bytes)
    monkeypatch.setattr(_rotate, "_now", lambda: FIXED)


def test_multiprocess_no_loss(tmp_path):
    audit = tmp_path / "audit.jsonl"
    env = {"PYTHONPATH": SRC, "PATH": "/usr/bin:/bin"}
    procs = []
    try:
        for w in range(6):
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", SCRIPT, str(audit), str(w)],
                    stdin=subprocess.PIPE,
                    env=env,
                    text=True,
                )
            )
        for p in procs:
            p.stdin.write("go\n")
            p.stdin.flush()
        codes = [p.wait() for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdin.close()
    assert codes == [0] * 6
    rotated = list(tmp_path.glob("audit.*.jsonl"))
    assert len(rotated) > 1
    lines = []
    for f in [*rotated, audit]:
        lines += f.read_text().splitlines()
    assert len(lines) == 900
    pairs = {(d["w"], d["i"]) for d in map(json.loads, lines)}
    assert len(pairs) == 900


def test_same_second_rotations_keep_order(tmp_path, monkeypatch):
    _fix_clock(monkeypatch)
    audit = tmp_path / "audit.jsonl"
    for i in range(12):
        append_audit_record(audit, {"event_type": "md_write", "schema_version": 1, "i": i})
    assert len(list(tmp_path.glob("audit.*.jsonl"))) == 11
    assert [r["i"] for r in read_audit_records(audit)] == list(range(12))


def test_collision_name(tmp_path, monkeypatch):
    _fix_clock(monkeypatch, max_bytes=0)
    audit = tmp_path / "audit.jsonl"
    existing = tmp_path / f"audit.{TS}.jsonl"
    existing.write_text("old\n")
    audit.write_text("x\n")
    _rotate._do_rotate(audit)
    assert existing.read_text() == "old\n"
    assert (tmp_path / f"audit.{TS}_001.jsonl").read_text() == "x\n"
    audit.write_text("y\n")
    other = tmp_path / "sub"
    other.mkdir()
    a2 = other / "audit.jsonl"
    a2.write_text("z\n")
    _rotate._do_rotate(a2)
    assert (other / f"audit.{TS}.jsonl").exists()


def test_names_exhausted_warns_and_appends(tmp_path, monkeypatch, caplog):
    _fix_clock(monkeypatch)
    monkeypatch.setattr(_rotate, "_MAX_SAME_SECOND", 2)
    audit = tmp_path / "audit.jsonl"
    (tmp_path / f"audit.{TS}.jsonl").write_text("a\n")
    for n in (1, 2):
        (tmp_path / f"audit.{TS}_{n:03d}.jsonl").write_text("a\n")
    audit.write_text('{"event_type": "old"}\n')
    with caplog.at_level(logging.WARNING, logger="ghdag.io._rotate"):
        append_audit_record(audit, {"event_type": "md_write", "schema_version": 1, "i": 1})
    recs = [r for r in caplog.records if r.name == "ghdag.io._rotate"]
    assert len(recs) == 1 and recs[0].levelno == logging.WARNING
    assert "md_write" in audit.read_text()


def test_lock_file_not_read(tmp_path, capsys):
    audit = tmp_path / "audit.jsonl"
    append_audit_record(audit, {"event_type": "md_write", "schema_version": 1, "correlation_id": "c1"})
    assert (tmp_path / "audit.jsonl.lock").exists()
    recs = read_audit_records(audit)
    assert [r["event_type"] for r in recs] == ["md_write"]
    capsys.readouterr()
    main(["audit-query", "--audit-path", str(audit), "--correlation-id", "c1"])
    out = capsys.readouterr().out
    assert out.count("md_write") >= 1
    assert "lock" not in out
