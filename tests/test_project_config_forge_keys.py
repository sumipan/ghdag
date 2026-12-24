import pytest

from ghdag.config.project import load_project_config
from ghdag.core.exceptions import ConfigError, GhdagError
from ghdag.forge import LocalForge, _forge_kind, get_forge
from ghdag.github_client import GitHubClient, _resolve_repos, create_github_clients


def _cfg(tmp_path, text: str) -> None:
    d = tmp_path / ".ghdag"
    d.mkdir(exist_ok=True)
    (d / "config.yml").write_text(text, encoding="utf-8")


def test_local_forge_from_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHDAG_FORGE", raising=False)
    monkeypatch.delenv("GHDAG_FORGE_ROOT", raising=False)
    root = tmp_path / "forge-data"
    root.mkdir()
    _cfg(tmp_path, f"forge: local\nforge_root: {root}\n")
    f = get_forge()
    assert isinstance(f, LocalForge) and f._root == root.resolve()


def test_repositories_from_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_REPOSITORIES", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    _cfg(tmp_path, "repositories: [own/a, own/b]\n")
    clients = create_github_clients(token="tok")
    assert [c.repo for c in clients] == ["own/a", "own/b"]
    assert GitHubClient(token="tok").repo == "own/a"


def test_env_wins_over_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _cfg(tmp_path, "forge: local\nrepositories: [own/a]\n")
    monkeypatch.setenv("GHDAG_FORGE", "github")
    monkeypatch.setenv("GITHUB_REPOSITORIES", "own/x")
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert isinstance(get_forge(), GitHubClient)
    assert [c.repo for c in create_github_clients(token="tok")] == ["own/x"]


def test_defaults_without_env_or_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for v in ("GHDAG_FORGE", "GHDAG_FORGE_ROOT", "GITHUB_REPOSITORIES"):
        monkeypatch.delenv(v, raising=False)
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
    monkeypatch.delenv("GHDAG_FORGE", raising=False)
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
    monkeypatch.delenv("GITHUB_REPOSITORIES", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    with pytest.raises(GhdagError):
        GitHubClient(token="tok")
