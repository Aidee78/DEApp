"""Build services and run the configured DEApp workflow."""

import argparse
from collections.abc import Sequence
from datetime import date, datetime, timezone
import logging
from pathlib import Path

import requests

from deapp.application.exceptions import ConfigurationError, WorkflowError
from deapp.logging.logger import log_function_call
from deapp.cli.arguments import parse_arguments
from deapp.config import Settings, load_settings
from deapp.config.environment import (
    load_zoho_mail_api_base,
    load_zoho_oauth_settings,
)
from deapp.application.workflow import (
    PendingUploadDiscarded,
    RunResult,
    WorkflowDependencies,
    reconcile_pending_upload,
    run_workflow,
)
from deapp.locking.application_lock import ApplicationLock
from deapp.services.dropbox.client import DropboxClient
from deapp.services.zoho.authentication import ZohoAuthenticator
from deapp.services.zoho.mail_client import ZohoMailClient
from deapp.state.state_manager import (
    ExecutionState,
    read_execution_state,
    read_last_successful_date,
)
from deapp.utils.dates import (
    CutoffInterval,
    resolve_cutoff_interval,
    resolve_date_range,
)


logger = logging.getLogger(__name__)
UTC = timezone.utc


@log_function_call
def prepare_execution(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    today: date | None = None,
) -> tuple[date, date]:
    """Parse options and resolve the processing range for this invocation.

    ``settings`` and ``today`` can be supplied by tests to make the function
    independent of the working directory and clock.
    """
    arguments = parse_arguments(argv)
    active_settings = load_settings() if settings is None else settings

    last_successful_date = None

    if arguments.start_date is None:
        last_successful_date = read_last_successful_date(
            active_settings.state_file
        )

    return resolve_date_range(
        start_date=arguments.start_date,
        end_date=arguments.end_date,
        last_successful_date=last_successful_date,
        today=today,
    )


@log_function_call
def _run_live_interval(
    interval: CutoffInterval,
    state: ExecutionState,
    settings: Settings,
    dropbox: DropboxClient,
) -> RunResult:
    """Run one interval using the live Zoho and Dropbox services."""
    logger.info(
        "Preparing Zoho and Dropbox services for interval_utc=[%s, %s).",
        interval.start_utc.astimezone(UTC).isoformat(),
        interval.end_utc.astimezone(UTC).isoformat(),
    )
    logger.info("Loading Zoho OAuth settings.")
    oauth_settings = load_zoho_oauth_settings()
    if not oauth_settings.refresh_token:
        logger.error(
            "Cannot start live interval: Zoho refresh token is not configured."
        )
        raise ConfigurationError(
            "Zoho authorization is missing; run scripts/authorize_zoho.py."
        )

    with requests.Session() as session:
        logger.info("Creating authenticated Zoho Mail client.")
        authenticator = ZohoAuthenticator(oauth_settings, session=session)
        mail_client = ZohoMailClient(
            authenticator=authenticator,
            api_base_url=load_zoho_mail_api_base(),
            session=session,
            timeout_seconds=oauth_settings.timeout_seconds,
        )
        logger.info("Resolving Zoho Mail account for the configured user.")
        account_id = mail_client.get_account_id()
        logger.info("Zoho Mail account resolved; starting workflow transaction.")

        result = run_workflow(
            interval,
            WorkflowDependencies(
                mail=mail_client,
                account_id=account_id,
                dropbox=dropbox,
                state_file=Path(settings.state_file),
                initial_state=state,
            ),
        )
        if isinstance(result, PendingUploadDiscarded):
            logger.error(
                "Pending-upload recovery returned a discard during a new live "
                "interval; refusing to continue."
            )
            raise WorkflowError(
                "A pending upload was unexpectedly discarded while processing "
                "a new interval. Resolve pending state before starting work."
            )
        return result


