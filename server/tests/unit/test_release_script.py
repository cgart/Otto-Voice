"""Tests for the generic release script.

These tests exercise scripts/release.sh in isolated temporary git repositories
with a local bare remote and a minimal server package. They never tag, push or
publish anything from the real repository.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "release.sh"


def _make_fake_uv(tmp_path: Path) -> dict[str, str]:
    """Create a minimal fake uv executable that produces deterministic wheels."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Use an isolated gitconfig so the tests do not depend on the user's
    # git defaults and always use "main" as the initial branch name.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[init]\n    defaultBranch = main\n")

    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        '#!/usr/bin/env python3\n'
        'import os\n'
        'import re\n'
        'import sys\n'
        'import zipfile\n\n'
        'def main():\n'
        '    if "build" not in sys.argv[1:]:\n'
        '        return 0\n'
        '    cwd = os.getcwd()\n'
        '    version = "0.0.0"\n'
        '    toml = os.path.join(cwd, "pyproject.toml")\n'
        '    if os.path.exists(toml):\n'
        '        with open(toml) as f:\n'
        '            for line in f:\n'
        '                m = re.match(r\'version\\s*=\\s*"([^"]+)"\', line)\n'
        '                if m:\n'
        '                    version = m.group(1)\n'
        '                    break\n'
        '    dist = os.path.join(cwd, "dist")\n'
        '    os.makedirs(dist, exist_ok=True)\n'
        '    wheel_name = f"otto_voice-{version}-py3-none-any.whl"\n'
        '    wheel_path = os.path.join(dist, wheel_name)\n'
        '    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:\n'
        '        zf.writestr("otto_voice/__init__.py", "")\n'
        '        zf.writestr(\n'
        '            f"otto_voice-{version}.dist-info/METADATA",\n'
        '            f"Name: otto-voice\\nVersion: {version}\\n",\n'
        '        )\n'
        '    print(f"Successfully built {wheel_name}")\n'
        '    return 0\n\n'
        'if __name__ == "__main__":\n'
        '    sys.exit(main())\n'
    )
    fake_uv.chmod(0o755)

    env = os.environ.copy()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    return env


