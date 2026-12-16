"""Dashboard summary tiles.

The console polls the summary every few seconds from every open tab, so the
result is cached in-process for a short time.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

from .. import db
from .common import Unprocessable

CACHE_TTL = 20.0
WINDOWS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400}

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


def _compute(conn: sqlite3.Connection, tenant_id: str, window: str) -> dict[str, Any]:
    since = db.utcnow().timestamp() - WINDOWS[window]
    since_iso = db.datetime.fromtimestamp(since, db.timezone.utc).isoformat(timespec="microseconds")
    by_status = {r["status"]: r["n"] for r in db.fetch_all(
        conn, "SELECT status, COUNT(*) AS n FROM devices WHERE tenant_id = ? GROUP BY status", (tenant_id,))}
    alerts_open = conn.execute("SELECT COUNT(*) AS n FROM alerts WHERE tenant_id = ? AND acknowledged_at IS NULL",
                               (tenant_id,)).fetchone()["n"]
    points = conn.execute("SELECT COUNT(*) AS n FROM telemetry WHERE tenant_id = ? AND ts >= ?",
                          (tenant_id, since_iso)).fetchone()["n"]
    newest = db.fetch_all(conn, "SELECT id, serial, name FROM devices WHERE tenant_id = ? "
                                "ORDER BY created_at DESC, id LIMIT 5", (tenant_id,))
    return {
        "tenant_id": tenant_id,
        "window": window,
        "devices_total": sum(by_status.values()),
        "devices_by_status": by_status,
        "alerts_open": alerts_open,
        "telemetry_points": points,
        "newest_devices": newest,
        "generated_at": db.now_iso(),
    }


def summary(conn: sqlite3.Connection, tenant_id: str, window: str, cache_key: str) -> dict[str, Any]:
    if window not in WINDOWS:
        raise Unprocessable(f"window must be one of {', '.join(WINDOWS)}")
    now = time.monotonic()
    with _lock:
        hit = _cache.get(cache_key)
        if hit and hit[0] > now:
            return hit[1]
    result = _compute(conn, tenant_id, window)
    with _lock:
        if len(_cache) > 5000:
            _cache.clear()
        _cache[cache_key] = (now + CACHE_TTL, result)
    return result


def invalidate(tenant_id: str) -> None:
    with _lock:
        for key in [k for k in _cache if k.startswith(tenant_id + ":")]:
            _cache.pop(key, None)
