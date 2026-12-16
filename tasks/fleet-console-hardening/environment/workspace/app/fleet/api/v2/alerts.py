"""/api/v2/telemetry, /api/v2/alert-rules and /api/v2/alerts"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Request, Response

from ...schemas import models
from ...services import telemetry
from ...services.common import Principal, Unprocessable
from ..deps import get_conn, get_principal, require_role

router = APIRouter(tags=["telemetry"])


@router.get("/telemetry")
def tenant_telemetry(metric: str | None = None, device_id: str | None = None, since: str | None = None,
                     limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                     principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": telemetry.tenant_telemetry(conn, principal.tenant_id, metric=metric, device_id=device_id,
                                                since=since, limit=limit, offset=offset)}


@router.get("/telemetry/stats")
def telemetry_stats(metric: str, bucket_minutes: int = Query(default=60, ge=1, le=1440),
                    hours: int = Query(default=24, ge=1, le=744),
                    principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return telemetry.stats(conn, principal.tenant_id, metric=metric, bucket_minutes=bucket_minutes, hours=hours)


@router.get("/alert-rules")
def list_rules(principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": telemetry.list_rules(conn, principal.tenant_id)}


@router.post("/alert-rules", status_code=201)
def create_rule(body: models.AlertRuleCreate, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return telemetry.create_rule(conn, principal, **body.model_dump())


@router.post("/alert-rules/import", status_code=201)
async def import_rules(request: Request, principal: Principal = Depends(require_role("admin")),
                       conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    raw = await request.body()
    if len(raw) > 128 * 1024:
        raise Unprocessable("document is too large")
    return {"items": telemetry.import_rules_yaml(conn, principal, raw.decode("utf-8", errors="replace"))}


@router.patch("/alert-rules/{rule_id}")
def update_rule(rule_id: str, body: models.AlertRuleUpdate, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return telemetry.update_rule(conn, principal, rule_id, body.model_dump(exclude_unset=True))


@router.delete("/alert-rules/{rule_id}", status_code=204)
def delete_rule(rule_id: str, principal: Principal = Depends(require_role("admin")),
                conn: sqlite3.Connection = Depends(get_conn)) -> Response:
    telemetry.delete_rule(conn, principal, rule_id)
    return Response(status_code=204)


@router.get("/alerts")
def list_alerts(acknowledged: bool | None = None, device_id: str | None = None, severity: str | None = None,
                limit: int | None = Query(default=None), offset: int | None = Query(default=None),
                principal: Principal = Depends(get_principal), conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return {"items": telemetry.list_alerts(conn, principal.tenant_id, acknowledged=acknowledged, device_id=device_id,
                                           severity=severity, limit=limit, offset=offset)}


@router.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: str, principal: Principal = Depends(require_role("operator")),
              conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    return telemetry.acknowledge(conn, principal, alert_id)
