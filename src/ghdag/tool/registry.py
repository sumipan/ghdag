"""ghdag.tool.registry — Tool discovery and registry."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from ghdag.core.exceptions import InputFileNotFoundError
from ghdag.tool.exceptions import ToolRegistryError
from ghdag.tool.schema import ToolDef

_FILENAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*\.py$")
_SKIP_FILES = frozenset({"__init__.py"})


class ToolRegistry:
    @staticmethod
    def discover(path: Path) -> dict[str, ToolDef]:
        """Walk the given directory and collect ToolDef instances from .py files.

        By convention, each .py file exports a ToolDef instance via a module-level
        `tool` variable. Modules are imported dynamically with importlib.util and
        the `tool` variable is read.

        Raises:
            InputFileNotFoundError: If path does not exist (a FileNotFoundError).
            ToolRegistryError: On a non-directory path, a file naming violation,
                an import failure or duplicate Tool names.
        """
        if not path.exists():
            raise InputFileNotFoundError(
                f"Directory not found: {path}",
                hint="Check the path exists and is a directory",
            )
        if not path.is_dir():
            raise ToolRegistryError(
                f"Tools path is not a directory: {path}",
                code="TOOLS_PATH_NOT_A_DIRECTORY",
                hint="pass a directory that contains tool definition .py files with --path",
            )

        tools: dict[str, ToolDef] = {}
        sources: dict[str, Path] = {}

        for py_file in sorted(path.glob("*.py")):
            if py_file.name in _SKIP_FILES:
                continue

            if not _FILENAME_PATTERN.match(py_file.name):
                raise ToolRegistryError(
                    f"Invalid tool filename (must match [a-z][a-z0-9_]*.py): {py_file.name}",
                    hint=(
                        "rename the file to lowercase letters, digits and underscores, "
                        "starting with a letter (for example my_tool.py)"
                    ),
                )

            tool = _load_tool_from_file(py_file)

            if tool.name in tools:
                prev = sources[tool.name]
                raise ToolRegistryError(
                    f"Duplicate tool name '{tool.name}': {prev} and {py_file}",
                    hint=(
                        f"give each ToolDef a unique name; '{tool.name}' "
                        "is defined in both files"
                    ),
                )

            tools[tool.name] = tool
            sources[tool.name] = py_file

        return tools


def _load_tool_from_file(py_file: Path) -> ToolDef:
    module_name = f"ghdag_tool_{py_file.stem}"
    spec = importlib.util.spec_from_file_location(module_name, py_file)
    if spec is None or spec.loader is None:
        raise ToolRegistryError(
            f"Failed to load module from {py_file}",
            hint=f"check that {py_file} is a readable Python source file",
        )

    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise ToolRegistryError(
            f"Failed to import tool definition {py_file}: {type(e).__name__}: {e}",
            hint=(
                f"fix the error in {py_file.name} so it imports, "
                "or remove the file from the tools directory"
            ),
        ) from e

    try:
        tool = module.tool
    except AttributeError as e:
        raise ToolRegistryError(
            f"Module {py_file.name} must export a 'tool' variable",
            hint="define a module-level variable: tool = ToolDef(...)",
        ) from e

    if not isinstance(tool, ToolDef):
        raise ToolRegistryError(
            f"Module {py_file.name}: 'tool' must be a ToolDef instance, "
            f"got {type(tool).__name__}",
            hint="assign a ToolDef instance to the module-level 'tool' variable",
        )

    return tool
