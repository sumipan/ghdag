"""Tests for ghdag.core.models.workflow StepConfig."""

from __future__ import annotations

import pytest

from ghdag.core.models.workflow import STEP_KEYS, StepConfig
from ghdag.schemas import load_schema


class TestAC1AgentFieldRemoved:

    def test_step_config_engine_keyword_works(self):
        """StepConfig(engine='cursor') → engine is 'cursor'"""
        step = StepConfig(template="t", model="m", engine="cursor")
        assert step.engine == "cursor"

    def test_step_config_default_engine_is_claude(self):
        """StepConfig() → engine is 'claude' (default)"""
        step = StepConfig(template="t", model="m")
        assert step.engine == "claude"

    def test_step_config_agent_keyword_raises_type_error(self):
        """StepConfig(agent='cursor') → TypeError (agent field removed)"""
        with pytest.raises(TypeError):
            StepConfig(template="t", model="m", agent="cursor")  # type: ignore


class TestStepConfigOptionalModel:
    """Issue #6167 — model optional for shell; positional args preserved."""

    def test_template_only_leaves_model_none(self):
        step = StepConfig("t")
        assert step.model is None

    def test_template_and_model_positional(self):
        step = StepConfig("t", "m")
        assert step.model == "m"


def test_skill_name_is_absent_from_step_model_and_schema() -> None:
    """Issue Refs #10022 — step model, STEP_KEYS, and JSON Schema omit skill_name."""
    with pytest.raises(TypeError):
        StepConfig(template="x", skill_name="y")  # type: ignore[call-arg]
    assert "skill_name" not in STEP_KEYS
    schema = load_schema("workflow-config")
    step_props = schema["$defs"]["step"]["properties"]
    assert "skill_name" not in step_props

