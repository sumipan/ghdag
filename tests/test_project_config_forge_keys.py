import pytest

from ghdag.config.project import load_project_config, resolve_settings
from ghdag.core.exceptions import ConfigError, GhdagError
from ghdag.forge import LocalForge, _forge_kind, get_forge
from ghdag.github_client import GitHubClient, _resolve_repos, create_github_clients


def _cfg(tmp_path, text: str) -> None:
    d = tmp_path / ".ghdag"
    d.mkdir(exist_ok=True)
    (d / "config.yml").write_text(text, encoding="utf-8")


def test_local_forge_from_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "forge-data"
    root.mkdir()
    _cfg(tmp_path, f"forge: local\nforge_root: {root}\n")
    f = get_forge()
    assert isinstance(f, LocalForge) and f._root == root.resolve()


def test_repositories_from_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    _cfg(tmp_path, "repositories: [own/a, own/b]\n")
    clients = create_github_clients(token="tok")
    assert [c.repo for c in clients] == ["own/a", "own/b"]
    assert GitHubClient(token="tok").repo == "own/a"


@pytest.mark.parametrize(
    ("variable", "key"),
    [
        ("GHDAG_FORGE", "forge"),
        ("GHDAG_FORGE_ROOT", "forge_root"),
        ("GITHUB_REPOSITORIES", "repositories"),
    ],
)
def test_variable_is_refused(tmp_path, monkeypatch, variable, key):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "forge-data"
    root.mkdir()
    _cfg(tmp_path, f"forge: local\nforge_root: {root}\nrepositories: [own/a]\n")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv(variable, "own/x")
    calls = (
        resolve_settings,
        get_forge,
        lambda: GitHubClient(token="tok", repo="own/b", etag_cache_path=tmp_path / "c"),
    )
    for call in calls:
        with pytest.raises(ConfigError) as ei:
            call()
        assert ei.value.code == "ENV_MOVED"
        assert variable in str(ei.value) and key in str(ei.value)
        if variable == "GITHUB_REPOSITORIES":
            assert "ghdag" in str(ei.value)


def test_defaults_without_env_or_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _forge_kind() == "github"
    with pytest.raises(EnvironmentError):
        _resolve_repos()


def test_config_type_and_invalid(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for text, code in (
        ("forge: 3\n", "PROJECT_CONFIG_TYPE"),
        ("repositories: 3\n", "PROJECT_CONFIG_TYPE"),
        ("repositories: [noslash]\n", "PROJECT_CONFIG_INVALID"),
    ):
        _cfg(tmp_path, text)
        with pytest.raises(ConfigError) as ei:
            load_project_config()
        assert ei.value.code == code


def test_forge_unknown_and_unknown_key(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _cfg(tmp_path, "forge: gitlab\n")
    with pytest.raises(ConfigError) as ei:
        get_forge()
    assert ei.value.code == "FORGE_UNKNOWN"
    _cfg(tmp_path, "bogus: true\n")
    with pytest.raises(ConfigError) as ei:
        load_project_config()
    assert ei.value.code == "PROJECT_CONFIG_UNKNOWN_KEY"


def test_github_client_without_repos(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    with pytest.raises(GhdagError):
        GitHubClient(token="tok")
