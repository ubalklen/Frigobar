import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator
from urllib.parse import urlsplit


PUBLIC_HOSTS = {"pypi.org", "files.pythonhosted.org"}
URL_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>]+")


class LockError(ValueError):
    pass


def lock_strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for item in value.values():
            yield from lock_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from lock_strings(item)
    elif isinstance(value, str):
        yield value


def validate_lock(data: bytes) -> None:
    try:
        lock = tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise LockError("uv.lock is not valid UTF-8 TOML") from None

    for value in lock_strings(lock):
        for url in URL_PATTERN.findall(value):
            try:
                parsed = urlsplit(url)
            except ValueError:
                raise LockError("uv.lock contains a malformed URL") from None
            if parsed.scheme != "https" or parsed.netloc not in PUBLIC_HOSTS:
                raise LockError("uv.lock uses a non-PyPI URL")


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", *args], input=data, stdout=subprocess.PIPE, check=True
    ).stdout


def check_locks(locations: Iterable[bytes]) -> None:
    locations = list(locations)
    objects = git("cat-file", "--batch-check", data=b"\n".join(locations) + b"\n")
    checked = set()
    for location, result in zip(locations, objects.splitlines(), strict=True):
        if result == location + b" missing":
            continue
        oid, kind, _ = result.split()
        if oid not in checked:
            try:
                if kind != b"blob":
                    raise LockError("uv.lock is not a file")
                validate_lock(git("cat-file", "blob", oid.decode("ascii")))
            except LockError as error:
                raise LockError(f"{location.decode('ascii')}: {error}") from None
            checked.add(oid)


def check_push(updates: Iterable[bytes]) -> None:
    tips = set()
    for update in updates:
        _, oid, _, _ = update.split()
        if oid.strip(b"0"):
            tips.add(oid + b"^{commit}\n")
    if tips:
        if git("rev-parse", "--is-shallow-repository").strip() == b"true":
            raise LockError("cannot verify uv.lock in a shallow clone; fetch full history first")
        commits = git("rev-list", "--stdin", data=b"".join(sorted(tips))).splitlines()
        check_locks(commit + b":uv.lock" for commit in commits)


def main(hook: str) -> None:
    try:
        if hook == "pre-commit":
            check_locks([b":uv.lock"])
        elif hook == "pre-push":
            check_push(sys.stdin.buffer)
        else:
            raise SystemExit(f"Unknown lock check: {hook}")
    except LockError as error:
        raise SystemExit(f"{hook}: {error}") from None
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"{hook}: could not inspect Git objects (exit {error.returncode})") from None


if __name__ == "__main__":
    main(sys.argv[1])
