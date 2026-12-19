"""Convention: named environment variable reads live only in ``config/env.py``.

Refs #9968. Passing the whole environment to a child process (``dict(os.environ)``,
``os.environ.copy()``, ``{**os.environ, ...}``) is not a named read and is not checked.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ghdag.config import env

_SRC = Path(__file__).resolve().parents[2] / "src" / "ghdag"
_ENV_PY = _SRC / "config" / "env.py"

# Names config/env.py reads. Adding a read means adding the name here.
_USER_SETTINGS = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REPOSITORIES",
        "GHDAG_FORGE",
        "GHDAG_FORGE_ROOT",
        "GHDAG_EXEC_JSONL",
    }
)
_OTHER_TOOLS = frozenset({"CODEX_HOME"})
_PASSED_TO_TASKS = frozenset({"GHDAG_QUOTA_VIEW", "GHDAG_TASK_RECORDS"})
_REJECTED_ONLY = frozenset(
    {
        "GHDAG_LLM_MODELS",
        "GHDAG_LANGUAGE_PACK",
        "GHDAG_REDACT_PATTERNS",
        "GHDAG_VCS_CONFIG",
        "GHDAG_ENGINE_MODULES",
        "GHDAG_TASK_ENV_DENY",
        "GHDAG_ETAG_CACHE",
        "GHDAG_AUDIT_PATH",
        "GHDAG_STATE_DIR",
        "GHDAG_RUN_RECORDER",
        "GHDAG_ENGINE_ISOLATION",
    }
)
_ENV_PY_NAMES = _USER_SETTINGS | _OTHER_TOOLS | _PASSED_TO_TASKS | _REJECTED_ONLY


def _is_environ(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "environ" and isinstance(node.value, ast.Name) and node.value.id == "os"
    return isinstance(node, ast.Name) and node.id == "environ"


def _env_reads(source: str) -> list[tuple[int, str | None, str | None]]:
    """Return ``(lineno, name, enclosing function)`` per read; ``name`` is None when not literal."""
    reads: list[tuple[int, str | None, str | None]] = []

    def visit(node: ast.AST, func: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        key: ast.AST | None = None
        if isinstance(node, ast.Call) and node.args:
            target = node.func
            if isinstance(target, ast.Attribute) and (
                (target.attr == "get" and _is_environ(target.value))
                or (
                    target.attr == "getenv"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "os"
                )
            ):
                key = node.args[0]
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and _is_environ(node.value)
        ):
            key = node.slice
        elif (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.In, ast.NotIn))
            and _is_environ(node.comparators[0])
        ):
            key = node.left
        if key is not None:
            name = (
                key.value
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
                else None
            )
            reads.append((node.lineno, name, func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(ast.parse(source), None)
    return reads


def _reads_outside_env_py(files: dict[Path, str]) -> list[str]:
    return [
        f"{path.relative_to(_SRC)}:{lineno}: {name}"
        for path, source in sorted(files.items())
        if path != _ENV_PY
        for lineno, name, _ in _env_reads(source)
    ]


def _env_py_literal_names(source: str) -> frozenset[str]:
    return frozenset(name for _, name, _ in _env_reads(source) if name is not None)


def _src_files() -> dict[Path, str]:
    return {py: py.read_text(encoding="utf-8") for py in _SRC.rglob("*.py")}


def test_named_env_reads_only_in_config_env() -> None:
    """AC-10: no named environment variable read outside ``config/env.py``."""
    files = _src_files()
    assert _reads_outside_env_py(files) == []

    quota_py = _SRC / "quota.py"
    files[quota_py] += '\n\nimport os\n_X = os.environ.get("X")\n'
    offenders = _reads_outside_env_py(files)
    assert len(offenders) == 1
    assert offenders[0].startswith("quota.py:")
    assert offenders[0].endswith(": X")


def test_config_env_reads_match_table() -> None:
    """AC-11: names read by ``config/env.py`` (plus ``MOVED_ENV``) match the table."""
    source = _ENV_PY.read_text(encoding="utf-8")
    assert _env_py_literal_names(source) | frozenset(env.MOVED_ENV) == _ENV_PY_NAMES

    extended = source + '\n\ndef _extra() -> str | None:\n    return os.environ.get("NEW_NAME")\n'
    assert _env_py_literal_names(extended) | frozenset(env.MOVED_ENV) != _ENV_PY_NAMES


def test_only_reject_moved_env_reads_by_variable_name() -> None:
    """Refs #9968 — a read whose name is not a literal is allowed only in ``reject_moved_env``."""
    source = _ENV_PY.read_text(encoding="utf-8")
    dynamic = [(lineno, func) for lineno, name, func in _env_reads(source) if name is None]
    assert [func for _, func in dynamic] == ["reject_moved_env"]
