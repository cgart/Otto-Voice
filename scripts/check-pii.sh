#!/usr/bin/env bash
# Scan staged additions (default) or every tracked text file (--all) for likely PII.
# Findings identify only file, line, and category; matched values are never printed.
set -euo pipefail

if [[ $# -gt 1 || ( $# -eq 1 && "$1" != "--all" ) ]]; then
    echo "usage: $0 [--all]" >&2
    exit 2
fi

cd "$(git rev-parse --show-toplevel)"
mode="staged"
[[ ${1:-} == "--all" ]] && mode="all"

python3 - "$mode" <<'PY'
from __future__ import annotations

import ast
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

mode = sys.argv[1]
findings: list[tuple[str, int, str]] = []


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


allowed_networks = tuple(
    ipaddress.ip_network(network)
    for network in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
allowed_addresses = {ipaddress.ip_address(value) for value in ("127.0.0.1", "0.0.0.0")}
allowed_chat_ids = {"123456789", "-1001234567890"}
email_result = subprocess.run(
    ["git", "config", "user.email"], capture_output=True, text=True, check=False
)
maintainer_email = email_result.stdout.strip().lower() if email_result.returncode == 0 else ""

ip_pattern = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
email_pattern = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
chat_id_pattern = re.compile(r"(?<![A-Za-z0-9])-?[0-9]{9,}(?![A-Za-z0-9])")
home_pattern = re.compile(r"(?<![\w])/(?:home|Users)/[^\s]*")
secret_patterns = (
    re.compile(r"(?<![A-Za-z0-9])" "sk" "-" r"[A-Za-z0-9_-]*"),
    re.compile(r"(?<![A-Za-z0-9])" "AI" "za" r"[A-Za-z0-9_-]*"),
    re.compile(r"(?<![A-Za-z0-9])" "ghp" "_" r"[A-Za-z0-9_-]*"),
    re.compile(r"-{5}BEGIN[A-Z -]*"),
)
chat_context = ("chat", "telegram", "session", "user_id", "user id")
fake_markers = {"fake", "example", "test", "dummy", "placeholder", "changeme"}


def scan_line(path: str, line_number: int, line: str) -> None:
    if path == "LICENSE":
        return

    for match in ip_pattern.finditer(line):
        try:
            address = ipaddress.ip_address(match.group())
        except ValueError:
            continue
        if address not in allowed_addresses and not any(
            address in network for network in allowed_networks
        ):
            findings.append((path, line_number, "IPv4 address outside allowlist"))

    for match in email_pattern.finditer(line):
        value = match.group()
        domain = value.rsplit("@", 1)[1].lower()
        if value.lower() == maintainer_email or domain in {
            "example.com",
            "example.lan",
            "example.invalid",
        }:
            continue
        findings.append((path, line_number, "email address"))

    lower_line = line.lower()
    for match in chat_id_pattern.finditer(line):
        value = match.group()
        if value in allowed_chat_ids:
            continue
        if value.startswith("-") or any(word in lower_line for word in chat_context):
            findings.append((path, line_number, "possible chat/user ID"))

    for _ in home_pattern.finditer(line):
        findings.append((path, line_number, "machine-specific absolute path"))

    for pattern in secret_patterns:
        for match in pattern.finditer(line):
            value = match.group()
            words = set(re.split(r"[^a-z0-9]+", value.lower()))
            if words & fake_markers:
                continue
            findings.append((path, line_number, "possible secret"))


def scan_staged() -> None:
    diff = git(
        "-c", "core.quotepath=false", "diff", "--cached", "--no-color",
        "--no-ext-diff", "--unified=0",
    )
    path: str | None = None
    line_number = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            path = None
            in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            value = line[4:]
            if value.startswith('"'):
                value = ast.literal_eval(value)
            path = None if value == "/dev/null" else value.removeprefix("b/")
        elif line.startswith("@@"):
            match = re.search(r"\+([0-9]+)(?:,[0-9]+)?", line)
            if match:
                line_number = int(match.group(1))
                in_hunk = True
        elif in_hunk and path is not None and line.startswith("+"):
            scan_line(path, line_number, line[1:])
            line_number += 1
        elif in_hunk and line.startswith(" "):
            line_number += 1


def scan_all() -> None:
    for path in git("ls-files", "-z").split("\0"):
        if not path or path == "LICENSE":
            continue
        file_path = Path(path)
        if not file_path.is_file():
            continue
        data = file_path.read_bytes()
        if b"\0" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            scan_line(path, line_number, line)


if mode == "all":
    scan_all()
    scope = "tracked tree"
else:
    scan_staged()
    scope = "staged diff"

for path, line_number, category in findings:
    print(f"{path}:{line_number}: {category}")
if findings:
    print(f"check-pii: {len(findings)} finding(s) in {scope}")
    raise SystemExit(1)
print(f"check-pii: no findings in {scope}")
PY
