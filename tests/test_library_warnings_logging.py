import subprocess
from dataclasses import replace
import pytest
from ghdag.github_client import GitHubClient
from ghdag.llm import ENGINE_SPECS, TEXT_ONLY, engines
@pytest.fixture(autouse=True)
def _no_stale_root_handlers(monkeypatch): monkeypatch.setattr("logging.root.handlers", [])
def _warned(caplog, capsys, name, msg):
    assert [(r.name, r.levelname, r.getMessage()) for r in caplog.records] == [(name, "WARNING", msg)] and capsys.readouterr().err == ""
def test_etag_cache_dir_init_failure(tmp_path, caplog, capsys):
    (tmp_path / "f").write_text("x")
    assert GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "f" / "etag")._etag_cache_dir is None
    _warned(caplog, capsys, "ghdag.github_client", f"failed to initialize ETag cache directory {tmp_path / 'f' / 'etag'}: {caplog.records[0].args[1]}; check etag_cache_path and its permissions")
def test_pr_get_truncated_files(tmp_path, monkeypatch, caplog, capsys):
    monkeypatch.setattr(GitHubClient, "_request", lambda self, *a, **k: {"changed_files": 3})
    monkeypatch.setattr(GitHubClient, "_paginate", lambda self, *a, **k: [{"filename": "a"}])
    assert GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag").pr_get(7)["files"] == [{"filename": "a"}]
    _warned(caplog, capsys, "ghdag.github_client", "pr_get #7: fetched 1 files but changed_files=3 (files list may be truncated); check the full file list on GitHub")
def test_engine_isolation_skipped(tmp_path, monkeypatch, caplog, capsys):
    monkeypatch.setitem(ENGINE_SPECS, "codex", replace(ENGINE_SPECS["codex"], isolation_home=("CODEX_HOME", str(tmp_path))))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, sorted(kw.get("env", {})), ""))
    run = engines._call_once("p", engine="codex", model=None, timeout=None, stdin_text=None, cwd=None, permission=TEXT_ONLY, resume_session_id=None, isolation=True)
    assert (run.returncode, run.stdout) == (1, [])
    _warned(caplog, capsys, "ghdag.llm.engines", f"codex isolation skipped (auth.json missing at {tmp_path / 'auth.json'}); create auth.json there or turn isolation off")
