"""Shared pytest fixtures."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """Undo root logger changes a test made (for example via ``main()``).

    Handlers left behind by an in-process CLI call can point at a stream that
    ``capsys`` has already closed, which breaks later tests that log.
    The removed handlers are not closed: their streams are owned by capsys.
    """
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
