"""ghdag.tool.exceptions — Tool registry exceptions."""

from ghdag.core.exceptions import GhdagError


class ToolRegistryError(GhdagError):
    """Tool registry error (file naming violation, duplicate definition, import failure, invalid tools path)."""

    code = "TOOL_REGISTRY_INVALID"
    exit_code = 3
