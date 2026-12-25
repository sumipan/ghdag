"""`ghdag tools list` reports bad tool paths and broken tool files as coded errors."""

import logging

import pytest

from ghdag.cli.main import main
from ghdag.tool.exceptions import ToolRegistryError
from ghdag.tool.registry import ToolRegistry

TOOL_SRC = (
    "from ghdag.tool.schema import ToolDef\n"
    "tool = ToolDef(name='{name}', engine='claude', model='m')\n"
)


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def test_file_path_is_rejected(tmp_path, capsys):
    f = tmp_path / "file.py"
    f.write_text("")
    with pytest.raises(SystemExit) as exc:
        main(["tools", "list", "--path", str(f)])
    assert exc.value.code == 3
    err = capsys.readouterr().err
    assert "error[TOOLS_PATH_NOT_A_DIRECTORY]" in err and "hint:" in err


def test_syntax_error_is_reported(tmp_path, capsys):
    (tmp_path / "broken.py").write_text("def (:")
    with pytest.raises(SystemExit) as exc:
        main(["tools", "list", "--path", str(tmp_path)])
    assert exc.value.code == 3
    err = capsys.readouterr().err
    assert "error[TOOL_REGISTRY_INVALID]" in err
    assert "broken.py" in err and "hint:" in err and "Traceback" not in err
    with pytest.raises(ToolRegistryError) as info:
        ToolRegistry.discover(tmp_path)
    assert isinstance(info.value.__cause__, SyntaxError)


@pytest.mark.parametrize("files", [
    {"Bad.py": ""},
    {"no_tool.py": "x = 1\n"},
    {"wrong_type.py": "tool = 1\n"},
    {"a.py": TOOL_SRC.format(name="dup"), "b.py": TOOL_SRC.format(name="dup")},
])
def test_registry_errors_have_hints(tmp_path, files):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    with pytest.raises(ToolRegistryError) as info:
        ToolRegistry.discover(tmp_path)
    assert info.value.hint


def test_valid_tool_is_listed(tmp_path, capsys):
    (tmp_path / "good.py").write_text(TOOL_SRC.format(name="good"))
    main(["tools", "list", "--path", str(tmp_path)])
    assert "good: claude/m" in capsys.readouterr().out
