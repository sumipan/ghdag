"""Tests for ghdag.llm — one-shot LLM call interface"""

from __future__ import annotations

import pytest

from ghdag.core.capabilities import JSON_ONLY, PERMISSIONS, TEXT_ONLY, WEB_RESEARCH, Permission
from ghdag.llm import DANGEROUS_FULL_ACCESS
from ghdag.llm import (
    TEXT_ONLY as TEXT_ONLY_EXPORT,
)
from ghdag.llm.engines import (
    _validate_permission_for_engine,
    build_llm_cmd,
    supports_capability,
)


def test_permission_registry_identity() -> None:
    """Issue sumipan/nexus#6501 — Permission defaults and PERMISSIONS preset keys."""
    assert Permission().permission_mode == "default"
    assert Permission().output_format == "text"
    assert Permission().web_search is False
    assert PERMISSIONS["text_only"] is TEXT_ONLY
    assert set(PERMISSIONS) == {
        "text_only",
        "json_only",
        "web_research",
        "dangerous_full_access",
        "readonly_observe",
    }


class TestCapabilities:
    def test_text_only_preset(self):
        assert TEXT_ONLY_EXPORT.permission_mode == "default"
        assert TEXT_ONLY_EXPORT.output_format == "text"
        assert "Bash" in TEXT_ONLY_EXPORT.disallowed_tools
        assert "Edit" in TEXT_ONLY_EXPORT.disallowed_tools
        assert "Write" in TEXT_ONLY_EXPORT.disallowed_tools
        assert "NotebookEdit" in TEXT_ONLY_EXPORT.disallowed_tools
        assert "WebFetch" in TEXT_ONLY_EXPORT.disallowed_tools
        assert "WebSearch" in TEXT_ONLY_EXPORT.disallowed_tools

    def test_json_only_preset(self):
        assert JSON_ONLY.permission_mode == "default"
        assert JSON_ONLY.output_format == "json"
        assert "Bash" in JSON_ONLY.disallowed_tools

    def test_web_research_preset(self):
        assert WEB_RESEARCH.permission_mode == "default"
        assert WEB_RESEARCH.output_format == "text"
        assert WEB_RESEARCH.web_search is True
        assert WEB_RESEARCH.allowed_tools == ()
        assert "Bash" in WEB_RESEARCH.disallowed_tools
        assert "Edit" in WEB_RESEARCH.disallowed_tools

    def test_default_permission_web_search_false(self):
        assert Permission().web_search is False

    def test_dangerous_full_access_preset(self):
        assert DANGEROUS_FULL_ACCESS.permission_mode == "bypassPermissions"
        assert len(DANGEROUS_FULL_ACCESS.disallowed_tools) == 0
        assert len(DANGEROUS_FULL_ACCESS.allowed_tools) == 0

    def test_frozen(self):
        import dataclasses
        with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
            TEXT_ONLY.permission_mode = "bypassPermissions"  # type: ignore

    def test_custom_permission(self):
        caps = Permission(permission_mode="plan", output_format="json")
        assert caps.permission_mode == "plan"
        assert caps.output_format == "json"

    def test_force_cursor_not_added_by_default(self):
        """cursor with dangerously_skip_permissions=False does not attach --force"""
        cmd = build_llm_cmd("cursor", "auto", "hello")
        assert "--force" not in cmd


def test_agy_supports_resume() -> None:
    """Refs sumipan/ghdag#8339 AC5."""
    assert supports_capability("agy", "resume") is True


def test_agy_accepts_text_only_preset() -> None:
    """Refs sumipan/ghdag#8298 AC14."""
    _validate_permission_for_engine("agy", TEXT_ONLY)
    with pytest.raises(NotImplementedError):
        _validate_permission_for_engine(
            "agy",
            Permission(allowed_tools=("Bash",)),
        )
