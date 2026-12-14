"""Tests for ghdag.workflow — TC-1 to TC-11 (Issue #79 extended schema)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# TC-1: YAML parse (happy path)
# ---------------------------------------------------------------------------
from ghdag_workflow_conftest_helpers import (
    _make_templates,
    _setup_extended_yaml,
    _write_folder_workflow,
)

from ghdag.core.models.workflow import (
    TriggerConfig,
    WorkflowConfig,
)
from ghdag.workflow.loader import (
    ValidationError,
    collect_workflows,
    load_workflows,
)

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


def _write_mixed_good_bad_workflows(directory) -> None:
    directory = Path(directory)
    good_dir = _write_folder_workflow(directory, "good", _MIXED_GOOD_YAML)
    bad_dir = _write_folder_workflow(directory, "bad", _MIXED_BAD_YAML)
    _make_templates(good_dir, "step")
    _make_templates(bad_dir, "step")


def test_load_workflows_still_raises_on_first_invalid_file(tmp_path) -> None:
    """Refs Issue #9062 AC5 — public load_workflows fails on first invalid file."""
    _write_mixed_good_bad_workflows(tmp_path)
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "STEP_ENGINE_UNKNOWN"


def test_collect_workflows_splits_loaded_and_failures(tmp_path) -> None:
    """Refs Issue #9062 AC6 — collect_workflows splits good and bad definitions."""
    _write_mixed_good_bad_workflows(tmp_path)
    result = collect_workflows(tmp_path)
    assert len(result.loaded) == 1
    good_path = (tmp_path / "good" / "workflow.yml").resolve()
    assert good_path in result.loaded
    assert result.loaded[good_path].name == "good"
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.path == (tmp_path / "bad" / "workflow.yml").resolve()
    assert failure.workflow_name == "bad"
    assert failure.error.code == "STEP_ENGINE_UNKNOWN"


def test_collect_workflows_keys_symlinked_files_inside_directory(tmp_path) -> None:
    """Symlinked workflow files are keyed by their entry in the directory."""
    from ghdag.workflow.loader import report_load_failures

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_bad = _write_folder_workflow(outside, "bad", _MIXED_BAD_YAML)
    _make_templates(outside_bad, "step")
    workflows_dir = tmp_path / "workflows"
    workflows_dir.mkdir()
    good_dir = _write_folder_workflow(workflows_dir, "good", _MIXED_GOOD_YAML)
    _make_templates(good_dir, "step")
    bad_link = workflows_dir / "bad"
    bad_link.mkdir()
    (bad_link / "workflow.yml").symlink_to(outside_bad / "workflow.yml")
    _make_templates(bad_link, "step")

    result = collect_workflows(workflows_dir)
    assert len(result.failures) == 1
    assert result.failures[0].path == workflows_dir.resolve() / "bad" / "workflow.yml"

    audit_path = tmp_path / "audit.jsonl"
    report_load_failures(result.failures, audit_path, directory=workflows_dir)
    assert '"file": "bad/workflow.yml"' in audit_path.read_text(encoding="utf-8")


def test_removed_agy_engine_is_unknown(tmp_path) -> None:
    """A removed built-in engine is rejected as unknown."""
    yaml_content = """\
name: test
triggers:
  - label: pipeline:test
    handler: h
handlers:
  h:
    steps:
      - template: step
        engine: agy
        model: sample-model
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step.md").write_text("# step\n", encoding="utf-8")

    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "STEP_ENGINE_UNKNOWN"


class TestTC1YamlParseOk:
    def test_load_returns_config_list(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        configs = load_workflows(tmp_path)
        assert len(configs) == 1

    def test_workflow_name(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert config.name == "stash-pipeline"

    def test_trigger_count(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert len(config.triggers) == 4

    def test_trigger_handler_field(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert config.triggers[0].label == "pipeline:draft-ready"
        assert config.triggers[0].handler == "brushup"

    def test_handlers_is_dict(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert isinstance(config.handlers, dict)
        assert "impl" in config.handlers

    def test_impl_handler_has_three_steps(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert len(config.handlers["impl"].steps) == 3

    def test_on_trigger_issue_context(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert config.handlers["brushup"].on_trigger is not None
        assert config.handlers["brushup"].on_trigger.issue_context is True

    def test_reset_handler_type(self, tmp_path):
        _setup_extended_yaml(tmp_path)
        config = load_workflows(tmp_path)[0]
        assert config.handlers["reset"].type == "reset"

    def test_steps_model_missing_raises_validation_error(self, tmp_path):
        yaml_no_model = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
"""
        _write_folder_workflow(tmp_path, "bad", yaml_no_model)
        with pytest.raises(ValidationError, match="model"):
            load_workflows(tmp_path)

    def test_trigger_missing_handler_raises_validation_error(self, tmp_path):
        yaml_no_handler = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-sonnet-4-6
