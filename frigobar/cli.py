import argparse
import os
import warnings
from subprocess import list2cmdline

from frigobar import frigobar

# Options removed in favor of --uv-run: (flags, takes a value, hint)
REMOVED_OPTIONS = [
    (
        ("-t", "--pyproject-file"),
        True,
        "The closest pyproject.toml in the script's directory or its parents is now used "
        "automatically.",
    ),
    (
        ("-r", "--requirements-file"),
        True,
        'Declare the dependencies in the script with "uv add --script <script> -r '
        'requirements.txt", or in a project with "uv init --bare" and "uv add -r '
        'requirements.txt".',
    ),
    (
        ("-p", "--python-version", "--python"),
        True,
        'Use --uv-run "--python <version> {script}".',
    ),
    (
        ("--copy-directory",),
        False,
        "The project directory (where pyproject.toml is) is now copied automatically. For a "
        'script without one, create it with "uv init --bare".',
    ),
]


def _format_warning(message, *args, **kwargs):
    return f"Warning: {message}\n"


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Distribute Python apps to Windows machines. Copy the contents of the directory of "
            "the closest pyproject.toml from script-path to target-directory, respecting "
            ".gitignore. Without a pyproject.toml, copy script-path alone. The resulting "
            "target-directory can be copied to any Windows machine. Users should run "
            '"<script_name>.bat" to run the app. All the dependencies (declared in the '
            "pyproject.toml or inline in script-path), including Python, will be downloaded "
            "and installed on the first run by default."
        ),
        add_help=False,
    )
    parser.add_argument(
        "-h", "--help", action="help", help="Show this help message and exit."
    )
    parser.add_argument(
        "script_path",
        metavar="script-path",
        help="Path to the main script of the app. Example: frigobar my_app.py",
    )
    parser.add_argument(
        "target_directory",
        metavar="target-directory",
        default="frigobar",
        nargs="?",
        help=(
            "Folder where the distribution will be put. Defaults to 'frigobar'. "
            "Example: frigobar my_app.py dist"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Preview files and the 'uv run' command without writing the distribution or "
            "using the network."
        ),
    )
    parser.add_argument(
        "--prefetch",
        action="store_true",
        help=(
            "Download uv, managed Python and dependencies to the distribution, making it "
            "faster on the first run, but larger."
        ),
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "Add files matching a .gitignore-style pattern relative to the app root, even if "
            "ignored by Git. Without a project, patterns are relative to the script's directory. "
            "Use '/' as the path separator. Repeat for multiple patterns. "
            "--exclude takes precedence over --include."
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="PATTERN",
        help=(
            "Skip files matching a .gitignore-style pattern relative to the app root. "
            "Repeat for multiple patterns. The main script cannot be excluded. "
            "--exclude takes precedence over --include."
        ),
    )
    parser.add_argument(
        "--uv-run",
        dest="run_template",
        default=None,
        metavar="ARGS",
        help=(
            "Arguments passed to 'uv run' in the launcher. Use {script} as a placeholder for "
            "the main script path. Defaults to '{script}'. Quote the complete argument string. "
            'Example: --uv-run "--locked streamlit run {script} --server.port 8501"'
        ),
    )
    parser.add_argument(
        "--uv-version",
        default=None,
        metavar="X.Y.Z",
        help=(
            "Version of uv that the distribution downloads and uses. Defaults to the version "
            "of uv installed on this machine or, without one, to the latest uv release."
        ),
    )
    parser.add_argument(
        "-e",
        "--env-var",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=(
            "Set an environment variable near the start of the batch file, before uv is "
            "downloaded if needed, so it applies to the bootstrap, uv, and the app. "
            "Can be used multiple times. Values are stored as plain text in the batch file, "
            "so don't use it for secrets. "
            "Example: -e MY_VAR=value -e ANOTHER_VAR=123"
        ),
    )
    for i, (flags, takes_value, _) in enumerate(REMOVED_OPTIONS):
        parser.add_argument(
            *flags,
            dest=f"removed_{i}",
            action="store" if takes_value else "store_true",
            help=argparse.SUPPRESS,
        )

    args = parser.parse_args()
    for i, (flags, _, hint) in enumerate(REMOVED_OPTIONS):
        if getattr(args, f"removed_{i}"):
            parser.error(f"{flags[-1]} was removed. {hint}")

    env_vars = {}
    for env_var in args.env_var:
        name, sep, value = env_var.partition("=")
        if not sep:
            parser.error(f"Invalid --env-var: {env_var!r}. Expected KEY=VALUE.")
        env_vars[name] = value

    warnings.formatwarning = _format_warning
    try:
        options = (args.script_path, args.target_directory, args.run_template, args.uv_version)
        if args.dry_run:
            plan, uv_pin = frigobar.preview_frigobar(
                *options,
                env_vars=env_vars,
                include=args.include,
                exclude=args.exclude,
                prefetch=args.prefetch,
            )
            run_directory = os.path.join(os.path.dirname(plan.bat_file), plan.run_directory)
            print(f"Dry run: would create {plan.bat_file}")
            print(
                f"Would copy {len(plan.files)} files ({frigobar.format_size(plan.total_size)}) "
                f"from {plan.source_directory} to {run_directory}:"
            )
            for file in plan.files:
                print(f"  {file}")
            print(f"Would run 'uv run {plan.run_args}' from {run_directory}")
            if uv_pin is None:
                print("Would use the latest uv release (resolved when creating the distribution).")
            else:
                version, source = uv_pin
                print(f"Would use uv {version} (from {source}).")
            if plan.prefetch_args:
                command = list2cmdline(plan.prefetch_args)
                if plan.prefetch_args[0] == "venv":
                    command += ' "<temporary environment>"'
                print(
                    "Would verify runtime\\uv.exe and populate runtime\\python and runtime\\cache."
                )
                print(f"Would run 'uv {command}' without running the app or shipping a venv.")
            print("The uv release, checksum and lockfile are not verified in a dry run.")
            return
        result = frigobar.create_frigobar(
            *options,
            env_vars=env_vars,
            include=args.include,
            exclude=args.exclude,
            prefetch=args.prefetch,
        )
    except Exception as e:
        parser.exit(1, f"Error: {e}\n")
    run_directory = os.path.join(args.target_directory, result.run_directory)
    print(f"Created {os.path.join(args.target_directory, os.path.basename(result.bat_file))}")
    print(
        f"It contains {result.file_count} files ({frigobar.format_size(result.total_size)}) "
        f"copied from {result.source_directory}"
    )
    checksum = "" if result.uv_sha256 else ", without checksum verification"
    print(f"It uses uv {result.uv_version} (from {result.uv_version_source}{checksum})")
    print(f"It runs 'uv run {result.run_args}' from {run_directory}")
    if args.prefetch:
        print("It includes verified runtime\\uv.exe, managed Python and the uv cache.")


if __name__ == "__main__":
    main()
