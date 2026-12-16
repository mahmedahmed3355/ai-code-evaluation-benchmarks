"""/api/v2/api-keys"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Response

from ...schemas import models
from ...services import api_keys
from ...services.common import Principal
from ..deps import get_conn, require_role

router = APIRouter(tags=["api-keys"])


@router.get("/api-keys")
def list_keys(principal: Principal = Depends(require_role("admin")),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": api_keys.list_keys(conn, principal.tenant_id),
            "scopes": [f"{r}:{a}" for r in api_keys.SCOPE_RESOURCES for a in api_keys.SCOPE_ACTIONS]}


@router.post("/api-keys", status_code=201)
def create_key(body: models.ApiKeyCreate, principal: Principal = Depends(require_role("admin")),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return api_keys.create_key(conn, principal, name=body.name, role=body.role, scopes=body.scopes,
                               ttl_days=body.ttl_days)


@router.delete("/api-keys/{key_id}", status_code=204)
def revoke_key(key_id: str, principal: Principal = Depends(require_role("admin")),
               conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    api_keys.revoke_key(conn, principal, key_id)
    return Response(status_code=204)
