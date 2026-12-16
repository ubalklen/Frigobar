import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from frigobar import cli, frigobar

UV_VERSION = "0.11.28"
WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="prefetch runs uv.exe on Windows")
DOWNLOAD_TESTS = pytest.mark.skipif(
    os.environ.get("FRIGOBAR_TEST_PREFETCH") != "1", reason="downloads uv/Python"
)


def _make_app(tmp_path, kind):
    source = tmp_path / "source"
    source.mkdir()
    if kind != "standalone":
        # Inline scripts must work even when the copied project cannot be synced.
        project = (
            'dependencies = ["idna==3.10"]\n'
            if kind == "project"
            else 'dependencies = ["not-a-real-package-frigobar-test==1.0"]\n'
        )
        (source / "pyproject.toml").write_text(
            '[project]\nname = "test-app"\nversion = "1"\nrequires-python = "==3.13.*"\n' + project
        )
    header = ""
    if kind == "inline":
        header = '# /// script\n# requires-python = "==3.13.*"\n# dependencies = ["idna==3.10"]\n# ///\n'
    script = source / "my app.py"
    script.write_text(
        header
        + ("import idna\nassert idna.__version__ == '3.10'\n" if kind != "standalone" else "")
        + "import sys\nfrom pathlib import Path\n"
        + "Path('ran.txt').write_text(sys.base_prefix, encoding='utf-8')\n"
    )
    return script


@pytest.mark.parametrize(
    "kind, flags, command",
    [
        ("inline", [], 'sync --script "my app.py" --active'),
        ("project", [], "sync"),
        ("project", ["--exclude", "pyproject.toml"], "venv --no-project"),
        ("standalone", [], "venv --no-project"),
    ],
)
def test_prefetch_dry_run(tmp_path, monkeypatch, capsys, kind, flags, command):
    app = _make_app(tmp_path, kind)
    target = tmp_path / "dist"
    argv = ["frigobar", str(app), str(target), "--dry-run", "--prefetch", *flags]
    monkeypatch.setattr("sys.argv", [*argv, "--uv-version", UV_VERSION])
    download = Mock(side_effect=AssertionError("dry run must not use the network"))
    monkeypatch.setattr(frigobar, "urlopen", download)

    cli.main()

    output = capsys.readouterr().out
    assert f"Would run 'uv {command}" in output
    assert "runtime\\uv.exe" in output
    assert "runtime\\python" in output and "runtime\\cache" in output
    download.assert_not_called()
    assert not target.exists()


def test_download_uv_checks_sha256_before_extracting(tmp_path, monkeypatch):
    archive = io.BytesIO()
    with ZipFile(archive, "w") as release:
        release.writestr("uv.exe", b"pinned executable")
        release.writestr("uvx.exe", b"not needed")
    contents = archive.getvalue()
    monkeypatch.setattr(frigobar, "urlopen", lambda *args, **kwargs: io.BytesIO(contents))
    runtime = tmp_path / "runtime"

    with pytest.raises(ValueError, match="Checksum mismatch"):
        frigobar._download_uv(UV_VERSION, "0" * 64, str(runtime))
    assert not runtime.exists()

    frigobar._download_uv(UV_VERSION, hashlib.sha256(contents).hexdigest(), str(runtime))
    executable = runtime / "uv.exe"
    assert list(runtime.iterdir()) == [executable]
    assert executable.read_bytes() == b"pinned executable"