"""
        _write_folder_workflow(tmp_path, "bad", yaml_no_handler)
        with pytest.raises(ValidationError, match="handler"):
            load_workflows(tmp_path)

    def test_trigger_missing_label_raises_validation_error(self, tmp_path):
        yaml_no_label = """\
name: test
triggers:
  - handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-sonnet-4-6
"""
        _write_folder_workflow(tmp_path, "bad", yaml_no_label)
        with pytest.raises(ValidationError, match="label"):
            load_workflows(tmp_path)


class TestTC9ContextHook:
    def test_yaml_context_hook_parsed(self, tmp_path):
        """context_hook is parsed from YAML into HandlerConfig"""
        yaml_content = """\
name: test-pipeline
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    context_hook: "python -m my_hook"
    steps:
      - template: brushup
        model: claude-opus-4-6
"""
        _write_folder_workflow(tmp_path, "test", yaml_content)
        wf_dir = tmp_path / "test"

        (wf_dir / "brushup.md").write_text("# brushup\n", encoding="utf-8")
        configs = load_workflows(tmp_path)
        assert configs[0].handlers["brushup"].context_hook == "python -m my_hook"


class TestTC10TemplateDir:
    def test_template_dir_absolute_path_preserved(self, tmp_path):
        """Absolute template_dir is kept as-is"""
        abs_templates = tmp_path / "abs-templates"
        abs_templates.mkdir()
        (abs_templates / "brushup.md").write_text("# brushup\n", encoding="utf-8")
        yaml_content = f"""\
name: test-pipeline
template_dir: {abs_templates}
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-opus-4-6
"""
        _write_folder_workflow(tmp_path, "test", yaml_content)
        configs = load_workflows(tmp_path)
        assert configs[0].template_dir == str(abs_templates)

    def test_workflow_config_template_dir_default(self):
        """WorkflowConfig.template_dir defaults to None"""
        config = WorkflowConfig(
            name="test",
            triggers=[TriggerConfig(label="x", handler="y")],
            handlers={},
        )
        assert config.template_dir is None


class TestTC11StaticValidation:
    """Test group covering AC-3–AC-10"""

    def test_handler_reference_mismatch(self, tmp_path):
        """AC-3: trigger referencing nonexistent handler → ValueError"""
        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: nonexistent
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-sonnet-4-6
"""
        _write_folder_workflow(tmp_path, "bad", yaml_content)
        with pytest.raises(ValidationError, match="not defined in handlers"):
            load_workflows(tmp_path)

    def test_template_default_dir(self, tmp_path):
        """AC-7: without template_dir, templates resolve in the workflow folder."""
        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    steps:
      - template: brushup
        model: claude-sonnet-4-6
"""
        wf_dir = _write_folder_workflow(tmp_path, "test", yaml_content)
        with pytest.raises(ValidationError) as exc_info:
            load_workflows(tmp_path)
        assert str(wf_dir / "brushup.md") in str(exc_info.value)

    def test_context_hook_not_found_warns(self, tmp_path, caplog):
        """AC-9: missing context_hook command logs warning (not an error)"""
        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: brushup
handlers:
  brushup:
    context_hook: "nonexistent_cmd_ghdag_test_xyz"
    steps:
      - template: brushup
        model: claude-sonnet-4-6
"""
        _write_folder_workflow(tmp_path, "test", yaml_content)
        wf_dir = tmp_path / "test"

        (wf_dir / "brushup.md").write_text("# brushup\n", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="ghdag.workflow.loader"):
            configs = load_workflows(tmp_path)
        assert len(configs) == 1
        assert any(
            "nonexistent_cmd_ghdag_test_xyz" in r.message for r in caplog.records
        )


