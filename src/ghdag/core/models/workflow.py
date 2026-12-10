"""core/models/workflow.py — WorkflowConfig dataclass, YAML → dataclass conversion"""

from __future__ import annotations

from dataclasses import dataclass, field

from ghdag.core.capabilities import Permission

WORKFLOW_KEYS = frozenset(
    {
        "name",
        "triggers",
        "handlers",
        "polling_interval",
        "template_dir",
        "label_namespace",
        "transitions",
        "reset_label",
        "nonterminal_closed",
    }
)
TRIGGER_KEYS = frozenset({"label", "handler"})
HANDLER_KEYS = frozenset({"steps", "on_trigger", "type", "context_hook"})
ON_TRIGGER_KEYS = frozenset({"issue_context"})
STEP_KEYS = frozenset(
    {
        "id",
        "template",
        "model",
        "engine",
        "route",
        "depends",
        "resume_from",
        "permission",
        "skill_name",
        "render",
        "env_passthrough",
        "node_label",
        "node_group",
    }
)
NONTERMINAL_CLOSED_KEYS = frozenset({"action", "terminal_labels", "trigger"})


@dataclass
class StepConfig:
    template: str           # order template file name (without extension)
    model: str | None = None  # execution model (required except shell)
    id: str | None = None   # step ID (referenced by depends)
    engine: str = "claude"  # LLM engine name ("claude", "gemini", "cursor", etc.)
    route: list[tuple[str, str | None]] | None = None  # engine/model candidates (YAML route:)
    depends: list[str] = field(default_factory=list)  # list of dependency step IDs
    resume_from: str | None = None  # ID of the parent step whose session is continued
    permission: str | Permission | None = None  # preset name, or a Permission value built by the host (Python API only)
    skill_name: str | None = None  # skill name invoked by this step
    render: str = "frozen"  # "frozen" (expanded at enqueue) | "live" (re-expanded at run time via trampoline)
    env_passthrough: list[str] = field(default_factory=list)  # env var names exempt from deny
    node_label: str | None = None  # remote node label (before template expansion)
    node_group: str | None = None  # node group name (before template expansion)
    exclusive: bool = False  # Python API / MCP only — marks the exec record _exclusive


@dataclass
class OnTriggerConfig:
    issue_context: bool = False  # True: write Issue body + comments to design.md


@dataclass
class HandlerConfig:
    steps: list[StepConfig]
    on_trigger: OnTriggerConfig | None = None
    type: str | None = None  # special handler kind such as "reset"
    context_hook: str | None = None  # custom script for context generation


@dataclass
class TriggerConfig:
    label: str     # label to match (e.g. "pipeline:draft-ready")
    handler: str   # handler name (key in handlers)


@dataclass
class DispatchResult:
    status: str              # "dispatched" | "skipped" | "reset"
    reason: str = ""
    exec_lines: list[str] = field(default_factory=list)


@dataclass
class NonterminalClosedConfig:
    action: str                          # "reopen" | "trigger"
    terminal_labels: list[str]           # terminal labels (CLOSED issues with any of them are excluded)
    trigger: str | None = None           # label of the handler to start when action="trigger"


@dataclass
class WorkflowConfig:
    name: str                              # workflow name
    triggers: list[TriggerConfig]          # list of trigger conditions (definition order is priority)
    handlers: dict[str, HandlerConfig]     # handler name → HandlerConfig
    polling_interval: int = 30             # polling interval (seconds)
    template_dir: str | None = None        # template directory (relative paths resolve from the workflow file)
    label_namespace: str | None = None     # label prefix (e.g. "pipeline")
    transitions: dict[str, list[str]] | None = None  # state transition map
    reset_label: str | None = None         # special label that can be transitioned to from any state
    nonterminal_closed: NonterminalClosedConfig | None = None  # detection settings for CLOSED non-terminal issues
