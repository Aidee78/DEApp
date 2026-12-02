"""Load the project environment and remove migrated legacy entries."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv, unset_key

from deapp.utils.paths import get_application_root


def get_environment_file() -> Path:
    """Return the external .env at the source or shared package root."""
    if getattr(sys, "frozen", False):
        # The three onedir executables live in sibling folders under dist.
        return Path(sys.executable).resolve().parent.parent / ".env"

    return get_application_root() / ".env"


def load_environment() -> None:
    """Load project environment variables without replacing existing values."""
    load_dotenv(get_environment_file(), override=False)


def remove_secret(name: str) -> None:
    """Remove a migrated secret from .env and the current process environment."""
    unset_key(str(get_environment_file()), name)
    os.environ.pop(name, None)
