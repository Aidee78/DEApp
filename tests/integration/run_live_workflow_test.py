"""Live Zoho-to-Excel-to-test-Dropbox workflow check."""

import argparse
from datetime import date, datetime, timezone
import os
from pathlib import Path
import re
import sys

import requests

from deapp.application.exceptions import ApplicationError, ConfigurationError
from deapp.application.workflow import (
    PendingUploadDiscarded,
    RunResult,
    WorkflowDependencies,
    reconcile_pending_upload,
    run_workflow,
)
from deapp.config.environment import (
    load_zoho_mail_api_base,
    load_zoho_oauth_settings,
)
from deapp.config.secret_store import load_environment
from deapp.config.settings import load_settings
from deapp.services.dropbox.client import DropboxClient
from deapp.services.zoho.authentication import ZohoAuthenticator
from deapp.services.zoho.mail_client import ZohoMailClient
from deapp.state.state_manager import (
    ExecutionState,
    PendingUpload,
    read_execution_state,
)
from deapp.utils.dates import CutoffInterval, resolve_cutoff_interval


UTC = timezone.utc
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def parse_iso_date(value: str) -> date:
    """Parse the required date in YYYY-MM-DD format."""
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "Date must use YYYY-MM-DD format."
        ) from error

    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError(
            "Date must use YYYY-MM-DD format."
        )
    return parsed


def require_test_path(settings: object) -> str:
    """Reject a missing, production, or clearly non-test Dropbox path."""
    test_path = getattr(settings, "dropbox_test_workbook_path", None)
    production_path = getattr(settings, "dropbox_workbook_path", None)

    if not test_path:
        raise ConfigurationError(
            "Set dropbox.test_workbook_path in config/config.toml."
        )

    if production_path and test_path.strip().casefold() == production_path.strip().casefold():
        raise ConfigurationError(
            "The Dropbox test path must differ from the production workbook path."
        )

    has_test_folder = any(
        re.search(
            r"(?<![a-z])test(?:ing)?(?![a-z])",
            folder,
            re.IGNORECASE,
        )
        for folder in test_path.strip("/").split("/")
    )
    if not has_test_folder:
        raise ConfigurationError(
            "The Dropbox test path must contain a folder named 'test' or 'testing'."
        )

    return test_path


def test_state_path() -> Path:
    """Return a persistent local state path separate from DEApp's production state."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    root = (
        Path(local_app_data)
        if local_app_data
        else Path.home() / "AppData" / "Local"
    )
    path = root / "DEApp" / "live-integration-test-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def interval_for_date(
    processing_date: date,
    state: ExecutionState,
) -> CutoffInterval:
    """Convert one WAT processing date into the workflow's UTC interval."""
    return resolve_cutoff_interval(
        start_date=processing_date,
        end_date=processing_date,
        last_successful_cutoff_utc=state.last_successful_cutoff_utc,
        now=datetime.now(UTC),
    )


def pending_interval(pending: PendingUpload) -> CutoffInterval:
    """Recreate the exact interval recorded before an uncertain upload."""
    return CutoffInterval(
        start_utc=pending.start_cutoff_utc,
        end_utc=pending.end_cutoff_utc,
        advances_checkpoint=pending.advances_checkpoint,
    )


def confirm_test_upload(remote_path: str, interval: CutoffInterval) -> bool:
    """Require typed confirmation before any test workbook transaction."""
    if not sys.stdin.isatty():
        raise ConfigurationError(
            "Run this script from an interactive terminal to confirm the test upload."
        )

    expected = (
        f"UPLOAD {remote_path} FOR "
        f"{interval.start_utc.isoformat()} TO {interval.end_utc.isoformat()}"
    )
    print(f"Zoho messages will be read for the interval:")
    print(f"  [{interval.start_utc.isoformat()}, {interval.end_utc.isoformat()}) UTC")
    print(f"Only this Dropbox test workbook may be updated: {remote_path}")
    print("The Zoho mailbox is read-only in this test.")
    print("Type the following confirmation exactly:")
    print(expected)

    try:
        answer = input("> ").strip()
    except EOFError:
        return False

    if (
        len(answer) >= 2
        and answer[0] == answer[-1]
        and answer[0] in {"'", '"'}
    ):
        answer = answer[1:-1].strip()

    return answer == expected


def run() -> int:
    """Run the current application workflow against the live services and test workbook."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--date",
        required=True,
        type=parse_iso_date,
        help="Zoho processing date in YYYY-MM-DD format.",
    )
    args = parser.parse_args()

    load_environment()
    settings = load_settings(PROJECT_ROOT / "config" / "config.toml")
    remote_path = require_test_path(settings)
    state_file = test_state_path()

    state = read_execution_state(
        state_file,
        ignore_legacy_test_date=True,
    )

    pending = state.pending_upload
    interval = (
        pending_interval(pending)
        if pending is not None
        else interval_for_date(args.date, state)
    )

    print(f"Separate test state file: {state_file}")
    if pending is not None:
        print(
            "A pending test upload exists. Its saved interval takes precedence "
            "over --date."
        )

    if not confirm_test_upload(remote_path, interval):
        print("Cancelled; no workbook download or upload was performed.")
        return 2

    # test_mode=True selects only dropbox.test_workbook_path.
    with DropboxClient.from_settings(settings, test_mode=True) as dropbox:
        if pending is not None:
            recovery = reconcile_pending_upload(
                state,
                dropbox,
                state_file,
            )

            if isinstance(recovery, RunResult):
                print(
                    "The earlier test upload was already present in Dropbox; "
                    "its test checkpoint was reconciled."
                )
                print(f"Remote revision: {recovery.uploaded_revision}")
                return 0

            if isinstance(recovery, PendingUploadDiscarded):
                print(
                    "The pending test upload was discarded because the remote "
                    "test workbook changed independently. The current remote "
                    "workbook is now the base; the saved interval was not "
                    "retried. Review its records before starting another test."
                )
                print(
                    "Test checkpoint: "
                    f"{recovery.state.last_successful_cutoff_utc}"
                )
                return 0

            # Dropbox still had the saved base, so retry that saved interval.
            state = recovery

        zoho_settings = load_zoho_oauth_settings()
        if not zoho_settings.refresh_token:
            raise ConfigurationError(
                "Zoho authorization is missing; run scripts/authorize_zoho.py."
            )

        with requests.Session() as session:
            authenticator = ZohoAuthenticator(
                zoho_settings,
                session=session,
            )
            mail_client = ZohoMailClient(
                authenticator=authenticator,
                api_base_url=load_zoho_mail_api_base(),
                session=session,
                timeout_seconds=zoho_settings.timeout_seconds,
            )
            account_id = mail_client.get_account_id()

            result = run_workflow(
                interval,
                WorkflowDependencies(
                    mail=mail_client,
                    account_id=account_id,
                    dropbox=dropbox,
                    state_file=state_file,
                    initial_state=state,
                ),
            )

    print("Live Zoho, Excel, and Dropbox test completed.")
    print(f"Messages processed: {result.messages_processed}")
    print(f"Records prepared: {result.records_prepared}")
    print(f"Uploaded test workbook revision: {result.uploaded_revision}")
    print(f"Test checkpoint file: {state_file}")
    return 0


def main() -> int:
    """Report expected application errors without printing secrets or email contents."""
    try:
        return run()
    except (ApplicationError, OSError) as error:
        print(f"Live integration test failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
