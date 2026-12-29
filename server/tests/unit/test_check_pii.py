"""Isolated tests for scripts/check-pii.sh.

Disallowed fixture values are assembled at runtime so this test file does not
itself contain findings when the scanner checks the real repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check-pii.sh"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _email(local: str, domain: str) -> str:
    return local + "@" + domain


def _ip(*parts: str) -> str:
    return ".".join(parts)


def _write(repo: Path, relative: str, text: str) -> Path:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.name", "Maintainer")
    _git(path, "config", "user.email", _email("maintainer", "example.net"))
    _write(path, "README.md", "safe initial content\n")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


def test_all_reports_required_categories_without_echoing_values(repo: Path) -> None:
    values = [
        _ip("192", "168", "1", "20"),
        _email("alex", "example.net"),
        "chat_id = " + "987" "654" "321",
        "/" "home" "/alex/project",
        "/" "Users" "/alex/project",
        "sk" "-live-token",
        "sk" "-latest-token",
        "AI" "za-live-token",
        "ghp" "_live-token",
        "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5,
    ]
    _write(repo, "findings.txt", "\n".join(values) + "\n")
    _git(repo, "add", "findings.txt")

    result = _run(repo, "--all")

    assert result.returncode == 1
    lines = [line for line in result.stdout.splitlines() if line.startswith("findings.txt:")]
    assert len(lines) == len(values)
    for category in (
        "IPv4 address",
        "email address",
        "chat/user ID",
        "absolute path",
        "possible secret",
    ):
        assert category in result.stdout
    for value in values:
        assert value not in result.stdout + result.stderr


def test_all_allows_neutral_placeholders_license_and_maintainer(repo: Path) -> None:
    maintainer = _email("maintainer", "example.net")
    _write(
        repo,
        "allowed.txt",
        "\n".join(
            [
                "192.0.2.10 198.51.100.20 203.0.113.30 127.0.0.1 0.0.0.0",
                "voice-satellite.local homeassistant.local example.lan example.com",
                "telegram:123456789 telegram:-1001234567890",
                _email("alex", "example.com"),
                maintainer,
                "token = ***",
                "sk" "-fake-token",
            ]
        )
        + "\n",
    )
    _write(repo, "LICENSE", "Copyright Example Person " + _email("person", "example.net"))
    _git(repo, "add", "allowed.txt", "LICENSE")

    result = _run(repo, "--all")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no findings in tracked tree" in result.stdout


def test_staged_diff_scans_additions_but_not_unstaged_lines(repo: Path) -> None:
    _write(repo, "other.txt", "safe\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-m", "add other")
    bad_email = _email("alex", "example.net")
    bad_ip = _ip("10", "0", "0", "42")
    _write(repo, "README.md", "safe initial content\n" + bad_email + "\n")
    _git(repo, "add", "README.md")
    _write(repo, "other.txt", "safe\n" + bad_ip + "\n")

    result = _run(repo)

    assert result.returncode == 1
    assert "README.md:2: email address" in result.stdout
    assert "IPv4" not in result.stdout
    assert bad_email not in result.stdout + result.stderr
    assert bad_ip not in result.stdout + result.stderr


def test_staged_diff_ignores_removed_lines(repo: Path) -> None:
    bad_ip = _ip("192", "168", "1", "20")
    _write(repo, "README.md", bad_ip + "\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "fixture")
    _write(repo, "README.md", "safe replacement\n")
    _git(repo, "add", "README.md")

    result = _run(repo)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no findings in staged diff" in result.stdout


def test_all_works_without_a_configured_git_email(repo: Path) -> None:
    _git(repo, "config", "--unset", "user.email")

    result = _run(repo, "--all")

    assert result.returncode == 0, result.stdout + result.stderr


def test_rejects_unknown_options(repo: Path) -> None:
    result = _run(repo, "--unknown")
    assert result.returncode == 2
    assert "usage:" in result.stderr
