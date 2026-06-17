"""Shared error handling.

Tools call :func:`handle_error` in their ``except`` block and return the string
(wrapped in JSON by the tool). The goal is an *actionable* message the agent can
act on, not a stack trace.
"""

from __future__ import annotations

import httpx

from ..config import ConfigError
from ..logging_setup import get_logger

logger = get_logger(__name__)

try:  # google-api-python-client is an optional import boundary for testability
    from googleapiclient.errors import HttpError as _GoogleHttpError
except Exception:  # pragma: no cover - only if google libs are absent
    _GoogleHttpError = None  # type: ignore[assignment]


def handle_error(exc: Exception) -> str:
    """Convert an exception into a concise, actionable error message.

    Logs the full exception (with traceback) to stderr, then returns a short
    human/agent-readable string. Never raises.
    """
    logger.exception("Tool error: %s", type(exc).__name__)

    # Configuration problems — the user must set an env var / file.
    if isinstance(exc, ConfigError):
        return f"Configuration error: {exc}"

    # Google API errors.
    if _GoogleHttpError is not None and isinstance(exc, _GoogleHttpError):
        status = getattr(getattr(exc, "resp", None), "status", "unknown")
        reason = getattr(exc, "reason", None) or str(exc)
        return (
            f"Google API error (HTTP {status}): {reason}. "
            "Check scopes (gmail.modify + calendar), the target ID, and that "
            "token.json is valid."
        )

    # httpx errors (Slack and any other HTTP calls).
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"Request timed out: {exc}. The upstream service did not respond in "
            "time; retry shortly."
        )
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        return (
            f"HTTP {resp.status_code} error from {resp.request.url}: "
            f"{resp.text[:300]}"
        )
    if isinstance(exc, httpx.HTTPError):
        return f"HTTP request failed: {exc}"

    # Fallback.
    return f"{type(exc).__name__}: {exc}"
