"""Tests for the forge port spec used by WorkflowDispatcher fakes (Issue #396)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdag.core.ports.forge import ForgePort


def test_github_issue_port_spec_restricts_unknown_methods():
    github_client = MagicMock(spec=ForgePort)

    with pytest.raises(AttributeError):
        _ = github_client.non_port_method
