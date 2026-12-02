"""Application exception hierarchy for expected, actionable DEApp failures."""


class ApplicationError(Exception):
    """Base class for expected DEApp failures.

    Messages passed to this class and its subclasses may be shown to users and
    written to logs, so they must not contain credentials or email contents.
    """


class InputError(ApplicationError, ValueError):
    """Base for invalid configuration, dates, and extracted input data."""


class ConfigurationError(InputError):
    """Raised when application settings or required environment values are invalid."""


class DateRangeError(InputError):
    """Raised when a requested processing date or date range is invalid."""


class ParsingError(InputError):
    """Raised when source email content cannot be parsed safely."""


class SelectionError(InputError):
    """Raised when message-selection rules are invalid or ambiguous to configure."""


class DataValidationError(InputError):
    """Raised when extracted or reconciled application data is invalid."""


class RecordTypeError(ApplicationError, TypeError):
    """Raised when an API receives an object of an unsupported record type."""


class ReconciliationError(DataValidationError):
    """Raised when conflicting record values cannot be resolved safely."""


class StateError(ApplicationError):
    """Raised when persistent execution state cannot be read or written."""


class LockError(ApplicationError):
    """Raised when application-instance coordination fails."""


class InstanceAlreadyRunningError(LockError):
    """Raised when another DEApp process already owns the application lock."""


class LoggingError(ApplicationError):
    """Raised when DEApp logging cannot be initialized."""


class WorkflowError(ApplicationError):
    """Raised when the application workflow cannot safely continue."""


class IntegrationError(ApplicationError, RuntimeError):
    """Base for expected failures while communicating with an external service."""


class ZohoError(IntegrationError):
    """Base for Zoho failures, retaining an HTTP status when one was received."""

    def __init__(
        self,
        message: str,
        *,
        http_status_code: int | None = None,
    ) -> None:
        self.http_status_code = http_status_code
        super().__init__(message)


class ZohoAuthenticationError(ZohoError):
    """Raised when Zoho cannot provide usable OAuth tokens."""


class ZohoMailError(ZohoError):
    """Raised when a Zoho Mail API operation fails."""


class ZohoMessageError(ZohoMailError):
    """Raised when one selected message has unusable metadata or content."""


class DropboxError(IntegrationError):
    """Raised when a Dropbox operation fails."""


class DropboxConflictError(DropboxError):
    """Raised when the remote workbook changed after it was downloaded."""


class DropboxRateLimitError(DropboxError):
    """Raised when Dropbox rate limits a workbook transfer."""

    def __init__(self, *, http_status_code: int, request_id: str | None) -> None:
        self.http_status_code = http_status_code
        self.request_id = request_id
        super().__init__(
            "Dropbox rate limited the workbook upload. The workbook may be "
            "open or another Dropbox write may be in progress; the status "
            "does not confirm that the workbook is open."
        )


class DropboxFileLockedError(DropboxError):
    """Raised when Dropbox reports that the workbook is locked for editing."""

    def __init__(
        self,
        *,
        remote_path: str,
        operation: str,
        lockholder_name: str | None,
        is_lockholder: bool | None,
    ) -> None:
        self.remote_path = remote_path
        self.operation = operation
        self.lockholder_name = lockholder_name
        self.is_lockholder = is_lockholder

        if lockholder_name:
            holder = repr(lockholder_name)
            if is_lockholder:
                holder += " (the Dropbox account authorized for DEApp)"
        elif is_lockholder:
            holder = "the Dropbox account authorized for DEApp"
        else:
            holder = "an unidentified Dropbox user"

        super().__init__(
            f"DEApp cannot {operation} the Dropbox workbook {remote_path!r}: "
            f"it is locked for editing by {holder}. Ask the lock holder to "
            "unlock editing in Dropbox and close the workbook in Excel if it "
            "is open. Closing Excel alone may not release a Dropbox lock."
        )


class DropboxUploadOutcomeUnknown(DropboxError):
    """Raised when the upload request may have committed but its reply was lost."""


class WorkbookError(ApplicationError):
    """Base for workbook access, modification, and validation failures."""


class ExcelWriteError(WorkbookError):
    """Raised when a workbook cannot be opened, updated, saved, or closed."""
