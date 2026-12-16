"""The tool registry: stable ids, uniform wrapping, an inspectable surface.

A tool's id and schema are part of the delivered contract — changing either for a
world that has already shipped changes the task. So tools are bound under an explicit
id rather than under whatever the current implementation function happens to be called.
"""

from __future__ import annotations

import functools
import hashlib
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from task_mcp.context import ToolContext, ToolError, context, log
from task_mcp.results import ToolResult, fail


@dataclass(frozen=True)
class Registered:
    tool_id: str
    tier: str
    provenance: str


@dataclass
class Registry:
    """Passed to every extension's register(); the only way to add a tool."""

    ctx: ToolContext = field(default_factory=context)
    entries: dict[str, Registered] = field(default_factory=dict)
    _tools: dict[str, Callable] = field(default_factory=dict)

    def tool(self, tool_id: str, *, tier: str = "domain") -> Callable:
        """Register an async tool under a stable id.

        Wraps it so three things are uniform across base and extension tools:
        errors become ToolResult(error=...) instead of a dropped connection, output
        obeys one truncation budget, and the tool appears in the surface dump.
        """

        def decorator(fn: Callable) -> Callable:
            origin = f"{getattr(fn, '__module__', '?')}:{getattr(fn, '__name__', '?')}"
            if tool_id in self.entries:
                raise SystemExit(
                    f"tool id {tool_id!r} is claimed twice: "
                    f"{self.entries[tool_id].provenance} and {origin}"
                )

            @functools.wraps(fn)
            async def wrapper(*args: Any, **kwargs: Any) -> ToolResult:
                try:
                    result = await fn(*args, **kwargs)
                except ToolError as exc:
                    return fail(str(exc))
                except Exception as exc:  # noqa: BLE001
                    log(f"tool {tool_id} raised:\n{traceback.format_exc()}")
                    return fail(f"{type(exc).__name__}: {exc}")
                if result.output is not None:
                    return ToolResult(output=self.ctx.clip(result.output))
                return result

            self.entries[tool_id] = Registered(
                tool_id=tool_id, tier=tier, provenance=origin
            )
            self._tools[tool_id] = wrapper
            return wrapper

        return decorator

    def bind(self, app: Any) -> None:
        """Attach every registered tool to the MCP app under its stable id."""
        for tool_id in sorted(self._tools):
            app.add_tool(self._tools[tool_id], name=tool_id)

    def surface(self) -> list[dict[str, str]]:
        return [
            {"id": e.tool_id, "tier": e.tier, "provenance": e.provenance}
            for e in sorted(self.entries.values(), key=lambda e: e.tool_id)
        ]

    def digest(self) -> str:
        """Short hash of the effective tool ids, so a surface change is visible in a log."""
        joined = ",".join(sorted(self.entries))
        return hashlib.sha256(joined.encode()).hexdigest()[:12]
