"""Standalone tests for workbook transaction and pending-upload recovery."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
from typing import Callable
from unittest import TestCase
from unittest.mock import patch

from deapp.application.exceptions import (
    DropboxConflictError,
    DropboxUploadOutcomeUnknown,
    ExcelWriteError,
    WorkflowError,
)
from deapp.application.workflow import (
    PendingUploadDiscarded,
    WorkflowDependencies,
    reconcile_pending_upload,
    run_workflow,
)
from deapp.services.dropbox.client import dropbox_content_hash
from deapp.services.dropbox.models import (
    DropboxSnapshot,
    DropboxUploadReceipt,
)
from deapp.services.excel.reference_data import ReferenceData
from deapp.state.state_manager import (
    ExecutionState,
    PendingUpload,
    read_execution_state,
    write_execution_state,
)
from deapp.utils.dates import CutoffInterval
import deapp.application.workflow as workflow_module


UTC = timezone.utc
BASE_BYTES = b"original workbook"
CANDIDATE_BYTES = b"validated updated workbook"
OTHER_BYTES = b"workbook changed by someone else"
START = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
END = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)


class FakeDropbox:
    def __init__(
        self,
        content: bytes = BASE_BYTES,
        revision: str = "rev-base",
        upload_error: Exception | None = None,
    ) -> None:
        self.content = content
        self.revision = revision
        self.upload_error = upload_error
        self.upload_calls = 0
        self.before_upload: Callable[[], None] | None = None

    def download_workbook(self, destination: Path) -> DropboxSnapshot:
        destination.write_bytes(self.content)
        return DropboxSnapshot(
            revision=self.revision,
            content_hash=dropbox_content_hash(self.content),
        )

    def upload_workbook(
        self,
        local_workbook: Path,
        snapshot: DropboxSnapshot,
        *,
        expected_content_hash: str,
        operation_id: str | None = None,
    ) -> DropboxUploadReceipt:
        self.upload_calls += 1

        if self.before_upload is not None:
            self.before_upload()

        if self.upload_error is not None:
            raise self.upload_error

        candidate = local_workbook.read_bytes()
        actual_hash = dropbox_content_hash(candidate)
        if actual_hash != expected_content_hash:
            raise AssertionError("Workflow passed the wrong candidate hash.")

        self.content = candidate
        self.revision = "rev-candidate"
        return DropboxUploadReceipt(
            revision=self.revision,
            content_hash=actual_hash,
        )


class WorkflowTransactionTests(TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_file = Path(self.temp_dir.name) / "state.json"
        self.initial_state = ExecutionState(START, None)
        write_execution_state(self.state_file, self.initial_state)

    def dependencies(
        self,
        dropbox: FakeDropbox,
        initial_state: ExecutionState | None = None,
    ) -> WorkflowDependencies:
        return WorkflowDependencies(
            mail=object(),  # _fetch_and_convert is replaced in these tests.
            account_id="test-account",
            dropbox=dropbox,
            state_file=self.state_file,
            initial_state=initial_state or self.initial_state,
        )

    def run_with_fakes(
        self,
        dropbox: FakeDropbox,
        *,
        validation_side_effect: list[object] | None = None,
        update_side_effect: Callable[[Path, object], None] | Exception | None = None,
    ):
        if update_side_effect is None:
            def write_candidate(path: Path, _records: object) -> None:
                path.write_bytes(CANDIDATE_BYTES)

            update_effect = write_candidate
        else:
            update_effect = update_side_effect

        with (
            patch.object(
                workflow_module,
                "_fetch_and_convert",
                return_value=({"packaging": [object()]}, 3),
            ),
            patch.object(
                workflow_module,
                "load_reference_data",
                return_value=ReferenceData([], {}, {}, {}),
            ),
            patch.object(
                workflow_module,
                "validate_workbook",
                side_effect=validation_side_effect,
            ) as validate,
            patch.object(
                workflow_module,
                "update_workbook",
                side_effect=update_effect,
            ),
        ):
            result = run_workflow(
                CutoffInterval(START, END, True),
                self.dependencies(dropbox),
            )
        return result

    def test_success_uploads_then_advances_checkpoint(self) -> None:
        dropbox = FakeDropbox()

        def check_journal_exists_before_upload() -> None:
            state = read_execution_state(self.state_file)
            self.assertEqual(state.last_successful_cutoff_utc, START)
            self.assertIsNotNone(state.pending_upload)

        dropbox.before_upload = check_journal_exists_before_upload
        result = self.run_with_fakes(dropbox)

        saved = read_execution_state(self.state_file)
        self.assertEqual(result.end_cutoff_utc, END)
        self.assertEqual(dropbox.upload_calls, 1)
        self.assertEqual(saved.last_successful_cutoff_utc, END)
        self.assertIsNone(saved.pending_upload)

    def test_validation_failure_does_not_upload_or_advance_state(self) -> None:
        dropbox = FakeDropbox()

        with self.assertRaises(WorkflowError):
            self.run_with_fakes(
                dropbox,
                validation_side_effect=[
                    None,
                    WorkflowError("updated workbook is invalid"),
                ],
            )

        saved = read_execution_state(self.state_file)
        self.assertEqual(dropbox.upload_calls, 0)
        self.assertEqual(saved.last_successful_cutoff_utc, START)
        self.assertIsNone(saved.pending_upload)

    def test_reference_table_failure_stops_before_mail_or_upload(self) -> None:
        dropbox = FakeDropbox()

        with (
            patch.object(
                workflow_module,
                "load_reference_data",
                side_effect=ExcelWriteError("invalid reference table"),
            ),
            patch.object(workflow_module, "_fetch_and_convert") as fetch,
            patch.object(workflow_module, "validate_workbook"),
            patch.object(workflow_module, "update_workbook") as update,
        ):
            with self.assertRaises(ExcelWriteError):
                run_workflow(
                    CutoffInterval(START, END, True),
                    self.dependencies(dropbox),
                )

        saved = read_execution_state(self.state_file)
        fetch.assert_not_called()
        update.assert_not_called()
        self.assertEqual(dropbox.upload_calls, 0)
        self.assertEqual(saved.last_successful_cutoff_utc, START)
        self.assertIsNone(saved.pending_upload)

    def test_uncertain_upload_keeps_pending_and_old_checkpoint(self) -> None:
        dropbox = FakeDropbox(
            upload_error=DropboxUploadOutcomeUnknown("response was lost"),
        )

        with self.assertRaises(DropboxUploadOutcomeUnknown):
            self.run_with_fakes(dropbox)

        saved = read_execution_state(self.state_file)
        self.assertEqual(dropbox.upload_calls, 1)
        self.assertEqual(saved.last_successful_cutoff_utc, START)
        self.assertIsNotNone(saved.pending_upload)

    def test_definite_revision_conflict_clears_pending_without_advancing(self) -> None:
        dropbox = FakeDropbox(
            upload_error=DropboxConflictError("remote revision changed"),
        )

        with self.assertRaises(DropboxConflictError):
            self.run_with_fakes(dropbox)

        saved = read_execution_state(self.state_file)
        self.assertEqual(saved.last_successful_cutoff_utc, START)
        self.assertIsNone(saved.pending_upload)


class PendingRecoveryTests(TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state_file = Path(self.temp_dir.name) / "state.json"
        self.checkpoint = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)
        self.pending = PendingUpload(
            run_id="pending-run",
            start_cutoff_utc=START,
            end_cutoff_utc=END,
            advances_checkpoint=True,
            base_revision="rev-base",
            base_content_hash=dropbox_content_hash(BASE_BYTES),
            candidate_content_hash=dropbox_content_hash(CANDIDATE_BYTES),
            messages_processed=3,
            records_prepared=8,
        )
        self.state = ExecutionState(self.checkpoint, self.pending)
        write_execution_state(self.state_file, self.state)

    def test_candidate_match_commits_pending_checkpoint(self) -> None:
        dropbox = FakeDropbox(CANDIDATE_BYTES, "rev-candidate")

        result = reconcile_pending_upload(
            self.state,
            dropbox,
            self.state_file,
        )

        saved = read_execution_state(self.state_file)
        self.assertTrue(result.recovered)
        self.assertEqual(saved.last_successful_cutoff_utc, END)
        self.assertIsNone(saved.pending_upload)

    def test_base_match_clears_journal_but_preserves_checkpoint_for_retry(self) -> None:
        dropbox = FakeDropbox(BASE_BYTES, "rev-base")

        result = reconcile_pending_upload(
            self.state,
            dropbox,
            self.state_file,
        )

        saved = read_execution_state(self.state_file)
        self.assertIsInstance(result, ExecutionState)
        self.assertEqual(saved.last_successful_cutoff_utc, self.checkpoint)
        self.assertIsNone(saved.pending_upload)

    def test_neither_match_discards_pending_and_advances_checkpoint(self) -> None:
        dropbox = FakeDropbox(OTHER_BYTES, "rev-other")

        result = reconcile_pending_upload(
            self.state,
            dropbox,
            self.state_file,
        )

        saved = read_execution_state(self.state_file)
        self.assertIsInstance(result, PendingUploadDiscarded)
        self.assertEqual(saved.last_successful_cutoff_utc, END)
        self.assertIsNone(saved.pending_upload)
        self.assertEqual(dropbox.upload_calls, 0)


if __name__ == "__main__":
    import unittest

    unittest.main()
