"""Tests for ghdag validate — Issue #6169."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_folder_workflow(parent: Path, folder_name: str, yaml_content: str) -> Path:
    wf_dir = parent / folder_name
    wf_dir.mkdir(parents=True, exist_ok=True)
    (wf_dir / "workflow.yml").write_text(yaml_content, encoding="utf-8")
    return wf_dir


def _make_templates(workflow_dir: Path, *names: str) -> None:
    templates = workflow_dir / "templates"
    templates.mkdir(exist_ok=True)
    for name in names:
        (templates / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")


class TestValidateCli:
    def test_valid_workflows_exit_zero_and_summary_line(self, tmp_path, capsys):
        from ghdag.cli import main

        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        model: claude-sonnet-4-6
"""
        wf_dir = _write_folder_workflow(tmp_path, "test", yaml_content)
        (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")

        main(["validate", str(tmp_path)])
        captured = capsys.readouterr()
        assert captured.out.strip().splitlines()[-1] == "validated 1 file(s), 0 error(s)"

    def test_unknown_engine_json_exit_three(self, tmp_path, capsys):
        from ghdag.cli import main

        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        model: claude-sonnet-4-6
        engine: nonexistent
"""
        wf_dir = _write_folder_workflow(tmp_path, "bad", yaml_content)
        (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")

        with pytest.raises(SystemExit) as exc:
            main(["validate", str(tmp_path), "--json"])
        assert exc.value.code == 3
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["valid"] is False
        assert payload["errors"][0]["code"] == "STEP_ENGINE_UNKNOWN"
        assert payload["errors"][0]["file"] == "bad/workflow.yml"

    def test_missing_directory_exit_two(self, capsys):
        from ghdag.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["validate", "/nonexistent-dir"])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        first_stderr = captured.err.splitlines()[0]
        assert first_stderr.startswith("error[WORKFLOWS_DIR_NOT_FOUND]:")


_MIXED_GOOD_YAML = """\
name: good
template_dir: templates
triggers:
  - label: "good:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        engine: shell
"""

_MIXED_BAD_YAML = """\
name: bad
template_dir: templates
triggers:
  - label: "bad:ready"
    handler: run
handlers:
  run:
    steps:
      - template: step
        engine: agy
        model: sample-model
"""


def _write_mixed_workflows(directory: Path) -> None:
    good_dir = _write_folder_workflow(directory, "good", _MIXED_GOOD_YAML)
    bad_dir = _write_folder_workflow(directory, "bad", _MIXED_BAD_YAML)
    _make_templates(good_dir, "step")
    _make_templates(bad_dir, "step")


def test_validate_mixed_dir_reports_same_json(tmp_path, capsys) -> None:
    """Refs Issue #9062 AC5 — validate reports all files when some fail to load."""
    from ghdag.cli import main

    _write_mixed_workflows(tmp_path)

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(tmp_path), "--json"])
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is False
    assert payload["files"] == 2
    assert payload["workflows"] == ["good"]
    assert len(payload["errors"]) == 1
    assert payload["errors"][0]["file"] == "bad/workflow.yml"
    assert payload["errors"][0]["code"] == "STEP_ENGINE_UNKNOWN"
    assert payload["errors"][0]["hint"]


def test_validate_reports_misplaced_flat_yaml_exit_three(tmp_path, capsys) -> None:
    """Refs #9240 AC4 — validate reports WORKFLOW_FILE_MISPLACED for top-level YAML."""
    from ghdag.cli import main

    review_yaml = """\
name: review
triggers:
  - label: "review:ready"
    handler: h
handlers:
  h:
    steps:
      - template: p1
        engine: shell
"""
    (tmp_path / "old.yml").write_text(
        review_yaml.replace("name: review", "name: old"), encoding="utf-8",
    )
    review = _write_folder_workflow(tmp_path, "review", review_yaml)
    (review / "p1.md").write_text('echo "ok"\n', encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(tmp_path), "--json"])
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["workflows"] == ["review"]
    assert len(payload["errors"]) == 1
    err = payload["errors"][0]
    assert err["file"] == "old.yml"
    assert err["code"] == "WORKFLOW_FILE_MISPLACED"
    assert err.get("hint") and "old/workflow.yml" in err["hint"]


