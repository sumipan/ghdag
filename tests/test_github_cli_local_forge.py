"""``ghdag.github_cli.cli_main`` against a real ``LocalForge`` on ``tmp_path``."""
from __future__ import annotations

import json
import subprocess

import pytest

from ghdag.forge.local import LocalForge
from ghdag.github_cli import cli_main


@pytest.fixture
def forge_root(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REPOSITORIES",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GHDAG_FORGE", "local")
    monkeypatch.setenv("GHDAG_FORGE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def git_root(forge_root):
    def git(*args):
        subprocess.run(["git", *args], cwd=forge_root, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")
    (forge_root / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-m", "init")
    git("checkout", "-b", "feature")
    (forge_root / "a.txt").write_text("one\ntwo\n")
    git("commit", "-am", "change")
    git("checkout", "main")
    return forge_root


def run(capsys, *argv):
    capsys.readouterr()
    code = cli_main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def _issue(capsys, title="T", body="B"):
    code, out, _ = run(capsys, "issue", "create", "--title", title, "--body", body)
    assert code == 0
    return int(out.strip())


def _pr(capsys):
    code, out, _ = run(
        capsys, "pr", "create", "--base", "main", "--head", "feature",
        "--title", "PT", "--body", "PB",
    )
    assert code == 0
    return int(out.strip().rsplit("/", 1)[1])


# 1. issue writes


def test_issue_create_and_view(forge_root, capsys):
    n = _issue(capsys)
    assert run(capsys, "issue", "view", str(n))[1].strip() == "B"
    code, out, _ = run(capsys, "issue", "create", "--title", "X", "--json", "number")
    assert code == 0
    assert list(json.loads(out)) == ["number"]


def test_issue_create_body_file(forge_root, capsys):
    f = forge_root / "body.md"
    f.write_text("from file")
    code, out, _ = run(capsys, "issue", "create", "--title", "X", "--body-file", str(f))
    assert code == 0
    assert LocalForge(forge_root).issue_get(int(out))["body"] == "from file"


def test_issue_edit(forge_root, capsys):
    n = _issue(capsys)
    f = forge_root / "b.md"
    f.write_text("new body")
    assert run(capsys, "issue", "edit", str(n), "--title", "New", "--body-file", str(f),
               "--add-label", "bug", "--add-label", "x")[0] == 0
    assert run(capsys, "issue", "edit", str(n), "--remove-label", "x")[0] == 0
    issue = LocalForge(forge_root).issue_get(n)
    assert issue["title"] == "New"
    assert issue["body"] == "new body"
    names = [lbl["name"] if isinstance(lbl, dict) else lbl for lbl in issue["labels"]]
    assert names == ["bug"]


def test_issue_comment(forge_root, capsys):
    n = _issue(capsys)
    assert run(capsys, "issue", "comment", str(n), "--body", "hello")[0] == 0
    assert "hello" in json.dumps(LocalForge(forge_root).get_issue_comments(n))


@pytest.mark.parametrize("extra", [[], ["--reason", "not_planned"]])
def test_issue_close(forge_root, capsys, extra):
    n = _issue(capsys)
    assert run(capsys, "issue", "close", str(n), *extra)[0] == 0
    issue = LocalForge(forge_root).issue_get(n)
    assert issue["state"].upper() == "CLOSED"
    if extra:
        assert "not_planned" in json.dumps(issue).lower()


# 2. PR commands


def test_pr_create_view_list(git_root, capsys):
    n = _pr(capsys)
    code, out, _ = run(capsys, "pr", "view", str(n))
    assert code == 0 and isinstance(json.loads(out), dict)
    path = LocalForge(git_root)._pull_path(n)
    stored = json.loads(path.read_text())
    stored["files"] = [{"filename": "a.txt", "status": "modified", "additions": 1, "deletions": 0}]
    path.write_text(json.dumps(stored))
    code, out, _ = run(capsys, "pr", "view", f"#{n}", "--json", "title,files")
    data = json.loads(out)
    assert set(data) == {"title", "files"}
    assert data["title"] == "PT"
    assert set(data["files"][0]) == {"path", "additions", "deletions", "changeType"}
    assert data["files"][0]["path"] == "a.txt"
    assert data["files"][0]["changeType"] == "MODIFIED"
    assert run(capsys, "pr", "list", "--json", "number", "--jq", ".[0].number")[1].strip() == str(n)
    assert json.loads(run(capsys, "pr", "list", "--head", "feature", "--json", "number")[1])
    assert json.loads(run(capsys, "pr", "list", "--head", "zzz", "--json", "number")[1]) == []


def test_pr_create_body_file(git_root, capsys):
    f = git_root / "pb.md"
    f.write_text("file body")
    code, out, _ = run(capsys, "pr", "create", "--base", "main", "--head", "feature",
                       "--title", "T", "--body-file", str(f))
    assert code == 0 and "/pull/" in out
    n = int(out.strip().rsplit("/", 1)[1])
    assert LocalForge(git_root).pr_get(n)["body"] == "file body"


def test_pr_edit_ready_diff_checks(git_root, capsys):
    n = _pr(capsys)
    assert run(capsys, "pr", "edit", f"#{n}", "--title", "X")[0] == 0
    assert LocalForge(git_root).pr_get(n)["title"] == "X"
    assert run(capsys, "pr", "ready", str(n))[0] == 0
    code, out, _ = run(capsys, "pr", "diff", str(n))
    assert code == 0 and "+two" in out
    assert run(capsys, "pr", "checks", str(n))[1] == "local\tcompleted\tsuccess\n"


def test_pr_merge(git_root, capsys):
    n = _pr(capsys)
    assert run(capsys, "pr", "merge", str(n), "--merge", "--delete-branch")[0] == 0
    assert json.loads(run(capsys, "pr", "view", str(n), "--json", "state")[1]) == {"state": "MERGED"}
    branches = subprocess.run(["git", "branch", "--list", "feature"], cwd=git_root,
                              capture_output=True, text=True, check=True).stdout
    assert branches.strip() == ""


# 3. --json filter


def test_json_field_subset(forge_root, capsys):
    n = _issue(capsys)
    code, out, _ = run(capsys, "issue", "view", str(n), "--json", "number,title")
    assert code == 0
    assert list(json.loads(out)) == ["number", "title"]


@pytest.mark.parametrize("cmd", ["issue", "pr"])
def test_json_unknown_field(git_root, capsys, cmd):
    n = _issue(capsys) if cmd == "issue" else _pr(capsys)
    code, _, err = run(capsys, cmd, "view", str(n), "--json", "nope")
    assert code == 1
    assert 'Unknown JSON field: "nope"' in err
    assert "Available fields:" in err
    assert "  title" in err


# 4. simple jq


def test_jq_title(forge_root, capsys):
    n = _issue(capsys, title="Hello")
    assert run(capsys, "issue", "view", str(n), "--json", "title", "--jq", ".title")[1] == "Hello\n"


def test_jq_labels(forge_root, capsys):
    n = _issue(capsys)
    run(capsys, "issue", "edit", str(n), "--add-label", "bug")
    code, out, _ = run(capsys, "issue", "view", str(n), "--json", "labels", "--jq", "[.labels[].name]")
    assert code == 0 and json.loads(out) == ["bug"]


def test_jq_first_number(git_root, capsys):
    n = _pr(capsys)
    out = run(capsys, "pr", "list", "--json", "number", "--jq", ".[0].number")[1]
    assert json.loads(out) == n


# 5. unknown option


def test_unknown_option_hint(forge_root, capsys):
    code, _, err = run(capsys, "issue", "view", "1", "--bogus")
    assert code == 2
    lines = err.splitlines()
    assert lines[0].startswith("error[CLI_USAGE]:")
    assert "accepted arguments:" in lines[1]
    assert "--json" in lines[1] and "number" in lines[1]


# 6. api typed routes


def test_api_milestones(forge_root, capsys):
    code, out, _ = run(capsys, "api", "repos/:owner/:repo/milestones", "-X", "POST",
                       "-f", "title=M", "-f", "description=D")
    assert code == 0 and json.loads(out)["title"] == "M"
    code, out, _ = run(capsys, "api", "repos/:owner/:repo/milestones")
    assert code == 0 and "M" in out


def test_api_issue_lifecycle(forge_root, capsys):
    code, out, _ = run(capsys, "api", "repos/:owner/:repo/issues", "-X", "POST",
                       "-f", "title=T", "-f", "body=B")
    assert code == 0
    n = json.loads(out)["number"]
    path = f"repos/:owner/:repo/issues/{n}"
    assert json.loads(run(capsys, "api", path)[1])["title"] == "T"
    code, out, _ = run(capsys, "api", path, "-X", "PATCH", "-f", "title=U", "-f", "state=closed")
    assert code == 0
    data = json.loads(out)
    assert data["title"] == "U" and data["state"].upper() == "CLOSED"
    run(capsys, "api", path, "-X", "PATCH", "-f", "state=open")
    assert LocalForge(forge_root).issue_get(n)["state"].upper() == "OPEN"
    code, out, _ = run(capsys, "api", f"issues/{n}/timeline")
    assert code == 0 and isinstance(json.loads(out), list)


def test_api_pulls(git_root, capsys):
    n = _pr(capsys)
    code, out, _ = run(capsys, "api", f"repos/:owner/:repo/pulls/{n}")
    assert code == 0 and json.loads(out)["merged"] is False
    code, out, _ = run(capsys, "api", "repos/:owner/:repo/pulls")
    assert code == 0 and [p["number"] for p in json.loads(out)] == [n]


def test_api_repo_root(forge_root, capsys):
    code, out, _ = run(capsys, "api", "repos/local/forge")
    assert code == 0 and json.loads(out)["full_name"] == "local/forge"
    code, _, err = run(capsys, "api", "repos/other/repo")
    assert code == 1 and err.startswith("error[")


def test_api_unsupported(forge_root, capsys):
    code, _, err = run(capsys, "api", "repos/:owner/:repo/unknown-route")
    lines = err.splitlines()
    assert code == 1
    assert lines[0].startswith("error[GITHUB_CLI_API_UNSUPPORTED]:")
    assert lines[1].lstrip().startswith("hint:")