class TestLoadTimeStepValidation:
    """Issue #6167 — engine, model, permission, depends validated at load time."""

    def test_unknown_permission_preset_raises(self, tmp_path):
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
        permission: unknown_preset
"""
        _write_folder_workflow(tmp_path, "test", yaml_content)
        wf_dir = tmp_path / "test"

        (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
        with pytest.raises(ValidationError) as exc_info:
            load_workflows(tmp_path)
        err = exc_info.value
        assert err.code == "STEP_PERMISSION_UNKNOWN"
        assert err.hint is not None and "text_only" in err.hint

    def test_model_required_follows_engine_model_flag(self, tmp_path):
        """Refs sumipan/ghdag#8976 AC9."""
        missing_model = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: claude
"""
        claude_dir = tmp_path / "claude-missing"
        claude_dir.mkdir()
        wf_sub = _write_folder_workflow(claude_dir, "test", missing_model)
        (wf_sub / "step1.md").write_text("# step1\n", encoding="utf-8")
        with pytest.raises(ValidationError) as exc_info:
            load_workflows(claude_dir)
        assert exc_info.value.code == "STEP_MODEL_REQUIRED"

        shell_ok = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: shell
"""
        shell_dir = tmp_path / "shell-ok"
        shell_dir.mkdir()
        wf_shell = _write_folder_workflow(shell_dir, "test", shell_ok)
        (wf_shell / "step1.md").write_text("# step1\n", encoding="utf-8")
        configs = load_workflows(shell_dir)
        assert configs[0].handlers["h"].steps[0].engine == "shell"

    def test_unknown_depends_id_raises_with_defined_ids_in_hint(self, tmp_path):
        yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - id: existing
        template: step1
        model: claude-sonnet-4-6
      - id: bad
        template: step2
        model: claude-sonnet-4-6
        depends: [nope]
"""
        _write_folder_workflow(tmp_path, "test", yaml_content)
        wf_dir = tmp_path / "test"

        (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")

        (wf_dir / "step2.md").write_text("# step2\n", encoding="utf-8")
        with pytest.raises(ValidationError) as exc_info:
            load_workflows(tmp_path)
        err = exc_info.value
        assert err.code == "STEP_DEPENDENCY_UNKNOWN"
        assert err.hint is not None and "existing" in err.hint


@pytest.mark.parametrize(
    "node_label_yaml",
    [
        '""',
        '"  "',
        "3",
        "[gpu]",
        '"${node"',
        "null",
    ],
    ids=["empty", "whitespace", "integer", "list", "unclosed_placeholder", "null"],
)
def test_node_label_invalid_raises_with_code_and_hint(
    tmp_path, node_label_yaml: str
) -> None:
    """Refs sumipan/ghdag#9178 AC2."""
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        model: claude-sonnet-4-6
        node_label: {node_label_yaml}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    err = exc_info.value
    assert err.code == "STEP_NODE_LABEL_INVALID"
    assert err.hint


@pytest.mark.parametrize(
    "node_group_yaml",
    [
        '""',
        '"  "',
        "3",
        "[g]",
        '"${g"',
        "null",
    ],
    ids=["empty", "whitespace", "integer", "list", "unclosed_placeholder", "null"],
)
def test_node_group_invalid_raises_with_code_and_hint(
    tmp_path, node_group_yaml: str
) -> None:
    """Refs #9404 AC4."""
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        model: claude-sonnet-4-6
        node_group: {node_group_yaml}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    err = exc_info.value
    assert err.code == "STEP_NODE_GROUP_INVALID"
    assert err.hint


def test_step_node_group_loaded(tmp_path) -> None:
    """Refs #9404 AC5."""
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
        node_group: "${pipeline_id}"
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    step = load_workflows(tmp_path)[0].handlers["h"].steps[0]
    assert step.node_group == "${pipeline_id}"