def _tag_exists(repo: Path, tag: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _remote_tag_exists(remote: Path, tag: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(remote), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _make_repo(tmp_path: Path, env: dict[str, str]) -> Path:
    """Create a temp git repo with a simple tracked server package and a bare remote."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()

    subprocess.run(["git", "init", "--bare", str(remote)], check=True, env=env)
    subprocess.run(["git", "init", str(repo)], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "release-test@example.invalid"],
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Release Test"],
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", str(remote)],
        check=True,
        env=env,
    )

    server = repo / "server"
    pkg = server / "otto_voice"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n')
    tests = server / "tests" / "unit"
    tests.mkdir(parents=True)
    (tests / "test_dummy.py").write_text("def test_ok():\n    assert True\n")
    pyproject = server / "pyproject.toml"
    pyproject.write_text(
        '[project]\n'
        'name = "otto-voice"\n'
        'version = "0.1.0"\n'
        'description = "Otto Voice test package"\n'
        'requires-python = ">=3.11,<3.12"\n\n'
        '[build-system]\n'
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        '[tool.setuptools.packages.find]\n'
        'where = ["."]\n'
        'include = ["otto_voice*"]\n'
    )

    integration = repo / "custom_components" / "otto_voice"
    integration.mkdir(parents=True)
    (integration / "manifest.json").write_text(
        '{\n'
        '  "domain": "otto_voice",\n'
        '  "name": "Otto Voice",\n'
        '  "version": "0.1.0"\n'
        '}\n'
    )

    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "initial"],
        check=True,
        env=env,
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"],
        check=True,
        env=env,
    )
    return repo


def _run(
    repo: Path,
    env: dict[str, str],
    *args: str,
    check: bool = True,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = ["bash", str(SCRIPT), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd or repo),
        capture_output=True,
        text=True,
        env=env,
        check=check,
    )


def test_runs_from_subdirectory(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    subdir = repo / "server" / "tests"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--no-tests",
        "--no-push",
        "--dry-run",
        cwd=subdir,
    )
    assert result.returncode == 0
    assert (repo / "dist" / "otto_voice-1.2.3-py3-none-any.whl").exists()


@pytest.fixture
def env_and_repo(tmp_path: Path) -> tuple[dict[str, str], Path]:
    env = _make_fake_uv(tmp_path)
    repo = _make_repo(tmp_path, env)
    return env, repo


def test_release_commit_syncs_server_and_integration_versions(
    env_and_repo: tuple[dict[str, str], Path],
) -> None:
    env, repo = env_and_repo

    result = _run(repo, env, "1.2.3", "--no-tests", "--no-push")

    assert result.returncode == 0
    tagged_manifest = json.loads(
        subprocess.check_output(
            [
                "git",
                "-C",
                str(repo),
                "show",
                "v1.2.3:custom_components/otto_voice/manifest.json",
            ],
            text=True,
        )
    )
    tagged_pyproject = subprocess.check_output(
        ["git", "-C", str(repo), "show", "v1.2.3:server/pyproject.toml"],
        text=True,
    )
    assert tagged_manifest["version"] == "1.2.3"
    assert 'version = "1.2.3"' in tagged_pyproject
    assert json.loads(
        (repo / "custom_components" / "otto_voice" / "manifest.json").read_text()
    )["version"] == "1.2.3"
    assert 'version = "1.2.3"' in (repo / "server" / "pyproject.toml").read_text()
    subject = subprocess.check_output(
        ["git", "-C", str(repo), "log", "-1", "--format=%s"], text=True
    ).strip()
    assert subject == "chore: release v1.2.3"


def test_already_synchronized_release_does_not_create_empty_commit(
    env_and_repo: tuple[dict[str, str], Path],
) -> None:
    env, repo = env_and_repo
    before = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()

    result = _run(repo, env, "0.1.0", "--no-tests", "--no-push")

    assert result.returncode == 0
    assert "no version commit needed" in result.stdout
    assert _tag_exists(repo, "v0.1.0")
    after = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    assert after == before


def test_version_must_be_semver(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    result = _run(repo, env, "v1.0.0", check=False)
    assert result.returncode != 0
    assert "X.Y.Z" in result.stderr or "leading" in result.stderr.lower()


def test_must_be_on_release_branch(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "develop"], check=True, env=env)
    result = _run(repo, env, "1.0.0", "--branch", "main", check=False)
    assert result.returncode != 0
    assert "not on release branch" in result.stderr


def test_tracked_tree_must_be_clean(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    (repo / "server" / "otto_voice" / "__init__.py").write_text("dirty = True\n")
    result = _run(repo, env, "1.0.0", check=False)
    assert result.returncode != 0
    assert "tracked working tree is dirty" in result.stderr


def test_local_tag_must_not_exist(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.3"], check=True, env=env)
    result = _run(repo, env, "1.2.3", check=False)
    assert result.returncode != 0
    assert "already exists locally" in result.stderr


def test_remote_tag_must_not_exist(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    subprocess.run(["git", "-C", str(repo), "tag", "v1.2.3"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "push", "origin", "v1.2.3"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v1.2.3"], check=True, env=env)
    result = _run(repo, env, "1.2.3", check=False)
    assert result.returncode != 0
    assert "already exists on remote" in result.stderr


def test_published_wheel_is_immutable(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    first = _run(
        repo, env, "1.2.3", "--publish-dir", str(publish_dir), "--no-tests", "--no-push"
    )
    assert first.returncode == 0
    assert (publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl").exists()
    assert _tag_exists(repo, "v1.2.3")

    # Sync the release commit, then remove the tag so the second run reaches
    # the immutable-publish check rather than the tag or remote-head checks.
    subprocess.run(
        ["git", "-C", str(repo), "push", "origin", "main"], check=True, env=env
    )
    subprocess.run(
        ["git", "-C", str(repo), "push", "origin", ":refs/tags/v1.2.3"],
        check=True,
        env=env,
    )
    # The second run will fail on the immutable wheel check before creating a
    # new tag; delete the local tag too so the next assertion is unambiguous.
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v1.2.3"], check=True, env=env)
    second = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
        check=False,
    )
    assert second.returncode != 0
    assert "already exists" in second.stderr


def test_dry_run_rejects_existing_published_wheel(
    env_and_repo: tuple[dict[str, str], Path],
) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
    )
    assert result.returncode == 0
    assert _tag_exists(repo, "v1.2.3")

    # Re-running a dry-run for the same version must fail because the wheel
    # already exists in the publish directory. Sync the release commit and
    # remove the tag first so the earlier preconditions do not trip.
    subprocess.run(
        ["git", "-C", str(repo), "push", "origin", "main"], check=True, env=env
    )
    subprocess.run(["git", "-C", str(repo), "tag", "-d", "v1.2.3"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(repo), "push", "origin", ":refs/tags/v1.2.3"],
        check=True,
        env=env,
    )
    result2 = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
        "--dry-run",
        check=False,
    )
    assert result2.returncode != 0
    assert "already exists" in result2.stderr


def test_dry_run_skips_tag_and_publish(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
        "--dry-run",
    )
    assert result.returncode == 0
    assert (repo / "dist" / "otto_voice-1.2.3-py3-none-any.whl").exists()
    assert not (publish_dir / "otto-voice").exists()
    assert "would create" in result.stdout.lower()
    assert "would publish" in result.stdout.lower()


def test_real_publish_creates_static_tree(env_and_repo: tuple[dict[str, str], Path]) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
        "--base-url",
        "https://packages.example.lan",
    )
    assert result.returncode == 0
    assert _tag_exists(repo, "v1.2.3")

    wheel = publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl"
    sums = publish_dir / "otto-voice" / "SHA256SUMS"
    latest = publish_dir / "otto-voice" / "LATEST"

    assert wheel.exists()
    assert sums.exists()
    assert latest.exists()
    assert latest.read_text().strip() == wheel.name
    assert wheel.name in sums.read_text()

    assert stat.S_IMODE(wheel.stat().st_mode) == 0o644
    assert stat.S_IMODE((publish_dir / "otto-voice").stat().st_mode) == 0o755

    assert (
        "https://packages.example.lan/otto-voice/otto_voice-1.2.3-py3-none-any.whl"
        in result.stdout
    )


def test_no_push_with_publish_dir_keeps_local_tag(
    env_and_repo: tuple[dict[str, str], Path],
) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        "--no-push",
    )
    assert result.returncode == 0
    assert (publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl").exists()
    assert _tag_exists(repo, "v1.2.3")


def test_successful_run_leaves_tag_locally_and_on_remote(
    env_and_repo: tuple[dict[str, str], Path], tmp_path: Path
) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
    )
    assert result.returncode == 0
    assert _tag_exists(repo, "v1.2.3")

    # The bare remote directory is inside tmp_path; check it received the tag.
    remote = tmp_path / "remote.git"
    assert _remote_tag_exists(remote, "v1.2.3")
    local_head = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    remote_head = subprocess.check_output(
        ["git", "-C", str(remote), "rev-parse", "main"], text=True
    ).strip()
    assert remote_head == local_head
    assert (publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl").exists()


def test_push_failure_keeps_local_tag_and_published_wheel(
    env_and_repo: tuple[dict[str, str], Path], tmp_path: Path
) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"

    # Make the bare remote reject pushes while leaving fetch/read intact.
    remote = tmp_path / "remote.git"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    result = _run(
        repo,
        env,
        "1.2.3",
        "--publish-dir",
        str(publish_dir),
        "--no-tests",
        check=False,
    )
    assert result.returncode != 0
    assert _tag_exists(repo, "v1.2.3")
    assert (publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl").exists()
    assert "git push origin refs/tags/v1.2.3" in result.stderr


def test_publish_failure_removes_local_tag(
    env_and_repo: tuple[dict[str, str], Path],
) -> None:
    env, repo = env_and_repo
    publish_dir = repo / "publish"
    (publish_dir / "otto-voice").mkdir(parents=True)
    # Create an existing wheel so the immutable check will fail with a
    # non-zero exit, and verify the script cleans up the local tag it created.
    (publish_dir / "otto-voice" / "otto_voice-1.2.3-py3-none-any.whl").write_text("")

    result = _run(
        repo, env, "1.2.3", "--publish-dir", str(publish_dir), "--no-tests", check=False
    )
    assert result.returncode != 0
    assert "already exists" in result.stderr
    assert not _tag_exists(repo, "v1.2.3")
