"""Conventions: bundled JSON schemas stay aligned with Python sources."""

from __future__ import annotations

import json
from dataclasses import fields
from importlib import resources
from pathlib import Path

import pytest

from ghdag.core import vocabulary as vocab
from ghdag.core.capabilities import PERMISSIONS
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.models.metrics import FailureClass
from ghdag.core.models.workflow import (
    HANDLER_KEYS,
    NONTERMINAL_CLOSED_KEYS,
    ON_TRIGGER_KEYS,
    STEP_KEYS,
    TRIGGER_KEYS,
    WORKFLOW_KEYS,
    StepConfig,
)
from ghdag.dag.fanout import FanOutItem
from ghdag.io.audit import AuditContext
from ghdag.pipeline.order import InlineOrderBuilder
from ghdag.pipeline.task_queue import TaskQueue
from ghdag.schemas import SCHEMA_NAMES, load_schema
from ghdag.status import StepStatus

_ISSUE_STEP_STATUSES = frozenset(
    {
        "success",
        "failed",
        "pending",
        "running",
        "skipped",
        "cancelled",
        "dep_failed",
    }
)


def _done_marker_enum_values() -> set[str]:
    values: set[str] = set()
    for name, value in vars(vocab).items():
        if not name.startswith("DONE_") or name == "DONE_PIPELINE_FAILED_PREFIX":
            continue
        if isinstance(value, str):
            values.add(value)
    return values


def _done_enum_from_schema(schema: dict) -> set[str]:
    for branch in schema["oneOf"]:
        if branch.get("type") == "string" and "enum" in branch:
            return set(branch["enum"])
    raise AssertionError("done-marker schema missing string enum branch")


def test_engine_enums_match_engine_specs() -> None:
    """Refs sumipan/ghdag#8298 AC11."""
    expected = sorted(ENGINE_SPECS)
    exec_schema = load_schema("exec-record")
    reply_schema = load_schema("reply-block")
    exec_enum = exec_schema["properties"]["engine"]["enum"]
    reply_enum = reply_schema["properties"]["children"]["items"]["properties"][
        "engine"
    ]["enum"]
    assert exec_enum == expected
    assert reply_enum == expected


def test_step_route_engine_enum_matches_engine_specs() -> None:
    """Refs sumipan/ghdag#8361 AC15."""
    schema = load_schema("workflow-config")
    route_engine = schema["$defs"]["step"]["properties"]["route"]["items"]["properties"][
        "engine"
    ]["enum"]
    assert route_engine == sorted(ENGINE_SPECS)


def test_route_exec_record_annotations_in_schema(tmp_path: Path) -> None:
    """Refs sumipan/ghdag#8361 AC16."""
    schema = load_schema("exec-record")
    annotation_keys = set(schema["properties"]["annotations"]["properties"])
    exec_jsonl = tmp_path / "exec.jsonl"
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    api = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )
    steps = [
        StepConfig(
            id="search",
            template="search",
            permission="web_research",
            engine="agy",
            model="gemini-4-hydrogen-medium",
            route=[
                ("agy", "gemini-4-hydrogen-medium"),
                ("cursor", "gemini-3.8-flash-high"),
            ],
        ),
    ]
    record = json.loads(api.enqueue(steps, {}, audit_context=AuditContext(source="test"))[0])
    assert set(record["annotations"]) <= annotation_keys


def test_workflow_config_key_sets_match_loader() -> None:
    schema = load_schema("workflow-config")
    assert set(schema["properties"]) == set(WORKFLOW_KEYS)
    assert set(schema["$defs"]["trigger"]["properties"]) == set(TRIGGER_KEYS)
    assert set(schema["$defs"]["handler"]["properties"]) == set(HANDLER_KEYS)
    assert set(schema["$defs"]["on_trigger"]["properties"]) == set(ON_TRIGGER_KEYS)
    assert set(schema["$defs"]["step"]["properties"]) == set(STEP_KEYS)
    assert set(schema["$defs"]["nonterminal_closed"]["properties"]) == set(NONTERMINAL_CLOSED_KEYS)

    step_engine = schema["$defs"]["step"]["properties"]["engine"]["enum"]
    assert step_engine == sorted(ENGINE_SPECS)

    step_permission = schema["$defs"]["step"]["properties"]["permission"]["enum"]
    assert step_permission == sorted(PERMISSIONS)


