"""Async Slack client (chat.postMessage) using httpx.

Posts with the Bot User OAuth token (xoxb) from settings. Slack returns HTTP 200
even on logical failures, signalling them via ``{"ok": false, "error": ...}``;
we surface those as actionable :class:`SlackError`.
"""

from __future__ import annotations

import httpx

from ..config import Settings, get_settings
from ..logging_setup import get_logger

logger = get_logger(__name__)

POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
_TIMEOUT = httpx.Timeout(15.0)

# Map common Slack error codes to actionable guidance.
_SLACK_ERROR_HINTS = {
    "not_in_channel": "the bot is not a member of the channel — invite it first.",
    "channel_not_found": "the channel does not exist or the bot cannot see it.",
    "invalid_auth": "SLACK_BOT_TOKEN is invalid or revoked.",
    "not_authed": "no Slack token was sent.",
    "missing_scope": "the bot token lacks the chat:write scope.",
    "account_inactive": "the Slack bot/workspace is deactivated.",
}


class SlackError(RuntimeError):
    """Raised when Slack responds with ``ok: false``."""


async def post_message(
    text: str,
    channel: str | None = None,
    settings: Settings | None = None,
) -> dict:
    """Post ``text`` to ``channel`` (default: configured SLACK_CHANNEL).

    Returns the parsed Slack response dict on success. Raises :class:`SlackError`
    if Slack reports ``ok: false``; raises :class:`httpx.HTTPError` on transport
    failures (caller's error handler turns these into messages).
    """
    settings = settings or get_settings()
    token = settings.require_slack_bot_token()
    target = channel or settings.slack_channel

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    payload = {"channel": target, "text": text}

    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(POST_MESSAGE_URL, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()

    if not data.get("ok", False):
        error = data.get("error", "unknown_error")
        hint = _SLACK_ERROR_HINTS.get(error)
        msg = f"Slack chat.postMessage failed: {error}"
        if hint:
            msg += f" — {hint}"
        raise SlackError(msg)

    logger.info("Posted Slack message to %s (ts=%s)", target, data.get("ts"))
    return data
