"""Runtime template expand + bash runner for ``render: live`` shell steps.

Usage:
    python -m ghdag.workflow.render <template_path> [key=value ...]

Exit codes:
    0 — bash completed successfully
    2 — undefined template variable / bad args / missing template
    other — bash process exit code
"""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
import string
import subprocess
import sys
import tempfile
from pathlib import Path

from ghdag.core.exceptions import CliUsageError, ConfigError, InputFileNotFoundError
from ghdag.pipeline.order import TemplateVariableError

logger = logging.getLogger(__name__)


def parse_context(args: list[str]) -> dict[str, str]:
    context: dict[str, str] = {}
    for arg in args:
        if "=" not in arg:
            raise ConfigError(
                f"not in key=value form: {arg!r}",
                code="RENDER_CONTEXT_ARG_INVALID",
                hint="pass each template variable as key=value",
            )
        key, value = arg.split("=", 1)
        context[key] = value
    return context


def render_template(template_path: Path, context: dict[str, str]) -> tuple[str, str]:
    """Expand template with string.Template.substitute; return (body, sha12)."""
    if not template_path.exists():
        raise InputFileNotFoundError(
            f"template file not found: {template_path}",
            hint=f"check the template path: {template_path}",
        )
    text = template_path.read_text(encoding="utf-8")
    tmpl = string.Template(text)
    missing = sorted(set(tmpl.get_identifiers()) - set(context))
    if missing:
        raise TemplateVariableError(
            f"template render error ({template_path}): undefined variables: {missing}, "
            f"available keys: {sorted(context)}"
        )
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return tmpl.substitute(context), digest


def build_live_trampoline(template_path: Path | str, context: dict[str, str]) -> str:
    """Build a one-line bash trampoline that re-renders at execution time."""
    path = str(Path(template_path))
    parts = [sys.executable, "-m", "ghdag.workflow.render", path]
    for key, value in context.items():
        parts.append(f"{key}={value}")
    return " ".join(shlex.quote(p) for p in parts)


_USAGE = "python -m ghdag.workflow.render <template_path> [key=value ...]"


def _prepare(args: list[str]) -> tuple[Path, dict[str, str], str, str]:
    if not args:
        raise CliUsageError("a template path is required", hint=f"usage: {_USAGE}")
    template_path = Path(args[0])
    if template_path.exists() and not template_path.is_file():
        raise CliUsageError(
            f"not a regular file: {template_path}",
            code="RENDER_TEMPLATE_NOT_A_FILE",
            hint=f"pass the path of a template file, not a directory or special file: {template_path}",
        )
    try:
        context = parse_context(args[1:])
        body, digest = render_template(template_path, context)
    except KeyError as exc:
        raise CliUsageError(
            str(exc.args[0]),
            code="RENDER_TEMPLATE_UNDEFINED_VARIABLE",
            hint="pass every template variable as key=value",
        ) from exc
    except ValueError as exc:
        raise CliUsageError(str(exc), hint=f"usage: {_USAGE}") from exc
    except FileNotFoundError as exc:
        raise CliUsageError(
            str(exc),
            code="RENDER_TEMPLATE_NOT_FOUND",
            hint=f"check the template path: {template_path}",
        ) from exc
    return template_path, context, body, digest


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        template_path, context, body, digest = _prepare(args)
    except CliUsageError as exc:
        print(f"error[{exc.code}]: {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"  hint: {exc.hint}", file=sys.stderr)
        return type(exc).exit_code

    print(
        f"[ghdag.workflow.render] live-render template={template_path} template_sha={digest}",
        file=sys.stderr,
    )
    fd, path = tempfile.mkstemp(prefix="ghdag-render-", suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        proc = subprocess.run(["bash", "-o", "pipefail", path])
        return int(proc.returncode)
    finally:
        try:
            os.unlink(path)
        except OSError as exc:
            logger.warning(
                "failed to remove temporary script %s: %s; remove it by hand", path, exc
            )


if __name__ == "__main__":
    sys.exit(main())
