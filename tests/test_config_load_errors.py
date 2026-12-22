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
    monkeypatch.chdir(tmp_path); (tmp_path / "llm-models.yml").write_text("engines: [\n")
    monkeypatch.setattr(ghdag.llm.engines, "_ENGINE_MODELS", None); monkeypatch.setattr(logging.getLogger(), "handlers", [])
    with pytest.raises(SystemExit) as se: main(["llm", "--list-engines"])
    assert se.value.code == 3 and "error[LLM_MODELS_CONFIG_INVALID]" in (e := capsys.readouterr().err) and "hint:" in e and "Traceback" not in e
def test_vcs_config_errors_are_config_errors(tmp_path):
    (bad := tmp_path / "vcs.yml").write_text("sinks: [\n"); (ok := tmp_path / "ok.yml").write_text("sinks: {}\n")
    for p in (tmp_path, bad): _raises(ConfigError, "VCS_CONFIG_INVALID", _load_config, str(p))
    assert _load_config(str(ok)) == {"sinks": {}}
