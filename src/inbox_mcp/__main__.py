"""Console entrypoint for the inbox_mcp stdio server.

Importing the module files (gmail, calendar, slack) triggers their ``@mcp.tool``
registrations against the shared FastMCP instance in :mod:`inbox_mcp.app`. We
import them here — not in ``app.py`` — to avoid a circular import.
"""

from __future__ import annotations

import importlib

from .app import mcp
from .logging_setup import get_logger

logger = get_logger(__name__)

# Module files that register tools. Built by the per-service module agents.
_TOOL_MODULES = (
    "inbox_mcp.gmail",
    "inbox_mcp.calendar",
    "inbox_mcp.slack",
)


def _register_tools() -> None:
    """Import each tool module so its @mcp.tool decorators run."""
    for name in _TOOL_MODULES:
        try:
            importlib.import_module(name)
            logger.info("Registered tools from %s", name)
        except ModuleNotFoundError:
            # Module not built yet (Phase-1 scaffold). Log and continue so the
            # server still starts with whatever modules exist.
            logger.warning("Tool module %s not found; skipping registration", name)


def main() -> None:
    """Register tools and run the FastMCP stdio server."""
    _register_tools()
    mcp.run()


if __name__ == "__main__":
    main()
