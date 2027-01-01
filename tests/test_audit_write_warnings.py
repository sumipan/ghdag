import inspect
import json
import logging
from types import SimpleNamespace

import pytest

from ghdag.core.models.metrics import FailureClass
from ghdag.files import promote, writer
from ghdag.io import _rotate, audit

REQUIRED = {"write_task_exit_audit", "write_task_skipped_by_upstream_audit", "write_audit_log"}
NAMES = [
    n
    for n in dir(audit)
    if n.startswith("write_") and n.endswith("_audit") and n not in REQUIRED
]
VALUES = {"str": "x", "int": 1, "float": 1.0, "list[str]": ["x"]}


def _check(caplog, name, step="check the audit file path and permissions"):
    recs = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.name for r in recs] == [name]
    assert step in recs[0].getMessage()


def _call(name, tmp_path):
    fn = getattr(audit, name)
    kw = {"exec_lines_count": 1, "context": audit.AuditContext()}
    for p in list(inspect.signature(fn).parameters.values())[1:]:
        if p.default is p.empty and p.name not in kw:
            kw[p.name] = "task_complete" if p.name == "event_type" else VALUES.get(p.annotation.split(" |")[0], next(iter(FailureClass)))
    fn(tmp_path, **{k: v for k, v in kw.items() if k in inspect.signature(fn).parameters})


@pytest.mark.parametrize("name", NAMES)
def test_audit_writers_warn(name, tmp_path, caplog):
    _call(name, tmp_path)
    _check(caplog, "ghdag.io.audit")


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_required_audit_writers_raise_on_unwritable_path(name, tmp_path):
    bad = tmp_path / "audit.jsonl"
    bad.mkdir()
    with pytest.raises(audit.AuditWriteError):
        _call(name, bad)


def test_rotation_failure_warns(tmp_path, monkeypatch, caplog):
    p = tmp_path / "audit.jsonl"
    p.write_text("x")
    monkeypatch.setattr(_rotate, "_MAX_AUDIT_BYTES", 0)
    monkeypatch.setattr(_rotate, "_do_rotate", lambda _p: (_ for _ in ()).throw(OSError()))
    _rotate._maybe_rotate(p)
    _check(caplog, "ghdag.io._rotate", "check the audit directory permissions and free disk space")


def test_md_write_and_promote_warn(tmp_path, monkeypatch, caplog):
    bad = SimpleNamespace(audit_path=str(tmp_path))
    monkeypatch.setattr(writer, "resolve_settings", lambda: bad)
    monkeypatch.setattr(promote, "resolve_settings", lambda: bad)
    assert writer.md_write("a.md", "# A\n", repo_root=tmp_path).bytes_written == 4
    _check(caplog, "ghdag.files.writer")
    caplog.clear()
    (tmp_path / "t.md").write_text("# T\n")
    assert promote.md_promote("a.md", "t.md", repo_root=tmp_path).status
    _check(caplog, "ghdag.files.promote")


def test_exec_append_queues_nothing_when_audit_write_fails(tmp_path):
    from ghdag.io import exec_jsonl

    bad = tmp_path / "audit.jsonl"
    bad.mkdir()
    path = tmp_path / "exec.jsonl"
    with pytest.raises(audit.AuditWriteError):
        exec_jsonl.append(
            path,
            [{"uuid": "u1", "command": "true"}],
            audit.AuditContext(),
            audit_path=bad,
        )
    assert not path.exists() or path.read_text() == ""


def test_mark_done_after_skips_marker_when_record_fails(tmp_path):
    from ghdag.io.done import is_done, mark_done_after

    def fail():
        raise audit.AuditWriteError("x")

    with pytest.raises(audit.AuditWriteError):
        mark_done_after(tmp_path / "done", "u1", 0, fail)
    assert not is_done(tmp_path / "done", "u1")
    order: list[str] = []
    mark_done_after(tmp_path / "done", "u1", 0, lambda: order.append(str(is_done(tmp_path / "done", "u1"))))
    assert order == ["False"] and is_done(tmp_path / "done", "u1")


def test_exec_append_writes_lines_and_one_enqueue_record(tmp_path):
    from ghdag.io import exec_jsonl

    path = tmp_path / "exec.jsonl"
    aud = tmp_path / "audit.jsonl"
    exec_jsonl.append(
        path, [{"uuid": "u1", "command": "true"}], audit.AuditContext(), audit_path=aud
    )
    assert len(path.read_text().splitlines()) == 1
    recs = [json.loads(x) for x in aud.read_text().splitlines()]
    assert [r["event_type"] for r in recs] == ["task_enqueued"]


def test_exec_append_failure_leaves_existing_content_unchanged(tmp_path):
    from ghdag.io import exec_jsonl

    path = tmp_path / "exec.jsonl"
    path.write_bytes(b'{"uuid": "old", "command": "true"}\n')
    before = path.read_bytes()
    bad = tmp_path / "audit.jsonl"
    bad.mkdir()
    with pytest.raises(audit.AuditWriteError):
        exec_jsonl.append(
            path, [{"uuid": "u1", "command": "true"}], audit.AuditContext(), audit_path=bad
        )
    assert path.read_bytes() == before


def test_mark_done_after_writes_marker_then_reraises_other_errors(tmp_path):
    from ghdag.io.done import is_done, mark_done_after

    def fail():
        raise RuntimeError("hook")

    with pytest.raises(RuntimeError):
        mark_done_after(tmp_path / "done", "u1", 0, fail)
    assert is_done(tmp_path / "done", "u1")
