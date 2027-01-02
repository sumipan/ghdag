import logging
import pytest
from ghdag.core.exceptions import GitHubApiError
from ghdag.github_client import GitHubClient
@pytest.fixture(autouse=True)
def _no_stale_root_handlers(monkeypatch): monkeypatch.setattr("logging.root.handlers", [])
def test_store_oversized_unlink_failure(tmp_path, monkeypatch, caplog):
    url = "https://api.github.com/x"; client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag"); path = client._etag_entry_path(url); path.mkdir(parents=True)
    monkeypatch.setattr("ghdag.github_client._ETAG_ENTRY_MAX_BYTES", 1)
    with caplog.at_level(logging.WARNING, logger="ghdag.github_client"): assert client._store_etag_entry(url, "e", {"a": 1}) is None
    assert path.is_dir(); r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.github_client" and r.levelno == logging.WARNING and str(path) in r.getMessage()
def test_store_write_failure_temp_cleanup(tmp_path, caplog):
    url = "https://api.github.com/y"
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    path = client._etag_entry_path(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.mkdir()
    with caplog.at_level(logging.WARNING, logger="ghdag.github_client"):
        assert client._store_etag_entry(url, "e", {"a": 1}) is None
    assert len(caplog.records) == 1
    assert str(path) in caplog.records[0].getMessage()
    assert list(tmp_path.rglob("*.tmp")) == []
def test_touch_missing_entry(tmp_path, caplog):
    url = "https://api.github.com/z"; client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag"); path = client._etag_entry_path(url)
    with caplog.at_level(logging.DEBUG, logger="ghdag.github_client"): assert client._touch_etag_entry(url) is None
    r = caplog.records[0]; assert len(caplog.records) == 1 and r.name == "ghdag.github_client" and r.levelno == logging.DEBUG and str(path) in r.getMessage()
def test_pr_merge_branch_delete_failure(tmp_path, monkeypatch, caplog):
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    def _request(self, method, path, **kw):
        if method == "DELETE": raise GitHubApiError("gone", status_code=422)
        return {} if method == "PUT" else {"head": {"ref": "feat", "repo": {"full_name": "o/r"}}} if method == "GET" else (_ for _ in ()).throw(AssertionError(method))
    monkeypatch.setattr(GitHubClient, "_request", _request)
    with caplog.at_level(logging.WARNING, logger="ghdag.github_client"): assert client.pr_merge(7) is None; r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.github_client" and r.levelno == logging.WARNING and "#7" in (msg := r.getMessage()) and "feat" in msg and "gone" in msg
    assert "delete the branch by hand" in msg
def test_pr_merge_fork_logs_info_not_warning(tmp_path, monkeypatch, caplog):
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    def _request(self, method, path, **kw):
        if method == "GET": return {"head": {"ref": "feat", "repo": {"full_name": "fork/r"}}}
        if method == "PUT": return {}
        raise AssertionError(method)
    monkeypatch.setattr(GitHubClient, "_request", _request)
    with caplog.at_level(logging.INFO, logger="ghdag.github_client"): assert client.pr_merge(7) is None
    assert len(caplog.records) == 1 and caplog.records[0].levelno == logging.INFO
    msg = caplog.records[0].getMessage()
    assert "#7" in msg and "feat" in msg
def test_store_unserializable_body_logs_debug_only(tmp_path, caplog):
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    with caplog.at_level(logging.DEBUG, logger="ghdag.github_client"):
        assert client._store_etag_entry("https://api.github.com/s", "e", {"a": object()}) is None
    recs = [r for r in caplog.records if "failed to serialize ETag cache entry" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.DEBUG
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
