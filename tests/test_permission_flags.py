import dataclasses

import pytest

from ghdag.core.capabilities import PERMISSIONS, TEXT_ONLY, Permission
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


_ALLOWED = {
    "sandbox": ("off", "readonly", "container"),
    "permission_mode": (
        "default", "acceptEdits", "auto", "bypassPermissions", "dontAsk", "manual", "plan",
    ),
    "output_format": ("text", "json"),
}


@pytest.mark.parametrize(
    ("field", "value"),
    [("sandbox", "read-only"), ("permission_mode", "readonly"), ("output_format", "yaml")],
)
def test_permission_refuses_unknown_word(field, value):
    with pytest.raises(ConfigError) as exc_info:
        Permission(**{field: value})
    err = exc_info.value
    assert err.code == "PERMISSION_INVALID"
    text = f"{err} {err.hint}"
    assert field in text
    assert repr(value) in text
    for word in _ALLOWED[field]:
        assert repr(word) in text


def test_replace_refuses_unknown_word():
    with pytest.raises(ConfigError) as exc_info:
        dataclasses.replace(TEXT_ONLY, sandbox="read-only")
    assert exc_info.value.code == "PERMISSION_INVALID"


@pytest.mark.parametrize(
    ("field", "value"), [("sandbox", None), ("output_format", ["json"]), ("permission_mode", 1)]
)
def test_permission_refuses_non_string(field, value):
    with pytest.raises(ConfigError) as exc_info:
        Permission(**{field: value})
    assert exc_info.value.code == "PERMISSION_INVALID"


@pytest.mark.parametrize(
    ("field", "value"), [(f, v) for f, vs in _ALLOWED.items() for v in vs]
)
def test_permission_accepts_each_word(field, value):
    assert getattr(Permission(**{field: value}), field) == value


def test_readonly_with_accept_edits_builds_but_flags_raise():
    perm = Permission(sandbox="readonly", permission_mode="acceptEdits")
    with pytest.raises(ConfigError) as exc_info:
        build_permission_flags("claude", perm)
    assert exc_info.value.code == "PERMISSION_INVALID"


_DIS = "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch"
_PRESET_FLAGS = {
    "text_only": {
        "claude": ["--permission-mode", "default", "--disallowed-tools", _DIS],
        "codex": ["--json", "--skip-git-repo-check"],
        "cursor": [],
    },
    "json_only": {
        "claude": [
            "--permission-mode", "default", "--output-format", "json",
            "--disallowed-tools", _DIS,
        ],
        "codex": ["--json", "--skip-git-repo-check"],
        "cursor": ["--output-format", "json"],
    },
    "web_research": {
        "claude": [
            "--permission-mode", "default",
            "--allowed-tools", "WebFetch,WebSearch,Read,Grep,Glob",
            "--disallowed-tools", "Bash,Edit,Write,NotebookEdit",
        ],
        "codex": ["--json", "--skip-git-repo-check"],
        "cursor": [],
    },
    "dangerous_full_access": {
        "claude": ["--permission-mode", "bypassPermissions"],
        "codex": [
            "--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
        ],
        "cursor": ["--force"],
    },
    "readonly_observe": {
        "claude": ["--permission-mode", "plan", "--disallowed-tools", "Edit,NotebookEdit"],
        "codex": ["--json", "--skip-git-repo-check", "-s", "read-only"],
        "cursor": ["--sandbox", "enabled"],
    },
}


def test_preset_table_covers_all_presets():
    assert set(_PRESET_FLAGS) == set(PERMISSIONS)


@pytest.mark.parametrize("name", sorted(_PRESET_FLAGS))
@pytest.mark.parametrize("engine", ["claude", "codex", "cursor"])
def test_preset_flags_unchanged(name, engine):
    assert build_permission_flags(engine, PERMISSIONS[name]) == _PRESET_FLAGS[name][engine]
