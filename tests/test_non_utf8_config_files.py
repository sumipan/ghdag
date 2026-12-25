"""Loaders report non-UTF-8 files as ``error[<code>]`` with a hint, not a traceback."""

import logging

import pytest

from ghdag.cli.main import main
from ghdag.config.language import load_language_pack
from ghdag.config.project import load_project_config
from ghdag.core.exceptions import ConfigError, GhdagError
from ghdag.dag._nodes import load_nodes
from ghdag.llm._config import ConfigLoadError, load_engine_models
from ghdag.vcs.factory import _load_config
from ghdag.workflow.loader import (
    ValidationError,
    collect_workflows,
    load_workflow_file,
)

BAD = b"key: \xff\xfe\n"


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _bad_file(tmp_path, *parts):
    path = tmp_path.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(BAD)
    return path


def _check(exc, path, code):
    assert exc.code == code
    assert str(path) in exc.message
    assert isinstance(exc.hint, str) and exc.hint
    assert isinstance(exc.__cause__, UnicodeDecodeError)


def test_models_file(tmp_path):
    f = _bad_file(tmp_path, "models.yml")
    with pytest.raises(ConfigLoadError) as ei:
        load_engine_models(config_path=f)
    _check(ei.value, f, "LLM_MODELS_CONFIG_INVALID")


def test_vcs_file(tmp_path):
    f = _bad_file(tmp_path, "vcs.yml")
    with pytest.raises(ConfigError) as ei:
        _load_config(str(f))
    _check(ei.value, f, "VCS_CONFIG_INVALID")


def test_project_config(tmp_path):
    f = _bad_file(tmp_path, ".ghdag", "config.yml")
    with pytest.raises(ConfigError) as ei:
        load_project_config(tmp_path)
    _check(ei.value, f, "PROJECT_CONFIG_INVALID")


def test_workflow_file(tmp_path):
    f = _bad_file(tmp_path, "wf", "workflow.yml")
    with pytest.raises(ValidationError) as ei:
        load_workflow_file(f)
    _check(ei.value, f, "WORKFLOW_YAML_PARSE")


def test_nodes_file(tmp_path):
    f = _bad_file(tmp_path, "nodes.yml")
    with pytest.raises(GhdagError) as ei:
        load_nodes(f)
    _check(ei.value, f, "NODES_FILE_INVALID")


def test_language_pack(tmp_path):
    f = _bad_file(tmp_path, "lang.yml")
    with pytest.raises(GhdagError) as ei:
        load_language_pack(f)
    _check(ei.value, f, "LANGUAGE_PACK_UNREADABLE")


def test_collect_workflows(tmp_path):
    _bad_file(tmp_path, "wf", "workflow.yml")
    result = collect_workflows(tmp_path)
    assert len(result.failures) == 1
    failure = result.failures[0]
    assert failure.workflow_name is None
    assert failure.error.code == "WORKFLOW_YAML_PARSE"


def test_validate_command(tmp_path, capsys):
    _bad_file(tmp_path, "wf", "workflow.yml")
    with pytest.raises(SystemExit) as ei:
        main(["validate", str(tmp_path)])
    assert ei.value.code == 3
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "error[WORKFLOW_YAML_PARSE]" in out
    assert "wf/workflow.yml" in out
    assert "Traceback" not in out