def test_step_route_loaded(tmp_path):
    """Refs sumipan/ghdag#8361 AC1 — route step exposes primary engine/model from head candidate."""
    yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - id: search
        template: search
        permission: web_research
        route:
          - {engine: claude, model: claude-sonnet-4-6}
          - {engine: cursor, model: gemini-3.8-flash-high}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "search.md").write_text("# search\n", encoding="utf-8")
    step = load_workflows(tmp_path)[0].handlers["h"].steps[0]
    assert step.route == [
        ("claude", "claude-sonnet-4-6"),
        ("cursor", "gemini-3.8-flash-high"),
    ]
    assert step.engine == "claude"
    assert step.model == "claude-sonnet-4-6"


def test_step_route_and_engine_conflict(tmp_path):
    """Refs sumipan/ghdag#8361 AC2."""
    yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        engine: claude
        model: claude-sonnet-4-6
        route:
          - {engine: codex, model: gpt-5.6-sol}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "STEP_ROUTE_INVALID"


def test_step_route_with_live_render_rejected(tmp_path):
    """Refs sumipan/ghdag#8361 AC3."""
    yaml_content = """\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - template: step1
        render: live
        route:
          - {engine: claude, model: claude-sonnet-4-6}
          - {engine: codex, model: gpt-5.6-sol}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "STEP_ROUTE_INVALID"


@pytest.mark.parametrize(
    ("yaml_fragment", "expected_code"),
    [
        (
            """\
      - template: step1
        route:
          - {engine: noclient, model: x}
          - {engine: codex, model: gpt-5.6-sol}
""",
            "STEP_ENGINE_UNKNOWN",
        ),
        (
            """\
      - template: step1
        route:
          - {engine: claude}
          - {engine: codex, model: gpt-5.6-sol}
""",
            "STEP_MODEL_REQUIRED",
        ),
    ],
    ids=["unknown_engine", "missing_model"],
)
def test_step_route_candidate_validation(
    tmp_path, yaml_fragment: str, expected_code: str
) -> None:
    """Refs sumipan/ghdag#8361 AC4."""
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
{yaml_fragment}
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "step1.md").write_text("# step1\n", encoding="utf-8")
    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == expected_code


@pytest.mark.parametrize(
    ("child_engine", "expect_valid"),
    [
        ("cursor", True),
        ("claude", False),
    ],
    ids=["matching_parent_engine", "mismatched_parent_engine"],
)
def test_step_route_resume_from_uses_first_engine(
    tmp_path, child_engine: str, expect_valid: bool
) -> None:
    """Refs sumipan/ghdag#8361 AC5 — resume_from matches route head engine, not default claude."""
    yaml_content = f"""\
name: test
triggers:
  - label: "pipeline:draft-ready"
    handler: h
handlers:
  h:
    steps:
      - id: parent
        template: parent
        route:
          - {{engine: cursor, model: gemini-3.8-flash-high}}
          - {{engine: claude, model: claude-sonnet-4-6}}
      - id: child
        template: child
        engine: {child_engine}
        model: gemini-3.8-flash-high
        resume_from: parent
        depends: [parent]
"""
    _write_folder_workflow(tmp_path, "test", yaml_content)
    wf_dir = tmp_path / "test"

    (wf_dir / "parent.md").write_text("# parent\n", encoding="utf-8")

    (wf_dir / "child.md").write_text("# child\n", encoding="utf-8")
    if expect_valid:
        configs = load_workflows(tmp_path)
        assert len(configs[0].handlers["h"].steps) == 2
    else:
        with pytest.raises(ValidationError) as exc_info:
            load_workflows(tmp_path)
        assert exc_info.value.code == "STEP_RESUME_FROM_INVALID"


_SHELL_STEP_YAML = """\
name: {name}
triggers:
  - label: "{name}:ready"
    handler: h
handlers:
  h:
    steps:
      - template: p1
        engine: shell
"""


def test_load_workflows_reads_folder_workflow_with_folder_templates(tmp_path) -> None:
    """Refs Issue #9064 AC1 — folder workflow.yml uses its folder as template_dir."""
    review = tmp_path / "review"
    review.mkdir()
    (review / "workflow.yml").write_text(
        _SHELL_STEP_YAML.format(name="review"), encoding="utf-8"
    )
    (review / "p1.md").write_text('echo "ok"\n', encoding="utf-8")

    configs = load_workflows(tmp_path)
    assert len(configs) == 1
    assert configs[0].name == "review"
    assert configs[0].template_dir == str(review.resolve())


