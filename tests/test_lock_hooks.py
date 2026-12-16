import subprocess
import sys
from pathlib import Path

import pytest


CHECK = Path(__file__).resolve().parents[1] / ".github" / "check_lock.py"
PUBLIC = 'registry = "https://pypi.org/simple"\n'
PRIVATE = 'registry = "https://packages.example.invalid/simple"\n'


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git("init", "--template=")
    git("config", "user.name", "Hook Test")
    git("config", "user.email", "hook-test@example.invalid")
    git("config", "commit.gpgSign", "false")
    return tmp_path / "uv.lock"


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def check(mode, updates=""):
    return subprocess.run(
        [sys.executable, str(CHECK), mode], input=updates, capture_output=True, text=True
    )


def push(ref, oid, remote_oid):
    return check("pre-push", f"{ref} {oid} {ref} {remote_oid}\n")


def test_pre_commit_checks_staged_lock_not_working_copy(repo):
    repo.write_text(PUBLIC, encoding="utf-8")
    git("add", "uv.lock")
    repo.write_text(PRIVATE, encoding="utf-8")
    assert check("pre-commit").returncode == 0

    git("add", "uv.lock")
    repo.write_text(PUBLIC, encoding="utf-8")
    result = check("pre-commit")
    assert result.returncode != 0
    assert "non-PyPI URL" in result.stderr
    assert "packages.example.invalid" not in result.stderr


def test_pre_push_checks_ancestors_of_branches_and_annotated_tags(repo):
    git("commit", "--allow-empty", "-m", "No lock yet")
    base = git("rev-parse", "HEAD")
    repo.write_text(PUBLIC, encoding="utf-8")
    git("add", "uv.lock")
    git("commit", "-m", "Public lock")
    clean = git("rev-parse", "HEAD")
    assert push("refs/heads/clean", clean, "0" * len(base)).returncode == 0

    repo.write_text(PRIVATE, encoding="utf-8")
    git("commit", "-am", "Private lock")
    bad = git("rev-parse", "HEAD")
    repo.write_text(PUBLIC, encoding="utf-8")
    git("commit", "-am", "Clean tip")
    tip = git("rev-parse", "HEAD")
    git("tag", "-a", "release", "-m", "Release")
    tag = git("rev-parse", "refs/tags/release")

    for ref, oid, remote_oid in (
        ("refs/heads/main", tip, clean),
        ("refs/tags/release", tag, "0" * len(base)),
    ):
        result = push(ref, oid, remote_oid)
        assert result.returncode != 0
        assert f"{bad}:uv.lock" in result.stderr
        assert "packages.example.invalid" not in result.stderr

    assert check("pre-push", f"(delete) {'0' * len(base)} refs/tags/release {tag}\n").returncode == 0
