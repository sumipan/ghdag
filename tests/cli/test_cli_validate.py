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
