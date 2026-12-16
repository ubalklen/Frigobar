import os
import re
import shutil
import subprocess
import warnings
from os import path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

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


FAKE_SHA256 = "ab" * 32
# Captured before the autouse fixture replaces it
real_fetch_uv_sha256 = frigobar._fetch_uv_sha256


@pytest.fixture(autouse=True)
def no_network():
    """Pin uv without touching the network or the local uv installation"""
    with (
        patch("frigobar.frigobar._installed_uv_version", return_value="0.11.28"),
        patch("frigobar.frigobar._latest_uv_version", return_value="0.13.13"),
        patch("frigobar.frigobar._fetch_uv_sha256", return_value=FAKE_SHA256) as fetch,
    ):
        yield fetch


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
    assert '"%~dp0runtime\\uv.exe" run "script.py"' in content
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
    assert '"%~dp0runtime\\uv.exe" run "main.py"' in _read_bat(target)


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


@pytest.mark.parametrize(
    "mode",
    [
        "no-git",
        pytest.param("git", marks=pytest.mark.skipif(not shutil.which("git"), reason="no git")),
        pytest.param(
            "tracked", marks=pytest.mark.skipif(not shutil.which("git"), reason="no git")
        ),
    ],
)
def test_project_metadata_follows_gitignore(tmp_path, monkeypatch, mode):
    source_dir, src = _make_project(tmp_path, PYPROJECT)
    (source_dir / "uv.lock").write_text("lock")
    (source_dir / ".python-version").write_text("3.12")
    (source_dir / ".gitignore").write_text("uv.lock\n.python-version\n")
    target = tmp_path / "dist"
    if mode == "no-git":
        monkeypatch.setattr(frigobar, "_get_git_non_ignored_files", lambda _: None)
    else:
        _git("init", "-q", cwd=source_dir)
    if mode == "tracked":
        with (source_dir / ".gitignore").open("a") as ignore:
            ignore.write("pyproject.toml\n")
        _git("add", "-f", "pyproject.toml", "uv.lock", ".python-version", cwd=source_dir)

    with (
        patch("frigobar.frigobar._lockfile_is_current", return_value=True) as check,
        warnings.catch_warnings(record=True) as emitted,
    ):
        warnings.simplefilter("always")
        frigobar.create_frigobar(str(src / "main.py"), str(target))

    tracked = mode == "tracked"
    assert (target / "app" / "pyproject.toml").is_file()
    assert (target / "app" / "uv.lock").exists() == tracked
    assert (target / "app" / ".python-version").exists() == tracked
    if tracked:
        check.assert_called_once_with(str(source_dir))
        assert not emitted
    else:
        check.assert_not_called()
        assert len(emitted) == 1
        assert "uv.lock is ignored" in str(emitted[0].message)
        assert "Dependencies will be resolved" in str(emitted[0].message)


@pytest.mark.parametrize("mode", ["default", "inline", "custom"])
def test_ignored_pyproject_keeps_the_project_root(tmp_path, mode, no_network):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / ".gitignore").write_text("/pyproject.toml\n")
    script = src / "main.py"
    if mode == "inline":
        script.write_text("# /// script\n# dependencies = []\n# ///\nprint('hello')\n")
    run_template = "--no-project {script}" if mode == "custom" else None
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        if mode == "default":
            for package in (frigobar.preview_frigobar, frigobar.create_frigobar):
                with pytest.raises(
                    ValueError, match=r"pyproject\.toml is ignored.*inline script metadata"
                ):
                    package(str(script), str(target))
            assert not target.exists()
            no_network.assert_not_called()
            return

        with warnings.catch_warnings(record=True) as emitted:
            warnings.simplefilter("always")
            plan, _ = frigobar.preview_frigobar(str(script), str(target), run_template=run_template)
            result = frigobar.create_frigobar(str(script), str(target), run_template=run_template)

    assert result.source_directory == plan.source_directory == str(source)
    assert "pyproject.toml" not in plan.files
    assert not (target / "app" / "pyproject.toml").exists()
    assert (target / "app" / "src" / "main.py").is_file()
    if mode == "custom":
        assert len(emitted) == 2
        assert all("pyproject.toml is ignored" in str(w.message) for w in emitted)
    else:
        assert not emitted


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
            '"%~dp0runtime\\uv.exe" run gunicorn --chdir src my_app.main:app --workers 4',
        ),
        (
            "--python 3.12 streamlit run {script} --server.port 8501",
            '"%~dp0runtime\\uv.exe" run --python 3.12 streamlit run "script.py" --server.port 8501',
        ),
    ],
)
def test_create_frigobar_with_run_template(run_template, expected):
    result = frigobar.create_frigobar(
        script_path=script_path, target_directory=target_dir, run_template=run_template
    )

    assert expected in _read_bat(target_dir, "script.bat")
    assert f'"%~dp0runtime\\uv.exe" run {result.run_args}' == expected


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


