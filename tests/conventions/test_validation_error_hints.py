import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_LOADER = _ROOT / "src" / "ghdag" / "workflow" / "loader.py"


def raises_without_hint(source: str, filename: str = "<snippet>") -> list[str]:
    """Return one "line N" entry per ``raise ValidationError(...)`` without ``hint=``."""
    tree = ast.parse(source, filename=filename)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise):
            continue
        exc = node.exc
        if not (
            isinstance(exc, ast.Call)
            and isinstance(exc.func, ast.Name)
            and exc.func.id == "ValidationError"
        ):
            continue
        if not any(kw.arg == "hint" for kw in exc.keywords):
            found.append((node.lineno, f"line {node.lineno}"))
    return [text for _, text in sorted(found)]


def test_loader_validation_errors_have_hint():
    source = _LOADER.read_text(encoding="utf-8")
    assert raises_without_hint(source, str(_LOADER)) == []


def test_scan_reports_hintless_raise():
    source = _LOADER.read_text(encoding="utf-8")
    probe = source + '\n\ndef _probe():\n    raise ValidationError("x")\n'
    expected_line = len(probe.splitlines())
    assert raises_without_hint(probe) == [f"line {expected_line}"]
