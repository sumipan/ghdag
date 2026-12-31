"""Every document the workflow-config schema refuses is refused by the loader."""

from __future__ import annotations

import copy

import jsonschema
import yaml

from ghdag.schemas import load_schema
from ghdag.workflow import load_workflow_file
from ghdag.workflow.loader import ValidationError

REPLACEMENTS = [None, True, 7, -1, "x", [], {}, [7]]

FULL = {
    "name": "full",
    "template_dir": ".",
    "label_namespace": "ns",
    "reset_label": "reset",
    "polling_interval": 5,
    "transitions": {"go": ["done"]},
    "nonterminal_closed": {"action": "trigger", "terminal_labels": ["done"], "trigger": "go"},
    "triggers": [{"label": "go", "handler": "impl"}, {"label": "reset", "handler": "rst"}],
    "handlers": {
        "rst": {"type": "reset", "on_trigger": {"issue_context": True}, "context_hook": "true"},
        "impl": {
            "steps": [
                {"id": "a", "template": "t", "model": "m"},
                {
                    "id": "b", "template": "t", "engine": "claude", "model": "m",
                    "depends": ["a"], "resume_from": "a", "resume_required": True,
                    "permission": "text_only", "render": "frozen",
                    "env_passthrough": ["HOME"], "node_label": "gpu", "node_group": "g",
                    "redo": {"from": "a", "max": 2},
                },
                {
                    "id": "c", "template": "t",
                    "route": [{"engine": "claude", "model": "m"}, {"engine": "shell"}],
                },
                {"id": "d", "template": "t", "model": "m", "resume_from_task": "task-1"},
            ],
        },
    },
}


def _paths(node, prefix=()):
    yield prefix
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _paths(v, prefix + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _paths(v, prefix + (i,))


def _get(doc, path):
    for p in path:
        doc = doc[p]
    return doc


def _mutations(base):
    for path in _paths(base):
        if not path:
            continue
        for value in REPLACEMENTS:
            doc = copy.deepcopy(base)
            _get(doc, path[:-1])[path[-1]] = value
            yield f"{path} = {value!r}", doc
        if isinstance(path[-1], str):
            doc = copy.deepcopy(base)
            del _get(doc, path[:-1])[path[-1]]
            yield f"{path} deleted", doc


def test_loader_refuses_what_schema_refuses(tmp_path):
    schema = load_schema("workflow-config")
    validator = jsonschema.Draft202012Validator(schema)
    bases = [copy.deepcopy(e) for e in schema["examples"]] + [copy.deepcopy(FULL)]
    problems: list[str] = []
    counter = 0

    def write(doc):
        nonlocal counter
        counter += 1
        folder = tmp_path / str(counter)
        folder.mkdir()
        for name in {"t", "impl", "prep"}:
            (folder / f"{name}.md").write_text("hello", encoding="utf-8")
        path = folder / "workflow.yml"
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return path

    for n, base in enumerate(bases):
        assert not list(validator.iter_errors(base)), f"base {n} not schema-valid"
        load_workflow_file(write(base))
        for label, doc in _mutations(base):
            schema_ok = validator.is_valid(doc)
            try:
                load_workflow_file(write(doc))
            except ValidationError:
                continue
            except Exception as exc:  # noqa: BLE001
                problems.append(f"base {n}: {label}: {type(exc).__name__}: {exc}")
                continue
            if not schema_ok:
                problems.append(f"base {n}: {label}: schema refuses, loader accepts")
    assert not problems, "\n".join(problems)
