"""ghdag.tool.cli — CLI handlers for tool subcommands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ghdag.core.exceptions import GhdagError
from ghdag.tool.registry import ToolRegistry
from ghdag.tool.schema import ToolDef


def _tool_to_dict(tool: ToolDef) -> dict:
    return {
        "name": tool.name,
        "engine": tool.engine,
        "model": tool.model,
        "fallback": [
            {"engine": fb.engine, "model": fb.model}
            for fb in tool.fallback
        ],
    }


def cmd_tools_list(args: argparse.Namespace) -> None:
    path = Path(args.path)
    try:
        tools = ToolRegistry.discover(path)
    except FileNotFoundError:
        raise GhdagError(
            f"tools directory does not exist: {path}",
            code="TOOLS_DIR_NOT_FOUND",
            hint="pass an existing tools directory with --path",
        ) from None

    if args.output_json:
        payload = {
            "tools": [
                _tool_to_dict(t)
                for t in sorted(tools.values(), key=lambda t: t.name)
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for name in sorted(tools.keys()):
            tool = tools[name]
            print(f"{tool.name}: {tool.engine}/{tool.model}")
