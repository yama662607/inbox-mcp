"""Runtime configuration for inbox_mcp, read from environment variables.

Settings are intentionally lazy: defaults are filled in here, but *required*
values (Slack token, calendar IDs) are only validated at call time via the
``require_*`` accessors so the server can start and list tools even before
every secret is configured.

Environment variables
---------------------
GOOGLE_CREDENTIALS_PATH   Path to the OAuth "Desktop app" credential.json.
                          Default: ./credential.json (CWD-relative).
GOOGLE_TOKEN_PATH         Path where the refresh token is persisted.
                          Default: ./token.json (CWD-relative).
SLACK_BOT_TOKEN           Slack Bot User OAuth token (xoxb-...). Required for
                          Slack tools.
SLACK_CHANNEL             Default Slack channel for reports. Default: #schedule
GOOGLE_CALENDAR_ID_<KEY>  One variable per routing key. The lowercased ``<KEY>``
                          suffix becomes a ``calendar_key`` usable in the
                          calendar tools, mapped to that secondary calendar's ID.
                          Define as many as you need, e.g.
                          ``GOOGLE_CALENDAR_ID_WORK`` -> key ``work``,
                          ``GOOGLE_CALENDAR_ID_PERSONAL`` -> key ``personal``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

def _load_env_file(path: Path) -> None:
    """Minimal .env loader (no external dependency).

    Parses ``KEY=VALUE`` lines (``#`` comments and optional surrounding quotes
    allowed) and applies them with ``os.environ.setdefault`` so a real, already
    exported environment variable ALWAYS takes precedence over the file. This
    keeps secrets in the user's local-only file (outside the repo and outside
    agent config), per policy.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


# Load the user's local-only secrets file, then a project-local .env if present.
for _env_path in (
    Path.home() / ".config" / "inbox-mcp" / ".env",
    Path.cwd() / ".env",
):
    _load_env_file(_env_path)

DEFAULT_SLACK_CHANNEL = "#schedule"
DEFAULT_CREDENTIALS_FILENAME = "credential.json"
DEFAULT_TOKEN_FILENAME = "token.json"

# Calendar routing is configured entirely from the environment: every
# ``GOOGLE_CALENDAR_ID_<KEY>`` variable defines one routing key (the lowercased
# ``<KEY>`` suffix) → secondary-calendar ID. No calendar keys are hardcoded, so
# the server adapts to whatever categories a given user configures.
CALENDAR_ID_ENV_PREFIX = "GOOGLE_CALENDAR_ID_"


class ConfigError(RuntimeError):
    """Raised when a required configuration value is missing at call time."""


@dataclass(frozen=True)
class Settings:
    """Resolved settings snapshot.

    Use :func:`get_settings` to build one from the environment. Access optional
    values directly; use the ``require_*`` methods for values that must be
    present before a tool can run.
    """

    google_credentials_path: Path
    google_token_path: Path
    slack_bot_token: str | None
    slack_channel: str
    # Map of routing key -> calendar ID, built from every GOOGLE_CALENDAR_ID_<KEY>
    # env var (e.g. {"work": "...@group.calendar.google.com"}). May be empty.
    calendar_ids: dict[str, str | None] = field(default_factory=dict)

    def require_slack_bot_token(self) -> str:
        if not self.slack_bot_token:
            raise ConfigError(
                "SLACK_BOT_TOKEN is not set. Export the Slack Bot User OAuth "
                "token (xoxb-...) before using slack_* tools."
            )
        return self.slack_bot_token

    def require_calendar_id(self, key: str) -> str:
        """Return the Google calendar ID configured for routing ``key``.

        Raises :class:`ConfigError` if no ``GOOGLE_CALENDAR_ID_<KEY>`` variable
        defines this key, listing the keys that ARE configured.
        """
        value = self.calendar_ids.get(key)
        if not value:
            env_name = f"{CALENDAR_ID_ENV_PREFIX}{key.upper()}"
            configured = sorted(k for k, v in self.calendar_ids.items() if v)
            raise ConfigError(
                f"No Google calendar ID configured for key {key!r}. "
                f"Set {env_name} to the secondary calendar's ID. "
                f"Configured keys: {configured or '(none)'}."
            )
        return value

    def require_credentials_path(self) -> Path:
        if not self.google_credentials_path.exists():
            raise ConfigError(
                f"Google credential.json not found at "
                f"{self.google_credentials_path}. Place the OAuth Desktop app "
                f"credential there or set GOOGLE_CREDENTIALS_PATH."
            )
        return self.google_credentials_path


def _resolve_path(env_value: str | None, default_filename: str) -> Path:
    if env_value:
        return Path(env_value).expanduser()
    return Path.cwd() / default_filename


def get_settings() -> Settings:
    """Build a :class:`Settings` snapshot from the current environment."""
    return Settings(
        google_credentials_path=_resolve_path(
            os.environ.get("GOOGLE_CREDENTIALS_PATH"), DEFAULT_CREDENTIALS_FILENAME
        ),
        google_token_path=_resolve_path(
            os.environ.get("GOOGLE_TOKEN_PATH"), DEFAULT_TOKEN_FILENAME
        ),
        slack_bot_token=os.environ.get("SLACK_BOT_TOKEN") or None,
        slack_channel=os.environ.get("SLACK_CHANNEL") or DEFAULT_SLACK_CHANNEL,
        calendar_ids={
            name[len(CALENDAR_ID_ENV_PREFIX) :].lower(): (value or None)
            for name, value in os.environ.items()
            if name.startswith(CALENDAR_ID_ENV_PREFIX)
        },
    )
