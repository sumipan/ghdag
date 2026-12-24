import inspect
import logging
from types import SimpleNamespace

import pytest

from ghdag.core.models.metrics import FailureClass
from ghdag.files import promote, writer
from ghdag.io import _rotate, audit

NAMES = [n for n in dir(audit) if n.startswith("write_") and n.endswith("_audit")]
VALUES = {"str": "x", "int": 1, "float": 1.0, "list[str]": ["x"]}


def _check(caplog, name):
    recs = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.name for r in recs] == [name]


@pytest.mark.parametrize("name", [*NAMES, "write_audit_log"])
def test_audit_writers_warn(name, tmp_path, caplog):
    fn = getattr(audit, name)
    kw = {"exec_lines_count": 1, "context": audit.AuditContext()}
    for p in list(inspect.signature(fn).parameters.values())[1:]:
        if p.default is p.empty and p.name not in kw:
            kw[p.name] = VALUES.get(p.annotation.split(" |")[0], next(iter(FailureClass)))
    fn(tmp_path, **{k: v for k, v in kw.items() if k in inspect.signature(fn).parameters})
    _check(caplog, "ghdag.io.audit")


def test_rotation_failure_warns(tmp_path, monkeypatch, caplog):
    p = tmp_path / "audit.jsonl"
    p.write_text("x")
    monkeypatch.setattr(_rotate, "_MAX_AUDIT_BYTES", 0)
    monkeypatch.setattr(_rotate, "_do_rotate", lambda _p: (_ for _ in ()).throw(OSError()))
    _rotate._maybe_rotate(p)
    _check(caplog, "ghdag.io._rotate")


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
