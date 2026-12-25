"""Language packs for user-facing state labels, UI strings and question suffixes.

ghdag ships only the English pack (:data:`EN`). Hosts may supply another pack
as a YAML file at ``.ghdag/language.yml`` (or ``language`` in ``.ghdag/config.yml``)::

    state_labels:
      pending_deps: ...
      ...
    ui:
      page_size_option: "{n} rows"
      ...
    question_suffixes:   # optional
      extra: ["..."]

``state_labels`` and ``ui`` are required and must list exactly the keys in
:data:`STATE_IDS` / :data:`UI_KEYS` with non-empty string values.

``question_suffixes`` is optional. Its only key ``extra`` lists non-empty
strings that, in addition to the built-in ASCII ``?``, mark a line as a
question when classifying engine failures (see
:func:`ghdag.llm.adapters.failure_classification.looks_like_question`).
Omitting the section is the same as ``extra: []``; :data:`EN` adds nothing.

CLI, log and exception messages are not part of the pack.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from ghdag.core.exceptions import GhdagError

__all__ = [
    "STATE_IDS",
    "UI_KEYS",
    "LanguagePack",
    "EN",
    "load_language_pack",
    "get_language_pack",
]

STATE_IDS: tuple[str, ...] = (
    "pending_deps",
    "pending_run",
    "running",
    "deferred",
    "ok",
    "fail",
    "rejected",
    "empty",
    "engine_error",
    "unknown",
)

UI_KEYS: tuple[str, ...] = (
    "page_size_option",
    "tab_tasks",
    "tab_bursts",
    "col_time_tree",
    "col_state",
    "col_engine_model",
    "col_label",
    "empty_tasks",
    "col_count",
    "col_last_seen",
    "empty_bursts",
    "confirm_stop",
)

_SECTIONS: dict[str, tuple[str, ...]] = {
    "state_labels": STATE_IDS,
    "ui": UI_KEYS,
}

_QUESTION_SUFFIXES = "question_suffixes"
_QUESTION_SUFFIXES_KEYS: tuple[str, ...] = ("extra",)
_OPTIONAL_SECTIONS: tuple[str, ...] = (_QUESTION_SUFFIXES,)
LANGUAGE_PACK_KEYS: tuple[str, ...] = (*_SECTIONS, *_OPTIONAL_SECTIONS)
_README_HINT = "see 'Language pack (language.yml)' in the README"
_INVALID_HINT = (
    "provide a YAML mapping with required sections 'state_labels' and 'ui' "
    f"(and optional 'question_suffixes'); {_README_HINT}"
)


def _freeze(mapping: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class LanguagePack:
    """State labels (keyed by :data:`STATE_IDS`), UI strings (keyed by :data:`UI_KEYS`)
    and extra question suffixes (added to the built-in ASCII ``?``)."""

    state_labels: Mapping[str, str] = field(default_factory=dict)
    ui: Mapping[str, str] = field(default_factory=dict)
    question_suffixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "state_labels", _freeze(self.state_labels))
        object.__setattr__(self, "ui", _freeze(self.ui))


EN = LanguagePack(
    state_labels={
        "pending_deps": "Pending (waiting on deps)",
        "pending_run": "Pending (ready)",
        "running": "Running",
        "deferred": "Deferred",
        "ok": "Done (success)",
        "fail": "Done (failed)",
        "rejected": "Done (REJECTED)",
        "empty": "Done (EMPTY_RESULT)",
        "engine_error": "Done (ENGINE_ERROR)",
        "unknown": "Done (other)",
    },
    ui={
        "page_size_option": "{n} rows",
        "tab_tasks": "Tasks",
        "tab_bursts": "Bursts",
        "col_time_tree": "Time / Tree",
        "col_state": "State",
        "col_engine_model": "Engine / Model",
        "col_label": "Label",
        "empty_tasks": "No tasks",
        "col_count": "Count",
        "col_last_seen": "Last seen",
        "empty_bursts": "No burst data",
        "confirm_stop": "Force-stop the agent process?",
    },
)


def _validate(data: Any, source: Path) -> LanguagePack:
    if not isinstance(data, dict):
        raise GhdagError(
            f"language pack {source}: top level must be a mapping with keys "
            f"{', '.join(_SECTIONS)}",
            code="LANGUAGE_PACK_INVALID",
            hint=_INVALID_HINT,
        )
    problems: list[str] = []
    unknown: list[str] = []
    missing_top = [k for k in _SECTIONS if k not in data]
    extra_top = sorted(
        str(k) for k in data if k not in LANGUAGE_PACK_KEYS
    )
    if missing_top:
        problems.append(f"missing top-level keys: {', '.join(missing_top)}")
    if extra_top:
        problems.append(f"unknown top-level keys: {', '.join(extra_top)}")
        unknown.append(f"top level: {', '.join(LANGUAGE_PACK_KEYS)}")

    sections: dict[str, dict[str, str]] = {}
    for name, expected in _SECTIONS.items():
        if name not in data:
            continue
        section = data[name]
        if not isinstance(section, dict):
            problems.append(f"{name} must be a mapping")
            continue
        missing = [k for k in expected if k not in section]
        extra = sorted(str(k) for k in section if k not in expected)
        invalid = [
            k
            for k in expected
            if k in section and (not isinstance(section[k], str) or not section[k])
        ]
        if missing:
            problems.append(f"{name}: missing keys: {', '.join(missing)}")
        if extra:
            problems.append(f"{name}: unknown keys: {', '.join(extra)}")
            unknown.append(f"{name}: {', '.join(expected)}")
        if invalid:
            problems.append(
                f"{name}: values must be non-empty strings: {', '.join(invalid)}"
            )
        sections[name] = section

    question_suffixes: tuple[str, ...] = ()
    if _QUESTION_SUFFIXES in data:
        question_suffixes = _validate_question_suffixes(
            data[_QUESTION_SUFFIXES], problems, unknown
        )

    if problems:
        if len(unknown) == len(problems):
            raise GhdagError(
                f"invalid language pack {source}: " + "; ".join(problems),
                code="LANGUAGE_PACK_UNKNOWN_KEY",
                hint="Allowed keys: " + "; ".join(unknown),
            )
        raise GhdagError(
            f"invalid language pack {source}: " + "; ".join(problems),
            code="LANGUAGE_PACK_INVALID",
            hint=_INVALID_HINT,
        )
    return LanguagePack(
        state_labels=sections["state_labels"],
        ui=sections["ui"],
        question_suffixes=question_suffixes,
    )


def _validate_question_suffixes(
    section: Any, problems: list[str], unknown: list[str]
) -> tuple[str, ...]:
    name = _QUESTION_SUFFIXES
    if not isinstance(section, dict):
        problems.append(f"{name} must be a mapping")
        return ()
    missing = [k for k in _QUESTION_SUFFIXES_KEYS if k not in section]
    extra = sorted(str(k) for k in section if k not in _QUESTION_SUFFIXES_KEYS)
    if missing:
        problems.append(f"{name}: missing keys: {', '.join(missing)}")
    if extra:
        problems.append(f"{name}: unknown keys: {', '.join(extra)}")
        unknown.append(f"{name}: {', '.join(_QUESTION_SUFFIXES_KEYS)}")
    if "extra" not in section:
        return ()
    values = section["extra"]
    if not isinstance(values, list):
        problems.append(f"{name}: extra must be a list")
        return ()
    if any(not isinstance(v, str) or not v for v in values):
        problems.append(f"{name}: extra values must be non-empty strings")
        return ()
    return tuple(values)


def load_language_pack(path: str | Path) -> LanguagePack:
    """Load and validate a language pack YAML file.

    Raises :class:`GhdagError` with ``code="LANGUAGE_PACK_UNREADABLE"`` when
    the file is missing, unreadable, or not valid YAML;
    ``code="LANGUAGE_PACK_UNKNOWN_KEY"`` when the only validation problems are
    unknown keys; or ``code="LANGUAGE_PACK_INVALID"`` when the structure or
    values do not match :data:`STATE_IDS`, :data:`UI_KEYS`, or
    ``question_suffixes``.
    """
    source = Path(path)
    unreadable_hint = (
        f"ensure {source} is a readable UTF-8 YAML file "
        "(selected via .ghdag/language.yml or the 'language' key of .ghdag/config.yml)"
    )
    try:
        text = source.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise GhdagError(
            f"language pack {source} is not valid UTF-8: {exc}",
            code="LANGUAGE_PACK_UNREADABLE",
            hint=unreadable_hint,
        ) from exc
    except OSError as exc:
        raise GhdagError(
            f"cannot read language pack {source}: {exc}",
            code="LANGUAGE_PACK_UNREADABLE",
            hint=unreadable_hint,
        ) from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise GhdagError(
            f"invalid YAML in language pack {source}: {exc}",
            code="LANGUAGE_PACK_UNREADABLE",
            hint=unreadable_hint,
        ) from exc
    return _validate(data, source)


@functools.cache
def get_language_pack() -> LanguagePack:
    """Return the active language pack (``language`` in ``.ghdag/`` or :data:`EN`).

    The result is cached for the process; call ``get_language_pack.cache_clear()``
    to reload.
    """
    from ghdag.config.project import resolve_settings

    path = resolve_settings().language_pack
    if path:
        return load_language_pack(path)
    return EN
