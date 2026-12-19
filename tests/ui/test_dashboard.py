"""Tests for ghdag.ui.dashboard — audit.jsonl aggregation for the Web UI."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

JST = timezone(timedelta(hours=9))


def _write_events(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def _ts(offset_hours: float = 0) -> str:
    base = datetime(2026, 6, 13, 12, 0, 0, tzinfo=JST)
    return (base + timedelta(hours=offset_hours)).isoformat()


def _write_ghdag_audit_config(work_dir: Path) -> None:
    ghdag_dir = work_dir / ".ghdag"
    ghdag_dir.mkdir(parents=True, exist_ok=True)
    ghdag_dir.joinpath("config.yml").write_text(
        "audit_path: logs/audit.jsonl\n",
        encoding="utf-8",
    )
    (work_dir / "logs").mkdir(parents=True, exist_ok=True)


def test_resolve_audit_path_uses_project_config_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refs #9624 AC4."""
    from ghdag.ui.dashboard import resolve_audit_path

    monkeypatch.chdir(tmp_path)
    _write_ghdag_audit_config(tmp_path)
    repo_root = tmp_path / "queue"

    assert resolve_audit_path(repo_root) == tmp_path / "logs" / "audit.jsonl"


@pytest.fixture
def audit_path(tmp_path):
    return tmp_path / "jobs" / "audit.jsonl"


@pytest.fixture
def metrics_path(tmp_path):
    return tmp_path / "jobs" / "metrics.jsonl"


@pytest.fixture
def fixed_now():
    return datetime(2026, 6, 13, 12, 0, 0, tzinfo=JST).timestamp()


class TestAggregateTaskStatus:
    def test_aggregates_by_status_and_failure_class(self, audit_path, fixed_now):
        from ghdag.ui.dashboard import aggregate_task_status

        _write_events(audit_path, [
            {"event_type": "task_complete", "status": "success", "failure_class": None,
             "timestamp": _ts(-1), "correlation_id": "c1", "uuid": "u1"},
            {"event_type": "task_failed", "status": "failure", "failure_class": "TIMEOUT",
             "timestamp": _ts(-2), "correlation_id": "c1", "uuid": "u2"},
            {"event_type": "task_rejected", "status": "rejected", "failure_class": None,
             "timestamp": _ts(-3), "correlation_id": "c2", "uuid": "u3"},
            {"event_type": "llm_call", "status": "success", "failure_class": None,
             "timestamp": _ts(-1), "correlation_id": "c3", "uuid": "u4"},
        ])

        with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
            result = aggregate_task_status(audit_path, since_sec=86400.0)

        assert result["total"] == 3
        assert result["by_status"]["success"] == 1
        assert result["by_status"]["failure"] == 1
        assert result["by_status"]["rejected"] == 1
        assert result["by_failure_class"]["TIMEOUT"] == 1
        assert "period_start" in result
        assert "period_end" in result

class TestAggregateTokenUsage:
    def test_sums_cost_and_breakdown_per_correlation(
        self, metrics_path, fixed_now,
    ):
        """Refs #10349 AC1."""
        from ghdag.ui.dashboard import aggregate_token_usage

        in_period = fixed_now - 3600.0
        _write_events(metrics_path, [
            {
                "uuid": "u1",
                "correlation_id": "c1",
                "finished_at": in_period,
                "cost_usd": 0.5,
                "input_tokens": 10,
                "output_tokens": 100,
                "cache_read_tokens": 1000,
                "cache_creation_tokens": 50,
            },
            {
                "uuid": "u2",
                "correlation_id": "c1",
                "finished_at": in_period,
                "cost_usd": 0.25,
                "input_tokens": 20,
                "output_tokens": 200,
                "cache_read_tokens": 2000,
                "cache_creation_tokens": 60,
            },
        ])

        with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
            result = aggregate_token_usage(metrics_path, since_sec=86400.0)

        assert len(result["by_correlation"]) == 1
        row = result["by_correlation"][0]
        assert row["correlation_id"] == "c1"
        assert row["task_count"] == 2
        assert row["cost_usd"] == 0.75
        assert row["input_tokens"] == 30
        assert row["output_tokens"] == 300
        assert row["cache_read_tokens"] == 3000
        assert row["cache_creation_tokens"] == 110

    def test_skips_rows_outside_period_or_without_correlation(
        self, metrics_path, fixed_now,
    ):
        """Refs #10349 AC2."""
        from ghdag.ui.dashboard import aggregate_token_usage

        in_period = fixed_now - 3600.0
        _write_events(metrics_path, [
            {
                "uuid": "u1",
                "correlation_id": "c1",
                "finished_at": in_period,
                "cost_usd": 0.42,
                "input_tokens": 1,
                "output_tokens": 2,
                "cache_read_tokens": 3,
                "cache_creation_tokens": 4,
            },
            {
                "uuid": "u2",
                "correlation_id": "c1",
                "finished_at": fixed_now - 90000.0,
                "cost_usd": 99.0,
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 1,
                "cache_creation_tokens": 1,
            },
            {
                "uuid": "u3",
                "finished_at": in_period,
                "cost_usd": 50.0,
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_tokens": 1,
                "cache_creation_tokens": 1,
            },
        ])

        with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
            result = aggregate_token_usage(metrics_path, since_sec=86400.0)

        assert len(result["by_correlation"]) == 1
        row = result["by_correlation"][0]
        assert row["task_count"] == 1
        assert row["cost_usd"] == 0.42

    def test_null_fields_count_as_zero_and_sort_by_cost(
        self, metrics_path, fixed_now,
    ):
        """Refs #10349 AC3."""
        from ghdag.ui.dashboard import aggregate_token_usage

        in_period = fixed_now - 3600.0
        _write_events(metrics_path, [
            {
                "uuid": "u1",
                "correlation_id": "low",
                "finished_at": in_period,
                "cost_usd": 0.1,
                "input_tokens": None,
                "output_tokens": None,
                "cache_read_tokens": None,
                "cache_creation_tokens": None,
            },
            {
                "uuid": "u2",
                "correlation_id": "high",
                "finished_at": in_period,
                "cost_usd": 2.0,
                "input_tokens": 5,
                "output_tokens": 6,
                "cache_read_tokens": 7,
                "cache_creation_tokens": 8,
            },
        ])

        with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
            result = aggregate_token_usage(metrics_path, since_sec=86400.0)

        assert [r["correlation_id"] for r in result["by_correlation"]] == [
            "high", "low",
        ]
        low = result["by_correlation"][1]
        assert low["task_count"] == 1
        assert low["cost_usd"] == 0.1
        assert low["input_tokens"] == 0
        assert low["output_tokens"] == 0
        assert low["cache_read_tokens"] == 0
        assert low["cache_creation_tokens"] == 0


