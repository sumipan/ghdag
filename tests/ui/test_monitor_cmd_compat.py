"""Migration check: built-in command forms resolve to stable engine/model labels."""

from __future__ import annotations

import pytest

from ghdag.ui.monitor import extract_engine_model


@pytest.mark.parametrize(
    ("old_cmd", "new_cmd", "expected"),
    [
        (
            "cat jobs/o.md | claude -p 'Execute' --model 'claude-sonnet-4-6' "
            "--output-format json --dangerously-skip-permissions",
            "claude -p --model 'claude-sonnet-4-6' --output-format json "
            "--dangerously-skip-permissions < jobs/o.md",
            "claude/sonnet-4-6",
        ),
        (
            "cat jobs/o.md | gemini -p 'Execute' --model 'gemini-2.5-flash' --approval-mode yolo",
            "gemini -p --model 'gemini-2.5-flash' --approval-mode yolo < jobs/o.md",
            "gemini/2.5-flash",
        ),
        (
            "agent --model 'auto' -p --force < jobs/o.md",
            "cursor-agent --model 'auto' -p --force < jobs/o.md",
            "cursor/auto",
        ),
        (
            "cat jobs/o.md | codex exec - --model 'gpt-5.6-terra' --json --skip-git-repo-check "
            "--dangerously-bypass-approvals-and-sandbox",
            "codex exec - --model 'gpt-5.6-terra' --json --skip-git-repo-check "
            "--dangerously-bypass-approvals-and-sandbox < jobs/o.md",
            "codex/gpt-5.6-terra",
        ),
    ],
)
def test_builtin_command_forms_have_stable_display(
    old_cmd: str,
    new_cmd: str,
    expected: str,
) -> None:
    assert extract_engine_model(old_cmd) == expected
    assert extract_engine_model(new_cmd) == expected
    assert extract_engine_model(old_cmd) == extract_engine_model(new_cmd)


def test_shell_and_unknown_commands_render_empty() -> None:
    assert extract_engine_model("bash -o pipefail order.md") == ""
    assert extract_engine_model("echo hello") == ""
