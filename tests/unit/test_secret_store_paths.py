"""Tests for the external environment file path used by app bundles."""

import os
from pathlib import Path

import pytest

from deapp.config import secret_store


def test_environment_file_is_resolved_beside_application(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source runs read the external .env from the project root."""
    monkeypatch.setattr(secret_store, "get_application_root", lambda: tmp_path)
    setting_name = "DEAPP_PATH_TEST_SETTING"
    monkeypatch.delenv(setting_name, raising=False)
    (tmp_path / ".env").write_text(f"{setting_name}=portable\n", encoding="utf-8")

    secret_store.load_environment()

    assert os.environ[setting_name] == "portable"


@pytest.mark.parametrize(
    ("folder_name", "executable_name"),
    [
        ("DEApp", "DEApp.exe"),
        ("Authorize-Zoho", "Authorize-Zoho.exe"),
        ("Authorize-Dropbox", "Authorize-Dropbox.exe"),
    ],
)
def test_packaged_executables_share_environment_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder_name: str,
    executable_name: str,
) -> None:
    """Each one-folder executable resolves .env at their common package root."""
    executable_folder = tmp_path / folder_name
    executable_folder.mkdir()
    monkeypatch.setattr(secret_store.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        secret_store.sys,
        "executable",
        str(executable_folder / executable_name),
    )

    assert secret_store.get_environment_file() == tmp_path / ".env"


def test_packaged_executable_loads_shared_environment_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A packaged authorizer reads settings from the common distribution root."""
    executable_folder = tmp_path / "Authorize-Dropbox"
    executable_folder.mkdir()
    setting_name = "DEAPP_PACKAGED_PATH_TEST_SETTING"
    (tmp_path / ".env").write_text(
        f"{setting_name}=shared\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(secret_store.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        secret_store.sys,
        "executable",
        str(executable_folder / "Authorize-Dropbox.exe"),
    )
    monkeypatch.delenv(setting_name, raising=False)

    secret_store.load_environment()

    assert os.environ[setting_name] == "shared"


def test_remove_secret_edits_environment_file_beside_application(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Source-mode Zoho credential migration updates the project .env."""
    monkeypatch.setattr(secret_store, "get_application_root", lambda: tmp_path)
    setting_name = "DEAPP_PATH_TEST_SECRET"
    env_file = tmp_path / ".env"
    env_file.write_text(f"{setting_name}=legacy\n", encoding="utf-8")
    monkeypatch.setenv(setting_name, "legacy")

    secret_store.remove_secret(setting_name)

    assert setting_name not in env_file.read_text(encoding="utf-8")
    assert setting_name not in os.environ


def test_remove_secret_edits_shared_environment_file_in_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Packaged Zoho migration removes legacy values from the shared .env."""
    executable_folder = tmp_path / "Authorize-Zoho"
    executable_folder.mkdir()
    setting_name = "DEAPP_PACKAGED_PATH_TEST_SECRET"
    env_file = tmp_path / ".env"
    env_file.write_text(f"{setting_name}=legacy\n", encoding="utf-8")
    monkeypatch.setattr(secret_store.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        secret_store.sys,
        "executable",
        str(executable_folder / "Authorize-Zoho.exe"),
    )
    monkeypatch.setenv(setting_name, "legacy")

    secret_store.remove_secret(setting_name)

    assert setting_name not in env_file.read_text(encoding="utf-8")
    assert setting_name not in os.environ
