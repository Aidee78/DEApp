"""Tests for centralized rotating logs and safe unexpected-error reporting."""

import logging
from logging.handlers import RotatingFileHandler
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from dropbox.exceptions import ApiError
import requests

from deapp.application.exceptions import LoggingError
from deapp.logging.logger import (
    LOG_BACKUP_COUNT,
    MAX_LOG_BYTES,
    log_exception_context,
    log_unexpected_exception,
    setup_logging,
)
from deapp.logging import logger as logger_module


@pytest.fixture
def clean_deapp_handlers() -> Iterator[logging.Logger]:
    """Remove only handlers created by DEApp after each logging test."""
    root_logger = logging.getLogger()
    original_level = root_logger.level
    yield root_logger

    for handler in tuple(root_logger.handlers):
        if getattr(handler, "_deapp_logging_handler", False):
            root_logger.removeHandler(handler)
            handler.close()

    if hasattr(root_logger, "_deapp_logging_configuration"):
        delattr(root_logger, "_deapp_logging_configuration")
    root_logger.setLevel(original_level)


def test_setup_logging_adds_console_and_rotating_file_handlers(
    tmp_path: Path,
    clean_deapp_handlers: logging.Logger,
) -> None:
    """The configured file rotates at the approved limit and keeps five backups."""
    log_path = tmp_path / "logs" / "deapp.log"

    setup_logging(log_path, "DEBUG")
    setup_logging(log_path, "DEBUG")

    root_logger = clean_deapp_handlers
    handlers = [
        handler
        for handler in root_logger.handlers
        if getattr(handler, "_deapp_logging_handler", False)
    ]
    file_handlers = [
        handler for handler in handlers if isinstance(handler, RotatingFileHandler)
    ]

    assert len(handlers) == 2
    assert len(file_handlers) == 1
    assert file_handlers[0].maxBytes == MAX_LOG_BYTES == 2 * 1024 * 1024
    assert file_handlers[0].backupCount == LOG_BACKUP_COUNT == 5

    logging.getLogger("deapp.logging.test").info("safe test event")
    for handler in handlers:
        handler.flush()
    assert "safe test event" in log_path.read_text(encoding="utf-8")


def test_setup_logging_rejects_unknown_level(tmp_path: Path) -> None:
    """An invalid level is raised as an application-level logging failure."""
    with pytest.raises(LoggingError, match="log level"):
        setup_logging(tmp_path / "deapp.log", "VERBOSE")


def test_default_log_file_is_relative_to_application_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_deapp_handlers: logging.Logger,
) -> None:
    """Startup diagnostics go beside the app even with another working dir."""
    monkeypatch.setattr(logger_module, "get_application_root", lambda: tmp_path)

    setup_logging(log_level="INFO")

    assert (tmp_path / "logs" / "deapp.log").is_file()


def test_windowed_logging_skips_console_when_stderr_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clean_deapp_handlers: logging.Logger,
) -> None:
    """A no-console executable still logs to disk without a broken stream."""
    monkeypatch.setattr(logger_module.sys, "stderr", None)
    log_path = tmp_path / "logs" / "deapp.log"

    setup_logging(log_path, "INFO")

    marked_handlers = [
        handler
        for handler in clean_deapp_handlers.handlers
        if getattr(handler, "_deapp_logging_handler", False)
    ]
    assert len(marked_handlers) == 1
    assert isinstance(marked_handlers[0], RotatingFileHandler)
    assert log_path.is_file()


def test_unexpected_error_logging_omits_arbitrary_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected exception details include type and location, not its message."""
    logger = logging.getLogger("deapp.logging.test.unexpected")

    try:
        raise RuntimeError("private response payload")
    except RuntimeError as error:
        log_unexpected_exception(logger, error)

    assert "RuntimeError" in caplog.text
    assert "Failure location" in caplog.text
    assert "private response payload" not in caplog.text


def test_exception_context_logs_http_status_from_chained_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A wrapped HTTP response retains its status in centralized diagnostics."""
    logger = logging.getLogger("deapp.logging.test.http_status")
    response_error = requests.HTTPError(
        "private response body",
        response=SimpleNamespace(status_code=503),
    )

    try:
        try:
            raise response_error
        except requests.HTTPError as error:
            raise RuntimeError("safe wrapper") from error
    except RuntimeError as error:
        log_exception_context(logger, "test HTTP request", error)

    assert "http_status=503" in caplog.text
    assert "private response body" not in caplog.text


def test_exception_context_marks_missing_http_status_as_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reset before an HTTP response is explicit in the log output."""
    logger = logging.getLogger("deapp.logging.test.transport_error")

    try:
        raise ConnectionResetError("peer reset")
    except ConnectionResetError as error:
        log_exception_context(logger, "test HTTP request", error)

    assert "http_status=unavailable" in caplog.text
    assert "peer reset" not in caplog.text


def test_exception_context_recognizes_dropbox_route_error_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dropbox's route API errors are logged with their HTTP 409 status."""
    logger = logging.getLogger("deapp.logging.test.dropbox_error")
    error = ApiError("request-id", object(), None, None)

    try:
        raise error
    except ApiError as caught_error:
        log_exception_context(logger, "Dropbox request", caught_error)

    assert "http_status=409" in caplog.text