def _git(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_git_submodule_files_are_copied(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    (library / "lib.py").write_text("")
    (library / ".gitignore").write_text("*.log\n")
    (library / "debug.log").write_text("")
    _git("init", "-q", cwd=library)
    _git("add", ".", cwd=library)
    _git("commit", "-qm", "library", cwd=library)

    source_dir = _make_flat_project(tmp_path)
    _git("init", "-q", cwd=source_dir)
    _git(
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(library),
        "vendor",
        cwd=source_dir,
    )
    target = tmp_path / "dist"

    frigobar.create_frigobar(
        script_path=str(source_dir / "script.py"), target_directory=str(target)
    )

    assert (target / "app" / "vendor" / "lib.py").exists()
    assert not (target / "app" / "vendor" / "debug.log").exists()
    assert not (target / "app" / "vendor" / ".git").exists()


def test_uninitialized_git_submodule_warns(tmp_path):
    (tmp_path / "vendor").mkdir()
    (tmp_path / "script.py").write_text("")

    with (
        patch("frigobar.frigobar._git_ls_files", return_value=["script.py", "vendor"]),
        pytest.warns(UserWarning, match="submodule .*vendor is not initialized"),
    ):
        files = frigobar._get_git_non_ignored_files(str(tmp_path))

    assert files == {"script.py"}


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
    assert '"%~dp0runtime\\uv.exe" run "src\\main.py"' in content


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

    with patch("frigobar.frigobar._lockfile_is_current", return_value=True) as check:
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )

    check.assert_called_once_with(str(src_dir))
    assert (target / "app" / "uv.lock").read_text() == "lock"
    assert (target / "app" / ".python-version").read_text() == "3.12"
    assert '"%~dp0runtime\\uv.exe" run "main.py"' in _read_bat(target)


def test_outdated_uv_lock_warns_and_is_still_shipped(tmp_path):
    source_dir, src_dir = _make_project(tmp_path, '[project]\nname = "p"\nversion = "1"\n')
    (source_dir / "uv.lock").write_text("lock")
    target = tmp_path / "dist"

    with (
        patch("frigobar.frigobar._lockfile_is_current", return_value=False),
        pytest.warns(UserWarning, match="uv.lock is out of date"),
    ):
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )

    assert (target / "app" / "uv.lock").exists()


def test_workspace_lockfile_in_parent_warns(tmp_path):
    source_dir, src_dir = _make_project(tmp_path, "[tool.uv.workspace]\nmembers = ['src']\n")
    (source_dir / "uv.lock").write_text("lock")
    (src_dir / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "1"\n')
    target = tmp_path / "dist"

    with pytest.warns(UserWarning, match="will not be shipped"):
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )

    assert not (target / "app" / "uv.lock").exists()


