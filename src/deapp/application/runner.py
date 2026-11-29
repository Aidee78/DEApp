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


def run_application(argv: Sequence[str] | None = None) -> RunResult:
    """Run the live Zoho, workbook, Dropbox, and checkpoint workflow."""
    arguments = parse_arguments(argv)
    settings = load_settings()
    # state is an object containing the last_successful_cutoff or None, and
    #  pending_upload or None
    state = read_execution_state(
        settings.state_file,
        ignore_legacy_test_date=arguments.start_date is not None,
    )

    if state.pending_upload is not None:
        # there is a pending upload
        if arguments.start_date is not None or arguments.end_date is not None:
            # there is a pending upload and this is not an automated run as the user 
            # supplied start and end dates, warn them
            logger.warning(
                "A pending Dropbox upload takes precedence over supplied date overrides."
            )
        # since there is pending upload, interval is a CutoffInterval object
        # representing the start and end datetimes of the pending upload,
        # and if there was to be an advancement of the checkpoint, which is always
        # false for manual runs.
        interval = CutoffInterval(
            start_utc=state.pending_upload.start_cutoff_utc,
            end_utc=state.pending_upload.end_cutoff_utc,
            advances_checkpoint=state.pending_upload.advances_checkpoint,
        )
    else:
        # if there is no pending upload

        # interval holds the start and end time of this manual run,
        # for automatic runs, the appropraite start and end dates are selected
        interval = resolve_cutoff_interval(
            start_date=arguments.start_date,
            end_date=arguments.end_date,
            last_successful_cutoff_utc=state.last_successful_cutoff_utc,
            now=datetime.now(UTC),
        )

    result: RunResult | None = None
    
    with DropboxClient.from_settings(settings) as dropbox:
        if state.pending_upload is not None:
            pending = state.pending_upload
            recovery = reconcile_pending_upload(
                state,
                dropbox,
                settings.state_file,
            )
            if isinstance(recovery, RunResult):
                result = recovery
            else:
                state = recovery
                interval = CutoffInterval(
                    start_utc=pending.start_cutoff_utc,
                    end_utc=pending.end_cutoff_utc,
                    advances_checkpoint=pending.advances_checkpoint,
                )

        if result is None:
            oauth_settings = load_zoho_oauth_settings()
            if not oauth_settings.refresh_token:
                raise ConfigurationError(
                    "Zoho authorization is missing; run scripts/authorize_zoho.py."
                )

            with requests.Session() as session:
                # The Zoho client retrieves this authorized user's account ID.
                authenticator = ZohoAuthenticator(oauth_settings, session=session)
                mail_client = ZohoMailClient(
                    authenticator=authenticator,
                    api_base_url=load_zoho_mail_api_base(),
                    session=session,
                    timeout_seconds=oauth_settings.timeout_seconds,
                )
                account_id = mail_client.get_account_id()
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

    if result is None:
        raise RuntimeError("DEApp completed without producing a workflow result.")
    if result.recovered:
        logger.info(
            "Recovered a previously submitted Dropbox upload for %s through %s; "
            "no second workbook update was made.",
            result.start_date,
            result.end_date,
        )
    return result
