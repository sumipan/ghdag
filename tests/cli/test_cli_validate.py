"""Tests for ghdag validate — Issue #6169."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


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
        (tmp_path / "test.yml").write_text(yaml_content, encoding="utf-8")
        _make_templates(tmp_path, "step1")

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
        (tmp_path / "bad.yml").write_text(yaml_content, encoding="utf-8")
        _make_templates(tmp_path, "step1")

        with pytest.raises(SystemExit) as exc:
            main(["validate", str(tmp_path), "--json"])
        assert exc.value.code == 3
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["valid"] is False
        assert payload["errors"][0]["code"] == "STEP_ENGINE_UNKNOWN"
        assert str(payload["errors"][0]["file"]).endswith("bad.yml")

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
    (directory / "good.yml").write_text(_MIXED_GOOD_YAML, encoding="utf-8")
    (directory / "bad.yml").write_text(_MIXED_BAD_YAML, encoding="utf-8")
    _make_templates(directory, "step")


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
    assert payload["errors"][0]["file"] == "bad.yml"
    assert payload["errors"][0]["code"] == "STEP_ENGINE_UNKNOWN"
    assert payload["errors"][0]["hint"]


def test_validate_lists_yml_before_yaml(tmp_path, capsys) -> None:
    """Workflow names keep the loader order: *.yml first, then *.yaml."""
    from ghdag.cli import main

    (tmp_path / "a.yaml").write_text(
        _MIXED_GOOD_YAML.replace("name: good", "name: from-yaml"), encoding="utf-8"
    )
    (tmp_path / "b.yml").write_text(
        _MIXED_GOOD_YAML.replace("name: good", "name: from-yml"), encoding="utf-8"
    )
    _make_templates(tmp_path, "step")

    main(["validate", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["workflows"] == ["from-yml", "from-yaml"]


def test_validate_duplicate_name_across_layouts_exit_three(tmp_path, capsys) -> None:
    """Refs Issue #9064 AC6 — validate reports duplicate names from mixed layouts."""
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
    (tmp_path / "dup.yml").write_text(shell_yaml, encoding="utf-8")
    _make_templates(tmp_path, "p1")
    folder_dup = tmp_path / "dup"
    folder_dup.mkdir()
    (folder_dup / "workflow.yml").write_text(shell_yaml, encoding="utf-8")
    (folder_dup / "p1.md").write_text('echo "dup"\n', encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        main(["validate", str(tmp_path), "--json"])
    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is False
    assert len(payload["errors"]) == 2
    paths = {e["file"] for e in payload["errors"]}
    assert paths == {"dup.yml", "dup/workflow.yml"}
    for entry in payload["errors"]:
        assert entry["code"] == "WORKFLOW_NAME_DUPLICATE"
        assert entry["hint"]
