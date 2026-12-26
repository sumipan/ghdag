from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from ghdag.core.models.metrics import FailureClass, TokenUsage
from ghdag.core.ports.output import EngineErrorKind
from ghdag.core.result_text import empty_result_is_failure, is_empty_result_text
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.failure_classification import classify_common_failure

_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "cli_output" / "codex"
_HEADER_RE = re.compile(
    r"^capture-date=\S+ cli=codex version=\S+ exit=\d+$"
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
def adapter():
    return get_output_adapter("codex")


def test_success_fixture(adapter) -> None:
    returncode, stdout, stderr = _load_fixture("success")
    assert returncode == 0
    assert adapter.extract_result_text(stdout, stderr) == b"phase one"
    assert adapter.extract_token_usage(stdout, stderr) == TokenUsage(
        token_count=18798,
        input_tokens=6760,
        output_tokens=6,
        cache_read_tokens=12032,
        cache_creation_tokens=0,
        token_count_version=2,
    )
    assert adapter.extract_error(stdout, stderr) is None
    assert classify_common_failure("codex", stdout, stderr, returncode=returncode) is None
    assert adapter.classify_failure(returncode, stdout, stderr) is None


def test_unknown_model_fixture(adapter) -> None:
    returncode, stdout, stderr = _load_fixture("unknown_model")
    assert returncode == 1
    cls = classify_common_failure("codex", stdout, stderr, returncode=returncode)
    assert cls is FailureClass.REJECTED
    assert adapter.classify_failure(returncode, stdout, stderr) is FailureClass.REJECTED
    assert cls not in (
        FailureClass.AUTH,
        FailureClass.QUOTA_EXHAUSTED,
        FailureClass.ENGINE_ERROR,
        FailureClass.TIMEOUT,
    )
    assert cls.cause == "permanent"
    error = adapter.extract_error(stdout, stderr)
    assert error is not None
    assert error.kind not in (
        EngineErrorKind.AUTH,
        EngineErrorKind.QUOTA_EXHAUSTED,
        EngineErrorKind.RATE_LIMIT,
        EngineErrorKind.CAPACITY,
    )
    assert error.retryable is False
    assert "ghdag-fixture-unknown-model-000" in error.message
    assert adapter.extract_result_text(stdout, stderr) == b""


def test_truncated_fixture(adapter) -> None:
    returncode, stdout, stderr = _load_fixture("truncated")
    assert returncode == 0
    assert b"turn.completed" not in stdout
    with pytest.raises(ValueError):
        json.loads(stdout.decode("utf-8").splitlines()[-1])
    assert adapter.extract_result_text(stdout, stderr) == b""
    assert adapter.extract_token_usage(stdout, stderr) is None
    assert adapter.extract_error(stdout, stderr) is None
    assert adapter.classify_failure(returncode, stdout, stderr) is None
    assert is_empty_result_text("")
    assert empty_result_is_failure("codex")
