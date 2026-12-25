import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SRC_GHDAG = _ROOT / "src" / "ghdag"


def _is_name_or_attr(node: ast.AST, name: str) -> bool:
    return (isinstance(node, ast.Name) and node.id == name) or (
        isinstance(node, ast.Attribute) and node.attr == name
    )


def naive_datetime_calls(source: str, filename: str = "<snippet>") -> list[str]:
    """Return sorted "line N: <form>" strings for naive datetime calls in *source*."""
    tree = ast.parse(source, filename=filename)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    found: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        func = node.func
        form: str | None = None
        if func.attr == "now" and _is_name_or_attr(func.value, "datetime"):
            if not node.args and not node.keywords:
                parent = parents.get(node)
                grand = parents.get(parent) if parent is not None else None
                converted = (
                    isinstance(parent, ast.Attribute)
                    and parent.attr == "astimezone"
                    and isinstance(grand, ast.Call)
                    and grand.func is parent
                )
                if not converted:
                    form = "datetime.now()"
        elif func.attr == "utcnow":
            form = "utcnow()"
        elif func.attr == "utcfromtimestamp":
            form = "utcfromtimestamp()"
        elif func.attr == "today" and _is_name_or_attr(func.value, "date"):
            form = "date.today()"
        elif func.attr == "fromtimestamp":
            if len(node.args) < 2 and not any(k.arg == "tz" for k in node.keywords):
                form = "fromtimestamp() without tz"
        if form is not None:
            found.append(f"line {node.lineno}: {form}")
    return sorted(found)


def test_src_ghdag_has_no_naive_datetime_calls():
    offenders: list[str] = []
    for path in sorted(_SRC_GHDAG.rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        offenders.extend(f"{rel}: {hit}" for hit in naive_datetime_calls(source, rel))
    assert offenders == [], (
        "naive datetime calls found; pass a timezone (datetime.now(timezone.utc), tz=...) "
        "or use datetime.now().astimezone():\n" + "\n".join(offenders)
    )


_BASE = "from datetime import date, datetime, timezone\n\nx = 1\n"


@pytest.mark.parametrize(
    ("snippet", "form"),
    [
        ("datetime.now()", "datetime.now()"),
        ("datetime.utcnow()", "utcnow()"),
        ("datetime.utcfromtimestamp(0)", "utcfromtimestamp()"),
        ("date.today()", "date.today()"),
        ("datetime.fromtimestamp(0)", "fromtimestamp() without tz"),
    ],
)
def test_violating_snippets_are_reported(snippet, form):
    assert naive_datetime_calls(_BASE + f"y = {snippet}\n") == [f"line 4: {form}"]


@pytest.mark.parametrize(
    "snippet",
    [
        'y = "datetime.now() datetime.utcnow() date.today() datetime.fromtimestamp(0)"',
        "# datetime.now() datetime.utcnow() date.today() datetime.fromtimestamp(0)",
        "y = datetime.now().astimezone()",
        "y = datetime.now(timezone.utc)",
        "y = datetime.fromtimestamp(0, timezone.utc)",
        "y = datetime.fromtimestamp(0, tz=timezone.utc)",
        "y = _utcnow()",
    ],
)
def test_allowed_snippets_are_not_reported(snippet):
    assert naive_datetime_calls(_BASE + snippet + "\n") == []
