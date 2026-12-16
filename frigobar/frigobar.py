import glob
import hashlib
import os
import re
import shutil
import stat
import tomllib
import warnings
from collections.abc import Sequence
from subprocess import CalledProcessError, Popen, list2cmdline, run
from tempfile import TemporaryDirectory, TemporaryFile
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

import pathspec

ALWAYS_EXCLUDED = {".git"}
# Apps above this size trigger a warning, as they likely contain unwanted files
LARGE_APP_SIZE = 100 * 1024 * 1024

UV_RELEASES_URL = "https://github.com/astral-sh/uv/releases"
UV_ASSET = "uv-x86_64-pc-windows-msvc.zip"
UV_VERSION_REGEX = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+-]*$")
ENV_VAR_NAME_REGEX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# The distribution always uses its own pinned uv.exe, verified against a SHA-256 hash when
# it was available at generation time ({uv_verify}).
BATCH_TEMPLATE = """@echo off
setlocal
cd /d "%~dp0"

set "UV_CACHE_DIR=%~dp0runtime\\cache"
set "UV_PYTHON_INSTALL_DIR=%~dp0runtime\\python"
set "UV_MANAGED_PYTHON=1"
{env_vars}
if not exist "runtime\\uv.exe" (
    echo Downloading uv {uv_version}...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; New-Item -ItemType Directory -Path 'runtime' -Force | Out-Null; Invoke-WebRequest -UseBasicParsing -Uri '{uv_url}' -OutFile 'runtime\\uv.zip'; {uv_verify}Expand-Archive 'runtime\\uv.zip' -DestinationPath 'runtime' -Force; Remove-Item 'runtime\\uv.zip'"
    if errorlevel 1 (
        echo Failed to download uv.
        pause
        exit /b 1
    )
)
echo Running app...
cd /d "%~dp0{run_directory}"
"%~dp0runtime\\uv.exe" run {run_args}
pause
"""


