"""Completeness check of an object against a Protocol (one owner of the message)."""

from __future__ import annotations

import difflib
import inspect

from ghdag.core.exceptions import ConfigError

__all__ = ["protocol_methods", "require_methods"]


def protocol_methods(protocol: type) -> tuple[str, ...]:
    """Public method names defined in the body of *protocol*, in definition order."""
    return tuple(
        name
        for name, value in vars(protocol).items()
        if not name.startswith("_") and inspect.isfunction(value)
    )


def _qualified_name(target: object) -> str:
    cls = target if isinstance(target, type) else type(target)
    return f"{cls.__module__}.{cls.__qualname__}"


def _is_callable_attr(target: object, name: str) -> bool:
    return callable(getattr(target, name, None))


def require_methods(
    target: object,
    protocol: type,
    *,
    kind: str,
    code: str,
    hint: str,
) -> None:
    """Raise ConfigError(code) when *target* lacks a method of *protocol*.

    *target* is a class or an instance. A method is missing when the attribute
    is absent or not callable.
    """
    missing = [name for name in protocol_methods(protocol) if not _is_callable_attr(target, name)]
    if not missing:
        return
    candidates = [
        name
        for name in dir(target)
        if not name.startswith("_") and name not in missing and _is_callable_attr(target, name)
    ]
    suggestions: list[str] = []
    for name in missing:
        close = difflib.get_close_matches(name, candidates, n=1, cutoff=0.8)
        if close:
            suggestions.append(f"did you mean {close[0]} for {name}?")
    message = f"{kind} {_qualified_name(target)} is missing methods: {', '.join(missing)}"
    if suggestions:
        message += f" ({'; '.join(suggestions)})"
    raise ConfigError(message, code=code, hint=hint)
