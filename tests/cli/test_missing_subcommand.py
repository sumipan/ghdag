import json

import pytest

from ghdag.cli.main import main


@pytest.mark.parametrize(
    "group, subs",
    [
        ("quota", ["report", "clear", "drain", "resume", "status", "probe"]),
        ("dag", ["recover", "cancel"]),
        ("tools", ["list"]),
        ("schema", ["list", "show"]),
    ],
)
def test_group_without_subcommand_fails(group, subs, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main([group])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "error[CLI_USAGE]" in err
    assert f"missing subcommand for 'ghdag {group}'" in err
    hint = [line for line in err.splitlines() if line.strip().startswith("hint:")]
    assert hint
    for sub in subs:
        assert sub in hint[0]
    assert f"run 'ghdag {group} --help' for usage" in hint[0]


def test_node_without_subcommand_lists_subcommands(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["node"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "error[CLI_USAGE]" in err
    assert "node_cmd" not in err
    hint = [line for line in err.splitlines() if line.strip().startswith("hint:")][0]
    for sub in ("drain", "resume", "status"):
        assert sub in hint


def test_group_without_subcommand_json(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["quota", "--json"])
    assert exc_info.value.code == 2
    data = json.loads(capsys.readouterr().out)
    assert data["error"]["code"] == "CLI_USAGE"


@pytest.mark.parametrize("argv", [[], ["-v"], ["quota", "--help"]])
def test_help_exits_zero(argv, capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(argv)
    assert exc_info.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_unrecognized_argument_names_deepest_command(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["node", "status", "x"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "hint:" in err
    assert "ghdag node status --help" in err