def test_permission_registry_matches_workflow_and_mcp_schema(tmp_path: Path) -> None:
    """Issue sumipan/nexus#6501 — workflow step and MCP enum track PERMISSIONS keys."""
    from ghdag.mcp.tools import McpRuntime, McpToolRegistry
    from ghdag.pipeline.order import InlineOrderBuilder
    from ghdag.pipeline.task_queue import TaskQueue

    jobs = tmp_path / "jobs"
    jobs.mkdir()
    exec_jsonl = jobs / "exec.jsonl"
    exec_jsonl.touch()
    task_queue = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(jobs),
    )
    runtime = McpRuntime(
        task_queue=task_queue,
        queue_dir=str(jobs),
        done_dir=jobs / "done",
        running_dir=jobs / "running",
        repo_root=tmp_path,
    )
    enqueue = next(
        t for t in McpToolRegistry(runtime).list_tools() if t["name"] == "ghdag_enqueue"
    )
    step_enum = enqueue["inputSchema"]["properties"]["steps"]["items"]["properties"][
        "permission"
    ]["enum"]

    workflow_schema = load_schema("workflow-config")
    workflow_enum = workflow_schema["$defs"]["step"]["properties"]["permission"]["enum"]
    assert workflow_enum == sorted(PERMISSIONS)
    assert step_enum == sorted(PERMISSIONS)


def test_reply_block_status_enum_matches_vocabulary() -> None:
    schema = load_schema("reply-block")
    assert schema["properties"]["status"]["enum"] == list(vocab.REPLY_STATUS_VALUES)


def test_reply_block_children_keys_match_fanout_item() -> None:
    schema = load_schema("reply-block")
    item_props = schema["properties"]["children"]["items"]["properties"]
    assert set(item_props) == {f.name for f in fields(FanOutItem)}


def test_reply_block_problems_schema_matches_parser() -> None:
    """Issue #8165 — schema items enforce non-blank strings."""
    from ghdag.core.reply_block import ReplyBlock

    schema = load_schema("reply-block")
    assert "problems" in schema["properties"]
    item = schema["properties"]["problems"]["items"]
    assert item["type"] == "string"
    assert item.get("minLength") == 1
    assert item.get("pattern")
    assert "problems" in {f.name for f in fields(ReplyBlock)}


def test_reply_block_properties_match_allowed_keys() -> None:
    """Issue #8165 — schema properties and parser allowed keys must not drift."""
    from ghdag.core.reply_block import _ALLOWED_KEYS

    assert set(load_schema("reply-block")["properties"]) == set(_ALLOWED_KEYS)


def test_done_marker_enum_matches_vocabulary() -> None:
    schema = load_schema("done-marker")
    assert _done_enum_from_schema(schema) == _done_marker_enum_values()


def test_issue_status_step_fields_match_dataclass() -> None:
    schema = load_schema("issue-status")
    step_props = set(schema["$defs"]["step"]["properties"])
    assert step_props == {f.name for f in fields(StepStatus)}

    status_enum = set(schema["$defs"]["step"]["properties"]["status"]["enum"])
    assert status_enum == _ISSUE_STEP_STATUSES

    failure_enum = {v for v in schema["$defs"]["step"]["properties"]["failure_class"]["enum"] if v is not None}
    assert failure_enum == {member.value for member in FailureClass}


def test_exec_record_keys_subset_of_schema(tmp_path: Path) -> None:
    schema = load_schema("exec-record")
    schema_keys = set(schema["properties"])
    annotation_keys = set(schema["properties"]["annotations"]["properties"])

    exec_jsonl = tmp_path / "exec.jsonl"
    queue_dir = tmp_path / "queue"
    queue_dir.mkdir()
    api = TaskQueue(
        state_dir=tmp_path / "state",
        exec_jsonl_path=exec_jsonl,
        order_builder=InlineOrderBuilder(),
        queue_dir=str(queue_dir),
    )
    steps = [
        StepConfig(template="echo", engine="shell", id="prep"),
        StepConfig(
            template="order",
            model="claude-sonnet-4-6",
            engine="claude",
            id="llm",
            depends=["prep"],
        ),
    ]
    lines = api.enqueue(steps, {}, audit_context=AuditContext(source="test"))
    records = [json.loads(line) for line in lines]
    assert len(records) == 2
    for record in records:
        assert set(record) <= schema_keys
        assert set(record.get("annotations", {})) <= annotation_keys


def test_schema_names_match_package_files() -> None:
    pkg = resources.files("ghdag.schemas")
    stems = {p.name[: -len(".schema.json")] for p in pkg.iterdir() if p.name.endswith(".schema.json")}
    assert set(SCHEMA_NAMES) == stems


@pytest.mark.parametrize("name", list(SCHEMA_NAMES))
def test_schema_properties_have_descriptions(name: str) -> None:
    schema = load_schema(name)
    missing: list[str] = []

    def visit(node: object, path: str = "$") -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                for property_name, property_schema in properties.items():
                    if not isinstance(property_schema, dict) or not property_schema.get("description"):
                        missing.append(f"{path}.properties.{property_name}")
            for key, value in node.items():
                visit(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                visit(value, f"{path}[{index}]")

    visit(schema)
    assert not missing, f"{name}: properties without descriptions: {missing}"


@pytest.mark.parametrize("name", list(SCHEMA_NAMES))
def test_schema_examples_validate(name: str) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = load_schema(name)
    examples = schema.get("examples")
    assert examples, f"{name}: examples must not be empty"
    validator = jsonschema.Draft202012Validator(schema)
    for example in examples:
        validator.validate(example)
