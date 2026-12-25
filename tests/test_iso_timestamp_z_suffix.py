"""A trailing ``Z`` and ``+00:00`` are accepted alike and give the same instant."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import pytest

from ghdag.cli.main import main
from ghdag.core.reply_block import ReplyBlock
from ghdag.dag import (
    NodeState,
    ReplyBlockError,
    split_reply_block,
)
from ghdag.dag._util import WaitReplyParseError, WaitReplySignal, parse_wait_reply_signal
from ghdag.llm.adapters.claude_json import ClaudeJsonAdapter
from ghdag.llm.adapters.codex import CodexAdapter

INSTANT = datetime(2026, 1, 1, tzinfo=timezone.utc)
FORMS = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00"]


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _reply(after: str) -> str:
    return f'text\n```ghdag\nstatus: wait_quota\nengines: [claude]\nafter: "{after}"\n```\n'


@pytest.mark.parametrize("ts", FORMS)
def test_split_reply_block(ts):
    _, block = split_reply_block(_reply(ts))
    assert isinstance(block, ReplyBlock)


def test_split_reply_block_invalid():
    with pytest.raises(ReplyBlockError):
        split_reply_block(_reply("not-a-date"))


@pytest.mark.parametrize("ts", FORMS)
def test_parse_wait_reply_signal(ts):
    sig = parse_wait_reply_signal(_reply(ts), known_engines=frozenset({"claude"}))
    assert isinstance(sig, WaitReplySignal)
    assert sig.kind == "quota"
    assert sig.after == INSTANT


def test_parse_wait_reply_signal_invalid():
    res = parse_wait_reply_signal(_reply("not-a-date"), known_engines=frozenset({"claude"}))
    assert isinstance(res, WaitReplyParseError)


def _claude(ts: str):
    payload = {"is_error": True, "result": f"quota exhausted, resets at {ts}"}
    return ClaudeJsonAdapter().extract_error(json.dumps(payload).encode(), b"")


def _codex(ts: str):
    payload = {"type": "error", "message": f"quota exhausted, resets at {ts}"}
    return CodexAdapter().extract_error(json.dumps(payload).encode(), b"")


@pytest.mark.parametrize("extract", [_claude, _codex])
@pytest.mark.parametrize("ts", FORMS)
def test_adapter_resume_at(extract, ts):
    err = extract(ts)
    assert err is not None
    assert err.resume_at == INSTANT


@pytest.mark.parametrize("extract", [_claude, _codex])
def test_adapter_resume_at_fallback(extract):
    before = datetime.now(timezone.utc)
    err = extract("2026-13-45T99:99:99Z")
    assert err is not None
    assert err.resume_at is not None
    assert err.resume_at >= before


def _node_state(tmp_path, now: float, until: str) -> NodeState:
    data = {"nodes": {"n1": {"until": until, "at": until, "stderr_tail": "x"}}}
    (tmp_path / "node-unreachable.json").write_text(json.dumps(data))
    return NodeState(tmp_path, lambda: now, tmp_path / "audit.jsonl")


@pytest.mark.parametrize("ts", FORMS)
def test_node_state_until(tmp_path, ts):
    t = INSTANT.timestamp()
    assert "n1" in _node_state(tmp_path, t - 1, ts).excluded()
    assert "n1" not in _node_state(tmp_path, t + 1, ts).excluded()


def test_node_state_until_invalid(tmp_path):
    t = INSTANT.timestamp()
    assert "n1" not in _node_state(tmp_path, t - 1, "not-a-date").excluded()


def _report(tmp_path, observed: str, resume: str):
    return main(
        [
            "quota", "report", "claude", "--status", "paused",
            "--observed-at", observed, "--resume-at", resume,
            "--state-dir", str(tmp_path),
        ]
    )  # fmt: skip


@pytest.mark.parametrize("ts", FORMS)
def test_quota_report(tmp_path, capsys, ts):
    try:
        _report(tmp_path, ts, ts)
    except SystemExit as e:
        assert not e.code
    out = capsys.readouterr().out.strip().splitlines()[-1]
    data = json.loads(out)
    assert datetime.fromisoformat(data["observed_at"]) == INSTANT
    assert datetime.fromisoformat(data["resume_at"]) == INSTANT


def test_quota_report_invalid(tmp_path, capsys):
    with pytest.raises(SystemExit) as ei:
        _report(tmp_path, "not-a-date", "2026-01-01T00:00:00Z")
    assert ei.value.code
    assert "error[QUOTA_INVALID_INPUT]" in capsys.readouterr().err
