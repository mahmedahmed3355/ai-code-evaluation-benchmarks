"""Task MCP server: registry, context and the base tool set.

Extension authors need four names, all re-exported here:

    from task_mcp import LazyService, Registry, ToolError, ok

See task_mcp.extensions for the contract and task_mcp.extensions.example for a
worked one.
"""

from task_mcp.context import ToolContext, ToolError, context
from task_mcp.lazy import LazyService
from task_mcp.registry import Registry
from task_mcp.results import ToolResult, fail, ok

__all__ = [
    "LazyService",
    "Registry",
    "ToolContext",
    "ToolError",
    "ToolResult",
    "context",
    "fail",
    "ok",
]