def test_lockfile_of_unrelated_parent_project_does_not_warn(tmp_path):
    source_dir, src_dir = _make_project(tmp_path, '[project]\nname = "outer"\nversion = "1"\n')
    (source_dir / "uv.lock").write_text("lock")
    (src_dir / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "1"\n')
    target = tmp_path / "dist"

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )


def test_inline_metadata_script_in_project(tmp_path):
    """The project is shipped, but its lockfile isn't checked: uv uses the inline metadata"""
    source_dir, src_dir = _make_project(tmp_path, PYPROJECT)
    (source_dir / "uv.lock").write_text("lock")
    (src_dir / "main.py").write_text(
        '# /// script\n# dependencies = ["requests"]\n# ///\nimport requests\n'
    )
    target = tmp_path / "dist"

    with patch("frigobar.frigobar._lockfile_is_current") as check:
        frigobar.create_frigobar(
            script_path=str(src_dir / "main.py"), target_directory=str(target)
        )

    check.assert_not_called()
    assert (target / "app" / "pyproject.toml").exists()
    assert '"%~dp0runtime\\uv.exe" run "src\\main.py"' in _read_bat(target)


@pytest.mark.parametrize(
    "uv_version, installed, expected",
    [
        ("0.9.0", "0.11.28", ("0.9.0", "--uv-version")),
        (None, "0.11.28", ("0.11.28", "your uv installation")),
        (None, None, ("0.13.13", "latest release")),
    ],
)
def test_uv_version_is_pinned_with_checksum(no_network, uv_version, installed, expected):
    with patch("frigobar.frigobar._installed_uv_version", return_value=installed):
        result = frigobar.create_frigobar(
            script_path=script_path, target_directory=target_dir, uv_version=uv_version
        )

    version = expected[0]
    assert (result.uv_version, result.uv_version_source) == expected
    no_network.assert_called_once_with(version)
    content = _read_bat(target_dir, "script.bat")
    assert f"releases/download/{version}/uv-x86_64-pc-windows-msvc.zip" in content
    assert f"-ne '{FAKE_SHA256}'" in content
    assert "where uv" not in content


def test_invalid_uv_version_raises_before_creating_anything():
    with pytest.raises(Exception, match="Invalid uv version"):
        frigobar.create_frigobar(
            script_path=script_path, target_directory=target_dir, uv_version="1.0' & calc"
        )

    assert not path.exists(target_dir)


def test_fetch_uv_sha256_reports_missing_version():
    error = HTTPError("url", 404, "Not Found", None, None)
    with (
        patch("frigobar.frigobar.urlopen", side_effect=error),
        pytest.raises(Exception, match="uv 9.9.9 was not found"),
    ):
        real_fetch_uv_sha256("9.9.9")


def test_offline_generation_skips_checksum_with_warning():
    with (
        patch("frigobar.frigobar._fetch_uv_sha256", real_fetch_uv_sha256),
        patch("frigobar.frigobar.urlopen", side_effect=URLError("offline")),
        pytest.warns(UserWarning, match="without verifying it"),
    ):
        result = frigobar.create_frigobar(script_path=script_path, target_directory=target_dir)

    assert result.uv_sha256 is None
    content = _read_bat(target_dir, "script.bat")
    assert "releases/download/0.11.28/uv-x86_64-pc-windows-msvc.zip" in content
    assert "Get-FileHash" not in content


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


