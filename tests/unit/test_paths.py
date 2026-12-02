"""Tests for paths shared by source and PyInstaller executions."""

from pathlib import Path
import sys

import pytest

from deapp.utils.paths import get_application_root, get_resource_path


def test_source_application_root_is_project_root() -> None:
    """Source execution locates external files from the repository root."""
    assert get_application_root() == Path(__file__).resolve().parents[2]


def test_frozen_application_root_is_executable_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Packaged apps keep configuration and writable files beside the exe."""
    executable = tmp_path / "portable" / "DEApp.exe"
    executable.parent.mkdir()
    executable.touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(executable))

    assert get_application_root() == executable.parent


def test_source_resource_uses_project_src_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source assets resolve under src, independent of the current directory."""
    monkeypatch.setattr(
        "deapp.utils.paths.get_application_root",
        lambda: tmp_path,
    )

    assert get_resource_path("icons/logo.png") == tmp_path / "src/icons/logo.png"


def test_frozen_resource_uses_pyinstaller_bundle_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Bundled read-only assets resolve from PyInstaller's resource directory."""
    bundle_directory = tmp_path / "_internal"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_directory), raising=False)

    assert get_resource_path("icons/logo.png") == bundle_directory / "icons/logo.png"


@pytest.mark.parametrize("resource", ["../outside.txt", Path("C:/outside.txt")])
def test_resource_path_rejects_paths_outside_bundle(resource: str | Path) -> None:
    """Resource lookup cannot escape its configured source or bundle root."""
    with pytest.raises(ValueError, match="must be relative"):
        get_resource_path(resource)
