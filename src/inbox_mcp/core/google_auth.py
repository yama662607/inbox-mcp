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
import threading
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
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
        service = build(api, version, credentials=creds, cache_discovery=False)
        _services[cache_key] = service
        return service


def get_gmail_service(settings: Settings | None = None):
    """Return a synchronous Gmail API resource. Call inside ``asyncio.to_thread``."""
    return _get_service("gmail", "v1", settings)


def get_calendar_service(settings: Settings | None = None):
    """Return a synchronous Calendar API resource. Call inside ``asyncio.to_thread``."""
    return _get_service("calendar", "v3", settings)
