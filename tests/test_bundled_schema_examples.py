"""Bundled schema examples validate and load through the real loaders."""

import argparse
import json

import jsonschema
import pytest
import yaml

from ghdag.cli.commands.schema_show import cmd_schema_list, cmd_schema_show
from ghdag.config.language import load_language_pack
from ghdag.dag._nodes import load_nodes
from ghdag.llm._config import load_engine_models
from ghdag.quota import QuotaGate
from ghdag.schemas import SCHEMA_NAMES, load_schema
from ghdag.vcs.factory import get_sink
from ghdag.vcs.sink import GitSink

NEW_NAMES = (
    "models-file",
    "vcs-config",
    "nodes-file",
    "language-pack",
    "quota-gate",
    "audit-record",
)


@pytest.mark.parametrize("name", NEW_NAMES)
def test_schema_is_valid_and_examples_validate(name):
    schema = load_schema(name)
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["examples"]
    validator = jsonschema.Draft202012Validator(schema)
    for example in schema["examples"]:
        validator.validate(example)


def test_models_file_examples_load(tmp_path):
    for example in load_schema("models-file")["examples"]:
        path = tmp_path / "models.yml"
        path.write_text(yaml.safe_dump(example), encoding="utf-8")
        assert load_engine_models(path) == example["engines"]


def test_vcs_config_examples_load(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ghdag").mkdir()
    for example in load_schema("vcs-config")["examples"]:
        (tmp_path / ".ghdag" / "vcs.yml").write_text(yaml.safe_dump(example), encoding="utf-8")
        for sink_name in example["sinks"]:
            assert isinstance(get_sink(sink_name), GitSink)


def test_nodes_file_examples_load(tmp_path):
    for example in load_schema("nodes-file")["examples"]:
        path = tmp_path / "nodes.yml"
        path.write_text(yaml.safe_dump(example), encoding="utf-8")
        assert len(load_nodes(path)) == len(example["nodes"])


def test_language_pack_examples_load(tmp_path):
    for example in load_schema("language-pack")["examples"]:
        path = tmp_path / "language.yml"
        path.write_text(yaml.safe_dump(example), encoding="utf-8")
        assert load_language_pack(path) is not None


def test_quota_gate_examples_load(tmp_path):
    for example in load_schema("quota-gate")["examples"]:
        path = tmp_path / "quota-gate.json"
        path.write_text(json.dumps(example), encoding="utf-8")
        QuotaGate(path).snapshot()


def test_schema_list_prints_thirteen_names(capsys):
    cmd_schema_list(argparse.Namespace(output_json=False))
    out = capsys.readouterr().out
    assert len(SCHEMA_NAMES) == 13
    for name in SCHEMA_NAMES:
        assert name in out


@pytest.mark.parametrize("name", NEW_NAMES)
def test_schema_show_prints_json(name, capsys):
    cmd_schema_show(argparse.Namespace(name=name))
    assert json.loads(capsys.readouterr().out)["title"]
