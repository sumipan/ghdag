"""Wrap prompt text as a single NDJSON user event for stream-json stdin."""

from __future__ import annotations

import json
import sys


def wrap_prompt(text: str) -> str:
    """Return one NDJSON line for engines using --input-format stream-json."""
    return json.dumps(
        {"event": "user", "message": {"content": text}},
        ensure_ascii=False,
    ) + "\n"


def main() -> int:
    sys.stdout.write(wrap_prompt(sys.stdin.read()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