def test_load_workflows_folder_workflow_template_dir_relative_to_folder(
    tmp_path,
) -> None:
    """Refs Issue #9064 AC2 — template_dir is relative to the workflow folder."""
    review = tmp_path / "review"
    review.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    yaml_with_shared = """\
name: review
template_dir: ../shared
triggers:
  - label: "review:ready"
    handler: h
handlers:
  h:
    steps:
      - template: p1
        engine: shell
"""
    (review / "workflow.yml").write_text(yaml_with_shared, encoding="utf-8")
    (shared / "p1.md").write_text('echo "ok"\n', encoding="utf-8")

    configs = load_workflows(tmp_path)
    assert configs[0].template_dir == str(shared.resolve())


_MISPLACED_FLAT_YAML = """\
name: old
triggers:
  - label: "old:ready"
    handler: h
handlers:
  h:
    steps:
      - template: p1
        engine: shell
"""


def test_collect_workflows_misplaced_flat_files_and_folder_workflow(tmp_path) -> None:
    """Refs #9240 AC1 — flat YAML is misplaced; folder workflow loads."""
    (tmp_path / "old.yml").write_text(_MISPLACED_FLAT_YAML, encoding="utf-8")
    (tmp_path / "older.yaml").write_text(
        _MISPLACED_FLAT_YAML.replace("name: old", "name: older"),
        encoding="utf-8",
    )
    review = tmp_path / "review"
    review.mkdir()
    (review / "workflow.yml").write_text(
        _SHELL_STEP_YAML.format(name="review"), encoding="utf-8",
    )
    (review / "p1.md").write_text('echo "ok"\n', encoding="utf-8")

    result = collect_workflows(tmp_path)
    assert [wf.name for wf in result.loaded.values()] == ["review"]
    assert len(result.failures) == 2
    codes = {f.error.code for f in result.failures}
    assert codes == {"WORKFLOW_FILE_MISPLACED"}
    hints = " ".join(f.error.hint or "" for f in result.failures)
    assert "old/workflow.yml" in hints
    assert "older/workflow.yml" in hints


def test_load_workflows_raises_on_misplaced_flat_file(tmp_path) -> None:
    """Refs #9240 AC2 — load_workflows fails on misplaced top-level YAML."""
    (tmp_path / "old.yml").write_text(_MISPLACED_FLAT_YAML, encoding="utf-8")
    review = tmp_path / "review"
    review.mkdir()
    (review / "workflow.yml").write_text(
        _SHELL_STEP_YAML.format(name="review"), encoding="utf-8",
    )
    (review / "p1.md").write_text('echo "ok"\n', encoding="utf-8")

    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    assert exc_info.value.code == "WORKFLOW_FILE_MISPLACED"


def test_load_workflows_duplicate_name_across_two_folders_raises(tmp_path) -> None:
    """Refs #9240 AC3 — duplicate name in two folder workflows fails."""
    folder_a = tmp_path / "a"
    folder_b = tmp_path / "b"
    folder_a.mkdir()
    folder_b.mkdir()
    dup_yaml = _SHELL_STEP_YAML.format(name="dup")
    (folder_a / "workflow.yml").write_text(dup_yaml, encoding="utf-8")
    (folder_b / "workflow.yml").write_text(dup_yaml, encoding="utf-8")
    (folder_a / "p1.md").write_text('echo "a"\n', encoding="utf-8")
    (folder_b / "p1.md").write_text('echo "b"\n', encoding="utf-8")

    with pytest.raises(ValidationError) as exc_info:
        load_workflows(tmp_path)
    err = exc_info.value
    assert err.code == "WORKFLOW_NAME_DUPLICATE"
    assert err.hint is not None
    assert "a/workflow.yml" in err.hint
    assert "b/workflow.yml" in err.hint


