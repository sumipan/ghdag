"""CLI commands and MCP tools: single inventory table."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    name: str
    cli_path: tuple[str, ...] | None
    mcp_tool: str | None = None
    mcp_description: str = ""
    not_exposed_reason: str = ""
    no_cli_reason: str = ""


OPERATIONS: tuple[Operation, ...] = (
    Operation(
        name="enqueue",
        cli_path=None,
        mcp_tool="ghdag_enqueue",
        mcp_description="Enqueue one or more dependent steps through TaskQueue.enqueue",
        no_cli_reason="Agents enqueue steps through MCP; operators use ghdag trigger or workflow runs.",
    ),
    Operation(
        name="status",
        cli_path=("status",),
        mcp_tool="ghdag_status",
        mcp_description="Read task status by uuid or Issue handler workflow",
    ),
    Operation(
        name="read",
        cli_path=None,
        mcp_tool="ghdag_read",
        mcp_description="Read a repo file listed by ghdag mcp --read-path",
        no_cli_reason="Reads repo files for MCP clients; on the host, read the file directly.",
    ),
    Operation(
        name="run",
        cli_path=("run",),
        not_exposed_reason="Long-running runner process; operators start and stop it.",
    ),
    Operation(
        name="watch",
        cli_path=("watch",),
        not_exposed_reason="Long-running Issue poller; operators start and stop it.",
    ),
    Operation(
        name="ui",
        cli_path=("ui",),
        not_exposed_reason="Long-running HTTP dashboard server.",
    ),
    Operation(
        name="mcp",
        cli_path=("mcp",),
        not_exposed_reason="Starts the MCP server itself.",
    ),
    Operation(
        name="llm",
        cli_path=("llm",),
        not_exposed_reason=(
            "Calls an engine directly, outside the queue; "
            "agents enqueue work through `ghdag_enqueue`."
        ),
    ),
    Operation(
        name="version",
        cli_path=("version",),
        not_exposed_reason="The server version is already in the `initialize` response.",
    ),
    Operation(
        name="cleanup",
        cli_path=("cleanup",),
        not_exposed_reason="Deletes and archives queue files; operator maintenance.",
    ),
    Operation(
        name="trigger",
        cli_path=("trigger",),
        not_exposed_reason=(
            "Dispatches a workflow handler from host workflow YAML; "
            "agents enqueue work through `ghdag_enqueue`."
        ),
    ),
    Operation(
        name="dag-recover",
        cli_path=("dag", "recover"),
        not_exposed_reason="Rewrites queue state; operator recovery.",
    ),
    Operation(
        name="dag-cancel",
        cli_path=("dag", "cancel"),
        not_exposed_reason="Cancels tasks; operator action.",
    ),
    Operation(
        name="audit-query",
        cli_path=("audit-query",),
        not_exposed_reason=(
            "Operator diagnostics over `audit.jsonl`; "
            "a file can be shared with an agent through `ghdag_read`."
        ),
    ),
    Operation(
        name="metrics",
        cli_path=("metrics",),
        not_exposed_reason="Operator diagnostics over `metrics.jsonl`.",
    ),
    Operation(
        name="tools-list",
        cli_path=("tools", "list"),
        not_exposed_reason="Reads a tool definition directory on the host; operator and author tool.",
    ),
    Operation(
        name="quota-report",
        cli_path=("quota", "report"),
        not_exposed_reason="Operator diagnostics.",
    ),
    Operation(
        name="quota-clear",
        cli_path=("quota", "clear"),
        not_exposed_reason="Changes launch admission state; operator action.",
    ),
    Operation(
        name="quota-drain",
        cli_path=("quota", "drain"),
        not_exposed_reason="Changes launch admission state; operator action.",
    ),
    Operation(
        name="quota-resume",
        cli_path=("quota", "resume"),
        not_exposed_reason="Changes launch admission state; operator action.",
    ),
    Operation(
        name="quota-status",
        cli_path=("quota", "status"),
        not_exposed_reason="Operator diagnostics.",
    ),
    Operation(
        name="quota-probe",
        cli_path=("quota", "probe"),
        not_exposed_reason="Launches an engine CLI to probe quota; operator diagnostics.",
    ),
    Operation(
        name="node-drain",
        cli_path=("node", "drain"),
        not_exposed_reason="Changes node state; operator action.",
    ),
    Operation(
        name="node-resume",
        cli_path=("node", "resume"),
        not_exposed_reason="Changes node state; operator action.",
    ),
    Operation(
        name="node-status",
        cli_path=("node", "status"),
        not_exposed_reason="Operator diagnostics.",
    ),
    Operation(
        name="validate",
        cli_path=("validate",),
        not_exposed_reason="Validates workflow YAML on the host; author tool.",
    ),
    Operation(
        name="schema-list",
        cli_path=("schema", "list"),
        not_exposed_reason=(
            "Author tool; the MCP input schemas are already returned by `tools/list`."
        ),
    ),
    Operation(
        name="schema-show",
        cli_path=("schema", "show"),
        not_exposed_reason=(
            "Author tool; the MCP input schemas are already returned by `tools/list`."
        ),
    ),
)


def mcp_operations() -> tuple[Operation, ...]:
    """Rows with mcp_tool set, in table order (this order is the tools/list order)."""
    return tuple(op for op in OPERATIONS if op.mcp_tool is not None)