def test_validate_duplicate_name_across_two_folders_exit_three(tmp_path, capsys) -> None:
    """Refs #9240 — validate reports duplicate names from two folder workflows."""
    from ghdag.cli import main

    shell_yaml = """\
name: dup
triggers:
  - label: "dup:ready"
    handler: h
handlers:
  h:
    steps:
      - template: p1
        engine: shell
"""
    folder_a = _write_folder_workflow(tmp_path, "a", shell_yaml)
    folder_b = _write_folder_workflow(tmp_path, "b", shell_yaml)
    (folder_a / "p1.md").write_text('echo "a"\n', encoding="utf-8")
    (folder_b / "p1.md").write_text('echo "b"\n', encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(tmp_path), "--json"])
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is False
    assert len(payload["errors"]) == 2
    paths = {e["file"] for e in payload["errors"]}
    assert paths == {"a/workflow.yml", "b/workflow.yml"}
    for entry in payload["errors"]:
        assert entry["code"] == "WORKFLOW_NAME_DUPLICATE"
        assert entry["hint"]


def _redo_workflow_yaml(steps: str) -> str:
    return (
        "name: redo\n"
        "triggers:\n"
        "  - label: \"redo:ready\"\n"
        "    handler: h\n"
        "handlers:\n"
        "  h:\n"
        "    steps:\n"
        f"{steps}"
    )


def _shell_step(step_id: str, depends: str = "", redo: str = "") -> str:
    text = f"      - id: {step_id}\n        template: p\n        engine: shell\n"
    if depends:
        text += f"        depends: [{depends}]\n"
    if redo:
        text += f"        redo: {redo}\n"
    return text


_REDO_STEPS = (
    _shell_step("prep")
    + _shell_step("make", "prep")
    + _shell_step("fix", "make")
    + _shell_step("review", "fix", "{from: make, max: 2}")
    + _shell_step("after", "review")
)


def _write_redo_workflow(tmp_path: Path, steps: str) -> None:
    wf_dir = _write_folder_workflow(tmp_path, "redo", _redo_workflow_yaml(steps))
    (wf_dir / "p.md").write_text('echo "ok"\n', encoding="utf-8")


def test_validate_lists_redo_range_in_text(tmp_path, capsys) -> None:
    """Refs #9995 — check step, from step, max and the range steps are listed."""
    from ghdag.cli import main

    _write_redo_workflow(tmp_path, _REDO_STEPS)

    main(["validate", str(tmp_path)])
    out = capsys.readouterr().out.splitlines()
    redo_lines = [line for line in out if "redo" in line and "review" in line]
    assert len(redo_lines) == 1
    line = redo_lines[0]
    for part in ("check=review", "from=make", "max=2", "make, fix, review"):
        assert part in line
    assert out[-1] == "validated 1 file(s), 0 error(s)"


def test_validate_json_has_redo_key(tmp_path, capsys) -> None:
    """Refs #9995."""
    from ghdag.cli import main

    _write_redo_workflow(tmp_path, _REDO_STEPS)

    main(["validate", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["redo"] == [
        {
            "file": "redo/workflow.yml",
            "workflow": "redo",
            "handler": "h",
            "check": "review",
            "from": "make",
            "max": 2,
            "range": ["make", "fix", "review"],
        }
    ]


def test_validate_without_redo_has_no_redo_output(tmp_path, capsys) -> None:
    """Refs #9995 — workflows without redo print what they printed before."""
    from ghdag.cli import main

    steps = _REDO_STEPS.replace("        redo: {from: make, max: 2}\n", "")
    _write_redo_workflow(tmp_path, steps)

    main(["validate", str(tmp_path)])
    assert capsys.readouterr().out == "validated 1 file(s), 0 error(s)\n"
    main(["validate", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"valid", "files", "workflows", "errors"}


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(
            _shell_step("a")
            + _shell_step("b")
            + _shell_step("check", "b", "{from: a, max: 1}"),
            id="from-not-an-ancestor",
        ),
        pytest.param(
            _shell_step("a")
            + _shell_step("b", "a")
            + _shell_step("c1", "b", "{from: a, max: 1}")
            + _shell_step("c2", "c1", "{from: b, max: 1}"),
            id="overlapping-ranges",
        ),
        pytest.param(
            _shell_step("a")
            + _shell_step("b", "a")
            + _shell_step("check", "b", "{from: a, max: 1}")
            + _shell_step("side", "a"),
            id="side-branch",
        ),
    ],
)
def test_validate_reports_invalid_redo_range(tmp_path, capsys, steps) -> None:
    """Refs #9995 AC6."""
    from ghdag.cli import main

    _write_redo_workflow(tmp_path, steps)

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(tmp_path), "--json"])
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert [e["code"] for e in payload["errors"]] == ["STEP_REDO_INVALID"]
