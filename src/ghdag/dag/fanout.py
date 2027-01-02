"""Fan-out specification parsing and child task record building."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from ghdag.core.capabilities import PERMISSIONS
from ghdag.core.engine_spec import ENGINE_SPECS, InputMode
from ghdag.core.exceptions import ConfigError
from ghdag.core.reply_block import find_reply_block, parse_reply_block
from ghdag.core.vocabulary import FANOUT_SEPARATOR

_CHILD_ID_RE = re.compile(r"[A-Za-z0-9_-]+")

_FANOUT_CHILDREN_HINT = "children must be a list of {id, command} mappings"


class FanoutError(ConfigError):
    """Raised when a fan-out spec contains invalid entries."""

    code = "FANOUT_INVALID"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            hint=hint if hint is not None else _FANOUT_CHILDREN_HINT,
        )


@dataclass(frozen=True)
class FanOutItem:
    id: str
    prompt: str | None = None
    command: str | None = None
    engine: str | None = None
    model: str | None = None
    depends: tuple[str, ...] = ()
    permission: str | None = None


@dataclass
class FanOutSpec:
    children: list[FanOutItem]


def _validate_child_id(child_id: str, index: int) -> None:
    if _CHILD_ID_RE.fullmatch(child_id) is None:
        raise FanoutError(
            f"child #{index}: id {child_id!r} must contain only ASCII letters, "
            "digits, '_' and '-'",
            hint="use an id such as step_1 or lint-a; allowed characters: A-Z a-z 0-9 _ -",
        )
    if FANOUT_SEPARATOR in child_id:
        raise FanoutError(
            f"child #{index}: id {child_id!r} contains reserved separator "
            f"{FANOUT_SEPARATOR!r}",
            hint=f"remove {FANOUT_SEPARATOR!r} from the id, e.g. use step_1 or lint-a",
        )


def _parse_depends_list(raw: object, index: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise FanoutError(f"child #{index}: depends must be a list of sibling ids")
    dep_ids: list[str] = []
    for j, dep in enumerate(raw):
        if not isinstance(dep, str) or not dep:
            raise FanoutError(
                f"child #{index}: depends[{j}] must be a non-empty string"
            )
        dep_ids.append(dep)
    return tuple(dep_ids)


def _parse_flat_child(c: dict[str, Any], index: int) -> FanOutItem:
    if "id" not in c or not isinstance(c["id"], str):
        raise FanoutError(f"child #{index}: 'id' must be a string")
    child_id = c["id"]
    _validate_child_id(child_id, index)

    has_prompt = "prompt" in c and c["prompt"] is not None
    has_command = "command" in c and c["command"] is not None
    prompt = c.get("prompt")
    command = c.get("command")

    if has_prompt and has_command:
        raise FanoutError(
            f"child #{index}: prompt and command are mutually exclusive",
            hint="provide either prompt (LLM child) or command (shell argv), not both",
        )
    if not has_prompt and not has_command:
        raise FanoutError(
            f"child #{index}: missing prompt and command",
            hint="add prompt: <order body> or command: <shell argv>",
        )

    depends = _parse_depends_list(c.get("depends"), index)
    engine = c.get("engine")
    model = c.get("model")
    permission = c.get("permission")

    if has_command:
        if engine is not None:
            raise FanoutError(
                f"child #{index}: engine is not allowed on command children",
                hint="remove engine; command children use raw shell argv",
            )
        if model is not None:
            raise FanoutError(
                f"child #{index}: model is not allowed on command children",
                hint="remove model",
            )
        if permission is not None:
            raise FanoutError(
                f"child #{index}: permission is not allowed on command children",
                hint="remove permission",
            )
        if not isinstance(command, str):
            raise FanoutError(f"child #{index}: 'command' must be a string")
        return FanOutItem(id=child_id, command=command, depends=depends)

    if not isinstance(prompt, str):
        raise FanoutError(f"child #{index}: 'prompt' must be a string")

    if engine is not None:
        if not isinstance(engine, str) or engine not in ENGINE_SPECS:
            available = ", ".join(sorted(ENGINE_SPECS))
            raise FanoutError(
                f"child #{index}: unknown engine {engine!r}",
                hint=f"available engines: {available}",
            )
        if ENGINE_SPECS[engine].input_mode is InputMode.ARGV:
            raise FanoutError(
                f"child #{index}: {engine} is not allowed for prompt children",
                hint="use command: for shell argv or pick an LLM engine",
            )

    if permission is not None:
        if not isinstance(permission, str) or permission not in PERMISSIONS:
            available = ", ".join(sorted(PERMISSIONS))
            raise FanoutError(
                f"child #{index}: unknown permission {permission!r}",
                hint=f"available presets: {available}",
            )

    if model is not None and not isinstance(model, str):
        raise FanoutError(f"child #{index}: 'model' must be a string")

    return FanOutItem(
        id=child_id,
        prompt=prompt,
        engine=engine if isinstance(engine, str) else None,
        model=model if isinstance(model, str) else None,
        depends=depends,
        permission=permission if isinstance(permission, str) else None,
    )


def _validate_depends_graph(children: list[FanOutItem]) -> None:
    ids = {c.id for c in children}
    for i, child in enumerate(children):
        for dep in child.depends:
            if dep == child.id:
                raise FanoutError(
                    f"child #{i}: depends must not include its own id",
                    hint=f"remove self-reference {dep!r} from depends",
                )
            if dep not in ids:
                raise FanoutError(
                    f"child #{i}: unknown depends id {dep!r}",
                    hint=f"depends must reference sibling ids; {dep!r} is not in children",
                )

    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {c.id: c for c in children}

    def visit(node_id: str) -> None:
        if node_id in visiting:
            raise FanoutError(
                "cyclic depends between fan-out children",
                hint="depends must form a DAG over sibling ids",
            )
        if node_id in visited:
            return
        visiting.add(node_id)
        for dep in by_id[node_id].depends:
            visit(dep)
        visiting.remove(node_id)
        visited.add(node_id)

    for child in children:
        visit(child.id)


def _parse_children_list(children_data: list[Any]) -> list[FanOutItem]:
    if not children_data:
        return []
    children: list[FanOutItem] = []
    ids: list[str] = []
    for i, c in enumerate(children_data):
        if not isinstance(c, dict):
            raise FanoutError(f"child #{i}: entry must be a mapping")
        item = _parse_flat_child(c, i)
        ids.append(item.id)
        children.append(item)
    if len(ids) != len(set(ids)):
        raise FanoutError(f"Duplicate child ids in fanout spec: {ids}")
    _validate_depends_graph(children)
    return children


def _fanout_from_reply_block(content: str) -> FanOutSpec | None:
    block = parse_reply_block(content)
    if block is None or block.status != "ok":
        return None
    if not block.children:
        return None
    raw_children = list(block.children)
    children = _parse_children_list(raw_children)
    if not children:
        return None
    return FanOutSpec(children=children)


def parse_fanout_spec(result_path: str | None) -> FanOutSpec | None:
    """Detect fan-out children from a reply block in the result body."""
    if result_path is None:
        return None

    try:
        with open(result_path, encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return None

    if find_reply_block(content) is None:
        return None

    return _fanout_from_reply_block(content)


def build_child_jsonl_record(
    child_uuid: str, command: str, depends: list[str]
) -> str:
    """Build a minimal exec.jsonl line for a reply-block command fan-out child."""
    return json.dumps({"uuid": child_uuid, "command": command, "depends": depends})


def build_child_record_json(record: dict[str, object]) -> str:
    """Serialize a full exec.jsonl record for a fan-out child."""
    return json.dumps(record)
