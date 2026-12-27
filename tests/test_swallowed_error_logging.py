import logging
import pytest
from ghdag.io import done, exec_jsonl

@pytest.fixture(autouse=True)
def _no_stale_root_handlers(monkeypatch): monkeypatch.setattr("logging.root.handlers", [])
@pytest.mark.parametrize("fn,kwargs", [(exec_jsonl.remove_by_uuids, {"uuids": {"good"}}), (exec_jsonl.remove_by_predicate, {"predicate": lambda d: d.get("uuid") == "good"})])
def test_exec_jsonl_keeps_corrupt_line(tmp_path, caplog, fn, kwargs):
    path = tmp_path / "exec.jsonl"
    path.write_text('not json\n{"uuid":"good"}\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert fn(path, **kwargs) == 1
    assert path.read_text(encoding="utf-8") == "not json\n"
    r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.io.exec_jsonl" and str(path) in r.getMessage()
@pytest.mark.parametrize("fn,kwargs", [(exec_jsonl.remove_by_uuids, {"uuids": {"good"}}), (exec_jsonl.remove_by_predicate, {"predicate": lambda d: d["uuid"] == "good"})])
def test_exec_jsonl_keeps_non_object_line(tmp_path, caplog, fn, kwargs):
    path = tmp_path / "exec.jsonl"
    path.write_text('[1]\n{"uuid":"good"}\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert fn(path, **kwargs) == 1
    assert path.read_text(encoding="utf-8") == "[1]\n"
    r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.io.exec_jsonl" and str(path) in r.getMessage()
def test_load_succeeded_skips_unreadable(tmp_path, caplog):
    d = tmp_path / "done"; d.mkdir(); (d / "ok").write_text("0", encoding="utf-8"); (d / "subdir").mkdir()
    with caplog.at_level(logging.WARNING):
        assert done.load_succeeded_from_dir(d) == {"ok"}
    r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.io.done" and str(d / "subdir") in r.getMessage()