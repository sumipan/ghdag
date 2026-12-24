"""Missing directories and invalid tool registries surface as coded CLI errors."""

import json
import logging
import os
import time

import pytest

from ghdag.cleanup.orchestrator import cleanup_queue
from ghdag.cli.main import main
from ghdag.core.exceptions import GhdagError


@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


@pytest.mark.parametrize(("argv", "code", "exit_code", "hint"), [
    (["cleanup", "{root}"], "QUEUE_DIR_NOT_FOUND", 1, True),
    (["tools", "list", "--path", "{root}/missing"], "TOOLS_DIR_NOT_FOUND", 1, True),
    (["tools", "list", "--path", "{root}/tools"], "TOOL_REGISTRY_INVALID", 3, False),
])
@pytest.mark.parametrize("as_json", [False, True])
def test_cli_reports_coded_error(tmp_path, capsys, argv, code, exit_code, hint, as_json):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "Bad.py").write_text("")
    with pytest.raises(SystemExit) as exc_info:
        main([a.format(root=tmp_path) for a in argv] + ["--json"] * as_json)
    assert exc_info.value.code == exit_code
    out, err = capsys.readouterr()
    error = json.loads(out)["error"] if as_json else None
    assert error["code"] == code if as_json else f"error[{code}]" in err
    assert as_json or not hint or (str(tmp_path) in err and "hint:" in err)


def test_cleanup_queue_raises_for_missing_queue_dir(tmp_path):
    with pytest.raises(GhdagError) as exc_info:
        cleanup_queue(tmp_path / "q", tmp_path / "a", tmp_path / "d", tmp_path / "e")
    assert exc_info.value.code == "QUEUE_DIR_NOT_FOUND" and str(tmp_path / "q") in exc_info.value.message


def test_cli_cleanup_reports_orphan_and_dead_on_stderr(tmp_path, capsys):
    repo = tmp_path / "repo"
    jobs = repo / "jobs"
    jobs.mkdir(parents=True)
    orphan = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    dead = "11111111-2222-3333-4444-555555555555"
    result_file = jobs / f"20260101000000-shell-result-{orphan}.md"
    result_file.write_text("orphan\n", encoding="utf-8")
    ts = time.time() - 10 * 86400
    os.utime(result_file, (ts, ts))
    rows = [
        {"uuid": orphan, "command": "true", "depends": [], "result_path": str(result_file), "idempotency_key": "wf:h:7"},
        {"uuid": dead, "command": "true", "depends": [], "result_path": str(jobs / "missing.md"), "idempotency_key": "wf:h:7"},
    ]
    (jobs / "exec.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (jobs / "done").mkdir()
    main(["cleanup", str(repo)])
    out, err = capsys.readouterr()
    assert err.splitlines() == [
        f"[cleanup] ORPHAN detected: uuid={orphan}, files=['result'], age=10d (use --auto-repair to fix)",
        f"[cleanup] DEAD_ENTRY detected: uuid={dead} (use --auto-repair to fix)",
    ]
    assert out.splitlines() == [
        "cleanup: archived done=0, extras=0 | detected: orphan=1, dead=1 (use --auto-repair to fix)",
    ]
