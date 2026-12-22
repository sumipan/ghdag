import fcntl, json, pytest, ghdag
from ghdag.cli.main import main
from ghdag.dag.engine import DagConfig, DagEngine
def test_held_queue_lock_is_a_runner_locked_error(tmp_path, capsys):
    (q := tmp_path / "exec.jsonl").touch(); fcntl.flock(held := open(lock := tmp_path / ".ghdag.lock", "w"), fcntl.LOCK_EX | fcntl.LOCK_NB)
    eng = DagEngine(DagConfig(exec_jsonl_path=q, quota_state_path=tmp_path / "quota-gate.json"))
    with pytest.raises(ghdag.GhdagError) as ei: eng.run()
    assert isinstance(ei.value, BlockingIOError) and ei.value.code == "RUNNER_LOCKED" and ei.value.hint and str(lock) in ei.value.message
    assert eng._lock_fh is None or eng._lock_fh.closed
    with pytest.raises(SystemExit) as se: main(["run", str(q)])
    assert se.value.code == 1 and "error[RUNNER_LOCKED]:" in (e := capsys.readouterr().err) and "hint:" in e and "Traceback" not in e
    with pytest.raises(SystemExit): main(["run", str(q), "--json"])
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "RUNNER_LOCKED" and not held.closed
