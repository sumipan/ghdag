import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _ROOT / "src" / "ghdag"
_CONFIG_ENV = _SRC_GHDAG / "config" / "env.py"


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def named_env_reads(source: str, filename: str = "<snippet>") -> list[str]:
    """Return one "line N: <form>" string per named environment read in *source*."""
    tree = ast.parse(source, filename=filename)
    found: list[str] = []
    for node in ast.walk(tree):
        form: str | None = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            func = node.func
            if func.attr == "get" and _is_os_environ(func.value):
                form = "os.environ.get"
            elif (
                func.attr == "getenv"
                and isinstance(func.value, ast.Name)
                and func.value.id == "os"
            ):
                form = "os.getenv"
        elif (
            isinstance(node, ast.Subscript)
            and _is_os_environ(node.value)
            and isinstance(node.ctx, ast.Load)
        ):
            form = "os.environ[...]"
        elif isinstance(node, ast.Compare):
            for op, comparator in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)) and _is_os_environ(comparator):
                    form = "in os.environ"
                    break
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in ("environ", "getenv"):
                    form = f"from os import {alias.name}"
                    break
        if form is not None:
            found.append(f"line {node.lineno}: {form}")
    return sorted(found)


def test_named_env_reads_only_in_config_env() -> None:
    violations: list[str] = []
    for path in sorted(_SRC_GHDAG.rglob("*.py")):
        if path == _CONFIG_ENV:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        for hit in named_env_reads(path.read_text(encoding="utf-8"), filename=rel):
            violations.append(f"{rel}: {hit}")
    assert not violations, (
        "read named environment variables through ghdag.config.env:\n"
        + "\n".join(violations)
    )


@pytest.mark.parametrize(
    "source",
    [
        'import os\nos.environ.get("GHDAG_X")\n',
        'import os\nvalue = os.environ["GHDAG_X"]\n',
        'import os\nflag = "GHDAG_X" in os.environ\n',
        'import os\nos.getenv("GHDAG_X")\n',
        "from os import getenv\n",
    ],
)
def test_detector_reports_named_reads(source: str) -> None:
    assert named_env_reads(source)


@pytest.mark.parametrize(
    "source",
    [
        "import os\nenv = dict(os.environ)\n",
        "import os\nenv = os.environ.copy()\n",
        'import os\nenv = {**os.environ, "LC_ALL": "C"}\n',
        'import os\nenv = {k: v for k, v in os.environ.items() if k != "X"}\n',
    ],
)
def test_detector_allows_whole_environment_copies(source: str) -> None:
    assert named_env_reads(source) == []
