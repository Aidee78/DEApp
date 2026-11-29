"""Build services and run the configured DEApp workflow."""

from collections.abc import Sequence
from datetime import date, datetime, timezone
import logging
from pathlib import Path

import requests

from deapp.application.exceptions import ConfigurationError
from deapp.cli.arguments import parse_arguments
from deapp.config import Settings, load_settings
from deapp.config.environment import (
    load_zoho_mail_api_base,
    load_zoho_oauth_settings,
)
from deapp.application.workflow import (
    RunResult,
    WorkflowDependencies,
    reconcile_pending_upload,
    run_workflow,
)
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


def _run_live_interval(
    interval: CutoffInterval,
    state: ExecutionState,
    settings: Settings,
    dropbox: DropboxClient,
) -> RunResult:
    """Run one interval using the live Zoho and Dropbox services."""
    oauth_settings = load_zoho_oauth_settings()
    if not oauth_settings.refresh_token:
        raise ConfigurationError(
            "Zoho authorization is missing; run scripts/authorize_zoho.py."
        )

    with requests.Session() as session:
        authenticator = ZohoAuthenticator(oauth_settings, session=session)
        mail_client = ZohoMailClient(
            authenticator=authenticator,
            api_base_url=load_zoho_mail_api_base(),
            session=session,
            timeout_seconds=oauth_settings.timeout_seconds,
        )
        account_id = mail_client.get_account_id()

        return run_workflow(
            interval,
            WorkflowDependencies(
                mail=mail_client,
                account_id=account_id,
                dropbox=dropbox,
                state_file=Path(settings.state_file),
                initial_state=state,
            ),
        )


def run_application(argv: Sequence[str] | None = None) -> RunResult:
    """Run DEApp, continuing with a new interval after pending recovery on automatic runs."""
    arguments = parse_arguments(argv)
    settings = load_settings()
    automatic_run = (
        arguments.start_date is None and arguments.end_date is None
    )
    run_cutoff_utc = datetime.now(UTC)

    state = read_execution_state(
        settings.state_file,
        ignore_legacy_test_date=arguments.start_date is not None,
    )

    with DropboxClient.from_settings(settings) as dropbox:
        previous_result: RunResult | None = None

        if state.pending_upload is not None:
            pending = state.pending_upload
            recovery = reconcile_pending_upload(
                state,
                dropbox,
                settings.state_file,
            )

            if isinstance(recovery, RunResult):
                # Dropbox already has the candidate; reconciliation committed state.
                previous_result = recovery
                state = read_execution_state(settings.state_file)
            else:
                # Dropbox still has the base; retry the saved interval first.
                state = recovery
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
                return previous_result

            checkpoint = state.last_successful_cutoff_utc
            if checkpoint is not None and run_cutoff_utc <= checkpoint:
                return previous_result

            # Reconciliation or retry succeeded. Continue from the latest
            # persisted checkpoint up to this invocation's fixed cutoff.
            interval = resolve_cutoff_interval(
                start_date=None,
                end_date=None,
                last_successful_cutoff_utc=checkpoint,
                now=run_cutoff_utc,
            )
            result = _run_live_interval(interval, state, settings, dropbox)

            if previous_result.recovered:
                logger.info(
                    "Recovered the earlier upload, then processed the next "
                    "automatic interval."
                )
            return result

        interval = resolve_cutoff_interval(
            start_date=arguments.start_date,
            end_date=arguments.end_date,
            last_successful_cutoff_utc=state.last_successful_cutoff_utc,
            now=run_cutoff_utc,
        )
        return _run_live_interval(interval, state, settings, dropbox)