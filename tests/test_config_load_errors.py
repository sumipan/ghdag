import logging, pytest, ghdag.llm.engines
from ghdag.cli.main import main
from ghdag.core.exceptions import ConfigError
from ghdag.llm._config import ConfigLoadError, load_engine_models
from ghdag.vcs.factory import _load_config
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