def test_cli_dry_run_previews_the_files_and_command_from_a_real_build(tmp_path, capsys, no_network):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / ".gitignore").write_text("ignored.txt\nuv.lock\n.python-version\n")
    (source / "ignored.txt").write_text("not shipped")
    (source / "uv.lock").write_text("lock")
    (source / ".python-version").write_text("3.12")
    script = str(src / "main.py")
    target = source / "dist"
    run_template = "--python 3.12 {script}"
    with (
        patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None),
        patch("frigobar.frigobar._lockfile_is_current", return_value=True) as check_lockfile,
    ):
        with (
            patch(
                "sys.argv", ["frigobar", script, str(target), "--dry-run", "--uv-run", run_template]
            ),
            pytest.warns(UserWarning, match=r"uv\.lock is ignored"),
        ):
            cli.main()
        assert not target.exists()
        no_network.assert_not_called()
        with pytest.warns(UserWarning, match=r"uv\.lock is ignored"):
            frigobar.create_frigobar(script, str(target), run_template=run_template)
        check_lockfile.assert_not_called()

    out = capsys.readouterr().out
    app = target / "app"
    app_files = [f for f in app.rglob("*") if f.is_file()]
    copied = sorted(str(f.relative_to(app)) for f in app_files)
    assert [line[2:] for line in out.splitlines() if line.startswith("  ")] == copied
    assert "ignored.txt" not in copied
    assert "uv.lock" not in copied
    assert ".python-version" not in copied
    total_bytes = sum(f.stat().st_size for f in app_files)
    assert f"Would copy {len(copied)} files ({total_bytes} B) from {source} to {app}:" in out
    assert f"Dry run: would create {target / 'main.bat'}" in out
    run_args = f'--python 3.12 "{src.relative_to(source) / "main.py"}"'
    assert f"Would run 'uv run {run_args}' from {app}" in out
    assert f'"%~dp0runtime\\uv.exe" run {run_args}' in _read_bat(target)
    assert "Would use uv 0.11.28 (from your uv installation)." in out


@pytest.mark.parametrize(
    "use_git",
    [False, pytest.param(True, marks=pytest.mark.skipif(not shutil.which("git"), reason="no git"))],
)
def test_cli_exclude_previews_and_copies_the_same_files(tmp_path, monkeypatch, capsys, use_git):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / "tests").mkdir()
    (source / "tests" / "test_app.py").write_text("not shipped")
    (src / "tests").mkdir()
    (src / "tests" / "helper.py").write_text("shipped")
    (src / "debug.log").write_text("not shipped")
    (source / "ignored.txt").write_text("not shipped")
    (source / ".gitignore").write_text("ignored.txt\n")
    if use_git:
        _git("init", "-q", cwd=source)
        _git("add", ".", cwd=source)
    else:
        monkeypatch.setattr(frigobar, "_get_git_non_ignored_files", lambda _: None)

    monkeypatch.chdir(src)
    target = tmp_path / "dist"
    argv = [
        "frigobar",
        "main.py",
        str(target),
        "--exclude",
        "/tests/",
        "--exclude",
        "*.log",
        "--exclude",
        "missing.txt",
    ]
    monkeypatch.setattr("sys.argv", [*argv, "--dry-run"])
    cli.main()
    preview = capsys.readouterr().out
    assert not target.exists()

    monkeypatch.setattr("sys.argv", argv)
    cli.main()
    app = target / "app"
    copied = sorted(str(f.relative_to(app)) for f in app.rglob("*") if f.is_file())
    assert copied == [
        ".gitignore",
        "pyproject.toml",
        path.join("src", "main.py"),
        path.join("src", "tests", "helper.py"),
    ]
    assert [line[2:] for line in preview.splitlines() if line.startswith("  ")] == copied
    total_bytes = sum((app / name).stat().st_size for name in copied)
    assert f"Would copy 4 files ({total_bytes} B)" in preview
    assert f"It contains 4 files ({total_bytes} B)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "use_git",
    [False, pytest.param(True, marks=pytest.mark.skipif(not shutil.which("git"), reason="no git"))],
)
def test_cli_include_adds_ignored_files_in_preview_and_build(tmp_path, monkeypatch, capsys, use_git):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / ".gitignore").write_text("data/\n*.json\n")
    (source / "data" / "nested").mkdir(parents=True)
    (source / "data" / "nested" / "keep.txt").write_text("shipped")
    (source / "data" / "debug.log").write_text("not shipped")
    (src / "data").mkdir()
    (src / "data" / "other.txt").write_text("not shipped")
    (src / "settings.json").write_text("{}")
    if use_git:
        _git("init", "-q", cwd=source)
    else:
        monkeypatch.setattr(frigobar, "_get_git_non_ignored_files", lambda _: None)

    monkeypatch.chdir(src)
    target = tmp_path / "dist"
    argv = ["frigobar", "main.py", str(target)]
    includes = ["--include", "/data/", "--include", "*.json", "--include", "/missing/"]
    excludes = ["--exclude", "*.log"]
    monkeypatch.setattr("sys.argv", [*argv, *includes, *excludes, "--dry-run"])
    cli.main()
    preview = capsys.readouterr().out
    assert not target.exists()

    monkeypatch.setattr("sys.argv", [*argv, *excludes, *includes])
    cli.main()
    app = target / "app"
    copied = sorted(str(f.relative_to(app)) for f in app.rglob("*") if f.is_file())
    assert copied == [
        ".gitignore",
        path.join("data", "nested", "keep.txt"),
        "pyproject.toml",
        path.join("src", "main.py"),
        path.join("src", "settings.json"),
    ]
    assert [line[2:] for line in preview.splitlines() if line.startswith("  ")] == copied