def test_load_workflows_ignores_folders_without_workflow_and_deeper_folders(
    tmp_path,
) -> None:
    """Refs Issue #9064 AC4 — template-only folders and nested workflow.yml are skipped."""
    folder_a = _write_folder_workflow(tmp_path, "a", _SHELL_STEP_YAML.format(name="a"))
    (folder_a / "p1.md").write_text('echo "a"\n', encoding="utf-8")
    template_only = tmp_path / "empty"
    template_only.mkdir()
    (template_only / "p1.md").write_text("# unused\n", encoding="utf-8")
    deep = tmp_path / "x" / "y"
    deep.mkdir(parents=True)
    (deep / "workflow.yml").write_text(
        _SHELL_STEP_YAML.format(name="deep"), encoding="utf-8"
    )
    (deep / "p1.md").write_text('echo "deep"\n', encoding="utf-8")

    configs = load_workflows(tmp_path)
    assert len(configs) == 1
    assert configs[0].name == "a"


# ---------------------------------------------------------------------------
# redo: a check step sends its range back on a rejected reply (#9995)
# ---------------------------------------------------------------------------


def _redo_yaml(steps: str) -> str:
    return (
        "name: redo-flow\n"
        "triggers:\n"
        "  - label: ready\n"
        "    handler: run\n"
        "handlers:\n"
        "  run:\n"
        "    steps:\n"
        f"{steps}"
    )


_REDO_STEPS = """\
      - id: a
        template: a
        engine: shell
      - id: check
        template: check
        engine: shell
        depends: [a]
        redo: {from: a, max: 2}
      - id: after
        template: after
        engine: shell
        depends: [check]
"""


def _write_redo_workflow(tmp_path: Path, steps: str) -> Path:
    wf_dir = tmp_path / "workflows" / "redo"
    wf_dir.mkdir(parents=True)
    (wf_dir / "workflow.yml").write_text(_redo_yaml(steps), encoding="utf-8")
    for name in ("a", "b", "c1", "c2", "check", "after"):
        (wf_dir / f"{name}.md").write_text("echo done\n", encoding="utf-8")
    return wf_dir


def _run_dag_until_settled(config) -> None:
    """Run the DAG runner until every exec.jsonl line has a done marker."""
    import json
    import threading

    from ghdag.dag.engine import DagEngine
    from ghdag.dag.hooks import DefaultHooks

    engine = DagEngine(config, DefaultHooks())
    changed = threading.Condition()
    check_completions = engine._launcher.check_completions

    def check_and_notify() -> None:
        try:
            check_completions()
        finally:
            with changed:
                changed.notify_all()

    def settled() -> bool:
        text = Path(config.exec_jsonl_path).read_text(encoding="utf-8")
        uuids = [json.loads(line)["uuid"] for line in text.splitlines() if line.strip()]
        done = Path(config.exec_done_dir)
        return (
            all((done / u).exists() for u in uuids)
            and engine._launcher.running_count == 0
        )

    def run() -> None:
        try:
            engine.run()
        finally:
            with changed:
                changed.notify_all()

    engine._launcher.check_completions = check_and_notify
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    with changed:
        changed.wait_for(lambda: not thread.is_alive() or settled())
    engine._shutdown = True
    thread.join()


