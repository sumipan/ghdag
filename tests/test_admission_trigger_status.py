"""AdmissionStatus / TriggerStatus values, conversion and errors."""

from __future__ import annotations

import json

import pytest

import ghdag.workflow as wf
from ghdag.core.exceptions import ConfigError
from ghdag.quota import AdmissionDecision, AdmissionStatus
from ghdag.workflow import TriggerStatus
from ghdag.workflow.oneshot import TriggerResult


def test_values():
    assert [m.value for m in AdmissionStatus] == ["ALLOWED", "DEFERRED"]
    assert [m.value for m in TriggerStatus] == ["dispatched", "skipped", "reset"]
    assert wf.TriggerStatus is TriggerStatus
    assert "TriggerStatus" in wf.__all__


def test_admission_conversion():
    d = AdmissionDecision(True, "ALLOWED", None, None)
    assert d.status is AdmissionStatus.ALLOWED and d.status == "ALLOWED"


def test_admission_refuses_unknown():
    with pytest.raises(ConfigError) as ei:
        AdmissionDecision(True, "allowed", None, None)
    assert ei.value.code == "ADMISSION_STATUS_INVALID"
    assert "ALLOWED, DEFERRED" in ei.value.hint


def test_trigger_conversion():
    assert TriggerResult("skipped", None, 0, "h", "wf").status is TriggerStatus.SKIPPED


def test_trigger_refuses_unknown():
    with pytest.raises(ConfigError) as ei:
        TriggerResult("queued", None, 0, "h", "wf")
    assert ei.value.code == "TRIGGER_STATUS_INVALID"


def test_serialization():
    assert json.dumps({"status": TriggerStatus.DISPATCHED}) == '{"status": "dispatched"}'
    assert f"{TriggerStatus.RESET}" == "reset"
