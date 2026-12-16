"""/api/v2/webhooks"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Response

from ...schemas import models
from ...services import webhooks
from ...services.common import Principal
from ..deps import get_conn, require_role

router = APIRouter(tags=["webhooks"])


@router.get("/webhooks")
def list_webhooks(principal: Principal = Depends(require_role("admin")),
                  conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": webhooks.list_webhooks(conn, principal.tenant_id), "events": list(webhooks.EVENTS)}


@router.post("/webhooks", status_code=201)
def create_webhook(body: models.WebhookCreate, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return webhooks.create_webhook(conn, principal, body.url, body.events, body.description)


@router.get("/webhooks/{webhook_id}")
def get_webhook(webhook_id: str, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return webhooks.present(webhooks.get_webhook(conn, principal.tenant_id, webhook_id))


@router.patch("/webhooks/{webhook_id}")
def update_webhook(webhook_id: str, body: models.WebhookUpdate, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return webhooks.update_webhook(conn, principal, webhook_id, body.model_dump(exclude_unset=True))


@router.delete("/webhooks/{webhook_id}", status_code=204)
def delete_webhook(webhook_id: str, principal: Principal = Depends(require_role("admin")),
                   conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    webhooks.delete_webhook(conn, principal, webhook_id)
    return Response(status_code=204)


@router.post("/webhooks/{webhook_id}/test", status_code=202)
def test_webhook(webhook_id: str, principal: Principal = Depends(require_role("admin")),
                 conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return webhooks.send_test(conn, principal, webhook_id)


@router.get("/webhooks/{webhook_id}/deliveries")
def list_deliveries(webhook_id: str, limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                    principal: Principal = Depends(require_role("admin")),
                    conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": webhooks.list_deliveries(conn, principal.tenant_id, webhook_id, limit=limit, offset=offset)}
