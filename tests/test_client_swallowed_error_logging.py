import hashlib, logging, os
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
    url = "https://api.github.com/y"; client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag"); path = client._etag_entry_path(url)
    key = client._etag_disk_key(url); tmp = path.with_name(f".{hashlib.sha256(key.encode()).hexdigest()}.tmp.{os.getpid()}"); tmp.mkdir()
    with caplog.at_level(logging.DEBUG, logger="ghdag.github_client"): assert client._store_etag_entry(url, "e", {"a": 1}) is None
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]; debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(warns) == 1 and str(path) in warns[0].getMessage()
    assert len(debugs) == 1 and debugs[0].name == "ghdag.github_client" and str(tmp) in debugs[0].getMessage()
def test_touch_missing_entry(tmp_path, caplog):
    url = "https://api.github.com/z"; client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag"); path = client._etag_entry_path(url)
    with caplog.at_level(logging.DEBUG, logger="ghdag.github_client"): assert client._touch_etag_entry(url) is None
    r = caplog.records[0]; assert len(caplog.records) == 1 and r.name == "ghdag.github_client" and r.levelno == logging.DEBUG and str(path) in r.getMessage()
def test_pr_merge_branch_delete_failure(tmp_path, monkeypatch, caplog):
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    def _request(self, method, path, **kw):
        if method == "DELETE": raise GitHubApiError("gone", status_code=422)
        return {} if method == "PUT" else {"head": {"ref": "feat"}} if method == "GET" else (_ for _ in ()).throw(AssertionError(method))
    monkeypatch.setattr(GitHubClient, "_request", _request)
    with caplog.at_level(logging.WARNING, logger="ghdag.github_client"): assert client.pr_merge(7) is None; r = caplog.records[0]
    assert len(caplog.records) == 1 and r.name == "ghdag.github_client" and r.levelno == logging.WARNING and "#7" in (msg := r.getMessage()) and "feat" in msg and "gone" in msg
