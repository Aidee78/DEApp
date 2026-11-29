"""Coordinate the Zoho-to-Excel-to-Dropbox transaction and its recovery."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import tempfile
from uuid import uuid4

from deapp.application.exceptions import DropboxConflictError, WorkflowError
from deapp.models.extracted_data import ReportExtractedData
from deapp.parsers.report_parser import parse_production_activities
from deapp.services.dropbox.client import DropboxClient, dropbox_content_hash
from deapp.services.excel.converter import Converter
from deapp.services.excel.workbook import update_workbook, validate_workbook
from deapp.services.zoho.mail_client import ZohoMailClient
from deapp.services.zoho.models import ZohoMessage
from deapp.services.zoho.selection import get_daily_messages_by_subject
from deapp.state.state_manager import (
    BUSINESS_TIMEZONE,
    ExecutionState,
    PendingUpload,
    write_execution_state,
)
from deapp.utils.dates import CutoffInterval


logger = logging.getLogger(__name__)
UTC = timezone.utc


@dataclass(frozen=True, slots=True)
class RunResult:
    """Summary of one uploaded or recovered processing interval."""

    start_cutoff_utc: datetime
    end_cutoff_utc: datetime
    messages_processed: int
    records_prepared: int
    uploaded_revision: str
    recovered: bool = False

    @property
    def start_date(self) -> date:
        """Return the first WAT calendar date touched by this interval."""
        return self.start_cutoff_utc.astimezone(BUSINESS_TIMEZONE).date()

    @property
    def end_date(self) -> date:
        """Return the final included WAT calendar date touched by this interval."""
        return (self.end_cutoff_utc - timedelta(microseconds=1)).astimezone(
            BUSINESS_TIMEZONE
        ).date()


@dataclass(slots=True)
class WorkflowDependencies:
    """External services and durable state used by the workflow."""

    mail: ZohoMailClient
    account_id: str
    dropbox: DropboxClient
    state_file: Path
    initial_state: ExecutionState


def run_workflow(
    interval: CutoffInterval,
    dependencies: WorkflowDependencies,
) -> RunResult:
    """Process one half-open UTC interval and commit state only after upload.

    An existing pending upload is reconciled first. A matching remote content
    hash completes its checkpoint; an unchanged base revision safely retries
    the saved interval; any other remote state stops for manual reconciliation.
    """
    state = dependencies.initial_state
    active_interval = interval
    if state.pending_upload is not None:
        # there is no pending upload
        recovery = reconcile_pending_upload(
            state,
            dependencies.dropbox,
            dependencies.state_file,
        )
        if isinstance(recovery, RunResult):
            # the pending upload had been successful but was not confirmed on the first run. It is now confirmed.
            return recovery

        # the pending upload was not present remotely, so we
        # prepare to retry its interval
        # recovery holds an ExecutionState object. 
        state = recovery
        # we have changed the state object to that of the old run
        pending = dependencies.initial_state.pending_upload
        if pending is None:
            raise WorkflowError("Pending upload recovery state was lost.")
        # and we are changing the active_interval object to that of the old run that failed.
        active_interval = CutoffInterval(
            start_utc=pending.start_cutoff_utc,
            end_utc=pending.end_cutoff_utc,
            advances_checkpoint=pending.advances_checkpoint,
        )

    records_by_type, message_count = _fetch_and_convert(
        dependencies.mail,
        dependencies.account_id,
        active_interval.start_utc,
        active_interval.end_utc,
    )
    
    record_count = sum(len(records) for records in records_by_type.values())
    if record_count == 0:
        raise WorkflowError(
            "No Excel records were prepared; the workbook was not changed."
        )

    with tempfile.TemporaryDirectory(prefix="deapp-workbook-") as folder:
        local_workbook = Path(folder) / "workbook.xlsx"
        snapshot = dependencies.dropbox.download_workbook(local_workbook)
        validate_workbook(local_workbook)
        update_workbook(local_workbook, records_by_type)
        validate_workbook(local_workbook)

        candidate_hash = dropbox_content_hash(local_workbook.read_bytes())
        pending = PendingUpload(
            run_id=uuid4().hex,
            start_cutoff_utc=active_interval.start_utc,
            end_cutoff_utc=active_interval.end_utc,
            advances_checkpoint=active_interval.advances_checkpoint,
            base_revision=snapshot.revision,
            base_content_hash=snapshot.content_hash,
            candidate_content_hash=candidate_hash,
            messages_processed=message_count,
            records_prepared=record_count,
        )

        # The durable journal must exist before the remote request can begin.
        write_execution_state(
            dependencies.state_file,
            ExecutionState(state.last_successful_cutoff_utc, pending),
        )
        try:
            receipt = dependencies.dropbox.upload_workbook(
                local_workbook,
                snapshot,
                expected_content_hash=candidate_hash,
            )
        except DropboxConflictError:
            # Dropbox definitively rejected the stale-revision write.
            write_execution_state(
                dependencies.state_file,
                ExecutionState(state.last_successful_cutoff_utc, None),
            )
            raise

    committed_cutoff = (
        active_interval.end_utc
        if active_interval.advances_checkpoint
        else state.last_successful_cutoff_utc
    )
    write_execution_state(
        dependencies.state_file,
        ExecutionState(committed_cutoff, None),
    )
    logger.info(
        "Uploaded workbook revision %s after processing %d messages and %d records.",
        receipt.revision,
        message_count,
        record_count,
    )
    return RunResult(
        start_cutoff_utc=active_interval.start_utc,
        end_cutoff_utc=active_interval.end_utc,
        messages_processed=message_count,
        records_prepared=record_count,
        uploaded_revision=receipt.revision,
    )


def reconcile_pending_upload(
    state: ExecutionState,
    dropbox: DropboxClient,
    state_file: Path,
) -> ExecutionState | RunResult:
    """Resolve a journaled upload before DEApp retrieves more Zoho mail."""
    pending = state.pending_upload
    if pending is None:
        return state

    with tempfile.TemporaryDirectory(prefix="deapp-reconcile-") as folder:
        remote_copy = Path(folder) / "current.xlsx"
        current = dropbox.download_workbook(remote_copy)

    # current reflects the present state of the remote workbook.
    if current.content_hash == pending.candidate_content_hash:
        # we thought the upload failed but it was actually successful
        # so state file last successful cutoff now becomes the datetime of the end interval of the "pending"
        cutoff = (
            pending.end_cutoff_utc
            if pending.advances_checkpoint
            else state.last_successful_cutoff_utc
        )
        write_execution_state(
            state_file,
            ExecutionState(cutoff, None),
        )
        logger.info(
            "Reconciled pending Dropbox upload %s from remote content.",
            pending.run_id,
        )
        # since the upload was actually successful, then we return the RunResult
        return RunResult(
            start_cutoff_utc=pending.start_cutoff_utc,
            end_cutoff_utc=pending.end_cutoff_utc,
            messages_processed=pending.messages_processed,
            records_prepared=pending.records_prepared,
            uploaded_revision=current.revision,
            recovered=True,
        )

    if (
        current.revision == pending.base_revision
        and current.content_hash == pending.base_content_hash
    ):
        # if the remote workbook is the same as the pending upload initial state
        # this is for the case where the workbook was not changed after being downloaded.
        cleared = ExecutionState(state.last_successful_cutoff_utc, None)

        write_execution_state(state_file, cleared)
        logger.warning(
            "Pending Dropbox upload %s was not present remotely; retrying its interval.",
            pending.run_id,
        )
        return cleared

    raise WorkflowError(
        "DEApp found a pending Dropbox upload, but the remote workbook matches "
        "neither its saved base nor candidate. The workbook and processing "
        "cutoff were left untouched; inspect Dropbox before continuing."
    )


def _fetch_and_convert(
    mail_client: ZohoMailClient,
    account_id: str,
    start_utc: datetime,
    end_utc: datetime,
) -> tuple[dict[str, list[object]], int]:
    """Retrieve only messages inside the UTC interval and convert their data."""
    start_day = start_utc.astimezone(BUSINESS_TIMEZONE).date()
    final_included_utc = end_utc - timedelta(microseconds=1)
    end_day = final_included_utc.astimezone(BUSINESS_TIMEZONE).date()

    parsed_reports: dict[str, list[ReportExtractedData]] = {
        "ipqc report": [],
        "packaging report": [],
        "processing report": [],
        "store packaging report": [],
    }
    messages_in_interval: list[tuple[str, ZohoMessage]] = []

    processing_day = start_day
    while processing_day <= end_day:
        # get the messages day by day.
        grouped = get_daily_messages_by_subject(
            mail_client=mail_client,
            account_id=account_id,
            processing_date=processing_day,
        )
        for type_name, messages in grouped.items():
            for message in messages:
                if message.received_at is None:
                    raise WorkflowError(
                        "A selected Zoho message has no received timestamp."
                    )
                received_at = message.received_at.astimezone(UTC)
                if start_utc <= received_at < end_utc:
                    # to select the mails that are within the time
                    messages_in_interval.append((type_name, message))

        processing_day += timedelta(days=1)

    if not messages_in_interval:
        raise WorkflowError(
            "No target Zoho messages were found in the requested cutoff interval."
        )

    for type_name, message in messages_in_interval:
        report = parse_production_activities(
            message.content,
            subject=message.subject,
            received_at=message.received_at,
        )
        if not report.data:
            raise WorkflowError(
                f"DEApp found no report tables in a {type_name} message."
            )
        parsed_reports[type_name].append(report)

    converter = Converter(
        ipqc_reports=parsed_reports["ipqc report"],
        packaging_reports=parsed_reports["packaging report"],
        processing_reports=parsed_reports["processing report"],
        store_packaging_reports=parsed_reports["store packaging report"],
    )
    records_by_type: dict[str, list[object]] = {
        "blending": converter.get_blending_records(),
        "blistering": converter.get_blistering_records(),
        "coating": converter.get_coating_records(),
        "compression": converter.get_compression_records(),
        "dispensing": converter.get_dispensing_records(),
        "filling": converter.get_filling_records(),
        "granulation": converter.get_granulation_records(),
        "overprinting": converter.get_overprinting_records(),
        "packaging": converter.get_packaging_records(),
        "sifting": converter.get_sifting_records(),
    }
    return records_by_type, len(messages_in_interval)
