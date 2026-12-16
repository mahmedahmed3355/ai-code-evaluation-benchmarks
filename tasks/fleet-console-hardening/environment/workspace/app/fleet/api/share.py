"""Public share links (no console login): /share/exports/<token>"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse

from ..services import exports
from .deps import get_conn

router = APIRouter(prefix="/share", tags=["share"])


@router.get("/exports/{token}")
def shared_export(token: str, conn: sqlite3.Connection = Depends(get_conn)) -> FileResponse:
    path, filename = exports.resolve_share(conn, token)
    media = "application/gzip" if filename.endswith(".gz") else (
        "text/csv" if filename.endswith(".csv") else "application/json")
    return FileResponse(path, media_type=media, filename=filename)
