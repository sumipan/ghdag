"""Shared argparse converters for numeric options."""

from __future__ import annotations

import argparse
import math
from collections.abc import Callable


def number_at_least(
    kind: type[int] | type[float], minimum: int | float
) -> Callable[[str], int | float]:
    """Return an argparse ``type=`` converter accepting numbers ``>= minimum``.

    ``kind`` is ``int`` or ``float``. Non-numeric text, ``nan`` and ``inf``
    (float only; ``int`` rejects them as not an integer) and values below
    ``minimum`` raise ``argparse.ArgumentTypeError``.
    """
    label = "an integer" if kind is int else "a number"

    def convert(text: str) -> int | float:
        try:
            value = kind(text)
        except (ValueError, OverflowError):
            raise argparse.ArgumentTypeError(
                f"invalid value {text!r}: expected {label} >= {minimum}"
            ) from None
        if isinstance(value, float) and not math.isfinite(value):
            raise argparse.ArgumentTypeError(
                f"invalid value {text!r}: expected a finite number >= {minimum}"
            )
        if value < minimum:
            raise argparse.ArgumentTypeError(
                f"invalid value {text!r}: must be >= {minimum}"
            )
        return value

    convert.__name__ = kind.__name__
    return convert
