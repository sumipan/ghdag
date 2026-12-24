import pytest
import yaml

from ghdag.config.language import EN, UI_KEYS, load_language_pack
from ghdag.core.exceptions import GhdagError
from ghdag.dag._nodes import load_nodes


def _base_pack() -> dict:
    return {"state_labels": dict(EN.state_labels), "ui": dict(EN.ui)}


def _raises(code: str, fn, path, *, chained: bool = False) -> GhdagError:
    with pytest.raises(GhdagError) as ei:
        fn(path)
    exc = ei.value
    assert type(exc) is GhdagError and exc.exit_code == 1
    assert exc.code == code and exc.hint and str(path) in exc.message
    assert (exc.__cause__ is not None) == chained
    return exc


def test_language_pack_unreadable(tmp_path):
    (bad := tmp_path / "bad.yml").write_text("state_labels: [\n")
    for p in (tmp_path / "missing.yml", tmp_path, bad):
        _raises("LANGUAGE_PACK_UNREADABLE", load_language_pack, p, chained=True)


def test_language_pack_invalid_and_valid(tmp_path):
    cases = [
        ["not", "a", "mapping"],
        {"state_labels": dict(EN.state_labels)},
        {**_base_pack(), "state_labels": {**EN.state_labels, "ok": ""}},
        {"state_labels": dict(EN.state_labels), "extra_top": {}},
    ]
    for idx, data in enumerate(cases):
        (p := tmp_path / f"bad-{idx}.yml").write_text(yaml.safe_dump(data))
        _raises("LANGUAGE_PACK_INVALID", load_language_pack, p)
    (ok := tmp_path / "ok.yml").write_text(yaml.safe_dump(_base_pack()))
    assert load_language_pack(ok) == EN


def test_language_pack_unknown_key(tmp_path):
    ui_extra = {**_base_pack(), "ui": {**EN.ui, "bogus": "x"}}
    (p1 := tmp_path / "ui.yml").write_text(yaml.safe_dump(ui_extra))
    exc1 = _raises("LANGUAGE_PACK_UNKNOWN_KEY", load_language_pack, p1)
    assert all(k in exc1.hint for k in UI_KEYS)

    top_extra = {**_base_pack(), "bogus": {}}
    (p2 := tmp_path / "top.yml").write_text(yaml.safe_dump(top_extra))
    exc2 = _raises("LANGUAGE_PACK_UNKNOWN_KEY", load_language_pack, p2)
    assert "state_labels" in exc2.hint and "ui" in exc2.hint


def test_nodes_file_errors_have_hints(tmp_path):
    (not_map := tmp_path / "list.yml").write_text("- a\n")
    (no_name := tmp_path / "noname.yml").write_text("nodes:\n  - labels: {a: 1}\n")
    (bad_yaml := tmp_path / "bad.yml").write_text("nodes: [unclosed\n")
    (non_list := tmp_path / "nonlist.yml").write_text("nodes: {a: 1}\n")
    (dup := tmp_path / "dup.yml").write_text(
        "nodes:\n  - {name: a, labels: {x: 1}, ssh: h, workdir: /w}\n"
        "  - {name: a, labels: {x: 1}, ssh: h, workdir: /w}\n"
    )
    for p in (tmp_path / "missing.yml", not_map, no_name, non_list, dup):
        _raises("NODES_FILE_INVALID", load_nodes, p)
    _raises("NODES_FILE_INVALID", load_nodes, bad_yaml, chained=True)
