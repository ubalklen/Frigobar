# Frigobar 
Distribute Python apps to Windows machines.

## Basic usage
If you have [uv](https://github.com/astral-sh/uv), you can try Frigobar without installation:
```bash
uvx frigobar my_app.py
```

This will create a `frigobar` folder, with a `my_app.bat` file in it. Send that folder to *any* Windows machine and open `my_app.bat` to run your app.

You can also install it:
```bash
pip install frigobar
frigobar my_app.py
```

## How it works
When building a distribution, frigobar copies your app to the `frigobar/app` folder.

When a user opens the launcher (`my_app.bat` in the example above) for the first time, the distribution:

1. Downloads a self-contained version of [uv](https://github.com/astral-sh/uv), a Python package manager.
2. Runs `uv run my_app.py`.
3. uv then downloads Python and all the necessary dependencies.

## Declaring dependencies
Declare your dependencies in a [`pyproject.toml`](https://docs.astral.sh/uv/pip/dependencies/#using-pyprojecttoml) file. It will be automatically included in the distribution (see [What is copied](#what-is-copied)).

Alternatively, you can declare your dependencies with [inline script metadata](https://packaging.python.org/en/latest/specifications/inline-script-metadata/) (PEP 723), for example:

```python
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "requests",
#     "pandas",
# ]
# ///
import requests
import pandas
```

If you still use the classic `requirements.txt`, you can use uv to migrate your dependencies to the modern stack supported by Frigobar, by either creating a uv project or adding them inline.

**Project** (creates a `pyproject.toml`)

```bash
uv init --bare
uv add -r requirements.txt
frigobar my_app.py
```

**Inline**

```bash
uv add --script my_app.py -r requirements.txt
frigobar my_app.py
```

## What is copied
**If there is a `pyproject.toml`** in the main script's directory or in one of its parents, the directory containing it will be considered the app root and all files in there will be copied to the distribution, except the files ignored by `.gitignore`.

**Otherwise**, only the main script file is copied and you must use inline script metadata to declare its dependencies.

In any case, you can force file inclusions and exclusions with `--include` and `--exclude`.

## uv version
The distribution always gets a fixed uv version, chosen when it is created, using the following logic:

1. The version explicitly given with `--uv-version`, for example `frigobar my_app.py --uv-version 0.11.28`
2. If no `--uv-version` is given, the version of the `uv` installed on the machine that runs Frigobar.
3. If there is no `uv` installed, the latest `uv` release at the time the distribution is created.

## Environment variables
Use `-e`/`--env-var` to set environment variables in the launcher:
```bash
frigobar my_app.py -e MY_VAR=value -e ANOTHER_VAR=123
```
Values are literal (`%USERPROFILE%` is not expanded) and are stored as plain text in the launcher, so don't use it for secrets.

## Custom `uv run` arguments
Anything beyond the defaults can be done with `--uv-run`, which sets the arguments of `uv run` in the launcher. Use `{script}` as a placeholder for the main script path. Paths are relative to the project directory, just like when you run `uv run` in your project.

`uv run` is highly configurable. Refer to its [documentation](https://docs.astral.sh/uv/reference/cli/#uv-run) to find the best approach for your app. Here are some common scenarios:

| Scenario | Command |
|---|---|
| Use a specific Python version | `frigobar my_app.py --uv-run "--python 3.12 {script}"` |
| Get the newest versions of the dependencies on every run | `frigobar my_app.py --uv-run "--upgrade {script}"`
| Run a Streamlit app | `frigobar my_app.py --uv-run "streamlit run {script} --server.port 8501"` |
| Run a Gunicorn app | `frigobar my_app.py --uv-run "gunicorn --chdir src my_app.main:app --workers 4"` |

## Options
```
> frigobar --help
usage: frigobar [-h] [--dry-run] [--prefetch] [--include PATTERN] [--exclude PATTERN] [--uv-run ARGS] [--uv-version X.Y.Z] [-e KEY=VALUE] script-path [target-directory]

Distribute Python apps to Windows machines. Copy the contents of the directory of the closest pyproject.toml from script-path to target-directory, respecting .gitignore. Without a pyproject.toml, copy script-path alone. The resulting target-directory can be copied to any Windows machine. Users should run "<script_name>.bat" to run the app. All the dependencies (declared in the pyproject.toml or inline in script-path), including Python, will be downloaded and installed on the first run by default.

positional arguments:
  script-path           Path to the main script of the app. Example: frigobar my_app.py
  target-directory      Folder where the distribution will be put. Defaults to 'frigobar'. Example: frigobar my_app.py dist

options:
  -h, --help            Show this help message and exit.
  --dry-run             Preview files and the 'uv run' command without writing the distribution or using the network.
  --prefetch            Download uv, managed Python and dependencies to the distribution, making it faster on the first run, but larger.
  --include PATTERN     Add files matching a .gitignore-style pattern relative to the app root, even if ignored by Git. Without a project, patterns are relative to the script's directory. Use '/' as the path separator. Repeat for multiple patterns. --exclude takes precedence over --include.
  --exclude PATTERN     Skip files matching a .gitignore-style pattern relative to the app root. Repeat for multiple patterns. The main script cannot be excluded. --exclude takes precedence over --include.
  --uv-run ARGS         Arguments passed to 'uv run' in the launcher. Use {script} as a placeholder for the main script path. Defaults to '{script}'. Quote the complete argument string. Example: --uv-run "--locked streamlit run {script} --server.port 8501"
  --uv-version X.Y.Z    Version of uv that the distribution downloads and uses. Defaults to the version of the uv installed on this machine or, without one, to the latest uv release.
  -e, --env-var KEY=VALUE
                        Set an environment variable near the start of the launcher, before uv is downloaded if needed, so it applies to the bootstrap, uv, and the app. Can be used multiple times. Values are stored as plain text in the launcher, so don't use it for secrets. Example: -e MY_VAR=value -e ANOTHER_VAR=123
```

## Rationale
A common technique to distribute Python apps is to "freeze" them using tools like [PyInstaller](https://pyinstaller.org/) or [cx_Freeze](https://cx-freeze.readthedocs.io/). These freezers create a standalone executable that contains your app and all its dependencies. This is a workable solution, but it has two main drawbacks:

1. The resulting frozen app is often huge. It's not uncommon to see a simple app taking up several megabytes.
2. Because dependency resolution is hard, the frozen app may contain more or less dependencies than it needs. Fewer dependencies lead to the dreaded "working-app-that-stop-working-when-you-freeze-it" situations. Unnecessary dependencies lead to bloated apps.

Frigobar avoids those problems by postponing the download of the Python interpreter and all the dependencies to the first time the user runs the app, making the app the smallest it can be. Under the hood, Frigobar uses uv, an extremely fast Python package installer and resolver. This ensures a robust and reproducible environment setup.

## Publishing

Refresh the release lock with `uv --no-config lock --python 3.13 --default-index https://pypi.org/simple` in an environment without index overrides. The publishing workflow verifies that the source archive contains the committed lock, that it uses only public PyPI URLs, and that `uv sync --locked` works from the extracted archive.