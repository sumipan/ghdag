from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from ghdag.core.models.metrics import FailureClass
from ghdag.llm.adapters import extract_final_text
from ghdag.llm.adapters.cursor_stream import (
    CursorStreamAdapter,
    parse_cursor_result_payload,
    reconstruct_assistant_turns,
)
from ghdag.llm.adapters.failure_classification import classify_common_failure

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cli_output" / "cursor"
_HEADER_RE = re.compile(
    r"^capture-date=\S+ cli=cursor-agent version=\S+ exit=\d+$"
)
_BODY_RE = re.compile(
    r"\A--- stdout ---\n(.*)\n--- stderr ---\n(.*)\Z",
    re.DOTALL,
)
_SENSITIVE_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:work|home|Users)(?:/|\Z)"
    r"|[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
    r"|(?:sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{20,})"
)
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _git_untracked_paths() -> set[str]:
    porcelain = subprocess.run(
        ["git", "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
    ).stdout
    return {line[3:].strip() for line in porcelain.splitlines() if line.startswith("??")}


def _load_fixture(name: str) -> tuple[int, bytes, bytes]:
    text = (_FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    lines = text.splitlines()
    assert _HEADER_RE.match(lines[0]), lines[0]
    exit_code = int(lines[0].rsplit("exit=", 1)[1])
    body = "\n".join(lines[1:]) + "\n"
    match = _BODY_RE.match(body)
    assert match is not None
    # Avoid secrets and absolute paths in committed fixture bodies.
    combined = match.group(1) + match.group(2)
    assert _SENSITIVE_RE.search(combined) is None
    return exit_code, match.group(1).encode("utf-8"), match.group(2).encode("utf-8")


@pytest.fixture(scope="module", autouse=True)
def fixture_files_leave_git_clean() -> None:
    untracked_before = _git_untracked_paths()
    yield
    new_untracked = _git_untracked_paths() - untracked_before
    assert not new_untracked, "\n".join(sorted(new_untracked))


@pytest.fixture(scope="module")
def adapter() -> CursorStreamAdapter:
    return CursorStreamAdapter()


def test_success_fixture(adapter: CursorStreamAdapter) -> None:
    returncode, stdout, stderr = _load_fixture("success")
    body = reconstruct_assistant_turns(stdout)
    assert body == "phase one\n\n\nfixture ok"
    assert adapter.extract_result_text(stdout, stderr) == body.encode("utf-8")
    assert extract_final_text(adapter, stdout, stderr) == b"fixture ok"
    payload = parse_cursor_result_payload(stdout)
    assert payload is not None
    assert payload.get("subtype") == "success"
    assert payload.get("is_error") is False
    assert payload.get("result") == "phase one\nfixture ok"
    assert adapter.extract_error(stdout, stderr) is None
    assert classify_common_failure("cursor", stdout, stderr, returncode=returncode) is None
    assert returncode == 0


def test_unknown_model_fixture(adapter: CursorStreamAdapter) -> None:
    returncode, stdout, stderr = _load_fixture("unknown_model")
    assert stdout == b""
    assert b"Cannot use this model:" in stderr
    assert b"Available models:" in stderr
    assert reconstruct_assistant_turns(stdout) is None
    assert adapter.extract_result_text(stdout, stderr) == b""
    assert extract_final_text(adapter, stdout, stderr) is None
    assert parse_cursor_result_payload(stdout) is None
    assert adapter.extract_error(stdout, stderr) is None
    assert (
        classify_common_failure("cursor", stdout, stderr, returncode=returncode)
        is FailureClass.REJECTED
    )
    assert returncode != 0


def test_truncated_fixture(adapter: CursorStreamAdapter) -> None:
    returncode, stdout, stderr = _load_fixture("truncated")
    assert parse_cursor_result_payload(stdout) is None
    assert b'"type":"result"' not in stdout
    body = reconstruct_assistant_turns(stdout)
    assert body == "phase one.\n"
    assert adapter.extract_result_text(stdout, stderr) == b"phase one.\n"
    assert extract_final_text(adapter, stdout, stderr) is None
    assert adapter.extract_error(stdout, stderr) is None
    assert classify_common_failure("cursor", stdout, stderr, returncode=returncode) is None
    assert returncode != 0
