"""/api/v2/sites and /api/v2/groups"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Response

from ...schemas import models
from ...services import devices, inventory
from ...services.common import Principal
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["inventory"])


@router.get("/sites")
def list_sites(limit: int | None = Query(default=None), offset: int | None = Query(default=None),
               principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": inventory.list_sites(conn, principal.tenant_id, limit=limit, offset=offset)}


@router.post("/sites", status_code=201)
def create_site(body: models.SiteCreate, principal: Principal = Depends(require_role("operator")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return inventory.create_site(conn, principal, body.name, body.address, body.timezone)


@router.get("/sites/{site_id}")
def get_site(site_id: str, principal: Principal = Depends(get_principal),
             conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    site = inventory.get_site(conn, principal.tenant_id, site_id)
    site["devices"] = devices.list_devices(conn, principal.tenant_id, site_id=site_id, limit=200)
    return site


@router.patch("/sites/{site_id}")
def update_site(site_id: str, body: models.SiteUpdate, principal: Principal = Depends(require_role("operator")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return inventory.update_site(conn, principal, site_id, body.model_dump(exclude_unset=True))


@router.delete("/sites/{site_id}", status_code=204)
def delete_site(site_id: str, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    inventory.delete_site(conn, principal, site_id)
    return Response(status_code=204)


@router.get("/groups")
def list_groups(limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": inventory.list_groups(conn, principal.tenant_id, limit=limit, offset=offset)}


@router.post("/groups", status_code=201)
def create_group(body: models.GroupCreate, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return inventory.create_group(conn, principal, body.name, body.description)


@router.get("/groups/{group_id}")
def get_group(group_id: str, principal: Principal = Depends(get_principal),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    group = inventory.get_group(conn, principal.tenant_id, group_id)
    group["devices"] = devices.list_devices(conn, principal.tenant_id, group_id=group_id, limit=200)
    return group


@router.patch("/groups/{group_id}")
def update_group(group_id: str, body: models.GroupUpdate, principal: Principal = Depends(require_role("operator")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return inventory.update_group(conn, principal, group_id, body.model_dump(exclude_unset=True))


@router.put("/groups/{group_id}/devices")
def set_members(group_id: str, body: models.GroupMembers, principal: Principal = Depends(require_role("operator")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return inventory.set_group_members(conn, principal, group_id, body.device_ids)


@router.delete("/groups/{group_id}", status_code=204)
def delete_group(group_id: str, principal: Principal = Depends(require_role("admin")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    inventory.delete_group(conn, principal, group_id)
    return Response(status_code=204)
