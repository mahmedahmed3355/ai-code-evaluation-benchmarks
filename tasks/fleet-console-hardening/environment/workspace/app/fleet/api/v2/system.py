"""Health and diagnostics endpoints."""
from __future__ import annotations

import os
import sqlite3

from fastapi import APIRouter, Depends

from ... import __version__, db
from ...config import get_settings
from ...services.common import NotFound, Principal
from ..deps import get_conn, require_platform_admin

router = APIRouter(tags=["system"])


@router.get("/healthz", include_in_schema=False)
def healthz(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    conn.execute("SELECT 1").fetchone()
    return {"status": "ok", "version": __version__}


@router.get("/api/v2/_debug/config", include_in_schema=False)
def debug_config(principal: Principal = Depends(require_platform_admin),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    """Effective configuration for troubleshooting a deployment.

    Only available when FLEET_DEBUG is enabled, only to platform admins, and
    secrets are never included.
    """
    settings = get_settings()
    if not settings.debug:
        raise NotFound("not found")
    return {
        "settings": settings.public_view(),
        "pid": os.getpid(),
        "db_path": str(settings.db_path),
        "schema_tables": [r["name"] for r in db.fetch_all(
            conn, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")],
    }
