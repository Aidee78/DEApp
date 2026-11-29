"""Typed values exchanged by the Dropbox service."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DropboxSnapshot:
    """Remote revision and content fingerprint captured at download time."""

    revision: str
    content_hash: str = ""


@dataclass(frozen=True, slots=True)
class DropboxUploadReceipt:
    """Dropbox metadata confirming the uploaded revision and its contents."""

    revision: str
    content_hash: str
