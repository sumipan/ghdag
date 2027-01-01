"""ghdag.llm — one-shot LLM invocation interface"""

from ghdag.core.engine_spec import ENGINE_SPECS, EngineSpec, InputMode, PromptFlag
from ghdag.llm.registry import load_engine_modules, register_engine

load_engine_modules()

# ruff: noqa: E402
from ghdag.core.capabilities import (
    DANGEROUS_FULL_ACCESS,
    PERMISSIONS,
    TEXT_ONLY,
    Permission,
)
from ghdag.core.container import container_prefix
from ghdag.core.ports.output import EngineError, EngineErrorKind, EngineOutputAdapter
from ghdag.llm._config import load_engine_models
from ghdag.llm.adapters import EngineOutputAdapterBase
from ghdag.llm.adapters.cursor_stream import reconstruct_assistant_turns
from ghdag.llm.adapters.failure_classification import (
    classify_common_failure,
    looks_like_question,
)
from ghdag.llm.engines import (
    ENGINE_DEFAULTS,
    EngineCapabilityError,
    EngineModelError,
    LLMResult,
    call,
    list_engines,
    supports_capability,
    validate_engine_model,
)
from ghdag.llm.observers import CallObservation
from ghdag.llm.session import SessionRecord

from . import _config as _config

__all__ = [
    "ENGINE_DEFAULTS",
    "ENGINE_SPECS",
    "EngineError",
    "EngineErrorKind",
    "EngineCapabilityError",
    "EngineModelError",
    "EngineOutputAdapter",
    "EngineOutputAdapterBase",
    "EngineSpec",
    "InputMode",
    "PERMISSIONS",
    "PromptFlag",
    "CallObservation",
    "classify_common_failure",
    "container_prefix",
    "reconstruct_assistant_turns",
    "register_engine",
    "supports_capability",
    "Permission",
    "LLMResult",
    "SessionRecord",
    "TEXT_ONLY",
    "DANGEROUS_FULL_ACCESS",
    "call",
    "list_engines",
    "looks_like_question",
    "load_engine_models",
    "validate_engine_model",
]
