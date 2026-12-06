"""Tests for ghdag.pipeline.llm_pipeline — TaskQueue (Issue #203)."""

from __future__ import annotations

import pytest
from ghdag_pipeline_conftest_helpers import _TEST_AUDIT_CTX, _make_api

from ghdag.core.models.workflow import StepConfig


class TestStepConfigPermission:

    def test_submit_text_only_permission_omits_dangerously_skip(self):
        """AC5: permission='text_only' → no --dangerously-skip-permissions"""
        import json as _json
        api, _, _ = _make_api()
        steps = [StepConfig(template="brushup", model="claude-sonnet-4-6", permission="text_only")]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        assert "--dangerously-skip-permissions" not in record["command"]

    def test_submit_unknown_permission_preset_raises(self):
        """AC12: permission='unknown_preset' → ConfigError(STEP_PERMISSION_UNKNOWN)"""
        from ghdag.core.exceptions import ConfigError

        api, _, _ = _make_api()
        steps = [StepConfig(template="brushup", model="claude-sonnet-4-6", permission="unknown_preset")]
        with pytest.raises(ConfigError, match="unknown_preset") as exc_info:
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        assert exc_info.value.code == "STEP_PERMISSION_UNKNOWN"

    def test_shell_engine_command_unchanged_when_permission_unspecified(self):
        """AC7: shell engine is unaffected when permission is omitted."""
        import json as _json

        api, _, _ = _make_api()
        steps = [StepConfig(template="cp1-gate", model="bash", engine="shell", permission=None)]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        order_path = record["result_path"].replace("-shell-result-", "-shell-order-")
        assert record["command"] == f"bash -o pipefail {order_path}"

    def test_step_permission_value_is_rendered_into_the_command(self):
        """Issue #7332 AC1: host-supplied Permission is baked into the exec command."""
        import json as _json
        import shlex
        import subprocess

        from ghdag.core.capabilities import Permission

        api, _, _ = _make_api()
        perm = Permission(
            allowed_tools=("Read", "Bash(ls:*)"),
            disallowed_tools=("WebFetch",),
        )
        steps = [
            StepConfig(template="brushup", model="claude-sonnet-4-6", permission=perm),
        ]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        # Issue #7969: runner executes the command via `bash -c`, so tool
        # patterns with parentheses must be shell-quoted (syntax check only).
        check = subprocess.run(
            ["bash", "-n", "-c", record["command"]],
            capture_output=True,
            text=True,
        )
        assert check.returncode == 0, check.stderr

        cmd = shlex.split(record["command"])
        allowed_idx = cmd.index("--allowed-tools")
        assert cmd[allowed_idx + 1] == "Read,Bash(ls:*)"
        disallowed_idx = cmd.index("--disallowed-tools")
        assert cmd[disallowed_idx + 1] == "WebFetch"

    def test_step_permission_value_skips_safe_default_annotation(self):
        """Issue #7332 AC2: Permission value does not trigger safe-default annotations."""
        import json as _json

        from ghdag.core.capabilities import Permission

        api, _, _ = _make_api()
        perm = Permission(
            allowed_tools=("Read",),
            disallowed_tools=("WebFetch",),
        )
        steps = [
            StepConfig(template="brushup", model="claude-sonnet-4-6", permission=perm),
        ]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        annotations = record.get("annotations", {})
        assert "safe_default_applied" not in annotations
        assert "safe_default_preset" not in annotations

    def test_step_permission_of_other_type_is_rejected(self):
        """Issue #7332 AC3: invalid permission type raises STEP_PERMISSION_UNKNOWN."""
        from ghdag.core.exceptions import ConfigError

        api, _, _ = _make_api()
        steps = [
            StepConfig(template="brushup", model="claude-sonnet-4-6", permission=["Read"]),
        ]
        with pytest.raises(ConfigError) as exc_info:
            api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)
        assert exc_info.value.code == "STEP_PERMISSION_UNKNOWN"


# ---------------------------------------------------------------------------
# Issue #8973: fixed text_only default (env override removed)
# ---------------------------------------------------------------------------

class TestDefaultPermissionFixed:

    def test_unspecified_permission_applies_text_only_and_annotations(self):
        """Issue #8973: omitted permission → text_only command and safe-default annotations."""
        import json as _json

        api, _, _ = _make_api()
        steps = [StepConfig(template="brushup", model="claude-sonnet-4-6", permission=None)]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        assert "--dangerously-skip-permissions" not in record["command"]
        annotations = record["annotations"]
        assert annotations["safe_default_applied"] is True
        assert annotations["safe_default_preset"] == "text_only"

    def test_legacy_env_override_does_not_change_default_permission(self, monkeypatch):
        """Issue #8973: GHDAG_SAFE_DEFAULT_PERMISSION is ignored; default stays text_only."""
        import json as _json

        monkeypatch.setenv("GHDAG_SAFE_DEFAULT_PERMISSION", "web_research")
        api, _, _ = _make_api()
        steps = [StepConfig(template="brushup", model="claude-sonnet-4-6", permission=None)]
        exec_lines = api.enqueue(steps, {}, audit_context=_TEST_AUDIT_CTX)

        record = _json.loads(exec_lines[0])
        assert "--dangerously-skip-permissions" not in record["command"]
        annotations = record["annotations"]
        assert annotations["safe_default_applied"] is True
        assert annotations["safe_default_preset"] == "text_only"
