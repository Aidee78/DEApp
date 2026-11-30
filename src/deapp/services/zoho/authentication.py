"""Zoho OAuth authorization-code exchange and access-token management."""

from collections.abc import Callable
from dataclasses import dataclass
import logging
import time
from typing import Protocol

import keyring
from keyring.errors import KeyringError
import requests

from deapp.application.exceptions import InputError, ZohoAuthenticationError
from deapp.logging.logger import log_function_call


logger = logging.getLogger(__name__)
KEYRING_SERVICE = "DEApp"
ZOHO_REFRESH_TOKEN_CREDENTIAL = "zoho_refresh_token"
ZOHO_CLIENT_SECRET_CREDENTIAL = "zoho_client_secret"


def zoho_credential_username(credential_name: str, client_id: str) -> str:
    """Scope a Zoho credential to the client registration that issued it."""
    return f"{credential_name}:{client_id}"


class TokenResponse(Protocol):
    """Response interface used by the token manager."""

    @property
    def ok(self) -> bool: ...

    @property
    def status_code(self) -> int: ...

    def json(self) -> object: ...


@dataclass(frozen=True, slots=True)
class ZohoOAuthSettings:
    """Zoho OAuth configuration and credentials loaded for this user."""

    accounts_server: str
    client_id: str
    client_secret: str | None = None
    refresh_token: str | None = None
    redirect_uri: str = ""
    timeout_seconds: float = 30.0


@dataclass(frozen=True, slots=True)
class ZohoTokenSet:
    """Tokens returned by an authorization-code exchange."""

    access_token: str
    refresh_token: str
    expires_in: int


class ZohoAuthenticator:
    """Cache Zoho access tokens and refresh them using a secure stored token."""

    def __init__(
        self,
        settings: ZohoOAuthSettings,
        session: requests.Session | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        expiry_buffer_seconds: int = 300,
    ) -> None:
        if expiry_buffer_seconds < 0:
            raise InputError("expiry_buffer_seconds cannot be negative.")

        self._settings = settings
        self._session = session or requests.Session()
        self._clock = clock
        self._expiry_buffer_seconds = expiry_buffer_seconds
        self._refresh_token = settings.refresh_token
        self._access_token: str | None = None
        self._expires_at: float | None = None

    @log_function_call
    def get_access_token(self) -> str:
        """Return a cached access token or obtain one using the refresh token."""
        if (
            self._access_token is not None
            and self._expires_at is not None
            and self._clock()
            < self._expires_at - self._expiry_buffer_seconds
        ):
            return self._access_token

        if self._refresh_token:
            return self._refresh_access_token()

        raise ZohoAuthenticationError(
            "Zoho authorization is missing; run scripts/authorize_zoho.py."
        )

    def exchange_authorization_code(
        self,
        code: str,
        code_verifier: str,
    ) -> ZohoTokenSet:
        """Exchange a PKCE-protected authorization code and store its token.

        This method is used by the interactive setup command. The verifier and
        authorization code are kept in memory and are never persisted.
        """
        if not isinstance(code, str) or not code.strip():
            raise InputError("Authorization code must not be empty.")
        if not isinstance(code_verifier, str) or not code_verifier.strip():
            raise InputError("PKCE code verifier must not be empty.")
        if not self._settings.redirect_uri:
            raise InputError("ZOHO_REDIRECT_URI must be configured.")

        payload = {
            "code": code.strip(),
            "grant_type": "authorization_code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._settings.redirect_uri,
            "code_verifier": code_verifier,
        }
        if self._settings.client_secret:
            payload["client_secret"] = self._settings.client_secret

        data = self._post_token_request(payload)
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_in = self._parse_expiry(data.get("expires_in"))

        if not isinstance(access_token, str) or not access_token:
            raise ZohoAuthenticationError(
                "Zoho OAuth response did not contain an access token."
            )
        if not isinstance(refresh_token, str) or not refresh_token:
            raise ZohoAuthenticationError(
                "Zoho did not return a refresh token. Ensure offline access "
                "was requested."
            )

        try:
            keyring.set_password(
                KEYRING_SERVICE,
                zoho_credential_username(
                    ZOHO_REFRESH_TOKEN_CREDENTIAL,
                    self._settings.client_id,
                ),
                refresh_token,
            )
        except KeyringError as exc:
            raise ZohoAuthenticationError(
                "Could not save the Zoho refresh token in Windows "
                "Credential Manager."
            ) from exc

        self._refresh_token = refresh_token

        self._cache_access_token(access_token, expires_in)
        logger.info("Zoho authorization-code exchange succeeded.")

        return ZohoTokenSet(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
        )

    def invalidate_access_token(self) -> None:
        """Clear the cached token so the next call obtains a fresh one."""
        self._access_token = None
        self._expires_at = None

    def _refresh_access_token(self) -> str:
        """Obtain a new access token using the stored refresh token."""
        if not self._refresh_token:
            raise ZohoAuthenticationError("No Zoho refresh token is available.")

        payload = {
            "refresh_token": self._refresh_token,
            "client_id": self._settings.client_id,
            "grant_type": "refresh_token",
        }
        if self._settings.client_secret:
            payload["client_secret"] = self._settings.client_secret
        data = self._post_token_request(payload)

        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise ZohoAuthenticationError(
                "Zoho OAuth response did not contain an access token."
            )

        expires_in = self._parse_expiry(data.get("expires_in"))
        self._cache_access_token(access_token, expires_in)
        logger.info("Zoho access token refreshed and cached in memory.")
        return access_token

    def _post_token_request(
        self,
        payload: dict[str, str],
    ) -> dict[str, object]:
        """Send a token request without logging credentials or response data."""
        token_url = (
            f"{self._settings.accounts_server.rstrip('/')}/oauth/v2/token"
        )

        try:
            response: TokenResponse = self._session.post(
                token_url,
                data=payload,
                timeout=self._settings.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise ZohoAuthenticationError(
                "Could not connect to the Zoho OAuth server."
            ) from exc

        if not response.ok:
            logger.error(
                "Zoho OAuth request failed: http_status=%d.",
                response.status_code,
            )
            raise ZohoAuthenticationError(
                "Zoho OAuth request failed with HTTP status "
                f"{response.status_code}.",
                http_status_code=response.status_code,
            )

        try:
            data = response.json()
        except ValueError as exc:
            logger.error(
                "Zoho OAuth returned invalid JSON: http_status=%d.",
                response.status_code,
            )
            raise ZohoAuthenticationError(
                "Zoho OAuth returned invalid JSON.",
                http_status_code=response.status_code,
            ) from exc

        if not isinstance(data, dict):
            logger.error(
                "Zoho OAuth returned an unexpected response: http_status=%d.",
                response.status_code,
            )
            raise ZohoAuthenticationError(
                "Zoho OAuth returned an unexpected response.",
                http_status_code=response.status_code,
            )

        return data

    @staticmethod
    def _parse_expiry(value: object) -> int:
        """Validate Zoho's access-token lifetime."""
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ZohoAuthenticationError(
                "Zoho OAuth response contained an invalid token lifetime."
            )

        try:
            lifetime = int(value)
        except ValueError as exc:
            raise ZohoAuthenticationError(
                "Zoho OAuth response contained an invalid token lifetime."
            ) from exc

        if lifetime <= 0:
            raise ZohoAuthenticationError(
                "Zoho OAuth returned a non-positive token lifetime."
            )

        return lifetime

    def _cache_access_token(self, token: str, lifetime: int) -> None:
        """Cache an access token and its monotonic expiration time."""
        self._access_token = token
        self._expires_at = self._clock() + lifetime
