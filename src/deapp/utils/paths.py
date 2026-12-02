"""Resolve application files separately from bundled runtime resources."""

from pathlib import Path
import sys


def get_application_root() -> Path:
    """Return the movable directory that holds this app's external files.

    In a PyInstaller build, configuration and writable runtime data live beside
    the executable. In a source checkout, they live at the project root.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def get_resource_path(relative_path: str | Path) -> Path:
    """Resolve a read-only resource from the bundle or source tree.

    PyInstaller stores bundled resources under ``sys._MEIPASS``; user-editable
    configuration and runtime data must instead use ``get_application_root``.
    """
    resource = Path(relative_path)
    if resource.is_absolute() or ".." in resource.parts:
        raise ValueError("Resource paths must be relative and stay in the bundle.")

    if getattr(sys, "frozen", False):
        bundle_root = Path(getattr(sys, "_MEIPASS", get_application_root()))
        return bundle_root / resource

    return get_application_root() / "src" / resource
