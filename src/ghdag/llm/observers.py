"""Call observers invoked after each LLM candidate attempt (issue #9685)."""

from __future__ import annotations

import importlib
import logging
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ghdag.core.exceptions import ConfigError
from ghdag.core.models.metrics import QuotaWindow
from ghdag.core.ports.quota import QuotaCallPort

if TYPE_CHECKING:
    from ghdag.llm.engines import LLMResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallObservation:
    engine: str
    model: str | None
    result: LLMResult
    windows: tuple[QuotaWindow, ...]
    quota_gate: QuotaCallPort


CallObserver = Callable[[CallObservation], None]


def load_call_observers(names: Sequence[str]) -> tuple[CallObserver, ...]:
    """Resolve ``module:callable`` names to callables in listed order."""
    if not names:
        return ()

    cwd = str(Path.cwd())
    path_added = False
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
        path_added = True

    observers: list[CallObserver] = []
    try:
        for name in names:
            if name.count(":") != 1:
                raise ConfigError(
                    f"Invalid call observer name {name!r}",
                    code="CALL_OBSERVER_IMPORT_FAILED",
                    hint=(
                        "check call_observers names in .ghdag/config.yml and that "
                        "each module is importable from the current working directory"
                    ),
                )
            module_name, attr_name = name.split(":", 1)
            if not module_name or not attr_name:
                raise ConfigError(
                    f"Invalid call observer name {name!r}",
                    code="CALL_OBSERVER_IMPORT_FAILED",
                    hint=(
                        "check call_observers names in .ghdag/config.yml and that "
                        "each module is importable from the current working directory"
                    ),
                )
            try:
                module = importlib.import_module(module_name)
                target = getattr(module, attr_name)
            except Exception as exc:
                raise ConfigError(
                    f"Failed to import call observer {name!r}: {exc}",
                    code="CALL_OBSERVER_IMPORT_FAILED",
                    hint=(
                        "check call_observers names in .ghdag/config.yml and that "
                        "each module is importable from the current working directory"
                    ),
                ) from exc
            if not callable(target):
                raise ConfigError(
                    f"Call observer {name!r} is not callable",
                    code="CALL_OBSERVER_IMPORT_FAILED",
                    hint=(
                        "check call_observers names in .ghdag/config.yml and that "
                        "each module is importable from the current working directory"
                    ),
                )
            observers.append(target)
    finally:
        if path_added and cwd in sys.path:
            sys.path.remove(cwd)

    return tuple(observers)


def notify_call_observers(
    observers: Sequence[CallObserver],
    event: CallObservation,
    *,
    observer_names: Sequence[str] | None = None,
) -> None:
    """Invoke observers in order; log and continue on failure."""
    names = observer_names if observer_names is not None else [None] * len(observers)
    for index, observer in enumerate(observers):
        label = names[index] if index < len(names) else None
        try:
            observer(event)
        except Exception as exc:
            logger.warning(
                "call observer %s failed: %s; fix or remove the observer in observer_modules",
                label or observer,
                exc,
            )
