"""The bundled ghdag-mcp skill, the MCP tool list and the server instructions agree."""

from __future__ import annotations

import fnmatch
import re
import tomllib
from pathlib import Path

import ghdag.cli.commands.mcp as mcp_cmd
from ghdag.cli.commands.mcp import SKILL_NAME, server_instructions, skill_path
from ghdag.cli.main import main
from ghdag.operations import mcp_operations

ROOT = Path(__file__).resolve().parents[2]


def _skill_text() -> str:
    return skill_path().read_text(encoding="utf-8")


def _front_matter(text: str) -> dict[str, str]:
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, "SKILL.md needs YAML front matter"
    out: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


def _tools_not_used_section(text: str) -> str:
    match = re.search(r"^## Tools not used\n(.*)\Z", text, re.DOTALL | re.MULTILINE)
    assert match, "SKILL.md needs a 'Tools not used' section"
    return match.group(1)


def test_skill_front_matter() -> None:
    assert skill_path().is_file()
    meta = _front_matter(_skill_text())
    assert meta.get("name") == SKILL_NAME
    assert meta.get("description")


def test_skill_tools_match_mcp_operations() -> None:
    text = _skill_text()
    tools = {op.mcp_tool for op in mcp_operations()}
    named = set(re.findall(r"ghdag_\w+", text))
    assert named <= tools, f"unknown tools in skill: {named - tools}"
    unused = _tools_not_used_section(text)
    body = text[: text.index("## Tools not used")]
    for tool in tools:
        assert tool in body or tool in unused, f"{tool} is neither used nor listed"


def test_server_instructions_point_to_skill() -> None:
    text = server_instructions()
    assert 3 <= len(text.splitlines()) <= 5
    assert SKILL_NAME in text
    assert str(skill_path()) in text


def test_cmd_mcp_passes_instructions(tmp_path, monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _FakeServer:
        def __init__(self, registry, **kwargs) -> None:
            captured.update(kwargs)

        def serve(self, *_args) -> None:
            return None

    monkeypatch.setattr(mcp_cmd, "McpServer", _FakeServer)
    monkeypatch.chdir(tmp_path)
    main(["mcp", "--repo-root", str(tmp_path)])
    assert captured["instructions"] == server_instructions()


def test_package_data_covers_skill() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = data["tool"]["setuptools"]["package-data"]["ghdag.mcp"]
    rel = f"skills/{SKILL_NAME}/SKILL.md"
    assert any(fnmatch.fnmatch(rel, p) for p in patterns)


def test_skill_is_ascii() -> None:
    _skill_text().encode("ascii")
