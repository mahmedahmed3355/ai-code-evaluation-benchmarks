"""/api/v2/dashboard"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request

from ...services import dashboard
from ...services.common import Principal
from ..deps import get_conn, get_principal

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard/summary")
def summary(request: Request, window: str = "24h", principal: Principal = Depends(get_principal),
            conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    cache_key = request.url.path + "?" + request.url.query
    return dashboard.summary(conn, principal.tenant_id, window, cache_key)
