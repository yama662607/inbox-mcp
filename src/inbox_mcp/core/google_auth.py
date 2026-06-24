"""Google OAuth + service builders for Gmail and Calendar.

Loads ``credential.json`` (OAuth Desktop app) and ``token.json`` (refresh token),
runs the one-time interactive :class:`InstalledAppFlow` if no/expired token is
available, auto-refreshes, and persists the refreshed token with ``0600`` perms.

Scopes: ``gmail.modify`` + ``calendar``.

Note: ``google-api-python-client`` is **synchronous**. Async tools must call
``get_gmail_service()`` / ``get_calendar_service()`` (and subsequent API calls)
inside ``asyncio.to_thread``.
"""

from __future__ import annotations

import os
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import google_auth_httplib2
import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.errors import HttpError
from googleapiclient.discovery import build

from ..config import Settings, get_settings
from ..logging_setup import get_logger

logger = get_logger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]

# Cache built service resources per (api, version) so we do not rebuild on every
# tool call. Guarded because tools may run concurrently in threads.
_lock = threading.Lock()
_services: dict[str, object] = {}


@dataclass(frozen=True)
class GoogleRetryConfig:
    timeout_sec: int = 20
    max_attempts: int = 3
    base_backoff_sec: float = 0.5


def _int_env(name: str, default: int, *, minimum: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return max(minimum, value)


def _float_env(name: str, default: float, *, minimum: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return max(minimum, value)


def _retry_config() -> GoogleRetryConfig:
    return GoogleRetryConfig(
        timeout_sec=_int_env("INBOX_MCP_GOOGLE_TIMEOUT_SEC", 20, minimum=1),
        max_attempts=_int_env("INBOX_MCP_GOOGLE_MAX_ATTEMPTS", 3, minimum=1),
        base_backoff_sec=_float_env(
            "INBOX_MCP_GOOGLE_BASE_BACKOFF_SEC", 0.5, minimum=0.0
        ),
    )


def _is_retryable_http_error(exc: HttpError) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        return False
    return status_code == 429 or 500 <= status_code <= 599


def _is_retryable_transport_error(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            TimeoutError,
            socket.timeout,
            ssl.SSLError,
            ConnectionError,
            httplib2.ServerNotFoundError,
        ),
    )


def execute_google_request(request, *, operation: str | None = None):
    """Execute a Google API request with bounded retry for transport failures.

    Retry only transient classes: timeout/SSL/connection failures, 429, and
    5xx. Auth/scope/client errors such as invalid_grant, 401, 403, and most 4xx
    are returned immediately so the agent does not mistake them for absence of
    mail or calendar data.
    """
    config = _retry_config()
    label = operation or "google request"
    for attempt in range(1, config.max_attempts + 1):
        try:
            return request.execute(num_retries=0)
        except HttpError as exc:
            retryable = _is_retryable_http_error(exc)
            if not retryable or attempt >= config.max_attempts:
                raise
            status = getattr(getattr(exc, "resp", None), "status", "unknown")
            logger.warning(
                "%s failed with retryable Google HTTP %s (attempt %d/%d)",
                label,
                status,
                attempt,
                config.max_attempts,
            )
        except Exception as exc:
            if not _is_retryable_transport_error(exc) or attempt >= config.max_attempts:
                raise
            logger.warning(
                "%s failed with retryable transport error %s (attempt %d/%d)",
                label,
                type(exc).__name__,
                attempt,
                config.max_attempts,
            )
        time.sleep(config.base_backoff_sec * (2 ** (attempt - 1)))

    raise RuntimeError(f"{label} exhausted Google retry attempts")


def _persist_token(creds: Credentials, token_path: Path) -> None:
    """Write the credentials to ``token_path`` with 0600 permissions."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    # Create with restrictive perms before writing secret material.
    fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(creds.to_json())
    finally:
        # Ensure perms even if the file pre-existed with looser bits.
        os.chmod(token_path, 0o600)
    logger.info("Persisted Google token to %s (0600)", token_path)


def _load_credentials(settings: Settings) -> Credentials:
    """Return valid credentials, refreshing or running the OAuth flow as needed."""
    token_path = settings.google_token_path
    creds: Credentials | None = None

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        logger.info("Refreshing expired Google token")
        creds.refresh(Request())
        _persist_token(creds, token_path)
        return creds

    # No usable token: run the one-time interactive flow (offline + consent so we
    # get a refresh_token). This requires a browser and only happens once.
    credentials_path = settings.require_credentials_path()
    logger.info("Running interactive OAuth flow using %s", credentials_path)
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
    creds = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent",
    )
    _persist_token(creds, token_path)
    return creds


def _get_service(api: str, version: str, settings: Settings | None = None):
    cache_key = f"{api}:{version}"
    with _lock:
        cached = _services.get(cache_key)
        if cached is not None:
            return cached
        settings = settings or get_settings()
        creds = _load_credentials(settings)
        http = httplib2.Http(timeout=_retry_config().timeout_sec)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=http)
        service = build(api, version, http=authed_http, cache_discovery=False)
        _services[cache_key] = service
        return service


def get_gmail_service(settings: Settings | None = None):
    """Return a synchronous Gmail API resource. Call inside ``asyncio.to_thread``."""
    return _get_service("gmail", "v1", settings)


def get_calendar_service(settings: Settings | None = None):
    """Return a synchronous Calendar API resource. Call inside ``asyncio.to_thread``."""
    return _get_service("calendar", "v3", settings)
