import inspect, logging, pytest, ghdag.llm.engines
from ghdag.cli.main import main
from ghdag.core.exceptions import ConfigError
from ghdag.llm._config import ConfigLoadError, load_engine_models
from ghdag.vcs.factory import VCS_SINK_KEYS, _load_config, get_sink
from ghdag.vcs.sink import GitSink, NullSink
def _raises(exc_type, code, fn, path, chained=True):
    with pytest.raises(exc_type) as ei: fn(path)
    assert ei.value.code == code and str(path) in ei.value.hint and (ei.value.__cause__ is not None) == chained
def test_models_file_errors_are_config_load_errors(tmp_path):
    (bad := tmp_path / "bad.yml").write_text("engines: [\n"); (ok := tmp_path / "ok.yml").write_text("engines:\n  claude: [opus]\n")
    _raises(ConfigLoadError, "LLM_MODELS_CONFIG_INVALID", load_engine_models, tmp_path / "missing.yml", chained=False)
    for p in (tmp_path, bad): _raises(ConfigLoadError, "LLM_MODELS_CONFIG_INVALID", load_engine_models, p)
    assert load_engine_models(ok) == {"claude": ["opus"]}
def test_list_engines_with_broken_models_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path); (tmp_path / ".ghdag").mkdir(); (tmp_path / ".ghdag" / "models.yml").write_text("engines: [\n")
    monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", None); monkeypatch.setattr(logging.getLogger(), "handlers", [])
    with pytest.raises(SystemExit) as se: main(["llm", "--list-engines"])
    assert se.value.code == 3 and "error[LLM_MODELS_CONFIG_INVALID]" in (e := capsys.readouterr().err) and "hint:" in e and "Traceback" not in e
def test_vcs_config_errors_are_config_errors(tmp_path):
    (bad := tmp_path / "vcs.yml").write_text("sinks: [\n"); (ok := tmp_path / "ok.yml").write_text("sinks: {}\n")
    for p in (tmp_path, bad): _raises(ConfigError, "VCS_CONFIG_INVALID", _load_config, str(p))
    assert _load_config(str(ok)) == {"sinks": {}}

def _project(tmp_path, monkeypatch, config=None):
    monkeypatch.chdir(tmp_path); monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", None)
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    if config is not None: (tmp_path / ".ghdag" / "config.yml").write_text(config)
def test_dot_ghdag_models_file_is_loaded(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch); (tmp_path / ".ghdag" / "models.yml").write_text("engines:\n  claude: [opus]\n")
    assert load_engine_models() == {"claude": ["opus"]}
def test_no_models_file_is_unrestricted_for_every_engine(tmp_path, monkeypatch):
    from ghdag.core.engine_spec import ENGINE_SPECS
    _project(tmp_path, monkeypatch)
    assert load_engine_models() == {name: [] for name in ENGINE_SPECS}
def test_cwd_llm_models_file_raises_moved(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch); (tmp_path / "llm-models.yml").write_text("engines:\n  claude: [opus]\n")
    with pytest.raises(ConfigError) as ei: load_engine_models()
    assert ei.value.code == "LLM_MODELS_FILE_MOVED" and ".ghdag/models.yml" in ei.value.hint
def test_missing_models_key_path_raises(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, "models: some/missing.yml\n")
    with pytest.raises(ConfigLoadError) as ei: load_engine_models()
    assert ei.value.code == "LLM_MODELS_CONFIG_INVALID" and "missing.yml" in str(ei.value) and "models" in ei.value.hint
def test_models_key_wins_over_default_file(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, "models: other/models.yml\n")
    (tmp_path / "other").mkdir(); (tmp_path / "other" / "models.yml").write_text("engines:\n  claude: [sonnet]\n")
    (tmp_path / ".ghdag" / "models.yml").write_text("engines:\n  claude: [opus]\n")
    assert load_engine_models() == {"claude": ["sonnet"]}
def test_list_models_moved_file_and_missing_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    for setup, code in (
        (lambda: (tmp_path / "llm-models.yml").write_text("engines: {}\n"), "LLM_MODELS_FILE_MOVED"),
        (lambda: (tmp_path / "llm-models.yml").unlink() or (tmp_path / ".ghdag" / "config.yml").write_text("models: some/missing.yml\n"), "LLM_MODELS_CONFIG_INVALID"),
    ):
        _project(tmp_path, monkeypatch); setup()
        with pytest.raises(SystemExit) as se: main(["llm", "--list-models", "--engine", "claude"])
        assert se.value.code == 3 and f"error[{code}]:" in (e := capsys.readouterr().err) and "hint:" in e and "Traceback" not in e