def test_include_without_project_adds_only_matching_files(tmp_path):
    (tmp_path / "main.py").write_text("print('hello')")
    (tmp_path / "helper.py").write_text("shipped")
    (tmp_path / "notes.txt").write_text("not shipped")
    target = tmp_path / "dist"

    result = frigobar.create_frigobar(str(tmp_path / "main.py"), str(target), include=["*.py"])

    assert result.source_directory == str(tmp_path)
    assert sorted(f.name for f in (target / "app").iterdir()) == ["helper.py", "main.py"]


def test_include_can_restore_ignored_script_and_project_metadata(tmp_path, monkeypatch):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / ".gitignore").write_text("/src/\n/pyproject.toml\n/uv.lock\n")
    (source / "uv.lock").write_text("lock")
    monkeypatch.setattr(frigobar, "_get_git_non_ignored_files", lambda _: None)
    script = str(src / "main.py")
    target = str(tmp_path / "dist")
    include = ["/src/main.py", "/pyproject.toml", "/uv.lock"]
    with patch("frigobar.frigobar._lockfile_is_current", return_value=True) as check:
        result = frigobar.create_frigobar(script, target, include=include)

    check.assert_called_once_with(str(source))
    assert result.source_directory == str(source)
    assert (tmp_path / "dist" / "app" / "src" / "main.py").is_file()
    assert (tmp_path / "dist" / "app" / "pyproject.toml").is_file()
    assert (tmp_path / "dist" / "app" / "uv.lock").is_file()

    with pytest.raises(ValueError, match="--exclude would remove the main script"):
        frigobar.preview_frigobar(
            script, str(tmp_path / "other-dist"), include=include, exclude=["/src/"]
        )


@pytest.mark.parametrize("link_type", ["symlink", "junction"])
def test_include_skips_git_metadata_and_links_outside_root(tmp_path, link_type):
    source = tmp_path / "source"
    source.mkdir()
    script = source / "main.py"
    script.write_text("print('hello')")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("not shipped")
    outside = tmp_path / "outside"
    outside.mkdir()
    external_file = outside / "data.txt"
    external_file.write_text("not shipped")
    if link_type == "junction":
        winapi = pytest.importorskip("_winapi")
        winapi.CreateJunction(str(outside), str(source / "junction"))
    else:
        try:
            (source / "link.txt").symlink_to(external_file)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            pytest.skip("Creating symbolic links requires Developer Mode or elevated privileges")

    plan, _ = frigobar.preview_frigobar(str(script), str(tmp_path / "dist"), include=["*"])

    assert plan.files == ("main.py",)


