"""Shared pytest fixtures."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ghdag.config.env import MOVED_ENV

# Scrub moved variables at import time: test modules that import ghdag.llm call
# resolve_settings() during collection, before any fixture runs. Tests that check
# the refusal set a variable with monkeypatch inside the test.
for _name in MOVED_ENV:
    os.environ.pop(_name, None)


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


@pytest.fixture
def local_forge_config() -> Callable[[Path, Path], Path]:
    """Return ``write(cwd, root)``: write ``<cwd>/.ghdag/config.yml`` for a local forge."""

    def write(cwd: Path, root: Path) -> Path:
        cfg = cwd / ".ghdag"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config.yml").write_text(
            f"forge: local\nforge_root: {json.dumps(str(root))}\n", encoding="utf-8"
        )
        return root

    return write
