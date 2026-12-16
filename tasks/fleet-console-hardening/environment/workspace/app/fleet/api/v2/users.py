"""/api/v2/users and invitations"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Response

from ...schemas import models
from ...services import users
from ...services.common import Principal
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["users"])


@router.get("/users")
def list_users(limit: int | None = Query(default=None), offset: int | None = Query(default=None),
               fields: str | None = Query(default=None, max_length=300),
               principal: Principal = Depends(require_role("admin")),
               conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    field_list = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    return {"items": users.list_users(conn, principal.tenant_id, limit=limit, offset=offset, fields=field_list)}


@router.get("/users/{user_id}")
def get_user(user_id: str, principal: Principal = Depends(require_role("admin")),
             conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return users.present(users.get_tenant_user(conn, principal.tenant_id, user_id))


@router.patch("/users/{user_id}")
def update_user(user_id: str, body: models.UserUpdate, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return users.change_user(conn, principal, user_id, role=body.role, disabled=body.disabled, name=body.name)


@router.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: str, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    users.delete_user(conn, principal, user_id)
    return Response(status_code=204)


@router.get("/invitations")
def list_invitations(principal: Principal = Depends(require_role("admin")),
                     conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": users.list_invitations(conn, principal.tenant_id)}


@router.post("/invitations", status_code=201)
def invite(body: models.InvitationCreate, principal: Principal = Depends(require_role("admin")),
           conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return users.invite(conn, principal, body.email, body.role)


@router.delete("/invitations/{invitation_id}", status_code=204)
def revoke_invitation(invitation_id: str, principal: Principal = Depends(require_role("admin")),
                      conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    users.revoke_invitation(conn, principal, invitation_id)
    return Response(status_code=204)


@router.post("/invitations/accept", status_code=201)
def accept_invitation(body: models.InvitationAccept, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return users.accept_invitation(conn, body.token, body.name, body.password)


@router.get("/tenant/members/count")
def member_count(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    row = conn.execute("SELECT COUNT(*) AS n FROM users WHERE tenant_id = ? AND disabled = 0",
                       (principal.tenant_id,)).fetchone()
    return {"members": row["n"]}
