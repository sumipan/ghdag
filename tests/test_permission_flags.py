import pytest

from ghdag.core.capabilities import Permission
from ghdag.core.command import build_permission_flags
from ghdag.core.exceptions import ConfigError

CLAUDE = ["--permission-mode", "default"]
CODEX = ["--json", "--skip-git-repo-check"]


@pytest.mark.parametrize(
    ("engine", "danger", "expected"),
    [
        ("claude", False, CLAUDE),
        ("claude", True, [*CLAUDE, "--dangerously-skip-permissions"]),
        ("cursor", False, []),
        ("cursor", True, ["--force"]),
        ("codex", False, CODEX),
        ("codex", True, [*CODEX, "--dangerously-bypass-approvals-and-sandbox"]),
        ("shell", False, []),
        ("shell", True, []),
    ],
)
def test_flags_per_engine(engine, danger, expected):
    assert build_permission_flags(engine, Permission(), danger) == expected


def test_unknown_engine_raises_config_error():
    with pytest.raises(ConfigError) as exc_info:
        build_permission_flags("no-such-engine")
    assert exc_info.value.code == "ENGINE_UNKNOWN"
    assert exc_info.value.hint
