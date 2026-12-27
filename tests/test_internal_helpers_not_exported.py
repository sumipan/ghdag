import pytest

import ghdag.dag
import ghdag.pipeline
from ghdag.core.models.workflow import WorkflowConfig
from ghdag.pipeline.llm_pipeline import build_order_builders
from ghdag.pipeline.order import TemplateOrderBuilder


def test_dag_does_not_export_default_check_rejected():
    assert "default_check_rejected" not in ghdag.dag.__all__
    assert not hasattr(ghdag.dag, "default_check_rejected")


@pytest.mark.parametrize("name", ["write_task_exit_audit", "TemplateOrderBuilder"])
def test_pipeline_does_not_export_internal_helpers(name):
    assert name not in ghdag.pipeline.__all__
    assert not hasattr(ghdag.pipeline, name)


def test_build_order_builders_returns_template_builder(tmp_path):
    (tmp_path / "step.md").write_text("hello $who", encoding="utf-8")
    wf = WorkflowConfig(name="wf", triggers=[], handlers={}, template_dir=str(tmp_path))
    builder = build_order_builders([wf])["wf"]
    assert isinstance(builder, TemplateOrderBuilder)
    assert builder.build_order("step", {"who": "world"}) == "hello world"


@pytest.mark.parametrize("name", ["find_reply_block", "parse_reply_block"])
def test_dag_does_not_export_reply_block_readers(name):
    assert name not in ghdag.dag.__all__
    assert not hasattr(ghdag.dag, name)


def test_dag_still_exports_reply_block_api():
    from ghdag.dag import (  # noqa: F401
        REPLY_BLOCK_INFO,
        ReplyBlockError,
        pipeline_status_from_reply_block,
        split_reply_block,
    )


def test_io_does_not_export_submodules():
    import ghdag.io

    assert {"atomic", "done", "exec_jsonl", "queue", "redact"} & set(ghdag.io.__all__) == set()
    import ghdag.io.atomic, ghdag.io.done, ghdag.io.exec_jsonl, ghdag.io.queue, ghdag.io.redact  # noqa: F401,E401,I001


def test_io_keeps_package_level_names():
    import ghdag.io

    names = [
        "DuplicateTaskError", "QUEUE_FILE_RE",
        "append_exec_records", "append_jsonl", "atomic_write_bytes",
        "atomic_write_json", "atomic_write_text", "check_idempotency",
        "extract_uuid", "file_lock", "interpret_done", "is_done", "mark_done",
        "parse_idempotency_key", "RateLimitSnapshot", "read_audit_records",
        "read_done_content", "read_jsonl", "read_latest_rate_limit",
        "write_rate_limit_audit",
    ]
    assert len(names) == 20
    for name in names:
        assert name in ghdag.io.__all__, name
    assert "append_audit_record" not in ghdag.io.__all__
    import ghdag.io.audit

    assert "append_audit_record" in ghdag.io.audit.__all__
    with pytest.raises(ImportError):
        from ghdag.io import append_audit_record  # noqa: F401
