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
def test_missing_path_sites(tmp_path):
    from ghdag.io.exec_jsonl import validate
    from ghdag.tool.registry import ToolRegistry
    from ghdag.workflow.loader import collect_workflows, load_workflows
    missing = tmp_path / "nope"
    for fn in (lambda: collect_workflows(missing), lambda: load_workflows(missing), lambda: ToolRegistry.discover(missing)):
        exc = _raises("INPUT_FILE_NOT_FOUND", fn, InputFileNotFoundError, FileNotFoundError)
        assert str(exc) == f"Directory not found: {missing}"
    exc = _raises("INPUT_FILE_NOT_FOUND", lambda: validate(missing), InputFileNotFoundError, FileNotFoundError)
    assert str(exc) == f"File not found: {missing}"
def test_dag_engine_quota_state_path_missing(tmp_path):
    from ghdag.dag.engine import DagConfig, DagEngine
    config = DagConfig(exec_jsonl_path=tmp_path / "q")
    config.quota_state_path = None
    exc = _raises("DAG_QUOTA_STATE_PATH_MISSING", lambda: DagEngine(config), ConfigError, ValueError)
    assert str(exc) == "DagConfig.quota_state_path must be set"
def test_local_forge_lock_timeouts(tmp_path, monkeypatch):
    import itertools
    from types import SimpleNamespace
    from ghdag.core.exceptions import ForgeLockTimeoutError
    from ghdag.io.atomic import file_lock
    forge = LocalForge(tmp_path)
    monkeypatch.setattr(
        "ghdag.io.atomic.time",
        SimpleNamespace(monotonic=itertools.count(0, 100).__next__, sleep=lambda s: None),
    )
    forge._forge.mkdir(parents=True, exist_ok=True)
    with file_lock(forge._lock_path):
        exc = _raises("FORGE_LOCK_TIMEOUT", forge._allocate_number, ForgeLockTimeoutError, TimeoutError)
    assert "forge counter lock" in str(exc)
    assert str(forge._lock_path) in exc.hint
    forge._issues_dir.mkdir(parents=True, exist_ok=True)
    comments_lock = forge._issues_dir / "1.comments.lock"
    def enter():
        with forge._comments_lock(1): pass
    with file_lock(comments_lock):
        exc = _raises("FORGE_LOCK_TIMEOUT", enter, ForgeLockTimeoutError, TimeoutError)
    assert "comment lock" in str(exc)
    assert str(comments_lock) in exc.hint
    assert forge._lock_path.exists() and comments_lock.exists()
def test_builtin_catch_compat(tmp_path):
    import argparse
    from ghdag.dag.engine import DagConfig, DagEngine
    from ghdag.tool.cli import cmd_tools_list
    from ghdag.tool.registry import ToolRegistry
    from ghdag.workflow.loader import load_workflows
    missing = tmp_path / "nope"
    with pytest.raises(FileNotFoundError): ToolRegistry.discover(missing)
    with pytest.raises(FileNotFoundError): load_workflows(missing)
    config = DagConfig(exec_jsonl_path=tmp_path / "q")
    config.quota_state_path = None
    with pytest.raises(ValueError): DagEngine(config)
    with pytest.raises(GhdagError) as ei:
        cmd_tools_list(argparse.Namespace(path=str(missing), output_json=False))
    assert ei.value.code == "TOOLS_DIR_NOT_FOUND"
def test_file_lock_negative_timeout(tmp_path):
    from ghdag.io.atomic import file_lock
    def fn():
        with file_lock(tmp_path / "l.lock", timeout=-1): pass
    assert str(_raises("FILE_LOCK_TIMEOUT_NEGATIVE", fn, ConfigError, ValueError)) == "timeout must not be negative, got -1"
def test_load_engine_models_argument_conflict(tmp_path):
    from ghdag.llm._config import EngineModelsArgumentError, load_engine_models
    exc = _raises("LLM_MODELS_ARGUMENT_CONFLICT", lambda: load_engine_models(tmp_path / "m.yml", root=tmp_path), EngineModelsArgumentError, TypeError)
    assert str(exc) == "load_engine_models: pass config_path or root, not both"
def test_parse_context_invalid_arg():
    from ghdag.workflow.render import parse_context
    assert str(_raises("RENDER_CONTEXT_ARG_INVALID", lambda: parse_context(["novalue"]), ConfigError, ValueError)) == "not in key=value form: 'novalue'"
def test_render_template_missing_file(tmp_path):
    from ghdag.workflow.render import render_template
    missing = tmp_path / "none.sh"
    exc = _raises("INPUT_FILE_NOT_FOUND", lambda: render_template(missing, {}), InputFileNotFoundError, FileNotFoundError)
    assert str(exc) == f"template file not found: {missing}" and str(missing) in exc.hint
def test_render_template_undefined_variable(tmp_path):
    from ghdag.pipeline.order import TemplateVariableError
    from ghdag.workflow.render import render_template
    t = tmp_path / "t.sh"
    t.write_text("echo $missing\n")
    exc = _raises("TEMPLATE_UNDEFINED_VARIABLE", lambda: render_template(t, {}), TemplateVariableError, KeyError)
    assert str(exc).startswith("template render error (") and "undefined variables: ['missing']" in str(exc)