@WINDOWS_ONLY
def test_failed_prefetch_does_not_write_launcher_or_report_success(tmp_path, monkeypatch, capsys):
    app = _make_app(tmp_path, "project")
    target = tmp_path / "dist"
    monkeypatch.setattr(
        "sys.argv", ["frigobar", str(app), str(target), "--prefetch", "--uv-version", UV_VERSION]
    )
    monkeypatch.setattr(frigobar, "_fetch_uv_sha256", lambda *args, **kwargs: "a" * 64)
    monkeypatch.setattr(frigobar, "_download_uv", lambda *args: None)
    real_run = frigobar.run

    def fail_sync(args, **kwargs):
        if args[0] == str(target / "runtime" / "uv.exe"):
            assert args[1:] == ["sync"]
            raise subprocess.CalledProcessError(2, args)
        return real_run(args, **kwargs)

    monkeypatch.setattr(frigobar, "run", fail_sync)
    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    output = capsys.readouterr()
    assert "Prefetch failed while running uv sync" in output.err
    assert "Created" not in output.out
    assert not (target / "my app.bat").exists()


@WINDOWS_ONLY
@DOWNLOAD_TESTS
def test_normal_launcher_downloads_uv_into_runtime(tmp_path, monkeypatch):
    script = _make_app(tmp_path, "standalone")
    target = tmp_path / "normal distribution"
    monkeypatch.setenv("UV_NO_CONFIG", "1")
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    distribution = frigobar.create_frigobar(str(script), str(target), uv_version=UV_VERSION)
    assert distribution.uv_sha256 is not None
    assert not (target / "runtime").exists()

    _run_launcher_and_check_python(target, os.environ.copy())

    assert (target / "runtime" / "uv.exe").is_file()
    assert not (target / "runtime" / "uv.zip").exists()
    assert not (target / "uv.exe").exists()


@WINDOWS_ONLY
@DOWNLOAD_TESTS
@pytest.mark.parametrize("kind", ["standalone", "inline", "project"])
def test_prefetched_zip_runs_offline_after_extraction(monkeypatch, kind):
    # Keep the base path short enough for Windows' default path length limit.
    with TemporaryDirectory(prefix="fg-") as scratch:
        _assert_relocated_launcher_runs_offline(Path(scratch), monkeypatch, kind)


def _assert_relocated_launcher_runs_offline(directory, monkeypatch, kind):
    script = _make_app(directory, kind)
    target = directory / "original distribution"
    config = directory / "uv.toml"
    config.touch()
    monkeypatch.setenv("UV_CONFIG_FILE", str(config))
    monkeypatch.setenv("UV_DEFAULT_INDEX", "https://pypi.org/simple")
    monkeypatch.delenv("UV_OFFLINE", raising=False)
    monkeypatch.setattr(
        "sys.argv",
        ["frigobar", str(script), str(target), "--prefetch", "--uv-version", UV_VERSION],
    )

    cli.main()

    assert not (target / "app" / "ran.txt").exists()
    assert not (script.parent / "ran.txt").exists()
    assert (target / "runtime" / "uv.exe").is_file()
    assert not (target / "uv.exe").exists()
    assert any((target / "runtime" / "python").rglob("python.exe"))
    assert (target / "runtime" / "cache").is_dir()
    archive_path = shutil.make_archive(str(directory / "distribution"), "zip", target)
    extracted = directory / "different path with spaces"
    with ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert "runtime/uv.exe" in names and "uv.exe" not in names
        for name in names:
            assert ".venv" not in Path(name).parts
            assert not name.endswith("/pyvenv.cfg")
        archive.extractall(extracted)
    shutil.rmtree(target)

    launcher = extracted / "my app.bat"
    batch = launcher.read_text()
    assert "--prepare" not in batch and "UV_OFFLINE" not in batch
    _run_launcher_and_check_python(extracted, os.environ | {"UV_OFFLINE": "1"})
    if kind == "project":
        assert (extracted / "app" / ".venv" / "pyvenv.cfg").is_file()


def _run_launcher_and_check_python(distribution, env):
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(distribution / "my app.bat")],
        cwd=distribution,
        env=env,
        input="x\n",
        capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
        text=True,
        errors="replace",
        timeout=120,
    )
    marker = distribution / "app" / "ran.txt"
    assert result.returncode == 0 and marker.is_file(), result.stdout + result.stderr
    assert Path(marker.read_text(encoding="utf-8")).is_relative_to(
        distribution / "runtime" / "python"
    )
