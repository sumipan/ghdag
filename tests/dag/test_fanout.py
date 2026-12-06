"""Unit tests for dag/fanout.py — parse_fanout_spec, build_child_* functions."""

from __future__ import annotations

import json

import pytest

from ghdag.dag.fanout import (
    FanoutError,
    build_child_jsonl_record,
    parse_fanout_spec,
)


class TestParseFanoutSpec:
    def test_none_path_returns_none(self):
        assert parse_fanout_spec(None) is None

    def test_nonexistent_file_returns_none(self):
        assert parse_fanout_spec("/tmp/__nonexistent_ghdag_test__.md") is None

    def test_plain_output_returns_none(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text("Just normal output\nNo YAML here\n")
        assert parse_fanout_spec(str(f)) is None

    def test_legacy_yaml_anchor_returns_none(self, tmp_path) -> None:
        """Refs sumipan/ghdag#7698 AC3."""
        f = tmp_path / "result.md"
        f.write_text(
            "---\nghdag_fanout:\n  children:\n    - id: a\n      command: echo 1\n"
        )
        assert parse_fanout_spec(str(f)) is None

    def test_duplicate_child_ids_raises_fanout_error(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: dup\n    command: echo 1\n"
            "  - id: dup\n    command: echo 2\n```\n",
        )
        with pytest.raises(FanoutError, match="[Dd]uplicate") as exc_info:
            parse_fanout_spec(str(f))
        from ghdag.core.exceptions import ConfigError

        err = exc_info.value
        assert isinstance(err, ConfigError)
        assert err.code == "FANOUT_INVALID"
        assert err.hint is not None

    def test_t5_child_id_is_separator_itself_raises(self, tmp_path):
        """T5: child.id = '--fo--' → ValueError (separator itself)."""
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            '  - id: "--fo--"\n    command: echo 1\n```\n',
        )
        with pytest.raises(FanoutError, match="--fo--"):
            parse_fanout_spec(str(f))

    def test_child_id_not_string_raises(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: 1\n    command: echo 1\n```\n",
        )
        with pytest.raises(FanoutError, match="id"):
            parse_fanout_spec(str(f))

    def test_prompt_child_rejects_argv_engine(self, tmp_path):
        """Refs sumipan/ghdag#8976 AC6."""
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: a\n    engine: shell\n    prompt: do a\n```\n",
        )
        with pytest.raises(FanoutError, match="shell"):
            parse_fanout_spec(str(f))


BLOCK_FANOUT_OK = """\
Done.

```ghdag
status: ok
children:
  - id: a
    prompt: do a
  - id: b
    prompt: do b
    depends: [a]
```
"""


class TestReplyBlockFanout:
    """Fan-out via reply block children (#6249)."""

    def test_block_children_parsed_with_depends(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(BLOCK_FANOUT_OK)
        spec = parse_fanout_spec(str(f))
        assert spec is not None
        assert len(spec.children) == 2
        assert spec.children[1].depends == ("a",)

    def test_missing_prompt_and_command_raises(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n  - id: a\n```\n",
        )
        with pytest.raises(FanoutError) as exc_info:
            parse_fanout_spec(str(f))
        assert exc_info.value.code == "FANOUT_INVALID"
        hint = exc_info.value.hint or ""
        assert "prompt" in hint and "command" in hint

    def test_prompt_and_command_both_raises(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: a\n    prompt: x\n    command: y\n```\n",
        )
        with pytest.raises(FanoutError):
            parse_fanout_spec(str(f))

    def test_unknown_engine_hint_lists_engines(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: a\n    prompt: x\n    engine: nope\n```\n",
        )
        with pytest.raises(FanoutError) as exc_info:
            parse_fanout_spec(str(f))
        assert "claude" in (exc_info.value.hint or "")

    def test_command_child_rejects_permission(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: a\n    command: echo x\n    permission: text_only\n```\n",
        )
        with pytest.raises(FanoutError):
            parse_fanout_spec(str(f))

    def test_unknown_depends_id_in_hint(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "```ghdag\nstatus: ok\nchildren:\n"
            "  - id: a\n    prompt: x\n    depends: [zzz]\n```\n",
        )
        with pytest.raises(FanoutError) as exc_info:
            parse_fanout_spec(str(f))
        assert "zzz" in (exc_info.value.hint or "")

    def test_reply_block_without_children_does_not_fall_back_to_legacy(self, tmp_path):
        f = tmp_path / "result.md"
        f.write_text(
            "---\nghdag_fanout:\n  children:\n"
            "    - id: legacy\n      command: echo legacy\n"
            "```ghdag\nstatus: ok\n```\n",
        )

        assert parse_fanout_spec(str(f)) is None


class TestBuildChildJsonlRecord:

    def test_is_valid_json(self):
        line = build_child_jsonl_record("x--fo--y", "echo hello")
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
