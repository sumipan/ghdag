"""Every ``ghdag`` command named in README.md, llms.txt and error hints must exist."""

from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

from ghdag.cli.main import _build_parser, main

ROOT = Path(__file__).resolve().parents[2]

_PROG = r"(?:python3? -m ghdag(?![\w.])|ghdag(?![\w.-]))"
_SEP = r"&&|\|\||;|\||\$\("
_START = re.compile(
    r"(?:^|" + _SEP + r")\s*(?:[$#]\s+)?(" + _PROG + r"(?:(?!" + _SEP + r")[^`])*)"
)
_NEXT = r"(?<![\w./-])ghdag(?![\w.-])"
_ANY = re.compile(r"(?<![\w./-])(" + _PROG + r"(?:(?!" + _NEXT + r")[^\n])*)")
_SPAN = re.compile(r"`([^`\n]+)`")
_WORD = re.compile(r"[a-z][a-z0-9-]*$")


def markdown_commands(text: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    in_fence = False
    for no, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        chunks = [line] if in_fence else _SPAN.findall(line)
        for chunk in chunks:
            for m in _START.finditer(chunk):
                found.append((no, m.group(1).strip()))
    return found


def _string_of(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value if isinstance(v, ast.Constant) else "{}" for v in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string_of(node.left), _string_of(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def hint_strings(source: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        values: list[ast.AST] = []
        if isinstance(node, ast.keyword) and node.arg == "hint":
            values.append(node.value)
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and "hint" in t.id.lower() for t in node.targets):
                values.append(node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            if isinstance(node.target, ast.Name) and "hint" in node.target.id.lower():
                values.append(node.value)
        for value in values:
            s = _string_of(value)
            if s is not None:
                out.append((value.lineno, s))
    return out


def hint_commands(text: str) -> list[str]:
    return [m.group(1).strip() for m in _ANY.finditer(text)]


def command_words(command: str) -> tuple[str, ...]:
    tokens = command.split()
    if tokens[:2] in (["python", "-m"], ["python3", "-m"]):
        tokens = tokens[2:]
    words: list[str] = []
    for tok in tokens[1:]:
        bare = tok.rstrip(",.;:!?)")
        if not _WORD.match(bare):
            break
        words.append(bare)
        if bare != tok:
            break
    return tuple(words)


def check_command(words: tuple[str, ...]) -> str | None:
    node = _build_parser()
    for word in words:
        action = next(
            (a for a in node._actions if isinstance(a, argparse._SubParsersAction)),
            None,
        )
        if action is None:
            break
        if word not in action.choices:
            return f"unknown command {word!r} (choices: {', '.join(action.choices)})"
        node = action.choices[word]
    try:
        main([*words, "--help"])
    except SystemExit as exc:
        if exc.code not in (0, None):
            return f"--help exited with {exc.code}"
    return None


def _problems(commands: list[tuple[int, str]], label: str) -> list[str]:
    errors = []
    for line, cmd in commands:
        words = command_words(cmd)
        if not words:
            continue
        err = check_command(words)
        if err:
            errors.append(f"{label}:{line}: ghdag {' '.join(words)}: {err}")
    return errors


def _collect_markdown(name: str) -> list[tuple[int, str]]:
    return [(n, c) for n, c in markdown_commands((ROOT / name).read_text(encoding="utf-8")) if command_words(c)]


def _collect_hints() -> list[tuple[str, int, str]]:
    found = []
    for path in sorted((ROOT / "src" / "ghdag").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        for line, text in hint_strings(path.read_text(encoding="utf-8")):
            for cmd in hint_commands(text):
                if command_words(cmd):
                    found.append((rel, line, cmd))
    return found


def test_readme_and_llms_commands_exist():
    errors: list[str] = []
    for name in ("README.md", "llms.txt"):
        commands = _collect_markdown(name)
        assert commands, f"no commands found in {name}"
        errors += _problems(commands, name)
    assert not errors, "\n".join(errors)


def test_hint_commands_exist():
    found = _collect_hints()
    assert found, "no commands found in hints"
    errors: list[str] = []
    for rel, line, cmd in found:
        errors += _problems([(line, cmd)], rel)
    assert not errors, "\n".join(errors)


def test_unknown_command_in_markdown_is_reported():
    base = (ROOT / "README.md").read_text(encoding="utf-8")
    for line, words in (("Run `ghdag frobnicate --x`", "frobnicate"), ("Run `ghdag quota bogus`", "quota bogus")):
        text = base + "\n" + line + "\n"
        n = len(text.splitlines())
        errors = _problems(markdown_commands(text), "README.md")
        assert any(e.startswith(f"README.md:{n}: ghdag {words}:") for e in errors), errors


def test_unknown_command_in_hint_is_reported():
    for src in (
        'raise X("m", hint="see ghdag frobnicate")',
        'raise X("m", hint=f"see ghdag frobnicate {name}")',
    ):
        cmds = [(ln, c) for ln, t in hint_strings(src) for c in hint_commands(t)]
        errors = _problems(cmds, "x.py")
        assert len(errors) == 1 and "ghdag frobnicate" in errors[0], errors


def test_prose_is_not_a_command():
    assert markdown_commands("ghdag is a local tool") == []
    assert markdown_commands('```\ngit config user.name "ghdag quickstart"\n```') == []
    assert markdown_commands("`python -m ghdag.workflow.render x`") == []
    assert hint_commands("Reinstall from PyPI") == []
    assert not command_words("ghdag UI")


def test_every_command_in_a_chunk_is_collected():
    found = markdown_commands("```\nghdag validate x && ghdag frobnicate\n```")
    assert [command_words(c) for _, c in found] == [("validate", "x"), ("frobnicate",)]
    assert hint_commands("run ghdag status, then ghdag frobnicate") == [
        "ghdag status, then",
        "ghdag frobnicate",
    ]
    assert command_words("ghdag status, then") == ("status",)
