from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from ghdag.core.exceptions import LLMParseError
from ghdag.core.models.metrics import FailureClass
from ghdag.llm.adapters.claude_json import (
    ClaudeJsonAdapter,
    extract_stream_result,
    parse_claude_result_payload,
)
from ghdag.llm.adapters.failure_classification import classify_common_failure

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE_DIR = _REPO_ROOT / "tests" / "fixtures" / "cli_output" / "claude"
_MARKER_STDOUT = "--- stdout ---"
_MARKER_STDERR = "--- stderr ---"
_HEADER_RE = re.compile(
    r"^capture-date=(?P<capture_date>\S+) cli=(?P<cli>\S+) version=(?P<version>.+) exit=(?P<exit>\d+)$"
)
_FORBIDDEN_FIXTURE_RE = re.compile(
    r"(?:ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{80,}|sk-[A-Za-z0-9]{20,}|"
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{20,}|gh[os]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{20,}|"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|/(?:work|home|Users|tmp)(?:/[A-Za-z0-9._-]+)+)"
)
_UNKNOWN_MODEL_BODY = (
    "There's an issue with the selected model (claude-nonexistent-ghdag-fixture-000). "
    "It may not exist or you may not have access to it. Run --model to pick a different model."
)


@dataclass(frozen=True)
class ClaudeFixture:
    name: str
    capture_date: str
    cli: str
    version: str
    exit_code: int
    stdout: bytes
    stderr: bytes


def _load_fixture(path: Path) -> ClaudeFixture:
    text = path.read_text(encoding="utf-8")
    header_line, body = text.split("\n", 1)
    match = _HEADER_RE.match(header_line)
    if match is None:
        raise AssertionError(f"invalid fixture header: {header_line!r}")
    if not body.startswith(f"{_MARKER_STDOUT}\n") or f"\n{_MARKER_STDERR}\n" not in body:
        raise AssertionError(f"fixture missing stdout/stderr markers: {path}")
    stdout_part, stderr = body.split(f"\n{_MARKER_STDERR}\n", 1)
    stdout = stdout_part.removeprefix(f"{_MARKER_STDOUT}\n")
    return ClaudeFixture(
        name=path.name,
        capture_date=match.group("capture_date"),
        cli=match.group("cli"),
        version=match.group("version"),
        exit_code=int(match.group("exit")),
        stdout=stdout.encode("utf-8"),
        stderr=stderr.encode("utf-8"),
    )


@pytest.fixture(name="claude_adapter")
def _claude_adapter() -> ClaudeJsonAdapter:
    return ClaudeJsonAdapter()


@pytest.mark.parametrize(
    "fixture_name",
    ["success.txt", "unknown_model.txt", "truncated.txt"],
)
def test_fixture_header_and_markers(fixture_name: str) -> None:
    fixture = _load_fixture(_FIXTURE_DIR / fixture_name)
    assert fixture.cli == "claude"
    assert fixture.capture_date
    assert fixture.version
    assert fixture.stdout or fixture.stderr or fixture.exit_code != 0


@pytest.mark.parametrize(
    "fixture_name",
    ["success.txt", "unknown_model.txt", "truncated.txt"],
)
def test_fixture_has_no_secrets(fixture_name: str) -> None:
    raw = (_FIXTURE_DIR / fixture_name).read_text(encoding="utf-8")
    # Plugin sources like name@builtin are allowed; skip those tokens.
    scrubbed = re.sub(r"@[A-Za-z0-9_-]+", "", raw)
    assert _FORBIDDEN_FIXTURE_RE.search(scrubbed) is None
    assert "/work/" not in raw and "/home/" not in raw


def test_success_fixture_parsers(claude_adapter: ClaudeJsonAdapter) -> None:
    fixture = _load_fixture(_FIXTURE_DIR / "success.txt")
    assert extract_stream_result(fixture.stdout.decode("utf-8")) == "fixture-ok"
    payload = parse_claude_result_payload(fixture.stdout)
    assert payload is not None
    assert payload.get("result") == "fixture-ok"
    assert payload.get("is_error") is False
    assert claude_adapter.extract_result_text(fixture.stdout, fixture.stderr) == b"fixture-ok"
    assert claude_adapter.extract_error(fixture.stdout, fixture.stderr) is None
    assert (
        classify_common_failure(
            "claude", fixture.stdout, fixture.stderr, returncode=fixture.exit_code
        )
        is None
    )


def test_unknown_model_fixture_parsers(claude_adapter: ClaudeJsonAdapter) -> None:
    fixture = _load_fixture(_FIXTURE_DIR / "unknown_model.txt")
    assert extract_stream_result(fixture.stdout.decode("utf-8")) == _UNKNOWN_MODEL_BODY
    payload = parse_claude_result_payload(fixture.stdout)
    assert payload is not None
    assert payload.get("result") == _UNKNOWN_MODEL_BODY
    assert payload.get("is_error") is True
    assert claude_adapter.extract_result_text(fixture.stdout, fixture.stderr) == (
        _UNKNOWN_MODEL_BODY.encode("utf-8")
    )
    assert claude_adapter.extract_error(fixture.stdout, fixture.stderr) is not None
    assert (
        classify_common_failure(
            "claude", fixture.stdout, fixture.stderr, returncode=fixture.exit_code
        )
        is FailureClass.REJECTED
    )


def test_truncated_fixture_parsers(claude_adapter: ClaudeJsonAdapter) -> None:
    fixture = _load_fixture(_FIXTURE_DIR / "truncated.txt")
    with pytest.raises(LLMParseError, match="no result line"):
        extract_stream_result(fixture.stdout.decode("utf-8"))
    assert parse_claude_result_payload(fixture.stdout) is None
    assert claude_adapter.extract_result_text(fixture.stdout, fixture.stderr) == fixture.stdout
    assert claude_adapter.extract_error(fixture.stdout, fixture.stderr) is None
    assert (
        classify_common_failure(
            "claude", fixture.stdout, fixture.stderr, returncode=fixture.exit_code
        )
        is None
    )


def test_fixture_reader_writes_only_under_tmp_path(tmp_path: Path) -> None:
    before = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert before.returncode == 0
    source = _FIXTURE_DIR / "success.txt"
    copy = tmp_path / "parsed.txt"
    fixture = _load_fixture(source)
    copy.write_bytes(fixture.stdout + fixture.stderr)
    assert copy.read_bytes()
    after = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert after.returncode == 0
    assert after.stdout == before.stdout
