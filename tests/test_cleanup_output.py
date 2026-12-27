import json
import logging
import os
import time
import uuid as uuid_mod
from pathlib import Path

import pytest

from ghdag.cleanup.orchestrator import cleanup_queue
from ghdag.cli.main import main
from ghdag.core.vocabulary import DONE_SUCCESS

ORPHAN, DEAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "11111111-2222-3333-4444-555555555555"
KEY = "wf:h:7"

@pytest.fixture(autouse=True)
def _drop_root_log_handlers():
    yield
    logging.basicConfig(handlers=[logging.NullHandler()], force=True)


def _layout(tmp_path: Path, via_cli: bool):
    if via_cli:
        root = tmp_path / "repo"
        root.mkdir()
        (root / "jobs").mkdir()
        return root / "jobs", root
    q = tmp_path / "q"
    q.mkdir()
    return q, q


def _seed(queue_dir: Path, orphan: bool):
    done = queue_dir / "done"
    done.mkdir(parents=True, exist_ok=True)
    if orphan:
        rf = queue_dir / f"20260101000000-shell-result-{ORPHAN}.md"
        rf.write_text("orphan\n", encoding="utf-8")
        os.utime(rf, (time.time() - 864000,) * 2)
        dead = str(queue_dir / "missing.md")
        rows = (
            {"uuid": ORPHAN, "command": "true", "depends": [], "result_path": str(rf), "idempotency_key": KEY},
            {"uuid": DEAD, "command": "true", "depends": [], "result_path": dead, "idempotency_key": KEY},
        )
        (queue_dir / "exec.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return [
            f"[cleanup] ORPHAN detected: uuid={ORPHAN}, files=['result'], age=10d (use --auto-repair to fix)",
            f"[cleanup] DEAD_ENTRY detected: uuid={DEAD} (use --auto-repair to fix)",
        ]
    uid = str(uuid_mod.uuid4())
    rp = queue_dir / f"20260101000000-shell-result-{uid}.md"
    rec = {"uuid": uid, "command": "true", "depends": [], "result_path": str(rp), "idempotency_key": KEY}
    ts = time.time() - 2 * 86400
    rp.write_text("done\n", encoding="utf-8")
    os.utime(rp, (ts, ts))
    (queue_dir / "exec.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    (done / uid).write_text(DONE_SUCCESS, encoding="utf-8")
    return [f"[dry] archive done: {rp.name} → {queue_dir / 'archive' / '2026-01' / rp.name}", f"[dry] prune exec entry: {json.dumps(rec)[:80]}", f"[dry] remove jobs/done: {uid}"]


@pytest.mark.parametrize(("via_cli", "orphan"), [(False, False), (True, False), (False, True), (True, True)])
def test_cleanup_output(tmp_path: Path, capsys, via_cli: bool, orphan: bool):
    q, root = _layout(tmp_path, via_cli)
    want = _seed(q, orphan)
    lib = {"auto_repair": False} if orphan else {"dry_run": True}
    if via_cli:
        main(["cleanup", str(root)] + ([] if orphan else ["--dry-run"]))
        out, err = capsys.readouterr()
        if orphan:
            assert err.splitlines() == want and out.splitlines() == ["cleanup: archived done=0, extras=0 | detected: orphan=1, dead=1 (use --auto-repair to fix)"]
        else:
            assert out.splitlines() == [*want, "cleanup: archived done=1, extras=0 [dry-run]"] and err == ""
    else:
        res = cleanup_queue(q, q / "archive", q / "done", q / "exec.jsonl", cutoff_days=1, orphan_days=7, **lib)
        assert capsys.readouterr() == ("", "")
        assert (res.detections == want and res.detected_orphan == res.detected_dead == 1) if orphan else res.actions == want


@pytest.mark.parametrize("dry_run", [True, False])
def test_cleanup_json_output(tmp_path: Path, capsys, dry_run: bool):
    q, root = _layout(tmp_path, True)
    _seed(q, False)
    main(["cleanup", str(root), "--json"] + (["--dry-run"] if dry_run else []))
    data = json.loads(capsys.readouterr().out)
    assert data["dry_run"] is dry_run
    assert isinstance(data["actions"], list) and data["actions"]
    for key in ("archived_done", "archived_orphan", "pruned_exec", "swept_extras",
                "detected_orphan", "detected_dead", "detections"):
        assert key in data
