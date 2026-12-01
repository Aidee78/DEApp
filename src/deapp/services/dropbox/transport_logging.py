"""Safe request and response diagnostics for Dropbox's HTTP transport."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from time import perf_counter
from typing import Any, Iterator
from urllib.parse import urlsplit

from dropbox import create_session
from requests import Session
from requests.adapters import BaseAdapter
from requests.models import PreparedRequest, Response


logger = logging.getLogger(__name__)
_operation_id: ContextVar[str | None] = ContextVar(
    "dropbox_transport_operation_id",
    default=None,
)


@contextmanager
def correlate_dropbox_operation(operation_id: str) -> Iterator[None]:
    """Attach one application operation ID to nested Dropbox HTTP requests."""
    token = _operation_id.set(operation_id)
    try:
        yield
    finally:
        _operation_id.reset(token)


def create_logged_dropbox_session() -> Session:
    """Create the SDK's TLS-verified session with safe transport logging.

    The SDK-provided HTTPS adapter is wrapped rather than replaced so its
    certificate verification, connection pooling, and proxy behavior remain
    intact.
    """
    session = create_session()
    sdk_adapter = session.get_adapter("https://")
    session.mount("https://", _DropboxLoggingAdapter(sdk_adapter))
    return session


class _DropboxLoggingAdapter(BaseAdapter):
    """Log HTTP transport boundaries without exposing headers or bodies."""

    def __init__(self, wrapped_adapter: BaseAdapter) -> None:
        self._wrapped_adapter = wrapped_adapter

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        """Forward a prepared request and log its response or safe failure."""
        started_at = perf_counter()
        operation_id = _operation_id.get() or "unscoped"
        parsed_url = urlsplit(request.url or "")
        host = parsed_url.hostname or "unknown"
        endpoint = parsed_url.path or "/"
        logger.info(
            "Dropbox HTTP transport started: operation_id=%s method=%s "
            "host=%s endpoint=%s.",
            operation_id,
            request.method or "unknown",
            host,
            endpoint,
        )

        try:
            response = self._wrapped_adapter.send(request, **kwargs)
        except Exception as error:
            logger.error(
                "Dropbox HTTP transport failed without a response: "
                "operation_id=%s method=%s host=%s endpoint=%s "
                "elapsed_ms=%.3f error_chain=%s.",
                operation_id,
                request.method or "unknown",
                host,
                endpoint,
                (perf_counter() - started_at) * 1000,
                _exception_type_chain(error),
            )
            raise

        logger.info(
            "Dropbox HTTP response received: operation_id=%s method=%s "
            "host=%s endpoint=%s status_code=%d request_id=%s "
            "elapsed_ms=%.3f.",
            operation_id,
            request.method or "unknown",
            host,
            endpoint,
            response.status_code,
            response.headers.get("x-dropbox-request-id", "unavailable"),
            (perf_counter() - started_at) * 1000,
        )
        return response

    def close(self) -> None:
        """Close the wrapped SDK adapter and release its connection pool."""
        self._wrapped_adapter.close()


def _exception_type_chain(error: BaseException) -> str:
    """Describe exception classes without logging potentially sensitive text."""
    seen: set[int] = set()
    error_types: list[str] = []
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        error_types.append(type(current).__name__)
        current = current.__cause__ or current.__context__
    return "->".join(error_types)
