"""Shared ``urlopen`` fake for GitHubClient unit tests."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

import ghdag.github_client as gc_mod

_RATE_HEADERS = {"X-RateLimit-Remaining": "5000", "X-RateLimit-Limit": "5000", "X-RateLimit-Reset": "0"}


class _Resp:
    def __init__(self, data: bytes, headers: Message, status: int) -> None:
        self._data, self.headers, self.status = data, headers, status

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *args: object) -> None:
        pass


class FakeGitHubHttp:
    """Replies queued responses to ``urlopen`` calls in order."""

    def __init__(self) -> None:
        self.requests: list[urllib.request.Request] = []
        self._queue: list[Any] = []

    def reply(self, body: object = None, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
        if isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body if isinstance(body, bytes) else b"" if body is None else json.dumps(body).encode()
        msg = Message()
        for key, value in {**_RATE_HEADERS, **(headers or {})}.items():
            msg[key] = value
        self._queue.append((status, data, msg))

    def reply_raise(self, exc: BaseException) -> None:
        """Make the next ``urlopen`` raise ``exc`` (transport faults HTTP replies cannot express)."""
        self._queue.append(exc)

    def sent(self) -> list[tuple[str, str, object]]:
        return [(r.get_method(), r.full_url, json.loads(r.data) if r.data else None) for r in self.requests]

    def _urlopen(self, req: urllib.request.Request, timeout: float = 120) -> _Resp:
        self.requests.append(req)
        if not self._queue:
            raise AssertionError(f"unexpected request: {req.get_method()} {req.full_url}")
        item = self._queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        status, data, msg = item
        if status >= 300:
            raise urllib.error.HTTPError(req.full_url, status, "error", msg, io.BytesIO(data))
        return _Resp(data, msg, status)


@pytest.fixture
def github_http(monkeypatch: pytest.MonkeyPatch) -> FakeGitHubHttp:
    fake = FakeGitHubHttp()
    monkeypatch.setattr(gc_mod.urllib.request, "urlopen", fake._urlopen)
    return fake
