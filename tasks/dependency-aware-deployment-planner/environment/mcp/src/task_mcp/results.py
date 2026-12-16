"""The one result shape every tool returns."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(kw_only=True, frozen=True)
class ToolResult:
    """A tool's answer. Exactly one of output/error carries the payload.

    Errors are a returned value, never a raised exception: an exception escaping a
    tool drops the MCP connection and ends the episode, where a returned error costs
    the agent one call and stays in the transcript.
    """

    output: str | None = None
    error: str | None = None

    def __str__(self) -> str:
        return self.error and f"error: {self.error}" or (self.output or "")


def ok(output: str) -> ToolResult:
    return ToolResult(output=output)


def fail(error: str) -> ToolResult:
    return ToolResult(error=error)
