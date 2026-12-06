"""Tests for CodexAdapter — Issue #2442."""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timezone

import pytest

from ghdag.core.command import build_llm_cmd
from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.claude_json import ClaudeJsonAdapter
from ghdag.llm.adapters.codex import CodexAdapter


class TestCodexAdapterExtractText:

    def test_extract_text_ignores_non_agent_message(self):
        """Non-agent_message item types are ignored."""
        jsonl = "\n".join([
            json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "Thinking..."}}),
            json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Answer"}}),
        ])
        adapter = CodexAdapter()
        result = adapter.extract_result_text(jsonl.encode(), b"")
        assert result == b"Answer"


class TestClaudeJsonAdapterExtractQuotaWindows:

    def test_uses_last_rate_limit_event_line(self):
        """Refs #6717 — later rate_limit_event wins."""
        later_five = 1794667300
        lines = [
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "unifiedWindows": {
                            "five_hour": {
                                "utilization": 0.1,
                                "resetsAt": 1,
                            },
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "unifiedWindows": {
                            "five_hour": {
                                "utilization": 0.5,
                                "resetsAt": later_five,
                            },
                        },
                    },
                }
            ),
        ]
        windows = ClaudeJsonAdapter().extract_quota_windows(
            "\n".join(lines).encode(),
            b"",
        )
        assert len(windows) == 1
        assert windows[0].used_percent == 50.0
        assert windows[0].resets_at == datetime.fromtimestamp(later_five, tz=timezone.utc)

    def test_drops_invalid_windows_and_keeps_valid_one(self):
        """Refs #6717 — invalid utilization or resetsAt are skipped."""
        payload = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "five_hour": {"utilization": 1.5, "resetsAt": 1794667200},
                    "seven_day": {"utilization": 0.2, "resetsAt": "not-an-int"},
                },
            },
        }
        extra_valid = {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "unifiedWindows": {
                    "five_hour": {"utilization": 1.5, "resetsAt": 1794667200},
                    "seven_day": {"utilization": 0.25, "resetsAt": 1794682800},
                },
            },
        }
        windows = ClaudeJsonAdapter().extract_quota_windows(
            json.dumps(extra_valid).encode(),
            b"",
        )
        assert len(windows) == 1
        assert windows[0].window_minutes == 10080
        assert windows[0].used_percent == 25.0
        windows_invalid = ClaudeJsonAdapter().extract_quota_windows(
            json.dumps(payload).encode(),
            b"",
        )
        assert windows_invalid == ()


def test_synthetic_engine_needs_only_spec_and_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refs sumipan/ghdag#8744 AC4 — fake engine via EngineSpec + one adapter module."""
    module_name = "ghdag._test_fake_llm_adapter_8744"

    class FakeAdapter:
        def extract_result_text(self, stdout: bytes, stderr: bytes) -> bytes:
            return b"synthetic-body"

    fake_module = types.ModuleType(module_name)
    fake_module.FakeAdapter = FakeAdapter
    monkeypatch.setitem(sys.modules, module_name, fake_module)

    adapter_ref = f"{module_name}:FakeAdapter"
    monkeypatch.setitem(
        ENGINE_SPECS,
        "fake",
        EngineSpec(
            name="fake",
            cli="fake-cli",
            input_mode=InputMode.STDIN,
            prompt_flag=PromptFlag.FLAG_ONLY,
            prompt_flag_token="-p",
            model_flag="--model",
            default_model="m",
            resume_style="flag",
            output_adapter=adapter_ref,
        ),
    )

    cmd = build_llm_cmd("fake", "m", "p", resume_session_id="s")
    assert cmd == ["fake-cli", "--model", "m", "-p", "--resume", "s"]

    adapter = get_output_adapter("fake")
    assert isinstance(adapter, FakeAdapter)
    assert adapter.extract_result_text(b"x", b"") == b"synthetic-body"
