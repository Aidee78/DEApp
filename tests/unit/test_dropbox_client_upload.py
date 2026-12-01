"""Unit tests for isolated, revision-guarded Dropbox workbook uploads."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import requests
from dropbox.files import WriteMode

from deapp.application.exceptions import DropboxError, DropboxUploadOutcomeUnknown
from deapp.services.dropbox.client import DropboxClient, dropbox_content_hash
from deapp.services.dropbox.models import DropboxSnapshot


class DropboxClientUploadTests(TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.source = Path(self.temp_dir.name) / "workbook.xlsx"
        self.content = b"validated workbook bytes"
        self.source.write_bytes(self.content)
        self.content_hash = dropbox_content_hash(self.content)
        self.snapshot = DropboxSnapshot(
            revision="0123456789abcdef",
            content_hash="base-hash",
        )

    def make_client(self):
        session_factory = patch(
            "deapp.services.dropbox.client.create_logged_dropbox_session",
        )
        sessions = session_factory.start()
        self.addCleanup(session_factory.stop)
        created_sessions = [Mock(), Mock()]
        sessions.side_effect = created_sessions

        sdk_factory = patch("deapp.services.dropbox.client.Dropbox")
        sdk = sdk_factory.start()
        self.addCleanup(sdk_factory.stop)
        client = DropboxClient(
            app_key="test-app-key",
            refresh_token="test-refresh-token",
            remote_path="/test/workbook.xlsx",
        )
        return client, sdk.return_value, created_sessions

    def test_upload_uses_a_fresh_client_and_closes_it(self) -> None:
        client, original_client, created_sessions = self.make_client()
        upload_client = original_client.clone.return_value
        upload_session = created_sessions[1]
        upload_client.files_upload.return_value = SimpleNamespace(
            rev="abcdef0123456789",
            content_hash=self.content_hash,
        )

        receipt = client.upload_workbook(
            self.source,
            self.snapshot,
            expected_content_hash=self.content_hash,
            operation_id="test-operation",
        )

        original_client.clone.assert_called_once_with(
            session=upload_session,
            max_retries_on_error=0,
            max_retries_on_rate_limit=3,
        )
        upload_client.files_upload.assert_called_once_with(
            self.content,
            "/test/workbook.xlsx",
            mode=WriteMode.update("0123456789abcdef"),
            autorename=False,
            strict_conflict=True,
        )
        upload_client.close.assert_called_once_with()
        self.assertEqual(receipt.revision, "abcdef0123456789")
        self.assertEqual(receipt.content_hash, self.content_hash)

    def test_transport_error_keeps_unknown_outcome_and_closes_client(self) -> None:
        client, original_client, _ = self.make_client()
        upload_client = original_client.clone.return_value
        upload_client.files_upload.side_effect = requests.ConnectionError()

        with self.assertRaises(DropboxUploadOutcomeUnknown):
            client.upload_workbook(
                self.source,
                self.snapshot,
                expected_content_hash=self.content_hash,
                operation_id="test-operation",
            )

        upload_client.close.assert_called_once_with()

    def test_client_creation_failure_is_a_definite_preupload_error(self) -> None:
        client, original_client, created_sessions = self.make_client()
        original_client.clone.side_effect = ValueError("clone failed")
        upload_session = created_sessions[1]

        with self.assertRaises(DropboxError):
            client.upload_workbook(
                self.source,
                self.snapshot,
                expected_content_hash=self.content_hash,
                operation_id="test-operation",
            )

        upload_session.close.assert_called_once_with()
