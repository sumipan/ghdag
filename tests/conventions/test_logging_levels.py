"""Convention tests for logging levels (OSS LG7) — Issue #10206."""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _REPO_ROOT / "src" / "ghdag"
_CLI_MAIN_REL = Path("cli/main.py")


def _rel(path: Path) -> str:
    return str(path.relative_to(_SRC_GHDAG))


def _iter_py_files() -> list[Path]:
    return sorted(_SRC_GHDAG.rglob("*.py"))


def _logging_config_violations(path: Path, tree: ast.AST) -> list[str]:
    rel = _rel(path)
    if rel == str(_CLI_MAIN_REL):
        return []
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"addHandler", "setLevel"}:
            violations.append(
                f"LG7 rule 1: {rel}:{node.lineno}: logger.{func.attr} outside CLI entrypoint"
            )
        elif (isinstance(func, ast.Attribute) and func.attr == "basicConfig") or (
            isinstance(func, ast.Name) and func.id == "basicConfig"
        ):
            violations.append(
                f"LG7 rule 1: {rel}:{node.lineno}: logging.basicConfig outside CLI entrypoint"
            )
    return violations


def _get_logger_name_arg(call: ast.Call) -> ast.expr | None:
    if not call.args:
        return None
    return call.args[0]


def _allowed_get_logger_arg(node: ast.expr) -> bool:
    if isinstance(node, ast.Name) and node.id == "__name__":
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value == "__name__" or node.value.startswith("ghdag.")
    return False


def _get_logger_violations(path: Path, tree: ast.AST) -> list[str]:
    rel = _rel(path)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "getLogger"
            and isinstance(func.value, ast.Name)
            and func.value.id == "logging"
        ):
            continue
        arg = _get_logger_name_arg(node)
        if arg is None or _allowed_get_logger_arg(arg):
            continue
        violations.append(
            f"LG7 rule 2: {rel}:{node.lineno}: logging.getLogger argument not __name__ or ghdag.*"
        )
    return violations


def test_logging_configuration_is_limited_to_cli_entrypoints() -> None:
    """Refs #10206 AC5."""
    violations: list[str] = []
    for path in _iter_py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations.extend(_logging_config_violations(path, tree))
    assert violations == []


def test_logger_names_are_module_or_ghdag_namespace() -> None:
    """Refs #10206 AC6."""
    violations: list[str] = []
    for path in _iter_py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        violations.extend(_get_logger_violations(path, tree))
    assert violations == []


def test_logging_configuration_checker_reports_rule_path_and_line() -> None:
    """Refs #10206 AC5 — the checker rejects configuration outside the CLI entrypoint."""
    path = _SRC_GHDAG / "dag" / "example.py"
    source = "import logging\nlogging.basicConfig()\nlogger.addHandler(h)\nlogger.setLevel(10)\n"
    violations = _logging_config_violations(path, ast.parse(source))
    rel = str(Path("dag") / "example.py")
    assert len(violations) == 3
    assert all(v.startswith("LG7") for v in violations)
    assert [f"{rel}:2", f"{rel}:3", f"{rel}:4"] == [v.split(": ")[1] for v in violations]
    cli_path = _SRC_GHDAG / _CLI_MAIN_REL
    assert _logging_config_violations(cli_path, ast.parse(source)) == []


def test_get_logger_checker_reports_rule_path_and_line() -> None:
    """Refs #10206 AC6 — the checker rejects logger names outside the allowed set."""
    path = _SRC_GHDAG / "dag" / "example.py"
    source = (
        "import logging\n"
        "a = logging.getLogger(__name__)\n"
        "b = logging.getLogger('ghdag.dag')\n"
        "c = logging.getLogger('other')\n"
        "d = logging.getLogger(name)\n"
    )
    violations = _get_logger_violations(path, ast.parse(source))
    rel = str(Path("dag") / "example.py")
    assert len(violations) == 2
    assert all(v.startswith("LG7") for v in violations)
    assert [f"{rel}:4", f"{rel}:5"] == [v.split(": ")[1] for v in violations]
