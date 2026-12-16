import os
import shutil
from os import path
from unittest.mock import MagicMock, patch

import pytest

from frigobar import cli, frigobar

test_dir = path.dirname(__file__)
target_dir = path.join(test_dir, "test_frigobar")
script_folder = path.join(test_dir, "script_folder")
script_path = path.join(script_folder, "script.py")


@pytest.fixture(autouse=True)
def delete_test_frigobar():
    shutil.rmtree(target_dir, ignore_errors=True)
    yield
    shutil.rmtree(target_dir, ignore_errors=True)


@pytest.fixture
def target_dir_inside_script_dir():
    new_target_dir = path.join(script_folder, "test_frigobar")
    shutil.rmtree(new_target_dir, ignore_errors=True)
    yield new_target_dir
    shutil.rmtree(new_target_dir, ignore_errors=True)


PYPROJECT = '[project]\nname = "p"\nversion = "1"\n'


def _read_bat(target, name="main.bat"):
    with open(path.join(str(target), name), "r") as f:
        return f.read()


def _make_project(tmp_path, pyproject_content):
    source_dir = tmp_path / "project"
    src_dir = source_dir / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "main.py").write_text("print('hello')")
    (source_dir / "pyproject.toml").write_text(pyproject_content)
    return source_dir, src_dir


def test_create_frigobar_copies_project_honoring_gitignore():
    result = frigobar.create_frigobar(script_path=script_path, target_directory=target_dir)

    app = path.join(target_dir, "app")
    assert path.exists(path.join(app, "script.py"))
    assert path.exists(path.join(app, "another_script.py"))
    assert path.exists(path.join(app, "pyproject.toml"))
    assert path.exists(path.join(app, ".gitignore"))
    # Ignored by .gitignore
    assert not path.exists(path.join(app, "data"))
    assert result.bat_file == path.join(target_dir, "script.bat")
    assert result.run_directory == "app"
    assert result.run_args == '"script.py"'
    assert result.source_directory == script_folder
    assert result.file_count == len(os.listdir(app))

    content = _read_bat(target_dir, "script.bat")
    assert 'cd /d "%~dp0app"' in content
    assert '%UV_CMD% run "script.py"' in content
    assert "PYTHONPATH" not in content


def test_create_frigobar_rel_script_path():
    original_cwd = os.getcwd()
    try:
        os.chdir(script_folder)
        frigobar.create_frigobar(script_path="script.py", target_directory=target_dir)

        assert path.exists(path.join(target_dir, "app", "script.py"))
        assert path.exists(path.join(target_dir, "app", "pyproject.toml"))
        assert path.exists(path.join(target_dir, "script.bat"))
    finally:
        os.chdir(original_cwd)


def test_script_without_pyproject_is_copied_alone(tmp_path):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "main.py").write_text("print('hello')")
    (source_dir / "other.py").write_text("")
    target = tmp_path / "dist"

    result = frigobar.create_frigobar(
        script_path=str(source_dir / "main.py"), target_directory=str(target)
    )

    assert os.listdir(target / "app") == ["main.py"]
    assert (result.file_count, result.total_size) == (1, len("print('hello')"))
    assert '%UV_CMD% run "main.py"' in _read_bat(target)


@pytest.mark.parametrize("git", [True, False])
def test_target_dir_inside_project_is_not_copied(target_dir_inside_script_dir, git):
    with patch(
        "frigobar.frigobar._get_git_non_ignored_files",
        wraps=frigobar._get_git_non_ignored_files if git else lambda directory: None,
    ):
        frigobar.create_frigobar(
            script_path=script_path, target_directory=target_dir_inside_script_dir
        )

    app = path.join(target_dir_inside_script_dir, "app")
    assert path.exists(path.join(app, "script.py"))
    assert not path.exists(path.join(app, "test_frigobar"))


def test_target_dir_inside_project_spelled_differently_is_not_copied(tmp_path):
    """The distribution must not copy itself even if its path differs in case"""
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "pyproject.toml").write_text(PYPROJECT)
    (source_dir / "main.py").write_text("print('hello')")
    target = tmp_path / "PROJECT" / "DIST"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        result = frigobar.create_frigobar(
            script_path=str(source_dir / "main.py"), target_directory=str(target)
        )

    assert result.file_count == 2
    assert sorted(os.listdir(target / "app")) == ["main.py", "pyproject.toml"]


