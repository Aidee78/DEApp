# src/deapp/__main__.py

"""DEApp command-line entry point."""

import logging
from datetime import datetime, timezone

from deapp.application.exceptions import ApplicationError
from deapp.config.settings import load_settings
from deapp.logging.logger import log_unexpected_exception, setup_logging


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

    try:
        settings = load_settings()
        setup_logging(settings.log_file, settings.log_level)
    except ApplicationError as error:
        logger.error("DEApp startup failed: %s", error)
        return 1
    except Exception as error:
        log_unexpected_exception(logger, error)
        return 1

    logger.info("DEApp started.")

    try:
        # Import at runtime so startup failures reach the same error boundary.
        from deapp.application.runner import run_application
        from deapp.application.workflow import PendingUploadDiscarded

        result = run_application()
    except ApplicationError as error:
        logger.error("DEApp stopped with an application error: %s", error)
        logger.info("DEApp stopped.")
        return 1
    except Exception as error:
        log_unexpected_exception(logger, error)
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
    logger.info("DEApp stopped successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
