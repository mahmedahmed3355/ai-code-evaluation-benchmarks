"""LazyService: the one sanctioned way to back a tool with a running process.

Two platform constraints collide. `tools/list` must answer immediately — the harness
default wait is well below the published SLA — and there is exactly one startup command
with no multi-container topology. So a "service" here is a background process inside
this container plus a directory of data seeded at `docker build` time.

The resolution: registration is metadata only, and the first call that needs the service
starts it, once, behind a lock. Never seed or cache under /tmp: the runtime overlays it
with a clean tmpfs and the build-time contents are gone.

    from base.lazy import LazyService

    async def _start_index() -> Index:
        return await Index.open("/var/lib/acme/index")

    INDEX = LazyService("acme-index", _start_index, timeout=60)

    @reg.tool("acme_search")
    async def acme_search(query: str) -> ToolResult:
        index = await INDEX.get()
        return ok(index.search(query))
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Generic, TypeVar

from task_mcp.context import ToolError, log

T = TypeVar("T")


class LazyService(Generic[T]):
    """An idempotent async initialiser with a per-resource readiness state.

    States: unstarted -> starting -> ready | failed. N concurrent first calls trigger
    one start. Readiness is per-service, so a slow database never delays `tools/list`
    or makes unrelated file tools unavailable, and a dead one costs the agent a single
    failed call with a message naming what failed.
    """

    def __init__(
        self, name: str, start: Callable[[], Awaitable[T]], *, timeout: float = 120.0
    ) -> None:
        self.name = name
        self._start = start
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._handle: T | None = None
        self._error: str | None = None

    @property
    def state(self) -> str:
        if self._handle is not None:
            return "ready"
        if self._error is not None:
            return "failed"
        return "unstarted"

    async def get(self) -> T:
        """Return the ready handle, starting the service on first use."""
        if self._handle is not None:
            return self._handle
        if self._error is not None:
            raise ToolError(f"service {self.name} is unavailable: {self._error}")
        async with self._lock:
            if self._handle is not None:
                return self._handle
            began = time.monotonic()
            try:
                self._handle = await asyncio.wait_for(
                    self._start(), timeout=self._timeout
                )
            except TimeoutError:
                self._error = f"did not become ready within {self._timeout}s"
            except Exception as exc:  # noqa: BLE001
                self._error = f"{type(exc).__name__}: {exc}"
            if self._error is not None:
                log(f"service {self.name} failed: {self._error}")
                raise ToolError(f"service {self.name} is unavailable: {self._error}")
            log(f"service {self.name} ready in {time.monotonic() - began:.2f}s")
            return self._handle  # type: ignore[return-value]
