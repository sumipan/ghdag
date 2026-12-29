"""`ghdag validate` prints a hint line for malformed workflow files."""

import logging

import pytest

from ghdag.cli.main import main


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _validate(tmp_path, capsys, body):
    folder = tmp_path / "wf"
    folder.mkdir()
    (folder / "workflow.yml").write_text(body, encoding="utf-8")
    with pytest.raises(SystemExit) as exc_info:
        main(["validate", str(tmp_path)])
    assert exc_info.value.code == 3
    return capsys.readouterr().out.splitlines()


def _assert_hint_follows(lines, prefix):
    idx = next(i for i, ln in enumerate(lines) if prefix in ln)
    return idx, lines[idx + 1]


def test_missing_triggers_has_hint(tmp_path, capsys):
    lines = _validate(
        tmp_path,
        capsys,
        "name: wf\nhandlers:\n  h:\n    steps:\n      - template: t\n        model: m\n",
    )
    _, nxt = _assert_hint_follows(lines, "error[WORKFLOW_INVALID]")
    assert nxt.startswith("  hint:")


def test_steps_not_a_list_has_hint(tmp_path, capsys):
    lines = _validate(
        tmp_path,
        capsys,
        "name: wf\ntriggers:\n  - label: l\n    handler: h\nhandlers:\n  h:\n    steps: oops\n",
    )
    idx, nxt = _assert_hint_follows(lines, "error[WORKFLOW_INVALID]")
    assert "'steps' must be a list" in lines[idx]
    assert nxt.startswith("  hint:")


def test_redo_max_zero_has_hint(tmp_path, capsys):
    lines = _validate(
        tmp_path,
        capsys,
        "name: wf\ntriggers:\n  - label: l\n    handler: h\nhandlers:\n  h:\n    steps:\n"
        "      - id: a\n        template: t\n        model: m\n"
        "        redo: {from: a, max: 0}\n",
    )
    _, nxt = _assert_hint_follows(lines, "error[STEP_REDO_INVALID]")
    assert nxt.startswith("  hint:")


def test_context_hook_template_variable_has_hint(tmp_path, capsys):
    lines = _validate(
        tmp_path,
        capsys,
        "name: wf\ntriggers:\n  - label: l\n    handler: h\nhandlers:\n  h:\n"
        "    context_hook: python3 ${workflow_dir}/hooks/context.py\n    steps:\n"
        "      - id: a\n        template: t\n        model: m\n",
    )
    idx, nxt = _assert_hint_follows(lines, "error[CONTEXT_HOOK_TEMPLATE_VARIABLE]")
    assert "'h'" in lines[idx]
    assert "${workflow_dir}" in lines[idx]
    assert nxt.startswith("  hint:")
