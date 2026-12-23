import io
import json
import subprocess
import urllib.request
import pytest
from ghdag.core.exceptions import ConfigError, ForgeCapabilityError, GhdagError, GitHubApiError, GitHubGraphQLError, InputFileNotFoundError
from ghdag.dag._process_host import NodeInputError, _normalize_rel
from ghdag.files.append import md_append
from ghdag.files.reader import md_read
from ghdag.forge.local import LocalForge
from ghdag.github_client import GitHubClient
from ghdag.pipeline.order import TemplateOrderBuilder
from ghdag.vcs import GitCommandError, LocalGitSink
def _raises(code, fn, exc_type, base, hint=True):
    with pytest.raises(exc_type) as ei: fn()
    assert isinstance(ei.value, GhdagError) and isinstance(ei.value, base)
    assert ei.value.code == code and (bool(ei.value.hint) or not hint)
    return ei.value
def test_input_file_not_found(tmp_path):
    missing = tmp_path / "missing.md"
    for fn in (lambda: md_read("missing.md", repo_root=tmp_path), lambda: md_append("missing.md", "S", "b", repo_root=tmp_path)):
        assert str(_raises("INPUT_FILE_NOT_FOUND", fn, InputFileNotFoundError, FileNotFoundError)) == f"File not found: {missing}"
    builder = TemplateOrderBuilder(tmp_path)
    for fn in (lambda: builder.build_order("missing", {}), lambda: builder.get_template_hash("missing")):
        exc = _raises("INPUT_FILE_NOT_FOUND", fn, InputFileNotFoundError, FileNotFoundError)
        assert str(exc) == f"template file not found: {missing}" and "missing.md" in exc.hint
def test_local_forge(tmp_path):
    forge = LocalForge(tmp_path)
    assert str(_raises("LOCAL_FORGE_NUMBER_INVALID", lambda: forge._force_next_number(0), ConfigError, ValueError)) == "number must be >= 1"
    exc = _raises("FORGE_CAPABILITY_UNSUPPORTED", lambda: forge.graphql("{}"), ForgeCapabilityError, NotImplementedError)
    assert str(exc) == "LocalForge does not support GraphQL" and "GitHubClient" in exc.hint
def test_git_sink(tmp_path):
    sink = LocalGitSink.create(tmp_path, owner="t", allow_prefixes=["notes/"])
    exc = _raises("GIT_COMMAND_FAILED", lambda: sink._git("no-such-subcommand"), GitCommandError, RuntimeError)
    assert str(exc).startswith("git no-such-subcommand failed (1): ")
    rebase = subprocess.CompletedProcess(["git"], 1, "", "fatal: refused\n")
    exc = _raises("GIT_COMMAND_FAILED", lambda: sink._handle_rebase_failure("origin/main", rebase), GitCommandError, RuntimeError)
    assert str(exc) == "git rebase failed: fatal: refused"
def test_node_input_error(tmp_path):
    exc = _raises("NODE_INPUT_INVALID", lambda: _normalize_rel("../x", str(tmp_path)), NodeInputError, ValueError)
    assert isinstance(exc, ConfigError) and exc.path == "../x" and exc.reason == str(exc) == "path outside base directory"
def test_pr_ready(tmp_path, monkeypatch):
    client = GitHubClient(token="t", repo="o/r", etag_cache_path=tmp_path / "etag")
    monkeypatch.setattr(GitHubClient, "_request", lambda self, *a, **k: {})
    exc = _raises("GITHUB_NODE_ID_MISSING", lambda: client.pr_ready(7), GitHubGraphQLError, RuntimeError)
    assert str(exc) == "PR #7: node_id not found" and isinstance(exc, GitHubApiError)
    monkeypatch.setattr(GitHubClient, "_request", lambda self, *a, **k: {"node_id": "N"})
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps({"errors": ["boom"]}).encode()))
    exc = _raises("GITHUB_GRAPHQL_ERROR", lambda: client.pr_ready(7), GitHubGraphQLError, GitHubApiError, hint=False)
    assert str(exc) == "GraphQL error: ['boom']" and exc.status_code == 200 and isinstance(exc, RuntimeError)