class TestRedoDeclaration:
    """Refs #9995 — YAML redo: is read, checked and written to the check step's line."""

    def test_yaml_redo_reaches_the_runner_and_reruns_from_the_make_step(self, tmp_path):
        import json

        from ghdag.dag.models import DagConfig
        from ghdag.io.audit import AuditContext
        from ghdag.pipeline.order import TemplateOrderBuilder
        from ghdag.pipeline.task_queue import TaskQueue

        wf_dir = _write_redo_workflow(tmp_path, _REDO_STEPS)
        log = tmp_path / "runs.log"
        rejected_once = tmp_path / "rejected-once"
        (wf_dir / "a.md").write_text(f"echo a >> {log}\necho made\n", encoding="utf-8")
        (wf_dir / "check.md").write_text(
            f"echo check >> {log}\n"
            f"if [ -e {rejected_once} ]; then\n"
            "  echo ok\n"
            "else\n"
            f"  touch {rejected_once}\n"
            "  printf '%s\\n' '```ghdag' 'status: rejected' 'reason: redo it' '```'\n"
            "fi\n",
            encoding="utf-8",
        )
        (wf_dir / "after.md").write_text(f"echo after >> {log}\n", encoding="utf-8")

        [workflow] = load_workflows(tmp_path / "workflows")
        jobs = tmp_path / "jobs"
        (jobs / "done").mkdir(parents=True)
        exec_jsonl = jobs / "exec.jsonl"
        queue = TaskQueue(
            state_dir=tmp_path / "state",
            exec_jsonl_path=exec_jsonl,
            order_builder=TemplateOrderBuilder(workflow.template_dir),
            queue_dir=str(jobs),
        )
        lines = queue.enqueue(
            workflow.handlers["run"].steps, {}, audit_context=AuditContext(source="test")
        )
        records = [json.loads(line) for line in lines]
        a_uuid, check_uuid, after_uuid = (r["uuid"] for r in records)

        assert records[1]["annotations"]["redo"] == {
            "max": 2,
            "range": [a_uuid, check_uuid],
        }
        assert "redo" not in records[0]["annotations"]
        assert "redo" not in records[2]["annotations"]

        config = DagConfig(
            exec_jsonl_path=str(exec_jsonl),
            exec_done_dir=str(jobs / "done"),
            poll_interval=0.01,
            launch_stagger=0.0,
            lock_file=str(tmp_path / "lock"),
            cwd=str(tmp_path),
        )
        _run_dag_until_settled(config)

        runs = log.read_text(encoding="utf-8").split()
        assert runs == ["a", "check", "a", "check", "after"]
        for uuid in (a_uuid, check_uuid, after_uuid):
            assert (jobs / "done" / uuid).read_text().strip() == "0"

    @pytest.mark.parametrize(
        "redo",
        [
            pytest.param("{from: a, max: 0}", id="max-zero"),
            pytest.param("{from: a, max: -1}", id="max-negative"),
            pytest.param("{from: a, max: 1.5}", id="max-float"),
            pytest.param("{from: a, max: '2'}", id="max-string"),
            pytest.param("{from: a, max: true}", id="max-bool"),
            pytest.param("{from: a}", id="max-missing"),
            pytest.param("{max: 2}", id="from-missing"),
            pytest.param("{from: '', max: 2}", id="from-empty"),
            pytest.param("[a, 2]", id="not-a-mapping"),
        ],
    )
    def test_malformed_redo_fails_to_load(self, tmp_path, redo):
        steps = _REDO_STEPS.replace("redo: {from: a, max: 2}", f"redo: {redo}")
        _write_redo_workflow(tmp_path, steps)
        with pytest.raises(ValidationError) as exc:
            load_workflows(tmp_path / "workflows")
        assert exc.value.code == "STEP_REDO_INVALID"

    def test_redo_from_outside_the_ancestors_fails_to_load(self, tmp_path):
        steps = _REDO_STEPS.replace(
            "redo: {from: a, max: 2}", "redo: {from: after, max: 2}"
        )
        _write_redo_workflow(tmp_path, steps)
        with pytest.raises(ValidationError) as exc:
            load_workflows(tmp_path / "workflows")
        assert exc.value.code == "STEP_REDO_INVALID"

    @pytest.mark.parametrize(
        ("steps", "declared"),
        [
            pytest.param(
                """\
      - id: a
        template: a
        engine: shell
      - id: c1
        template: c1
        engine: shell
        depends: [a]
        redo: {from: a, max: 1}
      - id: b
        template: b
        engine: shell
        depends: [c1]
      - id: c2
        template: c2
        engine: shell
        depends: [b]
        redo: {from: a, max: 3}
""",
                [("c1", "a", 1), ("c2", "a", 3)],
                id="nested-ranges",
            ),
            pytest.param(
                """\
      - id: a
        template: a
        engine: shell
      - id: b
        template: b
        engine: shell
        depends: [a]
      - id: check
        template: check
        engine: shell
        depends: [b]
        redo: {from: a, max: 2}
      - id: after
        template: after
        engine: shell
        depends: [b, check]
""",
                [("check", "a", 2)],
                id="later-step-depends-on-range-and-check",
            ),
        ],
    )
    def test_allowed_range_shapes_load(self, tmp_path, steps, declared):
        _write_redo_workflow(tmp_path, steps)
        [workflow] = load_workflows(tmp_path / "workflows")
        checks = [
            (s.id, s.redo.from_step, s.redo.max)
            for s in workflow.handlers["run"].steps
            if s.redo is not None
        ]
        assert checks == declared