@log_function_call
def run_application(
    argv: Sequence[str] | None = None,
) -> RunResult | PendingUploadDiscarded:
    """Run DEApp under a single-instance lock.

    Argument parsing and configuration loading happen before locking. The lock
    is acquired before reading execution state and remains held through any
    pending-upload recovery, workbook upload, and checkpoint update.
    """
    logger.info("Parsing command-line processing date arguments.")
    arguments = parse_arguments(argv)
    logger.info(
        "Command-line arguments accepted: start_date=%s end_date=%s.",
        arguments.start_date.isoformat() if arguments.start_date else "automatic",
        arguments.end_date.isoformat() if arguments.end_date else "automatic",
    )
    logger.info("Loading runtime application settings.")
    settings = load_settings()
    lock_file = Path(settings.state_file).parent / "deapp.lock"
    logger.info("Acquiring single-instance application lock: path=%s.", lock_file)
    with ApplicationLock(lock_file):
        logger.info("Application lock acquired; entering locked execution flow.")
        return _run_application_locked(arguments, settings)


@log_function_call
def _run_application_locked(
    arguments: argparse.Namespace,
    settings: Settings,
) -> RunResult | PendingUploadDiscarded:
    """Run the configured workflow while the caller owns the app lock."""
    automatic_run = (
        arguments.start_date is None and arguments.end_date is None
    )
    run_cutoff_utc = datetime.now(UTC)

    logger.info("Reading persisted execution state: path=%s.", settings.state_file)
    state = read_execution_state(
        settings.state_file,
        ignore_legacy_test_date=arguments.start_date is not None,
    )

    logger.info(
        "Application run initialized: mode=%s requested_start_date=%s "
        "requested_end_date=%s run_cutoff_utc=%s checkpoint_before_utc=%s "
        "pending_upload=%s state_file=%s.",
        "automatic" if automatic_run else "manual",
        arguments.start_date.isoformat() if arguments.start_date else "none",
        arguments.end_date.isoformat() if arguments.end_date else "none",
        run_cutoff_utc.isoformat(),
        _format_cutoff(state.last_successful_cutoff_utc),
        "yes" if state.pending_upload is not None else "no",
        Path(settings.state_file),
    )

    logger.info("Creating Dropbox client and opening its managed session.")
    with DropboxClient.from_settings(settings) as dropbox:
        previous_result: RunResult | None = None
        discarded_result: PendingUploadDiscarded | None = None

        if state.pending_upload is not None:
            # if there is a pending upload
            pending = state.pending_upload
            logger.warning(
                "Pending Dropbox upload found: run_id=%s "
                "saved_interval_utc=[%s, %s) advances_checkpoint=%s "
                "checkpoint_before_utc=%s.",
                pending.run_id,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                pending.advances_checkpoint,
                _format_cutoff(state.last_successful_cutoff_utc),
            )
            recovery = reconcile_pending_upload(
                state,
                dropbox,
                settings.state_file,
            )
            # recovery == RunResult, if:
                # the pending upload had already been uploaded

            # recovery == ExecutionState, if:
                # the state file says there is no pending upload on recalling reconcile_pending_upload 
                # if the current remote workbook is the same as the pending base, hence, no upload was done.

            # recovery == PendingUploadDiscarded, if: 
                # if the last_successful_cutoff_utc is later than the end_cutoff of the pending upload

            if isinstance(recovery, RunResult):
                # Dropbox already has the candidate; reconciliation committed state. the pending upload had been uploaded.
                previous_result = recovery
                state = read_execution_state(settings.state_file)
                logger.info(
                    "Pending upload reconciled as committed: run_id=%s "
                    "checkpoint_after_utc=%s.",
                    pending.run_id,
                    _format_cutoff(state.last_successful_cutoff_utc),
                )
            elif isinstance(recovery, PendingUploadDiscarded):
                # Keep the current remote workbook and do not replay this interval.
                discarded_result = recovery
                state = recovery.state
                logger.warning(
                    "Pending upload discarded; current Dropbox workbook is now "
                    "the authoritative base. run_id=%s remote_revision=%s "
                    "checkpoint_after_utc=%s.",
                    pending.run_id,
                    recovery.remote_revision,
                    _format_cutoff(state.last_successful_cutoff_utc),
                )
            else:
                # Dropbox still has the base; retry the saved interval first.
                # the current remote workbook is the same as the pending base, hence, no upload was done
                state = recovery
                logger.info(
                    "Pending upload matches its saved base; retrying the saved "
                    "interval before any new interval: run_id=%s "
                    "interval_utc=[%s, %s) checkpoint_unchanged_utc=%s.",
                    pending.run_id,
                    pending.start_cutoff_utc.isoformat(),
                    pending.end_cutoff_utc.isoformat(),
                    _format_cutoff(state.last_successful_cutoff_utc),
                )
                retry_interval = CutoffInterval(
                    start_utc=pending.start_cutoff_utc,
                    end_utc=pending.end_cutoff_utc,
                    advances_checkpoint=pending.advances_checkpoint,
                )
                previous_result = _run_live_interval(
                    retry_interval,
                    state,
                    settings,
                    dropbox,
                )
                state = read_execution_state(settings.state_file)

            if not automatic_run:
                if discarded_result is not None:
                    logger.warning(
                        "Manual invocation ends after discarding the pending "
                        "upload; its requested date interval was not started. "
                        "Run the requested interval again only after reviewing "
                        "whether its records are already in the workbook. "
                        "checkpoint_utc=%s.",
                        _format_cutoff(state.last_successful_cutoff_utc),
                    )
                    return discarded_result
                logger.info(
                    "Manual invocation ends after resolving its pending upload; "
                    "no follow-up interval will run. checkpoint_utc=%s.",
                    _format_cutoff(state.last_successful_cutoff_utc),
                )
                if previous_result is None:
                    raise WorkflowError(
                        "Pending-upload recovery produced no result."
                    )
                return previous_result

            checkpoint = state.last_successful_cutoff_utc
            if checkpoint is not None and run_cutoff_utc <= checkpoint:
                logger.info(
                    "No follow-up automatic interval is needed: "
                    "run_cutoff_utc=%s is not later than checkpoint_utc=%s.",
                    run_cutoff_utc.isoformat(),
                    checkpoint.isoformat(),
                )
                if previous_result is not None:
                    return previous_result
                if discarded_result is not None:
                    return discarded_result
                raise WorkflowError(
                    "Pending-upload recovery produced no result."
                )

            # Continue from the latest persisted checkpoint up to this
            # invocation's fixed cutoff, including after a pending interval
            # was deliberately discarded.
            interval = resolve_cutoff_interval(
                start_date=None,
                end_date=None,
                last_successful_cutoff_utc=checkpoint,
                now=run_cutoff_utc,
            )
            logger.info(
                "Continuing automatic run after pending-upload resolution: "
                "next_interval_utc=[%s, %s) checkpoint_before_utc=%s.",
                interval.start_utc.isoformat(),
                interval.end_utc.isoformat(),
                _format_cutoff(checkpoint),
            )
            result = _run_live_interval(interval, state, settings, dropbox)
            pending_disposition = (
                "discarded"
                if discarded_result is not None
                else (
                    "candidate_confirmed"
                    if previous_result is not None and previous_result.recovered
                    else "base_retried_and_uploaded"
                )
            )
            logger.info(
                "Automatic follow-up interval completed after pending-upload "
                "resolution: pending_run_id=%s pending_disposition=%s "
                "pending_interval_utc=[%s, %s) "
                "follow_up_interval_utc=[%s, %s) checkpoint_after_utc=%s.",
                pending.run_id,
                pending_disposition,
                pending.start_cutoff_utc.isoformat(),
                pending.end_cutoff_utc.isoformat(),
                result.start_cutoff_utc.isoformat(),
                result.end_cutoff_utc.isoformat(),
                result.end_cutoff_utc.isoformat(),
            )
            return result

        logger.info("Resolving requested or automatic processing cutoff interval.")
        interval = resolve_cutoff_interval(
            start_date=arguments.start_date,
            end_date=arguments.end_date,
            last_successful_cutoff_utc=state.last_successful_cutoff_utc,
            now=run_cutoff_utc,
        )
        logger.info(
            "Resolved application interval: interval_utc=[%s, %s) "
            "advances_checkpoint=%s checkpoint_before_utc=%s.",
            interval.start_utc.isoformat(),
            interval.end_utc.isoformat(),
            interval.advances_checkpoint,
            _format_cutoff(state.last_successful_cutoff_utc),
        )
        return _run_live_interval(interval, state, settings, dropbox)


def _format_cutoff(value: datetime | None) -> str:
    """Render a state cutoff as an explicit UTC timestamp for diagnostic logs."""
    return "none" if value is None else value.astimezone(UTC).isoformat()