def _vcs(tmp_path, monkeypatch, text):
    monkeypatch.chdir(tmp_path); (tmp_path / ".ghdag").mkdir(exist_ok=True)
    if text is not None: (tmp_path / ".ghdag" / "vcs.yml").write_text(text)
_SINK = "  {n}:\n    repo_root: {r}\n    branch: main\n    owner: o\n    allow_prefixes: [x/]\n"
def _sink(tmp_path, n, extra=""): return _SINK.format(n=n, r=tmp_path) + extra
def test_vcs_sink_keys_match_git_sink_signature():
    params = set(inspect.signature(GitSink.__init__).parameters) - {"self", "name", "audit_path"}
    assert VCS_SINK_KEYS == params
def test_models_unknown_top_level_key(tmp_path):
    (p := tmp_path / "m.yml").write_text("engines:\n  claude: [opus]\nextra: 1\n")
    with pytest.raises(ConfigLoadError) as ei: load_engine_models(p)
    assert ei.value.code == "LLM_MODELS_UNKNOWN_KEY" and "extra" in str(ei.value) and "engines" in ei.value.hint
@pytest.fixture
def engine_tables(tmp_path, monkeypatch):
    import sys
    from ghdag.core.engine_spec import ENGINE_SPECS
    from ghdag.llm import registry
    specs, defaults = dict(ENGINE_SPECS), dict(ghdag.llm.engines.ENGINE_DEFAULTS)
    loaded, modules = set(registry._LOADED_MODULES), set(sys.modules)
    monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", ghdag.llm.engines._ENGINE_MODELS)
    monkeypatch.setattr(registry, "_LOAD_COMPLETE", registry._LOAD_COMPLETE)
    yield
    ENGINE_SPECS.clear(); ENGINE_SPECS.update(specs)
    ghdag.llm.engines.ENGINE_DEFAULTS.clear(); ghdag.llm.engines.ENGINE_DEFAULTS.update(defaults)
    registry._LOADED_MODULES.clear(); registry._LOADED_MODULES.update(loaded)
    for n in set(sys.modules) - modules:
        if str(tmp_path) in str(getattr(sys.modules[n], "__file__", None) or ""): del sys.modules[n]
def test_models_unknown_engine_name_via_config_path(tmp_path, engine_tables):
    (p := tmp_path / "m.yml").write_text("engines:\n  cluade: [x]\n")
    with pytest.raises(ConfigLoadError) as ei: load_engine_models(p)
    e = ei.value
    assert e.code == "LLM_MODELS_UNKNOWN_ENGINE" and e.exit_code == 3 and "cluade" in str(e)
    assert "claude" in e.hint and "cursor" in e.hint and "did you mean 'claude' for 'cluade'?" in e.hint
def test_models_unknown_engine_name_via_root(tmp_path, engine_tables):
    (tmp_path / ".ghdag").mkdir(); (tmp_path / ".ghdag" / "models.yml").write_text("engines:\n  mine: [a]\n")
    with pytest.raises(ConfigLoadError) as ei: load_engine_models(root=tmp_path)
    assert ei.value.code == "LLM_MODELS_UNKNOWN_ENGINE" and "mine" in str(ei.value)
def test_models_registered_engine_name_allowed(tmp_path, engine_tables):
    import dataclasses
    from ghdag.core.engine_spec import ENGINE_SPECS
    from ghdag.llm.registry import register_engine
    register_engine(dataclasses.replace(next(iter(ENGINE_SPECS.values())), name="mine"))
    (p := tmp_path / "m.yml").write_text("engines:\n  mine: [a]\n  claude: [b]\n")
    assert load_engine_models(p) == {"mine": ["a"], "claude": ["b"]}
def test_models_engine_from_engine_modules_allowed(tmp_path, monkeypatch, engine_tables):
    from ghdag.llm import registry
    mod = "mod_" + tmp_path.name.replace("-", "_")
    (tmp_path / f"{mod}.py").write_text(
        "import dataclasses\n"
        "from ghdag.core.engine_spec import ENGINE_SPECS\n"
        "from ghdag.llm.registry import register_engine\n"
        "register_engine(dataclasses.replace(next(iter(ENGINE_SPECS.values())), name='mine'))\n")
    (tmp_path / ".ghdag").mkdir(); (tmp_path / ".ghdag" / "config.yml").write_text(f"engine_modules:\n  - {mod}\n")
    (p := tmp_path / "m.yml").write_text("engines:\n  mine: [a]\n")
    monkeypatch.chdir(tmp_path); monkeypatch.setattr(registry, "_LOAD_COMPLETE", False)
    assert load_engine_models(p) == {"mine": ["a"]}
