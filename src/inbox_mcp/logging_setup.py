"""Logging configuration for inbox_mcp.

This is a **stdio** MCP server: stdout carries the JSON-RPC framing, so anything
written there corrupts the protocol. All logging therefore goes to **stderr
only**. Call :func:`configure_logging` once at startup (done in ``__main__``).
"""

from __future__ import annotations

import logging
import os
import sys

_CONFIGURED = False


def configure_logging() -> None:
    """Configure root logging to write to stderr only. Idempotent.

    The level is read from the ``INBOX_MCP_LOG_LEVEL`` env var (default INFO).
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    level_name = os.environ.get("INBOX_MCP_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )

    root = logging.getLogger()
    root.setLevel(level)
    # Replace any pre-existing handlers so nothing leaks to stdout.
    root.handlers = [handler]

    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return a module logger; ensures logging is configured first."""
    configure_logging()
    return logging.getLogger(name)