@pytest.mark.parametrize("pattern, message", [("!data/", "negation"), ("", "nonempty line")])
def test_preview_rejects_invalid_include_patterns(tmp_path, pattern, message):
    script = tmp_path / "main.py"
    script.write_text("print('hello')")
    with pytest.raises(ValueError, match=rf"Invalid --include pattern .*{message}"):
        frigobar.preview_frigobar(str(script), str(tmp_path / "dist"), include=[pattern])


@pytest.mark.parametrize(
    "exclude, lock_checked",
    [("/pyproject.toml", False), ("/uv.lock", False), ("/.python-version", True)],
)
def test_excluding_project_metadata_warns_without_changing_root(tmp_path, exclude, lock_checked):
    source, src = _make_project(tmp_path, PYPROJECT)
    (source / "uv.lock").write_text("lock")
    (source / ".python-version").write_text("3.12")
    target = tmp_path / "dist"
    excluded = exclude.removeprefix("/")
    warning = rf"--exclude omitted {re.escape(excluded)}\."
    with patch("frigobar.frigobar._get_git_non_ignored_files", return_value=None):
        with pytest.warns(UserWarning, match=warning):
            plan, _ = frigobar.preview_frigobar(str(src / "main.py"), str(target), exclude=[exclude])
        with (
            patch("frigobar.frigobar._lockfile_is_current", return_value=True) as check,
            pytest.warns(UserWarning, match=warning),
        ):
            result = frigobar.create_frigobar(str(src / "main.py"), str(target), exclude=[exclude])

    if lock_checked:
        check.assert_called_once_with(str(source))
    else:
        check.assert_not_called()
    assert result.source_directory == plan.source_directory == str(source)
    assert excluded not in plan.files
    assert not (target / "app" / excluded).exists()
    assert (target / "app" / "src" / "main.py").is_file()


