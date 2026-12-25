"""Parsers for engine/model detection and token count extraction."""

from __future__ import annotations

import shlex

from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec
from ghdag.core.parsers import parse_token_usage_json

__all__ = ["numeric_or_zero", "parse_engine_model", "parse_token_usage_json"]


def parse_engine_model(command: str) -> tuple[str | None, str | None]:
    """Extract engine and model from a command string. Returns (None, None) if undeterminable.

    Also detects the cat-pipe form (e.g. cat order.md | claude -p ...) and tokens after a pipe.
    Tokens matching the set of spec.cli are searched left to right, so no hard-coded _KNOWN_ENGINES is needed.
    """
    if not command:
        return None, None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None, None

    cli_to_spec: dict[str, EngineSpec] = {}
    for spec in ENGINE_SPECS.values():
        cli_to_spec[spec.cli] = spec
        for alias in spec.cli_aliases:
            cli_to_spec.setdefault(alias, spec)
    engine_idx = next(
        (i for i, tok in enumerate(tokens) if tok in cli_to_spec),
        None,
    )
    if engine_idx is None:
        return None, None

    spec = cli_to_spec[tokens[engine_idx]]
    model = None
    if spec.model_flag:
        for i in range(engine_idx + 1, len(tokens) - 1):
            if tokens[i] == spec.model_flag:
                model = tokens[i + 1]
                break
    return spec.name, model


def numeric_or_zero(value: object) -> float:
    """Return ``value`` as a float when numeric, otherwise ``0.0``."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0
