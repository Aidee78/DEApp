# src/deapp/__main__.py

"""DEApp command-line entry point."""

import logging
from datetime import datetime, timezone

from deapp.application.exceptions import (
    ApplicationError,
    DropboxConflictError,
    DropboxRateLimitError,
)
from deapp.config.settings import load_settings
from deapp.gui.status import notify_status
from deapp.logging.logger import (
    log_exception_context,
    log_unexpected_exception,
    setup_logging,
)


logger = logging.getLogger(__name__)


def main() -> int:
    """Start the application and return its process exit code."""
    try:
        setup_logging()
    except ApplicationError as error:
        logger.error(
            "DEApp could not initialize logging (%s).",
            type(error).__name__,
        )
        return 1

    logger.info("Application entry point invoked; default logging is active.")
    try:
        logger.info("Loading application settings.")
        settings = load_settings()
        logger.info(
            "Application settings loaded: app_name=%s log_level=%s "
            "state_file=%s log_file=%s.",
            settings.app_name,
            settings.log_level,
            settings.state_file,
            settings.log_file,
        )
        logger.info("Applying configured logging destination and level.")
        setup_logging(settings.log_file, settings.log_level)
    except ApplicationError as error:
        logger.error("DEApp startup failed: %s", error)
        log_exception_context(logger, "startup configuration", error)
        return 1
    except Exception as error:
        log_unexpected_exception(logger, error)
        return 1

    logger.info("DEApp started.")
    notify_status("Starting the report processing run.")

    try:
        # Import at runtime so startup failures reach the same error boundary.
        logger.info("Loading application runner and workflow components.")
        from deapp.application.runner import run_application
        from deapp.application.workflow import PendingUploadDiscarded

        logger.info("Invoking the application runner.")
        result = run_application()
    except ApplicationError as error:
        logger.error("DEApp stopped with an application error: %s", error)
        log_exception_context(logger, "application execution", error)
        if isinstance(error, DropboxRateLimitError):
            notification = (
                "Application Failed. The workbook may have been opened or edited during this run. Close the open workbooks and retry."
            )
        elif isinstance(error, DropboxConflictError):
            notification = (
                "Application Failed. The workbook may have been opened or edited during this run. Close the open workbooks and retry."
            )
        else:
            notification = (
                "The run stopped because an application error occurred. "
                "Check the DEApp log."
            )
        notify_status(
            notification,
            outcome="failure",
        )
        logger.info("DEApp stopped.")
        return 1
    except Exception as error:
        log_unexpected_exception(logger, error)
        notify_status(
            "The run stopped unexpectedly. Check the DEApp log.",
            outcome="failure",
        )
        logger.info("DEApp stopped.")
        return 1

    if isinstance(result, PendingUploadDiscarded):
        pending = result.pending
        logger.warning(
            "DEApp discarded a pending Dropbox upload without retrying it: "
            "run_id=%s interval_utc=[%s, %s) records_prepared=%d "
            "remote_revision=%s checkpoint_after_utc=%s. The records may be "
            "missing from the workbook or may already be present. This "
            "invocation did not process another interval.",
            pending.run_id,
            pending.start_cutoff_utc.astimezone(timezone.utc).isoformat(),
            pending.end_cutoff_utc.astimezone(timezone.utc).isoformat(),
            pending.records_prepared,
            result.remote_revision,
            (
                result.state.last_successful_cutoff_utc.astimezone(
                    timezone.utc
                ).isoformat()
                if result.state.last_successful_cutoff_utc is not None
                else "none"
            ),
        )
        logger.info("DEApp stopped after pending-upload discard.")
        notify_status(
            "A pending upload was discarded. Review the workbook and log before retrying.",
            outcome="warning",
        )
        return 0

    start_cutoff_utc = getattr(result, "start_cutoff_utc", None)
    end_cutoff_utc = getattr(result, "end_cutoff_utc", None)
    if isinstance(start_cutoff_utc, datetime) and isinstance(
        end_cutoff_utc, datetime
    ):
        logger.info(
            "DEApp completed: interval_utc=[%s, %s), interval_wat_dates=%s..%s, "
            "messages_processed=%d, records_prepared=%d, uploaded_revision=%s, "
            "result_recovered_from_pending_upload=%s.",
            start_cutoff_utc.astimezone(timezone.utc).isoformat(),
            end_cutoff_utc.astimezone(timezone.utc).isoformat(),
            result.start_date,
            result.end_date,
            result.messages_processed,
            result.records_prepared,
            result.uploaded_revision,
            result.recovered,
        )
    else:
        # Keep the CLI boundary compatible with lightweight result doubles.
        logger.info(
            "DEApp completed for %s through %s.",
            result.start_date,
            result.end_date,
        )
    if getattr(result, "records_prepared", None) == 0:
        notify_status(
            "No usable report records were available. The validated workbook "
            "was uploaded unchanged.",
            outcome="warning",
        )
    else:
        notify_status(
            "Reports were saved to Dropbox successfully.",
            outcome="success",
        )

    logger.info("DEApp stopped successfully.")

    notify_status("DEApp stopped successfully.", outcome="success")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
