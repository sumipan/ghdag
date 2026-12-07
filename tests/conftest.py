"""Shared urllib fakes for GitHubClient unit tests (nexus #8987)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

import ghdag.github_client as gc_mod

_DEFAULT_RATE_HEADERS = {
    "X-RateLimit-Remaining": "5000",
    "X-RateLimit-Limit": "5000",
    "X-RateLimit-Reset": "0",
}


class GitHubHttp:
    """Queue ``urllib.request.urlopen`` responses for GitHubClient tests."""

    def __init__(self) -> None:
        self.requests: list[urllib.request.Request] = []
        self._queue: list[Any] = []

    def enqueue(
        self,
        body: Any = None,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        hdrs = {**_DEFAULT_RATE_HEADERS, **(headers or {})}
        if status >= 300:
            self._queue.append(("error", status, body, hdrs))
            return
        self._queue.append(("ok", body, hdrs))

    def enqueue_raise(self, exc: BaseException) -> None:
        self._queue.append(exc)

    @staticmethod
    def _message(headers: dict[str, str]) -> Message:
        msg = Message()
        for key, value in headers.items():
            msg[key] = value
        return msg

    @staticmethod
    def _body_bytes(body: Any) -> bytes:
        if body is None:
            return b""
        if isinstance(body, bytes):
            return body
        return json.dumps(body).encode("utf-8")

    def _urlopen(self, req: urllib.request.Request, timeout: float = 120) -> Any:
        self.requests.append(req)
        if not self._queue:
            raise AssertionError("github_http response queue is empty")
        item = self._queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        kind = item[0]
        if kind == "error":
            _, status, body, hdrs = item
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=status,
                msg="error",
                hdrs=self._message(hdrs),
                fp=io.BytesIO(self._body_bytes(body)),
            )

        _, body, hdrs = item
        data = self._body_bytes(body)

        class _Resp:
            def __init__(self, payload: bytes, message: Message) -> None:
                self._payload = payload
                self.headers = message

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: object) -> None:
                pass

        return _Resp(data, self._message(hdrs))


@pytest.fixture
def github_http(monkeypatch: pytest.MonkeyPatch) -> GitHubHttp:
    helper = GitHubHttp()
    monkeypatch.setattr(gc_mod.urllib.request, "urlopen", helper._urlopen)
    return helper
