"""The shared FastMCP instance.

Module files (gmail.py, calendar.py, slack.py) import ``mcp`` from here and
register their tools with the ``@mcp.tool`` decorator. Keeping the instance in
its own module avoids circular imports between ``__main__`` and the modules.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("inbox_mcp")
