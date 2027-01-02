"""Engine registry, engine module loading and call observer loading/notification.

Process-wide tables are saved and restored around every test. Modules are
written under ``tmp_path`` and imported with cwd set to ``tmp_path``.
"""

from __future__ import annotations

import dataclasses
import sys
import textwrap

import pytest

from ghdag.config.env import MOVED_ENV
from ghdag.core.engine_spec import ENGINE_SPECS
from ghdag.core.exceptions import ConfigError
from ghdag.llm import engines, registry
from ghdag.llm.observers import load_call_observers, notify_call_observers

NEW_ENGINE = "zz-test-engine"
NEW_MODEL = "zz-model-1"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in MOVED_ENV:
        monkeypatch.delenv(name, raising=False)
    specs = dict(ENGINE_SPECS)
    defaults = dict(engines.ENGINE_DEFAULTS)
    loaded = set(registry._LOADED_MODULES)
    modules = set(sys.modules)
    monkeypatch.setattr(engines, "_ENGINE_MODELS", engines._ENGINE_MODELS)
    monkeypatch.setattr(registry, "_LOAD_COMPLETE", False)
    monkeypatch.setattr(registry, "_LOADING", False)
    yield
    ENGINE_SPECS.clear()
    ENGINE_SPECS.update(specs)
    engines.ENGINE_DEFAULTS.clear()
    engines.ENGINE_DEFAULTS.update(defaults)
    registry._LOADED_MODULES.clear()
    registry._LOADED_MODULES.update(loaded)
    for name in set(sys.modules) - modules:
        mod = sys.modules[name]
        if str(tmp_path) in str(getattr(mod, "__file__", None) or ""):
            del sys.modules[name]


@pytest.fixture
def modname(tmp_path):
    return "mod_" + tmp_path.name.replace("-", "_")


def new_spec(name=NEW_ENGINE):
    base = next(iter(ENGINE_SPECS.values()))
    return dataclasses.replace(base, name=name, default_model=NEW_MODEL)


def write_module(tmp_path, name, body):
    (tmp_path / f"{name}.py").write_text(textwrap.dedent(body))


def write_config(tmp_path, *modules):
    (tmp_path / ".ghdag").mkdir(exist_ok=True)
    lines = "\n".join(f"  - {m}" for m in modules)
    (tmp_path / ".ghdag" / "config.yml").write_text(f"engine_modules:\n{lines}\n")


def test_register_engine_is_listed_with_default_model():
    registry.register_engine(new_spec())
    assert NEW_ENGINE in engines.list_engines()
    assert engines.validate_engine_model(NEW_ENGINE, None) == NEW_MODEL


@pytest.mark.parametrize("name", ["Bad Name", ""])
def test_register_engine_rejects_invalid_name(name):
    with pytest.raises(ConfigError) as err:
        registry.register_engine(new_spec(name))
    assert err.value.code == "ENGINE_NAME_INVALID"


def test_register_engine_rejects_duplicate():
    registry.register_engine(new_spec())
    with pytest.raises(ConfigError) as err:
        registry.register_engine(new_spec())
    assert err.value.code == "ENGINE_ALREADY_REGISTERED"


def test_load_engine_modules_imports_once_per_process(tmp_path, modname):
    write_module(
        tmp_path,
        modname,
        f"""
        import dataclasses
        from ghdag.core.engine_spec import ENGINE_SPECS
        from ghdag.llm.registry import register_engine

        base = next(iter(ENGINE_SPECS.values()))
        register_engine(dataclasses.replace(base, name={NEW_ENGINE!r}, default_model={NEW_MODEL!r}))
        """,
    )
    write_config(tmp_path, modname)
    before = list(sys.path)
    registry.load_engine_modules()
    assert NEW_ENGINE in ENGINE_SPECS
    assert sys.path == before
    write_config(tmp_path, "missing_" + modname)
    registry.load_engine_modules()


