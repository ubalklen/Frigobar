import glob
import os
import re
import shutil
import tomllib
import warnings
from subprocess import CalledProcessError, Popen, run
from typing import NamedTuple

import pathspec

ALWAYS_EXCLUDED = {".git"}
# Apps above this size trigger a warning, as they likely contain unwanted files
LARGE_APP_SIZE = 100 * 1024 * 1024

BATCH_TEMPLATE = """@echo off
setlocal
cd /d "%~dp0"

echo Checking uv installation...

REM Check if uv is in PATH or in the current directory
where uv >nul 2>nul
if %ERRORLEVEL% NEQ 0 (
    if not exist uv.exe (
        echo uv not found. Downloading uv...
        powershell -Command "Invoke-WebRequest -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'uv.zip'; Expand-Archive 'uv.zip' -DestinationPath '.' -Force; Remove-Item 'uv.zip'"
    )
)

{env_vars}
echo Running app...
REM If downloaded locally, use .\\uv.exe, otherwise try system uv
if exist uv.exe (
    set UV_CMD="%~dp0uv.exe"
) else (
    set UV_CMD=uv
)

cd /d "%~dp0{run_directory}"
%UV_CMD% run {run_args}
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


def format_size(size):
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"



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


class Frigobar(NamedTuple):
    bat_file: str
    # Directory, relative to the distribution, where `uv run` is executed
    run_directory: str
    # Arguments passed to `uv run`
    run_args: str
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


def _format_env_vars(env_vars):
    def escape_batch_value(value):
        value = value.replace("%", "%%")
        for char in "^&|<>()":
            value = value.replace(char, f"^{char}")
        return value

    return "".join(f"set {key}={escape_batch_value(value)}\n" for key, value in (env_vars or {}).items())


def _plan_distribution(
    script_path: str,
    target_directory: str,
    run_template: str | None,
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

    script_key = os.path.normcase(rel_script_path)
    if pyproject_path and not any(os.path.normcase(f) == script_key for f in files):
        raise Exception(
            f"The main script {rel_script_path} is ignored by .gitignore, so it would not "
            "be copied to the distribution."
        )

    has_inline_metadata = False
    if pyproject_path and not run_template:
        has_inline_metadata = _has_inline_metadata(script_path)
    # uv ignores the project when running a script with inline metadata directly
    if pyproject_path and (run_template or not has_inline_metadata):
        included = {os.path.normcase(f) for f in files}
        if "pyproject.toml" not in included:
            message = "pyproject.toml is ignored and will not be copied to the distribution."
            if not run_template:
                raise ValueError(
                    f"{message} Add inline script metadata to the script."
                )
            warnings.warn(f"{message} This can change how uv resolves dependencies.", stacklevel=3)
        else:
            lockfile = os.path.join(source_directory, "uv.lock")
            if "uv.lock" not in included and os.path.isfile(lockfile):
                warnings.warn(
                    "uv.lock is ignored and will not be copied to the distribution. "
                    "Dependencies will be resolved on the end user's machine.",
                    stacklevel=3,
                )
            else:
                _check_lockfile(source_directory)

    planned_files = tuple(sorted(files))
    total_size = sum(os.path.getsize(os.path.join(source_directory, f)) for f in planned_files)
    if total_size > LARGE_APP_SIZE:
        warnings.warn(
            f"The app has {len(files)} files ({format_size(total_size)}) from "
            f"{source_directory}. If that's more than expected, add the unwanted files to "
            ".gitignore.",
            stacklevel=3,
        )

    # uv run is executed from the app directory, as during development
    run_directory = "app"
    run_args = (run_template or "{script}").replace("{script}", f'"{rel_script_path}"')

    script_basename = os.path.splitext(os.path.basename(script_path))[0]
    bat_file = os.path.join(target_directory, f"{script_basename}.bat")
    return _DistributionPlan(
        bat_file,
        run_directory,
        run_args,
        source_directory,
        planned_files,
        total_size,
    )


def create_frigobar(
    script_path: str,
    target_directory: str = "frigobar",
    run_template: str | None = None,
    env_vars: dict[str, str] | None = None,
) -> Frigobar:
    env_vars_lines = _format_env_vars(env_vars)
    plan = _plan_distribution(
        script_path,
        target_directory,
        run_template,
    )
    # Plan before creating the target so it never copies itself, even inside the app.
    directory = os.path.dirname(plan.bat_file)
    app_dir = os.path.join(directory, plan.run_directory)
    os.makedirs(app_dir)
    for rel_path in plan.files:
        destination = os.path.join(app_dir, rel_path)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copy2(os.path.join(plan.source_directory, rel_path), destination)

    with open(plan.bat_file, "w") as f:
        f.write(
            BATCH_TEMPLATE.format(
                env_vars=env_vars_lines,
                run_directory=plan.run_directory,
                run_args=plan.run_args,
            )
        )

    return Frigobar(
        bat_file=plan.bat_file,
        run_directory=plan.run_directory,
        run_args=plan.run_args,
        source_directory=plan.source_directory,
        file_count=len(plan.files),
        total_size=plan.total_size,
    )


def fill_frigobar(frigobar_path: str):
    bat_pattern = os.path.join(frigobar_path, "*.bat")
    bat_file = glob.glob(bat_pattern)[0]
    p = Popen(bat_file)
    stdout, stderr = p.communicate()
