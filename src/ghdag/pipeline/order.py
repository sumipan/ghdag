"""pipeline/order.py — template rendering."""

from __future__ import annotations

import hashlib
import string
from pathlib import Path

from ghdag.core.exceptions import ConfigError, InputFileNotFoundError
from ghdag.core.ports.order import OrderBuilder

__all__ = ["OrderBuilder", "InlineOrderBuilder", "TemplateOrderBuilder", "TemplateVariableError"]


_TEMPLATE_VAR_HINT = (
    "Define the variable in the context, or write a literal dollar sign as $$"
)


class TemplateVariableError(ConfigError, KeyError):
    """Missing template variable error."""

    code = "TEMPLATE_UNDEFINED_VARIABLE"

    def __init__(self, message: str) -> None:
        ConfigError.__init__(self, message, hint=_TEMPLATE_VAR_HINT)
        KeyError.__init__(self, message)

    def __str__(self) -> str:
        return self.message


def _check_missing_vars(
    tmpl: string.Template,
    context: dict[str, str],
    source_label: str,
) -> None:
    required = set(tmpl.get_identifiers())
    provided = set(context.keys())
    missing = sorted(required - provided)
    if missing:
        raise TemplateVariableError(
            f"template render error ({source_label}): "
            f"undefined variables: {missing}, "
            f"available keys: {sorted(provided)}"
        )


class InlineOrderBuilder:
    """OrderBuilder that takes a template string directly and renders it with string.Template.

    It performs no file I/O, so it is used for dynamic prompt generation (e.g. scheduler).

    Dynamic prompts (e.g. from a dynamic prompt source) may contain LLM-facing
    ``${ENV_VAR}`` notation in the prompt body. Strict rendering would treat it as an
    undefined variable and kill the scheduler job, so ``safe_substitute`` is used to
    leave undefined variables as ``${VAR}``. The file-based :class:`TemplateOrderBuilder`
    stays strict because there the template author writes placeholders intentionally.
    """

    def build_order(self, step_id: str, context: dict[str, str]) -> str:
        """Render step_id as the template body with string.Template.

        Args:
            step_id: template body (a file name for TemplateOrderBuilder, but the
                     template string itself for InlineOrderBuilder).
                     TaskQueue.enqueue passes StepConfig.template as-is.
            context: dict used to render template variables
        Returns:
            Rendered order body. Undefined variables and malformed placeholders
            (``${}`` etc.) are left as-is (``safe_substitute`` behavior). Never raises.
        """
        tmpl = string.Template(step_id)
        return tmpl.safe_substitute(context)


class TemplateOrderBuilder:
    """File-based OrderBuilder implementation rendering with string.Template."""

    def __init__(self, template_dir: str | Path):
        """
        Args:
            template_dir: directory path containing template files
        """
        self._template_dir = Path(template_dir)

    def _template_missing(self, step_id: str, template_path: Path) -> InputFileNotFoundError:
        return InputFileNotFoundError(
            f"template file not found: {template_path}",
            hint=f"create {step_id}.md in template_dir {self._template_dir}",
        )

    def build_order(self, step_id: str, context: dict[str, str]) -> str:
        """Read template_dir/{step_id}.md and render context with string.Template.

        Args:
            step_id: template file name (without extension)
            context: dict used to render template variables
        Returns:
            rendered order body (string)
        Raises:
            InputFileNotFoundError (a FileNotFoundError): template_dir/{step_id}.md does not exist
            ValueError: a template variable is missing from context, or invalid $ syntax
        """
        template_path = self._template_dir / f"{step_id}.md"
        if not template_path.exists():
            raise self._template_missing(step_id, template_path)
        tmpl = string.Template(template_path.read_text(encoding="utf-8"))
        _check_missing_vars(tmpl, context, str(template_path))
        try:
            return tmpl.substitute(context)
        except ValueError as e:
            raise ConfigError(
                f"template render error ({template_path}): {e}",
                code="TEMPLATE_SYNTAX_INVALID",
                hint="fix invalid $ placeholder syntax in the order template",
            ) from e

    def get_template_hash(self, step_id: str) -> str:
        """Return SHA-256 hex digest of the template file content.

        Args:
            step_id: template file name (without .md extension)
        Returns:
            64-character lowercase hex string
        Raises:
            InputFileNotFoundError (a FileNotFoundError): template_dir/{step_id}.md does not exist
        """
        template_path = self._template_dir / f"{step_id}.md"
        if not template_path.exists():
            raise self._template_missing(step_id, template_path)
        return hashlib.sha256(template_path.read_bytes()).hexdigest()