def test_vcs_unknown_top_level_key(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks:\n" + _sink(tmp_path, "a") + "audit_paht: x\n")
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_UNKNOWN_KEY" and "audit_paht" in str(ei.value)
    assert ei.value.hint == "Allowed: sinks" and "audit_path" not in ei.value.hint
def test_vcs_top_level_audit_path_moved(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "audit_path: audit.jsonl\nsinks:\n" + _sink(tmp_path, "a"))
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_UNKNOWN_KEY"
    assert str(tmp_path / ".ghdag" / "vcs.yml") in str(ei.value) and "audit_path" in str(ei.value)
    assert ei.value.hint.startswith("Allowed: sinks") and ".ghdag/config.yml" in ei.value.hint
def test_vcs_audit_path_from_project_config(tmp_path, monkeypatch):
    from pathlib import Path
    from ghdag.config.project import resolve_settings
    _vcs(tmp_path, monkeypatch, "sinks:\n" + _sink(tmp_path, "a"))
    (tmp_path / ".ghdag" / "config.yml").write_text("audit_path: logs/audit.jsonl\n")
    sink = get_sink("a")
    assert isinstance(sink, GitSink)
    assert resolve_settings().audit_path and sink.audit_path == Path(resolve_settings().audit_path)
def test_vcs_unknown_key_in_other_sink(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks:\n" + _sink(tmp_path, "a") + _sink(tmp_path, "b", "    pussh: manual\n"))
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_UNKNOWN_KEY" and "sinks.b.pussh" in str(ei.value) and "push" in ei.value.hint
def test_vcs_sink_not_mapping(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks:\n" + _sink(tmp_path, "a") + "  b: [1]\n")
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_INVALID" and "sinks.b" in str(ei.value)
def test_vcs_sinks_not_mapping(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks: [1]\n")
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_INVALID"
def test_vcs_valid_config_returns_git_sink(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks:\n" + _sink(tmp_path, "a", "    remote: origin\n    push: manual\n    layer: l\n"))
    assert isinstance(get_sink("a"), GitSink)
def test_vcs_no_config_returns_null_sink(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, None)
    assert isinstance(get_sink("a"), NullSink)

def test_load_engine_models_root_reads_root_ghdag(tmp_path, monkeypatch):
    (tmp_path / "proj" / ".ghdag").mkdir(parents=True)
    (tmp_path / "proj" / ".ghdag" / "models.yml").write_text("engines:\n  claude: [opus]\n")
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    assert load_engine_models(root=tmp_path / "proj") == {"claude": ["opus"]}
def test_load_engine_models_root_without_models_is_unrestricted(tmp_path):
    from ghdag.core.engine_spec import ENGINE_SPECS
    assert load_engine_models(root=tmp_path) == {name: [] for name in ENGINE_SPECS}
def test_load_engine_models_root_and_config_path_raise(tmp_path):
    with pytest.raises(TypeError) as ei:
        load_engine_models(tmp_path / "m.yml", root=tmp_path)
    assert ei.value.code == "LLM_MODELS_ARGUMENT_CONFLICT"
def test_vcs_sinks_null_is_refused(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks:\n")
    with pytest.raises(ConfigError) as ei: get_sink("a")
    assert ei.value.code == "VCS_CONFIG_INVALID"
    assert "sinks" in ei.value.message and "sinks" in ei.value.hint
def test_vcs_sinks_empty_mapping_is_accepted(tmp_path, monkeypatch):
    _vcs(tmp_path, monkeypatch, "sinks: {}\n")
    assert _load_config(str(tmp_path / ".ghdag" / "vcs.yml")) == {"sinks": {}}
    with pytest.raises(ConfigError): get_sink("a")
@pytest.mark.parametrize("text,index", [('engine_modules: [""]\n', 0), ('engine_modules: [a, "  "]\n', 1)])
def test_empty_engine_module_name_is_refused(tmp_path, text, index):
    from ghdag.config.project import load_project_config
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    (tmp_path / ".ghdag" / "config.yml").write_text(text)
    with pytest.raises(ConfigError) as ei: load_project_config(tmp_path)
    assert ei.value.code == "PROJECT_CONFIG_INVALID"
    assert f"engine_modules[{index}]" in ei.value.message
    assert "engine_modules: [" in ei.value.hint