def test_load_engine_modules_import_failure(tmp_path, modname):
    bad = "missing_" + modname
    write_config(tmp_path, bad)
    before = list(sys.path)
    with pytest.raises(ConfigError) as err:
        registry.load_engine_modules()
    assert err.value.code == "ENGINE_MODULE_IMPORT_FAILED"
    assert bad in str(err.value)
    assert sys.path == before


def test_load_call_observers_returns_callables_in_order(tmp_path, modname):
    write_module(
        tmp_path,
        modname,
        """
        def first(event):
            pass

        def second(event):
            pass
        """,
    )
    before = list(sys.path)
    got = load_call_observers([f"{modname}:second", f"{modname}:first"])
    mod = sys.modules[modname]
    assert got == (mod.second, mod.first)
    assert sys.path == before


@pytest.mark.parametrize(
    "template",
    ["nocolon", ":x", "missing_{m}:x", "{m}:absent", "{m}:VALUE"],
)
def test_load_call_observers_rejects_bad_names(tmp_path, modname, template):
    write_module(tmp_path, modname, "VALUE = 3\n")
    name = template.format(m=modname)
    before = list(sys.path)
    with pytest.raises(ConfigError) as err:
        load_call_observers([name])
    assert name in str(err.value)
    assert sys.path == before


def test_notify_call_observers_continues_after_failure():
    calls = []
    event = object()

    def boom(_):
        raise RuntimeError("observer failed")

    notify_call_observers(
        [lambda e: calls.append(("a", e)), boom, lambda e: calls.append(("c", e))],
        event,
    )
    assert calls == [("a", event), ("c", event)]


def _adapter_spec(name, modname_):
    return dataclasses.replace(new_spec(name), output_adapter=f"{modname_}:A")


def test_register_engine_refuses_incomplete_adapter(tmp_path, monkeypatch, modname):
    write_module(
        tmp_path,
        modname,
        """
        from ghdag.llm import EngineOutputAdapterBase
        class A(EngineOutputAdapterBase):
            usage_probe_argv = None
        class B:
            pass
        """,
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    spec = dataclasses.replace(new_spec("zz-bad-adapter"), output_adapter=f"{modname}:B")
    with pytest.raises(ConfigError) as ei:
        registry.register_engine(spec)
    assert ei.value.code == "ENGINE_SPEC_INVALID"
    assert f"{modname}.B" in ei.value.message
    assert "usage_probe_argv" in ei.value.message
    assert "EngineOutputAdapterBase" in ei.value.hint
    assert "zz-bad-adapter" not in ENGINE_SPECS
    assert "zz-bad-adapter" not in engines.ENGINE_DEFAULTS


def test_register_engine_suggests_misspelled_method(tmp_path, monkeypatch, modname):
    write_module(
        tmp_path,
        modname,
        """
        from ghdag.llm import EngineOutputAdapterBase
        class A:
            pass
        for _n in (
            "extract_result_text", "extract_token_usage", "extract_quota_windows",
            "extract_session_id", "extract_error", "classify_failure",
            "command_streams", "extract_result_event_count", "reconstruct_stream_text",
            "quota_windows_from_usage", "extract_final_text",
        ):
            setattr(A, _n, getattr(EngineOutputAdapterBase, _n))
        A.usage_probe_arg = EngineOutputAdapterBase.usage_probe_argv
        """,
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ConfigError) as ei:
        registry.register_engine(_adapter_spec("zz-typo-adapter", modname))
    assert "did you mean usage_probe_arg for usage_probe_argv?" in ei.value.message
    assert "zz-typo-adapter" not in ENGINE_SPECS


def test_register_engine_accepts_adapter_subclass_and_none(tmp_path, monkeypatch, modname):
    write_module(
        tmp_path,
        modname,
        """
        from ghdag.llm import EngineOutputAdapterBase
        class A(EngineOutputAdapterBase):
            pass
        """,
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    registry.register_engine(_adapter_spec("zz-good-adapter", modname))
    registry.register_engine(dataclasses.replace(new_spec("zz-no-adapter"), output_adapter=None))
    assert "zz-good-adapter" in ENGINE_SPECS and "zz-no-adapter" in ENGINE_SPECS