@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
@pytest.mark.parametrize("is_project", [False, True])
def test_cli_exclude_rejects_main_script(
    tmp_path, monkeypatch, capsys, no_network, dry_run, is_project
):
    target = tmp_path / "dist"
    if is_project:
        _, src = _make_project(tmp_path, PYPROJECT)
        pattern = "/src/"
    else:
        src = tmp_path
        (src / "main.py").write_text("print('hello')")
        pattern = "*.py"
    monkeypatch.setattr(
        "sys.argv", ["frigobar", str(src / "main.py"), str(target), "--exclude", pattern, *dry_run]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    assert "--exclude would remove the main script" in capsys.readouterr().err
    assert not target.exists()
    no_network.assert_not_called()


@pytest.mark.parametrize("pattern, message", [("!tests/", "negation"), ("", "nonempty line")])
def test_preview_rejects_invalid_exclude_patterns(tmp_path, pattern, message):
    source = _make_flat_project(tmp_path)
    with pytest.raises(ValueError, match=rf"Invalid --exclude pattern .*{message}"):
        frigobar.preview_frigobar(str(source / "script.py"), str(tmp_path / "dist"), exclude=[pattern])


@pytest.mark.parametrize(
    "args, version_message",
    [
        ([], "Would use the latest uv release (resolved when creating the distribution)."),
        (["--uv-version", "0.9.0"], "Would use uv 0.9.0 (from --uv-version)."),
    ],
)
def test_cli_dry_run_reports_the_uv_version_without_network(
    tmp_path, capsys, monkeypatch, no_network, args, version_message
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "main.py").write_text("print('hello')")
    with (
        patch("sys.argv", ["frigobar", "main.py", "--dry-run", *args]),
        patch("frigobar.frigobar._installed_uv_version", return_value=None),
        patch("frigobar.frigobar._latest_uv_version") as latest,
    ):
        cli.main()
    latest.assert_not_called()
    no_network.assert_not_called()
    assert not (tmp_path / "frigobar").exists()
    out = capsys.readouterr().out
    assert version_message in out
    assert "The uv release, checksum and lockfile are not verified in a dry run." in out


def test_cli_dry_run_rejects_a_nonempty_target_without_changing_it(tmp_path, capsys):
    script = tmp_path / "main.py"
    script.write_text("print('hello')")
    target = tmp_path / "dist"
    target.mkdir()
    existing = target / "existing.txt"
    existing.write_text("keep me")
    with (
        patch("sys.argv", ["frigobar", str(script), str(target), "--dry-run"]),
        pytest.raises(SystemExit) as exc,
    ):
        cli.main()
    assert exc.value.code == 1
    assert "Target directory must be empty" in capsys.readouterr().err
    assert list(target.iterdir()) == [existing]
    assert existing.read_text() == "keep me"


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

    assert '"%~dp0runtime\\uv.exe" run --python 3.12 "main.py"' in _read_bat(target)
    assert "It runs 'uv run --python 3.12 \"main.py\"'" in capsys.readouterr().out


def test_create_frigobar_uses_local_uv_runtime_by_default(tmp_path):
    script = tmp_path / "main.py"
    script.write_text("print('hello')")
    target = tmp_path / "app distribution"

    frigobar.create_frigobar(script_path=str(script), target_directory=str(target))

    setup = _read_bat(target).split('if not exist "runtime\\uv.exe"', 1)[0].splitlines()
    assert setup[1] == "setlocal"
    assert 'set "UV_CACHE_DIR=%~dp0runtime\\cache"' in setup
    assert 'set "UV_PYTHON_INSTALL_DIR=%~dp0runtime\\python"' in setup
    assert 'set "UV_MANAGED_PYTHON=1"' in setup
    assert not (target / "runtime").exists()


def test_create_frigobar_sets_env_vars_before_uv_bootstrap():
    env_vars = {
        "MY_VAR": "hello world",
        "PATH_VAR": "C:\\some\\path",
        "SPECIAL": "a%b|c&d^e<f>g(h)",
    }
    frigobar.create_frigobar(
        script_path=script_path, target_directory=target_dir, env_vars=env_vars
    )

    content = _read_bat(target_dir, "script.bat")
    assert 'set "MY_VAR=hello world"' in content
    assert 'set "PATH_VAR=C:\\some\\path"' in content
    assert 'set "SPECIAL=a%%b|c&d^e<f>g(h)"' in content
    assert content.index('set "MY_VAR=') < content.index('if not exist "runtime\\uv.exe"')
    assert content.index('set "MY_VAR=') < content.index('"%~dp0runtime\\uv.exe" run')


@pytest.mark.parametrize(
    "env_vars, error",
    [
        ({"A & calc": "x"}, "Invalid environment variable name"),
        ({"1VAR": "x"}, "Invalid environment variable name"),
        ({"VAR": 'x" & calc & "'}, "cannot contain double quotes"),
        ({"VAR": "x\r\ncalc"}, "cannot contain double quotes or line breaks"),
    ],
)
def test_create_frigobar_rejects_unsafe_env_vars(env_vars, error):
    with pytest.raises(Exception, match=error):
        frigobar.create_frigobar(
            script_path=script_path, target_directory=target_dir, env_vars=env_vars
        )

    assert not path.exists(target_dir)


def test_cli_env_var(tmp_path):
    source_dir = tmp_path / "project"
    source_dir.mkdir()
    (source_dir / "main.py").write_text("print('hello')")
    target = tmp_path / "dist"

    argv = ["frigobar", str(source_dir / "main.py"), str(target)]
    argv += ["-e", "MY_VAR=a=b", "--env-var", "EMPTY=", "-e", r"UV_CACHE_DIR=C:\Shared UV Cache"]
    with patch("sys.argv", argv):
        cli.main()

    content = _read_bat(target)
    assert 'set "MY_VAR=a=b"' in content
    assert 'set "EMPTY="' in content
    assert (
        content.index('set "UV_CACHE_DIR=%~dp0runtime\\cache"')
        < content.index(r'set "UV_CACHE_DIR=C:\Shared UV Cache"')
        < content.index('if not exist "runtime\\uv.exe"')
    )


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
