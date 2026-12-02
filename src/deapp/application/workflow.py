"""Coordinate the Zoho-to-Excel-to-Dropbox transaction and its recovery."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import tempfile
from uuid import uuid4

from deapp.application.exceptions import (
    DropboxConflictError,
    DropboxError,
    DropboxFileLockedError,
    DropboxUploadOutcomeUnknown,
    ParsingError,
    WorkflowError,
    ZohoMailError,
)
from deapp.logging.logger import log_function_call
from deapp.gui.status import notify_status
from deapp.models.extracted_data import ReportExtractedData
from deapp.parsers.report_parser import parse_production_activities
from deapp.services.dropbox.client import DropboxClient, dropbox_content_hash
from deapp.services.excel.converter import Converter
from deapp.services.excel.reference_data import load_reference_data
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


@dataclass(frozen=True, slots=True)
class PendingUploadDiscarded:
    """Describe a divergent remote workbook accepted after discarding a journal."""

    pending: PendingUpload
    state: ExecutionState
    remote_revision: str
    remote_content_hash: str


@dataclass(slots=True)
class WorkflowDependencies:
    """External services and durable state used by the workflow."""

    mail: ZohoMailClient
    account_id: str
    dropbox: DropboxClient
    state_file: Path
    initial_state: ExecutionState


@log_function_call
def run_workflow(
    interval: CutoffInterval,
    dependencies: WorkflowDependencies,
) -> RunResult | PendingUploadDiscarded:
    """Process one half-open UTC interval and commit state only after upload.

    An existing pending upload is reconciled first. A matching remote content
    hash completes its checkpoint; an unchanged base revision safely retries
    the saved interval; a divergent remote workbook causes the pending run to
    be discarded and the checkpoint to advance to at least the interval end.
    """
    state = dependencies.initial_state
    active_interval = interval
    interval_source = "requested"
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
        if isinstance(recovery, PendingUploadDiscarded):
            # Do not replay an interval after accepting a divergent remote file.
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
        interval_source = f"pending_retry:{pending.run_id}"

    logger.info(
        "Workflow interval started: source=%s interval_utc=[%s, %s) "
        "interval_wat_dates=%s..%s advances_checkpoint=%s "
        "checkpoint_before_utc=%s.",
        interval_source,
        active_interval.start_utc.astimezone(UTC).isoformat(),
        active_interval.end_utc.astimezone(UTC).isoformat(),
        active_interval.start_utc.astimezone(BUSINESS_TIMEZONE).date(),
        (active_interval.end_utc - timedelta(microseconds=1))
        .astimezone(BUSINESS_TIMEZONE)
        .date(),
        active_interval.advances_checkpoint,
        _format_cutoff(state.last_successful_cutoff_utc),
    )

    with tempfile.TemporaryDirectory(prefix="deapp-workbook-") as folder:
        local_workbook = Path(folder) / "workbook.xlsx"
        notify_status("Downloading the workbook from Dropbox.")
        logger.info(
            "Downloading Dropbox workbook for interval_utc=[%s, %s).",
            active_interval.start_utc.astimezone(UTC).isoformat(),
            active_interval.end_utc.astimezone(UTC).isoformat(),
        )
        snapshot = dependencies.dropbox.download_workbook(local_workbook)
        logger.info(
            "Dropbox workbook downloaded: base_revision=%s base_content_hash=%s.",
            snapshot.revision,
            snapshot.content_hash,
        )
        logger.info("Validating downloaded local workbook.")
        validate_workbook(local_workbook)
        logger.info("Downloaded local workbook validation succeeded.")

        logger.info(
            "Loading workbook reference tables from sheet=%r before Zoho "
            "message conversion.",
            "DATA VALIDATION",
        )
        reference_data = load_reference_data(local_workbook)
        logger.info(
            "Workbook reference tables loaded: production_lines=%d "
            "products=%d machines_by_line=%d products_with_carton_counts=%d.",
            len(reference_data.production_lines),
            len(reference_data.products),
            len(reference_data.machine_by_line),
            len(reference_data.product_pieces_per_carton),
        )

        notify_status("Retrieving reports from Zoho Mail.")
        logger.info(
            "Retrieving target Zoho reports for interval_utc=[%s, %s).",
            active_interval.start_utc.astimezone(UTC).isoformat(),
            active_interval.end_utc.astimezone(UTC).isoformat(),
        )
        records_by_type, message_count = _fetch_and_convert(
            dependencies.mail,
            dependencies.account_id,
            active_interval.start_utc,
            active_interval.end_utc,
        )

        record_count = sum(len(records) for records in records_by_type.values())
        logger.info(
            "Zoho extraction and conversion complete: interval_utc=[%s, %s) "
            "messages_processed=%d records_prepared=%d "
            "records_by_workbook_type={%s}.",
            active_interval.start_utc.astimezone(UTC).isoformat(),
            active_interval.end_utc.astimezone(UTC).isoformat(),
            message_count,
            record_count,
            ", ".join(
                f"{record_type}={len(records)}"
                for record_type, records in records_by_type.items()
            ),
        )
        if record_count:
            notify_status("Updating and validating the workbook.")
            logger.info(
                "Updating local workbook: interval_utc=[%s, %s) record_count=%d.",
                active_interval.start_utc.astimezone(UTC).isoformat(),
                active_interval.end_utc.astimezone(UTC).isoformat(),
                record_count,
            )
            update_workbook(local_workbook, records_by_type)
            logger.info(
                "Local workbook update completed; validating saved workbook."
            )
            validate_workbook(local_workbook)
            logger.info("Updated local workbook validation succeeded.")
        else:
            logger.warning(
                "No workbook records were prepared for interval_utc=[%s, %s); "
                "the validated workbook will be uploaded unchanged.",
                active_interval.start_utc.astimezone(UTC).isoformat(),
                active_interval.end_utc.astimezone(UTC).isoformat(),
            )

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
        logger.info(
            "Pending Dropbox upload journal persisted: run_id=%s "
            "interval_utc=[%s, %s) base_revision=%s candidate_content_hash=%s "
            "advances_checkpoint=%s checkpoint_before_utc=%s.",
            pending.run_id,
            pending.start_cutoff_utc.isoformat(),
            pending.end_cutoff_utc.isoformat(),
            pending.base_revision,
            pending.candidate_content_hash,
            pending.advances_checkpoint,
            _format_cutoff(state.last_successful_cutoff_utc),
        )
        try:
            notify_status("Uploading the validated workbook to Dropbox.")
            logger.info(
                "Uploading validated workbook to Dropbox: run_id=%s "
                "operation_id=%s interval_utc=[%s, %s) "
                "expected_base_revision=%s.",
                pending.run_id,
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                snapshot.revision,
            )
            receipt = dependencies.dropbox.upload_workbook(
                local_workbook,
                snapshot,
                expected_content_hash=candidate_hash,
                operation_id=pending.run_id,
            )
        except DropboxConflictError:
            # Dropbox definitively rejected the stale-revision write.
            logger.error(
                "Dropbox rejected the conditional upload because its workbook "
                "revision changed: run_id=%s interval_utc=[%s, %s) "
                "expected_base_revision=%s checkpoint_remains_utc=%s.",
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                snapshot.revision,
                _format_cutoff(state.last_successful_cutoff_utc),
            )
            write_execution_state(
                dependencies.state_file,
                ExecutionState(state.last_successful_cutoff_utc, None),
            )
            raise
        except DropboxFileLockedError as error:
            # A lock is a definite rejection; Dropbox did not accept the upload.
            logger.error(
                "Dropbox rejected workbook upload because it is locked: "
                "run_id=%s interval_utc=[%s, %s) lockholder=%s "
                "checkpoint_remains_utc=%s.",
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                error.lockholder_name or "unknown",
                _format_cutoff(state.last_successful_cutoff_utc),
            )
            write_execution_state(
                dependencies.state_file,
                ExecutionState(state.last_successful_cutoff_utc, None),
            )
            raise
        except DropboxUploadOutcomeUnknown:
            # Keep the durable journal so the next run can reconcile whether
            # Dropbox committed the upload before the response was lost.
            logger.error(
                "Dropbox upload outcome is unknown; retaining pending upload "
                "journal: run_id=%s interval_utc=[%s, %s) "
                "checkpoint_remains_utc=%s.",
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                _format_cutoff(state.last_successful_cutoff_utc),
            )
            raise
        except DropboxError:
            # A definite API rejection or a local pre-upload failure cannot
            # have committed this candidate, so leave the interval retryable.
            logger.error(
                "Dropbox rejected the upload or it failed before sending; "
                "clearing its pending journal without advancing state: "
                "run_id=%s interval_utc=[%s, %s) checkpoint_remains_utc=%s.",
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                _format_cutoff(state.last_successful_cutoff_utc),
            )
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
        "Dropbox upload confirmed and execution state committed: "
        "run_id=%s interval_utc=[%s, %s) uploaded_revision=%s messages_processed=%d "
        "records_prepared=%d checkpoint_before_utc=%s checkpoint_after_utc=%s "
        "checkpoint_advanced=%s pending_upload_cleared=true.",
        pending.run_id,
        active_interval.start_utc.astimezone(UTC).isoformat(),
        active_interval.end_utc.astimezone(UTC).isoformat(),
        receipt.revision,
        message_count,
        record_count,
        _format_cutoff(state.last_successful_cutoff_utc),
        _format_cutoff(committed_cutoff),
        active_interval.advances_checkpoint,
    )
    return RunResult(
        start_cutoff_utc=active_interval.start_utc,
        end_cutoff_utc=active_interval.end_utc,
        messages_processed=message_count,
        records_prepared=record_count,
        uploaded_revision=receipt.revision,
    )


@log_function_call
def reconcile_pending_upload(
    state: ExecutionState,
    dropbox: DropboxClient,
    state_file: Path,
) -> ExecutionState | RunResult | PendingUploadDiscarded:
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
            "Pending upload confirmed from remote candidate content: "
            "run_id=%s interval_utc=[%s, %s) remote_revision=%s "
            "checkpoint_before_utc=%s checkpoint_after_utc=%s "
            "checkpoint_advanced=%s pending_upload_cleared=true.",
            pending.run_id,
            pending.start_cutoff_utc.isoformat(),
            pending.end_cutoff_utc.isoformat(),
            current.revision,
            _format_cutoff(state.last_successful_cutoff_utc),
            _format_cutoff(cutoff),
            pending.advances_checkpoint,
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
            "Pending upload was not applied remotely; the base workbook is "
            "unchanged and the exact interval can be retried: run_id=%s "
            "interval_utc=[%s, %s) remote_revision=%s checkpoint_unchanged_utc=%s.",
            pending.run_id,
            pending.start_cutoff_utc.isoformat(),
            pending.end_cutoff_utc.isoformat(),
            current.revision,
            _format_cutoff(state.last_successful_cutoff_utc),
        )
        return cleared

    # A divergent remote workbook is adopted as authoritative. Advance beyond
    # the discarded interval, while keeping the checkpoint monotonic when a
    # historical manual interval ends before the existing checkpoint.
    checkpoint = pending.end_cutoff_utc
    if (
        state.last_successful_cutoff_utc is not None
        and state.last_successful_cutoff_utc > checkpoint
    ):
        checkpoint = state.last_successful_cutoff_utc
        
    discarded_state = ExecutionState(checkpoint, None)
    write_execution_state(state_file, discarded_state)
    logger.warning(
        "Pending Dropbox upload discarded because the remote workbook matches "
        "neither its saved base nor candidate. The current remote workbook is "
        "now authoritative and will be used as the base for future updates; "
        "the pending interval will not be retried. Its records may be missing "
        "or may already be present remotely. run_id=%s interval_utc=[%s, %s) "
        "records_prepared=%d remote_revision=%s base_revision=%s "
        "remote_content_hash=%s base_content_hash=%s "
        "candidate_content_hash=%s original_advances_checkpoint=%s "
        "checkpoint_before_utc=%s checkpoint_after_utc=%s.",
        pending.run_id,
        pending.start_cutoff_utc.isoformat(),
        pending.end_cutoff_utc.isoformat(),
        pending.records_prepared,
        current.revision,
        pending.base_revision,
        current.content_hash,
        pending.base_content_hash,
        pending.candidate_content_hash,
        pending.advances_checkpoint,
        _format_cutoff(state.last_successful_cutoff_utc),
        _format_cutoff(checkpoint),
    )
    return PendingUploadDiscarded(
        pending=pending,
        state=discarded_state,
        remote_revision=current.revision,
        remote_content_hash=current.content_hash,
    )


@log_function_call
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
    messages_in_interval: list[tuple[str, ZohoMessage, datetime]] = []

    processing_day = start_day
    while processing_day <= end_day:
        # get the messages day by day.
        logger.info(
            "Selecting Zoho reports for business date=%s.",
            processing_day.isoformat(),
        )
        try:
            grouped = get_daily_messages_by_subject(
                mail_client=mail_client,
                account_id=account_id,
                processing_date=processing_day,
            )
        except ZohoMailError as error:
            if error.http_status_code != 404:
                raise
            logger.warning(
                "Zoho returned HTTP 404 while searching reports for one "
                "business date; treating that date as having no reports: "
                "processing_date=%s.",
                processing_day.isoformat(),
            )
            grouped = {report_type: [] for report_type in parsed_reports}

        missing_types = [
            report_type
            for report_type in parsed_reports
            if not grouped.get(report_type)
        ]
        if missing_types:
            missing_summary = ", ".join(missing_types)
            warning = (
                f"No {missing_summary} email(s) were received for "
                f"{processing_day.isoformat()}. "
                "Available reports will be processed."
            )
            logger.warning(
                "Expected Zoho report types were not received: "
                "processing_date=%s missing_types={%s}.",
                processing_day.isoformat(),
                missing_summary,
            )
            notify_status(warning, outcome="warning")

        for type_name, messages in grouped.items():
            for message in messages:
                if message.received_at is None:
                    logger.warning(
                        "Selected Zoho report has no received timestamp: "
                        "skipping message: processing_date=%s report_type=%s "
                        "subject=%r.",
                        processing_day.isoformat(),
                        type_name,
                        message.subject,
                    )
                    continue
                received_at = message.received_at.astimezone(UTC)
                if start_utc <= received_at < end_utc:
                    # to select the mails that are within the time
                    messages_in_interval.append(
                        (type_name, message, received_at)
                    )
                    logger.info(
                        "Zoho report selected for processing: processing_date=%s "
                        "report_type=%s subject=%r received_at_utc=%s "
                        "interval_utc=[%s, %s).",
                        processing_day.isoformat(),
                        type_name,
                        message.subject,
                        received_at.isoformat(),
                        start_utc.astimezone(UTC).isoformat(),
                        end_utc.astimezone(UTC).isoformat(),
                    )
                else:
                    logger.debug(
                        "Subject-matched Zoho message excluded by exact cutoff: "
                        "processing_date=%s report_type=%s subject=%r "
                        "received_at_utc=%s interval_utc=[%s, %s).",
                        processing_day.isoformat(),
                        type_name,
                        message.subject,
                        received_at.isoformat(),
                        start_utc.astimezone(UTC).isoformat(),
                        end_utc.astimezone(UTC).isoformat(),
                    )

        processing_day += timedelta(days=1)

    if not messages_in_interval:
        logger.warning(
            "No target Zoho messages fell inside interval_utc=[%s, %s); "
            "the validated workbook will be uploaded unchanged.",
            start_utc.astimezone(UTC).isoformat(),
            end_utc.astimezone(UTC).isoformat(),
        )

    for type_name, message, received_at in messages_in_interval:
        logger.info(
            "Parsing selected Zoho report: report_type=%s subject=%r "
            "received_at_utc=%s.",
            type_name,
            message.subject,
            received_at.isoformat(),
        )
        try:
            report = parse_production_activities(
                message.content,
                subject=message.subject,
                received_at=received_at,
            )
        except ParsingError as error:
            logger.warning(
                "Skipping Zoho report that could not be parsed: "
                "report_type=%s subject=%r received_at_utc=%s error=%s.",
                type_name,
                message.subject,
                received_at.isoformat(),
                error,
            )
            continue
        if not report.data:
            logger.warning(
                "Selected Zoho report produced no report tables: "
                "report_type=%s subject=%r received_at_utc=%s.",
                type_name,
                message.subject,
                received_at.isoformat(),
            )
            continue
        parsed_reports[type_name].append(report)

    logger.info(
        "Zoho report parsing complete: selected_messages=%d parsed_by_type={%s}.",
        len(messages_in_interval),
        ", ".join(
            f"{report_type}={len(reports)}"
            for report_type, reports in parsed_reports.items()
        ),
    )

    converter = Converter(
        ipqc_reports=parsed_reports["ipqc report"],
        packaging_reports=parsed_reports["packaging report"],
        processing_reports=parsed_reports["processing report"],
        store_packaging_reports=parsed_reports["store packaging report"],
    )
    logger.info("Converting parsed reports into workbook record types.")
    records_by_type: dict[str, list[object]] = {}
    record_converters = (
        ("blending", converter.get_blending_records),
        ("blistering", converter.get_blistering_records),
        ("coating", converter.get_coating_records),
        ("compression", converter.get_compression_records),
        ("dispensing", converter.get_dispensing_records),
        ("filling", converter.get_filling_records),
        ("granulation", converter.get_granulation_records),
        ("overprinting", converter.get_overprinting_records),
        ("packaging", converter.get_packaging_records),
        ("sifting", converter.get_sifting_records),
    )
    for record_type, convert_records in record_converters:
        logger.info("Converting parsed reports to workbook type=%s.", record_type)
        records_by_type[record_type] = convert_records()
        logger.info(
            "Workbook record conversion finished: record_type=%s record_count=%d.",
            record_type,
            len(records_by_type[record_type]),
        )
    logger.info(
        "Workbook record conversion complete: records_by_type={%s}.",
        ", ".join(
            f"{record_type}={len(records)}"
            for record_type, records in records_by_type.items()
        ),
    )
    return records_by_type, len(messages_in_interval)


def _format_cutoff(value: datetime | None) -> str:
    """Render a state cutoff as an explicit UTC timestamp for diagnostic logs."""
    return "none" if value is None else value.astimezone(UTC).isoformat()