class TestDashboardApiEndpoints:
    @pytest.fixture(autouse=True)
    def _pin_audit_path(self, monkeypatch, tmp_path):
        # Endpoints resolve the audit path from .ghdag/ in cwd; pin it to the
        # audit file each test writes so the runner's own .ghdag/ cannot leak in.
        (tmp_path / ".ghdag").mkdir(exist_ok=True)
        (tmp_path / ".ghdag" / "config.yml").write_text(
            f"audit_path: {tmp_path / 'jobs' / 'audit.jsonl'}\n", encoding="utf-8"
        )
        monkeypatch.chdir(tmp_path)

    def _start_server(self, repo_root: Path):
        import urllib.request
        from http.server import HTTPServer

        from ghdag.ui.server import _Handler

        _Handler.repo_root = repo_root
        _Handler.poll_interval = 1.0
        _Handler.max_visible = 30
        _Handler.github_base_url = None

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        return server, port, urllib.request

    def test_dashboard_status_endpoint(self, tmp_path, fixed_now):
        audit_path = tmp_path / "jobs" / "audit.jsonl"
        _write_events(audit_path, [
            {"event_type": "task_complete", "status": "success", "failure_class": None,
             "timestamp": _ts(-1), "correlation_id": "c1", "uuid": "u1"},
        ])
        (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "jobs" / "exec.jsonl").write_text("", encoding="utf-8")

        server, port, urllib_request = self._start_server(tmp_path)
        try:
            with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
                resp = urllib_request.urlopen(
                    f"http://127.0.0.1:{port}/api/dashboard/status", timeout=5,
                )
                data = json.loads(resp.read().decode("utf-8"))
            assert data["total"] == 1
            assert data["by_status"]["success"] == 1
        finally:
            server.shutdown()

    def test_dashboard_tokens_endpoint_reads_metrics(self, tmp_path, fixed_now):
        """Refs #10349 AC4."""
        metrics_path = tmp_path / "jobs" / "metrics.jsonl"
        in_period = fixed_now - 3600.0
        _write_events(metrics_path, [
            {
                "uuid": "u1",
                "correlation_id": "c1",
                "finished_at": in_period,
                "cost_usd": 1.25,
                "input_tokens": 100,
                "output_tokens": 200,
                "cache_read_tokens": 300,
                "cache_creation_tokens": 40,
            },
        ])
        (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "jobs" / "exec.jsonl").write_text("", encoding="utf-8")

        server, port, urllib_request = self._start_server(tmp_path)
        try:
            with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
                resp = urllib_request.urlopen(
                    f"http://127.0.0.1:{port}/api/dashboard/tokens?threshold=500",
                    timeout=5,
                )
                data = json.loads(resp.read().decode("utf-8"))
            row = data["by_correlation"][0]
            assert row["cost_usd"] == 1.25
            assert row["input_tokens"] == 100
            assert row["output_tokens"] == 200
            assert row["cache_read_tokens"] == 300
            assert row["cache_creation_tokens"] == 40
            assert "grand_total_tokens" not in data
            assert "warn_threshold" not in data
        finally:
            server.shutdown()

    def test_dashboard_cb_firing_endpoint(self, tmp_path, fixed_now):
        audit_path = tmp_path / "jobs" / "audit.jsonl"
        _write_events(audit_path, [
            {"event_type": "task_failed", "status": "failure", "failure_class": "TIMEOUT",
             "timestamp": _ts(-1), "correlation_id": "c1", "uuid": "u1"},
        ])
        (tmp_path / "jobs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "jobs" / "exec.jsonl").write_text("", encoding="utf-8")

        server, port, urllib_request = self._start_server(tmp_path)
        try:
            with patch("ghdag.ui.dashboard.time.time", return_value=fixed_now):
                resp = urllib_request.urlopen(
                    f"http://127.0.0.1:{port}/api/dashboard/cb-firing?window=30", timeout=5,
                )
                data = json.loads(resp.read().decode("utf-8"))
            assert data["total_failures"] == 1
        finally:
            server.shutdown()