def test_ignored_main_script_raises(tmp_path):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "pyproject.toml").write_text(PYPROJECT)
    (source_dir / ".gitignore").write_text("scratch.py\n")
    (source_dir / "scratch.py").write_text("print('hello')")
    target = tmp_path / "dist"

    with (
        patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None),
        pytest.raises(Exception, match="scratch.py is ignored by .gitignore"),
    ):
        frigobar.create_frigobar(
            script_path=str(source_dir / "scratch.py"), target_directory=str(target)
        )

    assert not target.exists()


def test_large_app_warns(tmp_path):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "pyproject.toml").write_text(PYPROJECT)
    (source_dir / "main.py").write_text("print('hello')")
    target = tmp_path / "dist"

    with (
        patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None),
        patch("frigobar.frigobar.LARGE_APP_SIZE", 10),
        pytest.warns(UserWarning, match=r"The app has 2 files \(\d+ B\)"),
    ):
        frigobar.create_frigobar(
            script_path=str(source_dir / "main.py"), target_directory=str(target)
        )


@pytest.mark.parametrize(
    "size, expected", [(0, "0 B"), (1023, "1023 B"), (1536, "1.5 KB"), (5 * 1024**3, "5.0 GB")]
)
def test_format_size(size, expected):
    assert frigobar.format_size(size) == expected


@pytest.mark.parametrize(
    "run_template, expected",
    [
        (
            "gunicorn --chdir src my_app.main:app --workers 4",
            '%UV_CMD% run gunicorn --chdir src my_app.main:app --workers 4',
        ),
        (
            "--python 3.12 streamlit run {script} --server.port 8501",
            '%UV_CMD% run --python 3.12 streamlit run "script.py" --server.port 8501',
        ),
    ],
)
def test_create_frigobar_with_run_template(run_template, expected):
    result = frigobar.create_frigobar(
        script_path=script_path, target_directory=target_dir, run_template=run_template
    )

    assert expected in _read_bat(target_dir, "script.bat")
    assert f'%UV_CMD% run {result.run_args}' == expected


def _make_flat_project(tmp_path):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "pyproject.toml").write_text(PYPROJECT)
    (source_dir / "script.py").write_text("print('hello')")
    return source_dir


def test_create_frigobar_excludes_git_dir(tmp_path):
    source_dir = _make_flat_project(tmp_path)
    (source_dir / ".git").mkdir()
    (source_dir / ".git" / "config").write_text("[core]")
    (source_dir / "real_file.txt").write_text("keep me")
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        frigobar.create_frigobar(
            script_path=str(source_dir / "script.py"), target_directory=str(target)
        )

    assert not (target / "app" / ".git").exists()
    assert (target / "app" / "real_file.txt").exists()


def test_create_frigobar_git_based_filtering(tmp_path):
    source_dir = _make_flat_project(tmp_path)
    (source_dir / "ignored.log").write_text("should be ignored")
    (source_dir / ".venv").mkdir()
    (source_dir / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin")
    # The index may list files deleted from the working tree
    git_files = {"script.py", "pyproject.toml", "deleted.py"}
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=git_files):
        frigobar.create_frigobar(
            script_path=str(source_dir / "script.py"), target_directory=str(target)
        )

    assert sorted(os.listdir(target / "app")) == ["pyproject.toml", "script.py"]


def test_create_frigobar_falls_back_to_pathspec_when_no_git(tmp_path):
    source_dir = _make_flat_project(tmp_path)
    (source_dir / ".gitignore").write_text("*.log\nbuild/\n")
    (source_dir / "debug.log").write_text("log data")
    (source_dir / "build").mkdir()
    (source_dir / "build" / "output.bin").write_text("binary data")
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        frigobar.create_frigobar(
            script_path=str(source_dir / "script.py"), target_directory=str(target)
        )

    assert (target / "app" / ".gitignore").exists()
    assert not (target / "app" / "debug.log").exists()
    assert not (target / "app" / "build").exists()


def test_get_git_non_ignored_files_handles_non_ascii_names():
    mock_result = MagicMock()
    mock_result.stdout = "tracked.py\0Notificação.docx\0résumé.txt\0"

    with patch("frigobar.frigobar.run", return_value=mock_result) as mock_run:
        result = frigobar._get_git_non_ignored_files("/fake/dir")

    assert result == {
        os.path.normpath("tracked.py"),
        os.path.normpath("Notificação.docx"),
        os.path.normpath("résumé.txt"),
    }
    cmd = mock_run.call_args[0][0]
    assert "-z" in cmd
    assert "core.quotepath=false" in cmd
    assert mock_run.call_args[1]["encoding"] == "utf-8"


