import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from check_lock import LockError, validate_lock


def main(distribution_directory):
    archives = list(distribution_directory.glob("*.tar.gz"))
    if len(archives) != 1:
        raise SystemExit(f"Expected one source archive, found {len(archives)}")

    revision_lock = subprocess.check_output(["git", "show", "HEAD:uv.lock"])
    with tempfile.TemporaryDirectory() as directory, tarfile.open(archives[0]) as archive:
        root = archives[0].name.removesuffix(".tar.gz")
        member = archive.getmember(f"{root}/uv.lock")
        if not member.isfile():
            raise SystemExit("The source archive does not contain a regular uv.lock")
        lock_file = archive.extractfile(member)
        if lock_file is None:
            raise SystemExit("Cannot read the source archive's uv.lock")
        with lock_file:
            data = lock_file.read()
        if data != revision_lock:
            raise SystemExit("The source archive's uv.lock differs from Git")

        try:
            validate_lock(data)
        except LockError as error:
            raise SystemExit(f"The source archive's {error}") from None

        archive.extractall(directory, filter="data")
        subprocess.run(
            [
                "uv", "--no-config", "--no-cache", "sync", "--locked",
                "--python", "3.13", "--default-index", "https://pypi.org/simple",
            ],
            cwd=Path(directory) / root,
            check=True,
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