def _git_ls_files(directory, *options):
    result = run(
        ["git", "-c", "core.quotepath=false", "ls-files", "-z", *options],
        cwd=directory,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return [os.path.normpath(f) for f in result.stdout.split("\0") if f]


def _get_git_non_ignored_files(directory):
    """Return the files under directory that git doesn't ignore, tracked or not.

    Files of nested repositories, such as submodules, are included. Returns None if directory
    is not in a git repository or git is unavailable.
    """
    try:
        entries = _git_ls_files(directory, "--cached", "--others", "--exclude-standard")
    except (CalledProcessError, FileNotFoundError, OSError):
        return None

    files = set()
    for entry in entries:
        full_path = os.path.join(directory, entry)
        if not os.path.isdir(full_path):
            files.add(entry)
            continue
        # git lists a nested repository (e.g. a submodule) as a single entry
        nested_files = None
        if os.path.exists(os.path.join(full_path, ".git")):
            nested_files = _get_git_non_ignored_files(full_path)
        if nested_files is None:
            warnings.warn(
                f"The git submodule {full_path} is not initialized, so its files will not be "
                "copied. Run 'git submodule update --init' to fix it.",
                stacklevel=2,
            )
            continue
        files.update(os.path.join(entry, f) for f in nested_files)
    return files


def _load_gitignore_spec(directory):
    gitignore_path = os.path.join(directory, ".gitignore")
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r", encoding="utf-8") as f:
            return pathspec.PathSpec.from_lines("gitignore", f)
    return None


def _list_app_files(root):
    """Return the paths, relative to root, of the files under root not ignored by .gitignore.

    Uses git when available; otherwise, only the .gitignore at root is honored.
    """
    git_files = _get_git_non_ignored_files(root)
    if git_files is not None:
        # The index may still list files deleted from the working tree
        return sorted(f for f in git_files if os.path.isfile(os.path.join(root, f)))

    spec = _load_gitignore_spec(root)

    def is_ignored(rel_path, is_dir):
        if os.path.basename(rel_path) in ALWAYS_EXCLUDED:
            return True
        if spec is None:
            return False
        check_path = rel_path.replace(os.sep, "/")
        return spec.match_file(check_path) or (is_dir and spec.match_file(check_path + "/"))

    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [d for d in dirnames if not is_ignored(os.path.join(rel_dir, d), True)]
        files.extend(
            os.path.join(rel_dir, f)
            for f in filenames
            if not is_ignored(os.path.join(rel_dir, f), False)
        )
    return sorted(files)


def _compile_copy_patterns(option: str, patterns: Sequence[str]) -> pathspec.GitIgnoreSpec:
    if isinstance(patterns, str):
        raise ValueError(f"Pass {option} patterns as a sequence of strings, not a string.")
    for pattern in patterns:
        if not pattern.strip() or "\n" in pattern or "\r" in pattern:
            raise ValueError(f"Invalid --{option} pattern {pattern!r}: expected a nonempty line.")
        if pattern.startswith("!"):
            raise ValueError(f"Invalid --{option} pattern {pattern!r}: negation is not supported.")
    return pathspec.GitIgnoreSpec.from_lines(patterns)


def _list_included_files(root: str, spec: pathspec.GitIgnoreSpec) -> set[str]:
    files: set[str] = set()
    pending = [""]
    while pending:
        with os.scandir(os.path.join(root, pending.pop())) as entries:
            for entry in entries:
                if os.path.normcase(entry.name) in ALWAYS_EXCLUDED:
                    continue
                info = entry.stat(follow_symlinks=False)
                # Windows junctions can report a directory mode even without following links.
                if os.name == "nt" and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
                    continue
                relative_path = os.path.relpath(entry.path, root)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(relative_path)
                elif stat.S_ISREG(info.st_mode) and spec.match_file(relative_path):
                    files.add(relative_path)
    return files


def format_size(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


PROJECT_METADATA_FILES = ("pyproject.toml", "uv.lock", ".python-version")

# Regex from the inline script metadata specification (PEP 723)
INLINE_METADATA_REGEX = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$"
)


def _has_inline_metadata(script_path):
    with open(script_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    return any(m.group("type") == "script" for m in INLINE_METADATA_REGEX.finditer(content))


def _lockfile_is_current(project_dir):
    """Return True/False if `uv lock --check` passes/fails, or None if uv is unavailable."""
    uv = shutil.which("uv")
    if uv is None:
        return None
    result = run(
        [uv, "lock", "--check", "--project", project_dir],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode == 0


def _find_pyproject(start_dir):
    """Find the closest pyproject.toml, walking up the directory tree like uv does."""
    directory = start_dir
    while True:
        candidate = os.path.join(directory, "pyproject.toml")
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def _find_workspace_lockfile(project_dir):
    """Return the uv.lock of a parent uv workspace that has project_dir as a member, if any."""

    def matches(root, patterns):
        return any(
            os.path.normcase(os.path.normpath(match)) == target
            for pattern in patterns
            for match in glob.glob(os.path.join(root, pattern))
        )

    target = os.path.normcase(os.path.normpath(project_dir))
    directory = os.path.dirname(project_dir)
    while True:
        pyproject = os.path.join(directory, "pyproject.toml")
        if os.path.isfile(pyproject):
            try:
                with open(pyproject, "rb") as f:
                    data = tomllib.load(f)
            except (OSError, tomllib.TOMLDecodeError):
                data = {}
            workspace = data.get("tool", {}).get("uv", {}).get("workspace")
            if (
                isinstance(workspace, dict)
                and matches(directory, workspace.get("members", []))
                and not matches(directory, workspace.get("exclude", []))
            ):
                lockfile = os.path.join(directory, "uv.lock")
                return lockfile if os.path.isfile(lockfile) else None
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def _check_lockfile(project_dir):
    if os.path.isfile(os.path.join(project_dir, "uv.lock")):
        if _lockfile_is_current(project_dir) is False:
            warnings.warn(
                f"uv.lock is out of date with pyproject.toml in {project_dir}, so dependencies "
                "will be resolved again on the end user's machine. Run 'uv lock' to fix it.",
                stacklevel=3,
            )
        return
    workspace_lock = _find_workspace_lockfile(project_dir)
    if workspace_lock:
        warnings.warn(
            f"{workspace_lock} belongs to the uv workspace of this project and will not be "
            "shipped. Dependencies will be resolved on the end user's machine.",
            stacklevel=3,
        )


def _installed_uv_version():
    uv = shutil.which("uv")
    if uv is None:
        return None
    try:
        result = run([uv, "--version"], check=True, capture_output=True, text=True)
    except (CalledProcessError, OSError):
        return None
    match = re.match(r"uv (\S+)", result.stdout.strip())
    return match.group(1) if match else None


def _latest_uv_version():
    try:
        with urlopen(f"{UV_RELEASES_URL}/latest", timeout=30) as response:
            # GitHub redirects to .../releases/tag/<version>
            return response.geturl().rstrip("/").rsplit("/", 1)[-1]
    except URLError as e:
        raise Exception(
            f"Could not find the latest uv release ({getattr(e, 'reason', e)}). "
            "Pass a version with --uv-version."
        ) from e


def _uv_archive_url(version: str) -> str:
    return f"{UV_RELEASES_URL}/download/{version}/{UV_ASSET}"


def _fetch_uv_sha256(version, *, required=False):
    """Return the SHA-256 of the uv release, or None if it can't be downloaded."""
    url = f"{_uv_archive_url(version)}.sha256"
    try:
        with urlopen(url, timeout=30) as response:
            fields = response.read().decode("utf-8").split()
            if not fields:
                raise ValueError(f"The SHA-256 checksum for uv {version} is empty.")
            return fields[0].lower()
    except URLError as e:
        if isinstance(e, HTTPError) and e.code == 404:
            raise Exception(f"uv {version} was not found in {UV_RELEASES_URL}") from e
        if required:
            raise ValueError(f"Could not download the checksum of uv {version}: {e}") from e
        warnings.warn(
            f"Could not download the checksum of uv {version} ({getattr(e, 'reason', e)}). "
            "The distribution will download uv without verifying it.",
            stacklevel=3,
        )
        return None


def _download_uv(version: str, sha256: str, directory: str) -> None:
    try:
        with TemporaryFile() as archive:
            with urlopen(_uv_archive_url(version), timeout=30) as response:
                shutil.copyfileobj(response, archive)
            archive.seek(0)
            if hashlib.file_digest(archive, "sha256").hexdigest() != sha256:
                raise ValueError(f"Checksum mismatch for uv {version}.")
            with ZipFile(archive) as release:
                release.extract("uv.exe", directory)
    except (OSError, BadZipFile, KeyError) as e:
        raise ValueError(f"Could not download or extract uv {version}: {e}") from e


def _local_uv_version(uv_version: str | None) -> tuple[str, str] | None:
    """Return the uv pin and its source if they can be determined without the network."""
    if uv_version:
        if not UV_VERSION_REGEX.match(uv_version):
            raise Exception(f"Invalid uv version: {uv_version}. Expected X.Y.Z")
        return uv_version, "--uv-version"
    installed = _installed_uv_version()
    if installed:
        return installed, "your uv installation"
    return None


class Frigobar(NamedTuple):
    bat_file: str
    # Directory, relative to the distribution, where `uv run` is executed
    run_directory: str
    # Arguments passed to `uv run`
    run_args: str
    # Pinned uv version, where it came from and its checksum (None if unavailable)
    uv_version: str
    uv_version_source: str
    uv_sha256: str | None
    # Directory the app was copied from, and the number and total size of the copied files
    source_directory: str
    file_count: int
    total_size: int


class _DistributionPlan(NamedTuple):
    bat_file: str
    run_directory: str
    run_args: str
    source_directory: str
    files: tuple[str, ...]
    total_size: int
    prefetch_args: tuple[str, ...] | None


def _format_env_vars(env_vars):
    """Return the batch lines that set env_vars, as literal values."""
    lines = []
    for name, value in (env_vars or {}).items():
        if not ENV_VAR_NAME_REGEX.match(name):
            raise Exception(
                f"Invalid environment variable name: {name!r}. "
                "Use only letters, digits and underscores, not starting with a digit."
            )
        if any(char in value for char in '"\r\n'):
            raise Exception(
                f"The value of the environment variable {name} cannot contain double quotes "
                "or line breaks."
            )
        # Inside `set "NAME=value"`, only % is special
        lines.append(f'set "{name}={value.replace("%", "%%")}"\n')
    return "".join(lines)


def _plan_distribution(
    script_path: str,
    target_directory: str,
    run_template: str | None,
    *,
    check_lockfile: bool,
    include: Sequence[str],
    exclude: Sequence[str],
    prefetch: bool,
) -> _DistributionPlan:
    script_path = os.path.abspath(script_path)
    if not os.path.isfile(script_path):
        raise Exception(f"Missing script: {script_path}")
    target_directory = os.path.abspath(target_directory)
    if os.path.exists(target_directory):
        if not os.path.isdir(target_directory):
            raise Exception("Target directory must be a directory")
        if os.listdir(target_directory):
            raise Exception("Target directory must be empty")

    # By default, copy the closest project (as for uv) or the script alone.
    pyproject_path = _find_pyproject(os.path.dirname(script_path))
    if pyproject_path:
        source_directory = os.path.dirname(pyproject_path)
        files = set(_list_app_files(source_directory))
        rel_script_path = os.path.relpath(script_path, source_directory)
    else:
        source_directory = os.path.dirname(script_path)
        rel_script_path = os.path.basename(script_path)
        files = {rel_script_path}

    include_spec = _compile_copy_patterns("include", include)
    exclude_spec = _compile_copy_patterns("exclude", exclude)
    if include:
        default_paths = {os.path.normcase(f) for f in files}
        files.update(
            f
            for f in _list_included_files(source_directory, include_spec)
            if os.path.normcase(f) not in default_paths
        )

    script_key = os.path.normcase(rel_script_path)
    if pyproject_path and not any(os.path.normcase(f) == script_key for f in files):
        raise Exception(
            f"The main script {rel_script_path} is ignored by .gitignore, so it would not "
            "be copied to the distribution. Use --include to copy it."
        )

    excluded_metadata: set[str] = set()
    if exclude:
        excluded_files = {f for f in files if exclude_spec.match_file(f)}
        if any(os.path.normcase(f) == script_key for f in excluded_files):
            raise ValueError(f"--exclude would remove the main script {rel_script_path}.")
        files.difference_update(excluded_files)
        excluded_metadata = {os.path.normcase(f) for f in excluded_files}.intersection(
            PROJECT_METADATA_FILES
        )
        if excluded_metadata:
            warnings.warn(
                f"--exclude omitted {', '.join(sorted(excluded_metadata))}. "
                "This can change how uv selects Python or resolves dependencies.",
                stacklevel=3,
            )

    has_inline_metadata = False
    if prefetch or (
        pyproject_path and "pyproject.toml" not in excluded_metadata and not run_template
    ):
        has_inline_metadata = _has_inline_metadata(script_path)
    # uv ignores the project when running a script with inline metadata directly
    if (
        pyproject_path
        and "pyproject.toml" not in excluded_metadata
        and (run_template or not has_inline_metadata)
    ):
        included = {os.path.normcase(f) for f in files}
        if "pyproject.toml" not in included:
            message = "pyproject.toml is ignored and will not be copied to the distribution."
            if not run_template:
                raise ValueError(
                    f"{message} Use --include or add inline script metadata to the script."
                )
            warnings.warn(f"{message} This can change how uv resolves dependencies.", stacklevel=3)
        elif "uv.lock" not in excluded_metadata:
            lockfile = os.path.join(source_directory, "uv.lock")
            if "uv.lock" not in included and os.path.isfile(lockfile):
                warnings.warn(
                    "uv.lock is ignored and will not be copied to the distribution. "
                    "Dependencies will be resolved on the end user's machine.",
                    stacklevel=3,
                )
            elif check_lockfile:
                _check_lockfile(source_directory)

    planned_files = tuple(sorted(files))
    total_size = sum(os.path.getsize(os.path.join(source_directory, f)) for f in planned_files)
    if total_size > LARGE_APP_SIZE:
        warnings.warn(
            f"The app has {len(files)} files ({format_size(total_size)}) from "
            f"{source_directory}. If that's more than expected, add the unwanted files to "
            ".gitignore or use --exclude.",
            stacklevel=3,
        )

    # uv run is executed from the app directory, as during development
    run_directory = "app"
    run_args = (run_template or "{script}").replace("{script}", f'"{rel_script_path}"')

    prefetch_args = None
    if prefetch:
        if has_inline_metadata:
            prefetch_args = ("sync", "--script", rel_script_path, "--active")
        elif any(os.path.normcase(f) == "pyproject.toml" for f in files):
            prefetch_args = ("sync",)
        else:
            prefetch_args = ("venv", "--no-project")
        if run_template:
            warnings.warn("--prefetch does not use custom --uv-run arguments.", stacklevel=3)

    script_basename = os.path.splitext(os.path.basename(script_path))[0]
    bat_file = os.path.join(target_directory, f"{script_basename}.bat")
    return _DistributionPlan(
        bat_file,
        run_directory,
        run_args,
        source_directory,
        planned_files,
        total_size,
        prefetch_args,
    )


def _prefetch_runtime(
    runtime_dir: str, app_dir: str, args: tuple[str, ...], env_vars: dict[str, str] | None
) -> None:
    env = os.environ | {name.upper(): value for name, value in (env_vars or {}).items()}
    python_dir = os.path.join(runtime_dir, "python")
    # Do not let the generator's active environment or project redirect the sync.
    for name in ("VIRTUAL_ENV", "UV_PROJECT", "UV_WORKING_DIR", "UV_NO_MANAGED_PYTHON"):
        env.pop(name, None)
    env.update(
        UV_CACHE_DIR=os.path.join(runtime_dir, "cache"),
        UV_PYTHON_INSTALL_DIR=python_dir,
        UV_MANAGED_PYTHON="1",
        UV_NO_CACHE="0",
        UV_PYTHON_INSTALL_REGISTRY="0",
        UV_PYTHON_NO_REGISTRY="1",
    )

    # A venv records absolute paths. Keep it outside the distribution for all three modes.
    with TemporaryDirectory(prefix="frigobar-") as temp_dir:
        venv = os.path.join(temp_dir, ".venv")
        env["UV_PROJECT_ENVIRONMENT"] = venv
        if args[0] == "venv":
            args = (*args, venv)
        elif "--script" in args:
            env["VIRTUAL_ENV"] = venv
        try:
            run([os.path.join(runtime_dir, "uv.exe"), *args], cwd=app_dir, env=env, check=True)
        except (CalledProcessError, OSError) as e:
            raise ValueError(f"Prefetch failed while running uv {list2cmdline(args)}: {e}") from e

    # uv's minor-version aliases on Windows are absolute junctions, not portable installs.
    with os.scandir(python_dir) as entries:
        for entry in entries:
            if entry.stat(follow_symlinks=False).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
                os.rmdir(entry.path)


def preview_frigobar(
    script_path: str,
    target_directory: str = "frigobar",
    run_template: str | None = None,
    uv_version: str | None = None,
    env_vars: dict[str, str] | None = None,
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    prefetch: bool = False,
) -> tuple[_DistributionPlan, tuple[str, str] | None]:
    """Plan the distribution without writing files or contacting GitHub."""
    _format_env_vars(env_vars)
    plan = _plan_distribution(
        script_path,
        target_directory,
        run_template,
        check_lockfile=False,
        include=include,
        exclude=exclude,
        prefetch=prefetch,
    )
    return plan, _local_uv_version(uv_version)


def create_frigobar(
    script_path: str,
    target_directory: str = "frigobar",
    run_template: str | None = None,
    uv_version: str | None = None,
    env_vars: dict[str, str] | None = None,
    *,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    prefetch: bool = False,
) -> Frigobar:
    if prefetch and os.name != "nt":
        raise ValueError("--prefetch requires Windows to run the pinned uv.exe.")
    env_vars_lines = _format_env_vars(env_vars)
    plan = _plan_distribution(
        script_path,
        target_directory,
        run_template,
        check_lockfile=True,
        include=include,
        exclude=exclude,
        prefetch=prefetch,
    )
    version, uv_version_source = _local_uv_version(uv_version) or (
        _latest_uv_version(),
        "latest release",
    )
    uv_sha256 = _fetch_uv_sha256(version, required=True) if prefetch else _fetch_uv_sha256(version)
    if prefetch and not (uv_sha256 and re.fullmatch(r"[0-9a-f]{64}", uv_sha256)):
        raise ValueError(f"A valid SHA-256 checksum for uv {version} is required for --prefetch.")

    # Plan before creating the target so it never copies itself, even inside the app.
    directory = os.path.dirname(plan.bat_file)
    app_dir = os.path.join(directory, plan.run_directory)
    os.makedirs(app_dir)
    for rel_path in plan.files:
        destination = os.path.join(app_dir, rel_path)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copy2(os.path.join(plan.source_directory, rel_path), destination)

    if plan.prefetch_args and uv_sha256:
        runtime_dir = os.path.join(directory, "runtime")
        _download_uv(version, uv_sha256, runtime_dir)
        _prefetch_runtime(runtime_dir, app_dir, plan.prefetch_args, env_vars)

    uv_verify = ""
    if uv_sha256:
        uv_verify = (
            f"if ((Get-FileHash 'runtime\\uv.zip' -Algorithm SHA256).Hash -ne '{uv_sha256}') "
            "{ Remove-Item 'runtime\\uv.zip'; "
            "Write-Host 'Checksum mismatch: the downloaded uv is not the expected one.'; "
            "exit 1 }; "
        )
    with open(plan.bat_file, "w") as f:
        f.write(
            BATCH_TEMPLATE.format(
                uv_version=version,
                uv_url=_uv_archive_url(version),
                uv_verify=uv_verify,
                env_vars=env_vars_lines,
                run_directory=plan.run_directory,
                run_args=plan.run_args,
            )
        )

    return Frigobar(
        bat_file=plan.bat_file,
        run_directory=plan.run_directory,
        run_args=plan.run_args,
        uv_version=version,
        uv_version_source=uv_version_source,
        uv_sha256=uv_sha256,
        source_directory=plan.source_directory,
        file_count=len(plan.files),
        total_size=plan.total_size,
    )


def fill_frigobar(frigobar_path: str):
    bat_pattern = os.path.join(frigobar_path, "*.bat")
    bat_file = glob.glob(bat_pattern)[0]
    p = Popen(bat_file)
    stdout, stderr = p.communicate()
