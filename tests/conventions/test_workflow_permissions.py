from pathlib import Path

import yaml


def test_github_workflows_top_level_permissions():
    root = Path(__file__).resolve().parents[2]
    workflows_dir = root / ".github" / "workflows"
    paths = sorted(workflows_dir.glob("*.yml")) + sorted(workflows_dir.glob("*.yaml"))
    assert paths, f"no workflow files under {workflows_dir}"

    for path in paths:
        data = yaml.safe_load(path.read_text())
        assert isinstance(data, dict), f"{path}: expected top-level mapping"
        perms = data.get("permissions")
        assert isinstance(perms, dict), f"{path}: missing top-level permissions mapping"
        assert perms.get("contents") == "read", (
            f"{path}: top-level permissions.contents must be read, got {perms.get('contents')!r}"
        )
        for key, value in perms.items():
            if isinstance(value, str) and value == "write":
                raise AssertionError(f"{path}: top-level permission {key!r} must not be write")

    release_path = workflows_dir / "release.yml"
    release = yaml.safe_load(release_path.read_text())
    release_job = release["jobs"]["release"]
    job_perms = release_job.get("permissions")
    assert isinstance(job_perms, dict), "release.yml release job: missing permissions mapping"
    assert job_perms.get("contents") == "write", (
        f"release.yml release job: permissions.contents must be write, got {job_perms.get('contents')!r}"
    )