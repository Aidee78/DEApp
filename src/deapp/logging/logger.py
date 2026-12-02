"""Central logging setup and safe reporting of unexpected exceptions."""

import logging
import sys
import time
import traceback
from collections.abc import Callable
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import perf_counter
from typing import ParamSpec, TypeVar

from deapp.application.exceptions import LoggingError
from deapp.utils.paths import get_application_root


MAX_LOG_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 20
_HANDLER_MARKER = "_deapp_logging_handler"
_CONFIG_MARKER = "_deapp_logging_configuration"
_P = ParamSpec("_P")
_R = TypeVar("_R")


def get_http_status_code(error: BaseException) -> int | None:
    """Return an HTTP status exposed by an exception or its chained causes.

    Dropbox's SDK represents endpoint-specific HTTP 409 responses as
    ``ApiError`` without a ``status_code`` attribute, so that SDK exception is
    handled explicitly. Response bodies and arbitrary exception text are never
    inspected or logged.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status_code = _status_code_on_exception(current)
        if status_code is not None:
            return status_code
        current = current.__cause__ or current.__context__
    return None


def _status_code_on_exception(error: BaseException) -> int | None:
    """Read a numeric HTTP status from common response and SDK attributes."""
    candidates = (
        getattr(error, "status_code", None),
        getattr(error, "http_status_code", None),
        getattr(getattr(error, "response", None), "status_code", None),
    )
    for status_code in candidates:
        if (
            isinstance(status_code, int)
            and not isinstance(status_code, bool)
            and 100 <= status_code <= 599
        ):
            return status_code

    error_type = type(error)
    if (
        error_type.__module__.startswith("dropbox.")
        and error_type.__name__ == "ApiError"
    ):
        return 409
    return None


def log_function_call(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """Log entry, successful exit, duration, and safe failure locations.

    Arguments and return values are omitted because workflow functions may
    receive credentials, email content, or extracted business data.
    """
    function_logger = logging.getLogger(function.__module__)

    @wraps(function)
    def logged_function(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        function_name = function.__qualname__
        started_at = perf_counter()
        function_logger.info("Function call started: function=%s.", function_name)
        try:
            result = function(*args, **kwargs)
        except BaseException as error:
            function_logger.error(
                "Function call failed: function=%s duration_ms=%.3f "
                "error_type=%s http_status=%s.",
                function_name,
                (perf_counter() - started_at) * 1000,
                type(error).__name__,
                get_http_status_code(error) or "unavailable",
            )
            log_exception_context(function_logger, function_name, error)
            raise

        function_logger.info(
            "Function call completed: function=%s duration_ms=%.3f.",
            function_name,
            (perf_counter() - started_at) * 1000,
        )
        return result

    return logged_function


def log_exception_context(
    logger: logging.Logger,
    operation: str,
    error: BaseException,
) -> None:
    """Log exception types, HTTP statuses, and source locations safely."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frames = traceback.extract_tb(current.__traceback__)
        if frames:
            frame = frames[-1]
            logger.error(
                "Failure location: operation=%s error_type=%s source=%s:%d "
                "function=%s http_status=%s.",
                operation,
                type(current).__name__,
                frame.filename,
                frame.lineno,
                frame.name,
                _status_code_on_exception(current) or "unavailable",
            )
        else:
            logger.error(
                "Failure cause: operation=%s error_type=%s "
                "source_location=unavailable http_status=%s.",
                operation,
                type(current).__name__,
                _status_code_on_exception(current) or "unavailable",
            )
        current = current.__cause__ or current.__context__


def setup_logging(
    log_file: Path | None = None,
    log_level: str = "INFO",
) -> None:
    """Configure console and rotating file output once for the current process."""
    normalized_level = log_level.upper()
    level = logging.getLevelName(normalized_level)
    if not isinstance(level, int):
        raise LoggingError("The configured application log level is invalid.")

    target = (
        get_application_root() / "logs" / "deapp.log"
        if log_file is None
        else Path(log_file)
    )
    config_key = (str(target.resolve()), level)
    root_logger = logging.getLogger()

    if getattr(root_logger, _CONFIG_MARKER, None) == config_key:
        return

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            target,
            maxBytes=MAX_LOG_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError as error:
        raise LoggingError("Could not initialize the application log file.") from error

    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03dZ | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    setattr(file_handler, _HANDLER_MARKER, True)

    console_handler: logging.StreamHandler[str] | None = None
    if sys.stderr is not None:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        setattr(console_handler, _HANDLER_MARKER, True)

    for handler in tuple(root_logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            root_logger.removeHandler(handler)
            handler.close()

    root_logger.setLevel(level)
    if console_handler is not None:
        root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)
    setattr(root_logger, _CONFIG_MARKER, config_key)


def log_unexpected_exception(
    logger: logging.Logger,
    error: Exception,
) -> None:
    """Log an unexpected exception's type and source locations without its text."""
    logger.error(
        "DEApp stopped after an unexpected error (%s); http_status=%s.",
        type(error).__name__,
        get_http_status_code(error) or "unavailable",
    )

    log_exception_context(logger, "application", error)
