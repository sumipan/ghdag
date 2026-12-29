"""Error shape and exit codes of the two ``python -m ghdag.workflow`` entry points."""
from __future__ import annotations

import pytest

from ghdag.forge.local import LocalForge
from ghdag.workflow import render, state_machine

BASE = """name: wf
template_dir: templates
triggers:
  - label: "go"
    handler: h
handlers:
  h:
    steps:
      - id: s
        template: s
        engine: shell
"""
VALID = BASE + """transitions:
  a: [b]
"""


def _first(capsys) -> list[str]:
    return capsys.readouterr().err.splitlines()


def _wf(tmp_path, text):
    (tmp_path / "templates").mkdir(exist_ok=True)
    (tmp_path / "templates" / "s.md").write_text("true\n")
    p = tmp_path / "wf.yml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_broken_yaml(tmp_path, capsys):
    f = _wf(tmp_path, "a: [unclosed\n")
    assert state_machine.main(["transition", "--workflow", f, "1", "x"]) == 3
    err = capsys.readouterr().err
    assert err.startswith("error[WORKFLOW_")
    assert "Traceback" not in err


def test_missing_workflow(tmp_path, capsys):
    f = str(tmp_path / "nope.yml")
    assert state_machine.main(["transition", "--workflow", f, "1", "x"]) == 3
    lines = _first(capsys)
    assert lines[0].startswith("error[INPUT_FILE_NOT_FOUND]:")
    assert lines[1].startswith("  hint:")


def test_no_transitions(tmp_path, capsys):
    f = _wf(tmp_path, BASE)
    rc = state_machine.main(["transition", "--workflow", f, "1", "x"])
    lines = _first(capsys)
    assert rc == 3
    assert lines[0].startswith("error[WORKFLOW_TRANSITIONS_MISSING]:")


@pytest.mark.parametrize("argv", [[], ["transition", "--workflow", "w", "nan", "x"]])
def test_usage_errors(argv, capsys):
    assert state_machine.main(argv) == 2
    assert _first(capsys)[0].startswith("error[CLI_USAGE]:")


def _forge(tmp_path, monkeypatch, labels, local_forge_config):
    monkeypatch.chdir(tmp_path)
    local_forge_config(tmp_path, tmp_path)
    return LocalForge(tmp_path)


def test_transition_refused(tmp_path, monkeypatch, capsys, local_forge_config):
    forge = _forge(tmp_path, monkeypatch, [], local_forge_config)
    n = forge.issue_create("t", "b")
    f = _wf(tmp_path, VALID)
    assert state_machine.main(["transition", "--workflow", f, str(n), "b"]) == 1
    assert _first(capsys)[0].startswith("error[TRANSITION_REFUSED]:")


def test_transition_ok(tmp_path, monkeypatch, capsys, local_forge_config):
    forge = _forge(tmp_path, monkeypatch, ["a"], local_forge_config)
    n = forge.issue_create("t", "b", labels=["a"])
    f = _wf(tmp_path, VALID)
    assert state_machine.main(["transition", "--workflow", f, str(n), "b"]) == 0
    names = [lbl["name"] for lbl in forge.issue_get(n, fields=["labels"])["labels"]]
    assert "b" in names and "a" not in names


def test_render_usage(tmp_path, capsys):
    t = tmp_path / "t.sh"
    t.write_text("true\n")
    assert render.main([]) == 2
    assert _first(capsys)[0].startswith("error[CLI_USAGE]:")
    assert render.main([str(t), "novalue"]) == 2
    assert _first(capsys)[0].startswith("error[CLI_USAGE]:")


def test_render_missing_template(tmp_path, capsys):
    assert render.main([str(tmp_path / "none.sh")]) == 2
    assert _first(capsys)[0].startswith("error[RENDER_TEMPLATE_NOT_FOUND]:")


def test_render_undefined_variable(tmp_path, capsys):
    t = tmp_path / "t.sh"
    t.write_text("echo $missing\n")
    assert render.main([str(t)]) == 2
    line = _first(capsys)[0]
    assert line.startswith("error[RENDER_TEMPLATE_UNDEFINED_VARIABLE]: template render error")


def test_render_bash_exit_code(tmp_path):
    t = tmp_path / "t.sh"
    t.write_text("exit 7\n")
    assert render.main([str(t)]) == 7
