"""Download and revision-guarded upload for the configured Dropbox workbook."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import logging
from pathlib import Path
import os
import tempfile
from uuid import uuid4

import keyring
import requests
from dropbox import Dropbox
from dropbox.exceptions import ApiError, DropboxException, HttpError
from dropbox.files import WriteMode
from keyring.errors import KeyringError

from deapp.application.exceptions import (
    ConfigurationError,
    DropboxConflictError,
    DropboxError,
    DropboxRateLimitError,
    DropboxUploadOutcomeUnknown,
)
from deapp.config.environment import load_secrets
from deapp.config.settings import Settings
from deapp.logging.logger import get_http_status_code, log_function_call
from deapp.services.dropbox.models import DropboxSnapshot, DropboxUploadReceipt
from deapp.services.dropbox.transport_logging import (
    correlate_dropbox_operation,
    create_logged_dropbox_session,
)


DROPBOX_SCOPES = ["files.content.read", "files.content.write", "files.metadata.read"]
KEYRING_SERVICE = "DEApp"
KEYRING_USERNAME = "dropbox_refresh_token"
MAX_SINGLE_UPLOAD_BYTES = 150 * 1024 * 1024
DROPBOX_HASH_BLOCK_SIZE = 4 * 1024 * 1024
logger = logging.getLogger(__name__)


class DropboxClient:
    """Transfer one explicitly configured workbook to and from Dropbox.

    The caller must validate the closed local workbook before calling
    ``upload_workbook``. Uploads use the revision captured by
    ``download_workbook`` so a newer remote revision is never silently lost.
    """

    def __init__(
        self,
        *,
        app_key: str,
        refresh_token: str,
        remote_path: str,
    ) -> None:
        app_key = app_key.strip()
        refresh_token = refresh_token.strip()
        remote_path = remote_path.strip()
        if not remote_path.startswith("/") or remote_path.endswith("/"):
            raise ConfigurationError(
                "Dropbox workbook path must be an absolute Dropbox file path."
            )
        if not app_key:
            raise ConfigurationError("Missing required setting: DROPBOX_APP_KEY")
        if not refresh_token:
            raise ConfigurationError("Dropbox authorization is not configured.")

        self._remote_path = remote_path
        session = create_logged_dropbox_session()
        self._client = Dropbox(
            app_key=app_key,
            oauth2_refresh_token=refresh_token,
            scope=DROPBOX_SCOPES,
            timeout=60,
            # Never let the SDK replay an upload after a possibly lost
            # response; the durable journal resolves that outcome next run.
            max_retries_on_error=0,
            max_retries_on_rate_limit=3,
            user_agent="DEApp/0.1.0",
            session=session,
        )

    @contextmanager
    def _isolated_transfer_client(
        self,
        transfer: str,
        operation_id: str,
    ) -> Iterator[Dropbox]:
        """Yield a fresh-session SDK client for one file transfer.

        Workbook processing can leave a Dropbox connection pool idle. Each
        download and upload gets a new pool so it cannot reuse a socket from a
        previous operation. Cloning preserves the SDK's TLS verification,
        authentication, and retry configuration.
        """
        session: requests.Session | None = None
        transfer_client: Dropbox
        try:
            session = create_logged_dropbox_session()
            transfer_client = self._client.clone(
                session=session,
                max_retries_on_error=0,
                max_retries_on_rate_limit=3,
            )
        except Exception as error:
            if session is not None:
                try:
                    session.close()
                except Exception as close_error:
                    logger.warning(
                        "Could not close an unused Dropbox transfer session: "
                        "transfer=%s operation_id=%s error_type=%s.",
                        transfer,
                        operation_id,
                        type(close_error).__name__,
                    )
            logger.error(
                "Could not create an isolated Dropbox transfer client: "
                "transfer=%s operation_id=%s error_type=%s.",
                transfer,
                operation_id,
                type(error).__name__,
            )
            raise DropboxError(
                f"Could not initialize an isolated Dropbox {transfer} connection."
            ) from error

        logger.info(
            "Created isolated Dropbox transfer client: transfer=%s "
            "operation_id=%s connection_pool=fresh.",
            transfer,
            operation_id,
        )
        try:
            yield transfer_client
        finally:
            logger.info(
                "Closing isolated Dropbox transfer client: transfer=%s "
                "operation_id=%s.",
                transfer,
                operation_id,
            )
            try:
                transfer_client.close()
            except Exception as error:
                # A close error must not mask the transfer's actual result.
                logger.warning(
                    "Could not close isolated Dropbox transfer client: "
                    "transfer=%s operation_id=%s error_type=%s.",
                    transfer,
                    operation_id,
                    type(error).__name__,
                )
            else:
                logger.info(
                    "Isolated Dropbox transfer client closed: transfer=%s "
                    "operation_id=%s.",
                    transfer,
                    operation_id,
                )

    @classmethod
    @log_function_call
    def from_settings(
        cls,
        settings: Settings,
        *,
        test_mode: bool = False,
    ) -> DropboxClient:
        """Create a client using the selected configured path and local secrets.

        Test mode requires its own Dropbox path and never falls back to the
        production workbook path.
        """
        remote_path = (
            settings.dropbox_test_workbook_path
            if test_mode
            else settings.dropbox_workbook_path
        )
        setting_name = (
            "dropbox.test_workbook_path"
            if test_mode
            else "dropbox.workbook_path"
        )
        if remote_path is None:
            raise ConfigurationError(f"Missing required setting: {setting_name}")

        app_key = load_secrets(("DROPBOX_APP_KEY",))["DROPBOX_APP_KEY"]
        try:
            refresh_token = keyring.get_password(
                KEYRING_SERVICE,
                KEYRING_USERNAME,
            )
        except KeyringError as error:
            raise ConfigurationError(
                "Could not read Dropbox authorization from Windows Credential Manager."
            ) from error

        if not refresh_token:
            raise ConfigurationError(
                "Dropbox authorization is missing; run scripts/authorize_dropbox.py."
            )

        return cls(
            app_key=app_key,
            refresh_token=refresh_token,
            remote_path=remote_path,
        )

    @log_function_call
    def download_workbook(self, destination: Path) -> DropboxSnapshot:
        """Download with a fresh connection, validate, then install locally."""
        destination = Path(destination)
        operation_id = uuid4().hex
        staging_path: Path | None = None

        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=destination.parent,
                prefix=".deapp-",
                suffix=".download",
                delete=False,
            ) as temporary_file:
                staging_path = Path(temporary_file.name)

            logger.info(
                "Starting Dropbox workbook download: operation_id=%s path=%s.",
                operation_id,
                self._remote_path,
            )
            with self._isolated_transfer_client(
                "download",
                operation_id,
            ) as download_client:
                with correlate_dropbox_operation(operation_id):
                    metadata = download_client.files_download_to_file(
                        str(staging_path),
                        self._remote_path,
                    )
            # here we check if what was have in our local copy is the same size as what is on dropbox.
            if staging_path.stat().st_size != metadata.size:
                raise DropboxError(
                    "The downloaded Dropbox workbook has an unexpected size."
                )
            if not metadata.rev:
                raise DropboxError(
                    "Dropbox did not return a revision for the downloaded workbook."
                )

            local_hash = dropbox_content_hash(staging_path.read_bytes())
            remote_hash = getattr(metadata, "content_hash", None)
            # now we check if the contents of both remote and local copy are actually the same
            if remote_hash and remote_hash != local_hash:
                raise DropboxError(
                    "The downloaded workbook does not match Dropbox's content hash."
                )

            # atomically replace the destiantion path with the staged file,
            # replace the file but return the revision and content identities.
            os.replace(staging_path, destination)
            logger.info(
                "Dropbox workbook download complete: operation_id=%s "
                "path=%s revision=%s size_bytes=%d content_hash=%s.",
                operation_id,
                self._remote_path,
                metadata.rev,
                metadata.size,
                local_hash,
            )
            return DropboxSnapshot(
                revision=metadata.rev,
                content_hash=local_hash,
            )
        except DropboxError as error:
            logger.error(
                "Dropbox workbook download did not complete: "
                "operation_id=%s path=%s error_type=%s.",
                operation_id,
                self._remote_path,
                type(error).__name__,
            )
            raise
        except ApiError as error:
            logger.error(
                "Dropbox workbook download returned an endpoint API error: "
                "operation_id=%s path=%s http_status=%s request_id=%s.",
                operation_id,
                self._remote_path,
                get_http_status_code(error) or "unavailable",
                error.request_id,
            )
            logger.error(
                "Dropbox workbook download API request failed: "
                "operation_id=%s path=%s "
                "error_type=%s http_status=%s request_id=%s.",
                operation_id,
                self._remote_path,
                type(error).__name__,
                get_http_status_code(error) or "unavailable",
                error.request_id,
            )
            raise DropboxError("Dropbox workbook download failed.") from error
        except HttpError as error:
            logger.error(
                "Dropbox workbook download returned an HTTP error: "
                "operation_id=%s path=%s http_status=%s request_id=%s.",
                operation_id,
                self._remote_path,
                get_http_status_code(error) or "unavailable",
                error.request_id,
            )
            raise DropboxError(
                "Dropbox workbook download returned an HTTP error."
            ) from error
        except requests.RequestException as error:
            logger.error(
                "Dropbox workbook download transport failed without a "
                "usable response: operation_id=%s path=%s error_type=%s.",
                operation_id,
                self._remote_path,
                type(error).__name__,
            )
            raise DropboxError(
                "Dropbox workbook download failed because of a network error."
            ) from error
        except DropboxException as error:
            logger.error(
                "Dropbox workbook download failed in the SDK: "
                "operation_id=%s path=%s error_type=%s.",
                operation_id,
                self._remote_path,
                type(error).__name__,
            )
            raise DropboxError(
                "Dropbox workbook download failed due to an API or network error."
            ) from error
        except OSError as error:
            logger.error(
                "Could not stage or install the downloaded workbook locally: "
                "operation_id=%s path=%s error_type=%s.",
                operation_id,
                self._remote_path,
                type(error).__name__,
            )
            raise DropboxError(
                "Could not save the downloaded workbook locally."
            ) from error
        finally:
            if staging_path is not None:
                try:
                    staging_path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(
                        "Could not remove a Dropbox download staging file: "
                        "operation_id=%s error_type=%s.",
                        operation_id,
                        type(error).__name__,
                    )

    @log_function_call
    def upload_workbook(
        self,
        source: Path,
        snapshot: DropboxSnapshot,
        *,
        expected_content_hash: str | None = None,
        operation_id: str | None = None,
    ) -> DropboxUploadReceipt:
        """Conditionally replace the remote workbook after caller validation."""
        source = Path(source)
        operation_id = operation_id or uuid4().hex

        try:
            content = source.read_bytes()
        except OSError as error:
            logger.error(
                "Could not read validated local workbook for upload: "
                "error_type=%s.",
                type(error).__name__,
            )
            raise DropboxError("Could not read the local workbook.") from error

        if len(content) > MAX_SINGLE_UPLOAD_BYTES:
            logger.error(
                "Dropbox workbook exceeds the single-upload size limit: "
                "size_bytes=%d maximum_bytes=%d.",
                len(content),
                MAX_SINGLE_UPLOAD_BYTES,
            )
            raise DropboxError(
                "The workbook exceeds Dropbox's single-upload limit; "
                "an upload-session implementation is required."
            )

        candidate_hash = dropbox_content_hash(content)
        if (
            expected_content_hash is not None
            and candidate_hash != expected_content_hash
        ):
            logger.error(
                "Local workbook failed its pre-upload content-hash check: "
                "expected_hash=%s actual_hash=%s.",
                expected_content_hash,
                candidate_hash,
            )
            raise DropboxError(
                "The local workbook changed after it was validated."
            )

        try:
            logger.info(
                "Starting conditional Dropbox workbook upload: "
                "operation_id=%s path=%s expected_revision=%s size_bytes=%d "
                "candidate_content_hash=%s.",
                operation_id,
                self._remote_path,
                snapshot.revision,
                len(content),
                candidate_hash,
            )
            with self._isolated_transfer_client(
                "upload",
                operation_id,
            ) as upload_client:
                with correlate_dropbox_operation(operation_id):
                    metadata = upload_client.files_upload(
                        content,
                        self._remote_path,
                        mode=WriteMode.update(snapshot.revision),
                        autorename=False,
                        strict_conflict=True,
                    )
        except ApiError as error:
            logger.error(
                "Dropbox workbook upload returned an endpoint API error: "
                "operation_id=%s path=%s http_status=%s api_error=%s "
                "request_id=%s.",
                operation_id,
                self._remote_path,
                get_http_status_code(error) or "unavailable",
                _upload_api_error_tag(error),
                error.request_id,
            )
            if _is_revision_conflict(error):
                logger.warning(
                    "Dropbox rejected workbook upload because the remote "
                    "revision changed: operation_id=%s path=%s expected_revision=%s "
                    "http_status=%s request_id=%s. The workbook may have been "
                    "opened or edited during processing; 409 does not confirm "
                    "that it was open at upload time.",
                    operation_id,
                    self._remote_path,
                    snapshot.revision,
                    get_http_status_code(error) or "unavailable",
                    error.request_id,
                )
                raise DropboxConflictError(
                    "The Dropbox workbook changed after download; "
                    "the local copy was not uploaded."
                ) from error
            logger.error(
                "Dropbox workbook upload API request failed: operation_id=%s path=%s "
                "expected_revision=%s error_type=%s http_status=%s "
                "request_id=%s.",
                operation_id,
                self._remote_path,
                snapshot.revision,
                type(error).__name__,
                get_http_status_code(error) or "unavailable",
                error.request_id,
            )
            raise DropboxError("Dropbox workbook upload failed.") from error
        except HttpError as error:
            status_code = get_http_status_code(error)
            logger.error(
                "Dropbox workbook upload returned an HTTP error: "
                "operation_id=%s path=%s "
                "http_status=%s request_id=%s.",
                operation_id,
                self._remote_path,
                status_code or "unavailable",
                error.request_id,
            )
            if status_code == 429:
                logger.warning(
                    "Dropbox rate limited workbook upload after SDK retries: "
                    "operation_id=%s path=%s http_status=429 request_id=%s. "
                    "The workbook may be open or another write may be in "
                    "progress; HTTP 429 does not confirm workbook-open status.",
                    operation_id,
                    self._remote_path,
                    error.request_id,
                )
                raise DropboxRateLimitError(
                    http_status_code=429,
                    request_id=error.request_id,
                ) from error
            if status_code is not None and status_code >= 500:
                raise DropboxUploadOutcomeUnknown(
                    "Dropbox returned a server error during upload; the "
                    "remote workbook may have been updated. DEApp will "
                    "reconcile before retrying."
                ) from error
            raise DropboxError(
                "Dropbox rejected the workbook upload with an HTTP error."
            ) from error
        except (DropboxException, requests.RequestException) as error:
            logger.error(
                "Dropbox workbook upload outcome is uncertain: operation_id=%s "
                "path=%s "
                "expected_revision=%s error_type=%s.",
                operation_id,
                self._remote_path,
                snapshot.revision,
                type(error).__name__,
            )
            raise DropboxUploadOutcomeUnknown(
                "Dropbox did not return a definite upload result. The remote "
                "workbook may have been updated; DEApp will reconcile it "
                "before retrying."
            ) from error

        if not metadata.rev:
            logger.error(
                "Dropbox upload response omitted its revision: "
                "operation_id=%s path=%s.",
                operation_id,
                self._remote_path,
            )
            raise DropboxUploadOutcomeUnknown(
                "Dropbox may have accepted the workbook but returned no "
                "revision; DEApp will reconcile before retrying."
            )
        returned_hash = getattr(metadata, "content_hash", None)
        if not isinstance(returned_hash, str) or not returned_hash:
            logger.error(
                "Dropbox upload response omitted its content hash: "
                "operation_id=%s path=%s "
                "revision=%s.",
                operation_id,
                self._remote_path,
                metadata.rev,
            )
            raise DropboxUploadOutcomeUnknown(
                "Dropbox returned no content hash for the uploaded workbook; "
                "DEApp will reconcile before retrying."
            )
        if returned_hash != candidate_hash:
            logger.error(
                "Dropbox upload response content hash differs from the local "
                "candidate: operation_id=%s path=%s revision=%s "
                "expected_hash=%s returned_hash=%s.",
                operation_id,
                self._remote_path,
                metadata.rev,
                candidate_hash,
                returned_hash,
            )
            raise DropboxUploadOutcomeUnknown(
                "Dropbox returned a content hash different from the uploaded "
                "workbook; DEApp will reconcile before retrying."
            )
        logger.info(
            "Dropbox workbook upload confirmed: operation_id=%s path=%s revision=%s "
            "content_hash=%s.",
            operation_id,
            self._remote_path,
            metadata.rev,
            returned_hash,
        )
        return DropboxUploadReceipt(
            revision=metadata.rev,
            content_hash=returned_hash,
        )

    def close(self) -> None:
        """Release the Dropbox SDK's network session."""
        self._client.close()

    def __enter__(self) -> DropboxClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

def _is_revision_conflict(error: ApiError) -> bool:
    """Return whether an upload error reports a file-path conflict."""
    try:
        upload_error = error.error
        if not upload_error.is_path():
            return False
        write_error = upload_error.get_path().reason
        return write_error.is_conflict() and write_error.get_conflict().is_file()
    except AttributeError:
        return False


def _upload_api_error_tag(error: ApiError) -> str:
    """Return safe tagged-union details for a Dropbox upload API rejection."""
    try:
        upload_error = error.error
        upload_tag = upload_error._tag
        if upload_tag != "path":
            return str(upload_tag)
        write_error = upload_error.get_path().reason
        return f"{upload_tag}.{write_error._tag}"
    except AttributeError:
        return "unknown"


def dropbox_content_hash(content: bytes) -> str:
    """Calculate Dropbox's blockwise SHA-256 content hash for workbook bytes."""
    block_hashes = bytearray()
    for offset in range(0, len(content), DROPBOX_HASH_BLOCK_SIZE):
        block_hashes.extend(
            hashlib.sha256(
                content[offset : offset + DROPBOX_HASH_BLOCK_SIZE]
            ).digest()
        )
    return hashlib.sha256(block_hashes).hexdigest()
