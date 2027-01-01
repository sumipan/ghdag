"""One-shot LLM CLI probe for quota usage windows (does not touch quota state)."""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ghdag.core.capabilities import TEXT_ONLY, Permission
from ghdag.core.command import build_llm_cmd
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import GhdagError
from ghdag.core.models.metrics import QuotaWindow
from ghdag.llm.adapters import get_output_adapter
from ghdag.llm.adapters.base import optional_adapter_method
from ghdag.llm.engines import validate_engine_model

PROBE_PROMPT = "Reply with OK only."


class QuotaProbeUnsupportedError(GhdagError):
    """Raised when quota probe is requested for an unsupported engine."""

    code = "QUOTA_PROBE_UNSUPPORTED_ENGINE"
    exit_code = 2


@dataclass(frozen=True)
class QuotaProbeResult:
    engine: str
    model: str
    returncode: int
    windows: tuple[QuotaWindow, ...]
    stderr: str


def _probe_supported_engines() -> dict[str, str]:
    return {
        name: spec.quota_probe_model
        for name, spec in ENGINE_SPECS.items()
        if spec.quota_probe_model is not None
    }


def exhausted_resume_at(windows: Sequence[QuotaWindow]) -> datetime | None:
    exhausted = [window for window in windows if window.used_percent >= 100]
    if not exhausted:
        return None
    return max(window.resets_at for window in exhausted)


def probe_quota_windows(
    engine: str,
    *,
    model: str | None = None,
    timeout: int = 120,
) -> QuotaProbeResult:
    probe_defaults = _probe_supported_engines()
    if engine not in probe_defaults:
        raise QuotaProbeUnsupportedError(
            f"quota probe does not support engine {engine!r}",
            hint=f"supported engines: {sorted(probe_defaults)}",
        )

    resolved_model = model if model is not None else probe_defaults[engine]
    resolved_model = validate_engine_model(engine, resolved_model)

    adapter = get_output_adapter(engine)
    usage_probe = optional_adapter_method(adapter, "usage_probe_argv")
    if usage_probe is not None:
        argv = usage_probe()
        run_input: str | None = None
    else:
        permission = Permission(
            stream=True,
            disallowed_tools=TEXT_ONLY.disallowed_tools,
        )
        argv = build_llm_cmd(
            engine,
            resolved_model,
            PROBE_PROMPT,
            permission=permission,
            isolation=True,
        )
        argv += ["--tools", "", "--no-session-persistence", "--strict-mcp-config"]
        run_input = PROBE_PROMPT

    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            completed = subprocess.run(
                argv,
                input=run_input,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=temp_dir,
            )
        except FileNotFoundError as exc:
            target = exc.filename or argv[0]
            return QuotaProbeResult(
                engine=engine,
                model=resolved_model,
                returncode=127,
                windows=(),
                stderr=f"failed to launch {target}: {exc}",
            )
        except subprocess.TimeoutExpired:
            return QuotaProbeResult(
                engine=engine,
                model=resolved_model,
                returncode=124,
                windows=(),
                stderr=f"probe timed out after {timeout} seconds",
            )

    quota_from_usage = optional_adapter_method(adapter, "quota_windows_from_usage")
    if quota_from_usage is not None:
        windows = quota_from_usage(completed.stdout, resolved_model)
    else:
        windows = adapter.extract_quota_windows(
            completed.stdout.encode("utf-8"),
            completed.stderr.encode("utf-8"),
        )
    return QuotaProbeResult(
        engine=engine,
        model=resolved_model,
        returncode=completed.returncode,
        windows=windows,
        stderr=completed.stderr,
    )


__all__ = [
    "PROBE_PROMPT",
    "QuotaProbeResult",
    "QuotaProbeUnsupportedError",
    "exhausted_resume_at",
    "probe_quota_windows",
]
