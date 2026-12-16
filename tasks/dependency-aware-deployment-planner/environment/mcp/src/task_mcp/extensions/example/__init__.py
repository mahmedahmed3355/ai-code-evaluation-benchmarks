"""A worked example: one plain tool and one backed by a lazily started service.

Delete this package, or copy it and rename, then list the name in MCP_EXTENSIONS.
The seeded state it reads is built at `docker build` time under /var/lib/example —
never under /tmp, which the runtime overlays with a clean tmpfs, erasing anything the
build put there.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Annotated

from pydantic import Field

from task_mcp.context import ToolError
from task_mcp.lazy import LazyService
from task_mcp.registry import Registry
from task_mcp.results import ToolResult, ok

STATE = Path("/var/lib/example")


async def _open_tickets() -> sqlite3.Connection:
    """Start the backing resource. Runs at most once, on the first call that needs it."""
    database = STATE / "tickets.db"
    if not database.is_file():
        raise ToolError(f"{database} was not seeded at build time")
    return sqlite3.connect(f"file:{database}?mode=ro", uri=True)


TICKETS = LazyService("example-tickets", _open_tickets, timeout=30)


def register(reg: Registry) -> None:
    ctx = reg.ctx

    @reg.tool("example_read_manifest")
    async def example_read_manifest(
        name: Annotated[
            str, Field(description="Manifest file name inside the workspace.")
        ],
    ) -> ToolResult:
        """Read a JSON manifest from the workspace and return its key count."""
        target = ctx.resolve(name)
        if not target.is_file():
            raise ToolError(f"{name} is not a file")
        return ok(f"{len(json.loads(target.read_text()))} key(s)")

    @reg.tool("example_ticket_count")
    async def example_ticket_count(
        status: Annotated[
            str, Field(description="Ticket status to count, e.g. 'open'.")
        ],
    ) -> ToolResult:
        """Count seeded tickets in a given status."""
        connection = await TICKETS.get()
        row = connection.execute(
            "select count(*) from tickets where status = ?", (status,)
        ).fetchone()
        return ok(str(row[0]))
