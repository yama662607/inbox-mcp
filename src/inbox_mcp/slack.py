"""Slack tools for inbox_mcp.

Registers ``slack_post`` against the shared FastMCP instance. The tool posts the
final job-hunting / university report to Slack via ``core.slack_client``.

Importing this module runs the ``@mcp.tool`` decorator, registering the tool;
``inbox_mcp.__main__`` imports it by exact name to trigger registration.
"""

from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field

from .app import mcp
from .core.errors import handle_error
from .core.slack_client import SlackError, post_message
from .logging_setup import get_logger
from .masking import desanitize

logger = get_logger(__name__)


class SlackPostInput(BaseModel):
    """Input for :func:`slack_post`."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(
        ...,
        min_length=1,
        description=(
            "The message text to post to Slack (mrkdwn). This is the report body "
            "produced from the processed emails / calendar events."
        ),
    )
    channel: str | None = Field(
        default=None,
        description=(
            "Target channel as a name ('#schedule') or channel ID. If omitted, "
            "the configured SLACK_CHANNEL (default '#schedule') is used."
        ),
    )


@mcp.tool(
    name="slack_post",
    description=(
        "Post a message to Slack via chat.postMessage. Use this to deliver the "
        "final report after processing emails and registering calendar events. "
        "The bot must be a member of the target channel; if it is not, the error "
        "will tell you to invite it."
    ),
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def slack_post(data: SlackPostInput) -> str:
    """Post ``data.text`` to Slack and return JSON ``{ok, ts, channel}``."""
    try:
        # Restore reversible PII tokens to real names before posting; secrets
        # stay [REDACTED:*] because desanitize only restores PII tokens.
        response = await post_message(desanitize(data.text), channel=data.channel)
        return json.dumps(
            {
                "ok": True,
                "ts": response.get("ts"),
                "channel": response.get("channel"),
            }
        )
    except SlackError as exc:
        # post_message already appends actionable hints (e.g. not_in_channel ->
        # "invite it first"); make the /invite instruction explicit for the agent.
        message = str(exc)
        if "not_in_channel" in message:
            target = data.channel or "the target channel"
            message = (
                f"{message} Invite the bot to {target} with "
                f"'/invite @<bot-name>' in Slack, then retry."
            )
        logger.warning("slack_post failed: %s", message)
        return json.dumps({"error": message})
    except Exception as exc:  # noqa: BLE001 - surface an actionable message
        return json.dumps({"error": handle_error(exc)})
