"""Bundled schema property names must match the loader key constants."""

import pytest

from ghdag.config.project import PROJECT_CONFIG_KEYS
from ghdag.core.models.workflow import (
    HANDLER_KEYS,
    NONTERMINAL_CLOSED_KEYS,
    ON_TRIGGER_KEYS,
    STEP_KEYS,
    TRIGGER_KEYS,
    WORKFLOW_KEYS,
)
from ghdag.config.language import (
    LANGUAGE_PACK_KEYS,
    STATE_IDS,
    UI_KEYS,
    _QUESTION_SUFFIXES_KEYS,
)
from ghdag.core.reply_block import _ALLOWED_KEYS
from ghdag.dag._nodes import NODE_KEYS, NODES_FILE_KEYS
from ghdag.llm._config import MODELS_FILE_KEYS
from ghdag.quota import QUOTA_STATE_KEYS
from ghdag.schemas import load_schema
from ghdag.vcs.factory import VCS_CONFIG_KEYS, VCS_SINK_KEYS

_PAIRS = [
    ("workflow-config", (), WORKFLOW_KEYS),
    ("workflow-config", ("$defs", "trigger"), TRIGGER_KEYS),
    ("workflow-config", ("$defs", "handler"), HANDLER_KEYS),
    ("workflow-config", ("$defs", "on_trigger"), ON_TRIGGER_KEYS),
    ("workflow-config", ("$defs", "step"), STEP_KEYS),
    ("workflow-config", ("$defs", "nonterminal_closed"), NONTERMINAL_CLOSED_KEYS),
    ("reply-block", (), _ALLOWED_KEYS),
    ("project-config", (), PROJECT_CONFIG_KEYS),
    ("models-file", (), MODELS_FILE_KEYS),
    ("vcs-config", (), VCS_CONFIG_KEYS),
    ("vcs-config", ("$defs", "sink"), VCS_SINK_KEYS),
    ("nodes-file", (), NODES_FILE_KEYS),
    ("nodes-file", ("$defs", "node"), NODE_KEYS),
    ("language-pack", (), LANGUAGE_PACK_KEYS),
    ("language-pack", ("properties", "state_labels"), STATE_IDS),
    ("language-pack", ("properties", "ui"), UI_KEYS),
    ("language-pack", ("properties", "question_suffixes"), _QUESTION_SUFFIXES_KEYS),
    ("quota-gate", (), QUOTA_STATE_KEYS),
]


def _id(schema: str, path: tuple[str, ...]) -> str:
    return ":".join([schema, ".".join(path) or "<top>"])


@pytest.mark.parametrize(
    ("schema_name", "path", "constant"),
    _PAIRS,
    ids=[_id(s, p) for s, p, _ in _PAIRS],
)
def test_schema_properties_match_constant(schema_name, path, constant):
    node = load_schema(schema_name)
    for part in path:
        node = node[part]
    schema_keys = set(node["properties"])
    const_keys = set(constant)
    missing = sorted(const_keys - schema_keys)
    extra = sorted(schema_keys - const_keys)
    assert not missing and not extra, (
        f"schema {schema_name!r} at path {list(path)!r}: "
        f"missing from schema: {missing}; extra in schema: {extra}"
    )