def test_create_frigobar_with_non_ascii_filenames(tmp_path):
    source_dir = _make_flat_project(tmp_path)
    (source_dir / "Notificação.docx").write_bytes(b"doc content")
    (source_dir / "résumé.txt").write_text("resume")
    target = tmp_path / "dist"

    git_files = {"script.py", "pyproject.toml", "Notificação.docx", "résumé.txt"}
    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=git_files):
        frigobar.create_frigobar(
            script_path=str(source_dir / "script.py"), target_directory=str(target)
        )

    assert (target / "app" / "Notificação.docx").exists()
    assert (target / "app" / "résumé.txt").exists()


def test_pyproject_in_parent_directory_is_discovered(tmp_path):
    """The closest pyproject.toml up the tree is used and uv runs from its directory"""
    _, src_dir = _make_project(tmp_path, '[project]\nname = "p"\nversion = "1"\n')
    target = tmp_path / "dist"

    frigobar.create_frigobar(script_path=str(src_dir / "main.py"), target_directory=str(target))

    assert (target / "app" / "pyproject.toml").exists()
    assert (target / "app" / "src" / "main.py").exists()
    content = _read_bat(target)
    assert 'cd /d "%~dp0app"' in content
    assert '%UV_CMD% run "src\\main.py"' in content


def test_package_project_ships_files_needed_to_build_it(tmp_path):
    """Files referenced by pyproject.toml (readme, package) are shipped with the project"""
    source_dir, src_dir = _make_project(
        tmp_path,
        '[project]\nname = "my-pkg"\nversion = "1.0"\nreadme = "README.md"\n\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/mypkg"]\n',
    )
    (source_dir / "README.md").write_text("# readme")
    (src_dir / "mypkg").mkdir()
    (src_dir / "mypkg" / "__init__.py").write_text("")
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )

    assert (target / "app" / "README.md").exists()
    assert (target / "app" / "src" / "mypkg" / "__init__.py").exists()


def test_uv_lock_and_python_version_are_shipped(tmp_path):
    """Companion files are shipped and uv run uses the lock without any extra flag"""
    _, src_dir = _make_project(tmp_path, "")
    (src_dir / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "1"\n')
    (src_dir / "uv.lock").write_text("lock")
    (src_dir / ".python-version").write_text("3.12")
    target = tmp_path / "dist"

    frigobar.create_frigobar(script_path=str(src_dir / "main.py"), target_directory=str(target))
    assert (target / "app" / "uv.lock").read_text() == "lock"
    assert (target / "app" / ".python-version").read_text() == "3.12"
    assert '%UV_CMD% run "main.py"' in _read_bat(target)


def test_cli_prints_summary(tmp_path, capsys):
    source_dir = _make_flat_project(tmp_path)
    target = tmp_path / "dist"

    with (
        patch("sys.argv", ["frigobar", str(source_dir / "script.py"), str(target)]),
        patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None),
    ):
        cli.main()

    out = capsys.readouterr().out
    assert "It contains 2 files (" in out
    assert f"copied from {source_dir}" in out
    assert "It runs 'uv run \"script.py\"'" in out


def test_cli_uv_run_arguments(tmp_path, capsys):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    script_path = source_dir / "main.py"
    script_path.write_text("print('hello')")
    target = tmp_path / "dist"

    with patch(
        "sys.argv",
        [
            "frigobar",
            str(script_path),
            str(target),
            "--uv-run",
            "--python 3.12 {script}",
        ],
    ):
        cli.main()

    assert '%UV_CMD% run --python 3.12 "main.py"' in _read_bat(target)
    assert "It runs 'uv run --python 3.12 \"main.py\"'" in capsys.readouterr().out


def test_cli_env_var_without_value_fails(capsys):
    with (
        patch("sys.argv", ["frigobar", script_path, target_dir, "-e", "MY_VAR"]),
        pytest.raises(SystemExit),
    ):
        cli.main()

    assert "Expected KEY=VALUE" in capsys.readouterr().err
    assert not path.exists(target_dir)


@pytest.mark.parametrize(
    "removed_args, hint",
    [
        (["-r", "requirements.txt"], "uv add -r requirements.txt"),
        (["--python", "3.12"], '--uv-run "--python <version> {script}"'),
        (["--run-template", "--python 3.12 {script}"], "unrecognized arguments: --run-template"),
        (["--copy-directory"], "is now copied automatically"),
        (["--include-directory"], "unrecognized arguments: --include-directory"),
    ],
)
def test_cli_removed_options_point_to_replacement(removed_args, hint, capsys):
    with (
        patch("sys.argv", ["frigobar", script_path, target_dir, *removed_args]),
        pytest.raises(SystemExit),
    ):
        cli.main()

    assert hint in capsys.readouterr().err
    assert not path.exists(target_dir)
